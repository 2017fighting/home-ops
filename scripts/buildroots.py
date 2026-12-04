#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""Build-root discovery, plain-root kustomization synthesis, and rendering (#335).

THE SINGLE AUTHORITY for both questions a Flux build root asks in this repo:

  1. WHICH DIRECTORIES AND RESOURCESETS ARE BUILD ROOTS?
     - Kustomization roots: directories under `apps/`, `infrastructure/`, `clusters/` holding a
       `kustomization.yaml` whose `kind` is not `Component`.
     - Plain roots: app directories (`apps/<name>`) and immediate subdirs of `infrastructure/`
       plus `clusters/home` that hold no `kustomization.yaml` and directly contain YAML files.
       For gated listing/rendering (`--list`, `--render-all`), only tracked directories with at
       least one tracked `*.yaml` file are renderable, matching what CI sees (`reporead`).
     - ResourceSets (`--render-all`): tracked immediate `clusters/home/*.yaml` files carrying a
       `ResourceSet` document (`flux-operator build resourceset -f <file>`). Kustomize renders
       only the ResourceSet CR itself, never its `<< ... >>` Go template, so offline rendering
       turns template syntax/sprig errors and missing `spec.inputs` fields into local failures
       instead of first executing in-cluster. Parsed via YAML rather than regex so CRLF or
       quoting cannot cause a silent skip.

  2. HOW IS ONE ROOT RENDERED?
     - Kustomization root (`kustomization.yaml` present): `kustomize build <dir>`.
     - Plain root (no `kustomization.yaml`): synthesize a temporary `Kustomization` listing every
       direct `*.yaml` by absolute path and run `kustomize build --load-restrictor
       LoadRestrictionsNone`. Listing every `*.yaml` explicitly is STRICTER than Flux's
       `--autodetect` on purpose: a non-manifest `*.yaml` fails locally instead of being silently
       dropped in-cluster (`scripts/checks/roots.py`, check 10b).
     - `--render-all` attributes every failed kustomize/plain root and ResourceSet directly on
       stderr and exits 1 (omitting partial output files) rather than spilling sidecar files.

GATED VS LOCAL INTERACTION:
  - `--list` and `--render-all` read git's index via `reporead.git_ls_files` so `validate.sh`
    renders the exact same tracked tree CI validates.
  - Single-directory `<build-root-dir>` (`mise run render <dir>`) reads the directory on disk so a
    contributor can iterate on a new or untracked directory before `git add`.

NOT THE LINT'S (2026-12-05). This module read the index through `scripts/lintrepo.py` until the
reader moved to `scripts/reporead.py`: the render pass wants "which paths does git track", and
`lintrepo` answers a second question (the lint's scope) with a second vocabulary
(`CannotRun`). `classify_snapshot` accepts anything shaped like `SnapshotLike` below, so
`checks/roots.py` can still hand it the lint's snapshot without this module importing the lint.

Usage:
  scripts/buildroots.py --list [repo-root]
  scripts/buildroots.py --render-all <out-dir> [--jobs N] [--repo ROOT] [--require-resourcesets] [--flux-operator BIN]
  scripts/buildroots.py <build-root-dir>
"""

from __future__ import annotations

import argparse
from collections.abc import Collection
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import os
import pathlib
import subprocess
import sys
import tempfile
from typing import Protocol
from typing import TextIO

import yaml

SCRIPTS_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import reporead  # noqa: E402


class BuildRootsError(Exception):
    """Raised when build-root discovery or rendering cannot proceed."""

    def __init__(self, message: str, *, code: int = 1) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class RootInventory:
    """Classified build roots and ResourceSets for one repository state."""

    kustomization_roots: tuple[str, ...]
    plain_roots: tuple[tuple[str, bool], ...]
    renderable_plain_roots: tuple[str, ...]
    resourcesets: tuple[str, ...] = ()

    @property
    def renderable_roots(self) -> tuple[str, ...]:
        """All renderable kustomization/plain build roots in deterministic order."""
        return (*self.kustomization_roots, *self.renderable_plain_roots)


def _is_component_docs(docs: list[object]) -> bool:
    for doc in docs:
        if doc is None:
            continue
        return isinstance(doc, dict) and doc.get("kind") == "Component"
    return False


def _is_resourceset_docs(docs: list[object]) -> bool:
    return any(isinstance(doc, dict) and doc.get("kind") == "ResourceSet" for doc in docs)


def _is_clusters_home_yaml(rel: str) -> bool:
    parts = pathlib.PurePosixPath(rel).parts
    return (
        len(parts) == 3
        and parts[0] == "clusters"
        and parts[1] == "home"
        and parts[2].endswith(".yaml")
        and parts[2] != "kustomization.yaml"
    )


def _read_yaml_docs(root: pathlib.Path, rel: str) -> list[object]:
    path = root / rel
    try:
        return list(yaml.safe_load_all(path.read_text(encoding="utf-8")))
    except (OSError, yaml.YAMLError) as err:
        raise BuildRootsError(f"cannot read/parse {rel}: {err}", code=2) from err


def classify_roots(
    tracked: Collection[str],
    component_kustomizations: Collection[str],
    resourcesets: Collection[str] = (),
) -> RootInventory:
    """Classify kustomization roots, plain roots, and ResourceSets from tracked paths."""
    component_set = set(component_kustomizations)
    rset_set = set(resourcesets)
    kustomization_dirs: list[str] = []
    app_names: set[str] = set()
    infra_dirs: set[str] = set()
    has_clusters_home = False
    direct_files: dict[str, set[str]] = {}
    direct_yaml_files: dict[str, set[str]] = {}
    matched_resourcesets: list[str] = []

    for rel in sorted(tracked):
        if rel in rset_set and _is_clusters_home_yaml(rel):
            matched_resourcesets.append(rel)
        parts = pathlib.PurePosixPath(rel).parts
        if len(parts) < 2 or parts[0] not in reporead.MANIFEST_ROOTS:
            continue
        parent = "/".join(parts[:-1])
        direct_files.setdefault(parent, set()).add(parts[-1])
        if parts[-1].endswith(".yaml"):
            direct_yaml_files.setdefault(parent, set()).add(parts[-1])

        if parts[0] == "apps" and len(parts) >= 3:
            app_names.add(parts[1])
        elif parts[0] == "infrastructure" and len(parts) >= 3:
            infra_dirs.add(f"infrastructure/{parts[1]}")
        elif parts[0] == "clusters" and parts[1] == "home" and len(parts) >= 3:
            has_clusters_home = True

        if parts[-1] == "kustomization.yaml" and rel not in component_set:
            kustomization_dirs.append(parent)

    plain_entries: list[tuple[str, bool]] = [(f"apps/{name}", True) for name in sorted(app_names)]
    non_app_candidates: list[str] = sorted(infra_dirs)
    if has_clusters_home:
        non_app_candidates.append("clusters/home")
    for rel_dir in non_app_candidates:
        if "kustomization.yaml" in direct_files.get(rel_dir, ()):
            continue
        if any(name.endswith((".yaml", ".yml")) for name in direct_files.get(rel_dir, ())):
            plain_entries.append((rel_dir, False))

    renderable_plain = tuple(
        rel_dir
        for rel_dir, _ in plain_entries
        if "kustomization.yaml" not in direct_files.get(rel_dir, ()) and direct_yaml_files.get(rel_dir)
    )
    return RootInventory(
        kustomization_roots=tuple(sorted(kustomization_dirs)),
        plain_roots=tuple(plain_entries),
        renderable_plain_roots=renderable_plain,
        resourcesets=tuple(matched_resourcesets),
    )


class SnapshotLike(Protocol):
    """What `classify_snapshot` needs: the tracked paths and the parsed documents beside them.

    Three members, because that is the whole of what the classification reads — a file set and
    two lookups over it. `lintrepo.Snapshot` satisfies it structurally, which is the point: the
    lint's checks are the caller (`checks/roots.py`), and this module states its need instead of
    importing the gate that imports it.
    """

    tracked: frozenset[str]
    docs: Mapping[pathlib.Path, list]

    def rel(self, path: pathlib.Path) -> str: ...


def classify_snapshot(snap: "SnapshotLike") -> RootInventory:
    """Classify build roots and ResourceSets from an already-loaded repository snapshot.

    `SnapshotLike` is a structural type rather than `lintrepo.Snapshot` on purpose (see this
    module's header): the lint's checks are the production caller, and importing the lint to
    annotate a parameter would make the renderer depend on the gate that imports it.
    """
    component_kustomizations = {
        snap.rel(path)
        for path in snap.docs
        if path.name == "kustomization.yaml" and _is_component_docs(snap.docs[path])
    }
    resourcesets = {
        snap.rel(path)
        for path in snap.docs
        if _is_clusters_home_yaml(snap.rel(path)) and _is_resourceset_docs(snap.docs[path])
    }
    return classify_roots(snap.tracked, component_kustomizations, resourcesets=resourcesets)


def discover_tracked(repo_root: pathlib.Path) -> RootInventory:
    """Discover tracked build roots and ResourceSets from git's index at `repo_root`."""
    root = repo_root.resolve()
    if not root.is_dir():
        raise BuildRootsError(f"no such directory: {repo_root}", code=2)
    try:
        tracked = reporead.git_ls_files(root)
    except reporead.RepoReadError as err:
        raise BuildRootsError(str(err), code=2) from err

    manifest_prefixes = tuple(f"{r}/" for r in reporead.MANIFEST_ROOTS)
    component_kustomizations: set[str] = set()
    resourcesets: set[str] = set()
    for rel in sorted(tracked):
        if _is_clusters_home_yaml(rel):
            if _is_resourceset_docs(_read_yaml_docs(root, rel)):
                resourcesets.add(rel)
            continue
        if not rel.startswith(manifest_prefixes):
            continue
        if pathlib.PurePosixPath(rel).name != "kustomization.yaml":
            continue
        if _is_component_docs(_read_yaml_docs(root, rel)):
            component_kustomizations.add(rel)

    return classify_roots(tracked, component_kustomizations, resourcesets=resourcesets)


def _plain_kustomization_yaml(files: list[pathlib.Path]) -> str:
    lines = [
        "apiVersion: kustomize.config.k8s.io/v1beta1",
        "kind: Kustomization",
        "resources:",
    ]
    lines.extend(f"  - {path}" for path in files)
    return "\n".join(lines) + "\n"


def _run_renderer(cmd: list[str], *, missing_msg: str) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError as err:
        raise BuildRootsError(missing_msg, code=2) from err
    return proc.returncode, proc.stdout, proc.stderr


def render_dir(directory: pathlib.Path | str) -> tuple[int, str, str]:
    """Render one kustomization root or plain root, returning `(returncode, stdout, stderr)`."""
    raw = str(directory)
    path = pathlib.Path(raw)
    if not path.is_dir():
        raise BuildRootsError(f"no such directory: {raw}", code=1)

    if (path / "kustomization.yaml").is_file():
        return _run_renderer(
            ["kustomize", "build", str(path)],
            missing_msg="kustomize not found in PATH",
        )

    abs_dir = path.resolve()
    files = sorted(
        entry for entry in abs_dir.iterdir() if entry.is_file() and entry.suffix == ".yaml"
    )
    if not files:
        label = raw.rstrip("/") or "/"
        raise BuildRootsError(
            f"{label} has no kustomization.yaml and no *.yaml — not a build root",
            code=1,
        )

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = pathlib.Path(tmp)
        (tmp_path / "kustomization.yaml").write_text(
            _plain_kustomization_yaml(files),
            encoding="utf-8",
        )
        return _run_renderer(
            ["kustomize", "build", "--load-restrictor", "LoadRestrictionsNone", tmp],
            missing_msg="kustomize not found in PATH",
        )


def render_resourceset(
    path: pathlib.Path | str,
    *,
    flux_operator: str | None = None,
) -> tuple[int, str, str]:
    """Render one ResourceSet manifest offline via `flux-operator build resourceset`."""
    flux_bin = flux_operator or os.environ.get("FLUX_OPERATOR") or "flux-operator"
    return _run_renderer(
        [flux_bin, "build", "resourceset", "-f", str(path)],
        missing_msg=f"{flux_bin} not found (set FLUX_OPERATOR=<path>); mise install provides it",
    )


def _write_failure(err: TextIO, header: str, stderr: str) -> None:
    print(header, file=err)
    for line in stderr.splitlines():
        print(f"    {line}", file=err)


def render_all(
    repo_root: pathlib.Path,
    out_dir: pathlib.Path,
    *,
    jobs: int,
    require_resourcesets: bool = False,
    flux_operator: str | None = None,
    err_stream: TextIO | None = None,
) -> int:
    """Discover tracked build roots and ResourceSets and render them to `out_dir`.

    Successful renders land as `NNN__<root-path>.yaml` (kustomization/plain roots) and
    `NNN__rset__<name>.yaml` (ResourceSets). Any failing root omits partial output, prints
    its attributed error to `err_stream` (default stderr), and makes this function return `1`.
    """
    err = sys.stderr if err_stream is None else err_stream
    root = repo_root.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    inv = discover_tracked(root)
    roots = inv.renderable_roots
    rsets = inv.resourcesets
    workers = max(1, jobs)
    print(f":: rendering {len(roots)} build roots on {workers} workers", flush=True)

    def _run_root(item: tuple[int, str]) -> tuple[str, str] | None:
        idx, rel = item
        out_path = out_dir / f"{idx:03d}__{rel.replace('/', '__')}.yaml"
        rc, stdout, stderr = render_dir(root / rel)
        if rc == 0:
            out_path.write_text(stdout, encoding="utf-8")
            return None
        out_path.unlink(missing_ok=True)
        return (f":: {rel} — kustomize build FAILED", stderr)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        failures = [res for res in pool.map(_run_root, enumerate(roots)) if res is not None]

    # Sequential ResourceSet pass: a small handful of files (~40ms total) continuing monotonic
    # numbering right after the kustomize renders so kubeconform sorts everything deterministically.
    if rsets or require_resourcesets:
        print(f":: ResourceSet render: {len(rsets)} file(s)", flush=True)
    if require_resourcesets and not rsets:
        failures.append((":: no ResourceSets matched in clusters/home", ""))

    idx = len(roots)
    for rset in rsets:
        name = pathlib.PurePosixPath(rset).stem
        out_path = out_dir / f"{idx:03d}__rset__{name}.yaml"
        idx += 1
        rc, stdout, stderr = render_resourceset(root / rset, flux_operator=flux_operator)
        if rc == 0:
            out_path.write_text(stdout, encoding="utf-8")
        else:
            out_path.unlink(missing_ok=True)
            failures.append((f":: {rset} — ResourceSet render FAILED", stderr))

    for header, stderr in failures:
        _write_failure(err, header, stderr)
    return 1 if failures else 0


def _default_jobs() -> int:
    return max(1, os.cpu_count() or 4)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="render-root",
        description="Discover and render Flux build roots (kustomization, plain, or ResourceSet).",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--list",
        action="store_true",
        help="List tracked renderable build roots (stdout, one per line)",
    )
    mode.add_argument(
        "--render-all",
        metavar="OUT_DIR",
        help="Render every tracked build root (and tracked ResourceSets) into OUT_DIR",
    )
    parser.add_argument(
        "--jobs",
        type=int,
        default=_default_jobs(),
        help="Worker count for --render-all",
    )
    parser.add_argument(
        "--repo",
        default=".",
        help="Repository root for --render-all (default: current directory)",
    )
    parser.add_argument(
        "--require-resourcesets",
        action="store_true",
        help="Fail --render-all if zero ResourceSet files exist under clusters/home",
    )
    parser.add_argument(
        "--flux-operator",
        default=None,
        help="flux-operator binary for ResourceSet rendering (default: FLUX_OPERATOR env or flux-operator)",
    )
    parser.add_argument(
        "target",
        nargs="?",
        help="Repo root (with --list) or single build-root directory to render",
    )
    args = parser.parse_args(argv)

    try:
        if args.list:
            repo = pathlib.Path(args.target or args.repo)
            for rel in discover_tracked(repo).renderable_roots:
                print(rel)
            return 0
        if args.render_all is not None:
            return render_all(
                pathlib.Path(args.repo),
                pathlib.Path(args.render_all),
                jobs=args.jobs,
                require_resourcesets=args.require_resourcesets,
                flux_operator=args.flux_operator,
            )
        if not args.target:
            print(
                "render-root: usage: bash scripts/render-root.sh [--list [root] | --render-all <out> | <build-root-dir>]",
                file=sys.stderr,
            )
            return 2
        rc, stdout, stderr = render_dir(args.target)
        if rc != 0:
            if stderr:
                sys.stderr.write(stderr)
            return rc
        sys.stdout.write(stdout)
        return 0
    except BuildRootsError as err:
        print(f"render-root: {err}", file=sys.stderr)
        return err.code


if __name__ == "__main__":
    raise SystemExit(main())
