#!/usr/bin/env python3
"""The HCL reader: Terraform text in, a value or a reason out.

WHY THIS MODULE EXISTS. Three callers must read Terraform's own text without executing HCL:
check 17 (`egressmodel.py`) compares `terraform/variables.tf`'s node table with the
`CiliumEgressGatewayPolicy` files, `tfgate.py` reads `backend.tf`'s `s3` block, and
`publicsurface.py` reads the Cloudflare root's `locals.tf`, `tunnel.tf` and `saas.tf`.
Before this module the reader had no name — ten functions in `scripts/checks/`'s namespace,
three ways of saying "could not read" (`-1`, `None`, `""`), and no test that did not first
build a fixture repository.

WHAT THIS MODULE DOES NOT DECIDE: which file it was handed, whose label a finding would
carry, or why a value matters. It produces no `Finding`, and it raises on nothing a file
can contain: a shape it cannot read is an ANSWER the caller reports. The lint's contract
excludes tracebacks, and a half-read table must arrive as "unreadable" rather than
empty — comparing against a phantom empty set is how check 17's silent direction would
come back.

WHAT IT REFUSES, on purpose: heredocs, a nested object as an attribute's VALUE in flat
bodies (`hcl_attrs`), and any body whose braces never balance. The repository uses none of
those in the shapes this module reads, and refusing loudly is the point: a shape nobody
handles is a failing case in `scripts/tests/test_tfread.py`, not a finding on the real tree.

WHAT IT SKIPS, on purpose: a nested BLOCK — `validation { … }` inside a variable body.
Terraform spells a block without `=`, so it is not an attribute; it carries nothing the
caller asked for, and skipping it is what lets `quoted_default` read a variable that is
validated (ADR-0032's `egress_pool`, #399). A block that never closes is still refused.

EVERY READ ANSWERS `Read`: a `value`, or a `Reason` (`ABSENT`, `EMPTY`, `UNBALANCED`,
`UNRECOGNISED`) plus the fragment of the file worth quoting. A caller writes the sentence,
names the file and picks the label. `hcl_without_comments` cannot fail — it returns its
text plainly, because a reason nothing can ever carry is a branch no test can reach.

The functions, in the order a caller meets them:

    hcl_without_comments       strip `#`, `//` and `/* */`, so commented code reads as absent
    hcl_block_end              index of the matching `}` for an opening `{`
    hcl_variable_body          the body of `variable "<name>" { ... }`
    hcl_resource_body          the body of `resource "<type>" "<name>" { ... }`
    hcl_output_body            the body of `output "<name>" { ... }`
    hcl_terraform_backend_body the body of `terraform { backend "<type>" { ... } }`
    hcl_locals_body            the body of the single top-level `locals { ... }` block
    hcl_attrs                  `attr = value` pairs of a flat object body, values kept RAW
    hcl_locals_attrs           the same, for values that may be multi-line expressions — a
                               `locals` body or any other attribute set (`saas.tf`'s
                               custom-hostname resource, whose `ssl = { … }` is one value)
    hcl_object                 one `{ attr = expr, ... }` literal parsed via `hcl_locals_attrs`
    hcl_get                    nested attribute lookup across `hcl_object` values
    unquote                    strip enclosing quotes from a flat scalar, or None
    quoted_default             one variable's `default`, unquoted
    hcl_map_default            one variable's `default = { key = { ... } }` map of flat rows
"""

import re
from dataclasses import dataclass
from enum import Enum
from typing import Generic
from typing import Mapping
from typing import TypeVar


class Reason(Enum):
    """Why a read produced no value — a fact about the text, never a sentence.

    The caller owns the label, the file name and the wording; this module owns only
    which of these five things happened, plus the fragment worth quoting.
    """

    ABSENT = "absent"  # the block/variable the caller named is not in the file
    EMPTY = "empty"  # present, and its value is the empty string
    UNBALANCED = "unbalanced"  # a block or bracket that never closes
    UNRECOGNISED = "unrecognised"  # a shape this reader refuses rather than guesses at


T = TypeVar("T")


@dataclass(frozen=True)
class Read(Generic[T]):
    """One answer: `value` when it reads, or `reason` (+ the fragment) when it does not.

    `detail` is the part of the FILE the caller may want to quote — the residue a
    flat reader refused, the literal that was not a quoted string, the text the
    tokeniser choked on. Never prose, never a path: this module does not know
    either.
    """

    value: T | None = None
    reason: Reason | None = None
    detail: str = ""

    @property
    def ok(self) -> bool:
        """True when this read produced a value — the one branch a caller must ask."""
        return self.reason is None


def _scan_quoted_string(text: str, start: int) -> tuple[int, bool]:
    """Return `(end_index, closed)` for the double-quoted string beginning at `start`.

    Skips `\"` escapes and `${...}` / `%{...}` interpolation bodies (brace- and inner-string-aware).
    """
    i, n = start + 1, len(text)
    while i < n:
        c = text[i]
        if c == "\\" and i + 1 < n:
            i += 2
            continue
        if text.startswith(("${", "%{"), i):
            depth = 0
            while i < n:
                if text[i] == '"':
                    i, closed = _scan_quoted_string(text, i)
                    if not closed:
                        return n, False
                    continue
                if text[i] == "{":
                    depth += 1
                elif text[i] == "}":
                    depth -= 1
                    if depth == 0:
                        i += 1
                        break
                i += 1
            continue
        if c == '"':
            return i + 1, True
        i += 1
    return n, False


def _skip_quoted_string(text: str, start: int) -> int:
    """Index just past the closing `"` of the string beginning at `start`, skipping `${...}`/`%{...}`."""
    return _scan_quoted_string(text, start)[0]


def hcl_without_comments(text: str) -> str:
    """HCL text with line (`#`, `//`) and block (`/* */`) comments removed.

    A character walk, not a regex: a `#` or `//` inside a quoted value is DATA
    (a URL fragment, a MAC), and the brace matcher below runs on the result, so
    a comment containing a brace must not be allowed to unbalance it. Strings
    are copied verbatim, with escapes and `${...}` bodies skipped so `\\"` or
    interpolated quotes cannot end one early.
    """
    out = []
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c == '"':
            end = _skip_quoted_string(text, i)
            out.append(text[i:end])
            i = end
        elif c == "#" or text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j < 0 else j  # the newline itself stays
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            i = n if j < 0 else j + 2
        else:
            out.append(c)
            i += 1
    return "".join(out)


def hcl_block_end(text: str, open_idx: int) -> Read[int]:
    """Index of the `}` closing the `{` at open_idx, or UNBALANCED.

    Comments must already be stripped by the caller; quoted strings are
    skipped so a brace inside a value can neither open nor close a block.
    """
    depth = 0
    i, n = open_idx, len(text)
    while i < n:
        c = text[i]
        if c == '"':
            i = _skip_quoted_string(text, i)
            continue
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return Read(value=i)
        i += 1
    return Read(reason=Reason.UNBALANCED)


def _named_block_body(text: str, header: re.Pattern[str], label: str) -> Read[str]:
    m = header.search(text)
    if not m:
        return Read(reason=Reason.ABSENT, detail=label)
    end = hcl_block_end(text, m.end() - 1)
    if not end.ok:
        return Read(reason=Reason.UNBALANCED, detail=label)
    return Read(value=text[m.end() : end.value])


def hcl_variable_body(text: str, name: str) -> Read[str]:
    """Body of `variable "<name>" { ... }` in comment-stripped HCL text.

    ABSENT when the variable is not there, UNBALANCED when its braces never
    close. The caller fails loud on both, with different words.
    """
    return _named_block_body(
        text,
        re.compile(rf'variable\s+"{re.escape(name)}"\s*\{{'),
        f'variable "{name}"',
    )


def hcl_resource_body(text: str, resource_type: str, name: str) -> Read[str]:
    """Body of `resource "<resource_type>" "<name>" { ... }` in comment-stripped HCL text."""
    return _named_block_body(
        text,
        re.compile(rf'resource\s+"{re.escape(resource_type)}"\s+"{re.escape(name)}"\s*\{{'),
        f'resource "{resource_type}" "{name}"',
    )


def hcl_output_body(text: str, name: str) -> Read[str]:
    """Body of `output "<name>" { ... }` in comment-stripped HCL text.

    Its caller (`verify-images`) reads one output out of `terraform/outputs.tf`, which holds
    several: the name is the whole addressing rule, and the answer carries the reason a
    MISSING output is absent rather than an empty body (#474 — the caller used to hand-roll
    this pattern and this brace walk next to the reader that already had both).
    """
    return _named_block_body(
        text,
        re.compile(rf'output\s+"{re.escape(name)}"\s*\{{'),
        f'output "{name}"',
    )


def hcl_terraform_backend_body(text: str, backend_type: str = "s3") -> Read[str]:
    """Body of `terraform { backend "<backend_type>" { ... } }` in comment-stripped HCL text."""
    tf_block = _named_block_body(text, re.compile(r"(?m)^[ \t]*terraform[ \t]*\{"), "terraform")
    if not tf_block.ok or tf_block.value is None:
        return tf_block
    return _named_block_body(
        tf_block.value,
        re.compile(rf'backend\s+"{re.escape(backend_type)}"\s*\{{'),
        f'backend "{backend_type}"',
    )


HCL_ATTR_RE = re.compile(r"([A-Za-z_]\w*)\s*=\s*")
# A nested BLOCK — `validation { … }` in a variable body — is not an attribute: the
# name is followed by `{`, not `=`. Matched only after the attribute pattern fails, so
# `default = { … }` (an attribute whose VALUE is an object) is still judged as one.
HCL_BLOCK_RE = re.compile(r"([A-Za-z_]\w*)\s*\{")
# A map-literal row (`"cp-0" = { ... }` or `cp-0 = { ... }`) inside a variable's `default`.
HCL_MAP_ROW_RE = re.compile(r'(?:"([^"]*)"|([A-Za-z_][-\w]*))\s*=\s*\{')


def hcl_attrs(body: str) -> Read[dict[str, str]]:
    """`attr = value` pairs of a flat HCL object body, values kept RAW.

    UNRECOGNISED on any shape this reader cannot attribute — a heredoc, residue
    left between attributes, or a block that never closes — so the caller reports
    shape drift instead of guessing at a value it never read. A nested BLOCK
    (`validation { … }` in a variable body) is skipped, because Terraform spells it
    without `=` and it carries nothing this reader was asked for; a nested OBJECT as
    a value is still refused (it is mis-captured by the flat scan and shows up as
    residue), which is how a nested node row announces shape drift. There is no
    upfront gate on value
    shape: a nested object is mis-captured as a bare literal (the bare scan
    stops at the first `,`/`}`/newline it meets inside the braces) and is
    rejected only downstream, when its orphaned closing brace turns up as
    residue. Scalars (quoted strings and bare literals) are all the node
    table uses, and widening the reader must be a deliberate act rather than
    a silent fallback.
    """
    attrs: dict[str, str] = {}
    pos = 0
    while True:
        while pos < len(body) and body[pos] in " \t\r\n,":
            pos += 1
        if pos >= len(body):
            return Read(value=attrs)
        m = HCL_ATTR_RE.match(body, pos)
        if not m:
            block = HCL_BLOCK_RE.match(body, pos)
            if block:
                end = hcl_block_end(body, block.end() - 1)
                if not end.ok:
                    return Read(reason=Reason.UNRECOGNISED, detail=body[pos : pos + 40])
                pos = end.value + 1
                continue
            return Read(reason=Reason.UNRECOGNISED, detail=body[pos : pos + 40])
        i = m.end()
        if i < len(body) and body[i] == '"':
            j = body.find('"', i + 1)
            if j < 0:
                return Read(reason=Reason.UNRECOGNISED, detail=body[i : i + 40])
            attrs[m.group(1)] = body[i : j + 1]
            pos = j + 1
        else:
            j = i
            while j < len(body) and body[j] not in ",}\n":
                j += 1
            attrs[m.group(1)] = body[i:j].strip()
            pos = j


def _value_end(text: str, start: int) -> Read[int]:
    """Where the HCL expression beginning at `start` ends, or UNBALANCED.

    The SAME reader as `hcl_attrs`, one level deeper. `hcl_attrs` refuses a
    value that is not a quoted string or a bare literal ON PURPOSE (a nested
    object is mis-captured and rejected as residue, which is how check 17 turns
    shape drift into a finding instead of a guess), while a Terraform `locals`
    block is nothing BUT multi-line expressions — `{ for r in ... }`,
    `toset(flatten([ ... ]))`. So the value scan is its own function: quoted
    strings are skipped whole, `{`/`[`/`(` open a bracket only a matching
    closer ends, and at depth 0 a newline ends a bare value. A closer met at
    depth 0 is handed back to the caller as the end of the value, which is how a
    brace the reader did not open turns into residue and therefore into a
    finding — the flat reader's behaviour, preserved.

    Comments must already be stripped (`hcl_without_comments`), which is what
    makes a bare `#`-free scan possible.
    """
    depth = 0
    i, n = start, len(text)
    while i < n:
        c = text[i]
        if c == '"':
            i = _skip_quoted_string(text, i)
            continue
        if c in "{[(":
            depth += 1
        elif c in "}])":
            if depth == 0:
                return Read(value=i)
            depth -= 1
        elif depth == 0 and c == "\n":
            return Read(value=i)
        i += 1
    return Read(value=n) if depth == 0 else Read(reason=Reason.UNBALANCED)


def hcl_locals_body(text: str) -> Read[str]:
    """Body of the file's top-level `locals { ... }` block.

    `locals` is a block TYPE, not a named one, so `hcl_variable_body`'s pattern
    does not reach it. ABSENT and UNBALANCED are distinct answers, exactly as
    there — the caller fails loud on both, with different words.
    """
    m = re.search(r"(?m)^[ \t]*locals[ \t]*\{", text)
    if not m:
        return Read(reason=Reason.ABSENT, detail="locals")
    end = hcl_block_end(text, m.end() - 1)
    if not end.ok:
        return Read(reason=Reason.UNBALANCED, detail="locals")
    return Read(value=text[m.end() : end.value])


def hcl_locals_attrs(body: str) -> Read[dict[str, str]]:
    """`attr = expression` pairs of a `locals` body — or of any body whose values are expressions.

    Same contract as `hcl_attrs` — UNRECOGNISED on residue this reader cannot
    attribute, so the caller reports shape drift rather than comparing against a
    phantom empty set — with the value scan above in place of the flat one. What makes it
    the right reader for a body that is not `locals` is exactly that scan: a resource whose
    attribute is a nested `{ … }` object or a multi-line list is still an attribute set,
    while `hcl_attrs` refuses that shape on purpose. Check 17 keeps the flat reader because
    its rows ARE flat, and a nested object there must stay a finding; `publicsurface.py`
    reads `saas.tf`'s custom-hostname body with this one.
    """
    attrs: dict[str, str] = {}
    pos = 0
    while True:
        while pos < len(body) and body[pos] in " \t\r\n,":
            pos += 1
        if pos >= len(body):
            return Read(value=attrs)
        m = HCL_ATTR_RE.match(body, pos)
        if not m:
            return Read(reason=Reason.UNRECOGNISED, detail=body[pos : pos + 40])
        end = _value_end(body, m.end())
        if not end.ok:
            return Read(reason=Reason.UNRECOGNISED, detail=body[m.end() : m.end() + 40])
        attrs[m.group(1)] = body[m.end() : end.value].strip()
        pos = end.value


def hcl_object(expr: str) -> Read[dict[str, str]]:
    """Parse one `{ attr = expr, ... }` HCL object literal into raw attribute strings.

    Comments must already be stripped (`hcl_without_comments`). Nested `{ ... }` attribute
    values stay raw so callers can descend lazily via `hcl_get` or `hcl_object`.
    """
    stripped = expr.strip()
    if not stripped.startswith("{"):
        return Read(reason=Reason.UNRECOGNISED, detail=stripped[:40])
    end = hcl_block_end(stripped, 0)
    if not end.ok or end.value is None:
        return Read(reason=Reason.UNBALANCED, detail=stripped[:40])
    tail = stripped[end.value + 1 :].strip()
    if tail:
        return Read(reason=Reason.UNRECOGNISED, detail=tail[:40])
    return hcl_locals_attrs(stripped[1 : end.value])


def hcl_get(attrs: Mapping[str, str], *path: str) -> Read[str]:
    """Walk nested `path` keys through `hcl_object`, returning the leaf raw attribute expression."""
    if not path:
        raise ValueError("hcl_get requires at least one key")
    cur: Mapping[str, str] = attrs
    for idx, key in enumerate(path):
        raw = cur.get(key)
        if raw is None:
            return Read(reason=Reason.ABSENT, detail=key)
        if idx == len(path) - 1:
            return Read(value=raw)
        nested = hcl_object(raw)
        if not nested.ok or nested.value is None:
            return Read(reason=nested.reason, detail=nested.detail)
        cur = nested.value
    raise AssertionError("unreachable")  # pragma: no cover


def unquote(raw: str) -> str | None:
    """The text inside a quoted HCL scalar, or None when the value is not one.

    Shared by scalar default reads and flat map-row attribute reads: an unquoted
    value arrives as None rather than guessing at what the scalar meant.
    """
    if isinstance(raw, str) and len(raw) >= 2 and raw.startswith('"') and raw.endswith('"'):
        return raw[1:-1]
    return None


def quoted_default(text: str, name: str) -> Read[str]:
    """The unquoted value of `variable "<name>"`'s `default`.

    Four answers and no sentence: the caller names the file, and says what the
    absence costs it. EMPTY is its own reason because an empty default IS a value
    that reads — and is still never usable, since a hostname built from it would
    carry a bare `-` or `.`.

    An `attrs` body this reader refuses leaves `default` unknown, which is
    reported as UNRECOGNISED with `None` as the fragment: the answer a caller
    that never got a quoted string has always given.
    """
    body = hcl_variable_body(text, name)
    if not body.ok:
        return body
    attrs = hcl_attrs(body.value)
    default = (attrs.value or {}).get("default") if attrs.ok else None
    inner = unquote(default) if default is not None else None
    if inner is None:
        return Read(reason=Reason.UNRECOGNISED, detail=repr(default))
    if not inner:
        return Read(reason=Reason.EMPTY)
    return Read(value=inner)


def hcl_map_default(text: str, name: str) -> Read[dict[str, dict[str, str]]]:
    """Read `variable "<name>"`'s `default = { row = { attr = value } }` map in comment-stripped HCL.

    Every failure returns a `Read` reason and refuses partial rows: comparing against a
    table with a hole in it would accuse a valid row's policy of orphanhood.
    """
    body = hcl_variable_body(text, name)
    if not body.ok:
        return Read(reason=body.reason, detail=body.detail)

    dm = re.search(r"\bdefault\s*=\s*\{", body.value)
    if not dm:
        return Read(reason=Reason.UNRECOGNISED, detail="no `default = { ... }` map literal")

    dend = hcl_block_end(body.value, dm.end() - 1)
    if not dend.ok:
        return Read(reason=Reason.UNBALANCED, detail="default map")

    dbody = body.value[dm.end() : dend.value]
    rows: dict[str, dict[str, str]] = {}
    pos = 0
    while True:
        while pos < len(dbody) and dbody[pos] in " \t\r\n,":
            pos += 1
        if pos >= len(dbody):
            break
        rm = HCL_MAP_ROW_RE.match(dbody, pos)
        if not rm:
            return Read(reason=Reason.UNRECOGNISED, detail=f"unrecognized row: {dbody[pos : pos + 40]!r}")
        key = rm.group(1) if rm.group(1) is not None else rm.group(2)
        rend = hcl_block_end(dbody, rm.end() - 1)
        if not rend.ok:
            return Read(reason=Reason.UNBALANCED, detail=f"row {key!r}")
        rattrs = hcl_attrs(dbody[rm.end() : rend.value])
        if not rattrs.ok:
            return Read(reason=Reason.UNRECOGNISED, detail=f"row {key!r} is not flat: {rattrs.detail}")
        rows[key] = rattrs.value
        pos = rend.value + 1

    if not rows:
        return Read(reason=Reason.EMPTY, detail=f'variable "{name}"')
    return Read(value=rows)
