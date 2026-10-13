#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Contract tests for the cluster-side audits: scripts/pv-audit.py, va-audit.py, pvc-audit.py.

WHY THESE EXIST, and why they are offline. The audits answer questions about objects that
only exist in a cluster, so their own docstrings say a live run is the only real
verification — true, and still what a new check gets before its first commit. But a live run
proves the day it ran; it does not stop the next edit from moving an exit code, leaking a
line onto stdout, or making a derivation silently come out empty. Every bug this family has
actually had is in that last category:

  - pv-audit's own header records `safe_load` vs `safe_load_all`: one swallowed
    ComposerError meant a ResourceSet's declared names vanished and every PV it renders was
    reported as an orphan;
  - ns-audit's header records the exit-code split existing because "a failing inspection that
    exited 1 read as a detection";
  - pv-audit refuses to report clean when the cluster returns no PVs at all, because an empty
    read is not a fact about the cluster.

None of those need a cluster to catch. All three need a *stub*, which is what
kubectl-stub.sh provides: the audits reach the cluster only through `kubectl ... -o json`,
and the seam tested here is an audit's whole public interface — the exit code, the single OK
line on stdout, and what a finding says on stderr. Nothing inside any script is touched, so
these tests survive a rewrite of the internals.

EVERY PYTHON MEMBER IS COVERED, and that is deliberate. The contract has three independent
implementations, and until this file covered all three the only *untested* one was the
original the other two were copied from — so the tests pinned the copies and left the source
free to drift. A member is a row in MEMBERS plus a subclass that names it and holds whatever
that member has to assert for itself; the shared contract is stated once, in SharedContract,
and is never repeated per member. Collapsing the three implementations into one is issue #88,
and it happens under these tests.

DELIBERATELY OUT OF SCOPE: whether the invariants are the right ones, and whether the live
cluster satisfies them. The fixtures are a snapshot; `mise run pv-audit` / `va-audit` /
`pvc-audit` are what answer those. The bash member of the family (ns-audit.sh) is issue #89 —
it needs the stub taught more output formats than the Python members ask for.

Usage:   uv run --script scripts/tests/test_audits.py        (also run by validate.sh)
Fixtures: scripts/tests/fixtures/README.md says where they came from and how to refresh.
"""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from dataclasses import dataclass
from datetime import datetime, timezone

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(TESTS_DIR))
STUB = os.path.join(TESTS_DIR, "kubectl-stub.sh")
FIXTURES = os.path.join(TESTS_DIR, "fixtures")


def library(resource: str) -> dict:
    """The captured fixture for a resource, as the kubectl list envelope."""
    with open(os.path.join(FIXTURES, f"{resource}.json"), encoding="utf-8") as fh:
        return json.load(fh)


def fixtures_for(*resources: str) -> dict:
    """Fixture sets by resource name, for a case that is clean by construction."""
    return {r: library(r)["items"] for r in resources}


def drop(objs: list, name: str) -> list:
    """The same objects minus one, by metadata.name — i.e. "this volume is gone now"."""
    return [o for o in objs if o["metadata"]["name"] != name]


def unclaim(obj: dict, phase: str = "Released") -> dict:
    """A copy of a captured volume with its claim gone, so an audit has to judge it."""
    obj = json.loads(json.dumps(obj))
    obj["status"]["phase"] = phase
    obj["spec"].pop("claimRef", None)
    return obj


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


@dataclass(frozen=True)
class Member:
    """One audit, plus everything the shared contract needs to exercise it.

    This row plus a `class X(SharedContract, AuditCase): member = MEMBERS["x"]` line is all a
    new member costs, unless it also has behaviour of its own to assert — which is the point
    of the table: the contract is stated once, and a member's own rules live in its own
    class rather than in the shared one.

    Fields, all of which a member must supply:
      program       the prefix its messages carry, e.g. "pv-audit"
      script        the file to run
      primary       the resource whose read failing stands for "the cluster is unreachable"
      clean         fixtures for a cluster it must call clean
      finding       fixtures for a cluster it must report on
      finding_name  something that finding must name, i.e. the object it is about
      empty_read    fixtures whose read comes back empty
      empty_exit    1 or 2: what it does instead of reporting clean — see the shared
                    empty-read test for why both answers are correct for some member
      empty_expects wording its stderr must carry in that case ("" to assert nothing)
    """

    program: str
    script: str
    primary: str
    clean: dict
    finding: dict
    finding_name: str
    empty_read: dict
    empty_exit: int
    empty_expects: str = ""


MEMBERS = {
    # pv-audit reads the repo's manifests as well as the cluster, so its clean case is the
    # captured volumes (all Bound) and its finding case is one volume with the claim gone.
    # An empty volume read is exit 2: nothing guarantees a cluster has volumes, but this one
    # has a hardlink substrate, so zero means the read broke.
    "pv": Member(
        program="pv-audit",
        script=os.path.join(REPO, "scripts", "pv-audit.py"),
        primary="pv",
        clean=fixtures_for("pv", "ns"),
        finding={
            "pv": [unclaim(library("pv")["items"][1])],
            "ns": library("ns")["items"],
        },
        finding_name=library("pv")["items"][1]["metadata"]["name"],
        empty_read={"pv": [], "ns": library("ns")["items"]},
        empty_exit=2,
        empty_expects="no PersistentVolumes",
    ),
    # va-audit answers an empty volume read differently ON PURPOSE, and it is the only
    # member that does: with attachments present and no volumes, every attachment is a
    # dangling reference — a loud finding, not a broken read — and nothing guarantees a
    # cluster has attachments to begin with, so an empty list is not evidence of anything.
    "va": Member(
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
    ),
    "pvc": Member(
        program="pvc-audit",
        script=os.path.join(REPO, "scripts", "pvc-audit.py"),
        primary="pvc",
        clean={
            "pvc": drop(library("pvc")["items"], "openlist-old-data"),
            "pv": library("pv")["items"],
            "statefulset": library("statefulset")["items"],
        },
        finding=fixtures_for("pvc", "pv", "statefulset"),
        finding_name="openlist/openlist-old-data",
        empty_read={
            "pvc": [],
            "pv": library("pv")["items"],
            "statefulset": library("statefulset")["items"],
        },
        empty_exit=2,
        empty_expects="no PersistentVolumeClaims",
    ),
}


class AuditCase(unittest.TestCase):
    """A cluster made of fixtures, and one audit run against it."""

    maxDiff = None

    def run_audit(self, member: Member, fixtures: dict, fail: tuple[str, ...] = ()):
        """Run one audit with a stubbed kubectl. Returns the CompletedProcess.

        Takes the member rather than its name so a caller cannot run one audit against
        another's fixtures — the two travel together everywhere else.

        `fixtures` maps a resource name to a list of objects; only the resources a case
        actually provides get written, so an audit reaching for anything else fails
        through the stub rather than silently reading a default.
        """
        tmp = tempfile.mkdtemp(prefix="audit-test-")
        self.addCleanup(shutil.rmtree, tmp, True)

        bindir = os.path.join(tmp, "bin")
        fixture_dir = os.path.join(tmp, "fixtures")
        os.makedirs(bindir)
        os.makedirs(fixture_dir)
        kubectl = os.path.join(bindir, "kubectl")
        shutil.copyfile(STUB, kubectl)
        os.chmod(kubectl, 0o755)

        for resource, objects in fixtures.items():
            with open(os.path.join(fixture_dir, f"{resource}.json"), "w", encoding="utf-8") as fh:
                json.dump({"apiVersion": "v1", "kind": "List", "items": objects}, fh)

        env = dict(os.environ)
        env["PATH"] = bindir + os.pathsep + env["PATH"]
        env["STUB_FIXTURES"] = fixture_dir
        env["STUB_FAIL"] = ",".join(fail)
        # uv is how these scripts are meant to be run (PEP 723 header); running them any
        # other way would test an invocation nobody uses.
        return subprocess.run(
            ["uv", "run", "--quiet", "--script", member.script],
            capture_output=True,
            text=True,
            env=env,
            cwd=REPO,
            check=False,
        )


class SharedContract:
    """The contract every member shares, asserted once for all of them.

    Each assertion here is about the interface, never about a member's internals or its
    wording, so it holds for any audit the family gains. A member is a row in MEMBERS plus a
    subclass that names it — if a new member needs a change *here*, that is a signal the
    contract itself is being renegotiated, which should be a deliberate act.

    Deliberately a plain mixin rather than a TestCase: unittest collects every TestCase
    subclass in the module, so a TestCase here would run these tests against the base class
    itself, where there is no member to run them against. The concrete members mix this with
    AuditCase, which is what supplies the harness and the TestCase behaviour.
    """

    member: Member

    def test_a_clean_cluster_exits_zero_with_a_single_ok_line(self):
        proc = self.run_audit(self.member, self.member.clean)

        self.assertEqual(proc.returncode, 0, proc.stderr)
        # Exactly one line, and it is the machine-readable one: callers do
        # `mise run <audit> > /dev/null` to see the report, and read stdout as one line.
        self.assertEqual(len(proc.stdout.splitlines()), 1, proc.stdout)
        self.assertTrue(proc.stdout.startswith(f"{self.member.program}: OK"), proc.stdout)

    def test_a_finding_exits_one_names_its_object_and_keeps_stdout_clean(self):
        proc = self.run_audit(self.member, self.member.finding)

        # 1, not 2: the whole point of the split is that "found something" and "could not
        # look" are different answers, and this is the half that says it found something.
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(proc.stdout, "", "a finding must not leak onto stdout")
        self.assertIn(self.member.finding_name, proc.stderr)

    def test_an_unreachable_cluster_is_exit_2_not_a_finding(self):
        proc = self.run_audit(self.member, self.member.clean, fail=(self.member.primary,))

        self.assertEqual(proc.returncode, 2, proc.stdout)
        self.assertEqual(proc.stdout, "")
        self.assertIn("failed", proc.stderr)

    def test_an_empty_read_is_never_reported_as_clean(self):
        """An empty read is never OK — but what a member does instead is its own call.

        pv-audit and pvc-audit exit 2: their own read coming back empty is not a fact about
        the cluster (a hardlink substrate always renders volumes and claims), and a green
        report over nothing is the silent failure this whole family exists to prevent.

        va-audit exits 1, and that difference is deliberate rather than an inconsistency:
        with attachments present and no volumes, every attachment is a dangling reference —
        a loud finding — and nothing guarantees a cluster has attachments to begin with, so
        an empty list there is not evidence of a broken read. The one thing no member may do
        is print OK, which is what this asserts for all of them.
        """
        proc = self.run_audit(self.member, self.member.empty_read)

        self.assertNotEqual(proc.returncode, 0, proc.stdout)
        self.assertEqual(proc.returncode, self.member.empty_exit, proc.stderr)
        self.assertEqual(proc.stdout, "", "an empty read must never be reported as clean")
        if self.member.empty_expects:
            self.assertIn(self.member.empty_expects, proc.stderr)


class PvAuditContract(SharedContract, AuditCase):
    member = MEMBERS["pv"]

    def test_ok_line_reports_the_breakdown(self):
        proc = self.run_audit(self.member, self.member.clean)

        self.assertEqual(
            proc.stdout.splitlines(),
            [
                "pv-audit: OK — 10 PersistentVolumes, 10 in use, 0 declared-but-unclaimed, "
                "0 kept by decision, no orphans"
            ],
        )

    def test_a_declared_but_unclaimed_substrate_volume_is_not_an_orphan(self):
        """The rule that makes this audit useful rather than noisy (ADR-0016).

        The hardlink-substrate volumes are declared by template even while unclaimed, so
        releasing one must stay silent. Reporting it would train the reader to ignore the
        audit — which is how the volumes this check exists for went unnoticed.
        """
        substrate = next(
            p for p in library("pv")["items"] if p["metadata"]["name"].startswith("media-hardlink-substrate-")
        )

        proc = self.run_audit(
            self.member,
            {"pv": [unclaim(substrate)], "ns": library("ns")["items"]},
        )

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("unclaimed but declared", proc.stderr)
        # Silent, and accounted for in the counts: the distinction ADR-0016 calls the thing
        # that makes this check useful rather than noisy.
        self.assertIn("1 declared-but-unclaimed", proc.stdout)


class VaAuditContract(SharedContract, AuditCase):
    member = MEMBERS["va"]

    def test_clean_cluster_reports_the_counts(self):
        proc = self.run_audit(self.member, self.member.clean)

        self.assertEqual(
            proc.stdout.splitlines(),
            ["va-audit: OK — 6 VolumeAttachments: no dangling PersistentVolume reference, no stuck detach"],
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

        proc = self.run_audit(self.member, {"pv": drop(pv, gone), "volumeattachment": va})

        self.assertIn(gone, proc.stderr)
        self.assertIn("kubectl patch volumeattachment", proc.stderr)
        self.assertIn("finalizers\":null", proc.stderr)

    def test_stuck_detach_is_a_finding(self):
        """A terminating attachment whose finalizer has not progressed (#84)."""
        subject = terminating(library("volumeattachment")["items"][0], "2026-07-14T13:49:54Z")
        gone = subject["spec"]["source"]["persistentVolumeName"]

        proc = self.run_audit(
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

        proc = self.run_audit(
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

        proc = self.run_audit(
            self.member, {"pv": drop(library("pv")["items"], gone), "volumeattachment": [subject]}
        )

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("va-audit: OK", proc.stdout)

class PvcAuditContract(SharedContract, AuditCase):
    member = MEMBERS["pvc"]

    def test_ok_line_reports_the_breakdown(self):
        proc = self.run_audit(self.member, self.member.clean)

        self.assertEqual(
            proc.stdout.splitlines(),
            [
                "pvc-audit: OK — 7 PersistentVolumeClaims: 3 applied by Flux, 2 owned by a "
                "controller, 2 from a StatefulSet template, 0 kept by decision, 0 unexplained"
            ],
        )

    def test_statefulset_claims_are_not_findings(self):
        """The two that would be false positives: no labels, no ownerReferences.

        Tested on its own because the whole design rests on it — a check keyed on
        "carries a marker" reports every StatefulSet-created claim, and this cluster has
        two (valkey, vmalertmanager) out of eight captured.
        """
        only_sts = [
            p
            for p in library("pvc")["items"]
            if p["metadata"]["name"].startswith(("valkey-data-", "vmalertmanager-"))
        ]
        self.assertEqual(len(only_sts), 2, "fixture precondition: two StatefulSet claims")

        proc = self.run_audit(
            self.member,
            {
                "pvc": only_sts,
                "pv": library("pv")["items"],
                "statefulset": library("statefulset")["items"],
            },
        )

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("2 from a StatefulSet template", proc.stdout)

    def test_a_claim_nothing_accounts_for_is_a_finding(self):
        """The live case from #85: in use, but nothing declares or manages it.

        The shared finding test covers the exit code, the clean stdout and the object's
        name; this is about what the finding has to *say* for a reader to act on it — the
        storage class, and the backing path, which is what names the dataset now that the
        claim is the only thing pointing at it (pv-audit prints the same for static volumes).
        """
        proc = self.run_audit(self.member, self.member.finding)

        self.assertIn("truenas-nfs-retain", proc.stderr)
        self.assertIn("/mnt/nova/k8s/", proc.stderr)
        self.assertIn("nothing here is deleted", proc.stderr)
        self.assertIn("delete the PVC and then its PV", proc.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
