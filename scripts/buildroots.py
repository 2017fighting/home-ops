#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""Build-root discovery, plain-root kustomization synthesis, and rendering (#335).

THE SINGLE AUTHORITY for both questions a Flux build root asks in this repo:

  1. WHICH DIRECTORIES ARE BUILD ROOTS?
     - Kustomization roots: directories under `apps/`, `infrastructure/`, `clusters/` holding a
       `kustomization.yaml` whose `kind` is not `Component`.
     - Plain roots: app directories (`apps/<name>`) and immediate subdirs of `infrastructure/`
       plus `clusters/home` that hold no `kustomization.yaml` and directly contain YAML files.
       For gated listing/rendering (`--list`, `--render-all`), only tracked directories with at
       least one tracked `*.yaml` file are renderable, matching what CI sees (`lintrepo`).

  2. HOW IS ONE ROOT RENDERED?
     - Kustomization root (`kustomization.yaml` present): `kustomize build <dir>`.
     - Plain root (no `kustomization.yaml`): synthesize a temporary `Kustomization` listing every
       direct `*.yaml` by absolute path and run `kustomize build --load-restrictor
       LoadRestrictionsNone`. Listing every `*.yaml` explicitly is STRICTER than Flux's
       `--autodetect` on purpose: a non-manifest `*.yaml` fails locally instead of being silently
       dropped in-cluster (`scripts/checks/roots.py`, check 10b).

GATED VS LOCAL INTERACTION:
  - `--list` and `--render-all` read git's index via `lintrepo.git_ls_files` so `validate.sh`
    renders the exact same tracked tree CI validates.
  - Single-directory `<build-root-dir>` (`mise run render <dir>`) reads the directory on disk so a
    contributor can iterate on a new or untracked directory before `git add`.

Usage:
  scripts/buildroots.py --list [repo-root]
  scripts/buildroots.py --render-all <out-dir> [--jobs N] [--repo ROOT]
  scripts/buildroots.py <build-root-dir>
"""

from __future__ import annotations

import argparse
from collections.abc import Collection
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import os
import pathlib
import subprocess
import sys
import tempfile

import yaml

SCRIPTS_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import lintrepo  # noqa: E402


class BuildRootsError(Exception):
    """Raised when build-root discovery or rendering cannot proceed."""

    def __init__(self, message: str, *, code: int = 1) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class RootInventory:
    """Classified build roots for one repository state."""

    kustomization_roots: tuple[str, ...]
    plain_roots: tuple[tuple[str, bool], ...]
    renderable_plain_roots: tuple[str, ...]

    @property
    def renderable_roots(self) -> tuple[str, ...]:
        """All renderable build roots in deterministic order."""
        return (*self.kustomization_roots, *self.renderable_plain_roots)


def _is_component_docs(docs: list[object]) -> bool:
    for doc in docs:
        if doc is None:
            continue
        return isinstance(doc, dict) and doc.get("kind") == "Component"
    return False


def classify_roots(
    tracked: Collection[str],
    component_kustomizations: Collection[str],
) -> RootInventory:
    """Classify kustomization roots and plain roots from tracked paths."""
    component_set = set(component_kustomizations)
    kustomization_dirs: list[str] = []
    app_names: set[str] = set()
    infra_dirs: set[str] = set()
    has_clusters_home = False
    direct_files: dict[str, set[str]] = {}
    direct_yaml_files: dict[str, set[str]] = {}

    for rel in sorted(tracked):
        parts = pathlib.PurePosixPath(rel).parts
        if len(parts) < 2 or parts[0] not in lintrepo.MANIFEST_ROOTS:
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
    )


def classify_snapshot(snap: lintrepo.Snapshot) -> RootInventory:
    """Classify build roots from an already-loaded `lintrepo.Snapshot`."""
    component_kustomizations = {
        snap.rel(path)
        for path in snap.docs
        if path.name == "kustomization.yaml" and _is_component_docs(snap.docs[path])
    }
    return classify_roots(snap.tracked, component_kustomizations)


def discover_tracked(repo_root: pathlib.Path) -> RootInventory:
    """Discover build roots from git's index at `repo_root`, reading only `kustomization.yaml`s."""
    root = repo_root.resolve()
    if not root.is_dir():
        raise BuildRootsError(f"no such directory: {repo_root}", code=2)
    try:
        tracked = lintrepo.git_ls_files(root)
    except lintrepo.CannotRun as err:
        raise BuildRootsError(str(err), code=2) from err

    component_kustomizations: set[str] = set()
    for rel in sorted(tracked):
        if not rel.startswith(tuple(f"{r}/" for r in lintrepo.MANIFEST_ROOTS)):
            continue
        if pathlib.PurePosixPath(rel).name != "kustomization.yaml":
            continue
        path = root / rel
        try:
            docs = list(yaml.safe_load_all(path.read_text(encoding="utf-8")))
        except (OSError, yaml.YAMLError) as err:
            raise BuildRootsError(f"cannot read/parse {rel}: {err}", code=2) from err
        if _is_component_docs(docs):
            component_kustomizations.add(rel)

    return classify_roots(tracked, component_kustomizations)


def _plain_kustomization_yaml(files: list[pathlib.Path]) -> str:
    lines = [
        "apiVersion: kustomize.config.k8s.io/v1beta1",
        "kind: Kustomization",
        "resources:",
    ]
    lines.extend(f"  - {path}" for path in files)
    return "\n".join(lines) + "\n"


def render_dir(directory: pathlib.Path | str) -> tuple[int, str, str]:
    """Render one kustomization root or plain root, returning `(returncode, stdout, stderr)`."""
    raw = str(directory)
    path = pathlib.Path(raw)
    if not path.is_dir():
        raise BuildRootsError(f"no such directory: {raw}", code=1)

    if (path / "kustomization.yaml").is_file():
        try:
            proc = subprocess.run(
                ["kustomize", "build", str(path)],
                capture_output=True,
                text=True,
                check=False,
            )
        except FileNotFoundError as err:
            raise BuildRootsError("kustomize not found in PATH", code=2) from err
        return proc.returncode, proc.stdout, proc.stderr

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
        try:
            proc = subprocess.run(
                ["kustomize", "build", "--load-restrictor", "LoadRestrictionsNone", tmp],
                capture_output=True,
                text=True,
                check=False,
            )
        except FileNotFoundError as err:
            raise BuildRootsError("kustomize not found in PATH", code=2) from err
        return proc.returncode, proc.stdout, proc.stderr


def render_all(
    repo_root: pathlib.Path,
    out_dir: pathlib.Path,
    *,
    jobs: int,
) -> int:
    """Discover tracked build roots under `repo_root` and render them in parallel to `out_dir`.

    Successful renders land as `NNN__<root-path>.yaml`; failures drop partial stdout and write
    captured stderr to `NNN__<root-path>.yaml.buildfail` so callers (such as `scripts/validate.sh`)
    can attribute every root failure before exiting.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    roots = discover_tracked(repo_root).renderable_roots
    workers = max(1, jobs)
    print(f":: rendering {len(roots)} build roots on {workers} workers", flush=True)

    def _run_one(item: tuple[int, str]) -> None:
        idx, rel = item
        stem = f"{idx:03d}__{rel.replace('/', '__')}.yaml"
        out_path = out_dir / stem
        rc, stdout, stderr = render_dir(repo_root / rel)
        if rc == 0:
            out_path.write_text(stdout, encoding="utf-8")
        else:
            out_path.unlink(missing_ok=True)
            (out_dir / f"{stem}.buildfail").write_text(stderr, encoding="utf-8")

    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(_run_one, enumerate(roots)))
    return len(roots)


def _default_jobs() -> int:
    return max(1, os.cpu_count() or 4)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="render-root",
        description="Discover and render Flux build roots (kustomization or plain).",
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
        help="Render every tracked build root in parallel into OUT_DIR",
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
            render_all(pathlib.Path(args.repo), pathlib.Path(args.render_all), jobs=args.jobs)
            return 0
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
