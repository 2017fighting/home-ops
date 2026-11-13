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
kubectl-stub.py provides: the audits reach the cluster only through `kubectl`, in the handful of
shapes that stub serves — a JSON list for the Python members, and for the shell member also a
jsonpath name list, a `--no-headers` table, `api-resources` and the `cluster-info` preflight. The
seam tested here is an audit's whole public interface — the exit code, the single OK line on
stdout, and what a finding says on stderr. Nothing inside any script is touched, so these tests
survive a rewrite of the internals.

EVERY MEMBER IS COVERED, and the shell one was the reason to keep going. The contract had
three independent implementations, and until this file covered all of them the only *untested*
one was the original the others were copied from — so the tests pinned the copies and left the
source free to drift. `ns-audit.sh` was last because it can never share the Python helpers: its
exit helper is a fourth implementation in another language, so for it these tests are the only
thing that can pin the contract. Covering it found a live violation of that contract, which is
the argument for the whole file in one example — see its own test.

A member is a row in MEMBERS plus a subclass that names it and holds whatever that member has
to assert for itself; the shared contract is stated once, in SharedContract, and is never
repeated per member. Collapsing the Python implementations into one was issue #88, and it
happened under these tests.

DELIBERATELY OUT OF SCOPE: whether the invariants are the right ones, and whether the live
cluster satisfies them. The fixtures are a snapshot; `mise run ns-audit` / `pv-audit` /
`va-audit` / `pvc-audit` are what answer those. What is *not* out of scope is the contract they
all answer in — exit codes, which stream carries what, and whether a finding names its object —
and that is what every assertion below is about.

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
STUB = os.path.join(TESTS_DIR, "kubectl-stub.py")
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


def in_namespace(obj: dict, namespace: str) -> dict:
    """A copy of a captured object, relocated to a namespace no real cluster has.

    Constructed rather than captured, like the undeclared namespace itself: the point of that
    namespace is that nothing real lives in it, so its contents have to be invented. Used for
    the case where the audit's count must be non-zero *for that namespace* rather than because
    objects from elsewhere leaked in — the stub scopes a `-n` request, so this is what makes
    the "needs a human" wording mean what it says.
    """
    obj = json.loads(json.dumps(obj))
    obj["metadata"]["namespace"] = namespace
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


# A namespace name nothing in this repo declares and nothing allow-lists, so the namespace
# audit has to report it. Deliberately one no real cluster would have, so a fixture that ever
# gains it is a mistake rather than a coincidence.
UNDECLARED = "zz-audit-test-declared-nowhere"

# A custom resource kind for the namespace audit's second pass: it counts the built-in kinds
# first, and only if that comes out zero does it ask api-resources what else exists. Any
# namespaced custom kind would do; a Gateway API route is one this cluster really has, so the
# shape is not invented. See the member's own test for why that path needs exercising.
CUSTOM_RESOURCE = "httproutes.gateway.networking.k8s.io"


@dataclass(frozen=True, kw_only=True)
class Member:
    """One audit, plus everything the shared contract needs to exercise it.

    This row plus a `class X(SharedContract, AuditCase): member = MEMBERS["x"]` line is all a
    new member costs, unless it also has behaviour of its own to assert — which is the point
    of the table: the contract is stated once, and a member's own rules live in its own
    class rather than in the shared one.

    Fields, all of which a member must supply except `runner` and `empty_expects`:
      program       the prefix its messages carry, e.g. "pv-audit"
      script        the file to run
      runner        how to run it — defaulted to `uv run --script` because that is how `mise`
                    runs the Python members; the shell member overrides it with bash
      primary       the call whose failure stands for "the cluster is unreachable"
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
    runner: tuple[str, ...] = ("uv", "run", "--quiet", "--script")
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
    # ns-audit.sh is the one member that can never share the Python helpers — its exit helper
    # is bash — so for it these tests are the only thing that can pin the contract. It is also
    # the only member that reads the cluster in more than one shape, which is why the stub
    # serves a jsonpath name list, a --no-headers table and api-resources as well as JSON.
    #
    # Its `finding` case carries a namespace that nothing declares plus the built-in kinds a
    # namespace's contents are counted from: the count is what the audit uses to tell debris
    # from something needing a human, so the fixtures for those kinds are the input to that
    # judgement, not decoration. `api-resources` is constructed rather than captured — the
    # real call returns text, and this is the one shape with no JSON to capture.
    "ns": Member(
        program="ns-audit",
        script=os.path.join(REPO, "scripts", "ns-audit.sh"),
        runner=("bash",),
        primary="cluster-info",
        clean={"ns": library("ns")["items"]},
        finding={
            "ns": library("ns")["items"]
            + [{"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": UNDECLARED}}],
            "all": [],
            "cm": [],
            "secret": [],
            "pvc": [in_namespace(library("pvc")["items"][0], UNDECLARED)],
            "sa": [],
            "role": [],
            "rolebinding": [],
        },
        finding_name=UNDECLARED,
        empty_read={"ns": []},
        empty_exit=2,
        empty_expects="no namespaces",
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
        # How the member is meant to be run: `uv run --script` for the Python ones (their PEP
        # 723 headers are what provision them), bash for the shell one. Using the declared
        # runner rather than a fixed invocation is what makes the harness member-agnostic.
        return subprocess.run(
            [*member.runner, member.script],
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
        # Not "failed": each member words its own reason ("kubectl … failed" for the Python
        # ones, "no reachable cluster" for the shell one). What they share is that the message
        # says who could not look — which is also what makes interleaved logs readable.
        self.assertTrue(proc.stderr.strip(), "a cannot-run message must say why")
        self.assertTrue(
            proc.stderr.startswith(f"{self.member.program}: "), proc.stderr
        )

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

class StubContract(AuditCase):
    """The test double's own contract, because every other test's honesty rests on it.

    If the stub answered a resource it has no fixture for with an empty list, several tests
    above would still pass — and pass for the wrong reason, because an audit cannot tell "the
    cluster has nothing" from "the double invented nothing". That distinction is what every
    header in this family is written about, so the double keeps it too.
    """

    def test_a_missing_fixture_is_an_error_not_an_empty_cluster(self):
        # Only ns is provided, so pv-audit's first read has nowhere to come from.
        proc = self.run_audit(MEMBERS["pv"], {"ns": library("ns")["items"]})

        self.assertEqual(proc.returncode, 2, proc.stdout)
        self.assertEqual(proc.stdout, "")
        self.assertIn("no fixture for pv", proc.stderr)


class NsAuditContract(SharedContract, AuditCase):
    member = MEMBERS["ns"]

    def test_a_failed_namespace_read_is_exit_2_not_a_finding(self):
        """Found by this test existing, and fixed in ns-audit.sh alongside it.

        The preflight was guarded but the read it guards was not: under `set -e` with
        `pipefail`, a failed `kubectl get ns` aborted the script with kubectl's own status —
        1, which is the code that means "undeclared namespaces found". A broken read read as
        a real finding, which is the exact confusion the family's three codes exist to
        prevent, and which this script's own header records as the reason they exist. The
        same file already guarded its content-count call for that reason; this was the one
        that got missed.
        """
        proc = self.run_audit(self.member, self.member.clean, fail=("ns",))

        self.assertEqual(proc.returncode, 2, proc.stdout)
        self.assertEqual(proc.stdout, "")

    def test_ok_line_names_the_live_count(self):
        """The shape is the shared test's business; this pins what the line has to say.

        The declared count is deliberately NOT asserted: it moves with the repo's app list,
        so pinning it would make this test fail on the day someone adds an app — a false
        alarm about the audit. The live count is DERIVED from the fixture, so retiring an
        app (drop it from ns.json, ADR-0023) needs no second edit here: a hardcoded literal
        was exactly that hidden second edit until 2026-11-13 (glance retirement).
        """
        proc = self.run_audit(self.member, self.member.clean)

        self.assertIn(f"{len(library('ns')['items'])} live namespaces, all accounted for", proc.stdout)

    def test_an_undeclared_namespace_with_contents_needs_a_human(self):
        """One half of the judgement the content count exists for.

        The count is what a reader uses to decide between deleting a namespace and
        investigating it, so both halves of the wording are pinned rather than one.
        """
        proc = self.run_audit(self.member, self.member.finding)

        self.assertIn(UNDECLARED, proc.stderr)
        self.assertIn("resource(s), needs a human", proc.stderr)

    def test_a_custom_resource_in_the_namespace_also_counts(self):
        """The second pass's *effect*, not just its execution.

        The audit counts the built-in kinds first, and only when that comes out zero does it
        ask api-resources for the custom ones and count those too. The debris case below
        proves that pass runs; this proves it counts — a namespace holding only an HTTPRoute
        is not debris, and before that pass existed it reported zero (the script's own comment
        records the verification).
        """
        fixtures = {
            **self.member.finding,
            "pvc": [],  # nothing built-in
            "api-resources": [{"metadata": {"name": CUSTOM_RESOURCE}}],
            CUSTOM_RESOURCE: [in_namespace(library("pvc")["items"][0], UNDECLARED)],
        }

        proc = self.run_audit(self.member, fixtures)

        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertIn("resource(s), needs a human", proc.stderr)

    def test_an_undeclared_namespace_holding_only_defaults_is_called_debris(self):
        """The other half, and the case that exercises the last two call shapes.

        With the built-in kinds coming back empty, the audit asks api-resources for the
        custom ones and counts those too — so this is the only case that drives the
        resource-name list and the per-custom-kind table. Before that second pass existed, a
        namespace holding nothing but an HTTPRoute reported zero and read as debris (the
        script's own comment records the verification), which is exactly the judgement this
        wording carries.
        """
        fixtures = {
            **self.member.finding,
            "pvc": [],  # nothing in it beyond the auto-created defaults
            "api-resources": [{"metadata": {"name": CUSTOM_RESOURCE}}],
            CUSTOM_RESOURCE: [],
        }

        proc = self.run_audit(self.member, fixtures)

        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertIn("no resources (only the auto-created defaults)", proc.stderr)


class PvcAuditContract(SharedContract, AuditCase):
    member = MEMBERS["pvc"]

    def test_ok_line_reports_the_breakdown(self):
        proc = self.run_audit(self.member, self.member.clean)

        self.assertEqual(
            proc.stdout.splitlines(),
            [
                "pvc-audit: OK — 7 PersistentVolumeClaims: 3 applied by Flux, 2 owned by a "
                "controller, 2 from a StatefulSet template, 0 created by remote-agent, 0 kept "
                "by decision, 0 unexplained"
            ],
        )

    def test_agent_managed_claims_have_their_own_bucket(self):
        """ADR-0011's rule, and why it is its own acceptance path rather than a KEEP entry.

        A Ticket PVC is created through the API with `app.kubernetes.io/managed-by:
        remote-agent`, no Flux inventory label, no ownerReferences and no StatefulSet — so
        before this path existed every ticket volume was a finding, and the audit would
        have gone permanently red the first time the system ran. It is counted separately
        because the OK line is the audit's only report that anything was accepted, and
        the mechanism is one a future reader will want to see named.
        """
        ticket = library("pvc")["items"][0]
        ticket = json.loads(json.dumps(ticket))
        ticket["metadata"] = {
            "namespace": "remote-agent",
            "name": "agent-2017fighting-remote-agent-34",
            "labels": {"app.kubernetes.io/managed-by": "remote-agent", "remote-agent/spec": "34"},
            "annotations": {"remote-agent/ticket": "2017fighting/remote-agent#34"},
        }

        proc = self.run_audit(
            self.member,
            {
                "pvc": [ticket],
                "pv": library("pv")["items"],
                "statefulset": library("statefulset")["items"],
            },
        )

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("1 created by remote-agent", proc.stdout)

    def test_a_foreign_managed_by_value_is_still_a_finding(self):
        """The label is matched on key AND value, deliberately.

        Key alone is carried by plenty of objects (cnpg stamps `app.kubernetes.io/
        managed-by` on its own claims), and a prefix or "any value" match would hand
        every in-cluster creator an automatic pass — the failure mode this audit exists
        to prevent. So a claim managed by something we do not know stays unexplained.
        """
        stranger = library("pvc")["items"][0]
        stranger = json.loads(json.dumps(stranger))
        stranger["metadata"] = {
            "namespace": "somewhere",
            "name": "somewhere-else",
            "labels": {"app.kubernetes.io/managed-by": "not-remote-agent"},
        }

        proc = self.run_audit(
            self.member,
            {
                "pvc": [stranger],
                "pv": library("pv")["items"],
                "statefulset": library("statefulset")["items"],
            },
        )

        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertIn("somewhere/somewhere-else", proc.stderr)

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
