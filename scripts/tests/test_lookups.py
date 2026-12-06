"""The Read-Only Lookup's contract: TWO answers, ONE seam, and the ports it asks through (#473).

THE BUG THIS FILE EXISTS FOR. `scripts/query.sh` promised `0` answered / `2` could not look, and
delivered neither reliably: `${1:?usage}` exits 1 in a non-interactive bash, the untrapped `jq`
handed out jq's own 2–5 from the assignment, and `set -e` made every one of those look like the
script's answer. Nobody noticed because nothing asserted the contract — `query.sh` had the same
zero tests the wizard beside it had. So this suite pins the two answers at BOTH ends:

  * `SurfacePortsTest` — the module in-process, three recording ports, no PATH and no cluster:
    which Service, which port, which proxy path, how the query string is encoded, which header
    carries the token, which filter is jq asked for.
  * `ExitContractTest` — the REAL entry point (`bash scripts/query.sh`) with a PATH this suite
    builds: three stubs (kubectl-proxy-stub.py, curl-stub.py, jq-stub.py) plus symlinks to exactly
    `bash`, `dirname` and `python3`. That is what makes "kubectl is not on PATH" true by
    construction rather than a claim about the host (#406's lesson: a real binary in /usr/bin
    answered for a stub and the case failed saying nothing about the code).

Both ends matter, and neither substitutes for the other. The in-process cases can say what the
module DECIDED; only the entry-point cases can say that a decision arrives as the right status —
which is the part the shell used to ruin, and the part a caller scripts against.

WHY THE PORTS ARE INJECTED AND NOT JUST STUBBED ON PATH. A stub can only be asked "what did the
process receive"; a `Ports` value can also be told what to ANSWER, including a failure, so the
refusal paths (`kubectl` non-zero, `curl` unreachable, an unset credential, a jq filter that does
not compile) are three lines each rather than a fixture tree. The exit-code halves of those paths
are then asserted through the real entry point above.

WHAT IS DELIBERATELY NOT HERE: PromQL and LogsQL semantics, whether the stores are reachable, and
whether jq really filters (that is jq's contract, not this module's — hence jq-stub.py, which
records the filter and reproduces jq's exit statuses instead of pretending to evaluate them).
Those are the live questions `mise run vmq` / `mise run vlogs` / `mise run pve-api` answer.

`WizardStageFourTest` is the one part of `scripts/wizard-openwrt-log-intake.sh` an offline suite
can judge: the wizard is interactive (it reads a human's answers), so what is asserted is the shape
of the hand-off — Stage 4 asks this module, and neither the store's identity nor a background
`kubectl port-forward` leaks back into the wizard.

Usage: uv run scripts/tests/test_lookups.py   (a stage: `validate:test-lookups`)
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import tomllib
import unittest

HERE = pathlib.Path(__file__).resolve().parent
SCRIPTS = HERE.parent
REPO = SCRIPTS.parent
CONFIG = REPO / ".mise" / "config.toml"
QUERY = SCRIPTS / "query.sh"
WIZARD = SCRIPTS / "wizard-openwrt-log-intake.sh"

if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import audit_common  # noqa: E402
import lookups  # noqa: E402
from harness import SYSTEM_TOOLS, install_stub, system_path  # noqa: E402

MONITORING_NS = "monitoring"
METRICS_PREFIX = (
    f"/api/v1/namespaces/{MONITORING_NS}/services/vmsingle-victoria-metrics-k8s-stack:8428/proxy/api/v1/query?query="
)
LOGS_PREFIX = (
    f"/api/v1/namespaces/{MONITORING_NS}/services/vlsingle-victoria-metrics-k8s-stack:9428"
    f"/proxy/select/logsql/query?query="
)

# The two names and two ports the module is the only place for, asserted as such below.
STORE_FACTS = (
    "vmsingle-victoria-metrics-k8s-stack",
    "vlsingle-victoria-metrics-k8s-stack",
    "8428",
    "9428",
)

STUBS = {
    "kubectl": HERE / "kubectl-proxy-stub.py",
    "curl": HERE / "curl-stub.py",
    "jq": HERE / "jq-stub.py",
    # The adapter names a RUNNER now (`uv`, #537), not an interpreter. A stub rather than the
    # real uv: a real one would sync a project environment inside a temp directory, and the
    # contract this suite is about is the argv the adapter passes, which the stub records.
    "uv": HERE / "uv-stub.py",
}

# The programs `scripts/query.sh` reaches through PATH — `SYSTEM_TOOLS`, shared with test_shim.py
# through `scripts/tests/harness.py` (#477), which is where the argument for naming them (a PATH
# asserted rather than assumed, #406) and for symlinking python3 to THIS interpreter lives.


# ---------------------------------------------------------------- recording ports
@dataclass
class ProxyPort:
    """Stands in for the apiserver service proxy: records each path, answers or refuses."""

    answer: str = ""
    error: str | None = None
    calls: list[str] = field(default_factory=list)

    def __call__(self, path: str) -> str:
        self.calls.append(path)
        if self.error is not None:
            raise audit_common.AuditError(self.error)
        return self.answer


@dataclass
class HttpPort:
    """Stands in for curl: records (url, headers, insecure), answers or refuses."""

    answer: str = ""
    error: str | None = None
    calls: list[tuple[str, dict[str, str], bool]] = field(default_factory=list)

    def __call__(self, url: str, headers: dict[str, str], insecure: bool) -> str:
        self.calls.append((url, dict(headers), insecure))
        if self.error is not None:
            raise audit_common.AuditError(self.error)
        return self.answer


@dataclass
class JqPort:
    """Stands in for jq: records (document, filter), answers or refuses."""

    answer: str = ""
    calls: list[tuple[str, str]] = field(default_factory=list)

    def __call__(self, document: str, expression: str) -> str:
        self.calls.append((document, expression))
        return self.answer


def production_lookalike() -> tuple[lookups.Ports, ProxyPort, HttpPort, JqPort]:
    """A `Ports` whose three members are recorders — the module under test, nothing else."""
    proxy, http, jq = ProxyPort(), HttpPort(), JqPort()
    return lookups.Ports(proxy=proxy, http=http, jq=jq), proxy, http, jq


PVE_ENV = {"PROXMOX_VE_ENDPOINT": "https://pve.example:8006", "PROXMOX_VE_API_TOKEN": "root@pam!agent=SECRET"}


# ---------------------------------------------------------------- the module's decisions
class SurfacePortsTest(unittest.TestCase):
    """What each surface ASKS FOR, asserted at the ports rather than through a process."""

    maxDiff = None

    def test_prom_asks_the_metrics_store_through_the_apiserver_proxy(self):
        ports, proxy, _, _ = production_lookalike()
        proxy.answer = '{"status": "success"}'

        out = lookups.prom('up{job="kubelet"}', ports)

        self.assertEqual(proxy.calls, [METRICS_PREFIX + "up%7Bjob%3D%22kubelet%22%7D"])
        self.assertEqual(out, '{\n    "status": "success"\n}\n')

    def test_a_logsql_query_is_encoded_delimiter_by_delimiter_and_capped(self):
        """A LogsQL query is nothing but delimiters, so the encoding is the whole lookup.

        The cap is asserted here too: `limit` is fixed small in the module because a broad query
        can return hundreds of megabytes, and a caller who forgets it gets that by default.
        """
        ports, proxy, _, _ = production_lookalike()

        lookups.logs("source_stream:openwrt AND app:raenzo-intake", ports)

        self.assertEqual(
            proxy.calls,
            [LOGS_PREFIX + "source_stream%3Aopenwrt%20AND%20app%3Araenzo-intake&limit=20"],
        )

    def test_a_json_answer_is_pretty_printed_and_anything_else_comes_as_it_came(self):
        """The log store answers one JSON record per line, and an error page is HTML: neither parses.

        `python3 -m json.tool` used to do this from a subprocess and fall back to the raw text on
        failure; the fallback is the contract, so it is asserted rather than assumed.
        """
        ports, proxy, _, _ = production_lookalike()

        proxy.answer = '{"a": 1}'
        self.assertEqual(lookups.prom("up", ports), '{\n    "a": 1\n}\n')

        proxy.answer = 'up{instance="cp-0"} 1\n'  # what a plain-text store answer looks like
        self.assertEqual(lookups.prom("up", ports), 'up{instance="cp-0"} 1\n')

        proxy.answer = "no trailing newline"
        self.assertEqual(lookups.prom("up", ports), "no trailing newline\n")

    def test_pve_sends_the_token_as_a_header_and_applies_the_default_filter(self):
        """The token is a header, never a query parameter: a URL ends up in logs and in `ps`."""
        ports, _, http, jq = production_lookalike()
        http.answer = '{"data": [{"id": "node/pve"}]}'
        jq.answer = '[{"id": "node/pve"}]\n'

        out = lookups.pve(
            "/nodes/pve/status", ports=ports, env={**PVE_ENV, "PROXMOX_VE_ENDPOINT": "https://pve.example:8006/"}
        )

        self.assertEqual(
            http.calls,
            [
                (
                    "https://pve.example:8006/api2/json/nodes/pve/status",
                    {"Authorization": "PVEAPIToken=root@pam!agent=SECRET"},
                    False,
                )
            ],
            "the endpoint's trailing slash is normalised and the token is a header",
        )
        self.assertEqual(jq.calls, [('{"data": [{"id": "node/pve"}]}', ".data")])
        self.assertEqual(out, '[{"id": "node/pve"}]\n', "the answer is jq's output, not a re-render")

    def test_a_custom_filter_reaches_jq_unchanged(self):
        ports, _, _, jq = production_lookalike()

        lookups.pve("/nodes", ".[] | {id, status}", ports=ports, env=PVE_ENV)

        self.assertEqual([call[1] for call in jq.calls], [".[] | {id, status}"])

    def test_the_pve_lookup_refuses_an_unset_credential_without_asking_anything(self):
        """Unset credentials are "could not look", not a 401 that reads as a rejected token.

        Each of the three shapes is a different mistake: neither set, endpoint set and the token
        missing, and the token set with a blank endpoint. The message names the variable, because
        "PVE refused" would send a reader to the hypervisor instead of to their shell.
        """
        cases = (
            ({}, "PROXMOX_VE_ENDPOINT"),
            ({"PROXMOX_VE_ENDPOINT": "https://pve.example:8006"}, "PROXMOX_VE_API_TOKEN"),
            (
                {"PROXMOX_VE_ENDPOINT": "https://pve.example:8006", "PROXMOX_VE_API_TOKEN": ""},
                "PROXMOX_VE_API_TOKEN",
            ),
        )
        for env, missing in cases:
            ports, _, http, jq = production_lookalike()
            with self.assertRaises(audit_common.AuditError) as caught:
                lookups.pve("/nodes", ports=ports, env=env)
            self.assertIn(missing, str(caught.exception))
            self.assertEqual((http.calls, jq.calls), ([], []), "nothing to ask, so nothing was asked")

    def test_only_the_checkouts_own_flag_arms_tls_verification_skipping(self):
        """`-k` is a checkout's decision, never a default — and only the literal `true` means yes."""
        for value, expected in (("true", True), ("1", False), ("yes", False), (None, False)):
            env = dict(PVE_ENV)
            if value is not None:
                env["PROXMOX_VE_INSECURE"] = value
            ports, _, http, _ = production_lookalike()
            lookups.pve("/nodes", ports=ports, env=env)
            self.assertIs(http.calls[0][2], expected, f"PROXMOX_VE_INSECURE={value!r}")

    def test_a_pve_transport_failure_names_the_surface_it_could_not_read(self):
        ports, _, http, _ = production_lookalike()
        http.error = "curl failed (exit 6): curl: (6) Could not resolve host: pve.example"

        with self.assertRaises(audit_common.AuditError) as caught:
            lookups.pve("/nodes", ports=ports, env=PVE_ENV)

        message = str(caught.exception)
        self.assertIn("PVE API GET /nodes failed on https://pve.example:8006", message)
        self.assertIn("Could not resolve host", message, "the program's own reason is the useful half")


# ---------------------------------------------------------------- the entry point's answers
class ExitContractTest(unittest.TestCase):
    """`bash scripts/query.sh …` over a PATH this suite builds: the contract a caller scripts on."""

    maxDiff = None

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)
        self.stubs = self.root / "stubs"
        self.stubs.mkdir()
        for name, source in STUBS.items():
            install_stub(source, self.stubs / name)
        self.system = system_path(self.root / "system-bin")
        self.logs = {name: self.root / f"{name}.log" for name in STUBS}

    def stubs_without(self, *missing: str) -> pathlib.Path:
        """A stub directory holding every stub BUT those named — how "this tool is missing" is said.

        The case that needs it is the one for a tool BELOW the runner: with `uv` on PATH the
        adapter gets as far as the module, which is where a missing kubectl is answered. Dropping
        uv as well would re-answer it one level too early.
        """
        out = self.root / f"stubs-no-{'-'.join(missing)}"
        out.mkdir(exist_ok=True)
        for name, source in STUBS.items():
            if name not in missing:
                install_stub(source, out / name)
        return out

    def run_query(self, *args: str, path: str | None = None, env: dict[str, str] | None = None):
        """Run the adapter with a controlled PATH; every stub logs into this case's own file."""
        environment = {k: v for k, v in os.environ.items() if not k.startswith(("STUB_", "PROXMOX_"))}
        environment["PATH"] = path if path is not None else f"{self.stubs}:{self.system}"
        for name, log in self.logs.items():
            environment[f"STUB_{name.upper()}_LOG"] = str(log)
        environment.update(env or {})
        return subprocess.run(
            [str(self.system / "bash"), str(QUERY), *args],
            capture_output=True,
            text=True,
            env=environment,
            check=False,
        )

    def recorded(self, name: str) -> list[dict]:
        log = self.logs[name]
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line]

    # -- the PATH itself ---------------------------------------------------

    def test_the_system_path_holds_the_named_tools_and_nothing_else(self):
        """What makes "no kubectl on PATH" true rather than assumed (#406).

        The missing-tool case below asserts from this directory, so a file appearing beside the
        three tools — a kubectl symlink added to "make it work", a `/usr/bin` prefix creeping
        back in — silently re-answers it.
        """
        self.assertEqual(sorted(entry.name for entry in self.system.iterdir()), sorted(SYSTEM_TOOLS))
        self.assertTrue(all(entry.is_symlink() for entry in self.system.iterdir()), "copies drift, links do not")

    # -- the two answers ---------------------------------------------------

    def test_no_surface_is_exit_2_not_the_shells_1(self):
        """The #473 bug in one line: `${1:?usage}` exits 1 where the header promised 2.

        `1` is the audit family's "found something". A lookup that has been asked nothing has not
        found anything, and a caller distinguishing "empty answer" from "could not look" cannot
        afford the two to collide.
        """
        result = self.run_query()

        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(result.stdout, "", "a refusal must not answer on stdout")
        self.assertIn("usage:", result.stderr)

    def test_a_missing_expression_is_exit_2(self):
        for surface in ("prom", "logs"):
            result = self.run_query(surface)
            self.assertEqual(result.returncode, 2, f"{surface}: {result.stderr}")
            self.assertEqual(result.stdout, "")
            self.assertIn("usage:", result.stderr)

    def test_an_unknown_surface_is_exit_2(self):
        result = self.run_query("grafana", "up")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('unknown surface "grafana"', result.stderr)
        self.assertIn("usage:", result.stderr)

    def test_a_surplus_argument_is_exit_2(self):
        result = self.run_query("prom", "up", "extra")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("take", result.stderr)

    def test_a_missing_kubectl_is_exit_2(self):
        result = self.run_query("prom", "up", path=f"{self.stubs_without('kubectl')}:{self.system}")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertIn("kubectl not found in PATH", result.stderr)

    def test_a_missing_runner_is_exit_2(self):
        """The runner is a tool like kubectl: its absence is "could not look", not a 127.

        Since #537 that tool is `uv` — the adapter no longer looks for `python3` at all, so a
        machine with an interpreter but no uv is exactly the machine this answer is for.
        """
        bash_only = system_path(self.root / "bash-only", ("bash",))
        result = self.run_query("prom", "up", path=str(bash_only))
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("uv not found in PATH", result.stderr)

    def test_the_adapter_names_the_repository_and_a_locked_environment(self):
        """Which environment the adapter asks for is the half of the contract the swap changed.

        The stub resolves nothing (it records the argv, then execs the script under this
        interpreter), so no real uv, no `.venv` and no network enter the case. What is pinned is
        what a caller can be broken by: `--project` names THIS repository (which is what makes the
        adapter work from any cwd), and `--locked` is present because looking something up in the
        cluster must never rewrite `uv.lock` as a side effect.
        """
        body = '{"status": "success", "data": {"resultType": "vector", "result": []}}\n'
        result = self.run_query("prom", "up", env={"STUB_KUBECTL_BODY": body})
        self.assertEqual(result.returncode, 0, result.stderr)

        (call,) = self.recorded("uv")
        argv = call["argv"]
        self.assertEqual(argv[:3], ["--quiet", "--locked", "--project"], argv)
        self.assertEqual(argv[3], str(QUERY.parent.parent), "--project must name the repository root")
        self.assertEqual(argv[4], str(QUERY.parent / "lookups.py"))
        self.assertEqual(argv[5:], ["prom", "up"], "the query reaches the module unaltered")

    def test_a_failing_kubectl_is_exit_2_and_its_reason_is_kept(self):
        result = self.run_query(
            "prom",
            "up",
            env={"STUB_KUBECTL_FAIL": 'error from server (NotFound): services "vmsingle" not found'},
        )
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertIn("kubectl get --raw failed (exit 1)", result.stderr)
        self.assertIn("services", result.stderr)

    def test_an_answer_is_stdout_and_exit_0(self):
        """The happy path through the REAL adapter: the path the stub saw is the path asserted.

        This is the one case that pins the whole chain — bash adapter, module, adapter, PATH —
        so a shell rewrite that dropped an argument or re-quoted the query would fail here rather
        than silently asking the store something else.
        """
        body = '{"status": "success", "data": {"resultType": "vector", "result": []}}\n'
        result = self.run_query("prom", 'up{job="kubelet"}', env={"STUB_KUBECTL_BODY": body})

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "", "an answer says nothing on stderr")
        self.assertEqual(result.stdout, json.dumps(json.loads(body), indent=4) + "\n")
        (call,) = self.recorded("kubectl")
        self.assertEqual(call["argv"], ["get", "--raw", METRICS_PREFIX + "up%7Bjob%3D%22kubelet%22%7D"])

    def test_pve_without_the_credential_is_exit_2_and_never_asks_curl(self):
        result = self.run_query("pve", "/nodes")

        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("PROXMOX_VE_ENDPOINT is unset", result.stderr)
        self.assertEqual(self.recorded("curl"), [], "there is nothing to send without a token")

    def test_pve_puts_the_token_in_a_header_and_the_filter_through_jq(self):
        result = self.run_query(
            "pve",
            "/nodes",
            env={
                **PVE_ENV,
                "STUB_CURL_BODY": '{"data": [{"id": "node/pve"}]}',
                "STUB_JQ_BODY": '[{"id": "node/pve"}]\n',
            },
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, '[{"id": "node/pve"}]\n')
        (curl,) = self.recorded("curl")
        self.assertEqual(
            curl["argv"],
            [
                "-fsS",
                "-H",
                "Authorization: PVEAPIToken=root@pam!agent=SECRET",
                "https://pve.example:8006/api2/json/nodes",
            ],
        )
        (jq,) = self.recorded("jq")
        self.assertEqual(jq["argv"], [".data"])
        self.assertEqual(jq["stdin"], '{"data": [{"id": "node/pve"}]}', "curl's body is what jq filters")

    def test_only_the_checkouts_own_flag_adds_k(self):
        """`PROXMOX_VE_INSECURE=true` is the only spelling that skips TLS verification."""
        for value, expected in (("true", True), ("1", False)):
            self.logs["curl"].unlink(missing_ok=True)
            result = self.run_query(
                "pve", "/nodes", env={**PVE_ENV, "PROXMOX_VE_INSECURE": value, "STUB_CURL_BODY": "{}"}
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            (curl,) = self.recorded("curl")
            self.assertEqual("-k" in curl["argv"], expected, f"PROXMOX_VE_INSECURE={value!r}")

    def test_a_broken_jq_filter_is_exit_2_not_jqs_own_status(self):
        """The second half of the #473 bug: `set -e` handed jq's 3 straight out of the assignment.

        jq exits 3 for a filter that does not compile and 2 for a usage error. A caller reading
        statuses cannot tell either from the contract's answers, so both become 2 — "could not
        look" — and jq's stderr line is what says which.
        """
        result = self.run_query(
            "pve", "/nodes", env={**PVE_ENV, "STUB_CURL_BODY": "{}", "STUB_JQ_FAIL": "3"}
        )

        self.assertEqual(result.returncode, 2, "jq's own status must not escape as the lookup's")
        self.assertEqual(result.stdout, "")
        self.assertIn("jq failed (exit 3)", result.stderr)


# ---------------------------------------------------------------- the wizard's hand-off
class WizardStageFourTest(unittest.TestCase):
    """Stage 4 of the intake wizard, as TEXT — the hand-off, not the conversation.

    The wizard walks a human through router changes, so it cannot run offline; what it must not do
    is keep its own copy of what the module owns. Until #473 stage 4 repeated the log store's
    Service name and port and opened its own `kubectl port-forward`, which the exit path killed
    only if it got that far — the leak the apiserver proxy exists to remove.
    """

    def setUp(self):
        self.text = WIZARD.read_text(encoding="utf-8")

    def test_stage_four_asks_the_lookup_adapter(self):
        self.assertIn('"$QUERY" logs', self.text)
        self.assertIn("source_stream:openwrt AND app:raenzo-intake", self.text, "the query it asks")

    def test_the_wizard_starts_no_background_process(self):
        """The leak the proxy removes: a `kubectl port-forward` this file forgot to kill.

        Two assertions, because they catch different edits: the literal word catches a tunnel
        restored by name, and the trailing `&` catches ANY job started in the background — which
        is the shape that leaks whether or not it is a port-forward.
        """
        background = [line for line in self.text.splitlines() if re.search(r"(?<![&>])\s&\s*(#.*)?$", line)]
        self.assertEqual(background, [], "a background job needs a trap, and this stage needs no job")
        for leak in ("port-forward", "19428", "pf_pid"):
            self.assertNotIn(leak, self.text, "the lookup goes through the apiserver proxy, not a local port")

    def test_the_two_stores_are_named_once_in_the_repo(self):
        """One place each, asserted as such — a second copy is how the wizard's port went stale."""
        holders = {}
        for path in sorted(SCRIPTS.rglob("*")):
            if path.suffix not in {".py", ".sh"} or HERE in path.parents:
                continue
            text = path.read_text(encoding="utf-8")
            found = {needle for needle in STORE_FACTS if needle in text}
            if found:
                holders[path.name] = found

        self.assertEqual(list(holders), ["lookups.py"], f"the stores are named in {sorted(holders)}")
        self.assertEqual(holders["lookups.py"], set(STORE_FACTS))

    def test_the_librarys_shellcheck_suppressions_are_narrow(self):
        """A file-scope `disable` also silences the repo's own code below the marker (#473).

        The vendored library still carries its five findings; they are suppressed one at a time,
        at the line or the function that raises them, so a real finding below the marker survives.
        """
        self.assertNotIn("shellcheck disable=SC1087,SC2329", self.text, "no file-scope disable")
        self.assertEqual(self.text.count("# shellcheck disable=SC1087"), 1)
        self.assertEqual(self.text.count("# shellcheck disable=SC2329"), 4, "the four unused helpers")


class MiseRowTest(unittest.TestCase):
    """The three shortcut rows: they forward, and spell no part of the contract themselves.

    One level above the adapter, the same bug lived: a row reading `"${1:?usage: …}"` exits 1
    from sh, so `mise run vmq` with no expression answered 1 above a command whose header
    promises 2. A row that forwards its arguments cannot get that wrong, and the refusal — was
    the expression missing, or the credential, or kubectl? — stays in the one place that is
    tested. `mise run <task>` reaches status 2 through this, which is what a script in a runbook
    actually sees.
    """

    def setUp(self):
        with open(CONFIG, "rb") as fh:
            self.tasks = tomllib.load(fh)["tasks"]

    def body(self, name):
        run = self.tasks[name].get("run") or ""
        return " ".join(run) if isinstance(run, list) else run

    def test_each_row_forwards_its_arguments_to_the_adapter(self):
        for name, surface in (("vmq", "prom"), ("vlogs", "logs"), ("pve-api", "pve")):
            body = self.body(name)
            self.assertIn(f'exec scripts/query.sh {surface} "$@"', body, f"{name} does not delegate")

    def test_no_row_spells_its_own_usage_guard(self):
        for name in ("vmq", "vlogs", "pve-api"):
            body = self.body(name)
            self.assertNotIn(":?", body, f"{name}'s guard exits 1, which is not one of the two answers")
            self.assertNotIn(":-.data", body, f"{name} re-implements the module's default filter")

    def test_the_contract_suite_is_a_stage_of_the_pass(self):
        self.assertIn("scripts/tests/test_lookups.py", self.body("validate:test-lookups"))
        self.assertIn("validate:test-lookups", self.tasks["validate:checks"]["depends"])


if __name__ == "__main__":
    unittest.main()
