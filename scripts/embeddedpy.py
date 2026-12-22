"""Generate the Python that ships inside ConfigMaps from its same-directory `.py` source.

CONVENTION (the one rule this module enforces, in both directions):

    a `ConfigMap`'s `data.<name>.py` block is generated from `<same directory>/<name>`
    (key basename, sibling of the manifest), and the block sits under a marker line:

        # generated from <source> by scripts/embeddedpy.py --write — do not edit this block

The program source is `apps/qbittorrent/announce.py`; the manifest at
`apps/qbittorrent/configmap.yaml` carries the rendered block the pod mounts. Editing
the YAML block by hand breaks the drift check, and `--write` overwrites it from the
source. Linting is plain `ruff check .` now — the programs are real `.py` files.

BIDIRECTIONAL CHECK: every ConfigMap `data.<x>.py` must have its sibling `x.py`, and
every tracked `.py` under `apps/` or `infrastructure/` must be claimed by a ConfigMap
key in its own directory. An orphan is reported, not ignored, so a source file that
stops being mounted shows up as a finding rather than sitting dead in the tree.

WHAT THIS MODULE DOES NOT DECIDE: what any program does (its own suite in
`scripts/tests/test_*.py` owns that). `--write` rewrites only the marker + block
region; every other byte of the ConfigMap (header prose, env keys, comments) is kept,
and the rendered indentation is fixed (4 spaces, blank lines empty) so `oxfmt --check`
stays idempotent after a write.

Usage:
  uv run scripts/embeddedpy.py            # drift check (Outcome contract: 0 / 1 / 2)
  uv run scripts/embeddedpy.py --write    # rewrite every block from its .py source
  uv run scripts/embeddedpy.py --list     # `<configmap>:data.<key> <- <source>` per block

The exit contract is `scripts/outcome.py`'s: 0 one clean line on stdout, 1 findings
on stderr, 2 could not look (an empty discovery is exit 2, never a green run).
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import pathlib
import re
import sys

import yaml

from outcome import CouldNotLook, Outcome, emit, run_cli

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import reporead  # noqa: E402

PROGRAM = "embeddedpy"
REPO = pathlib.Path(__file__).resolve().parent.parent

# The repository roots whose tracked `.py` files are subject to the bidirectional
# check. `apps/` and `infrastructure/` are the manifest trees an app's source lives in;
# `scripts/` is repo tooling and is not a ConfigMap program tree.
SOURCE_ROOTS = ("apps", "infrastructure")

# The block is indented 4 spaces under a `data:` key (2 spaces), and blank lines stay
# empty rather than four trailing spaces — `.yamllint` and `oxfmt` both refuse the latter.
INDENT = "    "

MARKER = "# generated from {source} by scripts/embeddedpy.py --write — do not edit this block"
MARKER_RE = re.compile(r"^\s*# generated from .+ by scripts/embeddedpy\.py --write — do not edit this block\s*$")


@dataclass(frozen=True)
class Program:
    """One generated block: its ConfigMap, the data key, and the sibling `.py` source."""

    configmap: str  # repo-relative manifest path
    key: str  # the data key, e.g. `announce.py`
    source: str  # repo-relative source path, same directory as the manifest

    @property
    def where(self) -> str:
        return f"{self.configmap}:data.{self.key}"


@dataclass(frozen=True)
class Block:
    """A located literal block scalar in a ConfigMap's text, with its line span.

    `start` is the 0-based line of the `key: |` line, `end` the line index just past the
    scalar's content (PyYAML's `end_mark.line`), and `style` the scalar style (`|` for
    the block this module generates). `marker_at` is `start - 1` when the line above
    the key is already a generated marker line.
    """

    program: Program
    style: str | None
    start: int
    end: int
    indent: str
    marker_at: int | None


def _tracked_manifests(root: pathlib.Path) -> list[str]:
    try:
        return reporead.tracked_yaml(root, reporead.MANIFEST_ROOTS)
    except reporead.RepoReadError as err:
        raise CouldNotLook(str(err)) from err


def _scalar(node: yaml.Node, key: str) -> str | None:
    if not isinstance(node, yaml.MappingNode):
        return None
    for k, v in node.value:
        if isinstance(k, yaml.ScalarNode) and k.value == key and isinstance(v, yaml.ScalarNode):
            return v.value
    return None


def blocks_in(text: str, rel: str) -> list[Block]:
    """Every `*.py` data key on a ConfigMap document in `text`, in document/key order.

    Only `kind: ConfigMap` documents are read: a Secret's `stringData` may hold Python
    too, but it is ciphertext here (SOPS) or a credential, and it is not mounted as a
    ConfigMap program. A file that does not parse is SKIPPED, not fatal — the lint and
    kubeconform report broken YAML; a traceback out of a tree gate would read as a bug
    in the gate. The cheap `.py` substring prefilter is sound: the thing being found is
    a key whose name ends in `.py`.
    """
    if ".py" not in text:
        return []
    try:
        docs = list(yaml.compose_all(text))
    except yaml.YAMLError:
        return []

    out: list[Block] = []
    lines = text.splitlines()
    for doc in docs:
        if not isinstance(doc, yaml.MappingNode) or _scalar(doc, "kind") != "ConfigMap":
            continue
        data = None
        for k, v in doc.value:
            if isinstance(k, yaml.ScalarNode) and k.value == "data" and isinstance(v, yaml.MappingNode):
                data = v
                break
        if data is None:
            continue
        base = rel.rsplit("/", 1)[0] if "/" in rel else ""
        for key_node, value_node in data.value:
            if not (isinstance(key_node, yaml.ScalarNode) and key_node.value.endswith(".py")):
                continue
            if not isinstance(value_node, yaml.ScalarNode):
                continue
            key = key_node.value
            source = f"{base}/{key}" if base else key
            program = Program(configmap=rel, key=key, source=source)
            start = value_node.start_mark.line
            end = value_node.end_mark.line
            key_line = lines[start] if start < len(lines) else ""
            indent = key_line[: len(key_line) - len(key_line.lstrip())] or "  "
            marker_at = None
            if start > 0 and start - 1 < len(lines) and MARKER_RE.match(lines[start - 1]):
                marker_at = start - 1
            out.append(
                Block(
                    program=program,
                    style=value_node.style,
                    start=start,
                    end=end,
                    indent=indent,
                    marker_at=marker_at,
                )
            )
    return out


def discover(root: pathlib.Path | str = REPO) -> tuple[Block, ...]:
    """Locate every generated block in the tracked manifests under `root`."""
    base = pathlib.Path(root).resolve()
    found: list[Block] = []
    for rel in _tracked_manifests(base):
        try:
            text = (base / rel).read_text(encoding="utf-8")
        except OSError as err:
            raise CouldNotLook(f"cannot read {rel}: {err}") from err
        found.extend(blocks_in(text, rel))
    return tuple(found)


def _tracked_sources(root: pathlib.Path) -> list[str]:
    try:
        tracked = reporead.git_ls_files(root)
    except reporead.RepoReadError as err:
        raise CouldNotLook(str(err)) from err
    prefixes = tuple(f"{r}/" for r in SOURCE_ROOTS)
    return sorted(rel for rel in tracked if rel.endswith(".py") and rel.startswith(prefixes))


def render_body(source_text: str) -> tuple[str, ...]:
    """The generated block body: every source line at four spaces, blank lines empty."""
    return tuple((INDENT + line if line else "") + "\n" for line in source_text.splitlines())


def render_region(block: Block, source_text: str) -> list[str]:
    """The exact lines this module owns for `block`: marker, key line, rendered body."""
    marker = f"{block.indent}{MARKER.format(source=block.program.source)}\n"
    key_line = f"{block.indent}{block.program.key}: |\n"
    return [marker, key_line, *render_body(source_text)]


def _read_source(root: pathlib.Path, program: Program) -> str | None:
    path = root / program.source
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return None


@dataclass(frozen=True)
class Finding:
    """One thing the tree says that the convention does not allow."""

    kind: str  # `drift`, `missing`, `orphan`, `duplicate`, `shape`
    where: str
    message: str
    source: str | None = None


@dataclass(frozen=True)
class Plan:
    """The pure judgement of the tree: every block, and every finding against it."""

    blocks: tuple[Block, ...]
    findings: tuple[Finding, ...]
    configmaps: int
    sources_read: dict[str, str]  # source path -> text, filled by the (impure) scan


def plan(root: pathlib.Path | str = REPO) -> Plan:
    """Read the tree and judge it — the one impure read, kept separate from rendering."""
    base = pathlib.Path(root).resolve()
    blocks = discover(base)
    findings: list[Finding] = []
    sources_read: dict[str, str] = {}

    # Claims on one source path: two ConfigMaps in one directory with the same `.py` key
    # would both regenerate the same block — ambiguous ownership, so it is a finding.
    claims: dict[str, list[str]] = {}
    for block in blocks:
        claims.setdefault(block.program.source, []).append(block.program.where)

    for source, where in sorted(claims.items()):
        if len(where) > 1:
            findings.append(
                Finding(
                    kind="duplicate",
                    where=source,
                    source=source,
                    message=(
                        f"{source}: claimed by {len(where)} ConfigMap keys "
                        f"({', '.join(where)}) — one source generates one block in its own directory"
                    ),
                )
            )

    # Text of each manifest, keyed by path, for the exact byte comparison.
    texts: dict[str, str] = {}
    for rel in sorted({b.program.configmap for b in blocks}):
        try:
            texts[rel] = (base / rel).read_text(encoding="utf-8")
        except OSError as err:
            raise CouldNotLook(f"cannot read {rel}: {err}") from err

    for block in blocks:
        program = block.program
        source_text = _read_source(base, program)
        if source_text is None:
            findings.append(
                Finding(
                    kind="missing",
                    where=program.where,
                    source=program.source,
                    message=f"{program.where}: no source file {program.source} — create it or remove the data key",
                )
            )
            continue
        sources_read[program.source] = source_text
        if block.style != "|":
            findings.append(
                Finding(
                    kind="shape",
                    where=program.where,
                    source=program.source,
                    message=(
                        f"{program.where}: data key is not a literal block scalar (`|`, got style "
                        f"{block.style!r}) — it cannot be a generated block"
                    ),
                )
            )
            continue
        lines = texts[program.configmap].splitlines(keepends=True)
        expected = render_region(block, source_text)
        actual_start = block.marker_at if block.marker_at is not None else block.start
        actual = lines[actual_start : block.end]
        if actual != expected:
            findings.append(
                Finding(
                    kind="drift",
                    where=program.where,
                    source=program.source,
                    message=f"{program.where}: DRIFT — the block does not match {program.source}",
                )
            )

    expected_sources = set(claims)
    for rel in _tracked_sources(base):
        if rel not in expected_sources:
            findings.append(
                Finding(
                    kind="orphan",
                    where=rel,
                    source=rel,
                    message=(
                        f"{rel}: not referenced by any ConfigMap data key in its directory — "
                        f"remove it or add the generated block"
                    ),
                )
            )

    return Plan(
        blocks=blocks,
        findings=tuple(findings),
        configmaps=len({b.program.configmap for b in blocks}),
        sources_read=sources_read,
    )


def write_plan(root: pathlib.Path | str, judged: Plan) -> tuple[int, int]:
    """Rewrite every drifted block from its source in place. Returns (blocks, files) written.

    Regions are spliced bottom-up per file so an earlier replacement cannot move the line
    indices of a later one. Only the marker + key line + rendered body are replaced —
    header prose and every other `data` key are untouched, and CRLF never appears because
    the source and manifest are read/written as UTF-8 text.
    """
    base = pathlib.Path(root).resolve()
    by_file: dict[str, list[Block]] = {}
    drifted = {f.where for f in judged.findings if f.kind == "drift"}
    for block in judged.blocks:
        if block.program.where in drifted:
            by_file.setdefault(block.program.configmap, []).append(block)

    blocks_written = 0
    files_written = 0
    for rel, file_blocks in by_file.items():
        path = base / rel
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
        for block in sorted(file_blocks, key=lambda b: b.start, reverse=True):
            source_text = judged.sources_read[block.program.source]
            expected = render_region(block, source_text)
            start = block.marker_at if block.marker_at is not None else block.start
            lines = lines[:start] + expected + lines[block.end :]
            blocks_written += 1
        path.write_text("".join(lines), encoding="utf-8")
        files_written += 1
    return blocks_written, files_written


def render_outcome(judged: Plan, *, wrote: tuple[int, int] | None = None) -> Outcome:
    """Project a `Plan` into the audit family's `Outcome`."""
    findings = judged.findings
    if not findings:
        if wrote is not None and wrote[0]:
            return Outcome.clean(
                f"wrote {wrote[0]} block(s) in {wrote[1]} ConfigMap(s) from their .py sources"
            )
        return Outcome.clean(
            f"{len(judged.blocks)} script(s) in {judged.configmaps} ConfigMap(s) match their sources"
        )
    details: list[str] = []
    if any(f.kind == "drift" for f in findings):
        details.append("  re-run `uv run scripts/embeddedpy.py --write` to regenerate every block from its source")
    return Outcome.found(
        findings=tuple(f.message for f in findings),
        details=tuple(details),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="embeddedpy",
        description="Generate or drift-check the Python blocks that ship inside ConfigMaps.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--write", action="store_true", help="rewrite every ConfigMap block from its .py source")
    mode.add_argument("--list", action="store_true", help="print `<configmap>:data.<key> <- <source>` per block")
    parser.add_argument("--root", default=str(REPO), help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    root = pathlib.Path(args.root).resolve()

    return run_cli(PROGRAM, lambda: _run(root, args))


def _run(root: pathlib.Path, args: argparse.Namespace) -> int:
    judged = plan(root)
    if args.list:
        for block in judged.blocks:
            print(f"{block.program.where} <- {block.program.source}")
        return 0
    if not judged.blocks:
        # Same rule as the shell lint's zero-match guard: a selector that stopped matching
        # must not report green, or "the ConfigMap python is clean" becomes a claim about
        # nothing.
        return emit(
            PROGRAM,
            Outcome.could_not_look(
                "no embedded python found — refine this discovery before trusting a green run"
            ),
        )
    if args.write:
        wrote = write_plan(root, judged)
        # Re-judge after writing: the written blocks are no longer drift, but missing
        # sources, duplicates and orphans cannot be fixed by --write and must still fail.
        after = plan(root)
        if not after.findings:
            return emit(PROGRAM, render_outcome(after, wrote=wrote))
        residual = render_outcome(after)
        details = list(residual.details)
        if wrote[0]:
            details.insert(0, f"  wrote {wrote[0]} block(s) in {wrote[1]} ConfigMap(s); remaining findings:")
        return emit(PROGRAM, Outcome.found(findings=residual.findings, details=tuple(details)))
    return emit(PROGRAM, render_outcome(judged))


if __name__ == "__main__":
    sys.exit(main())
