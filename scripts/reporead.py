"""Reading the repository as git has it: the index, the bytes, and ResourceSet rows.

THE ONE GIT READER. Four tools that are not the lint answer questions about what git
tracks — `audit_common` (for `ns`/`pv`), `buildroots`, `ns-audit` and `pv-audit` (a fifth,
`ntfy-credentials-check`, left with ntfy, ADR-0074) — and until 2026-12-05 they imported them
from `scripts/lintrepo.py`, whose docstring is about the lint's scope and its Finding/report
contract. That import was
wrong in both directions: those tools were handed a module that also owns a scope
(`MANIFEST_ROOTS` + `EXTRA_GLOBS`) and an error type (`CannotRun`) neither of them is about, so
`audit_common` had to lazy-import it INSIDE a function and translate the exception across a
boundary that should not exist. The reader is now a module of its own and the lint imports IT.

WHAT IS HERE IS PURE, WHICH IS WHY IT CAN BE A TOP-LEVEL IMPORT. Stdlib only — no PyYAML, no
repo module — because the audit members that use it (`pvc-audit`, `va-audit`, `image-audit`,
`spegel-verify`) run with an empty PEP 723 dependency list. `audit_common` may therefore import
this at module load, and `tracked_yaml_docs` no longer reaches into a second module from inside
a function body.

`RepoReadError` is the answer for "the read itself failed" — a git that is not installed or not
a checkout, a `rev:path` that does not exist. It carries `where` and `err` so a caller can
re-say the failure in its own vocabulary: `lintrepo.CannotRun` for the lint,
`audit_common.AuditError` for the audits, `buildroots.BuildRootsError` for the render pass.
That translation is the CALLER's, and it is one line each — the point is that no caller has to
import another caller's exception to do it.

Nothing here computes a domain fact. "Which rows are registered", "which app is orphaned" —
those belong to the tool asking; this module only knows what git tracks and what a
ResourceSet document's rows are.

Not a script: `scripts/lint.py` and the members beside it are the entry points, and each puts
this directory on `sys.path` the way it already runs every sibling.
"""

from __future__ import annotations

import os
import pathlib
import re
import subprocess
import sys
import tomllib
from collections.abc import Collection
from collections.abc import Mapping
from typing import Any

# The manifests this repo ships — what Flux renders. A REPOSITORY fact rather than a lint
# one: the build-root classifier, `pv-audit`'s PV templates and the lint's scope all read the
# same three trees, and they had three chances to drift while the tuple lived in the lint.
MANIFEST_ROOTS = ("apps", "infrastructure", "clusters")

# Shared repository declaration / configuration paths (stdlib-only, imported by lint and audits).
APP_REGISTRY = "clusters/home/app-registry.yaml"
INFRA_PIVOT = "clusters/home/infra-pivot.yaml"
MISE_CONFIG = ".mise/config.toml"
SOPS_CONFIG = ".sops.yaml"

# Upper bound for validation worker parallelism (`validate.sh`, `server-dry-run`, `buildroots`, `test_lint`).
MAX_JOBS = 8

# Flux prune-protection label keys/value enforced across rendered & declared namespaces.
PRUNE_DISABLED_KEY = "kustomize.toolkit.fluxcd.io/prune"
OPERATOR_PRUNE_KEY = "fluxcd.controlplane.io/prune"
PRUNE_DISABLED_VALUE = "disabled"

_SOPS_AGE_LINE_RE = re.compile(r"^\s*age:\s*(\S+)\s*$", re.MULTILINE)


class RepoReadError(Exception):
    """The read failed, so there is no answer to give — not a finding, and not a skip.

    `where` is repo-relative where that is meaningful (a `git -C` root otherwise) and `err`
    is the cause verbatim, so a caller can either quote both or re-file them under its own
    error type without losing anything.
    """

    def __init__(self, where: str, err: object) -> None:
        super().__init__(f"cannot read {where}: {err}")
        self.where = where
        self.err = err


def clean_git_env() -> dict[str, str]:
    """This process's environment minus git's repo-override variables.

    HERMETIC BY STRIPPING (`GIT_DIR` et al. dropped from the child env): checks run under
    `git push` (lefthook's pre-push calls validate.sh), and git EXPORTS its repo variables to
    hooks — so without the strip, `git -C <repo>` under a hook would answer for the directory
    the HOOK was invoked from, not the `-C` target.
    """
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def git_ls_files(root: pathlib.Path | str) -> frozenset[str]:
    """The git-tracked file set, repo-root-relative.

    An empty answer is NOT an error here: `git ls-files` in a tree with nothing staged
    answers nothing, and each caller decides what an empty set means for its own question
    (the lint's check 14 calls a tree with no declared StorageClass a finding; check 16
    passes on zero matches, because it asserts absence).
    A git that FAILS, on the other hand, is `RepoReadError` — the reader was not able to look.

    `-z`, not plain `ls-files`: this set is the lint's file set (#330) and the audits' subject
    set (#334), so a path that gets mangled is a file no check ever sees — silently, in the
    direction that reads as a pass. git quotes and escapes any name with a space or a
    non-ASCII byte in its default output, and splitting that on whitespace invents two paths
    that do not exist (`apps/x/scratch copy.yaml` became `apps/x/scratch` and `copy.yaml`);
    `-z` is NUL-terminated and needs no quoting, so it cannot.

    The paths are decoded as UTF-8 with `surrogateescape`, so a byte sequence that is not
    valid UTF-8 survives the round trip instead of raising mid-read.
    """
    root = pathlib.Path(root)
    completed = subprocess.run(
        ["git", "-C", str(root), "ls-files", "-z"],
        capture_output=True,
        check=False,
        env=clean_git_env(),
    )
    if completed.returncode != 0:
        detail = completed.stderr.decode("utf-8", "replace").strip()
        raise RepoReadError(str(root), detail or f"git exited {completed.returncode}")
    return frozenset(
        rel
        for rel in completed.stdout.decode("utf-8", "surrogateescape").split("\0")
        if rel
    )


def git_show(root: pathlib.Path | str, rev_path: str) -> bytes:
    """The raw bytes of ``rev_path`` (e.g. ``HEAD:path``) under ``root``.

    The COMMITTED bytes, for the readers whose subject is what is being pushed rather than
    what is on the disk: a working-tree file edited after the commit is not what Flux will
    apply, so a gate that judges a committed SOPS blob must not read the disk. Nothing calls it
    today — its one caller, `ntfy-credentials-check`, left with ntfy (ADR-0074) — and it stays
    because that guarantee is the reader's contract, asserted by its own suite, and it is what a
    future credential gate will want back. `GIT_*` hook overrides are
    stripped exactly as in `git_ls_files`.
    """
    completed = subprocess.run(
        ["git", "-C", str(root), "show", rev_path],
        capture_output=True,
        check=False,
        env=clean_git_env(),
    )
    if completed.returncode != 0:
        detail = completed.stderr.decode("utf-8", "replace").strip()
        raise RepoReadError(str(root), detail or f"git show {rev_path} exited {completed.returncode}")
    return completed.stdout


def tracked_yaml(root: pathlib.Path | str, roots: Collection[str] = ()) -> list[str]:
    """Sorted tracked ``.yaml``/``.yml`` paths, optionally filtered to ``roots``.

    Backed by `git_ls_files`, so every git-index consumer filters YAML paths through the same
    seam and gets the same `RepoReadError` when the tree is not a checkout. `roots` is matched
    on the FIRST path segment, which is what every caller means by a tree name.
    """
    tracked = git_ls_files(pathlib.Path(root))
    return [
        rel
        for rel in sorted(tracked)
        if rel.endswith((".yaml", ".yml")) and (not roots or rel.split("/", 1)[0] in roots)
    ]


def resourceset_inputs(doc: object) -> list[dict]:
    """The named mapping rows from a ResourceSet document's ``spec.inputs``.

    Returns an empty list unless ``doc`` is a mapping with a ``spec.inputs`` list; entries
    without a string ``name`` are omitted so malformed rows never crash callers with a
    KeyError or TypeError.

    SILENT BY CONTRACT, because every caller's shape finding belongs to another check: a
    ResourceSet document is the lint's check 1b (its ``SCHEMAS`` are the App Registry and the
    pivot), and ``checks.rows``/``checks.pivot_rows`` want "no rows" so that 1b is the one
    sentence about a ``spec`` nobody can read. The one document 1b does NOT cover —
    ``clusters/home/hardlink-substrate.yaml`` — is read by ``checks.substrate_rows`` instead,
    which names its own shape (a silent helper there would turn an unreadable row set into
    "this app has no substrate row"). The ``spec`` level is tested rather than defaulted with
    ``or {}``, which only falls back on a FALSY value: ``spec: 7`` used to reach ``.get`` on an
    int and raise out of the lint (#416).
    """
    if not isinstance(doc, dict):
        return []
    spec = doc.get("spec")
    raw = spec.get("inputs") if isinstance(spec, dict) else None
    if not isinstance(raw, list):
        return []
    return [row for row in raw if isinstance(row, dict) and isinstance(row.get("name"), str)]


def load_mise_config(raw: str | bytes, *, source: str = MISE_CONFIG) -> dict[str, Any]:
    """Parse `.mise/config.toml` bytes or text via `tomllib`, raising `RepoReadError` on bad TOML."""
    text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as err:
        raise RepoReadError(source, err) from None


def read_mise_config(repo_root: pathlib.Path | str) -> dict[str, Any]:
    """Read and parse `<repo_root>/.mise/config.toml`, raising `RepoReadError` on I/O or TOML errors."""
    config = pathlib.Path(repo_root) / MISE_CONFIG
    try:
        return load_mise_config(config.read_bytes(), source=str(config))
    except OSError as err:
        raise RepoReadError(str(config), err) from err


def mise_task_names(config: Mapping[str, Any]) -> set[str]:
    """Return every declared task name and alias from a parsed `.mise/config.toml` mapping."""
    names: set[str] = set()
    tasks = config.get("tasks")
    if not isinstance(tasks, Mapping):
        return names
    for name, row in tasks.items():
        names.add(name)
        alias = row.get("alias") if isinstance(row, Mapping) else None
        if isinstance(alias, str):
            names.add(alias)
        elif isinstance(alias, list):
            names.update(entry for entry in alias if isinstance(entry, str))
    return names


def mise_tool_version(config: Mapping[str, Any], tool: str) -> str | None:
    """Return the pinned string version for `tool` under `[tools]`, or None when missing/invalid."""
    tools = config.get("tools")
    pin = tools.get(tool) if isinstance(tools, Mapping) else None
    if not isinstance(pin, str) or not pin:
        return None
    return pin.lstrip("v")


def sops_age_recipients(rules_text: str) -> list[str]:
    """Return every `age:` creation-rule recipient value declared in `.sops.yaml` text."""
    return _SOPS_AGE_LINE_RE.findall(rules_text)


def strip_yaml_comments(text: str) -> str:
    """Strip YAML `#` comment lines/tails while preserving quotes and `<< ... >>` expressions."""
    out: list[str] = []
    i, n = 0, len(text)
    node_start = True
    while i < n:
        c = text[i]
        if c == "\n":
            out.append(c)
            i += 1
            node_start = True
            continue
        if c in " \t\r":
            out.append(c)
            i += 1
            continue
        if c == "#" and (node_start or text[i - 1] in " \t"):
            j = text.find("\n", i)
            i = n if j < 0 else j
            continue
        if text.startswith("<<", i):
            j = text.find(">>", i + 2)
            j = n if j < 0 else j + 2
            out.append(text[i:j])
            i = j
            node_start = False
            continue
        if c in "\"'" and node_start:
            j = i + 1
            while j < n and text[j] != c:
                j += 2 if (c == '"' and text[j] == "\\") else 1
            j = min(j + 1, n)
            out.append(text[i:j])
            i = j
            node_start = False
            continue
        out.append(c)
        i += 1
        node_start = c in ":-,[{?"
    return "".join(out)


def parse_jobs(raw: object, *, default: int = 4, max_jobs: int | None = MAX_JOBS) -> int:
    """Parse a positive worker count from `JOBS`-like input, falling back to `default` and clamping."""
    if isinstance(raw, bool):
        val = default
    elif isinstance(raw, int):
        val = raw
    elif isinstance(raw, str) and raw.strip().isdigit():
        val = int(raw.strip())
    else:
        val = default
    if val < 1:
        val = default
    if max_jobs is not None and val > max_jobs:
        return max_jobs
    return val


if __name__ == "__main__":  # pragma: no cover - imported, never run
    print("scripts/reporead.py is imported, not run; see scripts/lint.py and the audits", file=sys.stderr)
    raise SystemExit(2)
