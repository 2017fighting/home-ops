"""The Gate Model: Gate Class, Envoy policy and ClientTrafficPolicy.

PURE INPUTS IN, DIAGNOSTICS OUT — keeps the Gate Class placement (`route_class`), the
`SecurityPolicy` shape (`gate_policy`), retired route filters, and the `ClientTrafficPolicy`
XFF trust behind one module over plain data (`HostClasses`, parsed YAML documents), leaving
`scripts/checks/gate.py` as thin `Snapshot` adapters.

WHERE THE POLICY TABLE IS (ADR-0091 D3). It was Authelia's `access_control`, Casdoor's
`init_data.json` `sites[]` (ADR-0078), OPA's `hosts.json` (ADR-0085), and it is now VoidAuth's
ProxyAuth Domain table — ROWS IN VOIDAUTH'S DATABASE, written through its admin UI, which this
module cannot read and does not pretend to. What replaced the table assertion is the shape of
the one object that consults it (`gate_policy`: `extAuth.http` reaching VoidAuth, fail-closed,
the session cookie forwarded) and the runbook that states the four rows. A `gated` registry row
still carries `gateGroups` — the groups its ProxyAuth row admits, `auth_admins` today — as a
DECLARATION the runbook is held to, not as something lint can weigh against a file.

Opens no files, holds no `Snapshot` or `Finding`, and imports nothing beyond the standard
library, `gateclass`, `hostclass`, and `yamlshape`.
"""

from __future__ import annotations

from collections.abc import Iterable
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass

import gateclass
import hostclass
import yamlshape

DEFAULT_SECURITY_POLICY_PATH = "infrastructure/edge/securitypolicy.yaml"
# "the caller passed nothing" — distinct from None, which means "the file is missing"
UNSET: object = object()
DEFAULT_CLIENT_TRAFFIC_POLICY_PATH = "infrastructure/edge/clienttrafficpolicy.yaml"
# The ONE ReferenceGrant that lets the gated rows' SecurityPolicies call VoidAuth's Service
# (CONTEXT.md "Ext Auth"): a cross-namespace backendRef resolves only through a grant in the
# BACKEND's namespace, and an ungranted policy is loud at the controller and silent at the edge.
DEFAULT_REFERENCE_GRANT_PATH = "apps/voidauth/referencegrant.yaml"

# KNOWN_NETWORKS is the ONE place a network may be named, for the one question a CIDR still
# answers after ADR-0078: which peers the edge believes when it reads X-Forwarded-For. The
# Site table has no `networks:` (Casdoor's forward-auth evaluates no client IP predicate), so
# the allowlist is the ClientTrafficPolicy's business alone now.
# Measured, never derived: the terraform root once declared `pod_cidr` (10.42.0.0/16), which is
# NOT what the Nodes report (#165). A LAN-only app needs its client network added here first —
# that friction is the point.
KNOWN_NETWORKS: dict[str, str] = {
    "10.244.0.0/16": "the pod network — `kubectl get nodes -o jsonpath='{.spec.podCIDR}'` "
    "reports 10.244.{0,1,2}.0/24",
}


@dataclass(frozen=True)
class GatePaths:
    """Caller-supplied repository paths inserted into diagnostic messages."""

    security_policy: str = DEFAULT_SECURITY_POLICY_PATH
    client_traffic_policy: str = DEFAULT_CLIENT_TRAFFIC_POLICY_PATH
    envoy_proxy: str = "infrastructure/edge/envoyproxy.yaml"


@dataclass(frozen=True)
class GateDiagnostic:
    """One Gate/Ext Auth diagnostic tagged with its check name and report label."""

    check: str
    label: str
    message: str


# ----------------------------------------------------------------- route_class



def diagnose_route_class(gate: hostclass.HostClasses, app_names: Iterable[str]) -> tuple[str, ...]:
    """Every route-bearing row must declare an `edge:` Gate Class — in BOTH registries."""
    out: list[str] = []
    unclassed_apps = {name for name, _ in gate.unclassed_routes(hostclass.Registry.APP)}
    for name in sorted(app_names):
        if not gate.hosts_of(name):
            continue
        if name in unclassed_apps or gate.row_of(name, origin=hostclass.Registry.APP) is None:
            out.append(
                f"apps/{name} has an HTTPRoute but its registry row declares no `edge:` "
                f"Gate Class ({' | '.join(gateclass.NAMES)})"
            )
    for name, hosts in gate.unclassed_routes(hostclass.Registry.PIVOT):
        out.append(
            f"Infra Pivot row {name} owns {' | '.join(sorted(hosts))} but "
            f"declares no `edge:` Gate Class ({' | '.join(gateclass.NAMES)}) — without one "
            f"the gate's policy table cannot be weighed against it, and `public: true` "
            f"(legal on native/machine only) cannot be judged"
        )
    return tuple(out)


# ------------------------------------------------------------ Shared helpers


def known_networks_help() -> str:
    """The allowlist WITH its justifications — the why is what a reader needs."""
    return "; ".join(f"{cidr} ({why})" for cidr, why in KNOWN_NETWORKS.items())


def _require_known_network(out: list[str], cidr: str, where: str) -> None:
    """Reject a wildcard, then reject any network this cluster does not have."""
    if cidr in {"0.0.0.0/0", "::/0"}:
        out.append(
            f"{where} uses {cidr} — every peer may then forge X-Forwarded-For (the frp-era "
            f"PROTOCOL rule this repo deleted for exactly that reason)"
        )
        return
    if cidr not in KNOWN_NETWORKS:
        out.append(
            f"{where} uses {cidr}, which is not a network this cluster has — a CIDR that "
            f"matches nothing fails silently. Known: {known_networks_help()}"
        )


# --------------------------------------------------------------- gate_policy


def _gate_policy_identity(sp_file: str, sp: object, app: str) -> list[str]:
    out: list[str] = []
    metadata = yamlshape.read_mapping(
        out,
        sp_file,
        sp,
        "metadata",
        why="the namespace this policy lives in cannot be read, so whether it is the "
        "SecurityPolicy in the gated app's own namespace is not weighed here",
    )
    if metadata is None:
        return out
    kind = sp.get("kind") if isinstance(sp, Mapping) else None
    if kind != "SecurityPolicy" or metadata.get("namespace") != app:
        return [f"{sp_file} must declare a SecurityPolicy in `{app}` — one policy per gated app"]
    return []


def _gate_policy_targets(sp_file: str, spec: dict, app: str) -> list[str]:
    out: list[str] = []
    targets = yamlshape.read_list(
        out,
        sp_file,
        spec,
        "targetRefs",
        why="which HTTPRoute this policy attaches to cannot be read, so whether this app's "
        "route is the object it gates is not weighed here",
    )
    if targets is None:
        return out
    rows_idx, errs = yamlshape.items(targets, "targetRefs", dict)
    if errs:
        return [
            err.format(
                sp_file,
                "a targetRef that is not a mapping names no HTTPRoute, so whether this policy "
                "attaches to the gated route is not weighed here",
            )
            for err in errs
        ]
    if not any(t.get("kind") == "HTTPRoute" and t.get("name") == app for _, t in rows_idx):
        return [
            f"{sp_file}: targetRefs must name HTTPRoute `{app}` — the gate is per route "
            f"(ADR-0091 D3 amended): a Gateway-scoped extAuth asks every name on the edge, and "
            f"VoidAuth's ProxyAuth has no bypass, so the twenty names whose clients cannot "
            f"answer a browser are redirected to the forbidden page"
        ]
    return []


def _header_names(sp_file: str, field: str, value: object, out: list[str]) -> set[str] | None:
    entries, errs = yamlshape.list_of(
        value,
        kind=str,
        prefix=field,
        want_list="a list of header names",
        want_item="a header name",
    )
    if errs:
        for err in errs:
            why = (
                "the headers Envoy Gateway forwards cannot be read here, so which of them "
                "this list omits is not weighed"
                if err.field == field
                else "a header is named by a string, so the requirements this list carries "
                "cannot be judged while one of its entries is not one"
            )
            out.append(err.format(sp_file, why))
        return None
    assert entries is not None
    return {entry.lower() for _, entry in entries}


VOIDAUTH_BACKEND = ("voidauth", "voidauth", "3000")
VOIDAUTH_PATH = "/api/authz/forward-auth"
TRUSTED_HEADERS = ("Remote-User", "Remote-Email", "Remote-Name", "Remote-Groups")


def _gate_policy_ext_auth(sp_file: str, spec: dict) -> list[str]:
    out: list[str] = []
    ext = yamlshape.read_mapping(
        out,
        sp_file,
        spec,
        "extAuth",
        why="whether the gate fails closed, the endpoint it calls and the headers it "
        "forwards cannot be read here, so none of them is weighed",
    )
    if ext is None:
        return out
    if ext.get("failOpen") is not False:
        out.append(
            f"{sp_file}: extAuth.failOpen must be present and false — `false` is Envoy "
            f"Gateway's default AND the switch that keeps an unreachable directory from "
            f"becoming an OPEN edge; an absent key is a decision nobody can read"
        )
    if "grpc" in ext:
        out.append(
            f"{sp_file}: extAuth.grpc is the ADR-0085 shape (OPA verifying a forwarded ID "
            f"token). The gate answers from VoidAuth's ProxyAuth over `extAuth.http` now "
            f"(ADR-0091 D3)"
        )
    http = yamlshape.read_mapping(
        out,
        sp_file,
        ext,
        "http",
        prefix="extAuth",
        why="the HTTP backend that answers every decision cannot be read here, so whether "
        "it reaches VoidAuth is not weighed",
    )
    if http is None:
        return out
    backends = yamlshape.read_list(
        out,
        sp_file,
        http,
        "backendRefs",
        prefix="extAuth.http",
        why="the Service the gate calls for every decision cannot be read, so whether "
        "it reaches voidauth:3000 is not weighed here",
    )
    if backends is not None:
        backend_rows, errs = yamlshape.items(backends, "extAuth.http.backendRefs", dict)
        if errs:
            out.extend(
                err.format(
                    sp_file,
                    "a backendRef that is not a mapping names no Service, so whether the gate "
                    "reaches voidauth:3000 is not weighed here",
                )
                for err in errs
            )
        elif not any(
            (b.get("name"), b.get("namespace"), str(b.get("port"))) == VOIDAUTH_BACKEND
            for _, b in backend_rows
        ):
            out.append(
                f"{sp_file}: extAuth.http.backendRefs must reach voidauth/voidauth:3000 — the "
                f"directory IS the gate now (ADR-0091 D3); the ReferenceGrant in apps/voidauth "
                f"is what lets networking reach it"
            )
    if http.get("path") != VOIDAUTH_PATH:
        out.append(
            f"{sp_file}: extAuth.http.path must be {VOIDAUTH_PATH!r} — VoidAuth's forward-auth "
            f"endpoint. Its sibling /api/authz/auth-request reads nginx's X-Original-URL, which "
            f"Envoy does not send either"
        )
    to_backend = _header_names(sp_file, "extAuth.http.headersToBackend", http.get("headersToBackend"), out)
    if to_backend is not None:
        missing = [h for h in TRUSTED_HEADERS if h.lower() not in to_backend]
        if missing:
            out.append(
                f"{sp_file}: extAuth.http.headersToBackend is missing {missing!r} — VoidAuth's "
                f"Trusted Header SSO values (Remote-User/Email/Name/Groups); a forward-auth that "
                f"drops the identity it just proved is half a gate"
            )
    to_auth = _header_names(sp_file, "extAuth.headersToExtAuth", ext.get("headersToExtAuth"), out)
    if to_auth is not None:
        for need in ("cookie", "authorization", "x-forwarded-for", "x-forwarded-proto"):
            if need not in to_auth:
                out.append(
                    f"{sp_file}: extAuth.headersToExtAuth is missing {need!r}. Envoy Gateway's "
                    f"ext-auth forwards ONLY Host/Method/Path/Content-Length/Authorization "
                    f"unless this list says otherwise, and it only copies what the request "
                    f"carries: no `cookie` = VoidAuth sees no session and every gated name is a "
                    f"login redirect forever; no `x-forwarded-for` = VoidAuth rate-limits the "
                    f"connector pod instead of the client."
                )
    return out


def _has_ext_auth(doc: object) -> bool:
    return (
        isinstance(doc, Mapping)
        and isinstance(doc.get("spec"), Mapping)
        and isinstance(doc["spec"].get("extAuth"), Mapping)
    )


def diagnose_reference_grant(
    grant_doc: object | None,
    gated_apps: Iterable[str],
    *,
    grant_path: str = DEFAULT_REFERENCE_GRANT_PATH,
) -> tuple[str, ...]:
    """The ReferenceGrant's `from` admits exactly the gated rows — no fewer, no more.

    A gated row's SecurityPolicy lives in its own namespace and names a Service in `voidauth`;
    Gateway API resolves a cross-namespace backendRef only through a ReferenceGrant in the
    BACKEND's namespace, so the grant is the third half of a gated app and the one that lives
    furthest from it. It is asserted as SET EQUALITY against the rows for the reason
    `gateGroups` is: the registry is the declaration, and the two things it is held to are
    VoidAuth's ProxyAuth table (database state, the runbook's) and this file (git's). A gated
    row missing from `from` is an UNACCEPTED policy — measured on the `mdcng` deploy,
    2026-12-20: the Kustomization Ready, the route Accepted, and the edge serving the name with
    NO ext_auth at all, because `accepted=False` enforces nothing. A `from` entry for a row that
    is no longer gated is the opposite drift: a permission nothing uses, which nobody removes.

    SILENT when there are no gated rows and no grant: the file exists to admit gated rows'
    policies, and a repo with none has nothing to admit — a missing grant there would be a
    finding about nothing (the lint's synthetic fixture trees are exactly that repo). A grant
    that is PRESENT is still weighed against an empty row set, because its `from` is then
    stale by definition.
    """
    gated = set(gated_apps)
    if grant_doc is None:
        if not gated:
            return ()
        return (
            f"{grant_path} is missing — every gated row's SecurityPolicy names the Service "
            f"`voidauth/voidauth` across namespaces, and without a ReferenceGrant in the "
            f"backend's namespace each one is `accepted=False` at the controller while the edge "
            f"serves the name with no gate at all (ADR-0091 D3)",
        )
    out: list[str] = []
    spec = yamlshape.read_mapping(
        out,
        grant_path,
        grant_doc,
        "spec",
        why="the from/to lists that decide which policies may reach VoidAuth cannot be read "
        "here, so whether each gated row is admitted is not weighed",
    )
    if spec is None:
        return tuple(out)
    frm = yamlshape.read_list(
        out,
        grant_path,
        spec,
        "from",
        why="which namespaces may reference the Service cannot be read, so no gated row is "
        "weighed",
    )
    if frm is None:
        return tuple(out)
    idx, errs = yamlshape.items(frm, "from", dict)
    if errs:
        return tuple(
            out
        ) + tuple(
            err.format(
                grant_path,
                "a `from` entry that is not a mapping names no namespace, so whether a gated "
                "row is admitted is not weighed",
            )
            for err in errs
        )
    admitted: set[str] = set()
    for _, entry in idx:
        if entry.get("group") == "gateway.envoyproxy.io" and entry.get("kind") == "SecurityPolicy":
            namespace = entry.get("namespace")
            if isinstance(namespace, str):
                admitted.add(namespace)
    missing = sorted(gated - admitted)
    stale = sorted(admitted - gated)
    if missing:
        out.append(
            f"{grant_path}: `from` does not admit the gated row(s) {missing} — each one's "
            f"apps/<app>/securitypolicy.yaml names `voidauth/voidauth` across namespaces, and "
            f"without a SecurityPolicy `from` entry the policy is `accepted=False` "
            f"(\"not permitted by any ReferenceGrant\") while the edge serves the name UNGATED"
        )
    if stale:
        out.append(
            f"{grant_path}: `from` admits {stale} but no `gated` row carries that name — a "
            f"permission nothing uses; drop it with the row that stopped being gated"
        )
    return tuple(out)


def diagnose_gate_policy(
    security_policy_docs: Mapping[str, object],
    gated_apps: Iterable[str],
    *,
    gateway_doc: object | None = None,
    gateway_path: str = DEFAULT_SECURITY_POLICY_PATH,
) -> tuple[str, ...]:
    """Assert the per-route gate: each gated row has a SecurityPolicy, and nobody else does.

    The gate is OPT-IN per route (ADR-0091 D3 amended 2026-12-18): VoidAuth's ProxyAuth has no
    bypass — a hostname with no ProxyAuth Domain row is a redirect to the forbidden page and a
    row still requires a session — so a Gateway-scoped `extAuth` challenges every route and
    breaks the twenty names whose clients cannot answer a browser (measured: 19 of 23 hostnames
    answered 302 to /forbidden). Each `gated` row therefore carries its own SecurityPolicy in
    its own namespace, and every other row carries none.
    """
    out: list[str] = []
    if gateway_doc is not None and _has_ext_auth(gateway_doc):
        out.append(
            f"{gateway_path}: a Gateway-scoped SecurityPolicy with an extAuth block asks EVERY "
            f"route on the edge — VoidAuth's ProxyAuth has no bypass (no row = forbidden, a row "
            f"= a login), so the sso/native/machine names are refused. The gate belongs on the "
            f"gated rows' own apps/<app>/securitypolicy.yaml (ADR-0091 D3 amended)"
        )
    gated = set(gated_apps)
    for app in sorted(gated):
        rel = f"apps/{app}/securitypolicy.yaml"
        doc = security_policy_docs.get(rel)
        if doc is None:
            out.append(
                f"{rel} is missing — {app} is a gated row and nothing asks for a session on it: "
                f"only a route-level SecurityPolicy with extAuth decides that now (ADR-0091 D3 "
                f"amended); the old Gateway-scoped gate and OPA's hosts.json are gone"
            )
            continue
        out.extend(_gate_policy_identity(rel, doc, app))
        spec = yamlshape.read_mapping(
            out,
            rel,
            doc,
            "spec",
            why="the targetRefs and the extAuth block that decide the gate cannot be read "
            "here, so not one of them is weighed",
        )
        if spec is None:
            continue
        out.extend(_gate_policy_targets(rel, spec, app))
        out.extend(_gate_policy_ext_auth(rel, spec))
    for rel, doc in sorted(security_policy_docs.items()):
        parts = rel.split("/")
        app = parts[1] if len(parts) >= 2 and parts[0] == "apps" else ""
        if app in gated:
            continue
        if _has_ext_auth(doc):
            out.append(
                f"{rel}: carries an extAuth block but the row is not `gated` — re-enabling the "
                f"gate on a sso/native/machine name refuses its clients (VoidAuth's ProxyAuth "
                f"has no bypass), and only the four gated rows may carry extAuth "
                f"(ADR-0091 D3 amended)"
            )
    return tuple(out)


# ----------------------------------------------------- retired_route_filters


def diagnose_retired_route_filters(
    route_rules: Sequence[tuple[str, Sequence[tuple[int, Mapping]]]],
) -> tuple[str, ...]:
    """Flag HTTPRoutes still mounting the retired `authelia-forward-auth` filter.

    The input is each route's `rel` with the rule mappings `routemodel.read` already
    parsed and indexed (`RouteDoc.rule_mappings`), NOT the raw document (#476): the route
    document's own shape is check 12's, which is why this walk starts at `filters` and
    names only what it meets below it.
    """
    out: list[str] = []
    legacy_filter: set[str] = set()
    for rel, rules in route_rules:
        for ri, rule in rules:
            filters = yamlshape.read_list(
                out,
                rel,
                rule,
                "filters",
                prefix=f"spec.rules[{ri}]",
                why="the filters this route mounts cannot be read, so whether one of "
                "them is the retired authelia-forward-auth is not weighed here",
            )
            if filters is None:
                continue
            for fi, flt in enumerate(filters):
                flt_map = yamlshape.read_mapping(
                    out,
                    rel,
                    flt,
                    prefix=f"spec.rules[{ri}].filters[{fi}]",
                    why="a filter that is not a mapping names no Middleware, so whether "
                    "it is the retired one is not weighed here",
                )
                if flt_map is None:
                    continue
                ext = yamlshape.read_mapping(
                    out,
                    rel,
                    flt_map,
                    "extensionRef",
                    prefix=f"spec.rules[{ri}].filters[{fi}]",
                    why="the Middleware this filter names cannot be read, so whether it "
                    "is the retired one is not weighed here",
                )
                if ext is not None and ext.get("name") == "authelia-forward-auth":
                    legacy_filter.add(rel)

    for rf in sorted(legacy_filter):
        out.append(f"{rf} still mounts the retired per-route authelia-forward-auth filter")
    return tuple(out)


# -------------------------------------------------------- 4c. ext_auth_source


def _client_traffic_policy_identity(ctp_file: str, ctp: object) -> list[str]:
    out: list[str] = []
    metadata = yamlshape.read_mapping(
        out,
        ctp_file,
        ctp,
        "metadata",
        why="the namespace this policy lives in cannot be read, so whether it is the "
        "ClientTrafficPolicy in `networking` that answers for the edge is not "
        "weighed here",
    )
    if metadata is None:
        return out
    kind = ctp.get("kind") if isinstance(ctp, Mapping) else None
    if kind != "ClientTrafficPolicy" or metadata.get("namespace") != "networking":
        return [f"{ctp_file} must declare a ClientTrafficPolicy in `networking`"]
    return []


def _client_ip_trust(ctp_file: str, ctp: object) -> list[str]:
    out: list[str] = []
    spec = yamlshape.read_mapping(
        out,
        ctp_file,
        ctp,
        "spec",
        why="the targetRefs and the client-IP detection this check asserts — the whole "
        "X-Forwarded-For boundary — cannot be read here",
    )
    if spec is None:
        return out
    targets = yamlshape.read_list(
        out,
        ctp_file,
        spec,
        "targetRefs",
        prefix="spec",
        why="which Gateway this policy attaches to cannot be read, so whether the edge "
        "is the object it gates is not weighed here",
    )
    if targets is not None and not any(
        isinstance(t, Mapping) and t.get("kind") == "Gateway" and t.get("name") == "edge"
        for t in targets
    ):
        out.append(f"{ctp_file}: targetRefs must name Gateway `edge`")
    xff = yamlshape.read_mapping(
        out,
        ctp_file,
        spec,
        "clientIPDetection",
        "xForwardedFor",
        prefix="spec",
        why="the edge's client-IP trust is not something this check can judge",
    )
    if xff is None:
        return out
    if "numTrustedHops" in xff:
        out.append(
            f"{ctp_file}: numTrustedHops is set AND trustedCIDRs is the right shape here — "
            f"a hop count assumes one fixed proxy depth, while the tunnel path has one "
            f"proxy in front of the edge and the LAN path has none. They are mutually "
            f"exclusive fields"
        )
    trusted = yamlshape.read_list(
        out,
        ctp_file,
        xff,
        "trustedCIDRs",
        prefix="spec.clientIPDetection.xForwardedFor",
        want="a list of CIDRs",
        why="the peers whose X-Forwarded-For the edge believes cannot be read — which is "
        "not an empty list, where every request collapses to the connector's pod "
        "address",
    )
    if trusted is None:
        return out
    trusted_ips = [str(n) for n in trusted]
    if not trusted_ips:
        out.append(
            f"{ctp_file}: clientIPDetection.xForwardedFor.trustedCIDRs is empty or absent "
            f"— the edge then treats every peer as the client and/or rewrites the chain, "
            f"so every request reaches the auth server as the connector's pod address with "
            f"nothing red anywhere"
        )
    for net in trusted_ips:
        _require_known_network(out, net, f"{ctp_file} clientIPDetection.xForwardedFor.trustedCIDRs")
    return out


def diagnose_ext_auth_source(
    ctp_doc: object | None,
    *,
    ctp_path: str = DEFAULT_CLIENT_TRAFFIC_POLICY_PATH,
) -> tuple[str, ...]:
    """Assert `ClientTrafficPolicy`'s own identity and the X-Forwarded-For peers it trusts."""
    if ctp_doc is None:
        return (f"{ctp_path} is missing — the edge states no client-IP trust at all",)
    out: list[str] = []
    out.extend(_client_traffic_policy_identity(ctp_path, ctp_doc))
    out.extend(_client_ip_trust(ctp_path, ctp_doc))
    return tuple(out)


def gated_owners(gate: hostclass.HostClasses) -> list[str]:
    """The owners of the `gated` rows — computed off the Host Classes, never a second list."""
    out: set[str] = set()
    for host in gate.hosts():
        owner = gate.owner_of(host)
        if owner is None:
            continue
        row = gate.row_of(owner)
        if row is None:
            continue
        klass = gateclass.row(row.get("edge"))
        if klass is not None and klass.ext_auth is gateclass.ExtAuth.NONE:
            out.add(owner)
    return sorted(out)


def diagnose(
    gate: hostclass.HostClasses,
    app_names: Iterable[str],
    route_rules: Sequence[tuple[str, Sequence[tuple[int, Mapping]]]],
    client_traffic_policy_doc: object | None,
    *,
    paths: GatePaths = GatePaths(),
    security_policy_docs: Mapping[str, object] | None = None,
    gateway_security_policy_doc: object = UNSET,
    envoy_proxy_doc: object = UNSET,
    reference_grant_doc: object | None = None,
) -> tuple[GateDiagnostic, ...]:
    """Run every Gate Class / Ext Auth assertion in report order."""
    out: list[GateDiagnostic] = []
    out.extend(
        GateDiagnostic("route_class", "route", msg)
        for msg in diagnose_route_class(gate, app_names)
    )
    gated = gated_owners(gate)
    docs = security_policy_docs or {}
    gateway_doc = None if gateway_security_policy_doc is UNSET else gateway_security_policy_doc
    out.extend(
        GateDiagnostic("gate_policy", "gate", msg)
        for msg in diagnose_gate_policy(
            docs,
            gated,
            gateway_doc=gateway_doc,
            gateway_path=paths.security_policy,
        )
    )
    out.extend(
        GateDiagnostic("reference_grant", "gate", msg)
        for msg in diagnose_reference_grant(reference_grant_doc, gated)
    )
    out.extend(
        GateDiagnostic("retired_route_filters", "retired", msg)
        for msg in diagnose_retired_route_filters(route_rules)
    )
    out.extend(
        GateDiagnostic("ext_auth_source", "edge", msg)
        for msg in diagnose_ext_auth_source(
            client_traffic_policy_doc, ctp_path=paths.client_traffic_policy
        )
    )
    return tuple(out)
