#!/usr/bin/env python3
"""The lint's reader: a repository snapshot, plus the Finding/report contract.

This is the ONE module that touches the environment — the filesystem, `git`, and
nothing else. Everything a check needs arrives in a `Snapshot`, so a check is a
pure function of data and never learns where that data came from. The seam exists
because the alternative (the shape `scripts/lint.py` was in until 2026-11-21) is
seventeen module-scope loops that each re-derive their own inputs: the only
interface is then the process, and a single check cannot be exercised alone.

Imported by `scripts/lint.py` (the CLI) and by `scripts/checks/` (the judgements). Not a script: `uv run --script scripts/lint.py` is the entry point,
and it puts this directory on `sys.path` the way it already runs every sibling.

Exit semantics, in one place because ten call sites used to restate them:

    A finding is a violation of a repo invariant — the caller decides the code.
    `CannotRun` is the other answer: this lint could not look at something it is
    responsible for, so there is no verdict to give. It is an exception rather
    than a value because a half-read repository is not a state any check may be
    handed: a check that received one would report violations caused by the
    missing input.

Nothing here computes a domain fact. "Which rows are registered", "which
hostnames a route serves" — those live in checks/, because they are what the
checks argue about, not what a file is.

WHAT THIS GATE JUDGES: WHAT GIT IS TRACKING, NOT THE WORKING TREE (#330).
The file set every check sees is the intersection of two things — what
`git ls-files` reports and what the scope patterns below cover (MANIFEST_ROOTS
plus EXTRA_GLOBS). Neither half is the answer on its own. The tree alone judges
debris: an untracked copy of a manifest with an undeclared storage class was a
`[storage]` finding, an untracked namespace a `[namespace]` one, an untracked
`ConfigMap` holding a pool address a `[vip]` one — and the same commit then
passed in CI, which sees only tracked files. That silent two-way disagreement is
what this decision removes; `git ls-files` alone would judge the whole
repository, including every README.

PRECISELY WHAT `git ls-files` REPORTS: THE INDEX — what git is tracking, which
is a `git add` and not yet a `git commit`. #330 said "the COMMIT", and the
mechanism is one step shorter than that word: a file that is STAGED is judged,
before any commit exists, and a `git rm --cached` removes a file from the judged
set while its bytes are still on the disk. That is the behaviour the ticket's own
consequence describes ("invisible until `git add`"), and it is what the gate
should do — the pre-push hook runs after a commit but the gate is useful before
one, and nothing is gained by waiting for the commit object to exist. The
wording below says "tracked" where that is what is meant, and "commit" only where
the committed state really is the subject (what Flux applies, what CI sees).

The alternative — judge the working tree, with the ignore rules applied — was
rejected for THIS repository because every other statement of the gate
(CLAUDE.md, .github/workflows/validate.yml, lefthook.yml's pre-push hook) makes
one promise: a local pass means the same thing as a CI pass. A working-tree
reader cannot keep it. CI has no untracked files at all, and the local run would
see whatever a developer happened to leave beside the checkout.

The consequences, stated here because they are the ones a reader will trip on:

  * An ignored path can never reach the gate, by construction. `.gitignore` hides
    what git does not track — this repo's `tfplan`, `*.tfstate`, `kubeconfig`,
    `talosconfig`, `.kubeconform-cache/` — and the index holds only what the
    ignore rules let through, so there is no second place for `.gitignore` to
    drift from either. (A file that is BOTH tracked and matched by an ignore rule
    is tracked, so it is judged, and rightly: none exist today —
    `git ls-files -ci --exclude-standard` is empty.)
  * A hand-placed manifest that is not tracked is INVISIBLE to every check until
    `git add` puts it in the index. That is not a hole: Flux applies what is
    pushed, so an untracked manifest can never reach the cluster and a finding
    about it could not describe anything the cluster would do. Staging is the
    entire fix, and it is the same action that starts making the file deployable.
  * The FILE SET is the index; the BYTES are the working tree. A tracked
    manifest's content is read off the disk, so an EDIT is judged before it is
    committed — that is the whole point of a pre-push gate — while a new file is
    not judged until `git add`. The asymmetry is deliberate: a gate that read
    content out of the index or the commit object would go green on the error you
    are about to commit, and the pre-push hook exists to catch exactly that.
  * A path the index has and the working tree does not (a plain `rm` before
    `git add`) is cannot-run, not a silent skip: that checkout is incomplete, so
    there is no verdict to give — the answer this lint already gives every
    unreadable input, and the only one that cannot disagree with CI.

`Snapshot` has exactly ONE file source for every check, so the answer
cannot be reintroduced as a second reader: a check that wants a file outside the
scope edits EXTRA_GLOBS, and a check that names a scoped path the index does not
have gets `CannotRun` rather than a file read off the disk.

THE SEAM UNDER THE SNAPSHOT — `Index` (2026-12-01). The two constructors this
module used to carry (`snapshot(root)` reading the git index off the disk,
`from_files(files)` reading a dict in memory) were one reader with two entrances,
and the reader had grown a branch per entrance: `_raw_files` for the in-memory
case, `_parse` for the disk case, and a `tracked=` parameter that could be a set
OR a callable. The seam is now a VALUE — `Index(tracked, text)`: every path the
index has, and the bytes of the in-scope ones — with ONE implementation above it
and two adapters that build one (`git_index` in production, a dict in a test).
`tracked` is the WHOLE index, scope NOT applied, because checks 16 and 1b ask
"is this path tracked" about `docs/` paths the gate never reads; `text` is only
what is in scope, because a file outside it is not the gate's to judge and so is
not its to read either. That split is the same decision as WHAT THIS GATE JUDGES,
one level down, and it is why a `Snapshot` built from either adapter compares
equal: there is nothing left in it that says which one built it.
"""

from __future__ import annotations

import os
import pathlib
import re
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from dataclasses import field
from typing import NamedTuple

import yaml

# Two roots, not one: the manifests the repo ships (what Flux renders) and the
# few non-manifest paths the checks quote or scan (see EXTRA_GLOBS). Both are
# matched against the index ONCE, here — check 13 used to re-declare the manifest
# globs 1 300 lines after the constant that already held them.
MANIFEST_ROOTS = ("apps", "infrastructure", "clusters")

# Paths a check needs that are NOT manifests: check 19 reads the two front-door docs and
# the task table they advertise (a `mise run` name has to resolve, so the table is an
# input), check 13 scans prose for VIP
# literals (the incident behind ADR-0010 was a stale address in a comment), check
# 16 reads the frozen record's tombstone, check 17 reads the Terraform node table
# and the egress policy directory, and `public_surface` reads the Cloudflare edge
# root's own HCL (ADR-0051: the public allowlist is a row field whose three
# projections live in `locals.tf` and `tunnel.tf`, and no HCL parser can run it). A check that starts needing a new kind
# of file edits this tuple — the friction is deliberate: it is the one visible
# record of what this lint knows about the repository beyond its YAML.
EXTRA_GLOBS = (
    "CONTEXT.md",
    "docs/adr/*.md",
    "docs/superpowers/README.md",
    "terraform/variables.tf",
    "infrastructure/egress-gateway/*.yaml",
    "terraform/cloudflare/*.tf",
    "CLAUDE.md",
    "README.md",
    ".mise/config.toml",
    ".sops.yaml",  # the SOPS creation rules — check 21 judges the one recipient it names (ADR-0054)
)


# The scope, as matchers over repo-relative paths. The reader used to WALK this
# tree with `Path.glob`; it now matches the index's file list against the same
# patterns, so the two halves of the decision (`git ls-files` says the file is
# part of the index, these say the gate is responsible for it) are both pure
# data — and `ScopeMatcherTest` cross-checks them against a real glob on a real
# directory tree, which is the only way the rewrite can be trusted.
#
# `**/` keeps the meaning glob gives it — ZERO or more directories, so
# `apps/**/*.y*ml` matches `apps/one.yaml` as well as `apps/one/hr.yaml`
# (verified against pathlib). `PurePath.match` does NOT read it that way, which
# is why this is a translation rather than a `.match()` call.
def _scope_regex(pattern: str) -> re.Pattern[str]:
    """One glob pattern as a whole-path matcher (`*` stays inside a segment)."""
    out: list[str] = []
    i = 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append(r"(?:[^/]+/)*")
            i += 3
        elif pattern[i] == "*":
            out.append(r"[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append(r"[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out) + r"\Z")


MANIFEST_SCOPE = tuple(_scope_regex(f"{root}/**/*.y*ml") for root in MANIFEST_ROOTS)
EXTRA_SCOPE = tuple(_scope_regex(pattern) for pattern in EXTRA_GLOBS)


def is_manifest(rel: str | os.PathLike[str]) -> bool:
    """True when the repo-relative path is one of the manifests Flux renders."""
    text = str(rel)
    return any(rx.match(text) for rx in MANIFEST_SCOPE)


def in_scope(rel: str | os.PathLike[str]) -> bool:
    """True when the gate is responsible for the repo-relative path.

    Every manifest, plus the few non-manifest paths EXTRA_GLOBS names. A path
    outside this is not read, and a check that asks for one the index does not
    have is told so rather than handed whatever the disk happens to carry.
    """
    text = str(rel)
    return any(rx.match(text) for rx in MANIFEST_SCOPE + EXTRA_SCOPE)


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
    the split is not one-to-one: `edge` covers the Gate Class — its value in either
    ResourceSet (check 1b) and both Cloudflare surfaces (18) — the Edge ParentRef
    patch and the SecurityPolicy, and calling them one label is what the gate has
    always reported. `deps` carries two messages for the same reason: a dep that
    resolves nowhere (`pivot`) and a cycle (`registration_graph`, 4d) are one field
    read two ways, and a reader who sees `[deps]` knows to look at the dep lists.
    """

    check: str
    msg: str


def as_line(finding: Finding) -> str:
    """The printed form of one finding — two spaces, the label in brackets."""
    return f"  [{finding.check}] {finding.msg}"


@dataclass(frozen=True)
class Snapshot:
    """Everything the checks read, read once.

    `docs` holds every manifest the index has, parsed, keyed by absolute path;
    `text` holds raw text for every scoped path anything here or in a check
    needs (manifests included — a check that greps a file is not obliged to
    re-parse it). `tracked` is what git is tracking — the INDEX, as `git ls-files`
    reports it, repo-root-relative, scope NOT applied — not merely check 16's
    input but the SOURCE of the file set, and `apps` is the app-directory
    listing derived from it.

    Built from an `Index` and nothing else (`from_index`), so two adapters — the
    git index in production, a dict in a test — produce two Snapshots that compare
    equal. No field says which one built it.

    `shape_findings` pair a path with the finding the READER had to produce,
    because it — not a check — is what noticed a non-mapping first document.
    They are reported only for paths a CHECK actually reads (`shape_report()`):
    the old module only noticed such a file if some check happened to parse it,
    and widening that would be a gate tightening smuggled into a refactor.
    Those that are reported lead the report, so the cause is findable above the
    complaints a half-empty document provokes below.

    `files` and `dirs` are the listing of MANIFEST_ROOTS **as the index has
    it** — a path is a file when git tracks it under a root, a directory when
    git tracks something beneath it — so `exists()` and `is_dir()`
    are set lookups and answer the question about a checkout rather than about
    this disk. A check that asks "is there a route file here?" is asking whether
    Flux will apply one.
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

    @classmethod
    def from_index(cls, index: Index, *, root: pathlib.Path | str = "/repo") -> Snapshot:
        """Build a `Snapshot` from an `Index` — the ONE constructor.

        Both adapters go through here: `git_index(root)` in production, a dict a
        test wrote. Nothing in the result records which, which is what lets a
        contract test assert the two agree by comparing `Snapshot` objects.
        """
        root = pathlib.Path(root).resolve()
        docs: dict[pathlib.Path, list] = {}
        text: dict[pathlib.Path, str] = {}
        shape_findings: list[tuple[pathlib.Path, Finding]] = []
        seen_shape: set[pathlib.Path] = set()

        for rel in sorted(index.tracked):
            path = root / rel
            body = index.text.get(rel)
            if body is None:
                if in_scope(rel):
                    # Tracked and in scope, but the adapter read no bytes: the
                    # production adapter raises at its own read, so this is a
                    # hand-built Index missing a file it says is tracked.
                    raise CannotRun(rel, "tracked but not read — the Index is inconsistent")
                continue
            text[path] = body
            if is_manifest(rel):
                docs[path] = _loads(rel, body)

        for path in docs:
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

        roots = tuple(f"{r}/" for r in MANIFEST_ROOTS)
        files = frozenset(root / rel for rel in index.tracked if rel.startswith(roots))
        dirs: set[pathlib.Path] = set()
        for path in files:
            dirs.update(parent for parent in path.parents if parent != root)
        parts = {path.relative_to(root).parts for path in files}
        apps = tuple(sorted({q[1] for q in parts if len(q) >= 3 and q[0] == "apps"}))
        return cls(
            root=root,
            docs=docs,
            text=text,
            tracked=index.tracked,
            apps=apps,
            files=files,
            dirs=frozenset(dirs),
            shape_findings=tuple(shape_findings),
        )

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
        """True when the index has this path as a file under a manifest root."""
        return self.abs(rel) in self.files

    def is_dir(self, rel: str | os.PathLike[str]) -> bool:
        """True when the index has something beneath this path."""
        return self.abs(rel) in self.dirs

    def files_under(self, rel_dir: str, suffix: str | None = None) -> list[pathlib.Path]:
        """Files inside one directory, as the index has them.

        Sourced from `text`, which the reader fills for every scoped path of the
        index: a caller asking for a directory nobody read gets an empty list,
        not a disk walk.
        """
        base = self.abs(rel_dir)
        return sorted(
            p
            for p in self.text
            if p.parent == base and (suffix is None or p.name.endswith(suffix))
        )

    def subdirs(self, rel_dir: str) -> list[pathlib.Path]:
        """Immediate subdirectories the index has beneath one directory."""
        base = self.abs(rel_dir)
        return sorted(p for p in self.dirs if p.parent == base)

    def first_doc(self, path: pathlib.Path) -> dict:
        """The file's first document, GUARANTEED to be a mapping.

        `{}` when the file holds no document at all (empty, comment-only) — and
        `{}` when it holds a non-mapping first document, which the reader has
        already reported as a shape finding (see `_shape_findings`).

        A path OUTSIDE the scope is parsed here off the disk through `_parse`,
        which fails as it always has (`CannotRun`, exit 2) if the file is not there.
        A path IN scope that the index does not have is not fetched off the disk:
        there is nothing to judge (see `_uncommitted`).
        """
        self.touched.add(path)
        docs = self.docs.get(path)
        if docs is not None:
            return docs[0] if docs and isinstance(docs[0], dict) else {}
        if in_scope(self.rel(path)):
            raise _uncommitted(self.root, path)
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
        """Raw text for a path, from what the reader read of the index.

        A path the reader never walked is read here — outside the scope that is
        the only honest answer (a check quoting a file the gate is not responsible
        for), and a failure is `CannotRun` carrying the real `OSError`. INSIDE the
        scope it is cannot-run for the other reason: the index does not have the
        file, so there is nothing to judge and no disk fallback to disagree with CI
        (see `_uncommitted`). That keeps the three codes honest: a check that was
        supposed to read `terraform/…` and finds nothing there has not judged
        anything, so it must not report "the repo is wrong".
        """
        if path in self.text:
            return self.text[path]
        if in_scope(self.rel(path)):
            raise _uncommitted(self.root, path)
        return _read(self.root, path)


class Index(NamedTuple):
    """What the gate may look at: every tracked path, and the bytes of the in-scope ones.

    The ONE file source under `Snapshot`, and a value — so the two adapters that
    build one (`git_index`, and a dict in a test) cannot be told apart downstream.
    `tracked` is the whole index as `git ls-files -z` reports it, scope NOT applied:
    a check asking "is this path tracked" (16 about the frozen record, 1b about a
    cited ADR) is asking about `docs/`, which the gate never reads. `text` holds
    only the in-scope paths' bytes — a manifest, plus EXTRA_GLOBS — because a path
    outside the scope is not the gate's to judge and so is not its to read either.
    """

    tracked: frozenset[str]
    text: Mapping[str, str]


def git_index(root: pathlib.Path) -> Index:
    """Read what git is tracking at `root` — the index — into an `Index`.

    The production adapter. `git ls-files -z` is the file set and the disk is the
    bytes, so an EDIT to a tracked file is judged before it is committed while a
    new file is not judged until `git add` (see WHAT THIS GATE JUDGES). A tracked
    path the disk does not have is cannot-run here, at the read, with the real
    `OSError` — not a silent skip, because that checkout is incomplete and there is
    no verdict to give.
    """
    root = pathlib.Path(root).resolve()
    tracked = git_ls_files(root)
    return Index(
        tracked,
        {rel: _read(root, root / rel) for rel in sorted(tracked) if in_scope(rel)},
    )


def _uncommitted(root: pathlib.Path, path: pathlib.Path) -> CannotRun:
    """The cannot-run answer for a scoped path the index does not have.

    Not a finding: an uncommitted manifest is the case the gate declines to
    judge, so "the repo is wrong" would be a lie — but a check that was supposed
    to read this path has judged nothing either, which is exactly `CannotRun`.
    """
    return CannotRun(
        path.relative_to(root).as_posix(),
        "not tracked — the gate judges what git is tracking (the index), not the "
        "working tree (scripts/lintrepo.py, WHAT THIS GATE JUDGES). `git add` the file",
    )


def _read(root: pathlib.Path, path: pathlib.Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError as err:
        raise CannotRun(path.relative_to(root).as_posix(), err) from None


def _loads(rel: str, body: str) -> list:
    """Parse one file's text into documents; a YAML error is cannot-run naming the path."""
    try:
        return list(yaml.safe_load_all(body))
    except yaml.YAMLError as err:
        raise CannotRun(rel, err) from None


def _parse(root: pathlib.Path, path: pathlib.Path) -> list:
    """Read a path off the disk and parse it — for the out-of-scope reads only."""
    return _loads(path.relative_to(root).as_posix(), _read(root, path))


def _clean_git_env() -> dict[str, str]:
    # HERMETIC BY STRIPPING (`GIT_DIR` et al. dropped from the child env): checks
    # run under `git push` (lefthook's pre-push calls validate.sh and
    # ntfy-credentials-check), and git EXPORTS its repo variables to hooks — so
    # without the strip, `git -C <repo>` under a hook would answer for the
    # directory the HOOK was invoked from, not the `-C` target.
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def git_ls_files(root: pathlib.Path) -> frozenset[str]:
    """The git-tracked file set, repo-root-relative.

    An empty answer is NOT an error here: `git ls-files` in a tree with nothing
    staged answers nothing, and the checks decide what that means (check 16 calls
    a selector matching nothing a finding — "a tombstone that guards nothing
    asserts nothing"). A git that FAILS, on the other hand, is cannot-run — the
    reader was not able to look.

    `-z`, not plain `ls-files`: this set is now the LINT'S FILE SET (#330), not
    just check 16's input, so a path that gets mangled is a file no check ever sees
    — silently, in the direction that reads as a pass. git quotes and escapes any
    name with a space or a non-ASCII byte in its default output, and splitting that
    on whitespace invents two paths that do not exist (`apps/x/scratch copy.yaml`
    became `apps/x/scratch` and `copy.yaml`); `-z` is NUL-terminated and needs no
    quoting, so it cannot.

    The paths are decoded as UTF-8 with `surrogateescape`, so a byte sequence that
    is not valid UTF-8 survives the round trip instead of raising mid-read.
    """
    completed = subprocess.run(
        ["git", "-C", str(root), "ls-files", "-z"],
        capture_output=True,
        check=False,
        env=_clean_git_env(),
    )
    if completed.returncode != 0:
        detail = completed.stderr.decode("utf-8", "replace").strip()
        raise CannotRun(str(root), detail or f"git exited {completed.returncode}")
    return frozenset(
        rel
        for rel in completed.stdout.decode("utf-8", "surrogateescape").split("\0")
        if rel
    )


def git_show(root: pathlib.Path | str, rev_path: str) -> bytes:
    """Return the raw bytes of ``rev_path`` (e.g. ``HEAD:path``) under ``root``.

    Strips ``GIT_*`` hook overrides via :func:`_clean_git_env` and raises
    :class:`CannotRun` on non-zero exit.
    """
    completed = subprocess.run(
        ["git", "-C", str(root), "show", rev_path],
        capture_output=True,
        check=False,
        env=_clean_git_env(),
    )
    if completed.returncode != 0:
        detail = completed.stderr.decode("utf-8", "replace").strip()
        raise CannotRun(str(root), detail or f"git show {rev_path} exited {completed.returncode}")
    return completed.stdout


def tracked_yaml(root: pathlib.Path | str, roots: tuple[str, ...] = ()) -> list[str]:
    """Sorted tracked ``.yaml``/``.yml`` paths, optionally filtered to ``roots``.

    Backed by :func:`git_ls_files` so every git-index consumer filters YAML paths
    through the same seam and raises :class:`CannotRun` on non-checkouts.
    """
    tracked = git_ls_files(pathlib.Path(root))
    return [
        rel
        for rel in sorted(tracked)
        if rel.endswith((".yaml", ".yml")) and (not roots or rel.split("/", 1)[0] in roots)
    ]


def resourceset_inputs(doc: object) -> list[dict]:
    """The named mapping rows from a ResourceSet document's ``spec.inputs``.

    Returns an empty list unless ``doc`` is a mapping with a ``spec.inputs``
    list; entries without a string ``name`` are omitted so malformed rows never
    crash callers with a KeyError or TypeError.

    SILENT BY CONTRACT, because both callers' shape finding belongs to another
    check: a ResourceSet document is check 1b's (its ``SCHEMAS`` are the App
    Registry and the pivot), and ``checks.rows``/``checks.pivot_rows`` want "no
    rows" so that 1b is the one sentence about a ``spec`` nobody can read. The
    one document 1b does NOT cover — ``clusters/home/hardlink-substrate.yaml`` —
    is read by ``checks.substrate_rows`` instead, which names its own shape
    (a silent helper there would turn an unreadable row set into "this app has
    no substrate row"). The ``spec`` level is tested rather than defaulted with
    ``or {}``, which only falls back on a FALSY value: ``spec: 7`` used to reach
    ``.get`` on an int and raise out of the gate (#416).
    """
    if not isinstance(doc, dict):
        return []
    spec = doc.get("spec")
    raw = spec.get("inputs") if isinstance(spec, dict) else None
    if not isinstance(raw, list):
        return []
    return [
        row
        for row in raw
        if isinstance(row, dict) and isinstance(row.get("name"), str)
    ]


def snapshot(root: pathlib.Path | str) -> Snapshot:
    """Read what git is tracking at `root` — the index — into a Snapshot.

    A delegate to `from_index(git_index(root))`, and the production entry point.
    A test builds its own `Index` from a dict instead; there is no second path
    through this function (see the SEAM note at the top of this module).
    """
    root = pathlib.Path(root).resolve()
    return Snapshot.from_index(git_index(root), root=root)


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
