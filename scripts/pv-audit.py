#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""Audit the cluster for volumes that outlive the manifest that created them (#75).

The sibling of scripts/ns-audit.sh, and the same class of gap: an object that still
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
Exit:   0 clean — 1 orphaned volumes found — 2 cannot run. The split matches
        scripts/lint.py and scripts/ns-audit.sh so a caller can tell a finding from
        a broken run. 2 means: kubectl or pyyaml missing, the cluster unreachable or
        returning no PVs, or the declared set deriving empty. An individual manifest
        that cannot be parsed is NOT in that list — it is skipped on purpose (a file
        this script cannot read is lint's problem, and lint fails the push over it),
        which is why the declared set is also asserted non-empty below.

Streams: everything is diagnostic except the single OK line, which is the only thing
on stdout — so `mise run pv-audit > /dev/null` still shows the report and a caller can
read stdout as one line. This matches scripts/ns-audit.sh (whose stdout is likewise
only its OK line) rather than scripts/lint.py (which prints violations to stdout); the
two audits agreeing with each other is the pair a reader is most likely to compare.
"""

import glob
import json
import os
import re
import subprocess
import sys
from typing import NoReturn

# Top-level, matching the PEP 723 header that declares it — but guarded, because the
# contract here is "never a traceback": a missing pyyaml should name the fix, not
# print an ImportError stack. (lint.py imports pyyaml bare and is always run through
# `uv run --script`; this keeps the same guarantee for a direct `./pv-audit.py`.)
try:
    import yaml
except ImportError:  # pragma: no cover - depends on how the script was invoked
    print(
        "pv-audit: pyyaml is not available — run this via 'mise run pv-audit' "
        "(uv run --script provisions it from the PEP 723 header)",
        file=sys.stderr,
    )
    sys.exit(2)

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# ResourceSet templates that render PersistentVolumes. A PV is "declared" when a
# template would render its name for one of that ResourceSet's rows — so the
# hardlink-substrate volumes are declared even while unclaimed, and must not be
# reported as orphans (ADR-0016 records why that distinction is the whole point).
RESOURCE_SET_GLOBS = (
    os.path.join(REPO, "clusters", "home", "*.yaml"),
    os.path.join(REPO, "infrastructure", "**", "*.yaml"),
)
ROW_TOKEN = re.compile(r"<<\s*inputs\.name\s*>>")

# Reported volumes this repo has decided to KEEP. The audit's answer to a Released PV
# is "a human judges", so the human needs somewhere to record that judgement — without
# it, a deliberate recovery point fails the audit with exit 1 forever, which pressures
# the next reader into deleting the very thing someone chose to keep. Deliberately a
# repo list rather than a cluster annotation (the shape scripts/ns-audit.sh uses for
# the same reason): the decision is reviewable and versioned, and it is what the
# remove-app runbook can point at. Each entry needs the reason, or it is drift.
#
#   name: why it is kept, and anything a reader must know before deleting it
KEEP: dict[str, str] = {}

# Extra context for a finding, so a reader does not have to go back to the cluster for
# it. The AC requires the fields needed to ACT on a finding; for a static volume the
# volumeHandle is absent (there is no CSI handle), so the NFS coordinates are what name
# the backing storage instead.
def _backing(spec: dict) -> str:
    nfs = spec.get("nfs") or {}
    if nfs:
        return f"{nfs.get('server')}:{nfs.get('path')}"
    return "-"



def die(msg: str) -> NoReturn:
    print(f"pv-audit: {msg}", file=sys.stderr)
    sys.exit(2)


def kubectl_json(*args: str):
    """kubectl ... -o json, or die with the reason. Never returns a partial parse."""
    try:
        out = subprocess.run(
            ["kubectl", *args, "-o", "json"], capture_output=True, text=True, check=False
        )
    except FileNotFoundError:
        die("kubectl not found in PATH")
    if out.returncode != 0:
        # The cluster being unreachable is exit 2, not a finding — the same
        # distinction scripts/ns-audit.sh had to learn (a failing inspection that
        # exited 1 read as a detection).
        first = out.stderr.strip().splitlines()[0] if out.stderr.strip() else "no stderr"
        die(f"kubectl {' '.join(args)} failed: {first}")
    try:
        return json.loads(out.stdout)
    except json.JSONDecodeError as e:
        die(f"kubectl {' '.join(args)} returned unparseable JSON: {e}")


def declared_pv_names() -> set[str]:
    """PV names a ResourceSet template would render, expanded per row.

    Written as an expansion rather than a hardcoded pattern so a second PV-rendering
    ResourceSet is covered without touching this file. Anything that is not a
    PersistentVolume template is ignored.
    """
    names: set[str] = set()
    for pattern in RESOURCE_SET_GLOBS:
        for path in glob.glob(pattern, recursive=True):
            # safe_load_all, NOT safe_load: a file with more than one document makes
            # safe_load raise ComposerError, which the except below would swallow —
            # silently dropping that ResourceSet's declared names and reporting every PV
            # it renders as an orphan. VERIFIED that safe_load raises on a two-document
            # file while safe_load_all parses both. (The globs span
            # infrastructure/**/*.yaml, so this is not hypothetical.)
            try:
                with open(path, encoding="utf-8") as fh:
                    docs = list(yaml.safe_load_all(fh))
            except (OSError, yaml.YAMLError):
                continue  # a manifest this script cannot read is lint's problem
            for doc in docs:
                if not isinstance(doc, dict) or doc.get("kind") != "ResourceSet":
                    continue
                rows = [
                    r.get("name")
                    for r in ((doc.get("spec") or {}).get("inputs") or [])
                    if isinstance(r, dict) and r.get("name")
                ]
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

    # A PV declared as a literal document anywhere in the tree (none today — every
    # PV in this repo comes from a template — but the check should not depend on
    # that staying true).
    for pattern in ("apps/**/*.yaml", "infrastructure/**/*.yaml", "clusters/**/*.yaml"):
        for path in glob.glob(os.path.join(REPO, pattern), recursive=True):
            try:
                with open(path, encoding="utf-8") as fh:
                    for doc in yaml.safe_load_all(fh):
                        if isinstance(doc, dict) and doc.get("kind") == "PersistentVolume":
                            n = (doc.get("metadata") or {}).get("name")
                            if isinstance(n, str) and n:
                                names.add(n)
            except (OSError, yaml.YAMLError):
                continue
    return names


def main() -> int:
    vols = kubectl_json("get", "pv")
    items = vols.get("items") or []
    if not items:
        # An empty list is a fact about the cluster, but a repo with a hardlink
        # substrate always has PVs — treat it as a broken read rather than "clean".
        die("the cluster returned no PersistentVolumes — refusing to report a clean audit")

    declared = declared_pv_names()
    if not declared:
        die("no declared PersistentVolumes were derived — this script is broken, not the cluster")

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
            f"  unclaimed but declared: {r['name']} (phase {r['phase']}) — a substrate PV "
            f"whose claim is absent; not an orphan, see ADR-0016",
            file=sys.stderr,
        )

    if not orphans:
        print(
            f"pv-audit: OK — {len(items)} PersistentVolumes, "
            f"{len(items) - len(unclaimed_declared) - len(kept)} in use, "
            f"{len(unclaimed_declared)} declared-but-unclaimed, "
            f"{len(kept)} kept by decision, no orphans"
        )
        return 0

    print(f"pv-audit: {len(orphans)} PersistentVolume(s) are unclaimed and declared nowhere:", file=sys.stderr)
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
