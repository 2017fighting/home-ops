"""Deep YAML document-path reading with structured shape errors.

Every reader follows one rule: ABSENT (`None` at the root or any missing/null step along a
mapping path) reads as empty (`{}` for a mapping, `[]` for a list), whereas any PRESENT value
of the wrong Python type stops the walk at that segment and returns a `ShapeError` naming the
deepest bad path, what was found, and what was expected.

Callers supply `where` (file or object context) and `why` (what assertion was declined) via
`ShapeError.format(where, why)`, keeping `yamlshape` free of lint-report formatting and domain
vocabulary.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from typing import Callable

SHAPE_WORDS: dict[type, str] = {
    dict: "a mapping",
    list: "a list",
    str: "a string",
}


@dataclass(frozen=True)
class ShapeError:
    """One YAML field whose type disagreed with the document shape a reader expected."""

    field: str
    got: str
    want: str

    def format(self, where: str, why: str) -> str:
        """Render as `<where>: `<field>` is <got>, not <want> — <why>`."""
        return f"{where}: `{self.field}` is {self.got}, not {self.want} — {why}"


def _join(prefix: str, segment: str) -> str:
    if not prefix:
        return segment
    if prefix.endswith(" "):
        return f"{prefix}{segment}"
    return f"{prefix}.{segment}"


def _walk_mappings(
    root: object,
    segments: tuple[str, ...],
    prefix: str,
) -> tuple[object, str, ShapeError | None]:
    """Walk `segments` of nested mappings starting at `root`, stopping on absent or non-dict."""
    cur = root
    field = prefix
    if not segments:
        return cur, field, None
    for idx, seg in enumerate(segments):
        field = _join(field, seg)
        if cur is None:
            return None, field, None
        if not isinstance(cur, dict):
            bad_field = prefix or seg if idx == 0 else _join(prefix, ".".join(segments[:idx]))
            return None, bad_field, ShapeError(bad_field, type(cur).__name__, SHAPE_WORDS[dict])
        nxt = cur.get(seg)
        if nxt is None:
            return None, field, None
        # Every step before the leaf segment must be a mapping so deeper keys can be read.
        if idx < len(segments) - 1 and not isinstance(nxt, dict):
            return None, field, ShapeError(field, type(nxt).__name__, SHAPE_WORDS[dict])
        cur = nxt
    return cur, field, None


def mapping(
    root: object,
    *path: str,
    prefix: str = "",
    want: str = "a mapping",
) -> tuple[dict[str, Any] | None, ShapeError | None]:
    """Read a nested mapping at `path` (or validate `root` directly when `path` is empty)."""
    val, field, err = _walk_mappings(root, path, prefix)
    if err is not None:
        return None, err
    if val is None:
        return {}, None
    if not isinstance(val, dict):
        return None, ShapeError(field, type(val).__name__, want)
    return val, None


def listing(
    root: object,
    *path: str,
    prefix: str = "",
    want: str = "a list",
) -> tuple[list[Any] | None, ShapeError | None]:
    """Read a list at the end of a mapping `path` (or validate `root` directly if `path` is empty)."""
    val, field, err = _walk_mappings(root, path, prefix)
    if err is not None:
        return None, err
    if val is None:
        return [], None
    if not isinstance(val, list):
        return None, ShapeError(field, type(val).__name__, want)
    return val, None


def items(
    seq: list[Any],
    field: str,
    kind: type,
    *,
    want: str | None = None,
) -> tuple[list[tuple[int, Any]], list[ShapeError]]:
    """Validate every item in `seq` as `kind`, returning valid `(index, item)` pairs and errors."""
    expected = want or SHAPE_WORDS[kind]
    good: list[tuple[int, Any]] = []
    errors: list[ShapeError] = []
    for i, entry in enumerate(seq):
        if not isinstance(entry, kind):
            errors.append(ShapeError(f"{field}[{i}]", type(entry).__name__, expected))
            continue
        good.append((i, entry))
    return good, errors


def list_of(
    root: object,
    *path: str,
    kind: type,
    prefix: str = "",
    want_list: str = "a list",
    want_item: str | None = None,
) -> tuple[list[tuple[int, Any]] | None, list[ShapeError]]:
    """Read a list at `path` and validate every element as `kind`.

    Returns `(None, [err])` when the path or list itself is unreadable, or `(valid_items,
    item_errors)` once a list is read. `valid_items` keeps all well-typed elements even when
    `item_errors` is non-empty so callers can either abort on errors or keep scanning valid rows.
    """
    seq, err = listing(root, *path, prefix=prefix, want=want_list)
    if err is not None or seq is None:
        return None, [err] if err is not None else []
    full_field = prefix
    for seg in path:
        full_field = _join(full_field, seg)
    return items(seq, full_field, kind, want=want_item)


def read_mapping(
    out: list[Any],
    where: str,
    root: object,
    *path: str,
    why: str,
    prefix: str = "",
    render: Callable[[str], Any] | None = None,
) -> dict[str, Any] | None:
    """Read a nested mapping at `path`, appending a formatted error (via `render` if given) to `out`."""
    val, err = mapping(root, *path, prefix=prefix)
    if err is not None:
        msg = err.format(where, why)
        out.append(render(msg) if render is not None else msg)
        return None
    return val


def read_list(
    out: list[Any],
    where: str,
    root: object,
    *path: str,
    why: str,
    prefix: str = "",
    want: str = "a list",
    render: Callable[[str], Any] | None = None,
) -> list[Any] | None:
    """Read a nested list at `path`, appending a formatted error (via `render` if given) to `out`."""
    val, err = listing(root, *path, prefix=prefix, want=want)
    if err is not None:
        msg = err.format(where, why)
        out.append(render(msg) if render is not None else msg)
        return None
    return val
