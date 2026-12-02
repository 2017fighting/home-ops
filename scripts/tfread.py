#!/usr/bin/env python3
"""The HCL reader: Terraform text in, a value or a reason out.

WHY THIS MODULE EXISTS. Two checks must read Terraform's own text: 17 compares
`variables.tf`'s node table with the `CiliumEgressGatewayPolicy` files, 18 compares
`terraform/cloudflare/locals.tf`'s derived sets with the registration rows and routes.
Both arrive here. Before this module the reader had no name — ten functions in
`scripts/checks/`'s namespace, three ways of saying "could not read" (`-1`, `None`, `""`), and
no test that did not first build a fixture repository. Check 18's own comment said "the
reader is check 17's, one level up", which is a seam described in prose because it did
not exist in code.

WHAT THIS MODULE DOES NOT DECIDE: which file it was handed, whose label a finding would
carry, or why a value matters. It produces no `Finding`, and it raises on nothing a file
can contain: a shape it cannot read is an ANSWER the caller reports. The lint's contract
excludes tracebacks, and a half-read table must arrive as "unreadable" rather than
empty — comparing against a phantom empty set is how check 17's silent direction would
come back.

WHAT IT REFUSES, on purpose: heredocs, a nested object as an attribute's VALUE, and any
expression the recogniser does not model. The repository uses none of them, and refusing
loudly is the point: a shape nobody handles is a failing case in
`scripts/tests/test_tfread.py`, not a finding on the real tree.

WHAT IT SKIPS, on purpose: a nested BLOCK — `validation { … }` inside a variable body.
Terraform spells a block without `=`, so it is not an attribute; it carries nothing the
caller asked for, and skipping it is what lets `quoted_default` read a variable that is
validated (ADR-0032's `egress_pool`, #399). A block that never closes is still refused.

EVERY READ ANSWERS `Read`: a `value`, or a `Reason` (`ABSENT`, `EMPTY`, `UNBALANCED`,
`UNRECOGNISED`, `PARSE`) plus the fragment of the file worth quoting. A caller writes the
sentence, names the file and picks the label. `hcl_without_comments` and
`hcl_string_literals` are the two that cannot fail — they return their value plainly,
because a reason nothing can ever carry is a branch no test can reach.

The functions, in the order a caller meets them:

    hcl_without_comments   strip `#`, `//` and `/* */`, so a commented-out row reads as absent
    hcl_variable_body      the body of `variable "<name>" { ... }`
    hcl_resource_body      the body of `resource "<type>" "<name>" { ... }`
    hcl_terraform_backend_body  the body of `terraform { backend "<type>" { ... } }`
    hcl_locals_body        the body of the single top-level `locals { ... }` block
    hcl_attrs              `attr = value` pairs of a flat object body, values kept RAW
    hcl_locals_attrs       the same, for values that may be multi-line expressions
    hcl_object             one `{ attr = expr, ... }` literal parsed via `hcl_locals_attrs`
    hcl_objects            every top-level `{ ... }` literal in an expression, in order
    hcl_get                nested attribute lookup across `hcl_object` values
    hcl_string_list        `[ "..." ]` or `toset([ "..." ])` literal list, or unmodelled tokens
    unquote                strip enclosing quotes from a flat scalar, or None
    quoted_default         one variable's `default`, unquoted (the two checks' shared read)
    hcl_map_default        one variable's `default = { key = { ... } }` map of flat rows
    hcl_string_literals    every quoted string in one expression
    hcl_template           the text of one quoted string, with its `${…}` bodies kept whole
    hcl_parse              one expression as a tree, or PARSE when it cannot be tokenised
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
    PARSE = "parse"  # an expression it cannot tokenise at all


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
    """`attr = expression` pairs of a `locals` body, values kept RAW.

    Same contract as `hcl_attrs` — UNRECOGNISED on residue this reader cannot
    attribute, so the caller reports shape drift rather than comparing against a
    phantom empty set — with the value scan above in place of the flat one. Check 17
    keeps the flat reader because its rows ARE flat, and a nested object there
    must stay a finding.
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


def hcl_objects(expr: str) -> Read[tuple[dict[str, str], ...]]:
    """Extract and parse every top-level `{ ... }` object literal in `expr`, in source order.

    Strings and `${...}` / `%{...}` bodies are skipped so template braces are never mistaken for
    object literals. Fail-closed: any unbalanced string/brace or invalid object body aborts the
    whole read.
    """
    objects: list[dict[str, str]] = []
    i, n = 0, len(expr)
    while i < n:
        c = expr[i]
        if c == '"':
            end, closed = _scan_quoted_string(expr, i)
            if not closed:
                return Read(reason=Reason.UNBALANCED, detail=expr[i : i + 40])
            i = end
            continue
        if c == "{":
            end_read = hcl_block_end(expr, i)
            if not end_read.ok or end_read.value is None:
                return Read(reason=Reason.UNBALANCED, detail=expr[i : i + 40])
            attrs = hcl_locals_attrs(expr[i + 1 : end_read.value])
            if not attrs.ok or attrs.value is None:
                return Read(reason=attrs.reason, detail=attrs.detail)
            objects.append(attrs.value)
            i = end_read.value + 1
            continue
        i += 1
    return Read(value=tuple(objects))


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


HCL_STRING_RE = re.compile(r'"((?:[^"\\]|\\.)*)"')


def hcl_string_literals(expr: str) -> list[str]:
    """Every quoted string in an HCL expression, escapes left as written.

    Values in a `locals` block are interpolated inside quotes
    (`"router-ssh.${var.zone_name}"`), so a literal is the unit the hostname
    sets are built from. ONLY the literals: nothing here evaluates an expression,
    so a construct this reader cannot see through (`toset(var.somewhere_else)`)
    yields none — which is why every caller that builds a SET from these pairs
    the read with `_cf_exception_shape` (the exception sets) or refuses the
    expression (`_cf_composition`, the derived sets): a literal-less expression
    read on its own is an empty set, and an empty set is the one answer that
    reads as a pass.
    """
    return HCL_STRING_RE.findall(expr)


def hcl_template(raw: str) -> Read[str]:
    """The text of ONE quoted HCL string, with its `${…}` interpolations kept WHOLE.

    `hcl_attrs`/`hcl_parse` both end a string at its first inner quote, which is right for a
    scalar (`"x"`) and wrong for a TEMPLATE: `${join(" ", [for h in local.hosts : format("%q", h)])}`
    carries quotes of its own inside the same HCL string, and Terraform accepts it. So this
    walks the quotes itself and skips a `${ … }` / `%{ … }` body as one unit (brace-aware), then
    undoes the outer quoting's `\"`. Only that escape is undone: nothing here evaluates the
    template, so every other escape is left as the source writes it.

    A value that is not one quoted string is UNRECOGNISED with the fragment carried — the
    refusal is the point, as everywhere else in this module: the caller has a rule to read and
    must learn it was not read, not receive its first forty bytes as if they were the answer.
    """
    text = raw.strip()
    if len(text) < 2 or not text.startswith('"') or not text.endswith('"'):
        return Read(reason=Reason.UNRECOGNISED, detail=text[:60])
    out: list[str] = []
    i, end = 1, len(text) - 1
    while i < end:
        char = text[i]
        if char == "\\" and i + 1 < end:
            out.append('"' if text[i + 1] == '"' else text[i : i + 2])
            i += 2
            continue
        if text.startswith(("${", "%{"), i):
            depth, j = 0, i
            while j < end:
                if text[j] == "{":
                    depth += 1
                elif text[j] == "}":
                    depth -= 1
                    if depth == 0:
                        j += 1
                        break
                j += 1
            out.append(text[i:j])
            i = j
            continue
        out.append(char)
        i += 1
    return Read(value="".join(out))


class HclNode:
    """A parsed HCL expression: a call, a list, a comprehension, a reference, a literal."""

    __slots__ = ("kind", "name", "args", "items", "body", "text")

    def __init__(self, kind: str, name: str = "", args=(), items=(), body=None, text: str = ""):
        self.kind = kind  # call | list | comp | ref | string | other
        self.name = name  # the callee for a call, the dotted path for a ref
        self.args = tuple(args)  # a call's arguments
        self.items = tuple(items)  # a list's elements
        self.body = body  # a comprehension's (key, value, iter, value_expr, cond) tuple
        self.text = text

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        if self.kind == "call":
            return f"{self.name}({', '.join(map(repr, self.args))})"
        if self.kind == "list":
            return f"[{', '.join(map(repr, self.items))}]"
        if self.kind == "comp":
            return f"[for {self.body[0]}, {self.body[1]} in {self.body[2]!r}: {self.body[3]!r} if {self.body[4]!r}]"
        return f"{self.kind}:{self.name or self.text}"


_TOKEN_RE = re.compile(
    r"\s*(?:"
    r"([A-Za-z_][\w.]*)"  # 1 identifier / dotted reference
    r"|(!=|==|=>|[!()\[\],:{}])"  # 2 punctuation
    r")"
)


def hcl_parse(expr: str) -> Read["HclNode"]:
    """One expression as a tree, or PARSE when it cannot be tokenised at all.

    The recogniser above this module then declines to match a shape it does not
    model — that is `_parse` returning a node it does not recognise, not a read
    failure. Only text the tokeniser cannot get through is a reason here, and it
    is the one thing the parse refuses.
    """
    node = _parse(expr)
    if node is None:
        return Read(reason=Reason.PARSE, detail=expr[:60])
    return Read(value=node)


def _collect_non_literal_tokens(node: HclNode, out: set[str]) -> None:
    if node.kind == "ref":
        out.add(node.name)
    elif node.kind == "call":
        if node.name != "toset":
            out.add(node.name)
        for arg in node.args:
            _collect_non_literal_tokens(arg, out)
    elif node.kind == "list":
        for item in node.items:
            _collect_non_literal_tokens(item, out)
    elif node.kind == "comp" and node.body is not None:
        _, _, iterated, value, cond = node.body
        _collect_non_literal_tokens(iterated, out)
        _collect_non_literal_tokens(value, out)
        if cond is not None:
            _collect_non_literal_tokens(cond, out)


def hcl_string_list(expr: str) -> Read[tuple[str, ...]]:
    """Read `[ "..." ]` or `toset([ "..." ])` into raw inner string literals.

    Returns `Read(value=...)` only when every element is a quoted string literal with no extra
    expression wrapper. Any other valid expression returns `Reason.UNRECOGNISED` naming the
    unexpected reference/call tokens in `detail`; unparseable text returns `Reason.PARSE`.
    """
    parsed = hcl_parse(expr)
    if not parsed.ok or parsed.value is None:
        return Read(reason=parsed.reason, detail=parsed.detail)
    node = parsed.value
    target = (
        node.args[0]
        if node.kind == "call" and node.name == "toset" and len(node.args) == 1
        else node
    )
    if target.kind == "list" and all(item.kind == "string" for item in target.items):
        return Read(value=tuple(item.text[1:-1] for item in target.items))
    tokens: set[str] = set()
    _collect_non_literal_tokens(node, tokens)
    detail = ", ".join(sorted(tokens)) if tokens else expr.strip()[:40]
    return Read(reason=Reason.UNRECOGNISED, detail=detail)


def _parse(expr: str):
    """Parse one HCL expression into an `HclNode`, or None when it cannot be tokenised."""
    tokens: list[tuple[str, str]] = []
    pos, n = 0, len(expr)
    while pos < n:
        while pos < n and expr[pos].isspace():
            pos += 1
        if pos >= n:
            break
        if expr[pos] == '"':
            end, closed = _scan_quoted_string(expr, pos)
            if not closed:
                return None
            tokens.append(("str", expr[pos:end]))
            pos = end
            continue
        m = _TOKEN_RE.match(expr, pos)
        if not m or m.end() == pos:
            return None
        if m.group(1):
            tokens.append(("id", m.group(1)))
        else:
            tokens.append(("p", m.group(2)))
        pos = m.end()

    idx = 0

    def peek():
        return tokens[idx] if idx < len(tokens) else (None, None)

    def take(kind=None, value=None):
        nonlocal idx
        k, v = peek()
        if k is None or (kind and k != kind) or (value and v != value):
            return None
        idx += 1
        return v

    def parse_expr() -> HclNode | None:
        nonlocal idx
        if take("p", "!"):
            inner = parse_expr()
            return HclNode("call", "!", (inner,) if inner else (), text="!") if inner else None
        k, v = peek()
        if k == "str":
            idx += 1
            return HclNode("string", text=v)
        if k == "p" and v == "[":
            return parse_list_or_comp()
        if k == "p" and v == "(":
            idx += 1
            inner = parse_expr()
            return inner if take("p", ")") else None
        if k == "id":
            idx += 1
            if peek() == ("p", "("):
                idx += 1
                args = []
                if peek() == ("p", ")"):
                    idx += 1
                    return HclNode("call", v, args, text=v)
                while True:
                    a = parse_expr()
                    if a is None:
                        return None
                    args.append(a)
                    if take("p", ","):
                        if peek() == ("p", ")"):  # trailing comma
                            idx += 1
                            return HclNode("call", v, args, text=v)
                        continue
                    return HclNode("call", v, args, text=v) if take("p", ")") else None
            return HclNode("ref", v, text=v)
        return None

    def parse_list_or_comp() -> HclNode | None:
        nonlocal idx
        idx += 1  # the `[`
        # `[for k, v in X : EXPR]` / `[for k, v in X : EXPR if COND]`
        if peek() == ("id", "for"):
            idx += 1
            names = []
            while True:
                n = take("id")
                if n is None:
                    return None
                names.append(n)
                if take("p", ","):
                    continue
                break
            if take("id") != "in":
                return None
            iterated = parse_expr()
            if iterated is None or not take("p", ":"):
                return None
            value = parse_expr()
            if value is None:
                return None
            cond = None
            if peek() == ("id", "if"):
                idx += 1
                cond = parse_expr()
                if cond is None:
                    return None
            if not take("p", "]"):
                return None
            key = names[0] if len(names) == 2 else ""
            val = names[-1]
            return HclNode("comp", body=(key, val, iterated, value, cond))
        items = []
        if take("p", "]"):
            return HclNode("list", items=items)
        while True:
            it = parse_expr()
            if it is None:
                return None
            items.append(it)
            if take("p", ","):
                if take("p", "]"):  # trailing comma
                    return HclNode("list", items=items)
                continue
            return HclNode("list", items=items) if take("p", "]") else None

    node = parse_expr()
    if node is None or idx != len(tokens):
        return None
    return node
