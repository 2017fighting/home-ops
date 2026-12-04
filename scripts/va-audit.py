#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Audit the cluster for VolumeAttachments that have outlived their volume (#84).

Third in the family with scripts/ns-audit.py (#74, namespaces) and scripts/pv-audit.py
(#75, PersistentVolumes), and the same shape of gap: an object that still exists in the
cluster while nothing in the repo — and no controller — accounts for it. The existing
pair could not see this one, for two separate reasons:

  - pv-audit covers PersistentVolumes and steps over claimed ones by design
    (`if phase == "Bound": continue  # in use by a claim; not this audit's business`),
    and a VolumeAttachment is not a PersistentVolume at all — so an attachment left
    behind by a deleted volume is outside both its object set and its reasoning;
  - nothing else in the repo looks at attachments. The external-attacher only logs.

THE TWO LEGS, and why each is shaped the way it is:

  1. STUCK DETACH — a VolumeAttachment carrying a `deletionTimestamp` older than
     STUCK_AFTER. This is the case that motivated the audit: two sat from 2026-07-14/15
     until 2026-10-13 holding the external-attacher finalizer, their PVs long gone
     while the attacher retried ControllerUnpublish forever and logged
     `failed to detach: persistentvolume "pvc-…" not found` about ten times per object
     per 20 minutes. That reads as retry noise, which is exactly how it survived three
     months unnoticed. The threshold exists because a detach in flight is normal: the
     attacher resyncs every 5 minutes (observed 02:40:01 and 02:45:01) and a real
     detach finishes in seconds, so anything past STUCK_AFTER is not progressing.

  2. DANGLING REFERENCE — a VolumeAttachment that is NOT terminating but names a
     `persistentVolumeName` that no longer exists. "Not terminating" is the whole
     guard: while a volume is being deleted the PV can disappear first and the
     attachment follows moments later, which is the ordinary teardown path and is what
     this repo's own smoke tests do, so flagging it would fire on every volume removal.
     An attachment that is not being torn down and points at nothing has no such
     explanation.

THE REMEDY, printed with every finding because the obvious command does not work:
`kubectl delete volumeattachment <name>` waits for the finalizer (`--wait=true` is the
default) and the finalizer can never complete once the PV is gone — the command hangs,
which is how this was found. The working sequence is in the finding text.

An empty `get pv` result is NOT treated as a broken read (unlike pv-audit, where the
hardlink substrate guarantees PVs): with attachments present and no PVs, every
attachment is a dangling reference, which is a loud, self-consistent finding rather
than a false "clean".

Usage:  mise run va-audit
Exit:   the family's 0/1/2 (scripts/audit_common.py), with this member's caveat: an empty volume
        read is exit 1, not 2 — with attachments present and no volumes, every attachment is a
        dangling reference, which is a loud, self-consistent finding rather than a false clean.
Streams: `emit` splits them (scripts/audit_common.py): everything diagnostic on stderr except the
        single OK line, which is the only thing on stdout — so `mise run va-audit > /dev/null`
        still shows the report.

Tests: scripts/tests/test_va_audit.py holds the CLI contract (exit codes, the OK line,
what a finding says) against a stubbed kubectl, so those hold offline in validate.sh.
"""

import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from audit_common import AuditError, Outcome, emit, kubectl_json, run_cli

PROGRAM = "va-audit"

# A terminating attachment older than this is not progressing. The attacher resyncs
# every 5 minutes, so a live detach is finished long before this — see the docstring.
STUCK_AFTER = timedelta(minutes=15)


def age_of(timestamp: str, name: str, *, now: datetime | None = None) -> timedelta:
    """How long ago an RFC3339 timestamp was, or raise `AuditError` if it cannot be read.

    A timestamp the API server wrote is always RFC3339. If it is not, the response is
    suspect — the same reasoning that makes an empty read exit 2 in pv-audit — so this
    reports a broken run rather than guessing an age and inventing a finding.
    """
    try:
        when = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except (AttributeError, TypeError, ValueError) as err:
        raise AuditError(f"VolumeAttachment {name}: unreadable deletionTimestamp {timestamp!r}") from err
    return (now or datetime.now(timezone.utc)) - when


@dataclass(frozen=True)
class Assessment:
    """What the attachment audit found: the two legs, and the read's own size for the OK line."""

    stuck: tuple[dict, ...]
    dangling: tuple[dict, ...]
    total: int


def judge(
    pv_items: list[dict],
    attachments: list[dict],
    *,
    now: datetime | None = None,
) -> Assessment:
    """Pure VolumeAttachment judgement: `(stuck, dangling)`.

    No `Refusal` here, on purpose: an empty volume read is the finding this member reads INTO
    (every attachment dangles), which the family's contract leaves to each member. An unreadable
    timestamp still raises — the API wrote it, so it is a broken response, not a judgement.
    """
    live_pvs = {
        pv["metadata"]["name"]
        for pv in pv_items
        if (pv.get("metadata") or {}).get("name")
    }
    stuck, dangling = [], []
    for va in attachments:
        meta = va.get("metadata") or {}
        name = meta.get("name", "<unnamed>")
        spec = va.get("spec") or {}
        pv = (spec.get("source") or {}).get("persistentVolumeName") or "-"
        record = {
            "name": name,
            "node": spec.get("nodeName") or "-",
            "pv": pv,
            "attached": (va.get("status") or {}).get("attached"),
            "finalizers": meta.get("finalizers") or [],
        }
        if meta.get("deletionTimestamp"):
            if age_of(meta["deletionTimestamp"], name, now=now) > STUCK_AFTER:
                record["since"] = meta["deletionTimestamp"]
                stuck.append(record)
        elif pv not in live_pvs:
            dangling.append(record)
    return Assessment(stuck=tuple(stuck), dangling=tuple(dangling), total=len(attachments))


def render(assessment: Assessment) -> Outcome:
    """The attachment audit's report: two labelled groups, then the remedy that works."""
    if not assessment.stuck and not assessment.dangling:
        return Outcome.clean(
            f"OK — {assessment.total} VolumeAttachments: "
            f"no dangling PersistentVolume reference, no stuck detach",
        )

    details: list[str] = []
    for label, records in (
        ("stuck detach", assessment.stuck),
        ("dangling PersistentVolume reference", assessment.dangling),
    ):
        if not records:
            continue
        details.append(f"  {len(records)} VolumeAttachment(s) with a {label}:")
        for r in sorted(records, key=lambda x: x["name"]):
            details.append(f"    {r['name']}")
            details.append(f"      node={r['node']} pv={r['pv']}")
            if r["attached"] is not None:
                details.append(f"      attached={r['attached']} finalizers={r['finalizers']}")
            if r.get("since"):
                details.append(f"      terminating since {r['since']}")

    return Outcome.found(
        details=tuple(details),
        epilogue=(
            "\n  Before acting on these, check two things: does the PersistentVolume still\n"
            "  exist, and is anything still mounting the claim? If the PV is still there the\n"
            "  detach is not mere bookkeeping — the node may still be using the volume, and\n"
            "  clearing the finalizer early can lose data. Find out why the unmount is not\n"
            "  finishing first.\n"
            "  Once the PV is gone and nothing references the claim, the finalizer is the only\n"
            "  thing left holding the attachment, and `kubectl delete volumeattachment <name>`\n"
            "  HANGS on it — deletion waits for the finalizer by default. Clear it with\n"
            "    kubectl patch volumeattachment <name> --type=merge \\\n"
            "      -p '{\"metadata\":{\"finalizers\":null}}'\n"
            "  See issue #84."
        ),
    )


def main() -> int:
    pv_items = kubectl_json("get", "pv").get("items") or []
    attachments = kubectl_json("get", "volumeattachment").get("items") or []
    return emit(PROGRAM, render(judge(pv_items, attachments)))


if __name__ == "__main__":
    sys.exit(run_cli(PROGRAM, main))
