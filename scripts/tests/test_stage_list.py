"""The validation pass's stage list: named once, ordered by the rows, every suite reachable (#335).

SEAM — `.mise/config.toml` AS DATA, PLUS THE PLAN MISE DERIVES FROM IT. `scripts/validate.sh`
runs `mise run --continue-on-error --jobs 1 validate:checks` and names no suite; the order
comes from the `depends` edge the lint's row carries. Why the list is data and why that one
order is load-bearing is stated once, beside the rows in the config (`validate:checks`).
So two things can go wrong with nothing else in the repo noticing —

  * the list and reality drift apart: a contract suite that exists in `scripts/tests/` but
    no stage runs, or a stage naming a script that was renamed/deleted;
  * the load-bearing order is lost: `test_lint.py` must run BEFORE `lint.py`. As a
    `depends` edge that is assertable, and it is asserted here — against the REAL config
    and against mise's own resolved plan, not against a copy of either.

This is the same double life the audit and watchdog suites have: the list the gate runs,
judged offline, in the same pass. One property deserves its own note — the suite you are
reading is also a stage of the list, because a suite nothing runs is the defect this file
exists to catch, and exempting itself would be the exception that hides it.

WHAT IS DELIBERATELY NOT HERE: whether the individual checks pass (their own suites), and
what the stages print (mise attributes that per stage). This file is about the LIST.

Usage: uv run scripts/tests/test_stage_list.py   (also a stage of the list itself)
"""

import os
import pathlib
import re
import subprocess
import tomllib
import unittest

HERE = pathlib.Path(__file__).resolve().parent
SCRIPTS = HERE.parent
REPO = SCRIPTS.parent
CONFIG = REPO / ".mise" / "config.toml"
VALIDATE = SCRIPTS / "validate.sh"

# The row whose `depends` IS the stage list. The one name in code — the config carries it
# too, and the first two cases below assert the two agree rather than trusting either.
STAGE_LIST_TASK = "validate:checks"

# The historic task name that must keep working: `mise run audit-test` predates the list
# (#335), and a rename that broke it would be a rename nobody asked for. (`watchdog-test`
# was the other until the freeze watchdog left — ADR-0049 — and its alias went with it.)
LEGACY_ALIASES = ("audit-test",)


def config() -> dict:
    with open(CONFIG, "rb") as fh:
        return tomllib.load(fh)


def stage_list(tasks: dict) -> list[str]:
    return list((tasks.get(STAGE_LIST_TASK) or {}).get("depends") or [])


def run_body(task: dict) -> str:
    """What a row runs, whichever way it spells it (one string, or a list of them)."""
    body = task.get("run") or []
    return " ".join(body) if isinstance(body, list) else body


def suite_scripts() -> list[str]:
    """Every contract suite in the repo, as the relative path a stage row would name."""
    return sorted(f"scripts/tests/{p.name}" for p in HERE.glob("test_*.py"))


def mise(*args: str) -> subprocess.CompletedProcess:
    # NO_COLOR: under GITHUB_ACTIONS mise colourises even a captured, non-TTY
    # stream (its Actions-annotation behaviour), and the plan-parsing case below
    # matches `^[<task>] $` at line start — the CI run of this very suite found
    # the coloured form and matched ZERO stages ([] != 9, run 45314041633).
    # NO_COLOR is the portable off switch for the whole output, TTY or not.
    env = {**os.environ, "NO_COLOR": "1"}
    return subprocess.run(
        ["mise", *args], cwd=str(REPO), capture_output=True, text=True, check=False, env=env
    )


class StageListTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tasks = config()["tasks"]
        self.stages = stage_list(self.tasks)

    def test_the_list_names_each_stage_once(self) -> None:
        self.assertTrue(self.stages, "an empty stage list would run nothing and report green")
        self.assertEqual(len(self.stages), len(set(self.stages)), f"duplicate stage in {self.stages}")

    def test_every_stage_is_a_task(self) -> None:
        """A typo'd stage would simply never run — nothing else in the repo checks the name."""
        self.assertEqual([s for s in self.stages if s not in self.tasks], [], "listed as a stage, not a task")

    def test_every_contract_suite_in_the_repo_is_a_stage(self) -> None:
        """The gap #335 closed: a suite the pass should run that no stage names."""
        named = " ".join(run_body(self.tasks[s]) for s in self.stages)
        self.assertEqual([s for s in suite_scripts() if s not in named], [], "suite(s) no stage of the pass runs")

    def test_each_suite_is_spelled_in_exactly_one_row(self) -> None:
        """One suite, one row, one place — the duplication this ticket removes."""
        for script in suite_scripts():
            holders = [name for name, task in self.tasks.items() if script in run_body(task)]
            self.assertEqual(len(holders), 1, f"{script} is run by {holders or 'no row'}, want exactly one")

    def test_the_lint_row_carries_the_precedence(self) -> None:
        """The order is a property of the row that has it, not of a position in any file."""
        self.assertEqual(
            self.tasks["validate:lint"].get("depends"),
            ["validate:test-lint"],
            "the lint must depend on its own suite: a check-module regression has to surface "
            "as a test failure, not as findings on the real tree",
        )

    def test_every_stage_is_reachable_by_hand(self) -> None:
        """`mise run <stage>` is what lets a contributor run one check — so it must resolve."""
        for stage in self.stages:
            out = mise("tasks", "info", stage)
            self.assertEqual(out.returncode, 0, f"mise tasks info {stage}: {out.stderr}")
        for alias in LEGACY_ALIASES:
            out = mise("tasks", "info", alias)
            self.assertEqual(out.returncode, 0, f"mise tasks info {alias} no longer resolves: {out.stderr}")
            self.assertIn(alias, out.stdout, "the alias must resolve to a stage of the list")

    def test_the_plan_mise_derives_puts_the_lint_after_its_suite(self) -> None:
        """`--dry-run` resolves the list without running it — the plan IS the answer here.

        Run at BOTH parallelism levels the pass can use. The order this asserts is a `depends`
        edge, not a position, and a `--jobs N` that resolved the plan some other way (or that
        silently dropped an edge once mise is free to interleave) would still pass a serial
        probe. The serial case is kept because `JOBS=1` is the debugging answer and must stay
        identical to what a contributor reads in the list.
        """
        for jobs in ("1", "4"):
            with self.subTest(jobs=jobs):
                plan = mise("run", "--dry-run", "--jobs", jobs, STAGE_LIST_TASK)
                self.assertEqual(plan.returncode, 0, plan.stdout + plan.stderr)
                # mise prefixes each planned task with `[<name>] $ <command>`; everything else on
                # those streams is its own chatter.
                order = re.findall(r"^\[([^\]]+)\] \$ ", plan.stdout + plan.stderr, re.M)
                self.assertEqual(sorted(order), sorted(self.stages), "the resolved plan and the list disagree")
                self.assertLess(
                    order.index("validate:test-lint"), order.index("validate:lint"), "the lint's suite must run first"
                )

    def test_validate_sh_runs_the_list_and_invokes_no_suite_itself(self) -> None:
        """The script runs the list; a copy of the list in the script is precisely the drift.

        Prose may still NAME these files (the script's header explains what the stages are),
        so what is asserted is the INVOCATION — a `--script <path>`, a bare `python3 <path>`,
        which is the shape the old per-suite blocks had, and `uv run [flags] <path>`, which is
        the shape every row uses since #537.
        """
        script = VALIDATE.read_text(encoding="utf-8")
        # The invocation, not a literal job count: the pass has ONE parallelism knob (`JOBS`,
        # `detect_jobs()` when unset, capped at 8 inside the script) and the stage list is run
        # at that value like the renders and the dry-run are. Pinning `--jobs 1` here — which
        # is what this test did until 2026-12-05 — was the assertion that kept the pass serial
        # for as long as the stage block took 91.9s.
        self.assertIn(
            f'mise run --continue-on-error --jobs "$JOBS" {STAGE_LIST_TASK}',
            script,
            "validate.sh must run the stage list, not its own copy of it",
        )
        self.assertIn('JOBS="${JOBS:-$(detect_jobs)}"', script, "the pass must have its one parallelism knob")
        self.assertIn(
            'if [ "$JOBS" -gt 8 ]; then JOBS=8; fi',
            script,
            "an uncapped JOBS starts one interpreter per stage on a wide machine",
        )
        for path in [*suite_scripts(), "scripts/lint.py", "scripts/lancache-zones.py"]:
            for invocation in (f"--script {path}", f"python3 {path}"):
                self.assertNotIn(invocation, script, f"validate.sh still runs {path} itself, not as a stage")
            # The third shape (#537) needs a line, not a substring: a suite run as
            # `uv run [flags] <path>` contains neither of the two above, and prose may name the
            # file. Stripping first is what separates "the header explains this stage" from
            # "this script runs it".
            for line in script.splitlines():
                stripped = line.strip()
                if stripped.startswith("uv run ") and path in stripped:
                    self.fail(f"validate.sh still runs {path} itself, not as a stage: {stripped}")

    def test_the_renders_still_belong_to_the_script(self) -> None:
        """The batch render (which populates the scratch dir) stays owned by `validate.sh`, while
        the implementation — including the namespace guardrail, which reads the renders it just
        produced (#477) — lives in `buildroots.py`: no `validate:checks` stage has access to the
        render scratch directory."""
        script = VALIDATE.read_text(encoding="utf-8")
        buildroots = (REPO / "scripts" / "buildroots.py").read_text(encoding="utf-8")
        self.assertIn("scripts/render-root.sh --render-all", script)
        self.assertIn("--require-resourcesets", script)
        self.assertIn('"build", "resourceset"', buildroots)
        self.assertIn("def check_namespaces", buildroots, "the guardrail judges the renders buildroots makes")
        self.assertNotIn("render-namespace-check", script, "one pass, not two: the guardrail is inside it")
        for stage in self.stages:
            body = run_body(self.tasks[stage])
            self.assertNotIn("build resourceset", body, "the ResourceSet render needs the pass's own renders")
            self.assertNotIn("--render-all", body, "the batch render owns the scratch directory")


if __name__ == "__main__":
    unittest.main()
