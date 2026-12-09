"""va-audit: VolumeAttachments that have outlived their volume (#84).

Two shapes, one stuck mid-detach (a finalizer that is not progressing, which the attacher only logs
about — ~10 lines per object per 20 minutes) and one pointing at a PersistentVolume that no longer
exists. Two of them sat unnoticed from 2026-07-14 to 2026-10-13, which is why the member exists and
why every finding carries the remedy (`kubectl delete volumeattachment` waits for the finalizer that
can never complete).

This member answers an EMPTY volume read differently from the family's default on purpose: with
attachments present and no volumes, every attachment is a dangling reference — a loud finding — so
its empty-read case expects exit 1 where pv/pvc expect 2. That difference is asserted in the shared
contract's empty-read case through this member's `empty_exit`, deliberately, rather than restated.

The shared harness — the contract, the stubs, the fixtures — is `scripts/tests/auditharness.py`.
"""

from __future__ import annotations

import json
import os
import unittest
from datetime import datetime
from datetime import timezone

from auditharness import (  # noqa: E402
    AuditCase,
    Member,
    REPO,
    SharedContract,
    drop,
    fixtures_for,
    library,
    load_audit,
)
import audit_common  # noqa: E402


def terminating(obj: dict, when: str) -> dict:
    """A copy of a captured attachment, marked for deletion at `when`.

    Derived, not captured: the two real ones were cleared on 2026-10-13 (issue #84
    records them — pvc-75f6cf32-… on home-cp-0 from 2026-07-14T13:49:54Z and
    pvc-39dd55da-… on home-cp-2 from 2026-07-15T13:52:49Z, both holding
    `external-attacher/csi-truenas-io`). The shape here is theirs.
    """
    obj = json.loads(json.dumps(obj))
    obj["metadata"]["deletionTimestamp"] = when
    obj["metadata"]["finalizers"] = ["external-attacher/csi-truenas-io"]
    return obj


def now_rfc3339() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

# va-audit answers an empty volume read differently ON PURPOSE, and it is the only
# member that does: with attachments present and no volumes, every attachment is a
# dangling reference — a loud finding, not a broken read — and nothing guarantees a
# cluster has attachments to begin with, so an empty list is not evidence of anything.
MEMBER = Member(
    program="va-audit",
    script=os.path.join(REPO, "scripts", "va-audit.py"),
    primary="pv",
    clean=fixtures_for("pv", "volumeattachment"),
    finding={
        "pv": drop(
            library("pv")["items"],
            library("volumeattachment")["items"][0]["spec"]["source"]["persistentVolumeName"],
        ),
        "volumeattachment": library("volumeattachment")["items"],
    },
    finding_name=library("volumeattachment")["items"][0]["metadata"]["name"],
    empty_read={"pv": [], "volumeattachment": library("volumeattachment")["items"]},
    empty_exit=1,
)


class VaAuditContract(SharedContract, AuditCase):
    member = MEMBER

    def test_clean_cluster_reports_the_counts(self):
        proc = self.run_in_process(self.member, self.member.clean)

        self.assertEqual(
            proc.stdout.splitlines(),
            [
                f"va-audit: OK — {len(MEMBER.clean['volumeattachment'])} VolumeAttachments: "
                "no dangling PersistentVolume reference, no stuck detach"
            ],
        )

    def test_attachment_pointing_at_a_deleted_volume_is_a_finding(self):
        """The leg the #84 evidence is about: PV gone, attachment not terminating.

        The shared finding test already runs this fixture set for its exit code, clean
        stdout and named object; what is member-specific here is the diagnosis — the
        vanished volume is named, and the remedy is printed, because the obvious command
        hangs (see the script's docstring).
        """
        pv = library("pv")["items"]
        va = library("volumeattachment")["items"]
        subject = va[0]
        gone = subject["spec"]["source"]["persistentVolumeName"]
        self.assertIsNone(
            subject["metadata"].get("deletionTimestamp"),
            "fixture precondition: the subject must not be terminating, or it exercises the other leg",
        )

        proc = self.run_in_process(self.member, {"pv": drop(pv, gone), "volumeattachment": va})

        self.assertIn(gone, proc.stderr)
        self.assertIn("kubectl patch volumeattachment", proc.stderr)
        self.assertIn("finalizers\":null", proc.stderr)

    def test_stuck_detach_is_a_finding(self):
        """A terminating attachment whose finalizer has not progressed (#84)."""
        subject = terminating(library("volumeattachment")["items"][0], "2026-07-14T13:49:54Z")
        gone = subject["spec"]["source"]["persistentVolumeName"]

        proc = self.run_in_process(
            self.member, {"pv": drop(library("pv")["items"], gone), "volumeattachment": [subject]}
        )

        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(proc.stdout, "", "a finding must not leak onto stdout")
        self.assertIn(subject["metadata"]["name"], proc.stderr)
        self.assertIn("terminating since 2026-07-14", proc.stderr)
        self.assertIn("kubectl patch volumeattachment", proc.stderr)

    def test_an_unreadable_timestamp_is_exit_2_not_a_finding(self):
        """A response it cannot parse is a broken read, not something to report on.

        The script's contract lists this under exit 2 alongside an unreachable cluster: an
        age it cannot compute means it cannot apply its own threshold, and guessing one
        would invent a finding. Restored after a rewrite of this file dropped it — the
        shared tests do not cover it, because it is about this member's own parsing.
        """
        subject = terminating(library("volumeattachment")["items"][0], "yesterday-ish")

        proc = self.run_in_process(
            self.member, {"pv": library("pv")["items"], "volumeattachment": [subject]}
        )

        self.assertEqual(proc.returncode, 2, proc.stdout)
        self.assertEqual(proc.stdout, "")
        self.assertIn("unreadable deletionTimestamp", proc.stderr)

    def test_a_detach_in_flight_is_not_a_finding(self):
        """The ordinary teardown, which must stay silent: the PV is already gone.

        This is the false-positive guard on leg 1's threshold. Deleting a claim and its
        volume while the attachment is still being released is exactly what this repo's own
        smoke test does, and it takes seconds — reporting it would make the audit useless on
        the day it is most likely to be run.
        """
        subject = terminating(library("volumeattachment")["items"][0], now_rfc3339())
        gone = subject["spec"]["source"]["persistentVolumeName"]

        proc = self.run_in_process(
            self.member, {"pv": drop(library("pv")["items"], gone), "volumeattachment": [subject]}
        )

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("va-audit: OK", proc.stdout)


class VaAuditInProcess(unittest.TestCase):
    """The offline seam: `judge` over attachments and volumes, with the clock injected.

    The one input that stays an exception rather than becoming a verdict: an unreadable
    `deletionTimestamp` is a broken RESPONSE, so it is `AuditError` — the member refuses to read it
    as data, and this case says so.
    """

    def test_va_judge(self):
        va = load_audit("va_audit", MEMBER.script)
        clean = MEMBER.clean
        assessed = va.judge(clean["pv"], clean["volumeattachment"])
        self.assertEqual((assessed.stuck, assessed.dangling), ((), ()))

        finding = MEMBER.finding
        assessed = va.judge(finding["pv"], finding["volumeattachment"])
        self.assertEqual(assessed.stuck, ())
        self.assertEqual([r["name"] for r in assessed.dangling], [MEMBER.finding_name])

        now = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
        stuck_obj = terminating(clean["volumeattachment"][0], "2026-11-28T11:00:00Z")
        assessed = va.judge(clean["pv"], [stuck_obj], now=now)
        self.assertEqual([r["name"] for r in assessed.stuck], [stuck_obj["metadata"]["name"]])
        # An unreadable timestamp is a broken RESPONSE, so it stays an exception rather than a
        # judgement — the one thing this member still refuses to read as data.
        with self.assertRaises(audit_common.AuditError):
            va.judge(clean["pv"], [terminating(clean["volumeattachment"][0], "not-a-timestamp")])


if __name__ == "__main__":
    unittest.main()
