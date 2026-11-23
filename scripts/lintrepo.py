#!/usr/bin/env python3
"""The lint's reader: a repository snapshot, plus the Finding/report contract.

This is the ONE module that touches the environment — the filesystem, `git`, and
nothing else. Everything a check needs arrives in a `Snapshot`, so a check is a
pure function of data and never learns where that data came from. The seam exists
because the alternative (the shape `scripts/lint.py` was in until 2026-11-21) is
seventeen module-scope loops that each re-derive their own inputs: the only
interface is then the process, and a single check cannot be exercised alone.

Imported by `scripts/lint.py` (the CLI) and by `scripts/checks.py` (the
judgements). Not a script: `uv run --script scripts/lint.py` is the entry point,
and it puts this directory on `sys.path` the way it already runs every sibling.

Exit semantics, in one place because ten call sites used to restate them:

    A finding is a violation of a repo invariant — the caller decides the code.
    `CannotRun` is the other answer: this lint could not look at something it is
    responsible for, so there is no verdict to give. It is an exception rather
    than a value because a half-read repository is not a state any check may be
    handed: a check that received one would report violations caused by the
    missing input.

Nothing here computes a domain fact. "Which rows are registered", "which
hostnames a route serves" — those live in checks.py, because they are what the
checks argue about, not what a file is.
"""

from __future__ import annotations

import os
import pathlib
import subprocess
import sys
from dataclasses import dataclass
from dataclasses import field

import yaml

# Two roots, not one: the manifests the repo ships (what Flux renders) and the
# few non-manifest paths the checks quote or scan (see EXTRA_GLOBS). Both are
# walked ONCE, here — check 13 used to re-declare the manifest globs 1 300 lines
# after the constant that already held them.
MANIFEST_ROOTS = ("apps", "infrastructure", "clusters")

# Paths a check needs that are NOT manifests: check 13 scans prose for VIP
# literals (the incident behind ADR-0010 was a stale address in a comment), check
# 16 reads the frozen record's tombstone, check 17 reads the Terraform node table
# and the egress policy directory. A check that starts needing a new kind of file
# edits this tuple — the friction is deliberate: it is the one visible record of
# what this lint knows about the repository beyond its YAML.
EXTRA_GLOBS = (
    "CONTEXT.md",
    "docs/adr/*.md",
    "docs/superpowers/README.md",
    "terraform/variables.tf",
    "infrastructure/egress-gateway/*.yaml",
)


class CannotRun(Exception):
    """This lint could not look at something, so it has no verdict.

    `where` is root-relative and `err` is the cause verbatim, so the CLI can print
    `LINT ERROR: cannot read/parse <where>: <err>` — the wording the gate has
    always used, with the path made relative so it means the same thing on any
    machine.
    """

    def __init__(self, where: str, err: object) -> None:
        super().__init__(f"cannot read/parse {where}: {err}")
        self.where = where
        self.err = err


@dataclass(frozen=True)
class Finding:
    """One violation: the check label it is filed under, and the text.

    The label is the first word of the printed line (`  [edge] …`) and is what a
    reader branches on. It stays a plain string that the check chooses, because
    the split is not one-to-one: `edge` covers the Gate Class, the Edge
    ParentRef patch and the SecurityPolicy, and calling them one label is what
    the gate has always reported.
    """

    check: str
    msg: str


def as_line(finding: Finding) -> str:
    """The printed form of one finding — two spaces, the label in brackets."""
    return f"  [{finding.check}] {finding.msg}"


@dataclass(frozen=True)
class Snapshot:
    """Everything the checks read, read once.

    `docs` holds every manifest in MANIFEST_ROOTS, parsed, keyed by absolute
    path; `text` holds raw text for every path anything here or in a check
    needs (manifests included — a check that greps a file is not obliged to
    re-parse it). `tracked` is the git-tracked set as `git ls-files` reports it
    (repo-root-relative), and `apps` is the app-directory listing.

    `shape_findings` pair a path with the finding the READER had to produce,
    because it — not a check — is what noticed a non-mapping first document.
    They are reported only for paths a CHECK actually reads (`shape_report()`):
    the old module only noticed such a file if some check happened to parse it,
    and widening that would be a gate tightening smuggled into a refactor.
    Those that are reported lead the report, so the cause is findable above the
    complaints a half-empty document provokes below.

    `files` and `dirs` are the listing of MANIFEST_ROOTS, so `exists()` and
    `is_dir()` are set lookups: a check that asks "is there a route file here?"
    is asking about data, not touching a disk.
    """

    root: pathlib.Path
    docs: dict[pathlib.Path, list]
    text: dict[pathlib.Path, str]
    tracked: frozenset[str]
    apps: tuple[str, ...]
    files: frozenset[pathlib.Path] = frozenset()
    dirs: frozenset[pathlib.Path] = frozenset()
    shape_findings: tuple[tuple[pathlib.Path, Finding], ...] = field(default_factory=tuple)
    # Paths a check asked `first_doc()` about. Mutable by design: it records what
    # the checks did, which the report needs and no earlier reader could know.
    touched: set[pathlib.Path] = field(default_factory=set, compare=False)

    # -- lookups the checks use instead of reaching for the disk ---------------

    def abs(self, rel: str | os.PathLike[str]) -> pathlib.Path:
        """The absolute path of a repo-relative string."""
        return self.root / str(rel)

    def rel(self, path: pathlib.Path) -> str:
        """A root-relative string for a path — the form a finding quotes."""
        return path.relative_to(self.root).as_posix()

    def manifest_files(self) -> list[pathlib.Path]:
        """Every parsed manifest, in deterministic order."""
        return sorted(self.docs)

    def exists(self, rel: str | os.PathLike[str]) -> bool:
        """True when the path is a FILE (or a symlink to one) the reader listed."""
        return self.abs(rel) in self.files

    def is_dir(self, rel: str | os.PathLike[str]) -> bool:
        """True when the path is a DIRECTORY the reader listed."""
        return self.abs(rel) in self.dirs

    def files_under(self, rel_dir: str, suffix: str | None = None) -> list[pathlib.Path]:
        """Files inside one directory of the tree, as the reader saw them.

        Sourced from `text`, which the reader fills for the manifest roots and
        the extra globs: a caller asking for a directory nobody read gets an
        empty list, not a disk walk.
        """
        base = self.abs(rel_dir)
        return sorted(
            p
            for p in self.text
            if p.parent == base and (suffix is None or p.name.endswith(suffix))
        )

    def subdirs(self, rel_dir: str) -> list[pathlib.Path]:
        """Immediate subdirectories of a path, from the reader's listing."""
        base = self.abs(rel_dir)
        return sorted(p for p in self.dirs if p.parent == base)

    def first_doc(self, path: pathlib.Path) -> dict:
        """The file's first document, GUARANTEED to be a mapping.

        `{}` when the file holds no document at all (empty, comment-only) — and
        `{}` when it holds a non-mapping first document, which the reader has
        already reported as a shape finding (see `_shape_findings`).

        A path the reader did not parse is parsed here through `_parse`, which
        fails as it always has (`CannotRun`, exit 2) if the file is not there.

        Validating the RAW first document, rather than the first non-null one,
        is what lets `null` be named: filtering falsy documents would turn an
        explicit `null` into zero documents, indistinguishable from an empty
        file — exactly the shape this catches.
        """
        self.touched.add(path)
        docs = self.docs.get(path)
        if docs is None:
            docs = _parse(self.root, path)
        return docs[0] if docs and isinstance(docs[0], dict) else {}

    def shape_report(self) -> list[Finding]:
        """Shape findings for files a check actually read, in report order.

        The old module reported a non-mapping first document when a check parsed
        the file, and stayed silent about a malformed manifest no check read
        (verified: a list-first-document under `infrastructure/monitoring/`,
        listed in its kustomization, exited 0 before this refactor). Keeping that
        scope is the difference between "the same verdicts" and a gate
        tightening; widening it belongs in its own change.
        """
        return [finding for path, finding in self.shape_findings if path in self.touched]

    def read_text(self, path: pathlib.Path) -> str:
        """Raw text for a path the snapshot read.

        A path the reader never walked is read here — and fails exactly as it
        always has, with `CannotRun` carrying the real `OSError`. That keeps the
        three codes honest: a check that was supposed to read `terraform/…` and
        finds nothing there has not judged anything, so it must not report "the
        repo is wrong". (A file the reader DID read is data; only the fallback
        touches the disk, and it touches it once.)
        """
        if path in self.text:
            return self.text[path]
        return _read(self.root, path)


def _read(root: pathlib.Path, path: pathlib.Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError as err:
        raise CannotRun(path.relative_to(root).as_posix(), err) from None


def _parse(root: pathlib.Path, path: pathlib.Path) -> list:
    try:
        return list(yaml.safe_load_all(_read(root, path)))
    except yaml.YAMLError as err:
        raise CannotRun(path.relative_to(root).as_posix(), err) from None


def git_ls_files(root: pathlib.Path) -> frozenset[str]:
    """The git-tracked file set, repo-root-relative.

    An empty answer is NOT an error here: check 16 is what decides that a
    selector matching nothing is a finding ("a tombstone that guards nothing
    asserts nothing"), and it must be able to say so. A git that FAILS, on the
    other hand, is cannot-run — the reader was not able to look.
    """
    completed = subprocess.run(
        ["git", "-C", str(root), "ls-files"], capture_output=True, text=True, check=False
    )
    if completed.returncode != 0:
        raise CannotRun(
            str(root), completed.stderr.strip() or f"git exited {completed.returncode}"
        )
    return frozenset(completed.stdout.split())


def snapshot(root: pathlib.Path | str, tracked=None) -> Snapshot:
    """Read the repository at `root` into a Snapshot.

    `tracked` is the tracked-files provider: `git_ls_files` in production, and a
    literal set in a test — the seam that lets a fixture directory (which is not
    a git repository) be judged by the same code that judges this checkout.
    """
    root = pathlib.Path(root).resolve()
    docs: dict[pathlib.Path, list] = {}
    text: dict[pathlib.Path, str] = {}
    shape_findings: list[tuple[pathlib.Path, Finding]] = []
    seen_shape: set[pathlib.Path] = set()

    manifest_paths = sorted(
        {p for r in MANIFEST_ROOTS for p in root.glob(f"{r}/**/*.y*ml") if p.is_file()}
    )
    for path in manifest_paths:
        text[path] = _read(root, path)
        docs[path] = _parse(root, path)
    for pattern in EXTRA_GLOBS:
        for path in sorted(root.glob(pattern)):
            if path.is_file() and path not in text:
                text[path] = _read(root, path)

    # A first document that is not a mapping cannot be read as a manifest. It is
    # reported rather than raised: dying here would take the whole run — and the
    # pre-push gate — down with it and hide every other finding, which this
    # lint has rejected since check 10 (see checks.py). Keyed on the REAL path
    # because callers reach the same file through different strings; a file read
    # by several checks is named once.
    for path in manifest_paths:
        docs_here = docs[path]
        if not docs_here:
            continue
        first = docs_here[0]
        if not isinstance(first, dict):
            key = pathlib.Path(os.path.realpath(path))
            if key in seen_shape:
                continue
            seen_shape.add(key)
            shape_findings.append(
                (
                    path,
                    Finding(
                        "shape",
                        f"{path.relative_to(root).as_posix()}: first document is "
                        f"{type(first).__name__}, not a mapping — a manifest must be a "
                        f"YAML mapping",
                    ),
                )
            )

    apps = tuple(sorted(p.name for p in root.glob("apps/*") if p.is_dir()))
    # The file and directory listings, so no check has to ask the filesystem
    # whether a path exists: membership in these sets is the whole test.
    files = frozenset(p for r in MANIFEST_ROOTS for p in (root / r).rglob("*") if p.is_file())
    dirs = frozenset(p for r in MANIFEST_ROOTS for p in (root / r).rglob("*") if p.is_dir())
    provider = git_ls_files if tracked is None else tracked
    return Snapshot(
        root=root,
        docs=docs,
        text=text,
        tracked=frozenset(provider(root)) if callable(provider) else frozenset(provider),
        apps=apps,
        files=files,
        dirs=dirs,
        shape_findings=tuple(shape_findings),
    )


def report(findings: list[Finding], counts: dict[str, int]) -> tuple[str, int]:
    """The report text and the exit code, from the findings alone.

    A pure function so its two shapes — every violation listed, or the single OK
    line — are testable without a repository and without a CLI. `counts` is the
    shape of the OK line (apps, substrate rows, databases), read from the
    snapshot by the caller rather than recomputed here.
    """
    if findings:
        return (
            f"CONSISTENCY LINT: {len(findings)} violation(s)\n"
            + "\n".join(as_line(f) for f in findings),
            1,
        )
    return (
        f"CONSISTENCY LINT: OK ({counts['apps']} apps, {counts['substrate']} substrate rows, "
        f"{counts['databases']} databases)",
        0,
    )


def error_line(err: CannotRun) -> str:
    """The stderr line for a cannot-run, in the gate's established wording."""
    return f"LINT ERROR: {err}"


if __name__ == "__main__":  # pragma: no cover - the CLI is scripts/lint.py
    print("scripts/lintrepo.py is imported, not run; the entry point is scripts/lint.py", file=sys.stderr)
    raise SystemExit(2)
