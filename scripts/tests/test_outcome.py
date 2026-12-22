"""The audit family's own contract: `outcome`'s report grammar, and the doubles' honesty (#450).

The family's members have a suite each (`test_ns_audit.py`, `test_pv_audit.py`, `test_pvc_audit.py`,
`test_va_audit.py`, `test_image_audit.py`, `test_spegel_verify.py`, `test_lancache_zones.py`); what
is left here belongs to no member:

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
    sources_for,
)
from outcome import (  # noqa: E402
    CouldNotLook,
    Outcome,
    Refusal,
    Status,
    emit,
    refuse_blank_derivation,
    refuse_empty,
    run_cli,
)
from harness import module_imports, module_symbols  # noqa: E402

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
    """Deep-module contract for `outcome`: the report grammar, the read verb, lazy PyYAML."""

    def test_the_answer_module_imports_no_parser_no_process_and_reads_no_argv(self):
        """The floor both halves of the family stand on, stated per module.

        `outcome.py` is the ANSWER: no parser, no process, no repository, and no `sys.argv` (the
        program name is explicit everywhere, so in-process callers do not have to mutate
        interpreter state). `sources.py` is the ENVIRONMENT: it spawns by design, so the process
        ban is `outcome`'s alone — but it must still load no parser, and it reads `sys.argv`
        nowhere (its `argv` symbol is the argument list `_spawn` takes).
        """
        outcome_path = pathlib.Path(os.path.join(SCRIPTS, "outcome.py"))
        top_imports = module_imports(outcome_path, top_level_only=True)
        self.assertNotIn("yaml", top_imports, "outcome.py: zero-dependency audits cannot import PyYAML at load")
        self.assertNotIn("lintrepo", top_imports, "outcome.py")
        # `yamlio` imports PyYAML the moment it is imported, so it is the SAME hazard as `yaml`.
        self.assertNotIn("yamlio", top_imports, "outcome.py: cannot import the YAML loader at load")
        self.assertNotIn("argv", module_symbols(outcome_path), "outcome.py must not read sys.argv")
        self.assertEqual(top_imports & {"subprocess", "json", "reporead"}, set())

        sources_path = pathlib.Path(os.path.join(SCRIPTS, "sources.py"))
        source_imports = module_imports(sources_path, top_level_only=True)
        self.assertNotIn("yaml", source_imports, "sources.py: a cluster read must not drag a parser")
        self.assertNotIn("yamlio", source_imports, "sources.py: a cluster read must not drag the YAML loader")

    def test_run_cli_translates_audit_error_to_exit_2_without_mutating_argv(self):
        def boom() -> int:
            raise CouldNotLook("cluster unreachable")

        with in_process() as (out, err):
            rc = run_cli("demo-audit", boom)

        self.assertEqual(rc, 2)
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(err.getvalue().strip(), "demo-audit: cluster unreachable")

    def test_a_source_raises_and_never_exits(self):
        """The port's failure is an EXCEPTION, not a `sys.exit` from library code.

        Until #44 a second, tolerant verb (`try_kubectl_json`) existed for the one caller that
        wanted a detail-level answer. It is gone: the port raises, and the member that needs an
        unanswered detail to be a warning catches it at its own call site (`ns-audit`), so there is
        one shape of failure and no second spelling of the same decision.
        """
        blind = sources_for({}, failed={"ns"})

        with self.assertRaises(CouldNotLook):
            blind.kubectl("get", "ns")

    def test_the_outcome_constructors_cannot_build_an_illegal_report(self):
        """The report's invariants are the type's, not a convention the suite polices.

        A clean outcome has the one stdout line and nothing that would make it a non-clean
        answer; a non-clean outcome has to say something and can never carry a stdout line.
        Both are checked here through the public constructors AND through a hand-built
        dataclass, because `@dataclass(frozen=True)` still accepts an explicit field list.
        """
        clean = Outcome.clean("OK — 3 things")
        self.assertIs(clean.status, Status.CLEAN)
        self.assertEqual(clean.ok_line, "OK — 3 things")
        self.assertEqual(clean.notes, ())

        found = Outcome.found(summary="two things:", details=("    a",))
        self.assertIs(found.status, Status.FOUND)
        blind = Outcome.could_not_look("the cluster returned no pods")
        self.assertIs(blind.status, Status.COULD_NOT_LOOK)

        CLEAN, FOUND, BLIND = (
            Status.CLEAN,
            Status.FOUND,
            Status.COULD_NOT_LOOK,
        )
        for bad in (
            lambda: Outcome(CLEAN, ok_line="OK", summary="and then"),
            lambda: Outcome(CLEAN, ok_line="OK", details=("    detail",)),
            lambda: Outcome(CLEAN),  # no OK line at all
            lambda: Outcome(FOUND),  # says nothing
            lambda: Outcome(FOUND, ok_line="OK", summary="x"),
            lambda: Outcome(BLIND),  # says nothing
        ):
            with self.assertRaises(ValueError):
                bad()

        # A refusal that says nothing is not constructible either, so `from_refusal` cannot
        # build a blind report with no reason.
        with self.assertRaises(ValueError):
            Refusal()

    def test_emit_writes_the_grammar_in_one_order_and_answers_the_code(self):
        """The six stderr slots print in the documented order; only CLEAN prints to stdout."""
        outcome = Outcome.found(
            notes=("  kept by decision: x",),
            warnings=("a warning",),
            findings=("a finding",),
            summary="the summary:",
            details=("    detail",),
            epilogue="\n  the advice",
        )
        with in_process() as (out, err):
            code = emit("demo-audit", outcome)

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
            code = emit(
                "demo-audit", Outcome.clean("OK — fine", notes=("  note",))
            )
        self.assertEqual(code, 0)
        self.assertEqual(out.getvalue(), "demo-audit: OK — fine\n")
        self.assertEqual(err.getvalue(), "  note\n")

        with in_process() as (out, err):
            code = emit(
                "demo-audit", Outcome.could_not_look("cannot see")
            )
        self.assertEqual(code, 2)
        self.assertEqual(out.getvalue(), "", "could-not-look must never print OK")
        self.assertEqual(err.getvalue(), "demo-audit: cannot see\n")

    def test_the_two_guards_are_the_family_sentences(self):
        self.assertEqual(
            refuse_empty("pods").reason,
            "the cluster returned no pods — refusing to report a clean audit",
        )
        self.assertEqual(
            refuse_blank_derivation("namespaces").reason,
            "no namespaces were derived — this script is broken, not the cluster",
        )
        projected = Outcome.from_refusal(refuse_empty("nodes"))
        self.assertIs(projected.status, Status.COULD_NOT_LOOK)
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
        outcome = Outcome.skip("no age key on this machine")
        self.assertIs(outcome.status, Status.SKIPPED)
        with in_process() as (out, err):
            code = emit("demo-audit", outcome)

        self.assertEqual(code, 0)
        self.assertEqual(out.getvalue(), "", "a skip must never look like the OK line")
        self.assertEqual(err.getvalue(), "demo-audit: SKIP (no age key on this machine)\n")

    def test_a_skip_may_carry_diagnostic_notes(self):
        outcome = Outcome.skip("no clone here", notes=("  checked /root/clone",))
        with in_process() as (out, err):
            code = emit("demo-audit", outcome)
        self.assertEqual(code, 0)
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(err.getvalue(), "  checked /root/clone\ndemo-audit: SKIP (no clone here)\n")

    def test_a_skip_cannot_carry_a_finding_or_a_stdout_line(self):
        """The type refuses the shapes that would make a skip read as the wrong answer."""
        SKIPPED = Status.SKIPPED
        for bad in (
            lambda: Outcome(SKIPPED),  # no reason at all
            lambda: Outcome(SKIPPED, summary="x", ok_line="OK"),
            lambda: Outcome(SKIPPED, summary="x", warnings=("w",)),
            lambda: Outcome(SKIPPED, summary="x", findings=("f",)),
            lambda: Outcome(SKIPPED, summary="x", details=("    d",)),
            lambda: Outcome(SKIPPED, summary="x", epilogue="advice"),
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
        by a path outcome does not own — i.e. exactly the split this family has spent three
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
