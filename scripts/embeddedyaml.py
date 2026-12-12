"""The YAML this repo ships INSIDE YAML — parsed as YAML, so a formatter's edit cannot break it unseen.

WHY THIS EXISTS (2026-12-12). A ConfigMap's `data` carries whole configuration files as strings:
authelia's `configuration.yml` (31 KB of access-control policy), vector's `agent.yaml` and
`aggregator.yaml`, cert-manager's and gpu-operator's Helm values, dynacat's config. To the
formatter those are opaque scalars; to the cluster they are the application's whole
configuration. `oxfmt` re-indents the lines of a block scalar when it reflows the document
around it — on 2026-12-12 it moved six comment lines inside `apps/authelia/configmap.yaml`'s
embedded policy by two columns, the OUTER document stayed perfectly valid, `oxfmt --check`
reported the file clean, and the embedded one stopped parsing. It was caught only because
`gatemodel` happens to read that one key; a ConfigMap nothing else reads would have reached
the cluster and failed at pod start.

So the embedded document is parsed on its own, here, with the same loader the rest of the tree
gets (`yamlio`):

    discover(root)        every embedded YAML document in the tracked tree, with its text
    documents_in(text)    the ones in one file's text
    problems(doc)         why one of them does not parse (parseability is the whole contract)
    --check               parse every one; any failure is a finding (exit 1)
    --list                `<configmap>:data.<key>` per document

DISCOVERY IS THE KEY NAME, never the value. A `data` key ending in `.yml`/`.yaml` IS a YAML
document by the repo's own convention — the eight that exist are all named that way. Guessing
from content would sweep in `infrastructure/dns`'s `Corefile` (a CoreDNS DSL, not YAML) and
report a correct file broken; the suffix is the same sound prefilter `embeddedpy.py` uses for
`.py`, and it keeps this gate's zero-match guard meaningful.

WHAT IS NOT HERE: an opinion about what the embedded configuration SAYs (the consumer's own
checks own that — `gatemodel` for authelia's policy table), and the outer document's validity
(the lint and kubeconform). A file that does not parse at all is skipped here for the same
reason `embeddedpy.py` skips it: a traceback out of this stage would read as a gate bug.

Usage:
  uv run scripts/embeddedyaml.py --list
  uv run scripts/embeddedyaml.py --check            # the tracked tree
  uv run scripts/embeddedyaml.py --check -- <files> # just these (the pre-commit row)
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import functools
import os
import pathlib
import sys
import typing

import yaml
import yamlio

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import reporead  # noqa: E402

REPO = pathlib.Path(__file__).resolve().parent.parent
SUFFIXES = (".yaml", ".yml")


@dataclass(frozen=True)
class EmbeddedYaml:
    """One `data` key named like a YAML file: where it lives, and what it says."""

    rel: str
    key: str
    source: str

    @property
    def where(self) -> str:
        return f"{self.rel}:data.{self.key}"


def documents_in(text: str, rel: str) -> list[EmbeddedYaml]:
    """Every embedded YAML document in one file's text, in document/key order.

    Only `kind: ConfigMap` is read: a Secret's `stringData` is ciphertext here (SOPS), and this
    gate refuses to claim it parsed something it could not read.
    """
    out: list[EmbeddedYaml] = []
    if not any(text.endswith(s) or s in text for s in SUFFIXES):
        return out
    try:
        docs = list(yamlio.load_all(text))
    except yaml.YAMLError:
        return out  # the outer file's parse failure is the lint's finding, not this gate's
    for doc in docs:
        if not isinstance(doc, dict) or doc.get("kind") != "ConfigMap":
            continue
        data = doc.get("data")
        if not isinstance(data, dict):
            continue
        for key, body in data.items():
            if isinstance(key, str) and key.endswith(SUFFIXES) and isinstance(body, str):
                out.append(EmbeddedYaml(rel=rel, key=key, source=body))
    return out


def problems(doc: EmbeddedYaml) -> tuple[str, ...]:
    """Why this embedded document is not usable, as messages a finding can carry verbatim."""
    try:
        list(yamlio.load_all(doc.source))  # the call IS the check: it raises or the document parses
    except yaml.YAMLError as err:
        mark = getattr(err, "problem_mark", None)
        at = f"line {mark.line + 1}, column {mark.column + 1}" if mark is not None else "an unknown line"
        return (
            f"{doc.where}: the embedded YAML does not parse ({err.__class__.__name__} at {at} of the "
            f"EMBEDDED document): {_one_line(err)} — the outer file is valid and the formatter "
            f"reports it clean, so nothing else in the pass would have said so",
        )
    # Only PARSEABILITY is judged. Not "is a mapping": dynacat's `discovered.yml` is a list of
    # pages by its own format (its sidecar reads and rewrites that shape, and an empty page is
    # `[]`), so a type assertion here would report a correct file broken. What the document
    # SHOULD contain is its consumer's question — `gatemodel` for authelia's policy table.
    return ()


def _one_line(err: BaseException) -> str:
    return " ".join(str(err).split())[:200]


@functools.lru_cache(maxsize=8)
def _discover(root: str) -> tuple[EmbeddedYaml, ...]:
    base = pathlib.Path(root)
    found: list[EmbeddedYaml] = []
    for rel in reporead.tracked_yaml(base, reporead.MANIFEST_ROOTS):
        try:
            text = (base / rel).read_text(encoding="utf-8")
        except OSError:
            continue
        found.extend(documents_in(text, rel))
    return tuple(found)


def discover(root: pathlib.Path | str = REPO) -> tuple[EmbeddedYaml, ...]:
    """Every embedded YAML document in the tracked tree, in path order (cached per root)."""
    return _discover(str(pathlib.Path(root).resolve()))


def check(docs: list[EmbeddedYaml], *, out: typing.TextIO | None = None) -> int:
    """Parse each document; print every problem; exit 1 if any, 2 if there was nothing to read.

    `out` defaults to the CURRENT `sys.stdout`, resolved at call time: a default of `sys.stdout`
    would bind the real stream at import, and a test that swaps the stream (or a caller that
    redirects it) would see its output go elsewhere.
    """
    out = sys.stdout if out is None else out
    if not docs:
        print(":: no embedded YAML found — refine this discovery before trusting a green run", file=sys.stderr)
        return 2
    print(f":: embedded yaml: {len(docs)} document(s) in {len({d.rel for d in docs})} ConfigMap(s)", file=out)
    for doc in docs:
        print(f"::   {doc.where}", file=out)
    sys.stdout.flush()
    failed = False
    for doc in docs:
        for problem in problems(doc):
            print(problem, file=sys.stderr)
            failed = True
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="embeddedyaml",
        description="List, or parse, the YAML that ships inside ConfigMaps.",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--list", action="store_true", help="print `<configmap>:data.<key>` per document")
    mode.add_argument("--check", action="store_true", help="parse every embedded YAML document; any failure is exit 1")
    parser.add_argument(
        "files",
        nargs="*",
        help="restrict --check/--list to these paths (relative to the repo); default is every tracked manifest",
    )
    args = parser.parse_args(argv)

    if args.files:
        docs: list[EmbeddedYaml] = []
        for rel in args.files:
            rel = os.path.relpath(rel, REPO) if pathlib.Path(rel).is_absolute() else rel
            if not rel.endswith(SUFFIXES) or ".sops." in rel:
                continue  # not a manifest, or ciphertext: nothing embedded is readable here
            try:
                text = (REPO / rel).read_text(encoding="utf-8")
            except OSError:
                continue
            docs.extend(documents_in(text, rel))
    else:
        # REPO is read HERE rather than through discover()'s default, which bound the real path
        # at import time — a test that repoints this module at a temporary checkout must be able
        # to run the CLI against it.
        docs = list(discover(REPO))

    if args.list:
        for doc in docs:
            print(doc.where)
        return 0 if docs else (2 if not args.files else 0)
    if args.files and not docs:
        # An explicit file list is a scope, not a discovery: "none of THESE files carries an
        # embedded document" is an answer, so the pre-commit row stays green on a commit that
        # touched an ordinary ConfigMap. The zero-match guard keeps its teeth where a selector
        # could silently stop matching — the walk over the whole tree.
        return 0
    return check(docs)


if __name__ == "__main__":
    raise SystemExit(main())
