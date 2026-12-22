"""The validation pass's stage list and scope seam (#335, #542).

SEAM — `.mise/config.toml` AS DATA, `scripts/validatescope.py` AS SCOPE POLICY, AND THE PLAN
MISE DERIVES FROM BOTH. `scripts/validate.sh` asks `validatescope.py` whether the change
touches `SCRIPT_SURFACE` and runs either `validate:checks` or `validatescope.TREE_STAGES`.

So three drifts are pinned offline here:

  * the stage list and `scripts/tests/` drift apart: a contract suite that exists in
    `scripts/tests/` but no stage runs, or a stage naming a deleted script;
  * the load-bearing order is lost: `test_lint.py` must run BEFORE `lint.py`;
  * `validatescope.TREE_STAGES` and `validate:checks` drift apart, or `scope` logic breaks
    on manifest-only vs script-surface vs shallow-CI checkouts.

Usage: uv run scripts/tests/test_stage_list.py   (also a stage of the list itself)
"""

import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent
SCRIPTS = HERE.parent
REPO = SCRIPTS.parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import reporead  # noqa: E402

CONFIG = REPO / reporead.MISE_CONFIG
VALIDATE = SCRIPTS / "validate.sh"

if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from harness import git, hermetic_git_env, init_git_repo  # noqa: E402
import validatescope  # noqa: E402

# The row whose `depends` IS the stage list. The one name in code — the config carries it
# too, and the first two cases below assert the two agree rather than trusting either.
STAGE_LIST_TASK = "validate:checks"

# The historic task name that must keep working: `mise run audit-test` predates the list
# (#335), and a rename that broke it would be a rename nobody asked for.
LEGACY_ALIASES = ("audit-test",)


def config() -> dict:
    return reporead.read_mise_config(REPO)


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
    # stream, and the plan-parsing case below matches `^[<task>] $` at line start.
    env = {**os.environ, "NO_COLOR": "1"}
    return subprocess.run(
        ["mise", *args], cwd=str(REPO), capture_output=True, text=True, check=False, env=env
    )


def cli_env(**overrides: str) -> dict[str, str]:
    """A child env for the CLI cases: git's hook overrides dropped, ambient `VALIDATE_FULL` gone.

    The scope is an INPUT (#723). A case that means `reduced` must say so, not inherit `full`
    from the shell — `VALIDATE_FULL=1 bash scripts/validate.sh` runs this suite, and before the
    scope became an argument every reduced-mode case here answered `full`.
    """
    return {k: v for k, v in hermetic_git_env().items() if k != "VALIDATE_FULL"} | overrides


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
        self.assertEqual(
            run_body(self.tasks["validate:test-lint"]),
            "uv run --quiet --locked scripts/tests/test_lint.py",
            "sharding lives inside test_lint.py rather than an inline shell wait loop",
        )

    def test_tree_stages_partition_non_suite_stages_of_validate_checks(self) -> None:
        """Every non-`test_*` stage is explicitly either a tree stage or a script-only stage (#542)."""
        self.assertTrue(validatescope.TREE_STAGES)
        for stage in validatescope.TREE_STAGES:
            self.assertIn(stage, self.stages, f"TREE_STAGES entry {stage!r} is not in {STAGE_LIST_TASK}")
            self.assertIn(stage, self.tasks, f"TREE_STAGES entry {stage!r} is not a mise task")

        non_suite_stages = {
            stage
            for stage in self.stages
            if not any(script in run_body(self.tasks[stage]) for script in suite_scripts())
        }
        accounted = set(validatescope.TREE_STAGES) | set(validatescope.SCRIPT_ONLY_STAGES)
        self.assertEqual(
            sorted(non_suite_stages - accounted),
            [],
            "a new non-suite stage must be classified in validatescope.TREE_STAGES or SCRIPT_ONLY_STAGES",
        )
        self.assertEqual(
            sorted(accounted - non_suite_stages),
            [],
            "TREE_STAGES and SCRIPT_ONLY_STAGES must stay in sync with validate:checks",
        )

    def test_every_stage_is_reachable_by_hand(self) -> None:
        """`mise run <stage>` is what lets a contributor run one check — resolved in one JSON query."""
        out = mise("tasks", "--json")
        self.assertEqual(out.returncode, 0, out.stderr)
        listing = json.loads(out.stdout)
        names = {entry["name"] for entry in listing}
        aliases = {alias for entry in listing for alias in (entry.get("aliases") or ())}
        for stage in self.stages:
            self.assertIn(stage, names, f"{stage} missing from `mise tasks --json`")
        for alias in LEGACY_ALIASES:
            self.assertIn(alias, aliases, f"alias {alias} missing from `mise tasks --json`")

    def test_the_plan_mise_derives_puts_the_lint_after_its_suite(self) -> None:
        """`--dry-run` resolves the list without running it — at both serial and parallel `--jobs`."""
        for jobs in ("1", "4"):
            with self.subTest(jobs=jobs):
                plan = mise("run", "--dry-run", "--jobs", jobs, STAGE_LIST_TASK)
                self.assertEqual(plan.returncode, 0, plan.stdout + plan.stderr)
                order = re.findall(r"^\[([^\]]+)\] \$ ", plan.stdout + plan.stderr, re.M)
                self.assertEqual(sorted(order), sorted(self.stages), "the resolved plan and the list disagree")
                self.assertLess(
                    order.index("validate:test-lint"), order.index("validate:lint"), "the lint's suite must run first"
                )

    def test_validate_sh_runs_the_list_and_delegates_scope(self) -> None:
        """`validate.sh` runs `validate:checks` and delegates scope selection to `validatescope.py`."""
        script = VALIDATE.read_text(encoding="utf-8")
        self.assertIn(
            f'mise run --continue-on-error --jobs "$JOBS" {STAGE_LIST_TASK}',
            script,
            "validate.sh must run the stage list, not its own copy of it",
        )
        self.assertIn("scripts/validatescope.py", script)
        self.assertNotIn("REDUCED_STAGES=", script, "tree stages belong in validatescope.py, not copied in validate.sh")
        self.assertIn('JOBS="${JOBS:-$(detect_jobs)}"', script, "the pass must have its one parallelism knob")
        self.assertIn(
            'if [ "$JOBS" -gt 8 ]; then JOBS=8; fi',
            script,
            "an uncapped JOBS starts one interpreter per stage on a wide machine",
        )
        for path in [*suite_scripts(), "scripts/lint.py", "scripts/lancache-zones.py"]:
            for invocation in (f"--script {path}", f"python3 {path}"):
                self.assertNotIn(invocation, script, f"validate.sh still runs {path} itself, not as a stage")
            for line in script.splitlines():
                stripped = line.strip()
                if stripped.startswith("uv run ") and path in stripped:
                    self.fail(f"validate.sh still runs {path} itself, not as a stage: {stripped}")

    def test_the_renders_still_belong_to_the_script(self) -> None:
        """The batch render and namespace guardrail stay coupled in `validate.sh` + `buildroots.py`."""
        script = VALIDATE.read_text(encoding="utf-8")
        buildroots = (REPO / "scripts" / "buildroots.py").read_text(encoding="utf-8")
        self.assertIn("uv run --quiet --locked scripts/buildroots.py --render-all", script)
        self.assertIn("--require-resourcesets", script)
        self.assertIn('"build", "resourceset"', buildroots)
        self.assertIn("def check_namespaces", buildroots, "the guardrail judges the renders buildroots makes")
        self.assertNotIn("render-namespace-check", script, "one pass, not two: the guardrail is inside it")
        for stage in self.stages:
            body = run_body(self.tasks[stage])
            self.assertNotIn("build resourceset", body, "the ResourceSet render needs the pass's own renders")
            self.assertNotIn("--render-all", body, "the batch render owns the scratch directory")

    def test_admission_is_gated_on_manifest_records_not_the_conform_set(self) -> None:
        """D3: an all-ciphertext tree has an empty conform set but a non-empty manifest.

        The schema pass may skip a render set with no conform files (stated on stderr), but
        admission runs whenever the manifest has at least one record — the fail-open this
        refactor closes.
        """
        script = VALIDATE.read_text(encoding="utf-8")
        self.assertIn('scripts/rendermanifest.py --count "$RDIR"', script)
        self.assertIn('elif [ "$MANIFEST_RECORDS" -gt 0 ]; then', script)
        self.assertIn("schema pass skipped", script)
        marker = '\nif [ "$MANIFEST_RECORDS" -gt 0 ]; then'
        self.assertIn(marker, script, "admission is guarded by the manifest record count")
        admission_block = script.split(marker, 1)[1].split("\nfi", 1)[0]
        self.assertIn('uv run --quiet --locked scripts/server-dry-run.py "$RDIR"', admission_block)
        self.assertNotIn("renders[@]", admission_block, "admission no longer depends on the conform directory")
        for token in ("root_of", "NNN__", "rset__"):
            self.assertNotIn(token, script, f"{token} must not survive in validate.sh")


class ValidateScopeTest(unittest.TestCase):
    """Pure and git-backed contract tests for `scripts/validatescope.py` (ADR-0058 D5)."""

    def test_pure_decide_fails_safe_and_reduces_only_on_tree_changes(self) -> None:
        self.assertEqual(validatescope.decide(["apps/qui/hr.yaml"], validate_full=True).mode, "full")
        self.assertEqual(validatescope.decide(["apps/qui/hr.yaml"], has_merge_base=False).mode, "full")
        self.assertEqual(validatescope.decide([]).mode, "full")

        for script_path in (
            "scripts/lint.py",
            "scripts/tests/test_lint.py",
            "pyproject.toml",
            "uv.lock",
            ".python-version",
            "ruff.toml",
            ".mise/config.toml",
        ):
            decision = validatescope.decide([script_path, "apps/qui/hr.yaml"])
            self.assertEqual(decision.mode, "full", script_path)
            self.assertEqual(decision.stages, ("validate:checks",))

        reduced = validatescope.decide(["apps/qui/helmrelease.yaml", "docs/adr/0058.md"])
        self.assertEqual(reduced.mode, "reduced")
        self.assertEqual(reduced.changed_count, 2)
        self.assertEqual(reduced.stages, validatescope.TREE_STAGES)

    def _init_repo_with_origin_main(self, tmp: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
        remote = init_git_repo(tmp / "remote.git", bare=True)
        work = init_git_repo(
            tmp / "work",
            {"apps/app.yaml": "kind: ConfigMap\n"},
            branch="main",
            commit=True,
        )
        git(work, "remote", "add", "origin", str(remote))
        git(work, "push", "-q", "-u", "origin", "main")
        return work, remote

    def _cli(self, root: pathlib.Path, *, env: dict[str, str]) -> subprocess.CompletedProcess:
        """`scripts/validatescope.py <root>` exactly as `validate.sh` invokes it."""
        return subprocess.run(
            [sys.executable, str(SCRIPTS / "validatescope.py"), str(root)],
            capture_output=True,
            text=True,
            check=True,
            env=env,
        )

    def test_inspect_repo_handles_ci_shallow_empty_manifest_and_script_diffs(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = pathlib.Path(tmpdir)
            no_remote = init_git_repo(
                tmp / "no_remote",
                {"a.yaml": "x: 1\n"},
                branch="main",
                commit=True,
            )
            self.assertEqual(validatescope.inspect_repo(no_remote, validate_full=False).mode, "full")

            work, _ = self._init_repo_with_origin_main(tmp)
            # Clean repo against origin/main -> empty diff -> full
            self.assertEqual(validatescope.inspect_repo(work, validate_full=False).mode, "full")

            # Unstaged manifest change -> reduced
            (work / "apps" / "app.yaml").write_text("kind: Secret\n", encoding="utf-8")
            decision = validatescope.inspect_repo(work, validate_full=False)
            self.assertEqual(decision.mode, "reduced")
            self.assertEqual(decision.changed_count, 1)

            # Untracked file on script surface -> full
            (work / "scripts").mkdir()
            (work / "scripts" / "new.py").write_text("print(1)\n", encoding="utf-8")
            self.assertEqual(validatescope.inspect_repo(work, validate_full=False).mode, "full")

            # validate_full=True overrides reduced
            (work / "scripts" / "new.py").unlink()
            self.assertEqual(validatescope.inspect_repo(work, validate_full=True).mode, "full")

            # CLI output format consumed by `read -r SCOPE_KIND SCOPE_COUNT SCOPE_STAGES`
            self.assertEqual(
                self._cli(work, env=cli_env()).stdout.strip(),
                f"reduced 1 {' '.join(validatescope.TREE_STAGES)}",
            )

    def test_an_ambient_validate_full_never_reaches_inspect_repo(self) -> None:
        """The scope is an argument: a shell running with VALIDATE_FULL=1 must not decide a case."""
        with tempfile.TemporaryDirectory() as tmpdir:
            work, _ = self._init_repo_with_origin_main(pathlib.Path(tmpdir))
            (work / "apps" / "app.yaml").write_text("kind: Secret\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"VALIDATE_FULL": "1"}):
                self.assertEqual(validatescope.inspect_repo(work).mode, "reduced")
                self.assertEqual(validatescope.inspect_repo(work, validate_full=False).mode, "reduced")

    def test_the_cli_reads_validate_full_from_the_environment(self) -> None:
        """`validate.sh` exports VALIDATE_FULL=1; `main()` is the one place that reads it."""
        with tempfile.TemporaryDirectory() as tmpdir:
            work, _ = self._init_repo_with_origin_main(pathlib.Path(tmpdir))
            (work / "apps" / "app.yaml").write_text("kind: Secret\n", encoding="utf-8")
            self.assertEqual(
                self._cli(work, env=cli_env()).stdout.strip(),
                f"reduced 1 {' '.join(validatescope.TREE_STAGES)}",
            )
            self.assertEqual(
                self._cli(work, env=cli_env(VALIDATE_FULL="1")).stdout.strip(),
                "full 0 validate:checks",
            )


if __name__ == "__main__":
    unittest.main()
