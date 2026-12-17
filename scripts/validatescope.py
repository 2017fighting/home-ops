"""Validation pass scope and tree-stage selection (ADR-0058 D5, #542).

THE ONE PLACE that decides whether `scripts/validate.sh` runs the full `validate:checks`
list or the reduced tree-judging stages (`TREE_STAGES`), and WHICH paths belong to the
script surface.

A pre-push hook and CI run `scripts/validate.sh`, and they do not ask the same question:
CI has no merge base to scope against and runs every stage; a pre-push run with changes
strictly outside `SCRIPT_SURFACE` runs only `TREE_STAGES` (`validate:lint`,
`validate:lancache-zones`, `validate:ruff`). Three fail-safes force the full list:
`VALIDATE_FULL=1`, no merge base with `origin/main`, and an empty diff.

`scripts/tests/test_stage_list.py` asserts that `TREE_STAGES` + `SCRIPT_ONLY_STAGES` +
contract suites partition every stage in `.mise/config.toml` (`validate:checks`), so a new
tree-judging stage cannot be forgotten silently in reduced runs.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import os
import pathlib
import re
import subprocess
import sys
from typing import Literal

SCRIPTS_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import reporead  # noqa: E402

REPO = SCRIPTS_DIR.parent

# Stages in `validate:checks` that judge the repository tree (manifests, generated zone
# list, the ConfigMap python blocks and their `.py` sources, the YAML embedded in ConfigMaps
# parsed on its own) rather than the scripts/tooling alone.
TREE_STAGES: tuple[str, ...] = (
    "validate:lint",
    "validate:lancache-zones",
    "validate:embeddedpy",
    "validate:ruff",
    "validate:embeddedyaml",
)

# Non-`test_*` stages in `validate:checks` that judge only files on `SCRIPT_SURFACE`.
SCRIPT_ONLY_STAGES: tuple[str, ...] = (
    "validate:lock",
    "validate:shellcheck",
)

# Paths the contract suites and tooling stages read. Anything unlisted lands on the full
# list when paired with anything on this surface, or on `reduced` only when EVERY changed
# path is outside it.
SCRIPT_SURFACE = re.compile(
    r"^(?:scripts/|pyproject\.toml$|uv\.lock$|\.python-version$|ruff\.toml$|\.mise/)"
)


@dataclass(frozen=True)
class ScopeDecision:
    """Which stages `validate.sh` should run, and why."""

    mode: Literal["full", "reduced"]
    stages: tuple[str, ...]
    changed_count: int
    reason: str

    def format_line(self) -> str:
        """One whitespace-delimited line consumed by `scripts/validate.sh`."""
        return f"{self.mode} {self.changed_count} {' '.join(self.stages)}"


def decide(
    changed: Sequence[str] | None,
    *,
    validate_full: bool = False,
    has_merge_base: bool = True,
) -> ScopeDecision:
    """Pure scope decision over changed repo-relative paths (ADR-0058 D5)."""
    if validate_full:
        return ScopeDecision("full", ("validate:checks",), 0, "VALIDATE_FULL=1")
    if not has_merge_base:
        return ScopeDecision("full", ("validate:checks",), 0, "no merge base with origin/main")
    paths = tuple(sorted({p for p in (changed or ()) if p}))
    if not paths:
        return ScopeDecision("full", ("validate:checks",), 0, "empty diff")
    if any(SCRIPT_SURFACE.match(path) for path in paths):
        return ScopeDecision("full", ("validate:checks",), len(paths), "script surface changed")
    return ScopeDecision("reduced", TREE_STAGES, len(paths), "tree-only diff")


def _git_nul_paths(root: pathlib.Path, args: Sequence[str], env: dict[str, str]) -> list[str] | None:
    proc = subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        check=False,
        env=env,
    )
    if proc.returncode != 0:
        return None
    return [p for p in proc.stdout.decode("utf-8", "surrogateescape").split("\0") if p]


def inspect_repo(
    root: pathlib.Path | str = REPO,
    *,
    validate_full: bool = False,
) -> ScopeDecision:
    """Inspect `root`'s diff against `origin/main` + untracked files and decide the stage set.

    `validate_full` is an ARGUMENT, not a read of `os.environ` (#723): the ambient
    `VALIDATE_FULL` belongs to the process boundary, so `main()` alone turns it into this
    argument. A caller that read it here would answer for the shell that started it rather than
    for the question asked — `VALIDATE_FULL=1 bash scripts/validate.sh` then decided the
    contract suite's reduced-mode cases, and the one failure it reported was its own shadow.
    """
    if validate_full:
        return decide(None, validate_full=True)
    repo = pathlib.Path(root)
    env = reporead.clean_git_env()
    base_proc = subprocess.run(
        ["git", "-C", str(repo), "merge-base", "origin/main", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    base = base_proc.stdout.strip()
    if base_proc.returncode != 0 or not base:
        return decide(None, has_merge_base=False)

    diff_paths = _git_nul_paths(repo, ("diff", "--name-only", "-z", base), env)
    untracked_paths = _git_nul_paths(repo, ("ls-files", "--others", "--exclude-standard", "-z"), env)
    if diff_paths is None or untracked_paths is None:
        return decide(None, has_merge_base=False)

    return decide([*diff_paths, *untracked_paths])


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    root = pathlib.Path(args[0]) if args else REPO
    validate_full = os.environ.get("VALIDATE_FULL", "0") == "1"
    print(inspect_repo(root, validate_full=validate_full).format_line())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
