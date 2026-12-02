#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Report PersistentVolumeClaims nothing in the repo accounts for (#85).

Third sibling of scripts/ns-audit.py (#74, namespaces) and scripts/pv-audit.py (#75,
PersistentVolumes). The gap it closes was documented in pv-audit's own source the whole
time it was open:

    if phase == "Bound":
        continue  # in use by a claim; not this audit's business

That boundary is correct for an audit of *orphaned volumes* — but it means nothing in
the repo has ever asserted the symmetric thing, that the CLAIMS are accounted for. Two
live instances of the hole, both found by hand:

  - `default/storage-test`, 95 days old, whose contents turned out to be a single
    19-byte `probe` file from an earlier provision→attach→mount→delete smoke test;
  - `openlist/openlist-old-data`, mounted by nothing, its volume still `Bound` — so
    pv-audit counted it among "48 in use" while it was visible to no check at all.

WHY THIS IS A PROVENANCE CHECK AND NOT "is it declared in a manifest". The obvious
invariant — compare live claim names against the manifests — is not decidable here.
Claim names come from four different generators, and only one of them is a name this
repo writes down:

    1. PVC documents            apps/autosubs/models-pvc.yaml, … (4 files)
    2. ResourceSet rows         clusters/home/hardlink-substrate.yaml renders one per row
    3. HelmRelease values       apps/homarr/helmrelease.yaml: persistence.appdata.* — the
                               chart decides the name; nothing in the repo states it
    4. operator/StatefulSet     database/pg-cluster-1 (CNPG spec.storage),
                               database/valkey-data-…-0, monitoring/vmalertmanager-…-0

So a name-matching audit would have to model three charts' and several operators' naming
rules, and would report every one of those the moment a rule changed. Instead this asks
what ADR-0016 already asks of namespaces — does the live object carry evidence of a
declaring source? — and accepts any of:

  - a Flux inventory label (`helm.toolkit.fluxcd.io/name`,
    `kustomize.toolkit.fluxcd.io/name`, `resourceset.fluxcd.controlplane.io/name`, or
    any later `*.fluxcd.{io,controlplane.io}/name` — matched by suffix on purpose, since
    three families already exist and enumerating them is how the fourth slips through);
  - an `ownerReferences` entry (a controller created it from something declared);
  - the `volumeClaimTemplates` of a live StatefulSet, matched as
    `<template>-<statefulset>-<ordinal>`;
  - an entry in KEEP below.

WHAT THIS DOES NOT CATCH, deliberately, so nobody mistakes it for more than it is:

  - a claim Flux applied and then stopped managing stays labelled (a `prune: disabled`
    claim of an app removed from git keeps its inventory label and reads as explained);
  - a hand-made StatefulSet legitimises the claims it owns;
  - it checks the provenance of the LIVE object, not that its manifest still exists.

Usage:  mise run pvc-audit
Exit:   the family's 0/1/2 (scripts/audit_common.py), with this member's caveat: a claims read that
        comes back empty is exit 2, because this cluster's hardlink substrate always renders
        claims.
Streams: `emit` splits them (scripts/audit_common.py): everything diagnostic on stderr except the
        single OK line, which is the only thing on stdout — so `mise run pvc-audit > /dev/null`
        still shows the report.

Tests: scripts/tests/test_audits.py holds the CLI contract against a stubbed kubectl,
including the three StatefulSet-shaped claims that must NOT be reported.
"""

import re
import sys
from dataclasses import dataclass

from audit_common import Outcome, Refusal, emit, kubectl_json, refuse_empty, run_cli

PROGRAM = "pvc-audit"

# A label whose key ends in one of these is a Flux controller recording what it applied
# into its inventory. Suffix-matched rather than enumerated: helm, kustomize and
# resourceset families all exist today, and a fourth would otherwise arrive silently as
# a false finding.
FLUX_INVENTORY_LABEL = re.compile(r"\.fluxcd\.(?:io|controlplane\.io)/name$")

# Unexplained claims this repo has decided to KEEP. Same purpose and same shape as
# pv-audit's map: the audit's answer is "a human judges", so the human needs somewhere
# to record that judgement — without it, a claim someone chose to keep fails the audit
# with exit 1 forever, which pressures the next reader into deleting it. Deliberately a
# repo list rather than a cluster annotation, so the decision is reviewable and
# versioned. Each entry needs the reason, or it is drift.
#
#   namespace/name: why it is kept, and anything a reader must know before deleting it
#
# EMPTY, and deliberately untested until it is not: exercising the lookup needs a real
# entry to exercise it, and inventing one in the tests would mean asserting against a
# decision nobody made. The first genuine "keep this claim" is what covers this path.
# (pv-audit's map is in the same state for the same reason.)
KEEP: dict[str, str] = {}


def statefulset_claim_prefixes(items: list) -> set[str]:
    """`<namespace>/<template>-<statefulset>-` for every live StatefulSet template.

    A prefix rather than a full name set because a claim outlives a scale-down: only
    ordinals that still exist would be matched by an exact-name set, so scaling a
    StatefulSet to zero would report its perfectly ordinary claims.
    """
    prefixes = set()
    for sts in items:
        meta = sts.get("metadata") or {}
        namespace, name = meta.get("namespace"), meta.get("name")
        for template in (sts.get("spec") or {}).get("volumeClaimTemplates") or []:
            template_name = (template.get("metadata") or {}).get("name")
            if namespace and name and template_name:
                prefixes.add(f"{namespace}/{template_name}-{name}-")
    return prefixes


def backing_of(pv: dict | None) -> str:
    """Where the volume really lives, for a reader who has to go look at it."""
    if not pv:
        return "-"
    spec = pv.get("spec") or {}
    attrs = (spec.get("csi") or {}).get("volumeAttributes") or {}
    if attrs.get("nfsPath"):
        return f"{attrs.get('nfsServer')}:{attrs.get('nfsPath')}"
    nfs = spec.get("nfs") or {}
    if nfs:
        return f"{nfs.get('server')}:{nfs.get('path')}"
    return (spec.get("csi") or {}).get("volumeHandle") or "-"


def is_statefulset_claim(namespaced_name: str, prefixes: set[str]) -> bool:
    for prefix in prefixes:
        if namespaced_name.startswith(prefix) and namespaced_name[len(prefix) :].isdigit():
            return True
    return False


@dataclass(frozen=True)
class Assessment:
    """What the provenance audit found: the four buckets, the kept claims, and the read's size."""

    counts: dict[str, int]
    kept: tuple[dict, ...]
    unexplained: tuple[dict, ...]
    total: int


def judge(
    claims: list[dict],
    pv_items: list[dict],
    statefulsets: list[dict],
) -> Assessment | Refusal:
    """Pure PVC provenance judgement — total, so an empty read is a value, not a raise."""
    if not claims:
        # Same rule as pv-audit refusing to report clean on zero PVs: this cluster's hardlink
        # substrate renders claims, so an empty list is a broken read, never "0 unexplained".
        return refuse_empty("PersistentVolumeClaims")
    pvs = {
        pv["metadata"]["name"]: pv
        for pv in pv_items
        if (pv.get("metadata") or {}).get("name")
    }
    prefixes = statefulset_claim_prefixes(statefulsets)

    counts = {"flux": 0, "owned": 0, "sts": 0, "kept": 0}
    unexplained = []
    kept = []

    for claim in claims:
        meta = claim.get("metadata") or {}
        namespaced = f"{meta.get('namespace')}/{meta.get('name')}"
        spec = claim.get("spec") or {}
        record = {
            "name": namespaced,
            "phase": (claim.get("status") or {}).get("phase") or "-",
            "size": ((spec.get("resources") or {}).get("requests") or {}).get("storage") or "-",
            "class": spec.get("storageClassName") or "-",
            "created": meta.get("creationTimestamp") or "-",
            "pv": spec.get("volumeName") or "-",
            "backing": backing_of(pvs.get(spec.get("volumeName"))),
        }
        if namespaced in KEEP:
            counts["kept"] += 1
            record["reason"] = KEEP[namespaced]
            kept.append(record)
        elif meta.get("ownerReferences"):
            counts["owned"] += 1
        elif any(FLUX_INVENTORY_LABEL.search(k) for k in (meta.get("labels") or {})):
            counts["flux"] += 1
        elif is_statefulset_claim(namespaced, prefixes):
            counts["sts"] += 1
        else:
            unexplained.append(record)
    return Assessment(
        counts=counts,
        kept=tuple(kept),
        unexplained=tuple(unexplained),
        total=len(claims),
    )


def render(assessment: Assessment) -> Outcome:
    """The provenance audit's report: kept-by-decision, then the unaccounted claims."""
    notes = [
        f"  kept by decision: {r['name']} — {r['reason']}" for r in assessment.kept
    ]
    counts = assessment.counts

    if not assessment.unexplained:
        return Outcome.clean(
            f"OK — {assessment.total} PersistentVolumeClaims: "
            f"{counts['flux']} applied by Flux, {counts['owned']} owned by a controller, "
            f"{counts['sts']} from a StatefulSet template, "
            f"{counts['kept']} kept by decision, 0 unexplained",
            notes=notes,
        )

    details: list[str] = []
    for r in sorted(assessment.unexplained, key=lambda x: x["name"]):
        details.append(f"    {r['name']}")
        details.append(
            f"      phase={r['phase']} size={r['size']} storageClass={r['class']} created={r['created']}"
        )
        details.append(f"      pv={r['pv']} backing={r['backing']}")

    return Outcome.found(
        summary=f"{len(assessment.unexplained)} PersistentVolumeClaim(s) nothing accounts for:",
        notes=notes,
        details=tuple(details),
        epilogue=(
            "\n  No manifest, Flux inventory label, owner reference or StatefulSet template\n"
            "  accounts for these — a claim created by hand looks\n"
            "  exactly like this. Retain means the backing dataset survives the object, so\n"
            "  nothing here is deleted automatically: a claim can hold something a human chose\n"
            "  to keep. To release one, delete the PVC and then its PV (the PV deletion is what\n"
            "  frees the dataset), and record the judgement in KEEP above if it should stay.\n"
            "  See issue #85."
        ),
    )


def main() -> int:
    claims = kubectl_json("get", "pvc", "-A").get("items") or []
    pv_items = kubectl_json("get", "pv").get("items") or []
    statefulsets = kubectl_json("get", "statefulset", "-A").get("items") or []
    judged = judge(claims, pv_items, statefulsets)
    if isinstance(judged, Refusal):
        return emit(PROGRAM, Outcome.from_refusal(judged))
    return emit(PROGRAM, render(judged))


if __name__ == "__main__":
    sys.exit(run_cli(PROGRAM, main))
