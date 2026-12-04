#!/usr/bin/env python3
"""Reading the repository as git has it: the index, the bytes, and ResourceSet rows.

THE ONE GIT READER. Five tools that are not the lint answer questions about what git
tracks — `audit_common` (for `ns`/`pv`), `buildroots`, `ns-audit`, `pv-audit` and
`ntfy-credentials-check` — and until 2026-12-05 they imported them from `scripts/lintrepo.py`,
whose docstring is about the lint's scope and its Finding/report contract. That import was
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
import subprocess
import sys
from collections.abc import Collection

# The manifests this repo ships — what Flux renders. A REPOSITORY fact rather than a lint
# one: the build-root classifier, `pv-audit`'s PV templates and the lint's scope all read the
# same three trees, and they had three chances to drift while the tuple lived in the lint.
MANIFEST_ROOTS = ("apps", "infrastructure", "clusters")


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
    `git push` (lefthook's pre-push calls validate.sh and ntfy-credentials-check), and git
    EXPORTS its repo variables to hooks — so without the strip, `git -C <repo>` under a hook
    would answer for the directory the HOOK was invoked from, not the `-C` target.
    """
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def git_ls_files(root: pathlib.Path | str) -> frozenset[str]:
    """The git-tracked file set, repo-root-relative.

    An empty answer is NOT an error here: `git ls-files` in a tree with nothing staged
    answers nothing, and the callers decide what that means (the lint's check 16 calls a
    selector matching nothing a finding — "a tombstone that guards nothing asserts nothing").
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
    what is on the disk: ntfy's secrets are read this way in the pre-push hook, because a
    working-tree file edited after the commit is not what Flux will apply. `GIT_*` hook
    overrides are stripped exactly as in `git_ls_files`.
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


if __name__ == "__main__":  # pragma: no cover - imported, never run
    print("scripts/reporead.py is imported, not run; see scripts/lint.py and the audits", file=sys.stderr)
    raise SystemExit(2)
