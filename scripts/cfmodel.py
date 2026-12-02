#!/usr/bin/env python3
"""The Cloudflare Model: Terraform's Gate Class and Egress Enrollment derivations, as data.

TEXT IN, DIAGNOSTICS OUT — `read(locals_text, variables_text, enroll_text, *, labels=...)`
reads `terraform/cloudflare/locals.tf`, `variables.tf`, and `enroll.tf` into a queryable
`CfModel` (used directly by `scripts/tests/test_gateclass.py`), and `diagnose(..., ask_of=...,
hostnames=...)` runs the full three-surface comparison against what the **App Registry** /
**Infra Pivot** rows ASK for. It opens no file, holds no `Snapshot` or `Finding`, and imports
nothing beyond the standard library and `tfread`.

THE ROW SIDE IS A PORT, not a copy of the registries (#441). `diagnose` used to take
`app_rows`, `pivot_rows`, `route_hosts` and `class_surfaces`, and rebuild
`registered`/`owner_of`/`class_of` from them — a second derivation of `host → owner → row →
Gate Class` beside the one in `checks/gate.py`, and one whose own input (`class_surfaces`) was
the OUTPUT of that derivation handed back in. Now it asks: `ask_of(host)` is a
`Callable[[str], Ask | None]` declared HERE because this model is entitled to state the port
it needs, and `scripts/checks/hostclass.py` satisfies it structurally. The dependency still
runs one way, checks → cfmodel, and neither module imports the other's types.

`hostnames` is a second parameter rather than something `ask_of` could give: a callable
answers about ONE hostname and cannot be enumerated, and the comparison has to visit the
candidate set (every routed name, plus each surface's hand-written exceptions) exactly once.
It is the caller's answer to "which names is there anything to ask about", which is
`hostclass.HostClasses.hosts()`.

WHAT IT ANSWERS: PLACEMENT, NOT ATTRIBUTES. Callers (`checks.cloudflare_sets` and
`scripts/tests/test_gateclass.py`) ask whether a hostname sits on the zone WAF's skip,
behind an Access application, on the enrollment gate, or is unknowable:

    model = cfmodel.read(locals_text, variables_text, enroll_text)
    model.placement(cfmodel.Surface.WAF_SKIP, "native", host="spine.example.com")
    # PRESENT | ABSENT | UNKNOWABLE
    model.placement(cfmodel.Surface.ENROLL, "native", host="spine.example.com", enroll=True)

THE THREE SURFACES ARE NOT THREE COPIES OF ONE THING. The Access application and the WAF
skip are a partition of the four Gate Classes with a hand-written exception set beside each.
The enrollment surface (ADR-0047 D9) is neither: it is derived from ONE ROW FIELD
(`enroll:`, legal on `edge: native` only) and has no exception set at all, so the filter it
is read through is a different kind (`EnrollFilter`, which keeps a row field) and the class
argument `placement` takes is inert for it.

THE LATTICE, stated once because it is the whole safety argument:

    not knowable                -> UNKNOWABLE   the composition is not the modelled shape
    host in handwritten         -> PRESENT      a hand-written name is on the surface
    filter.keeps(...)           -> PRESENT      the class, or the row field, is kept
    the row field was not given -> UNKNOWABLE   only on the enrollment surface
    a hand-written set is absent-> UNKNOWABLE   the set might name this host
    otherwise                   -> ABSENT

An unmodelled COMPOSITION dominates hand-written membership, on purpose: an operator the
model refuses can subtract the exceptions (`setunion` -> `setsubtract`), so a name written
by hand is not known to survive it. And an absent set (`None`) is never folded into `toset([])`.
The one surface with NO hand-written set says so in `SurfaceModel.attribute` being `None`:
there the filter's answer is final, because nothing else in the file could name the host.
"""

from __future__ import annotations

import re
from dataclasses import asdict
from dataclasses import dataclass
from enum import Enum
from typing import Callable
from typing import Collection
from typing import Iterator
from typing import Protocol

import tfread


class Surface(Enum):
    """The three Cloudflare surfaces `locals.tf` derives (ADR-0020 §9, ADR-0047 D9)."""

    ACCESS_APPLICATION = "access-application"  # the Edge Gate: one per `gated`/`sso` name
    WAF_SKIP = "waf-skip"  # the zone WAF's do-not-challenge rule (native/machine)
    ENROLL = "enroll"  # the enrollment gate: the route hostnames of rows saying `enroll: true`


class Placement(Enum):
    """Where ONE surface holds ONE hostname, as far as the file says."""

    PRESENT = "present"
    ABSENT = "absent"
    UNKNOWABLE = "unknowable"  # the file does not let this check place it


@dataclass(frozen=True)
class Ask:
    """What ONE hostname's owning row asks of the three surfaces — the row side of the comparison.

    `klass` is the row's `edge:` value AS WRITTEN, which is why it may be None: a route-bearing
    row that declares no `edge:` is an `Ask` with no class rather than no answer, because the
    canary and disagreement messages below name the owning row whatever its class is — an
    `ask_of` that answered None there would lose the message, and the absence is a finding
    the check that owns the row reports (see `checks/hostclass.py`).

    `surfaces` is what that class asks for, read off BOTH table columns, so a class that
    wanted both a WAF skip and an Access application is one dataclass away instead of being
    unrepresentable. `enroll` is the ROW FIELD as the comparison needs it: true only on an App
    Registry row saying `enroll: true`, because Terraform derives `local.enrolled_hosts` from
    `local.app_rows` alone (ADR-0047 D1).
    """

    owner: str
    klass: str | None
    surfaces: frozenset[Surface]
    enroll: bool


class AskOf(Protocol):
    """The port `diagnose` asks through: what one hostname's owning row asks of the surfaces.

    Declared by the CONSUMER (#441 Q13). `scripts/checks/hostclass.py` satisfies it
    structurally — `HostClasses.ask_of` — so no import is needed in either direction, and a
    case can pass a two-line function instead of building a repository snapshot.
    """

    def __call__(self, host: str) -> Ask | None: ...


@dataclass(frozen=True)
class CfLabels:
    """Caller-supplied file labels inserted into diagnostic messages."""

    locals_file: str = "locals.tf"
    variables_file: str = "variables.tf"
    access_tf: str = "access.tf"
    waf_tf: str = "waf.tf"
    enroll_tf: str = "enroll.tf"


@dataclass(frozen=True)
class Diagnostic:
    """One thing the model could not read, already formatted for callers."""

    subject: str
    message: str
    blocks_compare: bool = False


@dataclass(frozen=True)
class ClassFilter:
    """The Gate Class filter one route comprehension keeps, AS THE FILE WRITES IT."""

    classes: frozenset[str]
    negated: bool

    def keeps(self, gate_class: str) -> bool:
        """True when the comprehension's `if` admits a route whose owner's class is this."""
        return (gate_class in self.classes) != self.negated


@dataclass(frozen=True)
class EnrollFilter:
    """The ROW FIELD filter a route comprehension keeps, AS THE FILE WRITES IT.

    Deliberately not a `ClassFilter` with an invented class: enrollment is a property of one
    row (`enroll: true`, ADR-0047 D9) and the file filters on that field, so there is no set
    of class names that would answer the same question. A sum type is the honest shape — it
    is also what stops `placement` from asking a row-field filter about a Gate Class and
    getting a plausible boolean back.
    """

    negated: bool

    def keeps(self, enroll: bool) -> bool:
        """True when the comprehension's `if` admits a route whose row says `enroll:` this."""
        return enroll != self.negated


Filter = ClassFilter | EnrollFilter


class FilterKind(Enum):
    """What a derived set's comprehension filters on — the one thing the surfaces differ in."""

    GATE_CLASS = "gate-class"  # contains([...], lookup(local.gate_class, owner, ""))
    ENROLL_FIELD = "enroll-field"  # lookup(local.enroll_rows, owner, false)


class Shape(Enum):
    """How a set's expression must be BUILT — one recogniser per member (`_SHAPES`)."""

    ROUTE_COMPREHENSION = "route-comprehension"  # toset(flatten([for … : hosts if FILTER]))
    COMPREHENSION_PLUS = "comprehension-plus"  # setunion(<that>, local.<exception set>)
    SORTED_UNION = "sorted-union"  # sort(tolist(setunion(local.<a>, local.<b>)))


@dataclass(frozen=True)
class SetSpec:
    """ONE set `locals.tf` declares, with everything the model says about it.

    `SETS` below is the whole surface vocabulary, and this is the row shape that keeps it
    one: adding a set is a row here — plus a recogniser in `_SHAPES` only when it is built
    in a way no other set is. It used to be three switches (the composition, the polarity
    sentence and the "what it feeds" sentence), each needing the new name in three places.

    `filter` is `None` for a HAND-WRITTEN exception set: a literal is an input, not a
    comprehension, so there is no filter to read and no polarity to judge. `parts` names the
    `local.` references the shape must mention (`local.extra_gated_hosts`; the two halves of
    the rendered `bypass_host_list`). `polarity` is why the modelled polarity is the right
    one — what a flipped filter earns, in one sentence, with no switch reading it.
    """

    surface: Surface
    feeds: str  # what this set feeds, with the CfLabels field names as {placeholders}
    filter: FilterKind | None = None  # None: hand-written, so no comprehension to read
    negated: bool = False  # the polarity the modelled shape writes, under `!` or not
    shape: Shape | None = None  # None: built as a literal list, which `_exception_shape` judges
    parts: tuple[str, ...] = ()  # the `local.` names the shape must reference
    modelled: str = ""  # the exact expression, quoted when the shape is refused
    polarity: str = ""  # why this polarity is the one the surface needs


@dataclass(frozen=True)
class SurfaceModel:
    """One Cloudflare surface: what the file says, and whether it says it at all."""

    surface: Surface
    attribute: str | None  # the hand-written exception set that feeds it; None: there is none
    handwritten: frozenset[str] | None  # None: absent, or a shape the model refused
    filter: Filter | None  # None: the composition is not the modelled one
    knowable: bool  # the surface's whole composition is the modelled shape


@dataclass(frozen=True)
class CfModel:
    """The derivation as data: self-formatted diagnostics and one model per surface."""

    diagnostics: tuple[Diagnostic, ...]  # in the order check 18 reports them
    surfaces: tuple[SurfaceModel, ...]  # one per Surface, in declaration order
    zone: str | None = None
    canary_host: str | None = None

    @property
    def ok(self) -> bool:
        return not self.diagnostics

    @property
    def comparable(self) -> bool:
        """True when the `locals` block itself was readable."""
        return not any(d.blocks_compare for d in self.diagnostics)

    def surface(self, which: Surface) -> SurfaceModel:
        for model in self.surfaces:
            if model.surface is which:
                return model
        raise KeyError(which)  # unreachable: every member is always present

    def placement(
        self, which: Surface, gate_class: str, *, host: str, enroll: bool | None = None
    ) -> Placement:
        """Where `which` holds `host`, given the row that owns it.

        `gate_class` is that row's `edge:` value; `enroll` is that row's `enroll:` field, and
        only the enrollment surface asks for it (ADR-0047 D9 — the field is per row, so a
        class cannot answer it, and a caller that does not pass it gets UNKNOWABLE rather
        than a placement guessed from a class the file never read).
        """
        model = self.surface(which)
        if not model.knowable or model.filter is None:
            return Placement.UNKNOWABLE
        if model.handwritten is not None and host in model.handwritten:
            return Placement.PRESENT
        if isinstance(model.filter, EnrollFilter):
            if enroll is None:
                return Placement.UNKNOWABLE
            keeps = model.filter.keeps(enroll)
        else:
            keeps = model.filter.keeps(gate_class)
        if keeps:
            return Placement.PRESENT
        if model.attribute is not None and model.handwritten is None:
            # The surface HAS a hand-written set and it could not be read: it might name this
            # host. A surface with none (the enrollment one) has nothing else that could, so
            # the filter's answer stands.
            return Placement.UNKNOWABLE
        return Placement.ABSENT


INPUTS: dict[str, tuple[str, ...]] = {
    "app_rows": ("clusters/home/app-registry.yaml",),
    "infra_rows": ("clusters/home/infra-pivot.yaml",),
    "app_hosts": ('fileset("${local.repo}/apps"', "*/httproute.yaml"),
    "infra_hosts": ('fileset("${local.repo}/infrastructure"', "*/httproute.yaml"),
    "gate_class": ("local.app_rows", "local.infra_rows", "row.edge"),
    "enroll_rows": ("local.app_rows", "row.enroll"),
    "all_route_hosts": ("local.app_hosts", "local.infra_hosts"),
}

# THE TABLE. Every set this model knows, in DIAGNOSTIC order: the derived sets first (in
# the order `read()` reports them), then the hand-written exception sets, because a finding
# about a derivation is more specific than the one about a literal beside it.
#
# Order is load-bearing in one place beyond reporting: `SURFACE_SETS` takes a surface's
# FIRST derived set to be the one whose comprehension IS its filter, which is why
# `bypass_hosts` precedes the `bypass_host_list` rendered from it.
SETS: dict[str, SetSpec] = {
    "bypass_hosts": SetSpec(
        Surface.WAF_SKIP,
        feeds="the route-derived half of the WAF skip",
        filter=FilterKind.GATE_CLASS,
        shape=Shape.ROUTE_COMPREHENSION,
        modelled=(
            "`toset(flatten([for owner, hosts in local.all_route_hosts : hosts if "
            'contains(["native", "machine"], lookup(local.gate_class, owner, ""))]))`'
        ),
        polarity="bypass_hosts KEEPS its native/machine classes",
    ),
    "bypass_host_list": SetSpec(
        Surface.WAF_SKIP,
        feeds="the zone WAF skip rule in {waf_tf}",
        filter=FilterKind.GATE_CLASS,
        shape=Shape.SORTED_UNION,
        parts=("local.bypass_hosts", "local.extra_bypass_hosts"),
        modelled="`sort(tolist(setunion(local.bypass_hosts, local.extra_bypass_hosts)))`",
        polarity="bypass_host_list KEEPS the classes its `bypass_hosts` call keeps",
    ),
    "gated_hosts": SetSpec(
        Surface.ACCESS_APPLICATION,
        feeds="the Access applications in {access_tf}",
        filter=FilterKind.GATE_CLASS,
        negated=True,
        shape=Shape.COMPREHENSION_PLUS,
        parts=("local.extra_gated_hosts",),
        modelled=(
            "`setunion(toset(flatten([for owner, hosts in local.all_route_hosts : hosts if "
            '!contains(["native", "machine"], lookup(local.gate_class, owner, ""))])), '
            "local.extra_gated_hosts)`"
        ),
        polarity="gated_hosts is the COMPLEMENT of the native/machine filter",
    ),
    "enrolled_hosts": SetSpec(
        Surface.ENROLL,
        feeds="the enrollment gate (ADR-0047 D1)",
        filter=FilterKind.ENROLL_FIELD,
        shape=Shape.ROUTE_COMPREHENSION,
        modelled=(
            "`toset(flatten([for owner, hosts in local.all_route_hosts : hosts if "
            "lookup(local.enroll_rows, owner, false)]))`"
        ),
        polarity="enrolled_hosts KEEPS the rows that say `enroll: true`",
    ),
    "extra_gated_hosts": SetSpec(Surface.ACCESS_APPLICATION, feeds="the Access applications in {access_tf}"),
    "extra_bypass_hosts": SetSpec(Surface.WAF_SKIP, feeds="the zone WAF skip rule in {waf_tf}"),
}

# Two views of the one table, because the two halves are asked different questions: a
# derived set has a composition and a filter, an exception set has neither.
DERIVED_SETS: dict[str, SetSpec] = {name: spec for name, spec in SETS.items() if spec.filter is not None}
EXCEPTION_SETS: dict[str, Surface] = {name: spec.surface for name, spec in SETS.items() if spec.filter is None}

# What each surface is composed of: every set listed must be the modelled shape for that
# surface to be knowable, and the FIRST is the one whose comprehension is its filter.
SURFACE_SETS: dict[Surface, tuple[str, ...]] = {
    which: tuple(name for name, spec in DERIVED_SETS.items() if spec.surface is which) for which in Surface
}

HCL_INTERPOLATION_RE = re.compile(r"\$\{([^{}]*)\}")
HCL_LOCAL_REF_RE = re.compile(r"\blocal\.([A-Za-z_]\w*)")


def _feeds(name: str, labels: CfLabels) -> str:
    """What the set feeds, with the caller's file labels spliced into the row's sentence."""
    return SETS[name].feeds.format(**asdict(labels))


def _exception_attribute(which: Surface) -> str | None:
    """The hand-written set a surface is fed by, or None for a surface that has none."""
    return next((attr for attr, surface in EXCEPTION_SETS.items() if surface is which), None)


def _empty(
    diagnostics: list[Diagnostic],
    *,
    zone: str | None = None,
    canary_host: str | None = None,
) -> CfModel:
    """A model that knows nothing — what a text without a readable `locals` block answers."""
    return CfModel(
        diagnostics=tuple(diagnostics),
        surfaces=tuple(
            SurfaceModel(which, _exception_attribute(which), None, None, False) for which in Surface
        ),
        zone=zone,
        canary_host=canary_host,
    )


def _expand(literal: str, zone: str) -> str | None:
    """One HCL literal with `${var.zone_name}` spliced in, or None."""
    text = HCL_INTERPOLATION_RE.sub(
        lambda m: zone if m.group(1).strip() == "var.zone_name" else m.group(0), literal
    )
    return None if "${" in text else text


def _in_zone(name: str, zone: str) -> bool:
    """True when `name` is the zone itself or a name inside it."""
    return name == zone or name.endswith("." + zone)


def _members(attrs: dict[str, str], name: str, zone: str, require_zone: bool) -> Iterator[tuple[str | None, str]]:
    """(hostname, raw-literal) per string in `attrs[name]`, expanded against `zone`."""
    expr = attrs.get(name)
    if expr is None:
        return
    for literal in tfread.hcl_string_literals(expr):
        resolved = _expand(literal, zone)
        if resolved is None:
            yield None, literal
        elif not require_zone or _in_zone(resolved, zone):
            yield resolved, literal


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
    """Match `contains([c…], lookup(local.gate_class, <var>, ""))`, under `!` or not."""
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


def _enroll_filter(node, negated: bool) -> bool:
    """Match `lookup(local.enroll_rows, <var>, false)`, under `!` or not.

    The row-field twin of `_class_filter`, and it is a different question, not a relabelled
    one: the default is `false` (a row that says nothing has not enrolled), and the map is
    `local.enroll_rows` — the per-row field, projected once in the file. Anything else is not
    this shape, and refusing it is what keeps an unread derivation out of the compared sets.
    """
    if negated:
        if not (_is_call(node, "!") and len(node.args) == 1):
            return False
        node = node.args[0]
    elif _is_call(node, "!"):
        return False
    if not _is_call(node, "lookup", 3):
        return False
    table, owner, default = node.args
    return (
        _is_ref(table, "local.enroll_rows") and owner.kind == "ref" and _is_ref(default, "false")
    )


def _matching_filter(cond, kind: FilterKind, negated: bool) -> Filter | None:
    """The filter `cond` writes, when it is the kind this surface is modelled with."""
    if kind is FilterKind.ENROLL_FIELD:
        return EnrollFilter(negated) if _enroll_filter(cond, negated=negated) else None
    matched, classes = _class_filter(cond, negated=negated)
    return ClassFilter(frozenset(classes), negated) if matched else None


def _route_comprehension(node, kind: FilterKind):
    """Match `toset(flatten([for owner, hosts in local.all_route_hosts : hosts if FILTER]))`.

    `kind` is the filter this set must be built with — a Gate Class filter or the enrollment
    row field — so a set written with the other surface's filter is refused here rather than
    read as its own (the two would otherwise answer each other's questions with a plausible
    boolean).
    """
    if not (_is_call(node, "toset", 1) and _is_call(node.args[0], "flatten", 1)):
        return None
    comp = node.args[0].args[0]
    if comp is None or comp.kind != "comp":
        return None
    key, val, iterated, value, cond = comp.body
    if not (_is_ref(iterated, "local.all_route_hosts") and _is_ref(value, val) and key):
        return None
    if cond is None:
        return None
    for polarity in (False, True):
        read = _matching_filter(cond, kind, polarity)
        if read is not None:
            return read
    return None


def _comprehension(node, spec: SetSpec) -> str | None:
    """`toset(flatten([for owner, hosts in local.all_route_hosts : hosts if FILTER]))`."""
    return None if _route_comprehension(node, spec.filter) is not None else _met(node)


def _comprehension_plus(node, spec: SetSpec) -> str | None:
    """That comprehension, unioned with the surface's hand-written exception set."""
    if not _is_call(node, "setunion", 2):
        return _met(node)
    problem = _comprehension(node.args[0], spec)
    if problem is not None:
        return problem
    return None if _is_ref(node.args[1], spec.parts[0]) else _met(node.args[1])


def _sorted_union(node, spec: SetSpec) -> str | None:
    """`sort(tolist(setunion(local.<a>, local.<b>)))` — two sets rendered as ONE ordered string."""
    if not (_is_call(node, "sort", 1) and _is_call(node.args[0], "tolist", 1)):
        return _met(node)
    union = node.args[0].args[0]
    if not _is_call(union, "setunion", 2):
        return _met(union)
    first, second = union.args
    if not (_is_ref(first, spec.parts[0]) and _is_ref(second, spec.parts[1])):
        return ", ".join(_met(a) for a in (first, second))
    return None


# One recogniser per `Shape`, so a new set is a row in `SETS` — and a new recogniser here
# only when it is built in a way no other set is.
_SHAPES: dict[Shape, Callable[[object, SetSpec], str | None]] = {
    Shape.ROUTE_COMPREHENSION: _comprehension,
    Shape.COMPREHENSION_PLUS: _comprehension_plus,
    Shape.SORTED_UNION: _sorted_union,
}


def _composition_problem(name: str, expr: str, node) -> str | None:
    """The token that makes `name`'s expression not the composition the model reads, or None."""
    spec = SETS[name]
    if spec.shape is None:
        return None  # a hand-written set's shape is `_exception_shape`'s question, not this one
    if node is None:
        return expr.strip()[:40]
    return _SHAPES[spec.shape](node, spec)


def _read_filter(name: str, expr: str) -> Filter | None:
    """The filter a derived set's comprehension keeps, or None if it is not the modelled one."""
    node = tfread.hcl_parse(expr).value
    if node is None:
        return None
    kind = DERIVED_SETS[name].filter
    for candidate in (node, node.args[0] if _is_call(node, "setunion", 2) else None):
        read = _route_comprehension(candidate, kind)
        if read is not None:
            return read
    return None


def _read_zone(variables_text: str, labels: CfLabels, out: list[Diagnostic]) -> str | None:
    """Read `variable "zone_name"` default from `variables.tf` text, appending diagnostics on failure."""
    at = labels.variables_file
    read_val = tfread.quoted_default(tfread.hcl_without_comments(variables_text), "zone_name")
    cannot = "check 18 cannot expand the hostnames the Cloudflare sets are built from"
    if read_val.reason is tfread.Reason.ABSENT:
        out.append(
            Diagnostic(
                "zone_name",
                f'{at}: no `variable "zone_name"` block — check 18 cannot expand the '
                f"${{var.zone_name}} every exception-set entry is written with",
            )
        )
        return None
    if read_val.reason is tfread.Reason.EMPTY:
        out.append(
            Diagnostic(
                "zone_name",
                f"{at}: zone_name's default is empty — every hostname this check compares "
                f"would then be a bare `.` suffix",
            )
        )
        return None
    if not read_val.ok:
        msg = (
            f"{at}: zone_name's default is {read_val.detail}, not a quoted string — {cannot}"
            if read_val.reason is tfread.Reason.UNRECOGNISED
            else f'{at}: `variable "zone_name"` braces do not balance — {cannot}'
        )
        out.append(Diagnostic("zone_name", msg))
        return None
    return read_val.value


_ENROLL_GATE_REF = "enroll-gate"
_CANARY_REF = "list-canary"
_APEX_REF = "b715e81d17864490ad906e9843c6d98d"
_ENROLL_LIST_INTERP = '${join(" ", [for h in local.enrolled_host_list : format("%q", h)])}'
_ENROLL_GATE_EXPR = (
    f"(http.host in {{{_ENROLL_LIST_INTERP}}} and not ip.src in $my_vps)"
)
_CANARY_HOST_RE = re.compile(r'http\.host\s+eq\s+"([^"\\]*(?:\\.[^"\\]*)*)"')


def _is_sorted_enrolled_list(expr: str) -> bool:
    """True when `expr` parses as `sort(tolist(local.enrolled_hosts))`."""
    parsed = tfread.hcl_parse(expr)
    if not parsed.ok or parsed.value is None:
        return False
    node = parsed.value
    return (
        _is_call(node, "sort", 1)
        and _is_call(node.args[0], "tolist", 1)
        and _is_ref(node.args[0].args[0], "local.enrolled_hosts")
    )


def _rule_target_expr(rule_attrs: dict[str, str]) -> tuple[str | None, str | None]:
    """Return `(status_code, target_url_expression)` from a redirect rule's `action_parameters`."""
    status_read = tfread.hcl_get(rule_attrs, "action_parameters", "from_value", "status_code")
    status = status_read.value.strip() or None if status_read.ok and status_read.value else None
    expr_read = tfread.hcl_get(rule_attrs, "action_parameters", "from_value", "target_url", "expression")
    if not expr_read.ok or not expr_read.value:
        return status, None
    tpl = tfread.hcl_template(expr_read.value)
    return status, tpl.value if tpl.ok else None


def _read_enroll(
    enroll_text: str,
    locals_attrs: dict[str, str] | None,
    zone: str | None,
    labels: CfLabels,
    out: list[Diagnostic],
) -> tuple[bool, str | None]:
    """Validate `enroll.tf` and its `locals.tf` wiring; return `(enroll_knowable, canary_host)`."""
    at_locals = labels.locals_file
    at_enroll = labels.enroll_tf
    knowable = True
    canary_host: str | None = None

    if locals_attrs is not None:
        sorted_expr = locals_attrs.get("enrolled_host_list")
        if sorted_expr is None:
            out.append(
                Diagnostic(
                    "enrolled_host_list",
                    f"{at_locals}: no `enrolled_host_list` — {at_enroll} renders the gate rule "
                    f"from the sorted list rather than an unordered `toset`",
                )
            )
            knowable = False
        elif not _is_sorted_enrolled_list(sorted_expr):
            out.append(
                Diagnostic(
                    "enrolled_host_list",
                    f"{at_locals}: `enrolled_host_list` must be `sort(tolist(local.enrolled_hosts))` — "
                    f"an unsorted or differently derived list rewrites the gate expression or moves "
                    f"what {at_enroll} enforces",
                )
            )
            knowable = False

        page_raw = locals_attrs.get("enroll_page")
        page_val = tfread.unquote(page_raw) if page_raw is not None else None
        if page_val is None or (
            zone is not None and _expand(page_val, zone) != f"enroll.{zone}"
        ):
            out.append(
                Diagnostic(
                    "enroll_page",
                    f'{at_locals}: `enroll_page` must be `"enroll.${{var.zone_name}}"` — '
                    f"{at_enroll} redirects un-enrolled requests and the canary there",
                )
            )

    stripped = tfread.hcl_without_comments(enroll_text)
    ruleset_read = tfread.hcl_resource_body(stripped, "cloudflare_ruleset", "zone_redirect")
    if not ruleset_read.ok or ruleset_read.value is None:
        why = (
            "braces do not balance"
            if ruleset_read.reason is tfread.Reason.UNBALANCED
            else "block is missing"
        )
        out.append(
            Diagnostic(
                "enroll_ruleset",
                f'{at_enroll}: `resource "cloudflare_ruleset" "zone_redirect"` {why} — '
                f"cannot verify the Enroll Gate redirect rules (ADR-0047 D1)",
            )
        )
        return False, None

    ruleset_attrs_read = tfread.hcl_locals_attrs(ruleset_read.value)
    if not ruleset_attrs_read.ok or ruleset_attrs_read.value is None:
        out.append(
            Diagnostic(
                "enroll_ruleset",
                f"{at_enroll}: `zone_redirect` body is not a shape this reader can attribute",
            )
        )
        return False, None
    ruleset_attrs = ruleset_attrs_read.value

    if tfread.unquote(ruleset_attrs.get("phase", "")) != "http_request_dynamic_redirect":
        out.append(
            Diagnostic(
                "enroll_ruleset",
                f"{at_enroll}: `zone_redirect` phase must be `http_request_dynamic_redirect` (ADR-0047 D1)",
            )
        )
        knowable = False

    rules_expr = ruleset_attrs.get("rules")
    if not rules_expr:
        out.append(
            Diagnostic(
                "enroll_rules",
                f"{at_enroll}: `zone_redirect` declares no `rules` — missing the Enroll Gate, "
                f"canary, and adopted apex redirect",
            )
        )
        return False, None

    rules_read = tfread.hcl_objects(rules_expr)
    if not rules_read.ok or rules_read.value is None:
        msg = (
            "unbalanced rule block in `rules`"
            if rules_read.reason is tfread.Reason.UNBALANCED
            else "a rule block in `rules` could not be read"
        )
        out.append(Diagnostic("enroll_rules", f"{at_enroll}: {msg}"))
        return False, None

    rules_by_ref: dict[str, dict[str, str]] = {}
    for parsed_rule in rules_read.value:
        ref = tfread.unquote(parsed_rule.get("ref", ""))
        if ref:
            rules_by_ref[ref] = parsed_rule

    gate = rules_by_ref.get(_ENROLL_GATE_REF)
    if gate is None:
        out.append(
            Diagnostic(
                "enroll_gate",
                f"{at_enroll}: missing rule `{_ENROLL_GATE_REF}` — the Enroll Gate redirect "
                f"is absent (ADR-0047 D1)",
            )
        )
        knowable = False
    else:
        expr_tpl = tfread.hcl_template(gate.get("expression", ""))
        expr_val = expr_tpl.value if expr_tpl.ok else None
        status, target_expr = _rule_target_expr(gate)
        if not expr_val:
            out.append(
                Diagnostic(
                    "enroll_gate",
                    f"{at_enroll}: `{_ENROLL_GATE_REF}` has an unreadable `expression`",
                )
            )
            knowable = False
        else:
            normalized = " ".join(expr_val.split())
            if "not ip.src in $my_vps" not in normalized:
                out.append(
                    Diagnostic(
                        "enroll_gate",
                        f"{at_enroll}: `{_ENROLL_GATE_REF}` must keep `not ip.src in $my_vps` — "
                        f"dropping the Exemption List escape hatch causes self-lockout (ADR-0047 D8)",
                    )
                )
                knowable = False
            elif normalized != _ENROLL_GATE_EXPR:
                out.append(
                    Diagnostic(
                        "enroll_gate",
                        f"{at_enroll}: `{_ENROLL_GATE_REF}` expression must render "
                        f"`local.enrolled_host_list` via `{_ENROLL_GATE_EXPR}` — a literal host or "
                        f"unsorted `local.enrolled_hosts` drifts from the rows",
                    )
                )
                knowable = False
        if tfread.unquote(gate.get("action", "")) != "redirect" or gate.get("enabled", "").strip() == "false":
            out.append(
                Diagnostic(
                    "enroll_gate",
                    f"{at_enroll}: `{_ENROLL_GATE_REF}` must be an enabled `redirect` rule",
                )
            )
        if status != "302" or not target_expr or "local.enroll_page" not in target_expr or "http.host" not in target_expr:
            out.append(
                Diagnostic(
                    "enroll_gate",
                    f"{at_enroll}: `{_ENROLL_GATE_REF}` must 302-redirect to `${{local.enroll_page}}/?next=` + `http.host`",
                )
            )

    canary = rules_by_ref.get(_CANARY_REF)
    if canary is None:
        out.append(
            Diagnostic(
                "enroll_canary",
                f"{at_enroll}: missing rule `{_CANARY_REF}` — `mise run enroll-canary` probes "
                f"whether each PoP resolves `$my_vps` against this rule (ADR-0047)",
            )
        )
    else:
        c_expr_tpl = tfread.hcl_template(canary.get("expression", ""))
        c_expr = c_expr_tpl.value if c_expr_tpl.ok else None
        _c_status, c_target = _rule_target_expr(canary)
        if not c_expr or "not ip.src in $my_vps" not in c_expr:
            out.append(
                Diagnostic(
                    "enroll_canary",
                    f"{at_enroll}: `{_CANARY_REF}` must check `not ip.src in $my_vps`",
                )
            )
        else:
            host_match = _CANARY_HOST_RE.search(c_expr)
            if not host_match:
                out.append(
                    Diagnostic(
                        "enroll_canary",
                        f"{at_enroll}: `{_CANARY_REF}` must match a single `http.host eq \"...\"` probe hostname",
                    )
                )
            elif zone is not None:
                canary_host = _expand(host_match.group(1), zone)
        if not c_target or "local.enroll_page" not in c_target:
            out.append(
                Diagnostic(
                    "enroll_canary",
                    f"{at_enroll}: `{_CANARY_REF}` target_url must redirect to `local.enroll_page`",
                )
            )

    apex = rules_by_ref.get(_APEX_REF)
    if apex is None:
        out.append(
            Diagnostic(
                "enroll_adopted",
                f"{at_enroll}: missing adopted dashboard rule `{_APEX_REF}` — dropping it deletes "
                f"the apex-to-www 301 redirect",
            )
        )
    else:
        a_expr_tpl = tfread.hcl_template(apex.get("expression", ""))
        a_expr = a_expr_tpl.value if a_expr_tpl.ok else ""
        a_status, a_target = _rule_target_expr(apex)
        expected_www = f"www.{zone}/$${{1}}" if zone is not None else "www."
        if (
            a_status != "301"
            or "http.request.full_uri wildcard" not in a_expr
            or not a_target
            or "wildcard_replace(" not in a_target
            or expected_www not in a_target
        ):
            out.append(
                Diagnostic(
                    "enroll_adopted",
                    f"{at_enroll}: adopted rule `{_APEX_REF}` must preserve the 301 apex-to-www wildcard redirect",
                )
            )

    return knowable, canary_host


def _surface_model(
    which: Surface,
    handwritten: dict[str, frozenset[str] | None],
    filters: dict[str, Filter],
    composed: dict[str, bool],
    *,
    enroll_knowable: bool = True,
) -> SurfaceModel:
    """One surface, composed from the sets the declaration says feed it."""
    keys = SURFACE_SETS[which]
    attribute = _exception_attribute(which)
    knowable = all(composed.get(key) for key in keys)
    if which is Surface.ENROLL:
        knowable = knowable and enroll_knowable
    return SurfaceModel(
        surface=which,
        attribute=attribute,
        handwritten=handwritten.get(attribute) if attribute is not None else None,
        filter=filters.get(keys[0]),
        knowable=knowable,
    )


def read(
    locals_text: str,
    variables_text: str | None = None,
    enroll_text: str | None = None,
    *,
    zone: str | None = None,
    labels: CfLabels = CfLabels(),
) -> CfModel:
    """The derivations in `locals.tf`, `variables.tf`, and `enroll.tf`, with diagnostics."""
    at = labels.locals_file
    diagnostics: list[Diagnostic] = []
    if variables_text is not None:
        zone = _read_zone(variables_text, labels, diagnostics)

    text = tfread.hcl_without_comments(locals_text)
    body = tfread.hcl_locals_body(text)
    if body.reason is tfread.Reason.ABSENT:
        diagnostics.append(
            Diagnostic(
                "",
                f"{at}: no `locals {{ ... }}` block — the Gate Class derivation "
                f"(all three Cloudflare surfaces, ADR-0020/ADR-0047) is not in this file any "
                f"more, so there is nothing to compare the rows against",
                blocks_compare=True,
            )
        )
        return _empty(diagnostics, zone=zone)
    if body.reason is tfread.Reason.UNBALANCED:
        diagnostics.append(
            Diagnostic(
                "",
                f"{at}: the `locals` block's braces do not balance — refusing to "
                f"compare against a half-read derivation",
                blocks_compare=True,
            )
        )
        return _empty(diagnostics, zone=zone)
    attrs_read = tfread.hcl_locals_attrs(body.value)
    if not attrs_read.ok:
        diagnostics.append(
            Diagnostic(
                "",
                f"{at}: the `locals` body is not a shape this reader can "
                f"attribute — fix the shape or teach check 18 (the reader is check 17's, one "
                f"level up: it accepts multi-line expressions, not heredocs)",
                blocks_compare=True,
            )
        )
        return _empty(diagnostics, zone=zone)
    attrs = attrs_read.value

    for name, tokens in INPUTS.items():
        expr = attrs.get(name)
        if expr is None:
            diagnostics.append(
                Diagnostic(
                    name,
                    f"{at}: the locals block declares no `{name}` — check 18 "
                    f"reconstructs the Gate Class derivation from these names, so one going away "
                    f"silently disables the comparison",
                )
            )
            continue
        missing = [t for t in tokens if t not in expr]
        if missing:
            diagnostics.append(
                Diagnostic(
                    name,
                    f"{at}: `{name}` no longer names {missing} — check 18 models "
                    f"this derivation, and a root that stopped reading that input would make the "
                    f"comparison describe a derivation that no longer exists (teach the check the "
                    f"new shape rather than leaving the old one green)",
                )
            )
    for name in DERIVED_SETS:
        if name not in attrs:
            diagnostics.append(
                Diagnostic(
                    name,
                    f"{at}: the locals block declares no `{name}` — check 18 "
                    f"reconstructs the Gate Class derivation from these names, so one going away "
                    f"silently disables the comparison",
                )
            )

    reported: set[str] = set()
    for name, expr in attrs.items():
        for ref in sorted(set(HCL_LOCAL_REF_RE.findall(expr))):
            if ref not in attrs:
                diagnostics.append(
                    Diagnostic(
                        name,
                        f"{at}: `{name}` reads local.{ref}, which this block "
                        f"does not declare — `terraform plan` fails on it, and the hostname set "
                        f"it feeds is unknowable offline",
                    )
                )
                reported.add(name)

    handwritten: dict[str, frozenset[str] | None] = {}

    if zone is not None:
        for name in EXCEPTION_SETS:
            if name not in attrs:
                diagnostics.append(
                    Diagnostic(
                        name,
                        f"{at}: no `{name}` — the hand-written exception set "
                        f"{_feeds(name, labels)} is fed by is gone, so every name no "
                        f"derivation can reach (the non-HTTP tunnel origin, the R2 custom domain — "
                        f'CONTEXT.md "Gate Class") silently loses its exemption',
                    )
                )
                reported.add(name)
                continue
            usable: set[str] = set()
            for host, raw in _members(attrs, name, zone, require_zone=False):
                if host is None:
                    diagnostics.append(
                        Diagnostic(
                            name,
                            f"{at}: {name} names {raw!r}, which check 18 cannot "
                            f"resolve — only ${{var.zone_name}} is expanded (from its default in "
                            f"{labels.variables_file}), so this entry's hostname is unknowable and "
                            f"the comparison would silently omit it",
                        )
                    )
                    continue
                if host == "*" or host.startswith("*."):
                    diagnostics.append(
                        Diagnostic(
                            name,
                            f"{at}: {name} contains the wildcard {host!r} — that "
                            f"exempts every name in the zone, which is the wildcard gate ADR-0020 "
                            f"retired (it also caught Cloudflare-edge names this repo cannot "
                            f"classify). Name the origins individually",
                        )
                    )
                    continue
                if not _in_zone(host, zone):
                    diagnostics.append(
                        Diagnostic(
                            name,
                            f"{at}: {name} contains {host!r}, which is not a "
                            f"hostname in {zone} — the tunnel serves no such name, so the entry "
                            f"exempts nothing and only a plan diff would ever say so",
                        )
                    )
                    continue
                usable.add(host)
            shape_read = tfread.hcl_string_list(attrs[name])
            if not shape_read.ok:
                quotes = repr(shape_read.detail)
                diagnostics.append(
                    Diagnostic(
                        name,
                        f"{at}: `{name}` — this shape is not modelled: check 18 reads an "
                        f'exception set as `toset(["<name>.${{var.zone_name}}", …])` and nothing '
                        f"else, and this expression also has {quotes}, whose members it cannot see "
                        f"(a variable default is never compared against a row, a `local.` is a "
                        f"derivation). The set is NOT compared, on purpose: reading the literals "
                        f"beside it as if they were the whole set is how a hand-written exemption of "
                        f"a row's own hostname went green (#333 review). Inline the names, or teach "
                        f"check 18 the new shape",
                    )
                )
                reported.add(name)
                continue
            handwritten[name] = frozenset(usable)

        for name in DERIVED_SETS:
            for host, raw in _members(attrs, name, zone, require_zone=True):
                if host is None:
                    diagnostics.append(
                        Diagnostic(
                            name,
                            f"{at}: `{name}` names {raw!r}, which check 18 cannot "
                            f"resolve — a set whose member is unknowable is not compared, so it is "
                            f"reported rather than skipped",
                        )
                    )
                    reported.add(name)
                    continue
                diagnostics.append(
                    Diagnostic(
                        name,
                        f"{at}: `{name}` ({_feeds(name, labels)}) names {host} LITERALLY, so "
                        f"Terraform enforces a name the rows do not derive — that set is built from "
                        f"references (the rows, the routes, the two extra_* sets), and a hand-written "
                        f"member is the per-name tunnel allowlist coming back (ADR-0020): add the row, "
                        f"or add the name to extra_gated_hosts/extra_bypass_hosts with a comment "
                        f"saying why no derivation reaches it",
                    )
                )
                reported.add(name)

    composed: dict[str, bool] = {}
    filters: dict[str, Filter] = {}
    if zone is not None:
        for name in DERIVED_SETS:
            expr = attrs.get(name)
            if expr is None:
                continue
            problem = _composition_problem(name, expr, tfread.hcl_parse(expr).value)
            composed[name] = problem is None
            if problem is not None:
                if name not in reported:
                    diagnostics.append(
                        Diagnostic(
                            name,
                            f"{at}: `{name}` — this shape is not modelled: check 18 models "
                            f"this set as {SETS[name].modelled}, and reads nothing else on purpose — a "
                            f"set composed by an operator it does not model is UNKNOWABLE offline, and "
                            f"comparing it as if it were empty is how a `setunion` → `setsubtract` on "
                            f"`gated_hosts` (every exception silently off the Access surface) and a "
                            f"`setunion` → `setintersection` on `bypass_host_list` (every native/machine name "
                            f"back under the challenge — the 2026-10-30 outage) both stayed green (#333 "
                            f"review). Here the expression has {problem!r} where the modelled shape does not. "
                            f"Teach the check the new shape, or keep the one it models",
                        )
                    )
                continue
            read_filter = _read_filter(name, expr)
            if read_filter is not None:
                filters[name] = read_filter

        for name, derived in DERIVED_SETS.items():
            if SURFACE_SETS[derived.surface][0] != name:
                continue  # only the set whose comprehension IS the surface's filter carries one
            read_filter = filters.get(name)
            if read_filter is None:
                continue
            if isinstance(read_filter, ClassFilter) and not read_filter.classes:
                diagnostics.append(
                    Diagnostic(
                        name,
                        f"{at}: `{name}` carries no `contains([...], …)` Gate Class "
                        f"filter — check 18 cannot read which classes that Cloudflare surface is "
                        f"derived from, so the names it would enforce are unknowable",
                    )
                )
            elif read_filter.negated != derived.negated:
                subject = "class" if isinstance(read_filter, ClassFilter) else "row-field"
                diagnostics.append(
                    Diagnostic(
                        name,
                        f"{at}: `{name}`'s {subject} filter is "
                        f"{'negated' if read_filter.negated else 'not negated'}, but "
                        f"{derived.polarity} "
                        f"(ADR-0020 §9: the WAF skip is the class, the Access application is "
                        f"everything else; ADR-0047 D1: the enrollment set is the opted-in rows) — "
                        f"inverting this is how a whole class, or the whole enrollment, moves to the "
                        f"wrong gate",
                    )
                )

    enroll_knowable, canary_host = (
        _read_enroll(enroll_text, attrs, zone, labels, diagnostics)
        if enroll_text is not None
        else (True, None)
    )

    return CfModel(
        diagnostics=tuple(diagnostics),
        surfaces=tuple(
            _surface_model(
                which,
                handwritten,
                filters,
                composed,
                enroll_knowable=enroll_knowable,
            )
            for which in Surface
        ),
        zone=zone,
        canary_host=canary_host,
    )


def _compare(
    model: CfModel,
    *,
    ask_of: AskOf,
    hostnames: Collection[str],
    labels: CfLabels,
) -> list[str]:
    """Compare a readable `CfModel` against what the rows ASK for, through the `ask_of` port."""
    out: list[str] = []
    access = Surface.ACCESS_APPLICATION
    waf = Surface.WAF_SKIP
    enroll_surf = Surface.ENROLL

    canary = ask_of(model.canary_host) if model.canary_host else None
    if canary is not None:
        out.append(
            f"{labels.enroll_tf}: `list-canary` matches {model.canary_host}, which "
            f"{canary.owner} serves — a canary with blast radius is not a canary"
        )

    want: dict[Surface, set[str]] = {
        which: set(model.surface(which).handwritten or ()) for which in (access, waf)
    }
    asked: dict[str, Ask] = {}
    for host in hostnames:
        ask = ask_of(host)
        if ask is None:
            continue
        asked[host] = ask
        for surface in ask.surfaces:
            want[surface].add(host)

    for side in model.surfaces:
        for host in sorted(side.handwritten or ()):
            ask = ask_of(host)
            if ask is None or ask.klass is None:
                continue
            if side.surface in ask.surfaces:
                continue
            assert side.attribute is not None
            out.append(
                f"{labels.locals_file}: {side.attribute} names {host}, but the row owning that "
                f"route ({ask.owner}) classifies it `{ask.klass}` — an exception is an input for a "
                f"name no derivation can reach (a non-HTTP tunnel origin, an R2 custom "
                f"domain), never a second opinion about a name the rows already classify "
                f'(CONTEXT.md "Gate Class", ADR-0020 §9: {_feeds(side.attribute, labels)})'
            )

    candidates: set[str] = set(hostnames)
    for side in model.surfaces:
        candidates |= set(side.handwritten or ())
    for host in sorted(candidates):
        answer = asked.get(host) or ask_of(host)
        if answer is None or answer.klass is None:
            continue
        edge = answer.klass
        owner = answer.owner
        want_enroll = answer.enroll
        gated = model.placement(access, edge, host=host)
        skipped = model.placement(waf, edge, host=host)
        enrolled = model.placement(enroll_surf, edge, host=host, enroll=want_enroll)
        want_gated, want_skip = host in want[access], host in want[waf]
        disagreement: list[str] = []
        if gated is Placement.PRESENT and not want_gated:
            disagreement.append(
                "Terraform would put an Access application in front of it, but no row "
                "classifies it gated/sso — a browser gate on a name nobody asked to gate"
            )
        if want_gated and gated is Placement.ABSENT:
            disagreement.append(
                "Terraform would leave it EDGE-OPEN although its row says the Edge Gate "
                "applies (gated/sso) — the polarity ADR-0020 inverted, silently"
            )
        if skipped is Placement.PRESENT and not want_skip:
            disagreement.append(
                "Terraform would exempt it from the zone WAF, but no native/machine row and "
                "no hand-written exception accounts for it (ADR-0020 §9)"
            )
        if want_skip and skipped is Placement.ABSENT:
            disagreement.append(
                "Terraform would CHALLENGE it although its row says native/machine — a "
                "client with no browser cannot solve the geo challenge, so that is a 403 "
                "and not a gate (the 2026-10-30 flux-webhook outage)"
            )
        if enrolled is Placement.PRESENT and not want_enroll:
            disagreement.append(
                "Terraform would put it on the Enroll Gate, but its row does not opt in "
                "with `enroll: true` (ADR-0047 D1)"
            )
        if want_enroll and enrolled is Placement.ABSENT:
            disagreement.append(
                "Terraform would leave it off the Enroll Gate although its row declares "
                "`enroll: true` (ADR-0047 D1)"
            )
        if not disagreement:
            continue
        who = f" (row {owner}: edge: {edge})"
        out.append(
            f"{host}{who}: " + "; ".join(disagreement) + f" — the rows and "
            f"{labels.locals_file} must agree across all surfaces (#333, ADR-0047)"
        )
    return out


def compare(
    model: CfModel,
    *,
    ask_of: AskOf,
    hostnames: Collection[str],
    labels: CfLabels = CfLabels(),
) -> tuple[str, ...]:
    """Compare a parsed `CfModel` against what the rows ask for through `ask_of`."""
    out = [d.message for d in model.diagnostics]
    if not model.comparable or model.zone is None:
        return tuple(out)
    out.extend(_compare(model, ask_of=ask_of, hostnames=hostnames, labels=labels))
    return tuple(out)


def diagnose(
    locals_text: str,
    variables_text: str | None = None,
    enroll_text: str | None = None,
    *,
    ask_of: AskOf,
    hostnames: Collection[str],
    zone: str | None = None,
    labels: CfLabels = CfLabels(),
) -> tuple[str, ...]:
    """Read Cloudflare Terraform derivations and compare them against what the rows ask for.

    `ask_of` is the row side, answered by `checks/hostclass.py` in production and by a
    two-line function in a case; `hostnames` is the candidate set that callable cannot
    enumerate. Nothing here reads a registry — the seam is the port.
    """
    model = read(locals_text, variables_text, enroll_text, zone=zone, labels=labels)
    return compare(model, ask_of=ask_of, hostnames=hostnames, labels=labels)
