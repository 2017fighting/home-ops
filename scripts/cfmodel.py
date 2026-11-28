#!/usr/bin/env python3
"""The Cloudflare Model: Terraform's Gate Class derivation, as data.

TEXT IN, A MODEL OUT — `read(locals_text, zone, *, labels=...)` takes the bytes of
`terraform/cloudflare/locals.tf`, strips the comments, and answers what the file says
Terraform will enforce on each of the two Cloudflare surfaces, plus self-formatted
`Diagnostic` entries for everything it could not read. It opens no file, holds no
`Snapshot` or `Finding`, and imports nothing beyond the standard library and `tfread`.

WHAT IT ANSWERS: PLACEMENT, NOT ATTRIBUTES. Callers (`checks.cloudflare_sets` and
`scripts/tests/test_gateclass.py`) ask whether a hostname sits on the zone WAF's skip,
behind an Access application, or is unknowable:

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
model refuses can subtract the exceptions (`setunion` -> `setsubtract`), so a name written
by hand is not known to survive it. And an absent set (`None`) is never folded into `toset([])`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from typing import Iterator

import tfread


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
class CfLabels:
    """Caller-supplied file labels inserted into diagnostic messages."""

    locals_file: str = "locals.tf"
    variables_file: str = "variables.tf"
    access_tf: str = "access.tf"
    waf_tf: str = "waf.tf"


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
class SurfaceModel:
    """One Cloudflare surface: what the file says, and whether it says it at all."""

    surface: Surface
    attribute: str  # the hand-written exception set that feeds it
    handwritten: frozenset[str] | None  # None: absent, or a shape the model refused
    filter: ClassFilter | None  # None: the composition is not the modelled one
    knowable: bool  # the surface's whole composition is the modelled shape


@dataclass(frozen=True)
class CfModel:
    """The derivation as data: self-formatted diagnostics and the two surfaces."""

    diagnostics: tuple[Diagnostic, ...]  # in the order check 18 reports them
    surfaces: tuple[SurfaceModel, ...]  # exactly two, in Surface declaration order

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
        raise KeyError(which)  # unreachable: both members are always present

    def placement(self, which: Surface, gate_class: str, *, host: str) -> Placement:
        """Where `which` holds `host`, given the Gate Class of the row that owns it."""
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


INPUTS: dict[str, tuple[str, ...]] = {
    "app_rows": ("clusters/home/app-registry.yaml",),
    "infra_rows": ("clusters/home/infra-pivot.yaml",),
    "app_hosts": ('fileset("${local.repo}/apps"', "*/httproute.yaml"),
    "infra_hosts": ('fileset("${local.repo}/infrastructure"', "*/httproute.yaml"),
    "gate_class": ("local.app_rows", "local.infra_rows", "row.edge"),
    "all_route_hosts": ("local.app_hosts", "local.infra_hosts"),
}

EXCEPTION_SETS: dict[str, Surface] = {
    "extra_gated_hosts": Surface.ACCESS_APPLICATION,
    "extra_bypass_hosts": Surface.WAF_SKIP,
}

DERIVED_SETS: dict[str, tuple[Surface, bool]] = {
    "bypass_hosts": (Surface.WAF_SKIP, False),
    "bypass_host_list": (Surface.WAF_SKIP, False),
    "gated_hosts": (Surface.ACCESS_APPLICATION, True),
}

_MODELLED_SHAPE: dict[str, str] = {
    "bypass_hosts": (
        "`toset(flatten([for owner, hosts in local.all_route_hosts : hosts if "
        'contains(["native", "machine"], lookup(local.gate_class, owner, ""))]))`'
    ),
    "gated_hosts": (
        "`setunion(toset(flatten([for owner, hosts in local.all_route_hosts : hosts if "
        '!contains(["native", "machine"], lookup(local.gate_class, owner, ""))])), '
        "local.extra_gated_hosts)`"
    ),
    "bypass_host_list": "`sort(tolist(setunion(local.bypass_hosts, local.extra_bypass_hosts)))`",
}

EXCEPTION_LIST_RE = re.compile(
    r"^toset\(\s*\[\s*\]\s*\)$|^(?:toset\(\s*)?\[\s*(?:\"(?:[^\"\\]|\\.)*\"\s*,?\s*)+\](?:\s*\)?$)"
)
HCL_OUTSIDE_STRINGS_RE = re.compile(r'"(?:[^"\\]|\\.)*"|([^\"]+)')
HCL_INTERPOLATION_RE = re.compile(r"\$\{([^{}]*)\}")
HCL_LOCAL_REF_RE = re.compile(r"\blocal\.([A-Za-z_]\w*)")


def _exception_surface(attr: str, labels: CfLabels) -> str:
    if attr == "extra_gated_hosts":
        return f"the Access applications in {labels.access_tf}"
    return f"the zone WAF skip rule in {labels.waf_tf}"


def _derived_surface(attr: str, labels: CfLabels) -> str:
    if attr == "bypass_hosts":
        return "the route-derived half of the WAF skip"
    if attr == "bypass_host_list":
        return f"the zone WAF skip rule in {labels.waf_tf}"
    return f"the Access applications in {labels.access_tf}"


def _empty(diagnostics: list[Diagnostic]) -> CfModel:
    """A model that knows nothing — what a text without a readable `locals` block answers."""
    return CfModel(
        diagnostics=tuple(diagnostics),
        surfaces=(
            SurfaceModel(Surface.ACCESS_APPLICATION, "extra_gated_hosts", None, None, False),
            SurfaceModel(Surface.WAF_SKIP, "extra_bypass_hosts", None, None, False),
        ),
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


def _exception_shape(expr: str) -> tuple[str, ...] | None:
    """The tokens that make `expr` something other than a literal list, or None."""
    stripped = expr.strip()
    if EXCEPTION_LIST_RE.match(stripped):
        return None
    outside = "".join(m.group(1) or "" for m in HCL_OUTSIDE_STRINGS_RE.finditer(stripped))
    residue = sorted({token for token in re.split(r"[\s,\[\]()]+", outside) if token and token != "toset"})
    return tuple(residue) if residue else (stripped[:40],)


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


def _route_comprehension(node, negated: bool | None = None):
    """Match `toset(flatten([for owner, hosts in local.all_route_hosts : hosts if FILTER]))`."""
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


def _composition_problem(name: str, expr: str, node) -> str | None:
    """The token that makes `name`'s expression not the composition the model reads, or None."""
    if node is None:
        return expr.strip()[:40]
    if name == "bypass_hosts":
        return None if _route_comprehension(node)[0] else _met(node)
    if name == "gated_hosts":
        if not _is_call(node, "setunion", 2):
            return _met(node)
        if not _route_comprehension(node.args[0])[0]:
            return _met(node.args[0])
        if not _is_ref(node.args[1], "local.extra_gated_hosts"):
            return _met(node.args[1])
        return None
    if name == "bypass_host_list":
        if not (_is_call(node, "sort", 1) and _is_call(node.args[0], "tolist", 1)):
            return _met(node)
        union = node.args[0].args[0]
        if not _is_call(union, "setunion", 2):
            return _met(union)
        first, second = union.args
        if not (_is_ref(first, "local.bypass_hosts") and _is_ref(second, "local.extra_bypass_hosts")):
            return ", ".join(_met(a) for a in (first, second))
        return None
    return _met(node)


def _read_filter(expr: str) -> ClassFilter | None:
    """The class filter a derived set's comprehension keeps, or None if it is not one."""
    node = tfread.hcl_parse(expr).value
    if node is None:
        return None
    for candidate in (node, node.args[0] if _is_call(node, "setunion", 2) else None):
        matched, read, negated = _route_comprehension(candidate)
        if matched:
            return ClassFilter(frozenset(read), negated)
    return None


def read(locals_text: str, zone: str | None, *, labels: CfLabels = CfLabels()) -> CfModel:
    """The derivation `locals_text` states, and self-formatted diagnostics for anything unreadable."""
    at = labels.locals_file
    text = tfread.hcl_without_comments(locals_text)
    body = tfread.hcl_locals_body(text)
    if body.reason is tfread.Reason.ABSENT:
        return _empty([
            Diagnostic(
                "",
                f"{at}: no `locals {{ ... }}` block — the Gate Class derivation "
                f"(both Cloudflare surfaces, ADR-0020) is not in this file any more, so there is "
                f"nothing to compare the rows against",
                blocks_compare=True,
            )
        ])
    if body.reason is tfread.Reason.UNBALANCED:
        return _empty([
            Diagnostic(
                "",
                f"{at}: the `locals` block's braces do not balance — refusing to "
                f"compare against a half-read derivation",
                blocks_compare=True,
            )
        ])
    attrs_read = tfread.hcl_locals_attrs(body.value)
    if not attrs_read.ok:
        return _empty([
            Diagnostic(
                "",
                f"{at}: the `locals` body is not a shape this reader can "
                f"attribute — fix the shape or teach check 18 (the reader is check 17's, one "
                f"level up: it accepts multi-line expressions, not heredocs)",
                blocks_compare=True,
            )
        ])
    attrs = attrs_read.value
    diagnostics: list[Diagnostic] = []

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
                        f"{_exception_surface(name, labels)} is fed by is gone, so every name no "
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
            shape = _exception_shape(attrs[name])
            if shape is not None:
                quotes = ", ".join(repr(token) for token in shape)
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
                        f"{at}: `{name}` ({_derived_surface(name, labels)}) names {host} LITERALLY, so "
                        f"Terraform enforces a name the rows do not derive — that set is built from "
                        f"references (the rows, the routes, the two extra_* sets), and a hand-written "
                        f"member is the per-name tunnel allowlist coming back (ADR-0020): add the row, "
                        f"or add the name to extra_gated_hosts/extra_bypass_hosts with a comment "
                        f"saying why no derivation reaches it",
                    )
                )
                reported.add(name)

    composed: dict[str, bool] = {}
    filters: dict[str, ClassFilter] = {}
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
                            f"this set as {_MODELLED_SHAPE[name]}, and reads nothing else on purpose — a "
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
            read_filter = _read_filter(expr)
            if read_filter is not None:
                filters[name] = read_filter

        for name, (surface, expects_negated) in DERIVED_SETS.items():
            if surface is Surface.WAF_SKIP and name != "bypass_hosts":
                continue
            read_filter = filters.get(name)
            if read_filter is None:
                continue
            if not read_filter.classes:
                diagnostics.append(
                    Diagnostic(
                        name,
                        f"{at}: `{name}` carries no `contains([...], …)` Gate Class "
                        f"filter — check 18 cannot read which classes that Cloudflare surface is "
                        f"derived from, so the names it would enforce are unknowable",
                    )
                )
            elif read_filter.negated != expects_negated:
                polarity = (
                    "gated_hosts is the COMPLEMENT of the native/machine filter"
                    if name == "gated_hosts"
                    else "bypass_hosts KEEPS its native/machine classes"
                )
                diagnostics.append(
                    Diagnostic(
                        name,
                        f"{at}: `{name}`'s class filter is "
                        f"{'negated' if read_filter.negated else 'not negated'}, but "
                        f"{polarity} "
                        f"(ADR-0020 §9: the WAF skip is the class, the Access application is "
                        f"everything else) — inverting this is how a whole class moves to the wrong "
                        f"gate",
                    )
                )

    def surface_model(which: Surface) -> SurfaceModel:
        attribute = next(a for a, s in EXCEPTION_SETS.items() if s is which)
        derives = "gated_hosts" if which is Surface.ACCESS_APPLICATION else "bypass_hosts"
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
        diagnostics=tuple(diagnostics),
        surfaces=(surface_model(Surface.ACCESS_APPLICATION), surface_model(Surface.WAF_SKIP)),
    )
