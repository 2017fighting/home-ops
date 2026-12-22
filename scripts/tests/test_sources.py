"""The Source record's contract: four verbs, one failure, and the family's read floor.

CONTEXT.md "Source". This suite is about the INTERFACE, not about kubectl or TrueNAS: every case
answers from a double, so what is asserted is what a member can rely on —

  * a verb that cannot answer raises `CouldNotLook` and never calls `sys.exit` (a library that
    exits takes the caller's next step with it);
  * `talosctl` answers `None` for a path a node does not have, because a missing file is a FINDING
    for the member that reads it and not a reason to refuse the audit;
  * an absent binary, a timeout and an unreadable answer are the same sentence shape, worded
    where the knowledge lives (`_spawn` knows "not found in PATH", each verb knows its own nouns);
  * the appliance's HTTP statuses carry the READ they teach (#718: 69 bytes / 401 unquoted by
    `yq -r` against 67 / 200), because a message that said "rotate it" would destroy a working key;
  * and the floor: `sources.py` is the ONLY module in the family that spawns a process.

That last one is the acceptance criterion the whole change exists for, so it is asserted as a scan
over the members rather than as a convention: a member that grows its own `subprocess.run` fails
here, by name.
"""

from __future__ import annotations

import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

import lookups  # noqa: E402
import outcome  # noqa: E402
import sources  # noqa: E402
from harness import module_imports  # noqa: E402

SCRIPTS = pathlib.Path(__file__).resolve().parent.parent
# The Outcome family's members, plus the two modules that make up its answer and its repository
# read. A member missing from this list is a member whose "no second process path" claim is
# unchecked, so the list is stated once, here.
FAMILY = (
    "outcome.py",
    "sources.py",
    "manifests.py",
    "pvshape.py",
    "ns-audit.py",
    "pv-audit.py",
    "pvc-audit.py",
    "va-audit.py",
    "image-audit.py",
    "dataset-audit.py",
    "sizing-audit.py",
    "spegel-verify.py",
    "lancache-zones.py",
)


def failing(*, stderr: str = "", code: int = 1):
    """A `_spawn` that reports one program's failure, without running anything."""
    return mock.patch.object(
        sources,
        "_spawn",
        return_value=__import__("subprocess").CompletedProcess(["x"], code, "", stderr),
    )


class TheRecord(unittest.TestCase):
    def test_the_four_verbs_are_required(self):
        """No defaults: a record missing a verb is a construction error, not a late surprise."""
        with self.assertRaises(TypeError):
            sources.Sources(kubectl=lambda *a: {})

    def test_the_production_set_binds_the_four_adapters(self):
        self.assertIs(sources.SOURCES.kubectl, sources.kubectl_json)
        self.assertIs(sources.SOURCES.talosctl, sources.talos_file)
        self.assertIs(sources.SOURCES.metrics, sources.metric_rows)
        self.assertIs(sources.SOURCES.appliance, sources.appliance_get)


class TheFailure(unittest.TestCase):
    def test_an_absent_binary_names_the_tool_and_the_fix(self):
        with mock.patch.object(sources.subprocess, "run", side_effect=FileNotFoundError("nope")):
            with self.assertRaises(outcome.CouldNotLook) as caught:
                sources._spawn(["kubectl", "get", "ns"], what="kubectl get ns")
        self.assertEqual(str(caught.exception), "kubectl not found in PATH — run 'mise install'")

    def test_a_timeout_is_a_could_not_look_naming_the_seconds(self):
        with mock.patch.object(
            sources.subprocess, "run", side_effect=__import__("subprocess").TimeoutExpired("talosctl", 60)
        ):
            with self.assertRaises(outcome.CouldNotLook) as caught:
                sources.talos_file("10.0.0.1", "/etc/x.toml")
        self.assertIn("timed out after 60s", str(caught.exception))

    def test_the_first_stderr_line_is_the_reason(self):
        with failing(stderr="error: the server could not find the requested resource\nsecond line"):
            with self.assertRaises(outcome.CouldNotLook) as caught:
                sources.kubectl_json("get", "pv")
        self.assertEqual(
            str(caught.exception),
            "kubectl get pv failed: error: the server could not find the requested resource",
        )

    def test_a_program_that_says_nothing_reports_its_status(self):
        with failing(stderr="", code=7):
            with self.assertRaises(outcome.CouldNotLook) as caught:
                sources.kubectl_json("get", "pv")
        self.assertIn("exit 7", str(caught.exception))

    def test_unparseable_json_is_not_a_partial_parse(self):
        with mock.patch.object(
            sources, "_spawn", return_value=__import__("subprocess").CompletedProcess(["x"], 0, "{not json", "")
        ):
            with self.assertRaises(outcome.CouldNotLook) as caught:
                sources.kubectl_json("get", "pv")
        self.assertIn("returned unparseable JSON", str(caught.exception))

    def test_a_source_never_exits(self):
        """`sys.exit` from library code would take the caller's next step with it."""
        with failing(stderr="forbidden"):
            with self.assertRaises(outcome.CouldNotLook):
                sources.kubectl_json("get", "ns")


class TheNodeFile(unittest.TestCase):
    def test_a_path_the_node_does_not_have_is_None_not_a_refusal(self):
        """A finding, not a hole: `spegel-verify` reports a node with no mirror as a finding."""
        with failing(stderr="rpc error: code = Unknown desc = no such file or directory"):
            self.assertIsNone(sources.talos_file("10.0.0.1", "/var/etc/hosts.toml"))

    def test_an_unreachable_node_raises(self):
        """The other answer: a node that cannot be asked is a hole in the audit's evidence."""
        with failing(stderr="rpc error: code = Unavailable desc = connection error: dial tcp i/o timeout"):
            with self.assertRaises(outcome.CouldNotLook):
                sources.talos_file("10.0.0.1", "/var/etc/hosts.toml")

    def test_the_contents_come_back_verbatim(self):
        with mock.patch.object(
            sources,
            "_spawn",
            return_value=__import__("subprocess").CompletedProcess(["x"], 0, "[[registry]]\n", ""),
        ):
            self.assertEqual(sources.talos_file("10.0.0.1", "/etc/cri/conf.d/hosts.toml"), "[[registry]]\n")


class TheMetricsStore(unittest.TestCase):
    def prom(self, body: str):
        """The real seam: `sources.metric_rows` imports `lookups` and calls `lookups.prom`.

        Patching the module attribute `sources.lookups` would not work — the verb imports the
        module inside the call — and patching nothing at all runs the REAL read, which on a
        machine with a cluster is a live query inside a unit test. Both were tried here.
        """
        return mock.patch.object(lookups, "prom", lambda expr: body)

    def test_a_success_envelope_answers_the_rows(self):
        with self.prom('{"status": "success", "data": {"result": [{"metric": {}, "value": [0, "1"]}]}}'):
            self.assertEqual(len(sources.metric_rows("up")), 1)

    def test_a_refused_query_is_a_could_not_look_naming_the_store_s_error(self):
        with self.prom('{"status": "error", "error": "parse error"}'), self.assertRaises(
            outcome.CouldNotLook
        ) as caught:
            sources.metric_rows("up")
        self.assertIn("the metrics store refused the query: parse error", str(caught.exception))

    def test_a_non_json_answer_is_a_could_not_look(self):
        with self.prom("<html>504</html>"), self.assertRaises(outcome.CouldNotLook) as caught:
            sources.metric_rows("up")
        self.assertIn("returned non-JSON", str(caught.exception))


class TheAppliance(unittest.TestCase):
    def opener(self, *_: object):
        raise AssertionError("no case may reach the network")

    def test_an_unset_key_teaches_the_read(self):
        with mock.patch.dict(sources.os.environ, {}, clear=True), self.assertRaises(
            outcome.CouldNotLook
        ) as caught:
            sources.appliance_get("/api/v2.0/pool/snapshottask", opener=self.opener)
        message = str(caught.exception)
        self.assertIn("TRUENAS_API_KEY is unset", message)
        self.assertIn("yq -r", message)

    def test_a_401_names_the_read_before_the_credential(self):
        """#718: the same key is 401 quoted and 200 with `-r`, so "rotate it" would be wrong advice."""
        message = sources.appliance_http_failure("/api/v2.0/pool/snapshottask", 401)
        self.assertIn("check how it was read (`yq -r`", message)
        self.assertIn("#718", message)

    def test_a_403_is_the_same_news(self):
        self.assertEqual(
            sources.appliance_http_failure("/x", 401).split(":")[1:],
            sources.appliance_http_failure("/x", 403).split(":")[1:],
        )

    def test_any_other_status_keeps_the_plain_form(self):
        self.assertEqual(sources.appliance_http_failure("/x", 500), "GET /x -> HTTP 500")


class TheReadFloor(unittest.TestCase):
    def test_only_the_source_module_spawns_a_process(self):
        """The acceptance criterion: a member that grows its own `subprocess.run` fails HERE."""
        spawning = sorted(
            name for name in FAMILY if name != "sources.py" and "subprocess" in module_imports(SCRIPTS / name)
        )
        self.assertEqual(spawning, [], "the environment is asked through sources.py and nowhere else")

    def test_the_source_module_is_the_one_that_does(self):
        self.assertIn("subprocess", module_imports(SCRIPTS / "sources.py"))


if __name__ == "__main__":
    unittest.main()
