#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""Audit the cluster for volumes that outlive the manifest that created them (#75).

The sibling of scripts/ns-audit.sh, and the same class of gap: an object that still
exists in the cluster while nothing in the repo declares it any more. That script
covers namespaces; this one covers PersistentVolumes.

Why it exists at all: four Released PVs and one Available PV were found by hand in
the cluster, all of them invisible to every check the repo has —

  - three left by `paseo` and `multica` when those apps were removed;
  - `jellyfin/jellyfin`, `default/gitea`, `emby/emby` and
    `moviepilot/moviepilot-shadow-config`, superseded volumes whose PVCs are gone
    while the apps moved on;
  - `zz-marker-pv-zz-sso`, which the #70 verification created and its own cleanup
    missed — its prune-disabled annotation is exactly what kept it alive, so the
    check that proved the marker works also produced the debris.

`Retain` means the backing dataset survives the object, so none of this is data
loss. It is invisible storage: a real dataset on TrueNAS that nothing in the repo
names. This reports them; it does not delete anything. A Released PV may be a
deliberate recovery point, so the judgement stays with a human.

Usage:  mise run pv-audit
Exit:   0 clean — 1 orphaned volumes found — 2 cannot run (missing tool, unreachable
        cluster, unreadable manifest). The split matches scripts/lint.py and
        scripts/ns-audit.sh so a caller can tell a finding from a broken run.

Streams, following the sibling audit rather than lint.py: findings and the closing
advice go to stderr, the clean/OK line and the informational "unclaimed but
declared" notes go to stdout. The repo is already split on this (lint.py prints its
violations to stdout, ns-audit.sh to stderr); the two audits agree with each other,
which is the pair a reader is most likely to compare.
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
        die(f"kubectl {' '.join(args)} failed: {out.stderr.strip().splitlines()[0] if out.stderr.strip() else 'no stderr'}")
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
            try:
                with open(path, encoding="utf-8") as fh:
                    doc = yaml.safe_load(fh)
            except (OSError, yaml.YAMLError):
                continue  # a manifest this script cannot read is lint's problem
            if not isinstance(doc, dict) or doc.get("kind") != "ResourceSet":
                continue
            rows = [r.get("name") for r in ((doc.get("spec") or {}).get("inputs") or [])
                    if isinstance(r, dict) and r.get("name")]
            for res in (doc.get("spec") or {}).get("resources") or []:
                if not isinstance(res, dict) or res.get("kind") != "PersistentVolume":
                    continue
                template = ((res.get("metadata") or {}).get("name") or "")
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

    orphans, unclaimed_declared = [], []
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
            "claim_ns": claim_ref.get("namespace"),
            "claim": claim_ref.get("name"),
            "claim_ns_gone": bool(claim_ref.get("namespace")) and claim_ref.get("namespace") not in live_ns,
        }
        (unclaimed_declared if name in declared else orphans).append(record)

    for r in unclaimed_declared:
        print(
            f"  unclaimed but declared: {r['name']} (phase {r['phase']}) — a substrate PV "
            f"whose claim is absent; not an orphan, see ADR-0016"
        )

    if not orphans:
        print(
            f"pv-audit: OK — {len(items)} PersistentVolumes, "
            f"{len(items) - len(unclaimed_declared)} in use, {len(unclaimed_declared)} declared-but-unclaimed, "
            f"no orphans"
        )
        return 0

    print(f"pv-audit: {len(orphans)} PersistentVolume(s) are unclaimed and declared nowhere:", file=sys.stderr)
    for r in sorted(orphans, key=lambda x: x["name"]):
        print(f"    {r['name']}", file=sys.stderr)
        print(f"      phase={r['phase']} reclaim={r['reclaim']} driver={r['driver']}", file=sys.stderr)
        print(f"      volumeHandle={r['handle']}", file=sys.stderr)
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
