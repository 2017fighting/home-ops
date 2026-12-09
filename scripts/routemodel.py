"""The Route Model: HTTPRoute document shapes and HelmRelease backendRefs derivation.

PURE INPUTS IN, DIAGNOSTICS OUT — and the document is read ONCE, by `read`, into a
`RouteDoc`:

    read(rel, doc, owner=…)   walks one HTTPRoute document's `spec` / `hostnames` /
                              `rules` / `backendRefs` once, keeping the slots a caller can
                              project and the shape problems it met on the way
    diagnose(docs, releases)  emits those problems (in route order, as the one function used
                              to) and verifies that each app HTTPRoute's `backendRefs` name a
                              service and port derived from that app's HelmRelease
                              (`releaseName`, `values.service`, `values.global`)

WHY `read` EXISTS (#476). `checks._common.read_routes` already projected `spec`/`hostnames`/
`rules` for the host and parentRef readers, and check 12 then handed the RAW document to
`diagnose`, which walked the same three levels again with `yamlshape` — two readers, one of
them silent, so the shape an HTTPRoute can have was answered in two places that could drift.
The projection now comes back from `read` with its problems attached, and every consumer
(`route_hosts`, `app_rules`, `retired_route_filters`, check 12) reads the same slots.

It opens no files, holds no `Snapshot` or `Finding`, and imports nothing beyond the
standard library and `yamlshape`.
"""

from __future__ import annotations

from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import field

import yamlshape


@dataclass(frozen=True)
class RouteDoc:
    """One `httproute.yaml`, read once: the projectable slots and the shape problems met.

    `spec` / `hostnames` are `None` only when the document (or `spec.hostnames`) is present in
    a shape `yamlshape` refuses; `problems` then says why, and the readers decline silently
    rather than repeat it — the finding belongs to the caller that reports under `[route]`
    (check 12), which is the one sentence about the document.

    `readable_rules` are the rule mappings whose `backendRefs` list could be read, because
    that is what the HelmRelease derivation may compare against; `rule_mappings` is the wider
    set a reader that walks another field (`filters`, `retired_route_filters`) needs.
    """

    rel: str
    owner: str = ""
    spec: dict | None = None
    annotations: dict = field(default_factory=dict)
    hostnames: list | None = None
    rules: list | None = None
    readable_rules: tuple[dict, ...] = ()
    problems: tuple[str, ...] = field(default_factory=tuple)

    @property
    def valid_hostnames(self) -> list[str]:
        """The hostnames this route serves, dropping entries that are not strings."""
        if not isinstance(self.hostnames, list):
            return []
        return [h for h in self.hostnames if isinstance(h, str)]

    @property
    def parent_refs(self) -> object:
        """The raw `spec.parentRefs`, or None when `spec` is absent or unreadable."""
        return self.spec.get("parentRefs") if isinstance(self.spec, dict) else None

    @property
    def rule_mappings(self) -> list[tuple[int, dict]]:
        """Every rule that is a mapping, with the index its finding names it by."""
        if not isinstance(self.rules, list):
            return []
        return [(idx, rule) for idx, rule in enumerate(self.rules) if isinstance(rule, dict)]


# The discovery vocabulary (ADR-0066). A route annotates itself INTO the dashboard, and the
# program that reads these annotations is a sidecar in another language — so this model is the
# only thing between a typo and a dashboard entry that silently never appears.
DYNACAT_PREFIX = "dynacat/"
DYNACAT_AUDIENCES = ("all", "ops")
DYNACAT_KEYS = ("audience", "hide", "title", "icon", "description")
# The two that change WHERE an entry goes, and therefore the two that are pointless without a
# hostname to place. `title`/`icon`/`description` are decoration on an entry that has one.
DYNACAT_PLACING_KEYS = ("audience", "hide")


def _annotations(doc: object, rel: str) -> tuple[dict, list[str]]:
    """`metadata.annotations`, as written, plus the shape problems met reading it.

    Read here rather than by each consumer because the walk is the same one: a route's
    annotations are part of the document `read` already owns. Only the `dynacat/*` half is
    judged (`_dynacat_problems`); every other annotation is somebody else's business.
    """
    problems: list[str] = []
    metadata, _ = yamlshape.mapping(doc, "metadata")
    if metadata is None:
        # A non-mapping `metadata` is check 20's finding (key order and shape), not this one.
        return {}, problems
    raw, raw_err = yamlshape.mapping(metadata, "annotations", prefix="metadata")
    if raw is None:
        if raw_err is not None:
            problems.append(
                raw_err.format(
                    rel,
                    "the annotations this route carries cannot be read, so which discovery "
                    "entries (ADR-0066) it declares is not weighed here",
                )
            )
        return {}, problems
    kept: dict = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not isinstance(value, str):
            problems.append(
                f"{rel}: an annotation under `metadata.annotations` is not a string "
                f"key/value pair ({key!r}) — a discovery entry read from it would be "
                f"silently wrong (ADR-0066)"
            )
            continue
        kept[key] = value
    return kept, problems


def _dynacat_problems(doc: RouteDoc) -> tuple[str, ...]:
    """What a route's `dynacat/*` annotations get wrong (ADR-0066's vocabulary)."""
    out: list[str] = []
    placing: list[str] = []
    for key in sorted(doc.annotations):
        if not key.startswith(DYNACAT_PREFIX):
            continue
        short = key[len(DYNACAT_PREFIX) :]
        value = doc.annotations[key]
        if short not in DYNACAT_KEYS:
            out.append(
                f"{doc.rel}: unknown annotation {key!r} — the discovery vocabulary is "
                f"{', '.join(DYNACAT_PREFIX + name for name in DYNACAT_KEYS)} (ADR-0066). "
                f"An annotation nothing reads is a dashboard entry that silently never "
                f"appears, which is the failure this vocabulary exists to make loud"
            )
        elif short == "audience" and value not in DYNACAT_AUDIENCES:
            out.append(
                f"{doc.rel}: {key}: {value!r} is not an audience — it is one of "
                f"{', '.join(DYNACAT_AUDIENCES)} (ADR-0066), and the generator falls back to "
                f"`all` on anything else, which is the WRONG page for an ops-only name: it "
                f"would be shown to friends"
            )
        elif short == "hide" and value not in ("true", "false"):
            out.append(
                f"{doc.rel}: {key}: {value!r} is not `\"true\"`/`\"false\"` — the generator "
                f"hides on `\"true\"` and shows everything else (ADR-0066), so this line "
                f"does nothing"
            )
        if short in DYNACAT_PLACING_KEYS:
            placing.append(key)
    if placing and not doc.valid_hostnames:
        out.append(
            f"{doc.rel}: {', '.join(repr(key) for key in placing)} names no hostname to "
            f"place — a route with no readable `spec.hostnames` entry has no URL to link, so "
            f"the annotation has nothing to act on (ADR-0066)"
        )
    return tuple(out)


def read(rel: str, doc: object, *, owner: str = "") -> RouteDoc:
    """Read one HTTPRoute document's shape once, into a `RouteDoc` with its problems.

    The walk — and its order — is the one `diagnose` used to do inline: `spec` first (a shape
    there declines the rest of the document), then `hostnames` (absent reads as empty; a
    present non-list or non-string entry is named and the slot declined), then `rules` and, per
    rule, its own shape and its `backendRefs` list. `problems` therefore reads in report order.
    """
    problems: list[str] = []
    annotations, annotation_problems = _annotations(doc, rel)
    problems.extend(annotation_problems)
    spec, spec_err = yamlshape.mapping(doc, "spec")
    if spec_err is not None:
        problems.append(
            spec_err.format(
                rel,
                "the hostnames this route serves and the backendRefs it sends cannot be read "
                "here, so neither is weighed",
            )
        )
        return RouteDoc(rel=rel, owner=owner, annotations=annotations, problems=tuple(problems))

    hostnames, hostnames_err = yamlshape.listing(spec, "hostnames", prefix="spec")
    if hostnames_err is not None:
        problems.append(
            hostnames_err.format(
                rel,
                "the names this route serves cannot be read, so which rows and gate classes "
                "they are judged against is not weighed here",
            )
        )
    if hostnames is not None:
        _, errs = yamlshape.items(hostnames, "spec.hostnames", str, want="a hostname")
        for err in errs:
            problems.append(
                err.format(
                    rel,
                    "a hostname is a string, and the name this entry claims to serve "
                    "cannot be read — so which row's Gate Class it is judged against is "
                    "not weighed here",
                )
            )

    rules, rules_err = yamlshape.listing(spec, "rules", prefix="spec")
    if rules_err is not None:
        problems.append(
            rules_err.format(
                rel,
                "the backendRefs this route sends cannot be read, so which service it reaches is "
                "not weighed here",
            )
        )
        return RouteDoc(
            rel=rel,
            owner=owner,
            spec=spec,
            annotations=annotations,
            hostnames=hostnames,
            problems=tuple(problems),
        )
    assert rules is not None
    readable: list[dict] = []
    for i, rule in enumerate(rules):
        rule_map, rule_err = yamlshape.mapping(rule, prefix=f"spec.rules[{i}]")
        if rule_err is not None:
            problems.append(
                rule_err.format(
                    rel,
                    "a rule that is not a mapping carries no backendRefs, so which "
                    "service this route reaches is not weighed here",
                )
            )
            continue
        assert rule_map is not None
        _, refs_err = yamlshape.listing(rule_map, "backendRefs", prefix=f"spec.rules[{i}]")
        if refs_err is not None:
            problems.append(
                refs_err.format(
                    rel,
                    "the services this rule reaches cannot be read, so whether they "
                    "exist is not weighed here",
                )
            )
            continue
        readable.append(rule_map)
    return RouteDoc(
        rel=rel,
        owner=owner,
        spec=spec,
        annotations=annotations,
        hostnames=hostnames,
        rules=rules,
        readable_rules=tuple(readable),
        problems=tuple(problems),
    )


# Apps whose route backends are NOT derived from `releaseName` + `values.service`.
# Each entry is the reason, read by `diagnose` instead of guessing, and each is named in
# the ADR that records it. Two shapes are covered: a CHART app whose Service names come
# from the chart (`agent-swarm` renders `<fullname>-api` and a hand-written Deployment's
# `agent-swarm-ui`), and a ROUTE-ONLY app whose backend lives in another app's namespace
# behind a ReferenceGrant (`agent-swarm-webhook`). Neither is unchecked — the evidence
# changes from chart-derived names to the refs the route states, which is what
# `_chart_app_backends` holds to name + port + namespace.
CHART_APPS: dict[str, str] = {
    "agent-swarm": "chart-rendered services (agent-swarm-api) plus one hand-written Deployment",
    "agent-swarm-webhook": "route-only app; backend Service is in apps/agent-swarm",
}


def _chart_app_backends(name: str, rules: Sequence[Mapping[str, object]]) -> list[str]:
    """The check a CHART_APPS route keeps: every backendRef states a name and a port.

    The app-template derivation cannot run here (there is no `releaseName`+`values.service`
    pair to read), so this asserts what remains decidable from the route alone. A
    `namespace` on a ref must be readable (`str`): the ReferenceGrant that permits a
    cross-namespace backend lives in THAT namespace, and an unreadable one hides which
    grant is doing the permitting.
    """
    out: list[str] = []
    for rule in rules:
        for ref in rule.get("backendRefs") or []:
            if not isinstance(ref, dict):
                continue
            ref_name = ref.get("name")
            if not isinstance(ref_name, str) or not ref_name:
                out.append(f"apps/{name}/httproute.yaml: a backendRef names no service")
                continue
            if ref.get("port") is None:
                out.append(
                    f"apps/{name}/httproute.yaml: backendRef {ref_name!r} has no port, and "
                    f"Gateway API treats port as optional — the edge would have no endpoint"
                )
            namespace = ref.get("namespace")
            if namespace is not None and not isinstance(namespace, str):
                out.append(
                    f"apps/{name}/httproute.yaml: backendRef {ref_name!r} has an unreadable "
                    f"`namespace`, so which ReferenceGrant permits it cannot be told"
                )
    return out


def diagnose(
    route_docs: Sequence[RouteDoc],
    app_releases: Mapping[str, Sequence[tuple[str, object]]],
) -> tuple[str, ...]:
    """Emit each `RouteDoc`'s shape problems, then validate app backendRefs against releases."""
    out: list[str] = [problem for doc in route_docs for problem in doc.problems]
    out.extend(problem for doc in route_docs for problem in _dynacat_problems(doc))
    readable_rules = {doc.rel: doc.readable_rules for doc in route_docs}
    route_rels = set(readable_rules)

    for name in sorted(app_releases):
        route_rel = f"apps/{name}/httproute.yaml"
        if route_rel not in route_rels:
            continue
        if name in CHART_APPS:
            out.extend(_chart_app_backends(name, readable_rules.get(route_rel, ())))
            continue
        hr_files = app_releases[name]
        if not hr_files:
            out.append(
                f"apps/{name}: has an HTTPRoute but no *helmrelease.yaml to derive its "
                f"service from"
            )
            continue
        declared: dict[str, set[int]] = {}
        for hr_name, hr in hr_files:
            hr_spec = hr.get("spec") if isinstance(hr, dict) else {}
            if not isinstance(hr_spec, dict):
                continue
            release = hr_spec.get("releaseName")
            if not isinstance(release, str) or not release:
                out.append(
                    f"apps/{name}/{hr_name}: missing spec.releaseName — the route's "
                    f"backend service name is derived from it"
                )
                continue
            values = hr_spec.get("values")
            if not isinstance(values, dict):
                continue
            services, services_err = yamlshape.mapping(values, "service", prefix="spec.values")
            if services_err is not None:
                out.append(
                    services_err.format(
                        f"apps/{name}/{hr_name}",
                        "the services the chart renders — and so the name this route must send to — "
                        "cannot be read here, so its backend is not weighed",
                    )
                )
                continue
            global_vals, global_err = yamlshape.mapping(values, "global", prefix="spec.values")
            if global_err is not None:
                out.append(
                    global_err.format(
                        f"apps/{name}/{hr_name}",
                        "the chart's name-affecting `global` flags cannot be read here, so whether this "
                        "check's `<releaseName>` rule still holds is not weighed",
                    )
                )
                continue
            assert services is not None and global_vals is not None
            if global_vals.get("alwaysAppendIdentifierToResourceName"):
                out.append(
                    f"apps/{name}/{hr_name}: "
                    f"global.alwaysAppendIdentifierToResourceName is set, which appends the "
                    f"identifier to EVERY service name — check 12 derives bare `<releaseName>` "
                    f"for single-service releases and would be wrong"
                )
                continue
            active = {
                k: v for k, v in services.items() if isinstance(v, dict) and v.get("enabled", True) is not False
            }
            if not active:
                out.append(
                    f"apps/{name}/{hr_name}: no enabled values.service, so the route's "
                    f"backend cannot be derived"
                )
                continue
            for key, svc in active.items():
                for field_name in ("forceRename", "prefix", "suffix"):
                    if svc.get(field_name):
                        out.append(
                            f"apps/{name}/{hr_name}: service.{key}.{field_name} is set, which "
                            f"overrides the `<releaseName>` name rule this check derives "
                            f"from — teach check 12 the override before relying on it"
                        )
                svc_name = release if len(active) == 1 else f"{release}-{key}"
                # Safe: `svc` is a dict verified in `active`; non-dict `ports` falls back to empty.
                raw_ports = svc.get("ports")
                ports = {
                    p.get("port")
                    for p in (raw_ports.values() if isinstance(raw_ports, dict) else ())
                    if isinstance(p, dict) and isinstance(p.get("port"), int)
                }
                declared[svc_name] = ports
        if not declared:
            continue
        for rule in readable_rules.get(route_rel, ()):
            for ref in rule.get("backendRefs") or []:
                if not isinstance(ref, dict):
                    continue
                ref_name, ref_port = ref.get("name"), ref.get("port")
                if ref_name not in declared:
                    out.append(
                        f"apps/{name}/httproute.yaml: backendRef names service {ref_name!r}, "
                        f"but the release declares {sorted(declared)}"
                    )
                elif ref_port is None:
                    out.append(
                        f"apps/{name}/httproute.yaml: backendRef {ref_name!r} has no port, "
                        f"but that service exposes {sorted(declared[ref_name])}"
                    )
                elif isinstance(ref_port, int) and ref_port not in declared[ref_name]:
                    out.append(
                        f"apps/{name}/httproute.yaml: backendRef {ref_name!r} uses port "
                        f"{ref_port}, but that service exposes {sorted(declared[ref_name])}"
                    )
    return tuple(out)
