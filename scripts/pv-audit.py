#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""Audit the cluster for volumes that outlive the manifest that created them (#75).

The sibling of scripts/ns-audit.py, and the same class of gap: an object that still
exists in the cluster while nothing in the repo declares it any more. That script
covers namespaces; this one covers PersistentVolumes.

Why it exists at all: volumes kept turning up by hand. The namespace audit's first
run found three (`paseo` x2, `multica`) while looking inside the namespaces that still
held their claimRef. This audit's first run then found five more, none of which any
check in the repo could see:

  - `jellyfin/jellyfin`, `default/gitea`, `emby/emby` and
    `moviepilot/moviepilot-shadow-config` — superseded volumes whose PVCs are gone
    while the apps moved on or were removed;
  - `zz-marker-pv-zz-sso`, which the #70 verification created and its own cleanup
    missed — its prune-disabled annotation is exactly what kept it alive, so the
    check that proved the marker works also produced the debris.

`Retain` means the backing dataset survives the object, so none of this is data
loss. It is invisible storage: a real dataset on TrueNAS that nothing in the repo
names. This reports them; it does not delete anything. A Released PV may be a
deliberate recovery point, so the judgement stays with a human — and the KEEP map
below is where that human records it, so keeping one does not mean failing this
audit forever.

Usage:  mise run pv-audit
Exit:   0 clean — 1 orphaned volumes found — 2 cannot run. 2 means: kubectl or pyyaml
        missing, the cluster unreachable or returning no PVs, git's index unreadable, or the
        declared set deriving empty. An individual manifest that cannot be parsed is NOT in that
        list — it is skipped on purpose (a file this script cannot read is lint's problem, and
        lint fails the push over it), which is why the declared set is also asserted non-empty
        below. Why the split exists at all, and what each number promises, is in
        scripts/audit_common.py — once for the family rather than retold here.

Streams: everything is diagnostic except the single OK line, which is the only thing
on stdout — so `mise run pv-audit > /dev/null` still shows the report and a caller can
read stdout as one line. This matches scripts/ns-audit.py (whose stdout is likewise
only its OK line) rather than scripts/lint.py (which prints violations to stdout); the
two audits agreeing with each other is the pair a reader is most likely to compare.
"""

import os
import re
import sys

from audit_common import die, kubectl_json, ok_line, report

# The lint's reader, imported rather than re-written: ONE `git ls-files` between the two tools
# is what makes "which files exist" a question they cannot answer differently (#330/#334), so
# untracked manifests never hide live orphaned PVs.
import lintrepo

# Top-level, matching the PEP 723 header that declares it — but guarded, because the
# contract here is "never a traceback": a missing pyyaml should name the fix, not
# print an ImportError stack. (lint.py imports pyyaml bare and is always run through
# `uv run --script`; this keeps the same guarantee for a direct `./pv-audit.py`.)
try:
    import yaml
except ImportError:  # pragma: no cover - depends on how the script was invoked
    # Through die() like every other cannot-run path, so the message carries the audit's
    # own name without this file repeating it.
    die(
        "pyyaml is not available — run this via 'mise run pv-audit' "
        "(uv run --script provisions it from the PEP 723 header)"
    )

REPOSITORY = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

ROW_TOKEN = re.compile(r"<<\s*inputs\.name\s*>>")

# Reported volumes this repo has decided to KEEP. The audit's answer to a Released PV
# is "a human judges", so the human needs somewhere to record that judgement — without
# it, a deliberate recovery point fails the audit with exit 1 forever, which pressures
# the next reader into deleting the very thing someone chose to keep. Deliberately a
# repo list rather than a cluster annotation (the shape scripts/ns-audit.py uses for
# the same reason): the decision is reviewable and versioned, and it is what the
# remove-app runbook can point at. Each entry needs the reason, or it is drift.
#
#   name: why it is kept, and anything a reader must know before deleting it
KEEP: dict[str, str] = {
    # ADR-0031 retired javdb-rss; this PV is the retained copy of its subscription data,
    # and nothing in git declares it any more, so the audit is right to notice it. Kept
    # deliberately: deleting it drops the only remaining copy. volumeHandle
    # nova/k8s/pvc-03fd36c6-9881-430e-b005-e09049018baa names the TrueNAS dataset.
    # Delete the dataset first, then remove this entry — in that order, or the audit
    # re-reports the PV as an orphan and someone has to re-derive why it was kept.
    "pvc-03fd36c6-9881-430e-b005-e09049018baa": (
        "javdb-rss's state, retained by ADR-0031's retirement (recovery point; "
        "backing dataset nova/k8s/pvc-03fd36c6-9881-430e-b005-e09049018baa)"
    ),
}

# Extra context for a finding, so a reader does not have to go back to the cluster for
# it. The AC requires the fields needed to ACT on a finding; for a static volume the
# volumeHandle is absent (there is no CSI handle), so the NFS coordinates are what name
# the backing storage instead.
def _backing(spec: dict) -> str:
    nfs = spec.get("nfs") or {}
    if nfs:
        return f"{nfs.get('server')}:{nfs.get('path')}"
    return "-"



class Unreadable(Exception):
    """Raised when git's index cannot be read (not a checkout, git failed).

    An individual manifest that cannot be read or parsed is NOT Unreadable — it is
    skipped because lint fails the push over a malformed tracked manifest.
    """


def _documents(path: str) -> list:
    # safe_load_all, NOT safe_load: a file with more than one document makes
    # safe_load raise ComposerError, which the except below would swallow —
    # silently dropping that ResourceSet's declared names and reporting every PV
    # it renders as an orphan.
    try:
        with open(path, encoding="utf-8") as fh:
            return [doc for doc in yaml.safe_load_all(fh) if doc is not None]
    except (OSError, yaml.YAMLError):
        return []  # a manifest this script cannot read is lint's problem


def tracked_yaml(root: str) -> list[str]:
    """Every tracked `*.y*ml` under lint's manifest roots, repo-root-relative."""
    try:
        return lintrepo.tracked_yaml(root, lintrepo.MANIFEST_ROOTS)
    except lintrepo.CannotRun as e:
        raise Unreadable(f"not a git checkout, or git could not list it: {e.err}") from e


def declared_pv_names(root: str = REPOSITORY) -> set[str]:
    """PV names declared by tracked ResourceSet PV templates or literal PV documents.

    Covers both ResourceSet templates (such as the hardlink substrate, ADR-0016)
    expanded per row and literal PersistentVolume documents anywhere under the
    three Flux roots (such as static mirrors, ADR-0001 §amendment 2026-11-06).
    Reads strictly git's index via :func:`tracked_yaml`, matching ``scripts/lint.py``
    and ``scripts/ns-audit.py`` so untracked working-tree manifests never mask
    orphaned cluster volumes. Raises :class:`Unreadable` if ``root`` is not a
    git checkout.
    """
    names: set[str] = set()
    for rel in tracked_yaml(root):
        for doc in _documents(os.path.join(root, rel)):
            if not isinstance(doc, dict):
                continue
            kind = doc.get("kind")
            if kind == "ResourceSet":
                rows = [r["name"] for r in lintrepo.resourceset_inputs(doc) if r["name"]]
                for res in (doc.get("spec") or {}).get("resources") or []:
                    if not isinstance(res, dict) or res.get("kind") != "PersistentVolume":
                        continue
                    template = (res.get("metadata") or {}).get("name") or ""
                    if not template:
                        continue
                    if ROW_TOKEN.search(template):
                        for row in rows:
                            names.add(ROW_TOKEN.sub(row, template))
                    else:
                        names.add(template)
            elif kind == "PersistentVolume":
                n = (doc.get("metadata") or {}).get("name")
                if isinstance(n, str) and n:
                    names.add(n)
    return names


def main() -> int:
    try:
        declared = declared_pv_names()
    except Unreadable as e:
        die(f"cannot derive the declared set — git's index ({e})")

    if not declared:
        die("no declared PersistentVolumes were derived — this script is broken, not the cluster")

    vols = kubectl_json("get", "pv")
    items = vols.get("items") or []
    if not items:
        # An empty list is a fact about the cluster, but a repo with a hardlink
        # substrate always has PVs — treat it as a broken read rather than "clean".
        die("the cluster returned no PersistentVolumes — refusing to report a clean audit")

    live_ns = {ns["metadata"]["name"] for ns in (kubectl_json("get", "ns").get("items") or [])}

    orphans, unclaimed_declared, kept = [], [], []
    for pv in items:
        name = pv["metadata"]["name"]
        spec = pv.get("spec") or {}
        phase = (pv.get("status") or {}).get("phase")
        if phase == "Bound":
            continue  # in use by a claim; not this audit's business

        claim_ref = spec.get("claimRef") or {}
        csi = spec.get("csi") or {}
        record = {
            "name": name,
            "phase": phase,
            "reclaim": spec.get("persistentVolumeReclaimPolicy"),
            "driver": csi.get("driver") or ("static" if spec.get("nfs") else "unknown"),
            "handle": csi.get("volumeHandle") or "-",
            "backing": _backing(spec),
            "claim_ns": claim_ref.get("namespace"),
            "claim": claim_ref.get("name"),
            "claim_ns_gone": bool(claim_ref.get("namespace")) and claim_ref.get("namespace") not in live_ns,
        }
        if name in KEEP:
            # Deliberate: recorded in this file with its reason. Reported as such so a
            # reader sees it is a decision, not something the audit failed to notice.
            kept.append(record)
        elif name in declared:
            unclaimed_declared.append(record)
        else:
            orphans.append(record)

    # Diagnostics first (stderr), so stdout ends up holding exactly the OK line and
    # nothing else — the contract the docstring states.
    for r in kept:
        print(
            f"  kept by decision: {r['name']} (phase {r['phase']}) — {KEEP[r['name']]}",
            file=sys.stderr,
        )
    for r in unclaimed_declared:
        print(
            f"  unclaimed but declared: {r['name']} (phase {r['phase']}) — bound to no claim "
            f"while still declared here; not an orphan (ADR-0016 for a substrate row,"
            f" ADR-0001 §amendment 2026-11-06 for the read-only mirror)",
            file=sys.stderr,
        )

    if not orphans:
        ok_line(
            f"OK — {len(items)} PersistentVolumes, "
            f"{len(items) - len(unclaimed_declared) - len(kept)} in use, "
            f"{len(unclaimed_declared)} declared-but-unclaimed, "
            f"{len(kept)} kept by decision, no orphans"
        )
        return 0

    report(f"{len(orphans)} PersistentVolume(s) are unclaimed and declared nowhere:")
    for r in sorted(orphans, key=lambda x: x["name"]):
        print(f"    {r['name']}", file=sys.stderr)
        print(f"      phase={r['phase']} reclaim={r['reclaim']} driver={r['driver']}", file=sys.stderr)
        print(f"      volumeHandle={r['handle']}", file=sys.stderr)
        if r["handle"] == "-":
            # No CSI handle: for a static volume the NFS coordinates are what name the
            # backing storage, and the AC asks for the fields needed to act.
            print(f"      backing={r['backing']}", file=sys.stderr)
        if r["claim"]:
            gone = "  <- that namespace NO LONGER EXISTS" if r["claim_ns_gone"] else ""
            print(f"      claimRef={r['claim_ns']}/{r['claim']}{gone}", file=sys.stderr)
        else:
            print("      claimRef=none (never claimed)", file=sys.stderr)
    print(
        "\n  Retain means the backing dataset still exists: this is invisible storage,\n"
        "  not data loss. The volumeHandle is what names it now that the claim is gone,\n"
        "  so record it before deleting anything. Nothing here is deleted automatically —\n"
        "  a Released volume may be a deliberate recovery point. See ADR-0016.",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
