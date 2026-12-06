"""The audit family's own contract: `audit_common`'s report grammar, and the doubles' honesty (#450).

The family's members have a suite each (`test_ns_audit.py`, `test_pv_audit.py`, `test_pvc_audit.py`,
`test_va_audit.py`, `test_image_audit.py`, `test_spegel_verify.py`, `test_ntfy_credentials.py`,
`test_lancache_zones.py`); what is left here belongs to no member:

  * `AuditCommonTest` — the REPORT AS A VALUE. `Outcome` is a frozen record with three-plus-one
    constructors, and `emit` prints it and answers the exit code, so the two shapes that used to be
    conventions every assertion had to police — "a clean run puts exactly one line on stdout", "a
    finding puts nothing there" — are now the type's. This pins them directly: the constructors
    refuse illegal combinations, `emit` answers the code, and the read verb still translates a
    failure into exit 2 without touching `sys.argv`.
  * `StubContract` — the DOUBLE's own contract, because every other member suite's honesty rests on
    it. If the stub answered a resource it has no fixture for with an empty list, several cases
    would still pass and pass for the wrong reason: an audit cannot tell "the cluster has nothing"
    from "the double invented nothing". That distinction is what every header in this family is
    written about, so the double keeps it too — and it serves exactly one output mode, because one
    read verb is what #334 spent a ticket collapsing.

The shared harness — the contract, the stubs, the fixtures — is `scripts/tests/auditharness.py`.
"""

from __future__ import annotations

import contextlib
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest

from auditharness import (  # noqa: E402
    CUSTOM_RESOURCE,
    AuditCase,
    Member,
    SCRIPTS,
    STUB,
    api_resources,
    in_process,
    library,
)
import audit_common  # noqa: E402
import clusterread  # noqa: E402

# A member that exists only to be run at the cluster with nothing behind it: one script, one read,
# no fixtures of its own. It is what makes the double's two refusals observable without borrowing a
# real member's subject.
PROBE = Member(
    program="pv-audit",
    script=os.path.join(SCRIPTS, "pv-audit.py"),
    primary="pv",
    clean={},
    finding={},
    finding_name="",
    empty_read={},
    empty_exit=2,
)


class AuditCommonTest(unittest.TestCase):
    """Deep-module contract for `audit_common`: the report grammar, the read verb, lazy PyYAML."""

    def test_audit_common_does_not_import_yaml_or_touch_sys_argv(self):
        import ast

        for mod_name in ("audit_common.py", "clusterread.py"):
            source = pathlib.Path(os.path.join(SCRIPTS, mod_name)).read_text(encoding="utf-8")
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
            self.assertNotIn("yaml", top_imports, f"{mod_name}: zero-dependency audits cannot import PyYAML at load")
            self.assertNotIn("lintrepo", top_imports, mod_name)
            # `yamlio` imports PyYAML the moment it is imported, so it is the SAME hazard as `yaml`.
            self.assertNotIn("yamlio", top_imports, f"{mod_name}: cannot import the YAML loader at load")
            attrs = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
            self.assertNotIn("argv", attrs, f"{mod_name} must use explicit program names, never sys.argv")
            if mod_name == "audit_common.py":
                self.assertEqual(top_imports & {"subprocess", "json", "reporead"}, set())

    def test_run_cli_translates_audit_error_to_exit_2_without_mutating_argv(self):
        def boom() -> int:
            raise audit_common.AuditError("cluster unreachable")

        with in_process() as (out, err):
            rc = audit_common.run_cli("demo-audit", boom)

        self.assertEqual(rc, 2)
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(err.getvalue().strip(), "demo-audit: cluster unreachable")

    def test_try_kubectl_json_returns_reason_without_exiting(self):
        orig = clusterread.kubectl_json
        clusterread.kubectl_json = lambda *args: (_ for _ in ()).throw(
            audit_common.AuditError("kubectl get ns failed: forbidden")
        )
        try:
            doc, reason = clusterread.try_kubectl_json("get", "ns")
        finally:
            clusterread.kubectl_json = orig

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


class StubContract(AuditCase):
    """The test double's own contract, because every other test's honesty rests on it.

    If the stub answered a resource it has no fixture for with an empty list, several tests
    above would still pass — and pass for the wrong reason, because an audit cannot tell "the
    cluster has nothing" from "the double invented nothing". That distinction is what every
    header in this family is written about, so the double keeps it too.
    """

    def test_a_missing_fixture_is_an_error_not_an_empty_cluster(self):
        # Only ns is provided, so the probe's first read has nowhere to come from. The probe is
        # built HERE rather than borrowed from a member's suite: this case is about the double, and
        # a member's row would make a failure ambiguous between the two.
        proc = self.run_audit(PROBE, {"ns": library("ns")["items"]})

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


if __name__ == "__main__":
    unittest.main()
