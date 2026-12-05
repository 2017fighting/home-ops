"""Check 22: YAML is read through `yamlio`, so the fast parser is not optional.

WHY A CHECK AND NOT A CONVENTION. `yaml.safe_load` is correct and slow: PyYAML's pure-Python
parser cost this repo 50 seconds per validation pass (151s -> 100.6s when every reader was
moved to the libyaml path, measured 2026-12-05 — the numbers live in `scripts/yamlio.py`).
Nothing about the slow spelling looks wrong at a call site, so a reader added next month would
pay it again and no test would notice. One door, guarded, is what makes the 5-8x a property of
the repository instead of a property of one afternoon's patch.

WHAT IT JUDGES: every tracked `scripts/**/*.py`, from `Snapshot.text` — the git index, like
every other check, so an unstaged script is not the gate's to judge and CI sees the same set.
Two files may name a plain reader, and both are NAMED rather than derived from a directory
prefix: `yamlio.py` IS the door (its `loader()` must name `SafeLoader` for the no-libyaml
fallback), and `test_yamlio.py` must call `SafeLoader` to prove the parity the module claims —
a suite that compared `yamlio` with itself would assert nothing. A prefix exemption
(`scripts/tests/`) would be the rotted version of the same rule: it would silently license the
next slow reader anywhere in the suite that is cheapest to write it in.

WHY A REGEX GATE AND THEN AN AST, NOT ONE OR THE OTHER. The exact answer needs a parse, and a
parse of every script costs ~0.2s per snapshot — which is 2s inside `test_lint`, because that
suite lints the real tree nine times. So a cheap regex over the raw source gates the parse: it
is a SUPERSET (whitespace is allowed around the dot, because `yaml . safe_load` is legal
Python), so a miss proves there is nothing to find and a hit only means "parse this one file".
The AST is what makes the answer exact: `ast` holds no STRING or COMMENT nodes at all, so this
module's own table of forbidden names and `embeddedpy`'s header quoting the old extraction are
invisible here — which a substring search would have flagged.
"""

from __future__ import annotations

import ast
import re

from lintrepo import Finding
from lintrepo import Snapshot

import yamlio

from ._common import _find

LABEL = "loader"

# The two files that may name a plain reader — see WHY A CHECK above for why each one is named.
EXEMPT = frozenset({"scripts/yamlio.py", "scripts/tests/test_yamlio.py"})

# READING, not writing: `yaml.safe_dump`/`yaml.dump_all` are not this check's subject, and
# `yaml.YAMLError` is how a reader that already went through the door reports a bad document.
# The four reader names come from `yamlio.READERS` — the module that replaced them owns the
# vocabulary, so a fifth reader added there is forbidden here without editing this file.
FORBIDDEN = frozenset(yamlio.READERS) | frozenset({"SafeLoader", "UnsafeLoader", "FullLoader"})

# The gate above the parse: a superset of every hit, and it must stay one. `\s*` around the dot
# is not decoration — `yaml\n    .safe_load(...)` is how a long call is wrapped in this repo.
CANDIDATE = re.compile(
    r"yaml\s*\.\s*(?:load|load_all|safe_load|safe_load_all|SafeLoader|UnsafeLoader|FullLoader)\b"
    r"|from\s+yaml\s+import\b"
)

# The scope `lintrepo.EXTRA_GLOBS` carries (`scripts/**/*.py`), spelled here as the statement
# of what this check walks rather than reached through the snapshot's file set.
PREFIX = "scripts/"
SUFFIX = ".py"


def _reads_in(source: str) -> list[tuple[int, str]]:
    """`(line, spelling)` for every forbidden reader in `source`'s CODE, in line order."""
    tree = ast.parse(source)
    out: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and node.attr in FORBIDDEN
            and isinstance(node.value, ast.Name)
            and node.value.id == "yaml"
        ):
            out.append((node.lineno, f"yaml.{node.attr}"))
        elif isinstance(node, ast.ImportFrom) and node.module == "yaml":
            out.extend(
                (node.lineno, f"from yaml import {alias.name}") for alias in node.names if alias.name in FORBIDDEN
            )
    return sorted(out)


def yaml_door(snap: Snapshot) -> list[Finding]:
    """Every script reads YAML through `yamlio.load`/`load_all`.

    A script that cannot be parsed is SKIPPED, not reported: a `.py` no parser accepts is ruff's
    finding and the render's failure, and this check's claim is about which reader a VALID script
    names. Reporting it here would make the gate speak in the wrong vocabulary ("read YAML
    through null") about a file whose problem is elsewhere.
    """
    out: list[Finding] = []
    for path in sorted(snap.text):
        rel = snap.rel(path)
        if not (rel.startswith(PREFIX) and rel.endswith(SUFFIX)) or rel in EXEMPT:
            continue
        source = snap.text[path]
        if CANDIDATE.search(source) is None:
            continue
        try:
            hits = _reads_in(source)
        except (SyntaxError, ValueError):
            continue
        out.extend(
            _find(
                LABEL,
                f"{rel}:{line}: reads YAML through `{spelling}` — `yamlio.load`/`yamlio.load_all` "
                "is the one door (libyaml is 5-8x faster on this tree; scripts/yamlio.py says why)",
            )
            for line, spelling in hits
        )
    return out
