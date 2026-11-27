#!/usr/bin/env python3
"""The Cloudflare Model: Terraform's Gate Class derivation, as data.

TEXT IN, A MODEL OUT — and nothing else. `read(locals_text, zone)` takes the bytes of
`terraform/cloudflare/locals.tf`, strips the comments, and answers what the file says
Terraform will enforce on each of the two Cloudflare surfaces, plus every reason it
could not read a piece (#404). It opens no file, names no path, holds no `Finding`,
writes no sentence, and imports nothing but the standard library and `tfread`.

WHY THIS MODULE EXISTS. Check 18 used to BE this model: five module-level tables, a
hand-written HCL expression reader, a composition recogniser, four dataclasses and
thirteen functions inside a 947-line region of `checks.py`, for one numbered invariant.
Its interface was those tables, so a caller had to join `composed` / `filters` / `extras`
by hand — and the two #333 reproductions (a set compared as empty because it could not be
read; `setunion` → `setsubtract` inverting a surface) both lived in that joining. This is
the extraction #398 made for check 17, applied to its sibling; the comment that said so
was already in the file ("the reader is check 17's, one level up").

WHAT IT ANSWERS: PLACEMENT, NOT ATTRIBUTES. The caller's question is not "what does
`bypass_host_list` contain?" but "is this hostname on the zone WAF's skip, behind an
Access application, or unknowable?" — so the interface is that question. The two
surfaces are the domain's own nouns (CONTEXT.md "Gate Class", ADR-0020 §9); the
`locals` attributes that spell them are the module's business.

    model = cfmodel.read(text, "example.com")
    model.placement(cfmodel.Surface.WAF_SKIP, "native", host="spine.example.com")
    # PRESENT | ABSENT | UNKNOWABLE

THE LATTICE, stated once because it is the whole safety argument:

    not knowable                -> UNKNOWABLE   the composition is not the modelled shape
    host in handwritten         -> PRESENT      a hand-written name is on the surface
    filter.keeps(gate_class)    -> PRESENT
    handwritten is None         -> UNKNOWABLE   the set might name this host
    otherwise                   -> ABSENT

An unmodelled COMPOSITION dominates hand-written membership, on purpose: an operator the
model refuses can *subtract* the exceptions (`setunion` → `setsubtract` is #333's A8
reproduction, where every hand-written Access exception silently left the surface), so a
name written by hand is not known to survive it. That ordering is the difference between
"not enforced" and "unknown", and only the second is honest.

AN ABSENT SET IS NEVER AN EMPTY ONE. `handwritten` is `frozenset()` only when the file
writes `toset([])` — a real, readable, empty set. A set whose shape was refused, or an
attribute that is not there at all, is `None`. Comparing a surface as if it were empty
when nobody read it is the finding-free inversion this module exists to make
unrepresentable.

REASONS OUT, WORDING IN THE CHECK. `Problem` carries `reason`, the `locals` attribute
(`where`), the token worth quoting (`met`) and — for the polarity finding — the negation
the file writes. It never carries a sentence, a file name or a `[edge]` label: check 18
owns all sixteen messages and quotes `met` itself. `tfread.Reason` is deliberately NOT
widened into this vocabulary — those five describe the SHAPE OF TEXT, these describe the
SHAPE OF A DERIVATION, and check 17's reader must not learn what a Cloudflare surface is.

ONE EDIT, ONE FINDING. A composition problem is not reported for an attribute that
already has a more specific one (a dropped input, a literal member, a dangling reference);
the surface is still unknowable, so the comparison places nothing on it. This rule used to
be implemented by parsing the CHECK's own report text (`f.msg.split("`")[1]` — checks.py,
until #404); here it is a set of attribute names, and no sentence is read.

WHAT IT DOES NOT DECIDE: which Gate Class a row SHOULD have, which surface a class belongs
on (the caller's `requested_by`, from the Row Schema), what a row or a route says, what a
finding reads like, or whether the renderers in `access.tf` / `waf.tf` actually emit one
object per member — the model reads the derivation, and a green comparison is not a claim
about the Terraform that consumes it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from typing import Iterator

import tfread


class Reason(Enum):
    """Why one piece of the derivation is not what the model reads. Never a sentence.

    The caller owns the label, the file name and the wording; this module owns only
    which of these sixteen things happened, plus the token worth quoting.
    """

    NO_LOCALS_BLOCK = "no_locals_block"  # no top-level `locals { … }` in the text
    UNBALANCED_LOCALS = "unbalanced_locals"  # the block's braces never close
    UNREADABLE_LOCALS_BODY = "unreadable_locals_body"  # a body this reader cannot attribute
    INPUT_ABSENT = "input_absent"  # a `local.` the reconstruction models is not declared
    INPUT_DROPPED = "input_dropped"  # a declared attribute stopped naming an input token
    DANGLING_LOCAL = "dangling_local"  # reads a `local.` this block never declares
    EXCEPTION_SET_ABSENT = "exception_set_absent"  # a hand-written exception set is gone
    EXCEPTION_MEMBER_UNRESOLVED = "exception_member_unresolved"  # a literal nothing expands
    EXCEPTION_MEMBER_WILDCARD = "exception_member_wildcard"  # `*` / `*.` — the retired gate
    EXCEPTION_MEMBER_OUTSIDE_ZONE = "exception_member_outside_zone"  # not a name in the zone
    EXCEPTION_SHAPE_UNMODELLED = "exception_shape_unmodelled"  # not `toset(["…", …])`
    DERIVED_MEMBER_UNRESOLVED = "derived_member_unresolved"  # a literal in a derived set
    DERIVED_MEMBER_LITERAL = "derived_member_literal"  # a zone name TYPED into a derived set
    SET_SHAPE_UNMODELLED = "set_shape_unmodelled"  # not the composition this model reads
    NO_CLASS_FILTER = "no_class_filter"  # `contains([], …)`: a filter naming no class
    POLARITY_INVERTED = "polarity_inverted"  # the written negation is not the declared one


class Surface(Enum):
    """The two Cloudflare surfaces `locals.tf` derives (ADR-0020 §9). Nothing else."""

    ACCESS_APPLICATION = "access-application"  # the Edge Gate: one per `gated`/`sso` name
    WAF_SKIP = "waf-skip"  # the zone WAF's do-not-challenge rule (native/machine)


class Placement(Enum):
    """Where ONE surface holds ONE hostname, as far as the file says."""

    PRESENT = "present"
    ABSENT = "absent"
    UNKNOWABLE = "unknowable"  # the file does not let this check place it


@dataclass(frozen=True)
class Problem:
    """One thing the model could not read, and the pieces the caller's sentence needs.

    `where` is the `locals` attribute the problem is about ("" for the block itself).
    `met` is what the reader met, as raw tokens: the tokens an expression stopped naming,
    the `local.` it reads, the literal it could not expand, the callee it met where the
    model expected another, or — for a shape that did not tokenise — its first 40 chars.
    The caller decides how to quote them; `negated` is set only by `POLARITY_INVERTED`,
    where the polarity AS WRITTEN is the fact worth reporting.
    """

    reason: Reason
    where: str = ""
    met: tuple[str, ...] = ()
    negated: bool | None = None


@dataclass(frozen=True)
class ClassFilter:
    """The Gate Class filter one route comprehension keeps, AS THE FILE WRITES IT.

    Neither polarity is "right" here: `bypass_hosts` keeps the classes it names,
    `gated_hosts` keeps their complement, and the model reports either as written. The
    comparison's judgement — that the two belong to the surfaces they belong to — is the
    caller's, because it is a fact about the Gate Class and not about the expression.
    """

    classes: frozenset[str]
    negated: bool

    def keeps(self, gate_class: str) -> bool:
        """True when the comprehension's `if` admits a route whose owner's class is this."""
        return (gate_class in self.classes) != self.negated


@dataclass(frozen=True)
class SurfaceModel:
    """One Cloudflare surface: what the file says, and whether it says it at all."""

    surface: Surface
    attribute: str  # the hand-written exception set that feeds it
    handwritten: frozenset[str] | None  # None: absent, or a shape the model refused
    filter: ClassFilter | None  # None: the composition is not the modelled one
    knowable: bool  # the surface's whole composition is the modelled shape


@dataclass(frozen=True)
class CfModel:
    """The derivation as data: what could not be read, and the two surfaces."""

    problems: tuple[Problem, ...]  # in the order check 18 reports them
    surfaces: tuple[SurfaceModel, ...]  # exactly two, in Surface declaration order

    def surface(self, which: Surface) -> SurfaceModel:
        for model in self.surfaces:
            if model.surface is which:
                return model
        raise KeyError(which)  # unreachable: both members are always present

    def placement(self, which: Surface, gate_class: str, *, host: str) -> Placement:
        """Where `which` holds `host`, given the Gate Class of the row that owns it.

        The whole safety argument is this function's order (see the module docstring):
        an unmodelled composition wins over hand-written membership, because the
        operator that was refused can subtract it.
        """
        model = self.surface(which)
        if not model.knowable or model.filter is None:
            return Placement.UNKNOWABLE
        if model.handwritten is not None and host in model.handwritten:
            return Placement.PRESENT
        if model.filter.keeps(gate_class):
            return Placement.PRESENT
        if model.handwritten is None:
            return Placement.UNKNOWABLE
        return Placement.ABSENT


# ---------------------------------------------------------------- declarations
# The three facts the derivation is built from, one table each. These are the whole of
# "what this module knows about this file": a surface is a name, a kind of set and — for
# a derived one — the composition and the polarity the Gate Class requires of it.

# The inputs the reconstruction models, each with the tokens that prove the file still
# reads the same input. Change `app_hosts`'s glob, or stop merging the pivot's rows into
# `gate_class`, and the comparison below would describe a root that no longer exists —
# silently, in the direction that reads as a pass.
#
# `bypass_hosts`, `bypass_host_list` and `gated_hosts` are NOT here, and that is the one
# subtraction this extraction makes (#404): each used to be asserted by its tokens
# appearing in its own expression, while the composition recogniser proves the same claim
# structurally and strictly stronger. Two mechanisms for one claim could only ever produce
# a second finding for one edit.
INPUTS: dict[str, tuple[str, ...]] = {
    "app_rows": ("clusters/home/app-registry.yaml",),
    "infra_rows": ("clusters/home/infra-pivot.yaml",),
    "app_hosts": ('fileset("${local.repo}/apps"', "*/httproute.yaml"),
    "infra_hosts": ('fileset("${local.repo}/infrastructure"', "*/httproute.yaml"),
    "gate_class": ("local.app_rows", "local.infra_rows", "row.edge"),
    "all_route_hosts": ("local.app_hosts", "local.infra_hosts"),
}

# The hand-written exception sets, each feeding exactly one surface. Legitimate because a
# non-HTTP tunnel origin and an R2 custom domain have no HTTPRoute, hence no row, hence no
# derivation that could reach them — which is also why they are INPUTS to both sides of
# the comparison and never a second opinion about a name the rows classify.
EXCEPTION_SETS: dict[str, Surface] = {
    "extra_gated_hosts": Surface.ACCESS_APPLICATION,
    "extra_bypass_hosts": Surface.WAF_SKIP,
}

# The sets Terraform actually enforces, each with the surface it renders and the polarity
# its Gate Class requires (ADR-0020 §9: the WAF skip IS the native/machine class; the
# Access application is everything else).
DERIVED_SETS: dict[str, tuple[Surface, bool]] = {
    "bypass_hosts": (Surface.WAF_SKIP, False),
    "bypass_host_list": (Surface.WAF_SKIP, False),
    "gated_hosts": (Surface.ACCESS_APPLICATION, True),
}

# The exception-set shape, as tokens outside its string literals: `toset([...])` around a
# comma-separated list of literals, and nothing else. A `var.`/`local.` reference, another
# function or a bare identifier is a piece whose members this reader cannot see, and the
# literals beside it are NOT the set — reading them as if they were is how a hand-written
# exemption of a row's own hostname went green (the #333 review).
EXCEPTION_LIST_RE = re.compile(
    r"^toset\(\s*\[\s*\]\s*\)$|^(?:toset\(\s*)?\[\s*(?:\"(?:[^\"\\]|\\.)*\"\s*,?\s*)+\](?:\s*\)?$)"
)
HCL_OUTSIDE_STRINGS_RE = re.compile(r'"(?:[^"\\]|\\.)*"|([^\"]+)')
HCL_INTERPOLATION_RE = re.compile(r"\$\{([^{}]*)\}")
HCL_LOCAL_REF_RE = re.compile(r"\blocal\.([A-Za-z_]\w*)")


def _problem(reason: Reason, where: str = "", met: tuple[str, ...] = (), negated=None) -> Problem:
    return Problem(reason, where, met, negated)


def _empty(problems: list[Problem]) -> CfModel:
    """A model that knows nothing — what a text without a readable `locals` block answers."""
    return CfModel(
        problems=tuple(problems),
        surfaces=(
            SurfaceModel(Surface.ACCESS_APPLICATION, "extra_gated_hosts", None, None, False),
            SurfaceModel(Surface.WAF_SKIP, "extra_bypass_hosts", None, None, False),
        ),
    )


# ------------------------------------------------------------- the file's own text
def _expand(literal: str, zone: str) -> str | None:
    """One HCL literal with `${var.zone_name}` spliced in, or None.

    Every exception-set entry is written with the zone interpolated, so the comparison
    needs the zone's VALUE — handed in by the caller, read from `variables.tf`'s own
    default the same way check 17 reads `cluster_name`. Any other interpolation
    (`${var.other}`) is unresolvable here and answered with None: the alternative is a
    set that silently omits the name.
    """
    text = HCL_INTERPOLATION_RE.sub(
        lambda m: zone if m.group(1).strip() == "var.zone_name" else m.group(0), literal
    )
    return None if "${" in text else text


def _in_zone(name: str, zone: str) -> bool:
    """True when `name` is the zone itself or a name inside it."""
    return name == zone or name.endswith("." + zone)


def _members(attrs: dict[str, str], name: str, zone: str, require_zone: bool) -> Iterator[tuple[str | None, str]]:
    """(hostname, raw-literal) per string in `attrs[name]`, expanded against `zone`.

    `(None, raw)` for a literal this reader cannot resolve. `require_zone` separates the
    two kinds of expression that carry hostnames: an exception SET is nothing but zone
    hostnames, so a literal that is not one is the finding itself (a typo exempts
    nothing); a DERIVED set also carries class names (`contains(["native", "machine"], …)`),
    so only zone hostnames are members there.
    """
    expr = attrs.get(name)
    if expr is None:
        return
    for literal in tfread.hcl_string_literals(expr):
        resolved = _expand(literal, zone)
        if resolved is None:
            yield None, literal
        elif not require_zone or _in_zone(resolved, zone):
            yield resolved, literal


def _exception_shape(expr: str) -> tuple[str, ...] | None:
    """The tokens that make `expr` something other than a literal list, or None.

    Read CLOSED: the expression must be nothing but `toset(["…", …])`, and every token
    outside the literals must be one of `toset`, `[`, `]`, `,`. What comes back is the
    first pieces that are none of those — the repair is either to inline the names or to
    teach the model the new shape, and a reader needs to know WHICH piece to start from.
    Empty but present (`toset([])`) is NOT a problem: that is a real, readable, empty set.
    """
    stripped = expr.strip()
    if EXCEPTION_LIST_RE.match(stripped):
        return None
    outside = "".join(m.group(1) or "" for m in HCL_OUTSIDE_STRINGS_RE.finditer(stripped))
    residue = sorted({token for token in re.split(r"[\s,\[\]()]+", outside) if token and token != "toset"})
    return tuple(residue) if residue else (stripped[:40],)


# ------------------------------------------------------- the composition model
# A tiny HCL EXPRESSION read, and the composition it models.
#
# WHY A PARSER RATHER THAN REGEXES. Asserting that references still APPEAR in an
# attribute's text is a provenance check, not a semantics one:
# `setunion(…, local.extra_gated_hosts)` → `setsubtract(…, local.extra_gated_hosts)` keeps
# every token and inverts the surface (every hand-written exception silently drops out);
# `setunion` → `setintersection` on `bypass_host_list` turns the WAF skip into the
# intersection of a route-derived set with a non-route exception set — the empty set — so
# every native/machine name is challenged, the 2026-10-30 outage reached by editing an
# operator instead of a filter. Both were reproduced on the real `locals.tf` with the gate
# GREEN (#333 review, A8). A reader that turns the expression into structure can tell them
# apart; this one RECOGNISES only the structures the file uses — `setunion`, `toset`,
# `flatten`, `sort`, `tolist`, one `for … if` comprehension filtered on
# `contains([...], lookup(...))`, and `local.`/`var.` references — and answers "not
# modelled" for everything else. A handful of shapes, refused loudly.
#
#   bypass_hosts      toset(flatten([for owner, hosts in local.all_route_hosts : hosts
#                                  if contains([C…], lookup(local.gate_class, owner, ""))]))
#   gated_hosts       setunion(toset(flatten([for owner, hosts in local.all_route_hosts :
#                                  hosts if !contains([C…], lookup(local.gate_class, owner, ""))])),
#                            local.extra_gated_hosts)
#   bypass_host_list  sort(tolist(setunion(local.bypass_hosts, local.extra_bypass_hosts)))
#
# `local.all_route_hosts`, `local.gate_class` and `local.extra_*` are themselves derived
# (INPUTS asserts their inputs), so the model stops at the reference: it checks THAT the
# composition reads them, not what they compute — one level, because that is the level an
# operator swap lives at.


def _is_call(node, name: str, arity: int | None = None) -> bool:
    return (
        node is not None
        and node.kind == "call"
        and node.name == name
        and (arity is None or len(node.args) == arity)
    )


def _is_ref(node, name: str) -> bool:
    return node is not None and node.kind == "ref" and node.name == name


def _met(node) -> str:
    """The piece to name when a node is not the one the model expected."""
    return (node.name or node.kind) if node is not None else ""


def _class_filter(node, negated: bool):
    """Match `contains([c…], lookup(local.gate_class, <var>, ""))`, under `!` or not.

    Returns (matched, classes_read). The class LIST is read, not judged: which classes a
    surface keeps is the comparison's question, answered per host against the rows (a
    filter narrowed to `["native"]` reports the `machine` names it challenges, which says
    more than a refusal would). What is judged HERE is the lookup: a filter that does not
    place a route under its owner's ROW (`lookup(local.gate_class, owner, "")`) is not the
    class filter at all.
    """
    if negated:
        if not (_is_call(node, "!") and len(node.args) == 1):
            return False, ()
        node = node.args[0]
    elif _is_call(node, "!"):
        return False, ()
    if not _is_call(node, "contains", 2):
        return False, ()
    lst, lookup = node.args
    if lst.kind != "list" or not _is_call(lookup, "lookup", 3):
        return False, ()
    if not (_is_ref(lookup.args[0], "local.gate_class") and lookup.args[1].kind == "ref"):
        return False, ()
    if not (lookup.args[2].kind == "string" and lookup.args[2].text == '""'):
        return False, ()
    if any(it.kind != "string" for it in lst.items):
        return False, ()
    return True, tuple(it.text[1:-1] for it in lst.items)


def _route_comprehension(node, negated: bool | None = None):
    """Match `toset(flatten([for owner, hosts in local.all_route_hosts : hosts if FILTER]))`.

    The comprehension's key may be named anything; its VALUE must be the ranged value
    (`hosts`) and the thing ranged must be `local.all_route_hosts`, because that is the
    map keyed by route OWNER — the one place a hostname is placed under a row. The filter
    is the class filter; `negated` pins which polarity when given, and None accepts either
    and reports the one found. Returns `(matched, classes_read, negated_read)`.
    """
    if not (_is_call(node, "toset", 1) and _is_call(node.args[0], "flatten", 1)):
        return False, (), False
    comp = node.args[0].args[0]
    if comp is None or comp.kind != "comp":
        return False, (), False
    key, val, iterated, value, cond = comp.body
    if not (_is_ref(iterated, "local.all_route_hosts") and _is_ref(value, val) and key):
        return False, (), False
    if cond is None:
        return False, (), False
    for polarity in ((negated,) if negated is not None else (False, True)):
        matched, read = _class_filter(cond, negated=polarity)
        if matched:
            return True, read, polarity
    return False, (), False


def _composition_problem(name: str, expr: str, node) -> tuple[str, ...] | None:
    """The tokens that make `name`'s expression not the composition the model reads, or None.

    The three shapes are matched in full; a mismatch anywhere is the same answer, carrying
    the CALLEE that was met where the model expected another one — the piece a reader has
    to look at first. Text that did not even tokenise is unmodelled too, and carries its
    own first 40 characters.
    """
    if node is None:
        return (expr.strip()[:40],)
    if name == "bypass_hosts":
        return None if _route_comprehension(node)[0] else (_met(node),)
    if name == "gated_hosts":
        if not _is_call(node, "setunion", 2):
            return (_met(node),)
        # Either polarity is the modelled SHAPE; which one `gated_hosts` keeps is the
        # comparison's judgement (the polarity finding, and every host it moves).
        if not _route_comprehension(node.args[0])[0]:
            return (_met(node.args[0]),)
        if not _is_ref(node.args[1], "local.extra_gated_hosts"):
            return (_met(node.args[1]),)
        return None
    if name == "bypass_host_list":
        if not (_is_call(node, "sort", 1) and _is_call(node.args[0], "tolist", 1)):
            return (_met(node),)
        union = node.args[0].args[0]
        if not _is_call(union, "setunion", 2):
            return (_met(union),)
        first, second = union.args
        if not (_is_ref(first, "local.bypass_hosts") and _is_ref(second, "local.extra_bypass_hosts")):
            return (", ".join(_met(a) for a in (first, second)),)
        return None
    return (_met(node),)


def _read_filter(expr: str) -> ClassFilter | None:
    """The class filter a derived set's comprehension keeps, or None if it is not one."""
    node = tfread.hcl_parse(expr).value
    if node is None:
        return None
    # The comprehension is the whole expression for `bypass_hosts` and the FIRST argument
    # of `gated_hosts`' union; `bypass_host_list` carries none (it reads two sets).
    for candidate in (node, node.args[0] if _is_call(node, "setunion", 2) else None):
        matched, read, negated = _route_comprehension(candidate)
        if matched:
            return ClassFilter(frozenset(read), negated)
    return None


# ------------------------------------------------------------------------- read
def read(locals_text: str, zone: str | None) -> CfModel:
    """The derivation `locals_text` states, and every reason it could not be read.

    Total: any string, any zone (None included), never raises, no filesystem. `zone` is
    None when the caller could not read `variables.tf` — the half that expands hostnames
    is then unknowable, while the input and reference assertions still run, because they
    judge the root rather than a name.
    """
    problems: list[Problem] = []
    text = tfread.hcl_without_comments(locals_text)
    body = tfread.hcl_locals_body(text)
    if body.reason is tfread.Reason.ABSENT:
        return _empty([_problem(Reason.NO_LOCALS_BLOCK)])
    if body.reason is tfread.Reason.UNBALANCED:
        return _empty([_problem(Reason.UNBALANCED_LOCALS)])
    attrs_read = tfread.hcl_locals_attrs(body.value)
    if not attrs_read.ok:
        return _empty([_problem(Reason.UNREADABLE_LOCALS_BODY, met=(attrs_read.detail,))])
    attrs = attrs_read.value

    # -- the derivation's inputs, asserted rather than assumed --------------
    # Absence first, for all NINE names the reconstruction needs: the six inputs' tokens
    # are the weaker half and are not asserted for the three derived sets (the composition
    # proves that structurally, #404) — but a derived attribute that is GONE is not a shape
    # question, and a root that stopped declaring `gated_hosts` would otherwise read as an
    # unmodelled surface with no finding to say why.
    for name, tokens in INPUTS.items():
        expr = attrs.get(name)
        if expr is None:
            problems.append(_problem(Reason.INPUT_ABSENT, where=name))
            continue
        missing = tuple(t for t in tokens if t not in expr)
        if missing:
            problems.append(_problem(Reason.INPUT_DROPPED, where=name, met=missing))
    for name in DERIVED_SETS:
        if name not in attrs:
            problems.append(_problem(Reason.INPUT_ABSENT, where=name))

    # A reference to a local the block does not declare is a root that cannot plan — and,
    # worse for this model, a set whose members are unknowable.
    reported: set[str] = set()  # attributes that already have a more specific problem
    for name, expr in attrs.items():
        for ref in sorted(set(HCL_LOCAL_REF_RE.findall(expr))):
            if ref not in attrs:
                problems.append(_problem(Reason.DANGLING_LOCAL, where=name, met=(ref,)))
                reported.add(name)

    # What each surface's hand-written half says. Kept separate from the problems so a
    # refused set stays None rather than arriving as an empty one.
    handwritten: dict[str, frozenset[str] | None] = {}

    if zone is not None:
        # -- the hand-written exception sets: legitimate INPUTS --------------
        for name in EXCEPTION_SETS:
            if name not in attrs:
                problems.append(_problem(Reason.EXCEPTION_SET_ABSENT, where=name))
                reported.add(name)
                continue
            usable: set[str] = set()
            for host, raw in _members(attrs, name, zone, require_zone=False):
                if host is None:
                    problems.append(_problem(Reason.EXCEPTION_MEMBER_UNRESOLVED, where=name, met=(raw,)))
                    continue
                if host == "*" or host.startswith("*."):
                    problems.append(_problem(Reason.EXCEPTION_MEMBER_WILDCARD, where=name, met=(host,)))
                    continue
                if not _in_zone(host, zone):
                    problems.append(_problem(Reason.EXCEPTION_MEMBER_OUTSIDE_ZONE, where=name, met=(host,)))
                    continue
                usable.add(host)
            # FAIL CLOSED on the set's SHAPE: an expression that is not the modelled
            # `toset([...])` is left OUT of the comparison entirely rather than emptied.
            # A literal that IS in the list but does not resolve (`${var.other}`) is a
            # different thing: one reported member of an otherwise readable list, and the
            # rest of that list is still compared.
            shape = _exception_shape(attrs[name])
            if shape is not None:
                problems.append(_problem(Reason.EXCEPTION_SHAPE_UNMODELLED, where=name, met=shape))
                reported.add(name)
                continue
            handwritten[name] = frozenset(usable)

        # -- a hand-written member of a DERIVED set -------------------------
        for name in DERIVED_SETS:
            for host, raw in _members(attrs, name, zone, require_zone=True):
                if host is None:
                    problems.append(_problem(Reason.DERIVED_MEMBER_UNRESOLVED, where=name, met=(raw,)))
                    reported.add(name)
                    continue
                problems.append(_problem(Reason.DERIVED_MEMBER_LITERAL, where=name, met=(host,)))
                reported.add(name)

    # -- how the enforced sets are COMPOSED, and what each filter keeps -----
    # A set built by an operator this model does not read is unknowable, and its refusal
    # is the whole answer for that surface. One edit, one finding: a set whose input,
    # reference or literal membership is already reported does not get the composition's
    # refusal as well — it is still unmodelled, so the comparison places nothing on it.
    #
    # None of this runs without a zone, and that is not an oversight: every question below
    # is about a SET OF HOSTNAMES, so a caller that could not read the zone has already
    # reported the reason and gets exactly what today's check reports — the input and
    # reference assertions, which judge the root rather than a name.
    composed: dict[str, bool] = {}
    filters: dict[str, ClassFilter] = {}
    if zone is not None:
        for name in DERIVED_SETS:
            expr = attrs.get(name)
            if expr is None:
                continue  # a missing name is `INPUT_ABSENT`'s business, above
            problem = _composition_problem(name, expr, tfread.hcl_parse(expr).value)
            composed[name] = problem is None
            if problem is not None:
                if name not in reported:
                    problems.append(_problem(Reason.SET_SHAPE_UNMODELLED, where=name, met=problem))
                continue
            read_filter = _read_filter(expr)
            if read_filter is not None:
                filters[name] = read_filter

        # Then the polarity, which is a judgement rather than a read: `bypass_hosts` KEEPS
        # the classes in its list, `gated_hosts` keeps the ones its `!contains` EXCLUDES.
        # Reading both — rather than assuming one implies the other — is what makes the
        # only interesting drift visible: the filters going out of step leaves a hostname
        # on neither surface, or on both.
        for name, (surface, expects_negated) in DERIVED_SETS.items():
            if surface is Surface.WAF_SKIP and name != "bypass_hosts":
                continue  # `bypass_host_list` carries no filter of its own
            read_filter = filters.get(name)
            if read_filter is None:
                continue  # unmodelled, or no `if` at all: already said about this attribute
            if not read_filter.classes:
                problems.append(_problem(Reason.NO_CLASS_FILTER, where=name))
            elif read_filter.negated != expects_negated:
                problems.append(_problem(Reason.POLARITY_INVERTED, where=name, negated=read_filter.negated))

    def surface_model(which: Surface) -> SurfaceModel:
        attribute = next(a for a, s in EXCEPTION_SETS.items() if s is which)
        derives = "gated_hosts" if which is Surface.ACCESS_APPLICATION else "bypass_hosts"
        # The WAF skip is KNOWN only when both expressions are: `bypass_hosts` derives the
        # route names and `bypass_host_list` is what waf.tf renders, so a refusal on the
        # second leaves the rendered surface unread even though the first was fine.
        keys = ("gated_hosts",) if which is Surface.ACCESS_APPLICATION else ("bypass_hosts", "bypass_host_list")
        knowable = all(composed.get(k) for k in keys)
        return SurfaceModel(
            surface=which,
            attribute=attribute,
            handwritten=handwritten.get(attribute),
            filter=filters.get(derives),
            knowable=knowable,
        )

    return CfModel(
        problems=tuple(problems),
        surfaces=(surface_model(Surface.ACCESS_APPLICATION), surface_model(Surface.WAF_SKIP)),
    )
