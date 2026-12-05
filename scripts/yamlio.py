#!/usr/bin/env python3
"""YAML reading, through libyaml when the interpreter has it.

WHY THIS MODULE EXISTS. PyYAML's pure-Python parser is the most expensive thing every
reader in this repo does, and it was doing it everywhere: the consistency lint parsed the
same tracked tree on every `lintrepo.from_index` call (190 of them in its own suite), the
audit family re-reads the whole tree per member, and `validate.sh` consequently took 151s
on a 4-core machine. `yaml.CSafeLoader` is the *same parser* compiled against libyaml — it
is what `yaml.safe_load` was supposed to be — and it is 5-8x faster on this tree: the pass
went to 100.6s with nothing else changed, test_lint 26.8s -> 11.6s and test_ns_audit
19.8s -> 4.3s (measured 2026-12-05, PyYAML 6.0.4, `with_libyaml` True).

ONE DOOR, BECAUSE THE ALTERNATIVE ROTS. `yaml.safe_load` reads correctly and slowly, so
nothing about it *looks* wrong at a call site — a reader added next month would quietly
cost 5x and no test would notice. `scripts/checks/loader.py` (check 22) therefore forbids
the direct spelling under `scripts/`, with two named exemptions: this file (it is the
door) and its contract suite (it calls `SafeLoader` on purpose, to prove the parity).

WHAT IT DOES NOT DO: FILTER. `yaml.safe_load_all` yields `None` for an empty document, and
the callers disagree on what that means — `lintrepo._loads` KEEPS it (an empty first
document is a `[shape]` finding: "a manifest must be a YAML mapping"), while
`audit_common`, `buildroots` and `ntfy-credentials-check` drop it. Filtering here would
silently delete that finding; not filtering is a no-op for the callers that filter. So the
rule is: this module answers exactly what `yaml.safe_load*` answers, and each caller keeps
its own `if doc is not None`.

FALLBACK. An interpreter whose PyYAML wheel was built without libyaml has no
`CSafeLoader`; `loader()` then returns `SafeLoader` and every result is identical at the
old speed — slower, never wrong, and `with_libyaml()` makes that regression visible
instead of silent.

Usage: `import yamlio` (scripts/ is on `sys.path` for every caller here), then
`yamlio.load(text)` / `yamlio.load_all(text_or_stream)`.
"""

from __future__ import annotations

import typing

import yaml

# What `scripts/checks/loader.py` forbids a direct call to: reading YAML by name. `safe_dump`
# and `dump_all` are absent on purpose — writing is not this module's business.
READERS = ("load", "safe_load", "safe_load_all", "load_all")


def loader() -> type[yaml.Loader]:
    """The reading loader: libyaml's when the interpreter has it, PyYAML's otherwise.

    `or`, not a `getattr` default, so a test can prove the fallback by patching
    `yaml.CSafeLoader` to `None` — the shape an interpreter without libyaml presents.
    """
    return getattr(yaml, "CSafeLoader", None) or yaml.SafeLoader


def with_libyaml() -> bool:
    """True when reads take the libyaml path. False is correct and slow — never silently wrong."""
    return bool(getattr(yaml, "__with_libyaml__", False))


def load_all(stream: typing.Any) -> typing.Iterator[typing.Any]:
    """`yaml.safe_load_all`, faster. Lazy, and empty documents come through as `None`."""
    return yaml.load_all(stream, Loader=loader())


def load(stream: typing.Any) -> typing.Any:
    """`yaml.safe_load`, faster. A multi-document stream is still an error (`ComposerError`)."""
    return yaml.load(stream, Loader=loader())


__all__ = ["READERS", "load", "load_all", "loader", "with_libyaml"]
