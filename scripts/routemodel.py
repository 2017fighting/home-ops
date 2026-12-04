"""The Route Model: HTTPRoute document shapes and HelmRelease backendRefs derivation.

PURE INPUTS IN, DIAGNOSTICS OUT — `diagnose(route_docs, app_releases)` validates every
HTTPRoute's `spec` / `hostnames` / `rules` / `backendRefs` shape and verifies that each app
HTTPRoute's `backendRefs` name a service and port derived from that app's HelmRelease
(`releaseName`, `values.service`, `values.global`). It opens no files, holds no `Snapshot`
or `Finding`, and imports nothing beyond the standard library and `yamlshape`.
"""

from __future__ import annotations

from collections.abc import Mapping
from collections.abc import Sequence

import yamlshape


def diagnose(
    route_docs: Sequence[tuple[str, object]],
    app_releases: Mapping[str, Sequence[tuple[str, object]]],
) -> tuple[str, ...]:
    """Validate HTTPRoute shapes across `route_docs` and backendRefs across `app_releases`."""
    out: list[str] = []
    readable_rules: dict[str, list[dict]] = {}

    for rel, doc in route_docs:
        spec, spec_err = yamlshape.mapping(doc, "spec")
        if spec_err is not None:
            out.append(
                spec_err.format(
                    rel,
                    "the hostnames this route serves and the backendRefs it sends cannot be read "
                    "here, so neither is weighed",
                )
            )
            continue
        hostnames, hostnames_err = yamlshape.listing(spec, "hostnames", prefix="spec")
        if hostnames_err is not None:
            out.append(
                hostnames_err.format(
                    rel,
                    "the names this route serves cannot be read, so which rows and gate classes "
                    "they are judged against is not weighed here",
                )
            )
        if hostnames is not None:
            _, errs = yamlshape.items(hostnames, "spec.hostnames", str, want="a hostname")
            for err in errs:
                out.append(
                    err.format(
                        rel,
                        "a hostname is a string, and the name this entry claims to serve "
                        "cannot be read — so which row's Gate Class it is judged against is "
                        "not weighed here",
                    )
                )
        rules, rules_err = yamlshape.listing(spec, "rules", prefix="spec")
        if rules_err is not None:
            out.append(
                rules_err.format(
                    rel,
                    "the backendRefs this route sends cannot be read, so which service it reaches is "
                    "not weighed here",
                )
            )
            continue
        kept: list[dict] = []
        assert rules is not None
        for i, rule in enumerate(rules):
            rule_map, rule_err = yamlshape.mapping(rule, prefix=f"spec.rules[{i}]")
            if rule_err is not None:
                out.append(
                    rule_err.format(
                        rel,
                        "a rule that is not a mapping carries no backendRefs, so which "
                        "service this route reaches is not weighed here",
                    )
                )
                continue
            _, refs_err = yamlshape.listing(
                rule_map, "backendRefs", prefix=f"spec.rules[{i}]"
            )
            if refs_err is not None:
                out.append(
                    refs_err.format(
                        rel,
                        "the services this rule reaches cannot be read, so whether they "
                        "exist is not weighed here",
                    )
                )
                continue
            assert rule_map is not None
            kept.append(rule_map)
        readable_rules[rel] = kept

    route_rels = {rel for rel, _ in route_docs}
    for name in sorted(app_releases):
        route_rel = f"apps/{name}/httproute.yaml"
        if route_rel not in route_rels:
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
                for field in ("forceRename", "prefix", "suffix"):
                    if svc.get(field):
                        out.append(
                            f"apps/{name}/{hr_name}: service.{key}.{field} is set, which "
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
        for rule in readable_rules.get(route_rel, []):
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
