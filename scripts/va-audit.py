#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Audit the cluster for VolumeAttachments that have outlived their volume (#84).

Third in the family with scripts/ns-audit.sh (#74, namespaces) and scripts/pv-audit.py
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
Exit:   0 clean — 1 attachments found — 2 cannot run (missing kubectl, unreachable
        cluster, unparseable response, a timestamp that cannot be read). The split
        matches scripts/lint.py, ns-audit.sh and pv-audit.py so a caller can tell a
        finding from a broken run.
Streams: everything diagnostic on stderr except the single OK line, which is the only
        thing on stdout — so `mise run va-audit > /dev/null` still shows the report.

Tests: scripts/tests/test_audits.py holds the CLI contract (exit codes, the OK line,
what a finding says) against a stubbed kubectl, so those hold offline in validate.sh.
"""

import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from typing import NoReturn

# A terminating attachment older than this is not progressing. The attacher resyncs
# every 5 minutes, so a live detach is finished long before this — see the docstring.
STUCK_AFTER = timedelta(minutes=15)


def die(msg: str) -> NoReturn:
    print(f"va-audit: {msg}", file=sys.stderr)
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
        # An unreachable cluster is exit 2, not a finding — the distinction
        # ns-audit.sh and pv-audit.py both had to learn (a failed inspection that
        # exited 1 read as a detection).
        first = out.stderr.strip().splitlines()[0] if out.stderr.strip() else "no stderr"
        die(f"kubectl {' '.join(args)} failed: {first}")
    try:
        return json.loads(out.stdout)
    except json.JSONDecodeError as e:
        die(f"kubectl {' '.join(args)} returned unparseable JSON: {e}")


def age_of(timestamp: str, name: str) -> timedelta:
    """How long ago an RFC3339 timestamp was, or exit 2 if it cannot be read.

    A timestamp the API server wrote is always RFC3339. If it is not, the response is
    suspect — the same reasoning that makes an empty read exit 2 in pv-audit — so this
    reports a broken run rather than guessing an age and inventing a finding.
    """
    try:
        when = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except (AttributeError, TypeError, ValueError):
        die(f"VolumeAttachment {name}: unreadable deletionTimestamp {timestamp!r}")
    return datetime.now(timezone.utc) - when


def main() -> int:
    live_pvs = {
        pv["metadata"]["name"]
        for pv in (kubectl_json("get", "pv").get("items") or [])
        if (pv.get("metadata") or {}).get("name")
    }
    attachments = kubectl_json("get", "volumeattachment").get("items") or []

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
            if age_of(meta["deletionTimestamp"], name) > STUCK_AFTER:
                record["since"] = meta["deletionTimestamp"]
                stuck.append(record)
        elif pv not in live_pvs:
            dangling.append(record)

    if not stuck and not dangling:
        print(
            f"va-audit: OK — {len(attachments)} VolumeAttachments: "
            f"no dangling PersistentVolume reference, no stuck detach"
        )
        return 0

    for label, records in (("stuck detach", stuck), ("dangling PersistentVolume reference", dangling)):
        if not records:
            continue
        print(f"  {len(records)} VolumeAttachment(s) with a {label}:", file=sys.stderr)
        for r in sorted(records, key=lambda x: x["name"]):
            print(f"    {r['name']}", file=sys.stderr)
            print(f"      node={r['node']} pv={r['pv']}", file=sys.stderr)
            if r["attached"] is not None:
                print(f"      attached={r['attached']} finalizers={r['finalizers']}", file=sys.stderr)
            if r.get("since"):
                print(f"      terminating since {r['since']}", file=sys.stderr)
    print(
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
        "  See issue #84.",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
