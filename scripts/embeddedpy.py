#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""The Python this repo ships INSIDE YAML — for `ruff`, and for the suites that exercise it.

WHY THIS EXISTS (#477). Programs live in `data:` keys of ConfigMaps —
`apps/qbittorrent-private/configmap.yaml` (`init_conf.py`, `announce.py`),
`apps/egress-canary/configmap.yaml` (`canary.py`) and
`infrastructure/database/cnpg-reaper/configmap.yaml` (`reaper.py`) — hundreds of lines of Python
no linter ever read: the pre-commit hook lints STAGED `*.py`, and these are YAML keys, so a typo
that ruff would refuse in `scripts/` could only be caught by the cluster. At the same time each of
the test suites that exercise them carried its own copy of the same four lines
(`yaml.safe_load(...)["data"]["key"]` then `exec(compile(...))`), so the extraction was written
three times and the linting zero times.

One implementation, two consumers:

    discover(root)      every embedded script in the tree, each with its source
    source(rel, key)    one key's source text
    module(rel, key)    that source exec'd into a fresh module object (what the suites use)
    --check             extract every one to a scratch tree and lint it with `ruff`

DISCOVERY IS THE INDEX, not a list of two paths — the same argument #475 made for `test_*.py`
discovery: a hand-kept list of ConfigMaps is a list that goes stale the first time somebody
mounts a script the same way, and the failure would be silent (the new script simply is never
linted). So the subject is `reporead.tracked_yaml` under `MANIFEST_ROOTS`, and a file only needs
to be readable YAML holding a `ConfigMap` whose `data` has a key ending in `.py`.

WHAT IS NOT HERE: any opinion about what those scripts DO (their suites own that), and the rule
set they are linted with — that is `ruff.toml` at the repo root, stated once for the hook, this
gate and the editor alike. `--check` passes it explicitly because the scratch tree is outside
the repository, where ruff's own upward config search would find nothing and fall back to its
version-coupled defaults (0.17.6's default set reports 140 findings on this tree; E4/E7/E9/F,
the repo's floor, reports none).

Usage:
  uv run --script scripts/embeddedpy.py --list
  uv run --script scripts/embeddedpy.py --check
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import functools
import os
import pathlib
import subprocess
import sys
import tempfile
import types

import yaml
import yamlio

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import reporead  # noqa: E402

REPO = pathlib.Path(__file__).resolve().parent.parent
CONFIG = REPO / "ruff.toml"
# A cheap prefilter before parsing, and it is SOUND rather than a guess: the thing being found is
# a `data` key whose name ends in `.py`, so a file that does not contain that substring anywhere
# cannot hold one. (A narrower marker like "python3" would be a heuristic, and a short script with
# no shebang would slip past it — the silent skip this module's zero-match guard exists to
# prevent.) The walk is over every tracked manifest, so the prefilter is worth having: it keeps
# the parse to the handful of files that could possibly match.
MARKER = ".py"


@dataclass(frozen=True)
class EmbeddedScript:
    """One `data` key ending in `.py`: where it lives, and what it says.

    `where` is the `<configmap>:data.<key>` form a finding quotes, because the file alone is not
    enough to find it — the key IS the location inside the file the cluster mounts.
    """

    rel: str
    key: str
    source: str

    @property
    def where(self) -> str:
        return f"{self.rel}:data.{self.key}"


def scripts_in(text: str, rel: str) -> list[EmbeddedScript]:
    """Every embedded Python script in one file's text, in document/key order.

    Only `kind: ConfigMap` documents are read: a `Secret`'s `stringData` may hold Python too,
    but it is ciphertext here (SOPS) or a credential (not a program), and widening the reader to
    cover it would mean this gate claiming to have linted something it could not read.
    """
    out: list[EmbeddedScript] = []
    if MARKER not in text:
        return out
    try:
        docs = list(yamlio.load_all(text))
    except yaml.YAMLError:
        # Unparseable YAML is the LINT's finding (and kubeconform's), not this gate's: claiming
        # "no embedded python here" about a file nobody could parse would be the silent skip this
        # module's zero-match guard exists to prevent, so the file is skipped while the run
        # continues — the lint stage reddens the same push either way.
        return out
    for doc in docs:
        if not isinstance(doc, dict) or doc.get("kind") != "ConfigMap":
            continue
        data = doc.get("data")
        if not isinstance(data, dict):
            continue
        for key, body in data.items():
            if isinstance(key, str) and key.endswith(".py") and isinstance(body, str):
                out.append(EmbeddedScript(rel=rel, key=key, source=body))
    return out


@functools.lru_cache(maxsize=8)
def _discover(root: str) -> tuple[EmbeddedScript, ...]:
    """The walk itself, cached per root: a suite loads its script once per test case."""
    base = pathlib.Path(root)
    found: list[EmbeddedScript] = []
    for rel in reporead.tracked_yaml(base, reporead.MANIFEST_ROOTS):
        try:
            text = (base / rel).read_text(encoding="utf-8")
        except OSError:
            continue
        found.extend(scripts_in(text, rel))
    return tuple(found)


def discover(root: pathlib.Path | str = REPO) -> tuple[EmbeddedScript, ...]:
    """Every embedded script in the tracked tree, in path order.

    Cached: the suites call `module()` once per case, and the walk reads every tracked manifest.
    A run is short-lived enough that a file gaining a script mid-run is not a case worth paying
    for on every call.
    """
    return _discover(str(pathlib.Path(root).resolve()))


def find(rel: str, key: str, root: pathlib.Path | str = REPO) -> EmbeddedScript:
    """One script by location — for a suite that names the script it exercises."""
    for script in discover(root):
        if script.rel == rel and script.key == key:
            return script
    raise LookupError(f"no embedded python at {rel}:data.{key} — is it tracked and still a ConfigMap key?")


def source(rel: str, key: str, root: pathlib.Path | str = REPO) -> str:
    """The script's source text, verbatim."""
    return find(rel, key, root).source


def module(name: str, rel: str, key: str, root: pathlib.Path | str = REPO) -> types.ModuleType:
    """The script exec'd into a fresh module object, with `__file__` naming its real location."""
    script = find(rel, key, root)
    mod = types.ModuleType(name)
    mod.__file__ = script.where
    exec(compile(script.source, script.where, "exec"), mod.__dict__)
    return mod


def extract(scripts: list[EmbeddedScript], out_dir: pathlib.Path | str) -> list[pathlib.Path]:
    """Write each script under `out_dir`, mirroring its repo path and keeping the key as a name.

    The mirror is what makes a lint message findable: `…/apps/egress-canary/configmap.yaml/
    canary.py` names the ConfigMap AND the key, so no mapping table has to be consulted.
    """
    out = pathlib.Path(out_dir)
    written: list[pathlib.Path] = []
    for script in scripts:
        path = out / script.rel / script.key
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(script.source, encoding="utf-8")
        written.append(path)
    return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="embeddedpy",
        description="List, extract or lint the Python that ships inside ConfigMaps.",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--list", action="store_true", help="print `<configmap>:data.<key>` per script")
    mode.add_argument(
        "--check",
        action="store_true",
        help=f"extract every embedded script to a scratch tree and `ruff check` it with {CONFIG.name}",
    )
    args = parser.parse_args(argv)

    scripts = discover()
    if args.list:
        for script in scripts:
            print(script.where)
        return 0

    if not scripts:
        # Same rule as the shell lint's zero-match guard: a selector that stopped matching must
        # not report green, or "we lint the embedded python" becomes a claim about nothing.
        print(":: no embedded python found — refine this discovery before trusting a green run", file=sys.stderr)
        return 2
    print(f":: embedded python: {len(scripts)} script(s) in {len({s.rel for s in scripts})} ConfigMap(s)")
    for script in scripts:
        print(f"::   {script.where}")
    # Flushed before ruff writes to the same descriptor: a header that arrives after the findings
    # it explains reads as if the findings came from the previous stage.
    sys.stdout.flush()
    with tempfile.TemporaryDirectory() as tmp:
        extract(scripts, tmp)
        completed = subprocess.run(
            ["ruff", "check", "--config", str(CONFIG), "--no-cache", tmp],
            check=False,
        )
    return completed.returncode


if __name__ == "__main__":
    raise SystemExit(main())
