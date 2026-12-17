"""The cross-suite test harness: a hermetic git environment, a PATH built from named tools.

WHY THIS MODULE EXISTS (#477). `test_audits.py` held 2 909 lines, and three of its helpers were the
SAME helper as in other suites — copied, with the reasoning restated each time:

  1. `HERMETIC_GIT_ENV`. The pre-push hook runs `scripts/validate.sh`, and git EXPORTS its repo
     variables (`GIT_DIR`, `GIT_WORK_TREE`, `GIT_INDEX_FILE`) to hooks — so inside the hook, `git -C
     <fixture>` honours the inherited `GIT_DIR` over its own `-C`. That is not hypothetical: it
     staged fixture files into the REAL index (hundreds of stray entries, `apps/broken/namespace.yaml`
     among them) and reddened the suite from inside the pre-push hook, the developer's checkout
     corrupted by running the tests. Every child git call in this directory drops those variables, and
     one link in the chain forgetting to is enough to lose the property — so it is stated here once,
     with `hermetic_git_env()`, instead of in three suites' headers.
  2. `SYSTEM_TOOLS` + the PATH that holds exactly them. A test that asserts "this program is not on
     PATH" is a claim about the HOST unless the PATH is built: it used to be the literal string
     `/usr/bin:/bin` with a comment asserting no terraform lived there — false on any machine with a
     distro terraform, and the case then failed with "expected refusal, got 0", a red gate that said
     nothing about the code under test (#406). Naming the tools makes the claim true by construction,
     on a laptop and in CI alike.
  3. the shipped-program loaders — one `load_shipped_module()` for the `.py` programs the
     cluster mounts, kept here so each suite's five-line exec copy does not drift from the others.

WHY A FAILURE AND NOT A SKIP when a system tool is missing: a machine without `bash`, `dirname` or a
python cannot run the thing under test at all, so there is nothing to skip TO — the suite says which
tool is absent and goes red, rather than reporting a green run that proved nothing.

NOT HERE: the audit family's contract and fixtures (`auditharness.py` — the member suites' shared
half). This module knows nothing about any particular program.

Usage: imported by the suites; not a script, and its name carries no `test_` prefix so neither
`validate:checks` nor `test_stage_list.py` treats it as a suite.
"""

from __future__ import annotations

import ast
from collections.abc import Mapping
import os
import pathlib
import shutil
import subprocess
import sys
import types

TESTS_DIR = pathlib.Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent
REPO = SCRIPTS_DIR.parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import reporead  # noqa: E402

# The programs a shell-based suite reaches through PATH, and nothing else: the shell that runs the
# subject, `dirname` (the one shell-out in the shim and in query.sh), and an interpreter.
#
# `python3` is here for the STUBS, not for the repository: `kubectl-stub.py`, `sops-stub.py` and
# their siblings are executed by the kernel through `#!/usr/bin/env python3` and cannot read the
# project environment (#537), so they need an interpreter on the PATH a case builds. mise installs
# no interpreter at all since #537's second PR, which makes the `sys.executable` symlink below the
# ONLY `python3` a case can rely on. The entry points themselves are started by `uv`, which a case
# supplies as a stub of its own when it needs one — `SYSTEM_TOOLS` stays the ambient floor, which is
# what makes "nothing else is on PATH" a claim this constant can carry.
SYSTEM_TOOLS = ("bash", "dirname", "python3")


def hermetic_git_env() -> dict[str, str]:
    """Delegate to `reporead.clean_git_env()` so test suites share the production strip rule."""
    return reporead.clean_git_env()


def git(root: pathlib.Path | str, *args: str) -> str:
    """Run one git command in `root` — hermetic by stripping — and return its stdout."""
    return subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        check=True,
        env=hermetic_git_env(),
    ).stdout


def init_git_repo(
    root: pathlib.Path | str,
    files: Mapping[str, str] | None = None,
    *,
    stage: bool = True,
    commit: bool = False,
    branch: str | None = None,
    bare: bool = False,
    message: str = "init",
    user_name: str = "Test",
    user_email: str = "test@example.com",
) -> pathlib.Path:
    """Initialize a hermetic temporary git repository, optionally writing, staging, and committing files."""
    repo = pathlib.Path(root)
    repo.mkdir(parents=True, exist_ok=True)
    env = hermetic_git_env()
    init_cmd = ["git", "init", "-q"]
    if bare:
        init_cmd.append("--bare")
    if branch is not None:
        init_cmd.extend(["-b", branch])
    init_cmd.append(str(repo))
    subprocess.run(init_cmd, check=True, capture_output=True, env=env)
    if bare:
        return repo
    if files:
        for rel, body in files.items():
            path = repo / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body, encoding="utf-8")
    if stage and (files or commit):
        git(repo, "add", "-A")
    if commit:
        git(repo, "config", "user.name", user_name)
        git(repo, "config", "user.email", user_email)
        git(repo, "config", "core.excludesFile", os.devnull)
        git(repo, "config", "commit.gpgsign", "false")
        git(repo, "commit", "-q", "-m", message)
    return repo


def module_imports(path: pathlib.Path | str, *, top_level_only: bool = False) -> set[str]:
    """Top-level module names imported in Python file `path` via `import` or non-relative `from`."""
    tree = ast.parse(pathlib.Path(path).read_text(encoding="utf-8"))
    nodes = tree.body if top_level_only else ast.walk(tree)
    imported: set[str] = set()
    for node in nodes:
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            imported.add(node.module.split(".")[0])
    return imported


def module_symbols(path: pathlib.Path | str) -> set[str]:
    """Every `Name.id` and `Attribute.attr` identifier referenced in Python file `path`."""
    tree = ast.parse(pathlib.Path(path).read_text(encoding="utf-8"))
    names = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    names |= {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    return names


def non_docstring_strings(path: pathlib.Path | str) -> list[str]:
    """Every string literal in Python file `path` excluding module, class, and function docstrings."""
    tree = ast.parse(pathlib.Path(path).read_text(encoding="utf-8"))
    docstring_ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
                docstring_ids.add(id(first.value))
    return [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstring_ids
    ]


def shipped_source(rel: str) -> str:
    """Text of a `.py` program that ships to the cluster (the repo file at `rel`)."""
    return (REPO / rel).read_text(encoding="utf-8")


def load_shipped_module(name: str, rel: str) -> types.ModuleType:
    """Exec the shipped program at `rel` as a fresh module, `__file__` naming its repo path."""
    source = shipped_source(rel)
    mod = types.ModuleType(name)
    mod.__file__ = rel
    exec(compile(source, rel, "exec"), mod.__dict__)
    return mod


def system_path(directory: pathlib.Path | str, tools: tuple[str, ...] = SYSTEM_TOOLS) -> pathlib.Path:
    """A directory holding EXACTLY `tools`, each symlinked from the ambient PATH.

    `python3` is this process's own interpreter rather than a PATH lookup: the stubs and subjects
    these suites run must be interpreted by the python running the suite, or the "it works here"
    claim is about a different interpreter. Symlinks rather than copies, because a copy drifts while
    a link cannot — and a case asserts the directory holds nothing else, which is what makes
    "`kubectl` is not on PATH" true rather than assumed.
    """
    out = pathlib.Path(directory)
    out.mkdir(parents=True, exist_ok=True)
    for tool in tools:
        source = sys.executable if tool == "python3" else shutil.which(tool)
        if source is None:
            raise RuntimeError(
                f"this machine's PATH has no {tool}: the suite runs its subject through "
                f"{', '.join(tools)}, so it cannot be tested here"
            )
        (out / tool).symlink_to(source)
    return out


def install_stub(source: pathlib.Path | str, dest: pathlib.Path) -> pathlib.Path:
    """Copy a stub onto a directory that will be a PATH entry, and return the copy.

    Copied rather than symlinked because the stub is executed by NAME from PATH and its own file
    mode is what makes it executable; `dest` may carry a different name than the source.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, dest)
    dest.chmod(dest.stat().st_mode | 0o111)
    return dest


if __name__ == "__main__":  # pragma: no cover - a harness, not a suite
    print("scripts/tests/harness.py is imported by the suites, not run", file=sys.stderr)
    raise SystemExit(2)
