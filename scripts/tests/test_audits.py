#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Contract tests for the cluster-side audits: scripts/va-audit.py, scripts/pvc-audit.py.

WHY THESE EXIST, and why they are offline. Both audits answer questions about objects
that only exist in a cluster, so their own docstrings say a live run is the only real
verification — true, and still what a new check gets before its first commit. But a
live run proves the day it ran; it does not stop the next edit from moving an exit
code, leaking a line onto stdout, or making a derivation silently come out empty. Every
bug this audit family has actually had is in that last category:

  - pv-audit's own header records `safe_load` vs `safe_load_all`: one swallowed
    ComposerError meant a ResourceSet's declared names vanished and every PV it renders
    was reported as an orphan;
  - ns-audit's header records the exit-code split existing because "a failing
    inspection that exited 1 read as a detection";
  - pv-audit refuses to report clean when the cluster returns no PVs at all, because an
    empty read is not a fact about the cluster.

None of those need a cluster to catch. All three need a *stub*, which is what
kubectl-stub.sh provides: the audits reach the cluster only through `kubectl ... -o
json`, and the seam tested here is the audit's whole public interface — the exit code,
the single OK line on stdout, and what a finding says on stderr. Nothing inside either
script is touched by these tests, so they survive a rewrite of the internals.

DELIBERATELY OUT OF SCOPE: whether the invariants are the right ones, and whether the
live cluster satisfies them. The fixtures are a snapshot; `mise run va-audit` /
`pvc-audit` are what answer those.

Usage:   uv run --script scripts/tests/test_audits.py        (also run by validate.sh)
Fixtures: scripts/tests/fixtures/README.md says where they came from and how to refresh.
"""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(TESTS_DIR))
STUB = os.path.join(TESTS_DIR, "kubectl-stub.sh")
FIXTURES = os.path.join(TESTS_DIR, "fixtures")

AUDITS = {
    "va": os.path.join(REPO, "scripts", "va-audit.py"),
    "pvc": os.path.join(REPO, "scripts", "pvc-audit.py"),
}


def library(resource: str) -> dict:
    """The captured fixture for a resource, as the kubectl list envelope."""
    with open(os.path.join(FIXTURES, f"{resource}.json"), encoding="utf-8") as fh:
        return json.load(fh)


def fixtures_for(*resources: str) -> dict:
    """Fixture sets by resource name, for a case that is clean by construction."""
    return {r: library(r)["items"] for r in resources}


class AuditCase(unittest.TestCase):
    """A cluster made of fixtures, and one audit run against it."""

    maxDiff = None

    def run_audit(self, which: str, fixtures: dict, fail: tuple[str, ...] = ()):
        """Run one audit with a stubbed kubectl. Returns the CompletedProcess.

        `fixtures` maps a resource name to a list of objects; only the resources a
        case actually provides get written, so an audit reaching for anything else
        fails through the stub rather than silently reading a default.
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
        # uv is how these scripts are meant to be run (PEP 723 header); running them
        # any other way would test an invocation nobody uses.
        return subprocess.run(
            ["uv", "run", "--quiet", "--script", AUDITS[which]],
            capture_output=True,
            text=True,
            env=env,
            cwd=REPO,
            check=False,
        )


def drop(objs: list, name: str) -> list:
    """The same objects minus one, by metadata.name — i.e. "this volume is gone now"."""
    return [o for o in objs if o["metadata"]["name"] != name]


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


class VaAuditContract(AuditCase):
    def test_clean_cluster_reports_one_ok_line_and_exits_zero(self):
        proc = self.run_audit("va", fixtures_for("pv", "volumeattachment"))

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            proc.stdout.splitlines(),
            ["va-audit: OK — 6 VolumeAttachments: no dangling PersistentVolume reference, no stuck detach"],
        )

    def test_attachment_pointing_at_a_deleted_volume_is_a_finding(self):
        """The leg the #84 evidence is about: PV gone, attachment not terminating."""
        pv = library("pv")["items"]
        va = library("volumeattachment")["items"]
        subject = va[0]
        gone = subject["spec"]["source"]["persistentVolumeName"]
        self.assertIsNone(
            subject["metadata"].get("deletionTimestamp"),
            "fixture precondition: the subject must not be terminating, or it exercises the other leg",
        )

        proc = self.run_audit("va", {"pv": drop(pv, gone), "volumeattachment": va})

        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(proc.stdout, "", "a finding must not leak onto stdout")
        self.assertIn(subject["metadata"]["name"], proc.stderr)
        self.assertIn(gone, proc.stderr)
        # The remedy is part of the finding: the obvious command hangs (see the docstring).
        self.assertIn("kubectl patch volumeattachment", proc.stderr)
        self.assertIn("finalizers\":null", proc.stderr)

    def test_stuck_detach_is_a_finding(self):
        """A terminating attachment whose finalizer has not progressed (#84)."""
        subject = terminating(library("volumeattachment")["items"][0], "2026-07-14T13:49:54Z")
        gone = subject["spec"]["source"]["persistentVolumeName"]

        proc = self.run_audit(
            "va", {"pv": drop(library("pv")["items"], gone), "volumeattachment": [subject]}
        )

        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(proc.stdout, "", "a finding must not leak onto stdout")
        self.assertIn(subject["metadata"]["name"], proc.stderr)
        self.assertIn("terminating since 2026-07-14", proc.stderr)
        self.assertIn("kubectl patch volumeattachment", proc.stderr)

    def test_a_detach_in_flight_is_not_a_finding(self):
        """The ordinary teardown, which must stay silent: the PV is already gone.

        This is the false-positive guard on leg 1's threshold. Deleting a claim and its
        volume while the attachment is still being released is exactly what this repo's
        own smoke test does, and it takes seconds — reporting it would make the audit
        useless on the day it is most likely to be run.
        """
        subject = terminating(library("volumeattachment")["items"][0], now_rfc3339())
        gone = subject["spec"]["source"]["persistentVolumeName"]

        proc = self.run_audit(
            "va", {"pv": drop(library("pv")["items"], gone), "volumeattachment": [subject]}
        )

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("va-audit: OK", proc.stdout)

    def test_an_unreachable_cluster_is_exit_2_not_a_finding(self):
        """ns-audit's lesson: a failed inspection must not read as a detection."""
        proc = self.run_audit("va", fixtures_for("pv", "volumeattachment"), fail=("pv",))

        self.assertEqual(proc.returncode, 2, proc.stdout)
        self.assertEqual(proc.stdout, "")
        self.assertIn("failed", proc.stderr)

    def test_an_unreadable_timestamp_is_exit_2_not_a_finding(self):
        subject = terminating(library("volumeattachment")["items"][0], "yesterday-ish")
        proc = self.run_audit(
            "va", {"pv": library("pv")["items"], "volumeattachment": [subject]}
        )

        self.assertEqual(proc.returncode, 2, proc.stdout)
        self.assertEqual(proc.stdout, "")
        self.assertIn("unreadable deletionTimestamp", proc.stderr)


class PvcAuditContract(AuditCase):
    def clean_fixtures(self) -> dict:
        """The captured claims minus the one nothing accounts for.

        That subtraction is the point: of the eight real claims captured, seven are
        explained and `openlist/openlist-old-data` is not — see fixtures/README.md.
        """
        return {
            "pvc": drop(library("pvc")["items"], "openlist-old-data"),
            "pv": library("pv")["items"],
            "statefulset": library("statefulset")["items"],
        }

    def test_explained_claims_report_one_ok_line_and_exit_zero(self):
        proc = self.run_audit("pvc", self.clean_fixtures())

        self.assertEqual(proc.returncode, 0, proc.stderr)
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
            "pvc", {"pvc": only_sts, "pv": library("pv")["items"], "statefulset": library("statefulset")["items"]}
        )

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("2 from a StatefulSet template", proc.stdout)

    def test_a_claim_nothing_accounts_for_is_a_finding(self):
        """The live case from #85: in use, but nothing declares or manages it."""
        fixtures = self.clean_fixtures()
        fixtures["pvc"] = library("pvc")["items"]

        proc = self.run_audit("pvc", fixtures)

        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertEqual(proc.stdout, "", "a finding must not leak onto stdout")
        self.assertIn("openlist/openlist-old-data", proc.stderr)
        self.assertIn("truenas-nfs-retain", proc.stderr)
        # The backing path is what names the dataset now that the claim is the only
        # thing pointing at it — pv-audit prints the same for static volumes.
        self.assertIn("/mnt/nova/k8s/", proc.stderr)
        self.assertIn("nothing here is deleted", proc.stderr)
        self.assertIn("delete the PVC and then its PV", proc.stderr)

    def test_an_unreachable_cluster_is_exit_2_not_a_finding(self):
        proc = self.run_audit("pvc", self.clean_fixtures(), fail=("pvc",))

        self.assertEqual(proc.returncode, 2, proc.stdout)
        self.assertEqual(proc.stdout, "")
        self.assertIn("failed", proc.stderr)

    def test_an_empty_read_is_exit_2_not_a_clean_report(self):
        """A cluster with a substrate always has claims; zero means the read broke.

        Same rule as pv-audit refusing to report clean on zero PersistentVolumes, and
        the reason the two audits must agree: an empty result that passes as "clean" is
        the silent-green failure every header in this family is written against.
        """
        fixtures = self.clean_fixtures()
        fixtures["pvc"] = []

        proc = self.run_audit("pvc", fixtures)

        self.assertEqual(proc.returncode, 2, proc.stdout)
        self.assertEqual(proc.stdout, "")
        self.assertIn("no PersistentVolumeClaims", proc.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
