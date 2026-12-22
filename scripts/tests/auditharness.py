"""The audit family's shared contract and doubles — the harness, not a suite (#477).

Until this split, one 2 909-line `test_audits.py` held nine CLIs' worth of cases: a failure named
that file and nothing else, and a reader had to walk it top to bottom to find which member had
moved. What is GENUINELY shared lives here; each member's `test_<member>.py` holds its `Member`
row, its own cases, and a `class XAuditContract(SharedContract, AuditCase)` that inherits the rest.

WHAT IS SHARED, and why each thing is here rather than copied:

  * `Member`, `AuditCase` and `SharedContract` — the contract every member answers in. Stated ONCE
    because it is renegotiated as a family: a member that needed a change here would be changing
    the contract, which should be a deliberate act rather than a local edit.
  * the doubles (`STUB`, `TALOS_STUB`) and `AuditCase.run_audit`. Members reach the cluster only
    through `kubectl`, in the one shape `kubectl-stub.py` serves — a JSON document, because that is
    what `outcome.kubectl_json` asks for and it is the family's single read verb. So the seam
    these cases cross is the whole public interface — exit code, the one OK line on stdout, what a
    finding says on stderr — and nothing inside a member is touched.
  * the fixture vocabulary (`library`, `fixtures_for`, `drop`, `unclaim`, `in_namespace`, and
    `api_resources` for the one call that answers a document rather than a List). The captured
    objects under `scripts/tests/fixtures/` came from the API, not from hand, because a
    hand-written fixture proves only that the audit agrees with its author.
  * the recorded-output comparison (#450) — see `SharedContract.test_the_recorded_...`. Each
    member's `fixtures/audit/<program>/<case>.json` was captured from the CLI as it stood BEFORE
    the report moved into `outcome`, so the parity claim is a real before/after. Re-record with
    `UPDATE_GOLDEN=1 uv run scripts/tests/test_<member>.py`, in a change that says why the
    output moved.
  * `CheckoutCase` (a temporary git checkout) and the module loaders (`load_ns_audit`,
    `load_pv_audit`, `load_lancache`): a member's derivation is pure, so it can be
    asserted directly instead of through a subprocess. The derivations read git's INDEX — the same
    file source as the lint (#330) — so a temporary tree that is not a repository has no index, and
    that is cannot-run rather than "declares nothing".

DELIBERATELY NOT A SUITE: the name carries no `test_` prefix, so `validate:checks` and
`test_stage_list.py` do not treat it as one. Its neighbour `harness.py` is the cross-family half
(a hermetic git environment, a PATH built from named tools) — this module is the audit family's.

Run one member's suite: uv run scripts/tests/test_<member>.py
"""

from __future__ import annotations

import contextlib
import importlib.util
import inspect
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

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(TESTS_DIR))
SCRIPTS = os.path.join(REPO, "scripts")
# ns-audit imports outcome, and the in-process cases import the members themselves —
# exactly as test_lint.py puts scripts/ on the path to reach the lint's modules.
sys.path.insert(0, SCRIPTS)

from harness import git, init_git_repo  # noqa: E402
import outcome  # noqa: E402
import sources  # noqa: E402

STUB = os.path.join(TESTS_DIR, "kubectl-stub.py")
# The machine-API double, for the one member that reads files ON the nodes rather than objects in
# the cluster (`spegel-verify`, test_spegel_verify.py).
TALOS_STUB = os.path.join(TESTS_DIR, "talosctl-stub.py")
FIXTURES = os.path.join(TESTS_DIR, "fixtures")
# The recorded clean/finding output of every member (#450), captured from the PRE-change CLIs so
# the parity claim in `SharedContract` is a real before/after. `UPDATE_GOLDEN=1` re-records.
GOLDEN = os.path.join(FIXTURES, "audit")
UPDATE_GOLDEN = bool(os.environ.get("UPDATE_GOLDEN"))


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

    This row plus a `class X(SharedContract, AuditCase): member = MEMBER` line is all a
    new member costs, unless it also has behaviour of its own to assert — which is the point
    of the table: the contract is stated once, and a member's own rules live in its own
    class rather than in the shared one.

    Fields, all of which a member must supply except `runner`, `talos` and `empty_expects`:
      program       the prefix its messages carry, e.g. "pv-audit"
      script        the file to run
      runner        how to run it — defaulted to `uv run --quiet --locked`, which is how `mise`
                    runs every member. Kept as a field rather than inlined because it is the one
                    thing a member could need to differ on, and until #334 one did (`bash`, for
                    ns-audit); the override went with the bash script, so no row sets it today
      primary       the call whose failure stands for "the cluster is unreachable"
      clean         fixtures for a cluster it must call clean
      finding       fixtures for a cluster it must report on
      finding_name  something that finding must name, i.e. the object it is about
      empty_read    fixtures whose read comes back empty
      empty_exit    1 or 2: what it does instead of reporting clean — see the shared
                    empty-read test for why both answers are correct for some member
      empty_expects wording its stderr must carry in that case ("" to assert nothing)
      talos         node-side files, path -> contents, for the one member that reads through the
                    Talos machine API; `{{NODE}}` in the contents is the node's address, and a
                    path left out is a file that is not there (a finding, not an error)
      talos_finding the node-side files for the `finding` case when they differ from `talos`
                    (a file whose absence IS the finding), else None to reuse `talos`
      metrics_read  this member's primary read is the metrics store, so a case's world is
                    `query -> rows` rather than `resource -> objects`. The same world feeds the
                    in-process recorder and the real CLI (through the store's own envelope), so
                    the two levels cannot disagree about what they are looking at
      appliance     (api path -> payload) for the member whose second read is the appliance's REST
                    API. Supplied by its suite, because the world it answers from is that member's
                    fixture protocol, not the family's
      smoke          whether the real CLI can be run at all over the stubs. False for the one
                    member whose production read is an HTTP appliance: stubbing that is a server,
                    not a binary, and its in-process cases still cover the contract
    """

    program: str
    script: str
    runner: tuple[str, ...] = ("uv", "run", "--quiet", "--locked")
    primary: str
    clean: dict
    finding: dict
    finding_name: str
    empty_read: dict
    empty_exit: int
    empty_expects: str = ""
    talos: dict = dataclass_field(default_factory=dict)
    talos_finding: dict = None
    metrics_read: bool = False
    smoke: bool = True


class AuditCase(unittest.TestCase):
    """A cluster made of fixtures, and one audit run against it."""

    maxDiff = None

    def run_audit(
        self,
        member: Member,
        fixtures: dict,
        fail: tuple[str, ...] = (),
        talos: dict = None,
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
        os.makedirs(bindir)
        os.makedirs(fixture_dir)
        os.makedirs(talos_dir)
        kubectl = os.path.join(bindir, "kubectl")
        shutil.copyfile(STUB, kubectl)
        os.chmod(kubectl, 0o755)
        # Installed for every member, not just the one that uses it: a member reaching for
        # the machine API without declaring a fixture should fail loudly through the stub,
        # never fall through to a real talosctl and a real node.
        talosctl = os.path.join(bindir, "talosctl")
        shutil.copyfile(TALOS_STUB, talosctl)
        os.chmod(talosctl, 0o755)
        # The stubs are `#!/usr/bin/env python3` and the KERNEL executes them, so the PATH this
        # suite builds has to name an interpreter. Symlink the one running the suite rather than
        # inherit one: mise installs no `python3` since #537, and "it works here" must not be a
        # claim about whatever the host happens to have. Same rule as harness.system_path.
        os.symlink(sys.executable, os.path.join(bindir, "python3"))

        for resource, objects in fixtures.items():
            if not isinstance(objects, (dict, list)):
                continue  # the appliance's reader rides in the world; it is not a kubectl resource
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

        # A member whose read is the metrics store reaches it through the apiserver proxy, so the
        # ONE world in its row has to reach the real CLI too: this is the store's own envelope,
        # derived from the same rows the in-process recorder answers with.
        if member.metrics_read:
            raw = {
                expr: {"status": "success", "data": {"result": rows}}
                for expr, rows in fixtures.items()
            }
            with open(os.path.join(fixture_dir, "raw.json"), "w", encoding="utf-8") as fh:
                json.dump(raw, fh)

        env = dict(os.environ)
        env["PATH"] = bindir + os.pathsep + env["PATH"]
        env["STUB_FIXTURES"] = fixture_dir
        env["STUB_FILES"] = talos_dir
        # One switch for both stubs: a resource name (kubectl) or a node address (talosctl).
        env["STUB_FAIL"] = ",".join(fail)
        # How the member is meant to be run: `uv run --quiet --locked`, from its row, because that
        # is how `mise run <audit>` runs it and the project environment (pyproject.toml + uv.lock,
        # #537) is what provides anything it imports. A field rather than an inline constant
        # because that is the one thing a member could legitimately differ on — and until #334 one
        # did (`bash`).
        return subprocess.run(
            [*member.runner, member.script],
            capture_output=True,
            text=True,
            env=env,
            cwd=REPO,
            check=False,
        )

    def run_blind(self, member: Member):
        """A run that can only answer "could not look": a stub failure of the member's `primary`
        read, which is how every one of these readers breaks.
        """
        return self.run_in_process(member, member.clean, fail=(member.primary,))

    def run_in_process(
        self,
        member: Member,
        fixtures: dict,
        fail: tuple[str, ...] = (),
        talos: dict | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Run one audit member in-process against an injected `Sources` record."""
        recorder = sources_for(
            fixtures,
            failed=set(fail),
            talos=member.talos if talos is None else talos,
            primary=member.primary,
        )

        mod_name = pathlib.Path(member.script).stem.replace("-", "_")
        mod = load_audit(mod_name, member.script)
        params = inspect.signature(mod.main).parameters
        kwargs: dict[str, object] = {}
        if "reads" in params:
            kwargs["reads"] = recorder

        with in_process() as (out, err):
            rc = outcome.run_cli(member.program, lambda: mod.main(**kwargs))
        return subprocess.CompletedProcess(
            args=[member.script],
            returncode=rc,
            stdout=out.getvalue(),
            stderr=err.getvalue(),
        )


def sources_for(
    fixtures: dict,
    *,
    failed: set[str],
    talos: dict | None = None,
    primary: str = "",
    appliance=None,
) -> sources.Sources:
    """The environment as a record, answering from ONE case world.

    This is the seam every member's cases cross, and it takes the same `fixtures` a case is
    written in: `resource -> objects` for a member that reads the cluster, `query -> rows` for one
    that reads the metrics store, and an optional `"appliance"` callable for the one that reads the
    appliance. A member asking a verb its world does not populate fails through the recorder — the
    same rule the kubectl stub enforces — so a case cannot pass on a read it never declared.
    """

    def _parse_kubectl(args: tuple[str, ...]) -> tuple[str | None, str | None, str | None]:
        cmd = res = ns = None
        i = 0
        while i < len(args):
            arg = args[i]
            if arg in ("-n", "--namespace"):
                ns = args[i + 1] if i + 1 < len(args) else None
                i += 2
            elif arg.startswith("--namespace="):
                ns = arg.split("=", 1)[1]
                i += 1
            elif arg.startswith("-"):
                i += 1
            elif cmd is None:
                cmd = arg
                i += 1
            elif res is None:
                res = arg
                i += 1
            else:
                i += 1
        return cmd, res, ns

    def _read_fixture(name: str, args: tuple[str, ...]) -> dict:
        if name in failed:
            raise outcome.CouldNotLook(f"kubectl {' '.join(args)} failed: simulated failure for {name}")
        if name not in fixtures:
            raise outcome.CouldNotLook(f"kubectl {' '.join(args)} failed: no fixture for {name}")
        obj = fixtures[name]
        return obj if isinstance(obj, dict) else {"apiVersion": "v1", "kind": "List", "items": obj}

    def fake_kubectl(*args: str) -> dict:
        cmd, resource, namespace = _parse_kubectl(args)
        if cmd == "api-resources":
            return _read_fixture("api-resources", args)
        if cmd != "get" or not resource:
            raise outcome.CouldNotLook(f"kubectl {' '.join(args)} failed: unsupported invocation")
        items = [item for part in resource.split(",") for item in _read_fixture(part, args).get("items", [])]
        if namespace is not None:
            items = [o for o in items if (o.get("metadata") or {}).get("namespace") == namespace]
        return {"apiVersion": "v1", "kind": "List", "items": items}

    node_files = talos or {}

    def fake_talos(address: str, path: str):
        if address in failed:
            raise outcome.CouldNotLook(f"talosctl -n {address} read timed out after 60s")
        if path not in node_files:
            return None
        return node_files[path].replace("{{NODE}}", address)

    def fake_metrics(expr: str) -> list:
        if primary in failed:
            raise outcome.CouldNotLook(f"the metrics store did not answer ({expr.split()[0]} …)")
        if expr not in fixtures:
            raise outcome.CouldNotLook(f"no fixture for the query {expr.split()[0]} …")
        return fixtures[expr]

    # The appliance rides in the case's own world (`"appliance"`), or is handed in by a driver
    # that composes one for a failure case; either way there is ONE reader per run.
    answer = fixtures.get("appliance") if appliance is None else appliance

    def fake_appliance(path: str) -> object:
        if not callable(answer):
            raise outcome.CouldNotLook(f"the appliance was not expected to answer {path}")
        return answer(path)

    return sources.Sources(
        kubectl=fake_kubectl,
        talosctl=fake_talos,
        metrics=fake_metrics,
        appliance=fake_appliance,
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
        proc = self.run_in_process(self.member, self.member.clean)

        self.assertEqual(proc.returncode, 0, proc.stderr)
        # Exactly one line, and it is the machine-readable one: callers do
        # `mise run <audit> > /dev/null` to see the report, and read stdout as one line.
        self.assertEqual(len(proc.stdout.splitlines()), 1, proc.stdout)
        self.assertTrue(proc.stdout.startswith(f"{self.member.program}: OK"), proc.stdout)

    def test_cli_smoke_runs_clean_over_stub(self):
        """One real `uv run` subprocess smoke test per member over `kubectl`/`talosctl` stubs."""
        if not self.member.smoke:
            self.skipTest("this member's production read is not a binary a PATH stub can stand in for")
        proc = self.run_audit(self.member, self.member.clean)

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(proc.stdout.splitlines()), 1, proc.stdout)
        self.assertTrue(proc.stdout.startswith(f"{self.member.program}: OK"), proc.stdout)

    def test_a_finding_exits_one_names_its_object_and_keeps_stdout_clean(self):
        proc = self.run_in_process(self.member, self.member.finding, talos=self.member.talos_finding)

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
        proc = self.run_in_process(self.member, self.member.empty_read)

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
            proc = self.run_in_process(self.member, fixtures, talos=talos)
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

NS_AUDIT = os.path.join(SCRIPTS, "ns-audit.py")

PV_AUDIT = os.path.join(SCRIPTS, "pv-audit.py")

LANCACHE = os.path.join(SCRIPTS, "lancache-zones.py")


def load_audit(name: str, path: str):
    """Load an audit PEP 723 script as a module so its offline seam is directly testable."""
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def load_ns_audit():
    """ns-audit as a module, for the rules its CLI cannot state (its own seam).

    importlib rather than a package import: `scripts/ns-audit.py` is a uv-run entry point, not
    a module in a package, and `SCRIPTS` is already on sys.path above so
    its `outcome` import resolves. The reason is the same one the audit contracts
    share: one seam reads the tree (pure, offline, no cluster) and one reads
    the cluster, so the first can be asserted directly instead of through a subprocess.

    The module's own `program_name()` derives the prefix from sys.argv[0], so an in-process run
    would report as "test_ns_audit" — a case that asserts a message prefix must therefore patch
    argv[0], which `in_process()` below does once for every case that calls the entry point.
    """
    return load_audit("ns_audit", NS_AUDIT)


def load_pv_audit():
    """pv-audit as a module, exposing its offline git-index PV derivation seam."""
    return load_audit("pv_audit", PV_AUDIT)


def load_lancache():
    """lancache-zones as a module, exposing pure `judge()`, `render()`, and `parse_corefile()`."""
    return load_audit("lancache_zones", LANCACHE)


@contextlib.contextmanager
def in_process():
    """Capture stdout/stderr while calling an audit in-process through `outcome.run_cli`."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        yield out, err


class CheckoutCase(unittest.TestCase):
    """Shared temporary git-checkout harness for offline audit derivation tests."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)
        # A CHECKOUT, not a directory: derivations read what git is tracking (the index —
        # the same file source as the lint's, #330), so a temporary tree that is not a git
        # repository has no index and is cannot-run. `git init` is enough; no commit is made
        # (it would need a configured identity), and `write()` stages what it wrote.
        init_git_repo(self.root)

    def stage(self, *rels: str) -> None:
        """`git add` paths (or `-A`): the index is the file set the derivation reads."""
        git(self.root, "add", *(rels if rels else ("-A",)))

    def unstage(self, rel: str) -> None:
        """`git rm --cached`: the file stays on disk and leaves the index."""
        git(self.root, "rm", "-q", "--cached", rel)

    def write(self, rel: str, body: str, stage: bool = True) -> None:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(body), encoding="utf-8")
        if stage:
            self.stage(rel)


if __name__ == "__main__":  # pragma: no cover - a harness, not a suite
    print("scripts/tests/auditharness.py is imported by the member suites, not run", file=sys.stderr)
    raise SystemExit(2)
