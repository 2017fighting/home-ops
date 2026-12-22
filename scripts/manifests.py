"""The repository's tracked manifests, as documents: the one read a check makes of the tree.

CONTEXT.md draws the line this module sits on. A **Source** (`sources.py`) is the ENVIRONMENT —
the cluster, a node, the metrics store, the appliance — and a Source that cannot answer is a
could-not-look. The repository is not the environment: git's index is a file on this machine that
either exists or the checkout is broken, and every question asked of these documents (which
namespaces are declared, which volumes a row renders) is answered by a derivation whose blank
result means "this script is broken", not "the world did not reply".

So the two reads stay apart, and this one owns:

    tracked_yaml_docs(root, roots)   every tracked *.y*ml under those Flux roots, with its docs
    load_yaml_docs(path)             one file's non-empty documents
    yaml()                           the parser, imported lazily, with the family's message

WHY THE PARSER IS LAZY. `tests/test_outcome.py` pins that `outcome.py` and `sources.py` import no
YAML at load, so a member that reads only a cluster pays no parser (four of them did not even
declare PyYAML before #537). This module is where the cost legitimately lives, and `yaml()` keeps
it at the point of use rather than at import: `pv-audit` imports this file for one function and
pays the parser only when it reads.

WHAT THE READ DOES WITH A BROKEN FILE, and why. `tracked_yaml_docs` skips an unreadable document
instead of raising: a manifest this module cannot parse is the LINT's finding, and the lint fails
the push over it, so an audit that refused here would report the same file twice and hide the
cluster question it was asked. That is a decision, not an oversight — `pv-audit`'s docstring says
so — and it is why the empty derivation is asserted rather than trusted: skipping unreadable files
means a tree of nothing but broken manifests derives nothing, which is `refuse_blank_derivation`'s
case rather than a clean audit.
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from typing import Any

from outcome import CouldNotLook
import reporead


def yaml(program_hint: str = "audit"):
    """Import PyYAML lazily, with the sentence a missing parser deserves."""
    try:
        import yaml as parser
    except ImportError as err:  # pragma: no cover - depends on interpreter environment
        raise CouldNotLook(
            f"pyyaml is not available — run this the way its row does, 'mise run {program_hint}', "
            f"so the project environment (pyproject.toml + uv.lock) is what answers"
        ) from err
    return parser


def load_yaml_docs(path: str, *, skip_unreadable: bool = False, program_hint: str = "audit") -> list[Any]:
    """Load non-empty YAML documents from `path`.

    When `skip_unreadable` is True, OSError or YAML syntax errors return `[]`. Otherwise raises
    `CouldNotLook`. Empty documents are filtered here cleanly.
    """
    parser = yaml(program_hint)
    # Imported lazily after `yaml()` confirms PyYAML is available so callers that never call a
    # YAML helper pay no parser import cost.
    import yamlio

    try:
        with open(path, encoding="utf-8") as fh:
            return [doc for doc in yamlio.load_all(fh) if doc is not None]
    except (OSError, parser.YAMLError) as err:
        if skip_unreadable:
            return []
        raise CouldNotLook(err) from err


def tracked_yaml_docs(
    root: str,
    roots: Sequence[str],
    *,
    program_hint: str = "audit",
) -> list[tuple[str, list[Any]]]:
    """Read `(repo_rel_path, docs)` for every tracked `*.y*ml` file under `roots`."""
    try:
        rels = reporead.tracked_yaml(root, tuple(roots))
    except reporead.RepoReadError as err:
        raise CouldNotLook(f"not a git checkout, or git could not list it: {err.err}") from err
    return [
        (rel, load_yaml_docs(os.path.join(root, rel), skip_unreadable=True, program_hint=program_hint))
        for rel in rels
    ]
