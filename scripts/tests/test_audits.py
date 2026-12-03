#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""Contract tests for the audit family: its report contract, and the seven members that answer in it.

pyyaml is declared above because one member is imported IN THIS PROCESS (ns-audit's derivation and
its allow-list, both pure filesystem reads) and that import pulls in the member's own pyyaml. The
member's own runner declares it too — its PEP 723 header — so the two never depend on each other:
the import is the suite's, the run is the member's.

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
kubectl-stub.py provides: the audits reach the cluster only through `kubectl`, in the one shape
that stub serves — a JSON document, because that is what audit_common.kubectl_json asks for and
it is the family's single read verb. The seam tested here is an audit's whole public interface —
the exit code, the single OK line on stdout, and what a finding says on stderr. Nothing inside
any script is touched, so these tests survive a rewrite of the internals.

THE STUB SERVES ONE SHAPE BECAUSE THE FAMILY HAS ONE READ VERB (#334). Until ns-audit became a
Python member, the stub also rendered a jsonpath name list, a `--no-headers` table and a
`cluster-info` preflight — the three shapes bash needed to read the cluster its own way. They
went with it, and that is the point of the ticket rather than a tidiness win: a stub that keeps
answering calls nobody makes is a stub that hides the day one comes back.

SPEGEL-VERIFY IS THE ONE MEMBER WITH A SECOND SEAM, which is why there is a second stub
(talosctl-stub.py). It asserts things about files ON the nodes — `/etc/cri/conf.d/...`, which only
the Talos machine API can read — because nothing in the cluster mounts that directory (the init
container does; the long-running `registry` container deliberately does not). Stubbing both
commands keeps it in this file rather than leaving it as the family's one member whose contract is
only ever checked live, which is precisely the surface its three codes turn on: clean, a node
missing its mirror config (1), and a node that could not be read (2).

EVERY MEMBER IS COVERED, and the shell one is why the coverage became complete. The contract had
three independent implementations, and until this file covered all of them the only *untested* one
was the original the others were copied from — so the tests pinned the copies and left the source
free to drift. ns-audit was last because it could not share the Python helpers: it was a bash
script whose exit helper was a fourth implementation in another language. Covering it found a live
violation of the contract — a failed namespace read exiting 1, i.e. reading as a detection,
because `set -e`/`pipefail` handed kubectl's own status out of the assignment — which is the
argument for the whole file in one example. #334 is the sequel: the member is Python now, stubbed
only at the cluster seam and imported for the derivation, so that bug is unreachable rather than
merely pinned.

A member is a row in MEMBERS plus a subclass that names it and holds whatever that member has
to assert for itself; the shared contract is stated once, in SharedContract, and is never
repeated per member. Collapsing the Python implementations into one was issue #88, and it
happened under these tests.

THE REPORT IS NOW THE FAMILY'S TOO (#450). `audit_common` owns the exit codes AND the report
(`Outcome` + `emit`); a member keeps its reads, returns a `judge`/`render`/`Outcome`, and prints
nothing itself. The two shapes that used to be conventions the assertions below had to police —
"a clean run puts exactly one line on stdout", "a finding puts nothing there" — are now the
type's, so `AuditCommonTest` pins the grammar directly (constructors refuse illegal combinations,
`emit` answers the code) and every member's cases pin the output itself: `fixtures/audit/`
records each member's clean and finding output from the PRE-#450 CLIs, and the shared
`test_the_recorded_clean_and_finding_output_is_unchanged` compares byte for byte. The empty-read
case is deliberately not recorded — #450 unifies its six phrasings to the two family templates,
which is the one output change the refactor is allowed to make.

DELIBERATELY OUT OF SCOPE: whether the invariants are the right ones, and whether the live
cluster satisfies them. The fixtures are a snapshot; `mise run ns-audit` / `pv-audit` /
`va-audit` / `pvc-audit` are what answer those. What is *not* out of scope is the contract they
all answer in — exit codes, which stream carries what, and whether a finding names its object —
and that is what every assertion below is about.

Usage:   uv run --script scripts/tests/test_audits.py        (also run by validate.sh)
Fixtures: scripts/tests/fixtures/README.md says where they came from and how to refresh.
"""

import contextlib
import dataclasses
import importlib.util
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import datetime, timezone

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(TESTS_DIR))
SCRIPTS = os.path.join(REPO, "scripts")
# ns-audit imports audit_common, and the in-process cases below import ns-audit — exactly as
# test_lint.py puts scripts/ on the path to reach the lint's modules.
sys.path.insert(0, SCRIPTS)
import audit_common  # noqa: E402
STUB = os.path.join(TESTS_DIR, "kubectl-stub.py")
# The machine-API double, for the one member that reads files on the nodes. See this file's
# header for why it exists instead of leaving that member's contract unverified offline.
TALOS_STUB = os.path.join(TESTS_DIR, "talosctl-stub.py")
FIXTURES = os.path.join(TESTS_DIR, "fixtures")
# The recorded clean/finding output of every member (#450). Captured from the PRE-change CLIs,
# so the parity claim in the shared contract is a real before/after rather than a snapshot of
# whatever the rewrite happened to print. `UPDATE_GOLDEN=1` re-records them on purpose.
GOLDEN = os.path.join(FIXTURES, "audit")
UPDATE_GOLDEN = bool(os.environ.get("UPDATE_GOLDEN"))


def _git_env() -> dict[str, str]:
    """This process's environment minus git's repo-override variables.

    Same cure as test_lint.py's `_hermetic_git_env`, stated there in full: git
    exports GIT_DIR (and friends) to hooks, so when this suite runs inside the
    pre-push hook (`git push` -> lefthook -> validate.sh -> here), an inherited
    GIT_DIR outranks every `-C` below and the fixtures' writes land in the REAL
    index. Dropped here too because these fixtures `git init` their own trees —
    the audits' derivation has read the index since #334/#330 aligned it with
    the lint.
    """
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}

# spegel-verify's two node-side files, and clean contents for them. `{{NODE}}` is the talosctl
# stub's substitution: the real hosts.toml names the node's OWN address, so a fixture that
# hardcoded one node would be a fixture no other node could pass — and "names a peer" is the
# finding case below, not the clean one.
SPEGEL_HOSTS = "/etc/cri/conf.d/hosts/_default/hosts.toml"
SPEGEL_CRI = "/etc/cri/conf.d/cri.toml"
SPEGEL_NODE_FILES = {
    SPEGEL_HOSTS: "[host.'http://{{NODE}}:30020']\ncapabilities = ['pull', 'resolve']\ndial_timeout = '200ms'\n",
    SPEGEL_CRI: (
        "version = 3\n"
        "[plugins.'io.containerd.cri.v1.images']\n"
        "  discard_unpacked_layers = false\n"
        "  [plugins.'io.containerd.cri.v1.images'.registry]\n"
        "    config_path = '/etc/cri/conf.d/hosts'\n"
    ),
}


def library(resource: str) -> dict:
    """The captured fixture for a resource, as the kubectl list envelope."""
    with open(os.path.join(FIXTURES, f"{resource}.json"), encoding="utf-8") as fh:
        return json.load(fh)


def fixtures_for(*resources: str) -> dict:
    """Fixture sets by resource name, for a case that is clean by construction."""
    return {r: library(r)["items"] for r in resources}


def golden_path(member: "Member", case: str) -> str:
    """Where one member's recorded output for one case lives (`fixtures/audit/<program>/`)."""
    return os.path.join(GOLDEN, member.program, f"{case}.json")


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


# The mirror-era prefixes and the upstreams they stood in for, from the live #267
# inventory — the mapping the pod fixture's clean case needs, because the capture
# predates the wash and every retired reference in it is real. It is a fact about
# how the mirror was laid out (ADR-0026: host-rooted path prefixes per upstream),
# not a fact about the audit, which is why it lives here rather than in the script.
MIRROR_PREFIXES = {
    "harbor.example.com:8443/quay/": "quay.io/",
    "harbor.example.com:8443/dockerio/": "docker.io/",
    "harbor.example.com:8443/ghcr/": "ghcr.io/",
    "harbor.example.com:8443/k8s/": "registry.k8s.io/",
}


def upstreamed(objs: list) -> list:
    """Captured pods with their retired references rewritten to the upstream names.

    The wash #267 exists to make real, applied per controller until the live pods
    match it; this is the same edit on the fixture, so the clean case stays a
    captured *shape* (real pod names, real container lists) rather than a
    hand-written pod. Post-wash pods captured since (authelia, with its
    quay.io-injected k8tz init) already look exactly like this.
    """
    out = []
    for obj in objs:
        obj = json.loads(json.dumps(obj))
        for cls in ("initContainers", "containers", "ephemeralContainers"):
            for c in obj.get("spec", {}).get(cls, []) or []:
                for mirror, upstream in MIRROR_PREFIXES.items():
                    if mirror in c["image"]:
                        c["image"] = c["image"].replace(mirror, upstream)
        out.append(obj)
    return out


def with_ephemeral(obj: dict, image: str) -> dict:
    """A captured pod plus one ephemeral container, the class no live pod here has.

    Derived, not captured: ephemeral containers are created ad hoc by kubectl debug
    and none existed at capture time, so no capture can carry the shape. The fields
    are the two image-audit reads (name, image); a real ephemeral container carries
    more, but the audit's contract is about the image walk, not the container class
    schema. `in_namespace` is the same deal for the namespace audit's cases.
    """
    obj = json.loads(json.dumps(obj))
    obj["spec"].setdefault("ephemeralContainers", []).append({"name": "debugger", "image": image})
    return obj


# A namespace name nothing in this repo declares and nothing allow-lists, so the namespace
# audit has to report it. Deliberately one no real cluster would have, so a fixture that ever
# gains it is a mistake rather than a coincidence.
UNDECLARED = "zz-audit-test-declared-nowhere"

# The two renders render-namespace-check's clean and finding cases are about: the same object,
# once with the field it exists to require and once without. Written as files (the member's
# subject is a directory), so they are deliberately not captured fixtures — a render is
# constructed by kustomize, and the shape under test is exactly `metadata.namespace` being
# present or absent.
RNS_NAMESPACED = """\
apiVersion: v1
kind: ConfigMap
metadata:
  name: whoami
  namespace: whoami
"""
RNS_UNNAMESPACED = """\
apiVersion: v1
kind: ConfigMap
metadata:
  name: whoami
"""

# A custom resource kind for the namespace audit's second pass: it counts the built-in kinds
# first, and only if that comes out zero does it ask the API what else exists. Any namespaced
# custom kind would do; a Gateway API route is one this cluster really has, so the shape is not
# invented. Dotted `<plural>.<group>`, the form `kubectl api-resources -o name` prints and
# `kubectl get` accepts. See the member's own test for why that path needs exercising.
CUSTOM_RESOURCE = "httproutes.gateway.networking.k8s.io"


def api_resources(*qualified: str) -> dict:
    """An APIResourceList naming those resources, as `kubectl api-resources -o json` returns it.

    Constructed rather than captured, and in the shape the real call actually returns: until #334
    the stub answered a name list, because that is the text the bash member parsed, and the
    family's read verb cannot parse text. Arguments are QUALIFIED names (`pods`,
    `httproutes.gateway.networking.k8s.io`) and are split into the two fields the document really
    carries — `name` is the bare plural, `group` the API group, and the qualified form exists only
    in `-o name`'s text. Getting that wrong is not cosmetic: `pods` and `pods.metrics.k8s.io`
    share a bare `name`, so a fixture that conflated them would hide the bug this shape prevents.
    It is a whole DOCUMENT rather than a list of objects — which is why `run_audit` writes a dict
    fixture verbatim and wraps only a list.
    """
    entries = []
    for name in qualified:
        plural, _, group = name.partition(".")
        entries.append(
            {"name": plural, "namespaced": True, "kind": plural.capitalize(), **({"group": group} if group else {})}
        )
    return {"kind": "APIResourceList", "apiVersion": "v1", "groupVersion": "", "resources": entries}


@dataclass(frozen=True, kw_only=True)
class Member:
    """One audit, plus everything the shared contract needs to exercise it.

    This row plus a `class X(SharedContract, AuditCase): member = MEMBERS["x"]` line is all a
    new member costs, unless it also has behaviour of its own to assert — which is the point
    of the table: the contract is stated once, and a member's own rules live in its own
    class rather than in the shared one.

    Fields, all of which a member must supply except `runner`, `talos` and `empty_expects`:
      program       the prefix its messages carry, e.g. "pv-audit"
      script        the file to run
      runner        how to run it — defaulted to `uv run --script`, which is how `mise` runs
                    every member. Kept as a field rather than inlined because it is the one thing
                    a member could need to differ on, and until #334 one did (`bash`, for
                    ns-audit); the override went with the bash script, so no row sets it today
      primary       the call whose failure stands for "the cluster is unreachable"
      clean         fixtures for a cluster it must call clean
      finding       fixtures for a cluster it must report on
      finding_name  something that finding must name, i.e. the object it is about
      empty_read    fixtures whose read comes back empty
      empty_exit    1 or 2: what it does instead of reporting clean — see the shared
                    empty-read test for why both answers are correct for some member
      empty_expects wording its stderr must carry in that case ("" to assert nothing)
      file_based    True for a member whose subject is a DIRECTORY rather than the cluster
                    (render-namespace-check): `clean`/`finding`/`empty_read` are then a file
                    map, path -> contents, written under the case's renders directory
      args          extra argv after the script; `{renders}` expands to that directory
      talos         node-side files, path -> contents, for the one member that reads through the
                    Talos machine API; `{{NODE}}` in the contents is the node's address, and a
                    path left out is a file that is not there (a finding, not an error)
      talos_finding the node-side files for the `finding` case when they differ from `talos`
                    (a file whose absence IS the finding), else None to reuse `talos`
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
    file_based: bool = False
    args: tuple[str, ...] = ()
    talos: dict = dataclass_field(default_factory=dict)
    talos_finding: dict = None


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
    # image-audit (#267). The one member whose capture IS its finding case: the pod
    # fixture predates the live wash, so every retired reference in it is a real #267
    # finding and the finding case is the capture verbatim. The clean case is the same
    # capture with those refs rewritten to the upstreams the mirror stood in for
    # (upstreamed()) — the wash, applied to the fixture — minus one deliberate
    # exception: the Succeeded vaultwarden pod keeps its retired refs, because a
    # terminated pod's frozen spec must not be a finding and the clean case is where
    # that guard is proven rather than assumed (see the member's own test for it).
    "image": Member(
        program="image-audit",
        script=os.path.join(REPO, "scripts", "image-audit.py"),
        primary="pods",
        clean={
            "pods": upstreamed(
                [p for p in library("pods")["items"] if p["status"]["phase"] == "Running"]
            )
            + [p for p in library("pods")["items"] if p["status"]["phase"] != "Running"],
        },
        finding={"pods": library("pods")["items"]},
        finding_name="truenas-csi/truenas-csi-node-dxg6m/csi-node",
        empty_read={"pods": []},
        empty_exit=2,
        empty_expects="no pods",
    ),
    # ns-audit (#74, #334). The original of the family, and the last to become a Python
    # member: it was bash, reinstating the contract by hand, until #334 gave it the same
    # single read verb as the rest (audit_common.kubectl_json) and made its derivation
    # importable. `primary` is therefore the namespaces read itself — there is no
    # `cluster-info` preflight any more, because the read IS the reachability test and its
    # failure already says "could not look".
    #
    # Its `finding` case carries a namespace nothing declares plus the built-in kinds a
    # namespace's contents are counted from: the count is what the audit uses to tell debris
    # from something needing a human, so the fixtures for those kinds are the INPUT to that
    # judgement, not decoration.
    "ns": Member(
        program="ns-audit",
        script=os.path.join(REPO, "scripts", "ns-audit.py"),
        primary="ns",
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
    # spegel-verify (#239). The only member that reads the nodes, so the only one with `talos`
    # fixtures, and the only one whose subject is a file rather than an object: peer image
    # distribution is silently off when that file is missing, because mirror misses fall back
    # upstream by design — the shaped-like-a-healthy-system trap ADR-0027 D5 is about.
    #
    # Its clean case is the captured cluster (nodes.json + daemonset.json) plus the two node
    # files as they actually read on a configured node. Its finding case drops hosts.toml — the
    # exact 2026-11-13 state, when Talos's CRI config controller pruned the directory and every
    # pull went over the WAN — which is why this member also carries `talos_finding`: for it the
    # missing file IS the finding, and no fixture set on the cluster side can express that.
    "spegel": Member(
        program="spegel-verify",
        script=os.path.join(REPO, "scripts", "spegel-verify.py"),
        primary="nodes",
        clean=fixtures_for("nodes", "daemonset"),
        finding=fixtures_for("nodes", "daemonset"),
        finding_name="home-cp-0",
        empty_read={"nodes": [], "daemonset": library("daemonset")["items"]},
        empty_exit=2,
        empty_expects="no nodes",
        talos=SPEGEL_NODE_FILES,
        talos_finding={SPEGEL_CRI: SPEGEL_NODE_FILES[SPEGEL_CRI]},
    ),
    # render-namespace-check (#450). The one member whose subject is a DIRECTORY, not the
    # cluster: its cases are files (`file_based`) and its argv carries `{renders}`. It joins
    # MEMBERS so the one shared contract — the three codes, the single OK line, stdout kept
    # clean — runs over it too; `run_blind` is overridden below because its "could not look"
    # is a missing directory, which no kubectl stub can produce.
    "rns": Member(
        program="render-namespace-check",
        script=os.path.join(REPO, "scripts", "render-namespace-check.py"),
        primary="renders",
        file_based=True,
        args=("{renders}",),
        clean={"001__apps__whoami.yaml": RNS_NAMESPACED},
        finding={"001__apps__whoami.yaml": RNS_UNNAMESPACED},
        finding_name="whoami",
        empty_read={},
        empty_exit=2,
        empty_expects="no renders",
    ),
}


class AuditCase(unittest.TestCase):
    """A cluster made of fixtures, and one audit run against it."""

    maxDiff = None

    def run_audit(
        self,
        member: Member,
        fixtures: dict,
        fail: tuple[str, ...] = (),
        talos: dict = None,
        args: tuple[str, ...] | None = None,
    ):
        """Run one audit with a stubbed kubectl (and talosctl). Returns the CompletedProcess.

        Takes the member rather than its name so a caller cannot run one audit against
        another's fixtures — the two travel together everywhere else.

        `fixtures` maps a resource name to a LIST of objects — written as the `List` envelope the
        stub reads — or to a whole DOCUMENT (a dict), which is written verbatim. The second form
        exists for `api-resources`: `kubectl api-resources -o json` returns an APIResourceList, not
        a List, and pretending otherwise would make the fixture a shape no cluster produces. Only
        the resources a case actually provides get written, so an audit reaching for anything else
        fails through the stub rather than silently reading a default.

        `talos` overrides `member.talos` for a case that needs different node-side files;
        pass `{}` for "these files are not on the node", which is the finding this member
        exists for. `{{NODE}}` in the contents is replaced by the stub with the `-n` address.
        """
        tmp = tempfile.mkdtemp(prefix="audit-test-")
        self.addCleanup(shutil.rmtree, tmp, True)

        bindir = os.path.join(tmp, "bin")
        fixture_dir = os.path.join(tmp, "fixtures")
        talos_dir = os.path.join(tmp, "talos-files")
        renders_dir = os.path.join(tmp, "renders")
        os.makedirs(bindir)
        os.makedirs(fixture_dir)
        os.makedirs(talos_dir)
        os.makedirs(renders_dir)
        kubectl = os.path.join(bindir, "kubectl")
        shutil.copyfile(STUB, kubectl)
        os.chmod(kubectl, 0o755)
        # Installed for every member, not just the one that uses it: a member reaching for
        # the machine API without declaring a fixture should fail loudly through the stub,
        # never fall through to a real talosctl and a real node.
        talosctl = os.path.join(bindir, "talosctl")
        shutil.copyfile(TALOS_STUB, talosctl)
        os.chmod(talosctl, 0o755)

        if member.file_based:
            # A directory-shaped subject: the keys are file names and the values their
            # contents, written under the directory `{renders}` names in the member's argv.
            for rel, body in fixtures.items():
                target = os.path.join(renders_dir, rel)
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with open(target, "w", encoding="utf-8") as fh:
                    fh.write(textwrap.dedent(body))
        else:
            for resource, objects in fixtures.items():
                payload = (
                    objects
                    if isinstance(objects, dict)
                    else {"apiVersion": "v1", "kind": "List", "items": objects}
                )
                with open(os.path.join(fixture_dir, f"{resource}.json"), "w", encoding="utf-8") as fh:
                    json.dump(payload, fh)

        for path, contents in (member.talos if talos is None else talos).items():
            name = path.strip("/").replace("/", "__")
            with open(os.path.join(talos_dir, name), "w", encoding="utf-8") as fh:
                fh.write(contents)

        env = dict(os.environ)
        env["PATH"] = bindir + os.pathsep + env["PATH"]
        env["STUB_FIXTURES"] = fixture_dir
        env["STUB_FILES"] = talos_dir
        # One switch for both stubs: a resource name (kubectl) or a node address (talosctl).
        env["STUB_FAIL"] = ",".join(fail)
        # How the member is meant to be run: `uv run --script`, from its row, because that is how
        # `mise run <audit>` runs it and the member's PEP 723 header is what provisions anything it
        # imports. A field rather than an inline constant because that is the one thing a member
        # could legitimately differ on — and until #334 one did (`bash`).
        extra = [
            a.replace("{renders}", renders_dir)
            for a in (member.args if args is None else args)
        ]
        return subprocess.run(
            [*member.runner, member.script, *extra],
            capture_output=True,
            text=True,
            env=env,
            cwd=REPO,
            check=False,
        )

    def run_blind(self, member: Member):
        """A run that can only answer "could not look" — the member's own way of failing.

        The base is a stub failure of the member's `primary` read, which is how every cluster
        reader breaks. A member with no cluster read overrides this: render-namespace-check's
        "could not look" is a missing directory, which no kubectl stub can produce.
        """
        return self.run_audit(member, member.clean, fail=(member.primary,))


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
        proc = self.run_audit(self.member, self.member.finding, talos=self.member.talos_finding)

        # 1, not 2: the whole point of the split is that "found something" and "could not
        # look" are different answers, and this is the half that says it found something.
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(proc.stdout, "", "a finding must not leak onto stdout")
        self.assertIn(self.member.finding_name, proc.stderr)

    def test_an_unreachable_cluster_is_exit_2_not_a_finding(self):
        proc = self.run_blind(self.member)

        self.assertEqual(proc.returncode, 2, proc.stdout)
        self.assertEqual(proc.stdout, "")
        # Not "failed": each member words its own reason ("kubectl … failed", "cannot read
        # node …"). What they share is that the message says who could not look — which is also
        # what makes interleaved logs readable.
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

    def test_the_recorded_clean_and_finding_output_is_unchanged(self):
        """Byte-parity with the pre-#450 CLIs, per member, on the two cases that print.

        The empty-read case is deliberately NOT recorded: #450 unifies its six phrasings to the
        two family templates, which is the one output change the refactor is allowed to make.
        Everything else — the OK line, every finding, every detail block, the order they print
        in — must be what the CLI printed before, or the "same verdicts, one protocol" claim is
        false. Re-record with `UPDATE_GOLDEN=1`, in a change that says why.
        """
        for case in ("clean", "finding"):
            fixtures = getattr(self.member, case)
            talos = self.member.talos_finding if case == "finding" else None
            proc = self.run_audit(self.member, fixtures, talos=talos)
            recorded = {"exit": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}
            path = golden_path(self.member, case)
            if UPDATE_GOLDEN:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "w", encoding="utf-8") as fh:
                    # oxfmt's JSON shape, so a re-capture lands formatter-clean.
                    json.dump(recorded, fh, indent=2, sort_keys=True)
                    fh.write("\n")
                continue
            with open(path, encoding="utf-8") as fh:
                expected = json.load(fh)
            self.assertEqual(recorded, expected, f"{self.member.program}: {case} output moved")


class PvAuditContract(SharedContract, AuditCase):
    member = MEMBERS["pv"]

    def test_ok_line_reports_the_breakdown(self):
        proc = self.run_audit(self.member, self.member.clean)

        self.assertEqual(
            proc.stdout.splitlines(),
            [
                "pv-audit: OK — 9 PersistentVolumes, 9 in use, 0 declared-but-unclaimed, "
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

    def test_the_member_reaches_the_cluster_only_through_the_shared_read_verb(self):
        pv = load_pv_audit()
        import audit_common

        self.assertIs(pv.kubectl_json, audit_common.kubectl_json)
        self.assertFalse(hasattr(pv, "subprocess"), "pv-audit must not reach anything but kubectl_json")

    def test_an_empty_derivation_is_a_broken_script_not_a_clean_cluster(self):
        pv = load_pv_audit()

        def no_read(*args):
            raise AssertionError("a blank derivation must not read the cluster")

        pv.declared_pv_names = lambda root=None: set()
        pv.kubectl_json = no_read
        try:
            with in_process() as (out, err):
                rc = audit_common.run_cli(pv.PROGRAM, pv.main)
        finally:
            del pv.declared_pv_names
            del pv.kubectl_json

        self.assertEqual(rc, 2)
        self.assertEqual(out.getvalue(), "", "could-not-look must never print OK")
        self.assertIn("this script is broken, not the cluster", err.getvalue())
        self.assertTrue(err.getvalue().startswith("pv-audit: "), err.getvalue())

    def test_an_unreadable_index_is_exit_2_not_a_finding(self):
        pv = load_pv_audit()
        orig_declared = pv.declared_pv_names
        with tempfile.TemporaryDirectory() as plain:
            pv.declared_pv_names = lambda root=plain: orig_declared(root)
            try:
                with in_process() as (out, err):
                    rc = audit_common.run_cli(pv.PROGRAM, pv.main)
            finally:
                pv.declared_pv_names = orig_declared

        self.assertEqual(rc, 2)
        self.assertEqual(out.getvalue(), "", "could-not-look must never print OK")
        self.assertIn("git's index", err.getvalue())
        self.assertTrue(err.getvalue().startswith("pv-audit: "), err.getvalue())


class VaAuditContract(SharedContract, AuditCase):
    member = MEMBERS["va"]

    def test_clean_cluster_reports_the_counts(self):
        proc = self.run_audit(self.member, self.member.clean)

        self.assertEqual(
            proc.stdout.splitlines(),
            ["va-audit: OK — 5 VolumeAttachments: no dangling PersistentVolume reference, no stuck detach"],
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

class SpegelVerifyContract(SharedContract, AuditCase):
    member = MEMBERS["spegel"]

    def test_ok_line_names_every_node_and_both_halves(self):
        """The line has to say what was verified, because that is the whole output.

        Derived from the fixture rather than hardcoded: the node set is a fact about the
        cluster (three today), and pinning a literal would fail on the day a node is added —
        a false alarm about the check rather than about the cluster.
        """
        addresses = [
            a["address"] for n in library("nodes")["items"] for a in n["status"]["addresses"] if a["type"] == "InternalIP"
        ]

        proc = self.run_audit(self.member, self.member.clean)

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(proc.stdout.splitlines()), 1, proc.stdout)
        for address in addresses:
            self.assertIn(address, proc.stdout)
        self.assertIn("cri.toml keeps unpacked layers", proc.stdout)
        self.assertIn("spegel/spegel ready", proc.stdout)

    def test_a_missing_mirror_config_is_a_finding_that_says_how_to_recover(self):
        """The 2026-11-13 state, and the minimum a reader needs to undo it.

        Two things are pinned beyond the shared contract: that the finding names the file and
        the node (a bare "not configured" would not tell a reader where to look), and that
        the recovery is printed — recreating the pods re-runs the init container, which is the
        one action that restores the file until the native mirror config owns it.
        """
        proc = self.run_audit(self.member, self.member.clean, talos=self.member.talos_finding)

        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(proc.stdout, "", "a finding must not leak onto stdout")
        self.assertIn(SPEGEL_HOSTS, proc.stderr)
        self.assertIn("home-cp-0:", proc.stderr)
        self.assertIn("rollout restart ds/spegel", proc.stderr)
        self.assertIn("do not hand-write the file", proc.stderr)

    def test_an_endpoint_naming_a_peer_is_not_a_clean_node(self):
        """The leg a bare "does the file exist" check would miss.

        A hosts.toml naming another node's address is as wrong as none at all: the pull leaves
        this node and, if that peer is down, falls back to the WAN — the exact silent
        degradation, with a file in place to make it look configured.
        """
        peer = {SPEGEL_HOSTS: "[host.'http://192.168.9.99:30020']\ncapabilities = ['pull', 'resolve']\n"}

        proc = self.run_audit(self.member, self.member.clean, talos={**self.member.talos, **peer})

        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("does not name http://", proc.stderr)

    def test_losing_the_unpacked_layer_flip_is_a_finding(self):
        """ADR-0027 C1's precondition, which reads as a healthy mirror until Spegel is restarted.

        With `discard_unpacked_layers = true` the mirror config is fine and the DaemonSet is
        ready — Spegel simply cannot serve what the node no longer keeps, so containment
        depends on noticing the flip rather than on any pull failing.
        """
        flipped = {
            SPEGEL_HOSTS: self.member.talos[SPEGEL_HOSTS],
            SPEGEL_CRI: self.member.talos[SPEGEL_CRI].replace(
                "discard_unpacked_layers = false", "discard_unpacked_layers = true"
            ),
        }

        proc = self.run_audit(self.member, self.member.clean, talos=flipped)

        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("discard_unpacked_layers", proc.stderr)
        self.assertIn("false", proc.stderr)

    def test_a_config_path_pointing_somewhere_else_is_a_finding(self):
        """The assertion above is only meaningful if containerd reads that directory.

        If config_path moves (a Talos default change, a customization edit), the file check
        would go on passing over a path nothing consults — the shape of a check that reports
        clean about the wrong object.
        """
        moved = {
            SPEGEL_HOSTS: self.member.talos[SPEGEL_HOSTS],
            SPEGEL_CRI: self.member.talos[SPEGEL_CRI].replace(
                "config_path = '/etc/cri/conf.d/hosts'", "config_path = '/etc/containerd/certs.d'"
            ),
        }

        proc = self.run_audit(self.member, self.member.clean, talos=moved)

        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("config_path", proc.stderr)

    def test_a_daemonset_that_is_not_ready_is_a_finding(self):
        """The other half of "peer distribution works": the pod behind the NodePort.

        Configured nodes with a Spegel pod missing from one of them fall back to the WAN just
        as quietly as an unconfigured node — which is why the two live in one check.
        """
        daemonsets = json.loads(json.dumps(library("daemonset")["items"]))
        daemonsets[0]["status"]["numberReady"] = 2

        proc = self.run_audit(self.member, {"nodes": library("nodes")["items"], "daemonset": daemonsets})

        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("2/3 ready", proc.stderr)

    def test_a_missing_daemonset_is_a_finding_not_a_broken_read(self):
        """Declared in infrastructure/spegel/, so absent from the API is drift (ADR-0016).

        The shared empty-read rule ("never report clean over nothing") pushes the other way,
        and this is where the two meet: an API that answers, in a namespace that exists, with
        no Spegel DaemonSet is reporting a removal — not a read that failed.
        """
        proc = self.run_audit(self.member, {"nodes": library("nodes")["items"], "daemonset": []})

        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("no such DaemonSet", proc.stderr)

    def test_an_unreachable_node_is_exit_2_not_a_finding(self):
        """The distinction this member's whole contract turns on.

        A node the machine API cannot reach has NOT been observed to be unconfigured — those
        are different answers, and folding them together is exactly the regression the
        family's three codes were split to prevent (see audit_common.py). The run is not
        wasted: whatever the readable nodes said is printed before the exit code.
        """
        proc = self.run_audit(self.member, self.member.clean, fail=("192.168.9.11",))

        self.assertEqual(proc.returncode, 2, proc.stdout)
        self.assertEqual(proc.stdout, "", "could-not-look must never print OK")
        self.assertIn("cannot read", proc.stderr)
        self.assertIn("192.168.9.11", proc.stderr)

    def test_a_node_without_an_internal_ip_is_exit_2(self):
        """An unaddressable node cannot be verified, and must not be skipped into a green run."""
        nodes = json.loads(json.dumps(library("nodes")["items"]))
        nodes[0]["status"]["addresses"] = [a for a in nodes[0]["status"]["addresses"] if a["type"] != "InternalIP"]

        proc = self.run_audit(self.member, {"nodes": nodes, "daemonset": library("daemonset")["items"]})

        self.assertEqual(proc.returncode, 2, proc.stdout)
        self.assertEqual(proc.stdout, "")
        self.assertIn("no InternalIP", proc.stderr)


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

    def test_a_rendering_nobody_asks_for_is_refused_by_name(self):
        """The stub serves `-o json` and nothing else, because that is what the family reads.

        A jsonpath name list and a `--no-headers` table were reasonable to serve while ns-audit was
        bash (#334 removed them with the script). Keeping them would be worse than useless: a
        member that reached for one would keep passing its contract tests while reading the cluster
        by a path audit_common does not own — i.e. exactly the split this family has spent three
        tickets collapsing. A loud refusal is what makes such a member fail instead.
        """
        # Both fixtures present, so each call reaches the rendering check rather than the
        # missing-fixture one — otherwise this case would pass on the stub's other refusal.
        with self.stub_fixtures({"ns": library("ns")["items"], "all": []}) as fixtures:
            for argv in (
                ["get", "ns", "-o", "jsonpath={.items[*].metadata.name}"],
                ["get", "all", "--no-headers"],
            ):
                with self.subTest(argv=argv):
                    stub = self.run_stub(fixtures, *argv)
                    self.assertEqual(stub.returncode, 1, stub.stdout)
                    self.assertEqual(stub.stdout, "")
                    self.assertIn("kubectl-stub: no output mode", stub.stderr)

    def test_api_resources_is_served_as_the_document_the_real_call_returns(self):
        """Not a name list: `kubectl api-resources -o json` returns an APIResourceList.

        Until #334 the stub rendered `-o name`'s text, which is what the bash member parsed. A
        caller reading through kubectl_json would get a JSONDecodeError instead, so this pins the
        shape: the document parses, and it carries the two fields the namespace audit uses.
        """
        listing = api_resources(CUSTOM_RESOURCE)
        with self.stub_fixtures({"api-resources": listing}) as fixtures:
            stub = self.run_stub(fixtures, "api-resources", "--verbs=list", "--namespaced", "-o", "json")

        self.assertEqual(stub.returncode, 0, stub.stderr)
        self.assertEqual(json.loads(stub.stdout), listing)

    @contextlib.contextmanager
    def stub_fixtures(self, fixtures: dict):
        """A fixture directory for a call made straight at the stub, rather than through an audit.

        The cases above go through `run_audit`, which is the seam that matters; these two are about
        the double itself, so they call it the way a member would — on PATH, with a fixture
        directory — without a member in front of it to blur what failed.
        """
        tmp = tempfile.mkdtemp(prefix="stub-test-")
        self.addCleanup(shutil.rmtree, tmp, True)
        for resource, objects in fixtures.items():
            with open(os.path.join(tmp, f"{resource}.json"), "w", encoding="utf-8") as fh:
                json.dump(objects if isinstance(objects, dict) else {"items": objects}, fh)
        yield tmp

    def run_stub(self, fixtures: str, *argv: str):
        return subprocess.run(
            [sys.executable, STUB, *argv],
            capture_output=True,
            text=True,
            env={**os.environ, "STUB_FIXTURES": fixtures},
            check=False,
        )


NS_AUDIT = os.path.join(SCRIPTS, "ns-audit.py")
PV_AUDIT = os.path.join(SCRIPTS, "pv-audit.py")
NTFY = os.path.join(SCRIPTS, "ntfy-credentials-check.py")
LANCACHE = os.path.join(SCRIPTS, "lancache-zones.py")


def _load_audit(name: str, path: str):
    """Load an audit PEP 723 script as a module so its offline seam is directly testable."""
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def load_ns_audit():
    """ns-audit as a module, for the rules its CLI cannot state (its own seam).

    importlib rather than a package import: `scripts/ns-audit.py` is a PEP 723 script run by
    `uv run --script`, not a module in a package, and `SCRIPTS` is already on sys.path above so
    its `audit_common` import resolves. The reason is the same one the audit contracts
    share: one seam reads the tree (pure, offline, no cluster) and one reads
    the cluster, so the first can be asserted directly instead of through a subprocess.

    The module's own `program_name()` derives the prefix from sys.argv[0], so an in-process run
    would report as "test_audits" — a case that asserts a message prefix must therefore patch
    argv[0], which `in_process()` below does once for every case that calls the entry point.
    """
    return _load_audit("ns_audit", NS_AUDIT)


def load_pv_audit():
    """pv-audit as a module, exposing its offline git-index PV derivation seam."""
    return _load_audit("pv_audit", PV_AUDIT)


def load_ntfy():
    """ntfy-credentials-check as a module: its rules are pure, its reads are not.

    The member joined the family on 2026-12-02 — it needs no cluster, so the whole point of
    importing it is that its judgement (`problems`) and its answers (skip / found / refusal)
    are reachable without a `sops` binary, an age key or a committed ciphertext.
    """
    return _load_audit("ntfy_credentials_check", NTFY)


def load_lancache():
    """lancache-zones as a module, exposing pure `judge()`, `render()`, and `parse_corefile()`."""
    return _load_audit("lancache_zones", LANCACHE)


@contextlib.contextmanager
def in_process():
    """Capture stdout/stderr while calling an audit in-process through `audit_common.run_cli`."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        yield out, err


class _GitCheckoutCase(unittest.TestCase):
    """Shared temporary git-checkout harness for offline audit derivation tests."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)
        # A CHECKOUT, not a directory: derivations read what git is tracking (the index —
        # the same file source as the lint's, #330), so a temporary tree that is not a git
        # repository has no index and is cannot-run. `git init` is enough; no commit is made
        # (it would need a configured identity), and `write()` stages what it wrote.
        subprocess.run(
            ["git", "init", "-q", str(self.root)], check=True, capture_output=True, env=_git_env()
        )

    def stage(self, *rels: str) -> None:
        """`git add` paths (or `-A`): the index is the file set the derivation reads."""
        args = ["git", "-C", str(self.root), "add"] + (list(rels) if rels else ["-A"])
        subprocess.run(args, check=True, capture_output=True, env=_git_env())

    def unstage(self, rel: str) -> None:
        """`git rm --cached`: the file stays on disk and leaves the index."""
        subprocess.run(
            ["git", "-C", str(self.root), "rm", "-q", "--cached", rel],
            check=True,
            capture_output=True,
            env=_git_env(),
        )

    def write(self, rel: str, body: str, stage: bool = True) -> None:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(body), encoding="utf-8")
        if stage:
            self.stage(rel)


class NsAuditDerivation(_GitCheckoutCase):
    """The offline half: which namespaces this repo DECLARES, and which are allow-listed.

    This is the seam #334 exists to create. The bash member derived the declared set in a python
    heredoc and handed it to the shell as a space-delimited string, so the only thing a test could
    assert about the derivation was what the finished audit printed — and the allow-list was a
    string whose reasons were prose. Both halves are callable here: `declared_namespaces(root)`
    over a temporary tree, and `ALLOW` as data.

    The temporary trees are minimal on purpose. Each case writes the smallest shape that answers
    its question, because the derivation's whole job is "notice a declaration wherever it lives",
    and a fixture copied from the real tree would test this checkout rather than the rule.
    """

    def setUp(self):
        super().setUp()
        self.ns = load_ns_audit()
        # Every temporary tree carries a registry, because every real tree does: this repo's
        # registry is a tracked file, and its absence means "this is not the repo this audit
        # knows", which the derivation reports as a broken run rather than as every app an orphan.
        # The cases that are not about the registry get the empty one so they test one thing.
        self.write_registry()

    def write_registry(self, *rows: str) -> None:
        """A minimal App Registry with those rows, or none.

        Written as one literal rather than through dedent, because the rows are interpolated and
        dedent only strips a block's common prefix — a generated row at the wrong indent would
        parse as a different document and fail the case for a reason it is not about.
        """
        inputs = "".join(f"    - name: {row}\n      path: apps/{row}\n" for row in rows)
        (self.root / "clusters" / "home").mkdir(parents=True, exist_ok=True)
        (self.root / "clusters" / "home" / "app-registry.yaml").write_text(
            "apiVersion: fluxcd.controlplane.io/v1\n"
            "kind: ResourceSet\n"
            "metadata:\n"
            "  name: app-registry\n"
            "spec:\n"
            "  inputs:\n" + inputs + "  steps: []\n",
            encoding="utf-8",
        )
        self.stage("clusters/home/app-registry.yaml")

    def test_a_namespace_document_anywhere_in_the_manifest_trees_is_a_declaration(self):
        """Found by what a manifest SAYS, not by its filename — lint's own rule for this kind.

        Two of the repo's protected namespaces are not `namespace.yaml` at all (truenas-csi is
        declared inside the storage driver's manifest, networking beside the edge component), so a
        derivation keyed on a conventional filename would have missed both.
        """
        self.write("apps/somewhere/namespace.yaml", "apiVersion: v1\nkind: Namespace\nmetadata:\n  name: from-its-own-file\n")
        self.write(
            "infrastructure/storage/driver.yaml",
            """\
            apiVersion: v1
            kind: Namespace
            metadata:
              name: beside-its-driver
            ---
            apiVersion: apps/v1
            kind: Deployment
            metadata:
              name: driver
              namespace: beside-its-driver
            """,
        )

        declared = self.ns.declared_namespaces(str(self.root))

        self.assertEqual(declared, {"from-its-own-file", "beside-its-driver"})

    def test_a_multi_document_manifest_declares_every_document(self):
        """The safe_load/safe_load_all leg, proven on this member's own reader.

        pv-audit's header records what a single-document read costs: `safe_load` raises
        ComposerError on a two-document file, the swallow turns that into "declared nothing", and
        everything the file renders is reported as an orphan. The same shape costs this audit a
        namespace, and the fixture above already carries two documents — this case states the
        property on its own so a rewrite back to `safe_load` fails here by name.
        """
        self.write(
            "clusters/home/pair.yaml",
            """\
            apiVersion: v1
            kind: Namespace
            metadata:
              name: first
            ---
            apiVersion: v1
            kind: Namespace
            metadata:
              name: second
            """,
        )

        self.assertEqual(self.ns.declared_namespaces(str(self.root)), {"first", "second"})

    def test_a_comment_naming_a_namespace_is_not_a_declaration(self):
        """Read as documents rather than grepped — the reason lint parses instead of grepping too.

        A string scan reports a commented-out name as declared, which is the worst direction for
        this audit: the namespace then stops being a finding while nothing in the repo creates it.
        """
        self.write(
            "apps/qui/configmap.yaml",
            """\
            # was: metadata.namespace: mentioned-only-in-a-comment
            apiVersion: v1
            kind: ConfigMap
            metadata:
              name: settings
              namespace: mentioned-only-in-a-comment
            """,
        )

        self.assertEqual(self.ns.declared_namespaces(str(self.root)), set())

    def test_an_app_registry_row_is_a_declaration(self):
        """The registry IS the declaration for most of this repo's namespaces (ADR-0016).

        No `kind: Namespace` document exists on disk for an app: the registry renders one per row
        through spec.steps, so a derivation that only walked documents would report every
        registered app as an orphan — the failure the bash version's registry read prevents.
        """
        self.write_registry("one-app", "another-app")

        self.assertEqual(self.ns.declared_namespaces(str(self.root)), {"one-app", "another-app"})

    def test_terraform_counts_because_a_terraform_declared_namespace_is_deliberate(self):
        """The one scope difference from lint, asserted rather than left to the prose.

        lint asks "does each namespace declared in a Flux-managed manifest carry the prune marker?",
        so it walks apps/infrastructure/clusters. This audit asks "is each live namespace declared
        SOMEWHERE?", and one declared by a Terraform-rendered manifest is deliberate even though no
        Flux marker protects it — nothing in Flux owns it to prune. Aligning the scopes would report
        such a namespace as an orphan forever, so this case fails if `terraform/` is dropped from
        DECLARING_ROOTS. (Today `terraform/` contributes no namespace: its inline Cilium manifests
        went when Cilium became Flux-managed. The rule is what is being pinned, not a live file.)
        """
        self.write(
            "terraform/manifests/cilium-namespace.yaml",
            """\
            apiVersion: v1
            kind: Namespace
            metadata:
              name: installed-by-terraform
            """,
        )

        self.assertEqual(self.ns.declared_namespaces(str(self.root)), {"installed-by-terraform"})

    def test_an_untracked_declaration_hides_no_live_namespace(self):
        """C2: the file set is git's index — the lint's (#330) — not the working tree.

        Until #334's rewrite this walked the tree, so an UNTRACKED declaration on a
        developer's disk made the live namespace it named read as declared, and the audit
        — whose output is "which live namespaces should a human look at" — said nothing.
        The cluster will never have that file (the lint refuses to push until it is
        staged; Flux applies only what is pushed), so as far as the cluster is concerned
        the namespace IS an orphan. Written but not staged: not declared. Staged: declared
        (and no commit is needed, which is the same moment the file becomes pushable).
        """
        self.write("apps/fakeapp/namespace.yaml", "apiVersion: v1\nkind: Namespace\nmetadata:\n  name: fakeapp\n", stage=False)
        self.assertNotIn("fakeapp", self.ns.declared_namespaces(str(self.root)))

        self.stage("apps/fakeapp/namespace.yaml")
        self.assertIn("fakeapp", self.ns.declared_namespaces(str(self.root)))

        # And the reverse: `git rm --cached` takes it back out while the bytes remain.
        self.unstage("apps/fakeapp/namespace.yaml")
        self.assertTrue((self.root / "apps/fakeapp/namespace.yaml").is_file())
        self.assertNotIn("fakeapp", self.ns.declared_namespaces(str(self.root)))

    def test_a_root_that_is_not_a_checkout_is_a_broken_run_not_a_walk(self):
        """C2: no index, no verdict — never a fallback to reading the directory.

        A walk would be the second reader this decision removes, and it would disagree
        with the lint on exactly the debris that matters. The derivation raises, and the
        entry point exits 2 (the contract suite's empty-derivation case is the same guard
        on the same message).
        """
        with tempfile.TemporaryDirectory() as plain:
            path = pathlib.Path(plain) / "clusters" / "home"
            path.mkdir(parents=True)
            (path / "app-registry.yaml").write_text(
                "apiVersion: fluxcd.controlplane.io/v1\nkind: ResourceSet\nspec:\n  inputs: []\n",
                encoding="utf-8",
            )
            with self.assertRaises(audit_common.AuditError):
                self.ns.declared_namespaces(plain)

    def test_an_unparseable_manifest_is_skipped_and_never_fatal(self):
        """A file this script cannot read is lint's problem, not the audit's.

        lint fails the push over a malformed manifest, so dying here would make this audit fail
        for an unrelated reason — and skipping it cannot hide a namespace, because lint already
        refused the change that broke the file.
        """
        self.write("apps/broken/namespace.yaml", "apiVersion: v1\nkind: Namespace\nmetadata: [unclosed\n")
        self.write("apps/fine/namespace.yaml", "apiVersion: v1\nkind: Namespace\nmetadata:\n  name: fine\n")

        self.assertEqual(self.ns.declared_namespaces(str(self.root)), {"fine"})

    def test_an_unreadable_registry_is_a_broken_run_not_a_skip(self):
        """The one input whose absence is exit 2: without it, 28 apps become "orphans".

        Unlike a manifest — where skipping cannot hide anything, because lint fails the push —
        skipping the registry silently converts a missing file into a report of every registered
        app. That is a broken run, so the derivation raises and the entry point exits 2 (the case
        that asserts the exit code is NsAuditContract's empty-derivation one, which is the same
        guard on the same message).
        """
        (self.root / "clusters" / "home" / "app-registry.yaml").unlink()

        with self.assertRaises(audit_common.AuditError):
            self.ns.declared_namespaces(str(self.root))

    def test_an_untracked_registry_is_rejected_not_read_from_disk(self):
        """An unstaged registry file on disk must not satisfy git-index derivation."""
        self.write_registry("hidden")
        self.unstage("clusters/home/app-registry.yaml")
        self.assertTrue((self.root / "clusters/home/app-registry.yaml").is_file())

        with self.assertRaises(audit_common.AuditError):
            self.ns.declared_namespaces(str(self.root))


class PvAuditDerivation(_GitCheckoutCase):
    """The offline half: which PersistentVolumes git's index declares via ResourceSets or literal docs."""

    def setUp(self):
        super().setUp()
        self.pv = load_pv_audit()

    def test_pv_backing_resolves_csi_nfs_static_nfs_and_handle_fallbacks(self):
        self.assertEqual(audit_common.pv_backing(None), "-")
        self.assertEqual(
            audit_common.pv_backing(
                {
                    "spec": {
                        "csi": {
                            "volumeHandle": "nova/k8s/pvc-1",
                            "volumeAttributes": {"nfsServer": "nas.local", "nfsPath": "/mnt/nova/pvc-1"},
                        }
                    }
                }
            ),
            "nas.local:/mnt/nova/pvc-1",
        )
        self.assertEqual(
            audit_common.pv_backing({"spec": {"nfs": {"server": "nas.local", "path": "/exports/app"}}}),
            "nas.local:/exports/app",
        )
        self.assertEqual(
            audit_common.pv_backing({"spec": {"csi": {"volumeHandle": "nova/k8s/pvc-2"}}}),
            "nova/k8s/pvc-2",
        )
        self.assertEqual(audit_common.pv_backing({"spec": {}}), "-")

    def test_resourceset_templates_expand_per_row_and_ignore_non_pv_resources(self):
        self.write(
            "clusters/home/hardlink-substrate.yaml",
            """\
            apiVersion: fluxcd.controlplane.io/v1
            kind: ResourceSet
            spec:
              inputs:
                - name: plex
                - name: radarr
              resources:
                - apiVersion: v1
                  kind: Namespace
                  metadata:
                    name: << inputs.name >>
                - apiVersion: v1
                  kind: PersistentVolume
                  metadata:
                    name: media-hardlink-substrate-<< inputs.name >>
                - apiVersion: v1
                  kind: PersistentVolume
                  metadata:
                    name: static-shared-volume
            """,
        )

        self.assertEqual(
            self.pv.declared_pv_names(str(self.root)),
            {
                "media-hardlink-substrate-plex",
                "media-hardlink-substrate-radarr",
                "static-shared-volume",
            },
        )

    def test_multidoc_yaml_and_literal_pvs_under_manifest_roots_are_included(self):
        self.write(
            "infrastructure/storage/pvs.yaml",
            """\
            apiVersion: v1
            kind: Namespace
            metadata:
              name: storage
            ---
            apiVersion: v1
            kind: PersistentVolume
            metadata:
              name: literal-infra-pv
            """,
        )
        self.write(
            "apps/demo/pv.yaml",
            """\
            apiVersion: v1
            kind: PersistentVolume
            metadata:
              name: literal-app-pv
            """,
        )
        self.write(
            "docs/example-pv.yaml",
            """\
            apiVersion: v1
            kind: PersistentVolume
            metadata:
              name: doc-only-pv
            """,
        )

        self.assertEqual(
            self.pv.declared_pv_names(str(self.root)),
            {"literal-infra-pv", "literal-app-pv"},
        )

    def test_an_untracked_declaration_hides_no_live_volume(self):
        """Untracked PVs on disk do not exist in git's index (#330/#334 contract)."""
        pv_rel = "apps/demo/pv.yaml"
        self.write(
            pv_rel,
            "apiVersion: v1\nkind: PersistentVolume\nmetadata:\n  name: ghost-pv\n",
            stage=False,
        )
        self.assertNotIn("ghost-pv", self.pv.declared_pv_names(str(self.root)))

        self.stage(pv_rel)
        self.assertIn("ghost-pv", self.pv.declared_pv_names(str(self.root)))

        self.unstage(pv_rel)
        self.assertTrue((self.root / pv_rel).is_file())
        self.assertNotIn("ghost-pv", self.pv.declared_pv_names(str(self.root)))

    def test_a_root_that_is_not_a_checkout_is_a_broken_run_not_a_walk(self):
        with tempfile.TemporaryDirectory() as plain:
            path = pathlib.Path(plain) / "apps" / "demo"
            path.mkdir(parents=True)
            (path / "pv.yaml").write_text(
                "apiVersion: v1\nkind: PersistentVolume\nmetadata:\n  name: leaked-pv\n",
                encoding="utf-8",
            )
            with self.assertRaises(audit_common.AuditError):
                self.pv.declared_pv_names(plain)

    def test_an_unparseable_manifest_is_skipped_and_never_fatal(self):
        self.write("apps/broken/pv.yaml", "apiVersion: v1\nkind: PersistentVolume\nmetadata: [unclosed\n")
        self.write(
            "apps/fine/pv.yaml",
            "apiVersion: v1\nkind: PersistentVolume\nmetadata:\n  name: fine-pv\n",
        )

        self.assertEqual(self.pv.declared_pv_names(str(self.root)), {"fine-pv"})

    def test_live_repo_declares_hardlink_substrate_volumes(self):
        declared = self.pv.declared_pv_names(self.pv.REPOSITORY)
        self.assertTrue(
            any(name.startswith("media-hardlink-substrate-") for name in declared),
            f"expected hardlink substrate PVs in {sorted(declared)}",
        )


class NsAuditAllowList(unittest.TestCase):
    """The allow-list as DATA, which is the property the bash version could not have.

    In bash it was `ALLOW='flux-system cilium-secrets'` — a space-delimited string — with the
    reasons in a comment above it. A reader had to trust that the two matched; nothing could
    check that an entry still said why it was there, or that it was still needed. These cases are
    the "nothing to trust" version: each entry must carry a stated reason, and must still be
    undeclared by this repo, or the entry is a lie about what is unexplained.
    """

    def setUp(self):
        self.ns = load_ns_audit()

    def test_every_allowlisted_namespace_states_its_reason(self):
        """An entry without a reason is drift wearing an exception's clothes."""
        for name, reason in self.ns.ALLOW.items():
            with self.subTest(namespace=name):
                self.assertIsInstance(reason, str)
                self.assertTrue(reason.strip(), f"{name} is allow-listed with no reason")
                # A placeholder ("todo", "n/a", "-") would pass the check above, and the whole
                # point of the map is a reason a reader can act on.
                self.assertGreater(
                    len(reason.split()), 4, f"{name}'s reason is a placeholder, not a reason: {reason!r}"
                )

    def test_every_allowlisted_namespace_is_still_undeclared(self):
        """A dead entry silently widens the allow-list, so the repo has to keep earning it.

        Verified against the live repo rather than a fixture: the question is about THIS tree's
        declarations and this tree's exceptions, and the two can only disagree here. If the repo
        ever legitimately declares one of these names, the entry has to go — which is what this
        failure asks for.
        """
        declared = self.ns.declared_namespaces(str(self.ns.REPOSITORY))

        for name in self.ns.ALLOW:
            with self.subTest(namespace=name):
                self.assertNotIn(name, declared, f"{name} is allow-listed but this repo now declares it")

    def test_a_live_namespace_is_allowlisted_or_ignored_by_rule(self):
        """Which live names a namespace audit has to answer for, stated directly.

        Four answers, and the audit has to keep them apart: Kubernetes' own names (ignored), an
        allow-listed name (explained), a declared name (explained), and everything else (a
        finding). The rules are checked here rather than only through a fixture's totals.
        """
        declared = {"declared-app"}
        allowlisted = next(iter(self.ns.ALLOW))

        self.assertFalse(self.ns.is_reportable(allowlisted, declared))
        self.assertFalse(self.ns.is_reportable("declared-app", declared))
        for owned in ("default", "kube-system", "kube-public", "kube-node-lease"):
            with self.subTest(namespace=owned):
                self.assertFalse(self.ns.is_reportable(owned, declared))
        self.assertTrue(self.ns.is_reportable(UNDECLARED, declared))


class NsAuditContract(SharedContract, AuditCase):
    member = MEMBERS["ns"]

    def test_the_member_reaches_the_cluster_only_through_the_shared_read_verb(self):
        """Acceptance criterion 3, stated as an identity rather than as a behaviour.

        The audit is a Python member now, so it must import the family's read verb rather than
        shell out: `kubectl_json` IS this module's `kubectl_json`, and the module has no
        `subprocess` attribute at all — i.e. there is no second path to the cluster for the tests
        to miss. Until #334 this could not be true, which is why the stub had to serve a jsonpath
        name list, a `--no-headers` table and a `cluster-info` preflight.
        """
        ns = load_ns_audit()
        import audit_common

        self.assertIs(ns.kubectl_json, audit_common.kubectl_json)
        self.assertFalse(hasattr(ns, "subprocess"), "ns-audit must not reach anything but kubectl_json")

    def test_a_failed_namespace_read_is_exit_2_not_a_finding(self):
        """The bug this case found in the bash member, now unreachable by construction.

        Under `set -e` with `pipefail`, a failed `kubectl get ns` aborted the shell script with
        kubectl's own status — 1, the code that means "undeclared namespaces found" — so a broken
        read read as a detection, the exact confusion the three codes exist to prevent. The bash
        version had to guard the read by hand (`|| true`) to keep it out of that path; the Python
        member cannot get it wrong, because `kubectl_json` produces 2 and nothing else on failure.
        The case stays because the CONTRACT stays: it is asserted per member, not per language.
        """
        proc = self.run_audit(self.member, self.member.clean, fail=("ns",))

        self.assertEqual(proc.returncode, 2, proc.stdout)
        self.assertEqual(proc.stdout, "")
        self.assertIn("kubectl get ns failed", proc.stderr)

    def test_an_empty_derivation_is_a_broken_script_not_a_clean_cluster(self):
        """Acceptance criterion 2's first half, and the guard the bash member learned to need.

        Verified on the bash original: without the guard an empty derivation reports every
        namespace as undeclared and exits 1 — the right DIRECTION (nothing passes silently) with
        the wrong diagnosis, sending the reader after orphans that do not exist. The guard runs
        before the cluster read, which is why this case can run the entry point in-process: there
        is nothing yet for a stubbed kubectl to answer.
        """
        ns = load_ns_audit()

        def no_read(*args):
            raise AssertionError("a blank derivation must not read the cluster")

        ns.declared_namespaces = lambda root=None: set()
        ns.kubectl_json = no_read
        try:
            with in_process() as (out, err):
                rc = audit_common.run_cli(ns.PROGRAM, ns.main)
        finally:
            del ns.declared_namespaces  # the module-global, restored for any later case
            del ns.kubectl_json

        self.assertEqual(rc, 2)
        self.assertEqual(out.getvalue(), "", "could-not-look must never print OK")
        self.assertIn("this script is broken, not the cluster", err.getvalue())
        self.assertTrue(err.getvalue().startswith("ns-audit: "), err.getvalue())

    def test_ok_line_names_the_live_count(self):
        """The shape is the shared test's business; this pins what the line has to say.

        The declared count is deliberately NOT asserted: it moves with the repo's app list, so
        pinning it would make this test fail on the day someone adds an app — a false alarm about
        the audit. The live count is DERIVED from the fixture, so retiring an app (drop it from
        ns.json, ADR-0023) needs no second edit here: a hardcoded literal was exactly that hidden
        second edit until 2026-11-13 (glance retirement).
        """
        proc = self.run_audit(self.member, self.member.clean)

        self.assertIn(f"{len(library('ns')['items'])} live namespaces, all accounted for", proc.stdout)

    def test_an_allowlisted_namespace_is_not_a_finding(self):
        """The clean case carries both of them, so this is what says that is load-bearing.

        flux-system and cilium-secrets are live, undeclared and explained. Take either out of the
        allow-list and the audit must report it: an exception that stops being needed is drift,
        and an exception that stops being HONOURED is a bug — this case fails on the second.
        """
        live = library("ns")["items"]
        self.assertTrue({n["metadata"]["name"] for n in live} >= set(self.ns_allowlist()), "fixture precondition")

        proc = self.run_audit(self.member, {"ns": live})

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(f"{len(self.ns_allowlist())} allow-listed", proc.stdout)

    def ns_allowlist(self) -> dict:
        return load_ns_audit().ALLOW

    def test_an_undeclared_namespace_with_contents_needs_a_human(self):
        """One half of the judgement the content count exists for.

        The count is what a reader uses to decide between deleting a namespace and investigating
        it, so both halves of the wording are pinned rather than one.
        """
        proc = self.run_audit(self.member, self.member.finding)

        self.assertIn(UNDECLARED, proc.stderr)
        self.assertIn("resource(s), needs a human", proc.stderr)

    def test_the_custom_pass_asks_for_qualified_names(self):
        """`pods` and `pods.metrics.k8s.io` are two resources with ONE `name` in the document.

        The APIResourceList's `name` field is the bare plural and the group is a separate field, so
        passing the field straight to `kubectl get` silently counts one of the two and skips the
        other — on this cluster, Pods and PodMetrics. The composed form is what `-o name` prints and
        what `get` accepts, and it is derived from the document rather than from `-o name`'s text
        because the family reads documents. This case fails if the composition is dropped.
        """
        ns = load_ns_audit()
        listing = api_resources(
            "pods",
            "pods.metrics.k8s.io",
            "configmaps",
            "serviceaccounts",
            "httproutes.gateway.networking.k8s.io",
        )

        self.assertEqual(
            ns.custom_types(listing),
            ["pods", "pods.metrics.k8s.io", "httproutes.gateway.networking.k8s.io"],
            "the core duplicates are skipped by bare name, and everything else is qualified",
        )

    def test_a_custom_resource_in_the_namespace_also_counts(self):
        """The second pass's *effect*, not just its execution.

        The audit counts the built-in kinds first, and only when that comes out zero does it ask
        the API for the custom ones and count those too. The debris case below proves that pass
        runs; this proves it counts — a namespace holding only an HTTPRoute is not debris, and
        before that pass existed it reported zero (the bash member's own comment records the
        verification). The listing is the APIResourceList document the real call returns, because
        the family reads everything through `kubectl -o json`.
        """
        fixtures = {
            **self.member.finding,
            "pvc": [],  # nothing built-in
            "api-resources": api_resources(CUSTOM_RESOURCE),
            CUSTOM_RESOURCE: [in_namespace(library("pvc")["items"][0], UNDECLARED)],
        }

        proc = self.run_audit(self.member, fixtures)

        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertIn("resource(s), needs a human", proc.stderr)

    def test_the_built_in_duplicates_are_not_asked_for_twice(self):
        """configmaps and serviceaccounts are already in the built-in list, so the custom pass
        drops them — and this case is what catches a regression that asks for them again.

        Nothing here provides a `configmaps` or `serviceaccounts` fixture, so an audit that asked
        for either in the second pass would fail the read instead of counting: the wording it
        printed would be "could not read", not "empty", and this assertion would say so. (Asking
        twice would also double-count in a real cluster, since the stub is not what filters the
        auto-created pair out — the audit's own AUTO_CREATED set is.)
        """
        fixtures = {
            **self.member.finding,
            "pvc": [],
            "api-resources": api_resources("configmaps", "serviceaccounts", CUSTOM_RESOURCE),
            CUSTOM_RESOURCE: [],
        }

        proc = self.run_audit(self.member, fixtures)

        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertIn("no resources (only the auto-created defaults)", proc.stderr)

    def test_an_undeclared_namespace_holding_only_defaults_is_called_debris(self):
        """The other half, and the case that exercises the custom pass end to end.

        With the built-in kinds coming back empty, the audit asks for the custom ones and counts
        those too — so this is the only case that drives the resource list and the second table.
        Before that pass existed, a namespace holding nothing but an HTTPRoute reported zero and
        read as debris (the bash member's own comment records the verification), which is exactly
        the judgement this wording carries.
        """
        fixtures = {
            **self.member.finding,
            "pvc": [],  # nothing in it beyond the auto-created defaults
            "api-resources": api_resources(CUSTOM_RESOURCE),
            CUSTOM_RESOURCE: [],
        }

        proc = self.run_audit(self.member, fixtures)

        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertIn("no resources (only the auto-created defaults)", proc.stderr)

    def test_a_namespace_it_cannot_inspect_is_not_called_empty(self):
        """The one wording change from bash, and the reason for it.

        The bash count degraded every failure to 0 — load-bearing, because a non-zero kubectl
        bubbled out of the assignment and killed the audit after its header — but the degraded 0
        then printed the same words as a real one. Here the report still completes and still exits
        1, and the finding says its contents could not be read: "could not look" and "nothing
        there" are the two answers this family's three codes exist to keep apart.
        """
        proc = self.run_audit(self.member, self.member.finding, fail=("pvc",))

        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertIn(UNDECLARED, proc.stderr)
        self.assertIn("contents could not be read", proc.stderr)
        self.assertNotIn("no resources (only the auto-created defaults)", proc.stderr)
        # The cause is still named, so a reader can tell an RBAC denial from a broken cluster.
        self.assertIn("kubectl", proc.stderr)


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

    def test_an_unrecognised_managed_by_label_is_still_a_finding(self):
        """A managed-by label is not an acceptance path.

        It used to be — remote-agent's per-ticket claims were accepted on
        `app.kubernetes.io/managed-by: remote-agent` alone (ADR-0011), and that path went
        with the app (ADR-0036). What remains is the rule it always implied: only a marker
        this repo can trace to a declaring source counts, so a claim managed by something
        we do not know stays unexplained.
        """
        stranger = library("pvc")["items"][0]
        stranger = json.loads(json.dumps(stranger))
        stranger["metadata"] = {
            "namespace": "somewhere",
            "name": "somewhere-else",
            "labels": {"app.kubernetes.io/managed-by": "some-other-operator"},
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


class ImageAuditContract(SharedContract, AuditCase):
    member = MEMBERS["image"]

    def test_ok_line_reports_the_running_count(self):
        """Derived from the fixture, for the same reason the ns member derives its count.

        A re-capture that adds or retires pods must not need a second edit here, and a
        hardcoded "3" would be exactly that hidden second edit until the next refresh.
        """
        running = [p for p in library("pods")["items"] if p["status"]["phase"] == "Running"]

        proc = self.run_audit(self.member, self.member.clean)

        self.assertEqual(
            proc.stdout.splitlines(),
            [
                f"image-audit: OK — {len(running)} Running pods, "
                "no image references into the retired registry"
            ],
        )

    def test_a_finding_carries_all_four_coordinates(self):
        """namespace/pod/container: image — the four things a reader needs to act.

        The object alone does not say where the ref lives (three container classes,
        and the k8tz one is an init container), and the image alone does not say what
        to roll. The line carries all four, which is the brief's own wording of the
        contract.
        """
        proc = self.run_audit(self.member, self.member.finding)

        self.assertIn(
            "truenas-csi/truenas-csi-node-dxg6m/csi-node: "
            "harbor.example.com:8443/ghcr/truenas/truenas-csi:v1.4.0",
            proc.stderr,
        )

    def test_the_injected_init_container_is_a_finding(self):
        """The k8tz leg, and the reason the walk starts at initContainers.

        The app container of this very pod is also a retired reference, so a
        spec.containers-only walk would still have exited 1 — but with half the
        inventory, and this is the half #267 was filed over: a container no manifest
        ever named, written into the spec at admission by a webhook whose bootstrap
        image the repo did not pin. The finding must name the `k8tz` container and
        its image, because "roll the deployment" does not fix this one — the source
        is the webhook.
        """
        proc = self.run_audit(self.member, self.member.finding)

        self.assertIn(
            "metrics-server/metrics-server-98d57c6c-r2qb9/k8tz: "
            "harbor.example.com:8443/quay/k8tz/k8tz:0.21.0",
            proc.stderr,
        )

    def test_a_terminated_pod_is_not_a_finding_even_with_retired_refs(self):
        """The phase guard, proven rather than assumed.

        The clean fixtures deliberately keep the captured Succeeded pod's retired
        references (the only part of the capture upstreamed() does not touch), so this
        is the case where "the specs still exist in the API" meets "nothing to wash":
        a terminated pod's spec is frozen at creation and ages out on its own, and
        counting it would keep the audit red after every controller is clean — the
        ignore-the-audit trap the family's substrate rule exists to avoid.
        """
        terminated = [p for p in library("pods")["items"] if p["status"]["phase"] != "Running"]
        self.assertEqual(len(terminated), 1, "fixture precondition: one terminated pod")
        images = [
            c["image"]
            for cls in ("initContainers", "containers")
            for c in terminated[0]["spec"].get(cls, []) or []
        ]
        self.assertTrue(
            any("harbor.example.com" in i for i in images),
            "fixture precondition: the terminated pod must carry retired refs, or this test proves nothing",
        )

        proc = self.run_audit(self.member, self.member.clean)

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("no image references into the retired registry", proc.stdout)

    def test_zero_running_pods_is_refused_not_clean(self):
        """The contract leg the shared cases do not cover: pods exist, none Running.

        The phase guard must not turn a de-populated read into a green report. A pod list
        with zero Running pods is a read to distrust (kube-apiserver alone guarantees
        Running pods), and this is the audit refusing to answer, not a finding — the
        same exit-2 posture as an unreachable cluster.
        """
        terminated_only = [p for p in library("pods")["items"] if p["status"]["phase"] != "Running"]
        self.assertTrue(terminated_only, "fixture precondition: a terminated pod must exist to build the case")

        proc = self.run_audit(self.member, {"pods": terminated_only})

        self.assertEqual(proc.returncode, 2, proc.stdout)
        self.assertIn("none Running — refusing to report a clean audit", proc.stderr)

    def test_an_ephemeral_container_is_walked_like_the_others(self):
        """The third container class, which no live pod here can represent.

        Ephemeral containers are created ad hoc by kubectl debug and none existed at
        capture time — so the shape is derived (with_ephemeral), like the namespace
        audit's invented kinds, and for the same reason: a kubectl-debug session into
        any pod in this cluster would produce exactly this object.
        """
        clean = upstreamed(
            [
                p
                for p in library("pods")["items"]
                if p["status"]["phase"] == "Running" and "authelia" in p["metadata"]["name"]
            ]
        )
        self.assertEqual(len(clean), 1, "fixture precondition: one clean Running pod")

        proc = self.run_audit(
            self.member, {"pods": [with_ephemeral(clean[0], "harbor.example.com:8443/dockerio/busybox:1.36")]}
        )

        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(proc.stdout, "", "a finding must not leak onto stdout")
        self.assertIn("debugger", proc.stderr)
        self.assertIn("harbor.example.com:8443/dockerio/busybox:1.36", proc.stderr)

    def test_the_zot_path_literal_is_retired_even_without_the_host(self):
        """The second literal, which no live pod can ever carry again.

        The tombstone's set is TWO strings (ADR-0026 D4: the host, and the path), and
        the path matters precisely because a ref can carry it without the host — the
        registry's own image lived under ghcr.io/truenas/, so this is the shape a
        host-only match would wave through. Never a captured one: the registry ran as
        a TrueNAS appliance app, not a pod, so the container is derived by rewriting
        a captured clean pod's image.
        """
        clean = upstreamed(
            [
                p
                for p in library("pods")["items"]
                if p["status"]["phase"] == "Running" and "authelia" in p["metadata"]["name"]
            ]
        )
        clean[0]["spec"]["containers"][0]["image"] = "ghcr.io/truenas/zot:v2.1.3"

        proc = self.run_audit(self.member, {"pods": clean})

        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("ghcr.io/truenas/zot:v2.1.3", proc.stderr)


class RenderNamespaceCheckContract(SharedContract, AuditCase):
    """The seventh member: a directory of renders, and the 2026-11-17 shape it exists for.

    Its contract is shared like the other six; what is member-specific is that a *render* is
    the subject, so each case writes files rather than capturing cluster objects.
    """

    member = MEMBERS["rns"]

    def run_blind(self, member: Member):
        """No cluster to fail here: "could not look" is a directory that does not exist."""
        return self.run_audit(member, member.clean, args=("/nonexistent-renders",))

    def test_generated_configmap_without_namespace_fails(self) -> None:
        """The 2026-11-17 shape, hash suffix included: the generator had no `namespace:`."""
        proc = self.run_audit(
            self.member,
            {
                "001__infrastructure__pve-freeze-watchdog.yaml": """\
                ---
                apiVersion: v1
                kind: ConfigMap
                metadata:
                  name: pve-freeze-watchdog-622g6c624d
                """
            },
        )
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("ConfigMap/pve-freeze-watchdog-622g6c624d has no metadata.namespace", proc.stderr)
        self.assertIn("configMapGenerator", proc.stderr)
        self.assertEqual(proc.stdout.strip(), "")

    def test_cluster_scoped_kinds_are_exempt(self) -> None:
        proc = self.run_audit(
            self.member,
            {
                "001__infrastructure__cilium.yaml": """\
                ---
                apiVersion: cilium.io/v2alpha1
                kind: CiliumLoadBalancerIPPool
                metadata:
                  name: default-pool
                ---
                apiVersion: rbac.authorization.k8s.io/v1
                kind: ClusterRole
                metadata:
                  name: something
                ---
                apiVersion: v1
                kind: Namespace
                metadata:
                  name: monitoring
                """
            },
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_unknown_kind_without_namespace_fails(self) -> None:
        """The allowlist's failure mode is the safe one: unknown means 'demand a namespace'."""
        proc = self.run_audit(
            self.member,
            {
                "001__apps__app.yaml": """\
                ---
                apiVersion: example.com/v1
                kind: Widget
                metadata:
                  name: w
                """
            },
        )
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("Widget/w", proc.stderr)

    def test_list_items_are_unwrapped(self) -> None:
        proc = self.run_audit(
            self.member,
            {
                "001__apps__list.yaml": """\
                ---
                apiVersion: v1
                kind: List
                items:
                  - apiVersion: v1
                    kind: ConfigMap
                    metadata:
                      name: loose
                """
            },
        )
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("ConfigMap/loose has no metadata.namespace", proc.stderr)

    def test_unparseable_render_is_could_not_look(self) -> None:
        proc = self.run_audit(self.member, {"001__apps__broken.yaml": "kind: [unclosed\n"})
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("unparseable YAML", proc.stderr)
        self.assertEqual(proc.stdout, "", "could-not-look must never print OK")

    def test_missing_argument_is_could_not_look(self) -> None:
        member = dataclasses.replace(self.member, args=())
        proc = self.run_audit(member, {})
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("usage:", proc.stderr)


class AuditCommonTest(unittest.TestCase):
    """Deep-module contract for `audit_common`: the report grammar, the read verb, lazy PyYAML."""

    def test_audit_common_does_not_import_yaml_or_touch_sys_argv(self):
        import ast

        source = pathlib.Path(os.path.join(SCRIPTS, "audit_common.py")).read_text(encoding="utf-8")
        tree = ast.parse(source)
        top_imports = {
            alias.name.split(".")[0]
            for node in tree.body
            if isinstance(node, ast.Import)
            for alias in node.names
        } | {
            node.module.split(".")[0]
            for node in tree.body
            if isinstance(node, ast.ImportFrom) and node.module
        }
        self.assertNotIn("yaml", top_imports, "zero-dependency audits cannot import PyYAML at load")
        self.assertNotIn("lintrepo", top_imports)
        attrs = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        self.assertNotIn("argv", attrs, "audit_common must use explicit program names, never sys.argv")

    def test_run_cli_translates_audit_error_to_exit_2_without_mutating_argv(self):
        def boom() -> int:
            raise audit_common.AuditError("cluster unreachable")

        with in_process() as (out, err):
            rc = audit_common.run_cli("demo-audit", boom)

        self.assertEqual(rc, 2)
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(err.getvalue().strip(), "demo-audit: cluster unreachable")

    def test_try_kubectl_json_returns_reason_without_exiting(self):
        orig = audit_common.kubectl_json
        audit_common.kubectl_json = lambda *args: (_ for _ in ()).throw(
            audit_common.AuditError("kubectl get ns failed: forbidden")
        )
        try:
            doc, reason = audit_common.try_kubectl_json("get", "ns")
        finally:
            audit_common.kubectl_json = orig

        self.assertIsNone(doc)
        self.assertEqual(reason, "kubectl get ns failed: forbidden")

    def test_the_outcome_constructors_cannot_build_an_illegal_report(self):
        """The report's invariants are the type's, not a convention the suite polices.

        A clean outcome has the one stdout line and nothing that would make it a non-clean
        answer; a non-clean outcome has to say something and can never carry a stdout line.
        Both are checked here through the public constructors AND through a hand-built
        dataclass, because `@dataclass(frozen=True)` still accepts an explicit field list.
        """
        clean = audit_common.Outcome.clean("OK — 3 things")
        self.assertIs(clean.status, audit_common.Status.CLEAN)
        self.assertEqual(clean.ok_line, "OK — 3 things")
        self.assertEqual(clean.notes, ())

        found = audit_common.Outcome.found(summary="two things:", details=("    a",))
        self.assertIs(found.status, audit_common.Status.FOUND)
        blind = audit_common.Outcome.could_not_look("the cluster returned no pods")
        self.assertIs(blind.status, audit_common.Status.COULD_NOT_LOOK)

        CLEAN, FOUND, BLIND = (
            audit_common.Status.CLEAN,
            audit_common.Status.FOUND,
            audit_common.Status.COULD_NOT_LOOK,
        )
        for bad in (
            lambda: audit_common.Outcome(CLEAN, ok_line="OK", summary="and then"),
            lambda: audit_common.Outcome(CLEAN, ok_line="OK", details=("    detail",)),
            lambda: audit_common.Outcome(CLEAN),  # no OK line at all
            lambda: audit_common.Outcome(FOUND),  # says nothing
            lambda: audit_common.Outcome(FOUND, ok_line="OK", summary="x"),
            lambda: audit_common.Outcome(BLIND),  # says nothing
        ):
            with self.assertRaises(ValueError):
                bad()

        # A refusal that says nothing is not constructible either, so `from_refusal` cannot
        # build a blind report with no reason.
        with self.assertRaises(ValueError):
            audit_common.Refusal()

    def test_emit_writes_the_grammar_in_one_order_and_answers_the_code(self):
        """The six stderr slots print in the documented order; only CLEAN prints to stdout."""
        outcome = audit_common.Outcome.found(
            notes=("  kept by decision: x",),
            warnings=("a warning",),
            findings=("a finding",),
            summary="the summary:",
            details=("    detail",),
            epilogue="\n  the advice",
        )
        with in_process() as (out, err):
            code = audit_common.emit("demo-audit", outcome)

        self.assertEqual(code, 1)
        self.assertEqual(out.getvalue(), "", "a finding must not leak onto stdout")
        self.assertEqual(
            err.getvalue().splitlines(),
            [
                "  kept by decision: x",
                "demo-audit: a warning",
                "demo-audit: a finding",
                "demo-audit: the summary:",
                "    detail",
                "",
                "  the advice",
            ],
        )

        with in_process() as (out, err):
            code = audit_common.emit(
                "demo-audit", audit_common.Outcome.clean("OK — fine", notes=("  note",))
            )
        self.assertEqual(code, 0)
        self.assertEqual(out.getvalue(), "demo-audit: OK — fine\n")
        self.assertEqual(err.getvalue(), "  note\n")

        with in_process() as (out, err):
            code = audit_common.emit(
                "demo-audit", audit_common.Outcome.could_not_look("cannot see")
            )
        self.assertEqual(code, 2)
        self.assertEqual(out.getvalue(), "", "could-not-look must never print OK")
        self.assertEqual(err.getvalue(), "demo-audit: cannot see\n")

    def test_the_two_guards_are_the_family_sentences(self):
        self.assertEqual(
            audit_common.refuse_empty("pods").reason,
            "the cluster returned no pods — refusing to report a clean audit",
        )
        self.assertEqual(
            audit_common.refuse_blank_derivation("namespaces").reason,
            "no namespaces were derived — this script is broken, not the cluster",
        )
        projected = audit_common.Outcome.from_refusal(audit_common.refuse_empty("nodes"))
        self.assertIs(projected.status, audit_common.Status.COULD_NOT_LOOK)
        self.assertEqual(
            projected.summary,
            "the cluster returned no nodes — refusing to report a clean audit",
        )

    def test_a_skip_shares_cleans_code_and_nothing_else(self):
        """The fourth answer: exit 0, one stderr line, and no OK line to mistake it for.

        This is the property a distinct exit code would have bought, held by the STREAM instead —
        which is what keeps lefthook, `mise` and `validate.sh` from each having to learn a fourth
        number (see the module header's rejected alternative).
        """
        outcome = audit_common.Outcome.skip("no age key on this machine")
        self.assertIs(outcome.status, audit_common.Status.SKIPPED)
        with in_process() as (out, err):
            code = audit_common.emit("demo-audit", outcome)

        self.assertEqual(code, 0)
        self.assertEqual(out.getvalue(), "", "a skip must never look like the OK line")
        self.assertEqual(err.getvalue(), "demo-audit: SKIP (no age key on this machine)\n")

    def test_a_skip_may_carry_diagnostic_notes(self):
        outcome = audit_common.Outcome.skip("no clone here", notes=("  checked /root/clone",))
        with in_process() as (out, err):
            code = audit_common.emit("demo-audit", outcome)
        self.assertEqual(code, 0)
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(err.getvalue(), "  checked /root/clone\ndemo-audit: SKIP (no clone here)\n")

    def test_a_skip_cannot_carry_a_finding_or_a_stdout_line(self):
        """The type refuses the shapes that would make a skip read as the wrong answer."""
        SKIPPED = audit_common.Status.SKIPPED
        for bad in (
            lambda: audit_common.Outcome(SKIPPED),  # no reason at all
            lambda: audit_common.Outcome(SKIPPED, summary="x", ok_line="OK"),
            lambda: audit_common.Outcome(SKIPPED, summary="x", warnings=("w",)),
            lambda: audit_common.Outcome(SKIPPED, summary="x", findings=("f",)),
            lambda: audit_common.Outcome(SKIPPED, summary="x", details=("    d",)),
            lambda: audit_common.Outcome(SKIPPED, summary="x", epilogue="advice"),
        ):
            with self.assertRaises(ValueError):
                bad()


class AuditJudgeInProcessTest(unittest.TestCase):
    """Every member's pure `judge` and the values it answers in — no subprocess, no cluster.

    These cases assert DATA (which volume is an orphan, which claim nothing accounts for) or a
    `Refusal`'s reason, which is the judgement a rendered report cannot show. Since #450 the
    judges are TOTAL — an empty read is a `Refusal` value rather than a raised `AuditError` —
    so what used to be `assertRaises` is now an assertion about what came back.
    """

    def test_ns_judge_and_tolerant_contents(self):
        ns = load_ns_audit()
        declared = ns.declared_namespaces()
        live_items = library("ns")["items"]
        assessed = ns.judge(live_items, declared)
        self.assertIsInstance(assessed, ns.Assessment)
        self.assertEqual(len(assessed.live), len(live_items))
        self.assertEqual(assessed.undeclared, ())
        self.assertEqual(assessed.declared, len(declared))

        assessed = ns.judge(live_items + [{"metadata": {"name": UNDECLARED}}], declared)
        self.assertEqual(assessed.undeclared, (UNDECLARED,))

        empty = ns.judge([], declared)
        self.assertIsInstance(empty, audit_common.Refusal)
        self.assertIn("the cluster returned no namespaces", empty.reason)

        blank = ns.judge(live_items, set())
        self.assertIsInstance(blank, audit_common.Refusal)
        self.assertIn("this script is broken, not the cluster", blank.reason)

        count, reason = ns.contents_of(
            UNDECLARED,
            fetch=lambda *args: (None, "namespaces is forbidden"),
        )
        self.assertIsNone(count)
        self.assertEqual(reason, "namespaces is forbidden")

    def test_pv_judge(self):
        pv = load_pv_audit()
        declared = pv.declared_pv_names()
        pv_items = library("pv")["items"]
        live_ns = {n["metadata"]["name"] for n in library("ns")["items"]}

        assessed = pv.judge(pv_items, live_ns, declared)
        self.assertEqual((assessed.orphans, assessed.unclaimed, assessed.kept), ((), (), ()))
        self.assertEqual(assessed.total, len(pv_items))

        assessed = pv.judge([unclaim(pv_items[1])], live_ns, declared)
        self.assertEqual([r["name"] for r in assessed.orphans], [pv_items[1]["metadata"]["name"]])

        self.assertIsInstance(pv.judge([], live_ns, declared), audit_common.Refusal)

    def test_pvc_judge(self):
        pvc = _load_audit("pvc_audit", MEMBERS["pvc"].script)
        clean = MEMBERS["pvc"].clean
        assessed = pvc.judge(clean["pvc"], clean["pv"], clean["statefulset"])
        self.assertEqual(assessed.unexplained, ())
        self.assertEqual(assessed.kept, ())
        self.assertGreater(sum(assessed.counts.values()), 0)

        finding = MEMBERS["pvc"].finding
        assessed = pvc.judge(finding["pvc"], finding["pv"], finding["statefulset"])
        self.assertIn("openlist/openlist-old-data", [r["name"] for r in assessed.unexplained])
        self.assertIsInstance(
            pvc.judge([], clean["pv"], clean["statefulset"]), audit_common.Refusal
        )

    def test_va_judge(self):
        va = _load_audit("va_audit", MEMBERS["va"].script)
        clean = MEMBERS["va"].clean
        assessed = va.judge(clean["pv"], clean["volumeattachment"])
        self.assertEqual((assessed.stuck, assessed.dangling), ((), ()))

        finding = MEMBERS["va"].finding
        assessed = va.judge(finding["pv"], finding["volumeattachment"])
        self.assertEqual(assessed.stuck, ())
        self.assertEqual([r["name"] for r in assessed.dangling], [MEMBERS["va"].finding_name])

        now = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
        stuck_obj = terminating(clean["volumeattachment"][0], "2026-11-28T11:00:00Z")
        assessed = va.judge(clean["pv"], [stuck_obj], now=now)
        self.assertEqual([r["name"] for r in assessed.stuck], [stuck_obj["metadata"]["name"]])
        # An unreadable timestamp is a broken RESPONSE, so it stays an exception rather than a
        # judgement — the one thing this member still refuses to read as data.
        with self.assertRaises(audit_common.AuditError):
            va.judge(clean["pv"], [terminating(clean["volumeattachment"][0], "not-a-timestamp")])

    def test_image_judge(self):
        img = _load_audit("image_audit", MEMBERS["image"].script)
        clean_pods = MEMBERS["image"].clean["pods"]
        assessed = img.judge(clean_pods)
        self.assertGreater(assessed.running, 0)
        self.assertEqual(assessed.findings, ())

        assessed = img.judge(MEMBERS["image"].finding["pods"])
        self.assertTrue(assessed.findings)
        self.assertIsInstance(img.judge([]), audit_common.Refusal)
        self.assertIsInstance(
            img.judge([p for p in library("pods")["items"] if p["status"]["phase"] != "Running"]),
            audit_common.Refusal,
        )

    def test_spegel_judge(self):
        sp = _load_audit("spegel_verify", MEMBERS["spegel"].script)
        items = MEMBERS["spegel"].clean["nodes"]
        ds_data = {"items": MEMBERS["spegel"].clean["daemonset"]}

        def fake_read(node, path):
            return SPEGEL_NODE_FILES[path].replace("{{NODE}}", node.address), False, None

        assessed = sp.judge(items, ds_data, read_fn=fake_read)
        self.assertIsInstance(assessed, sp.Assessment)
        self.assertEqual((assessed.findings, assessed.unreadable), ((), ()))

        assessed = sp.judge(
            items,
            ds_data,
            read_fn=lambda node, path: (
                (None, True, None) if path == sp.HOSTS_FILE else fake_read(node, path)
            ),
        )
        self.assertEqual(len(assessed.findings), len(assessed.targets))

        self.assertIsInstance(sp.judge([], ds_data, read_fn=fake_read), audit_common.Refusal)


class LancacheAnswersTest(unittest.TestCase):
    """The member whose two conflations joined it to the family: all four answers, over temp files.

    Run as a subprocess with the SYSTEM interpreter, because `lancache-zones.py` is stdlib by
    contract (`.mise/config.toml` runs it with `python3`, not `uv`) — a case needing uv could not
    prove that, and a case proving it is what keeps the row honest.
    """

    ZONE = "lancache.steamcontent.com"

    def corefile(self, directory: pathlib.Path, zone_line: str | None) -> pathlib.Path:
        path = directory / "configmap-corefile.yaml"
        body = (
            "data:\n"
            "  Corefile: |\n"
            "    .:53 {\n"
            "        forward . 1.1.1.1\n"
            "    }\n"
        )
        if zone_line is not None:
            # The marker comment is what the reader anchors on; a Corefile without it is the
            # unreadable case, which used to read as drift.
            body += (
                "    # lancache: all queries under these zones are served by the cache\n"
                f"    {zone_line}:53 {{\n        hosts {{\n        }}\n    }}\n"
            )
        path.write_text(body, encoding="utf-8")
        return path

    def upstream(self, directory: pathlib.Path, zones: list[str]) -> pathlib.Path:
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "cache_domains.json").write_text(
            '{"cache_domains": [{"name": "steam", "domain_files": ["steam.txt"]}]}',
            encoding="utf-8",
        )
        # Half the entries carry the upstream `*.` prefix, so the normalisation is exercised too.
        (directory / "steam.txt").write_text(
            "\n".join(f"*.{zone}" if i % 2 == 0 else zone for i, zone in enumerate(zones)) + "\n",
            encoding="utf-8",
        )
        return directory

    def run_lancache(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, LANCACHE, *args],
            capture_output=True,
            text=True,
            check=False,
        )

    def test_a_matching_corefile_is_clean(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            proc = self.run_lancache(
                "--corefile",
                str(self.corefile(root, self.ZONE)),
                "--upstream",
                str(self.upstream(root / "upstream", [self.ZONE])),
            )

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(proc.stdout.splitlines()), 1, proc.stdout)
        self.assertIn("1 zones match upstream (services: steam;", proc.stdout)
        self.assertEqual(proc.stderr, "")

    def test_drift_is_exit_1_and_names_the_zone(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            proc = self.run_lancache(
                "--corefile",
                str(self.corefile(root, self.ZONE)),
                "--upstream",
                str(self.upstream(root / "upstream", [self.ZONE, "extra.steamcontent.com"])),
            )

        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(proc.stdout, "", "a finding is stderr's, and only stderr's")
        self.assertIn("DRIFT", proc.stderr)
        self.assertIn("upstream only: extra.steamcontent.com", proc.stderr)
        self.assertIn("re-run with --write to regenerate", proc.stderr)

    def test_an_unreadable_corefile_is_exit_2_not_drift(self):
        """The defect: this exited 1, the code real drift uses."""
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            proc = self.run_lancache(
                "--corefile",
                str(self.corefile(root, None)),
                "--upstream",
                str(self.upstream(root / "upstream", [self.ZONE])),
            )

        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("could not find the lancache zone line", proc.stderr)
        self.assertNotIn("DRIFT", proc.stderr)
        self.assertEqual(proc.stdout, "")

    def test_a_missing_upstream_clone_is_a_skip_on_stderr_not_a_line_on_stdout(self):
        """The other defect: `SKIP:` used to be printed on stdout, where the OK line lives."""
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            proc = self.run_lancache(
                "--corefile",
                str(self.corefile(root, self.ZONE)),
                "--upstream",
                str(root / "absent"),
            )

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "", "a skip must not look like the OK line")
        self.assertIn("SKIP (no uklans/cache-domains clone", proc.stderr)

    def test_judge_and_render_cover_match_drift_skip_and_write(self):
        lz = load_lancache()

        skipped = lz.judge(None, upstream_label="/absent")
        skip_outcome = lz.render(skipped)
        self.assertIs(skip_outcome.status, audit_common.Status.SKIPPED)
        self.assertIn("SKIP (no uklans/cache-domains clone at /absent", skip_outcome.summary)

        clean = lz.judge([self.ZONE], [self.ZONE], upstream_label="/up")
        clean_outcome = lz.render(clean)
        self.assertIs(clean_outcome.status, audit_common.Status.CLEAN)
        self.assertEqual(clean_outcome.ok_line, "1 zones match upstream (services: steam; /up)")

        drift = lz.judge([self.ZONE, "extra.steamcontent.com"], [self.ZONE, "stale.example"], upstream_label="/up")
        drift_outcome = lz.render(drift)
        self.assertIs(drift_outcome.status, audit_common.Status.FOUND)
        self.assertEqual(
            drift_outcome.details,
            ("  upstream only: extra.steamcontent.com", "  corefile only: stale.example"),
        )
        wrote_outcome = lz.render(drift, wrote_path="/tmp/Corefile")
        self.assertIs(wrote_outcome.status, audit_common.Status.CLEAN)
        self.assertEqual(wrote_outcome.ok_line, "wrote 2 zones to /tmp/Corefile")

    def test_write_updates_corefile_single_line_and_succeeds_on_rerun(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            core = self.corefile(root, self.ZONE)
            up = self.upstream(root / "upstream", ["b.steamcontent.com", "a.steamcontent.com"])

            wrote = self.run_lancache("--write", "--corefile", str(core), "--upstream", str(up))
            self.assertEqual(wrote.returncode, 0, wrote.stderr)
            self.assertIn(f"wrote 2 zones to {core}", wrote.stdout)
            self.assertIn("    a.steamcontent.com b.steamcontent.com:53 {", core.read_text(encoding="utf-8"))

            check = self.run_lancache("--corefile", str(core), "--upstream", str(up))
            self.assertEqual(check.returncode, 0, check.stderr)
            self.assertIn("2 zones match upstream", check.stdout)


SOPS_STUB = os.path.join(TESTS_DIR, "sops-stub.py")


class NtfyCredentialsTest(unittest.TestCase):
    """Deep-seam and CLI contract tests for `ntfy-credentials-check.py` (ADR-0043).

    Tests the pure judgement (`judge` / `render`), PyYAML `read_access_from_yaml`, and the real
    `git show HEAD:` + `sops -d` + poisoned `GIT_*` hook seam using a temp git checkout and
    `scripts/tests/sops-stub.py`.
    """

    HASH = "$2a$10$" + "a" * 53

    def setUp(self):
        self.ntfy = load_ntfy()

    def secret(self, **overrides) -> dict:
        data = {
            "NTFY_AUTH_USERS": f"publisher:{self.HASH}:user",
            "NTFY_AUTH_TOKENS": "publisher:tk_" + "b" * 29,
        }
        data.update(overrides)
        return data

    def make_ntfy_repo(
        self,
        access_yaml: str = '  NTFY_AUTH_ACCESS: "publisher:alerts:write-only"\n',
        commit: bool = True,
    ) -> pathlib.Path:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        repo = pathlib.Path(tmp.name)
        subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True, env=_git_env())
        subprocess.run(
            ["git", "-C", str(repo), "config", "user.email", "test@example.com"],
            check=True,
            capture_output=True,
            env=_git_env(),
        )
        subprocess.run(
            ["git", "-C", str(repo), "config", "user.name", "Test"],
            check=True,
            capture_output=True,
            env=_git_env(),
        )
        ntfy_dir = repo / "apps/ntfy"
        ntfy_dir.mkdir(parents=True)
        (ntfy_dir / "configmap.yaml").write_text(
            "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: ntfy-env\ndata:\n" + access_yaml,
            encoding="utf-8",
        )
        (ntfy_dir / "ntfy-secret.sops.yaml").write_text(
            "apiVersion: v1\nkind: Secret\nstringData:\n  NTFY_AUTH_USERS: enc\n",
            encoding="utf-8",
        )
        if commit:
            subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True, env=_git_env())
            subprocess.run(
                ["git", "-C", str(repo), "commit", "-q", "-m", "init"],
                check=True,
                capture_output=True,
                env=_git_env(),
            )
        return repo

    def run_cli_repo(
        self,
        repo: pathlib.Path,
        *,
        sops_values: dict | None = None,
        sops_fail: str | None = None,
        with_age_key: bool = True,
        with_sops: bool = True,
        poison_git_env: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        bindir = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, bindir, True)
        fake_home = bindir / "home"
        fake_home.mkdir()

        env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "STUB_SOPS_", "SOPS_"))}
        if with_sops:
            sops_bin = bindir / "sops"
            shutil.copy(SOPS_STUB, sops_bin)
            sops_bin.chmod(0o755)
            env["PATH"] = f"{bindir}:{env.get('PATH', '')}"
        else:
            # Expose only `git` on PATH so a system-installed `/usr/bin/sops` never masks
            # the missing-sops error path.
            real_git = shutil.which("git")
            if real_git is None:
                self.skipTest("git not found in PATH")
            (bindir / "git").symlink_to(real_git)
            env["PATH"] = str(bindir)
        env["HOME"] = str(fake_home)
        if with_age_key:
            key_file = bindir / "age.key"
            key_file.write_text("AGE-SECRET-KEY-TEST\n", encoding="utf-8")
            env["SOPS_AGE_KEY_FILE"] = str(key_file)
        if sops_values is not None:
            env["STUB_SOPS_VALUES"] = json.dumps(sops_values)
        if sops_fail is not None:
            env["STUB_SOPS_FAIL"] = sops_fail
        if poison_git_env:
            # Simulate `git push` hook env vars pointing elsewhere.
            env["GIT_DIR"] = str(bindir / "wrong-hook.git")
            env["GIT_WORK_TREE"] = str(bindir / "wrong-worktree")
            env["GIT_INDEX_FILE"] = str(bindir / "wrong-index")

        return subprocess.run(
            [sys.executable, NTFY, "--repo", str(repo)],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )

    # -- the judgement, over two literals ----------------------------------

    def test_a_good_secret_has_no_problems(self):
        assessed = self.ntfy.judge(self.secret(), "publisher:alerts:write-only")
        self.assertEqual(assessed.problems, ())
        self.assertEqual(assessed.users, {"publisher": "user"})
        outcome = self.ntfy.render(assessed)
        self.assertEqual(outcome.status, audit_common.Status.CLEAN)
        self.assertEqual(outcome.ok_line, "OK (1 users match ntfy's startup rules)")

        users, found = self.ntfy.problems(self.secret(), "publisher:alerts:write-only")
        self.assertEqual(found, [])
        self.assertEqual(users, {"publisher": "user"})

    def test_a_token_one_character_too_long_is_named(self):
        """The 2026-11-25 outage: `tk_` + 30 was generated where ntfy wants `tk_` + 29."""
        assessed = self.ntfy.judge(
            self.secret(NTFY_AUTH_TOKENS="publisher:tk_" + "b" * 30), ""
        )
        self.assertEqual(len(assessed.problems), 1, assessed.problems)
        self.assertIn("NTFY_AUTH_TOKENS", assessed.problems[0])
        self.assertIn("exactly 32", assessed.problems[0])
        outcome = self.ntfy.render(assessed)
        self.assertEqual(outcome.status, audit_common.Status.FOUND)
        self.assertIn("FAIL — ntfy would refuse to start on this:", outcome.summary)

    def test_both_texts_are_judged_in_one_call(self):
        """A case that had to call three functions would not pin the ordering contract."""
        assessed = self.ntfy.judge(
            self.secret(), "publisher:alerts:write-only,publisher:bad topic!:rw"
        )
        self.assertEqual(len(assessed.problems), 1, assessed.problems)
        self.assertIn("topic pattern", assessed.problems[0])

    def test_a_broken_users_table_is_the_whole_answer(self):
        """Tokens and access are checked AGAINST it, so its failure short-circuits the judgement."""
        assessed = self.ntfy.judge(
            self.secret(NTFY_AUTH_USERS="publisher:not-a-bcrypt-hash:user"), "publisher:alerts:rw"
        )
        self.assertEqual(assessed.users, {})
        self.assertEqual(len(assessed.problems), 1, assessed.problems)
        self.assertIn("bcrypt", assessed.problems[0])

    # -- YAML ConfigMap parsing --------------------------------------------

    def test_read_access_from_yaml_handles_yaml_forms_and_errors(self):
        single_quoted = (
            "kind: ConfigMap\ndata:\n    NTFY_AUTH_ACCESS: 'publisher:alerts:ro' # comment\n"
        )
        self.assertEqual(self.ntfy.read_access_from_yaml(single_quoted), "publisher:alerts:ro")

        folded = (
            "kind: ConfigMap\ndata:\n  NTFY_AUTH_ACCESS: >-\n    publisher:alerts:wo\n"
        )
        self.assertEqual(self.ntfy.read_access_from_yaml(folded), "publisher:alerts:wo")

        empty = "kind: ConfigMap\ndata:\n  NTFY_AUTH_ACCESS: null\n"
        self.assertEqual(self.ntfy.read_access_from_yaml(empty), "")

        with self.assertRaises(audit_common.AuditError):
            self.ntfy.read_access_from_yaml("kind: ConfigMap\ndata:\n  OTHER: value\n")
        with self.assertRaises(audit_common.AuditError):
            self.ntfy.read_access_from_yaml("kind: ConfigMap\ndata:\n  NTFY_AUTH_ACCESS: [a, b]\n")
        with self.assertRaises(audit_common.AuditError):
            self.ntfy.read_access_from_yaml("not: [valid: yaml")

    # -- real git HEAD: + sops-stub + hook isolation -----------------------

    def test_cli_reads_committed_head_under_poisoned_git_hook_env_and_passes(self):
        repo = self.make_ntfy_repo(
            access_yaml="  NTFY_AUTH_ACCESS: >-\n    publisher:alerts:wo\n"
        )
        # Dirty uncommitted worktree must be ignored; only HEAD: is checked before push.
        (repo / "apps/ntfy/configmap.yaml").write_text(
            'apiVersion: v1\nkind: ConfigMap\ndata:\n  NTFY_AUTH_ACCESS: "unknown:topic:rw"\n',
            encoding="utf-8",
        )

        proc = self.run_cli_repo(
            repo, sops_values={"stringData": self.secret()}, poison_git_env=True
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            proc.stdout,
            "ntfy-credentials-check: OK (1 users match ntfy's startup rules)\n",
        )
        self.assertEqual(proc.stderr, "")

    def test_cli_reports_bad_committed_credential_via_sops_stub_with_exit_1(self):
        repo = self.make_ntfy_repo()
        proc = self.run_cli_repo(
            repo,
            sops_values={"stringData": self.secret(NTFY_AUTH_TOKENS="publisher:tk_" + "b" * 30)},
        )
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertIn("FAIL — ntfy would refuse to start on this:", proc.stderr)
        self.assertIn("exactly 32", proc.stderr)
        self.assertIn("parseTokens rejects the WHOLE list", proc.stderr)

    def test_cli_exits_2_on_sops_failure_or_missing_binary(self):
        repo = self.make_ntfy_repo()

        failed = self.run_cli_repo(repo, sops_fail="json")
        self.assertEqual(failed.returncode, 2, failed.stderr)
        self.assertEqual(failed.stdout, "")
        self.assertIn("sops could not decrypt", failed.stderr)
        self.assertNotIn("would refuse to start", failed.stderr)

        missing = self.run_cli_repo(repo, with_sops=False)
        self.assertEqual(missing.returncode, 2, missing.stderr)
        self.assertEqual(missing.stdout, "")
        self.assertIn("sops is not installed", missing.stderr)

    def test_cli_skips_cleanly_without_age_key_or_checkout_file(self):
        repo = self.make_ntfy_repo()
        no_key = self.run_cli_repo(repo, with_age_key=False)
        self.assertEqual(no_key.returncode, 0, no_key.stderr)
        self.assertEqual(no_key.stdout, "")
        self.assertIn("SKIP (no age key on this machine", no_key.stderr)

        empty_dir = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, empty_dir, True)
        no_file = self.run_cli_repo(empty_dir, with_age_key=True)
        self.assertEqual(no_file.returncode, 0, no_file.stderr)
        self.assertEqual(no_file.stdout, "")
        self.assertIn("SKIP (apps/ntfy is not in this checkout)", no_file.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
