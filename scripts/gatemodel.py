"""The Gate Model: Gate Class, Envoy policy, OPA table and ClientTrafficPolicy judgements.

PURE INPUTS IN, DIAGNOSTICS OUT — keeps the Gate Class placement (`route_class`), the
`SecurityPolicy` shape (`gate_policy`), retired route filters, the `ClientTrafficPolicy` XFF
trust, the OPA hosts table (ADR-0085), the oauth2/ext_authz filter order and the route-level
gated policies behind one module over plain data (`HostClasses`, parsed YAML documents),
leaving `scripts/checks/gate.py` as thin `Snapshot` adapters.

WHERE THE POLICY TABLE IS (ADR-0085). It was Authelia's `access_control`, then Casdoor's
`init_data.json` `sites[]` (ADR-0078), and it is `apps/opa/configmap.yaml`'s `hosts.json` now:
one row per hostname, `gated`, evaluated by OPA from the edge's OIDC identity. A `gated` row
also names the Rauthy groups it admits (`groups` in the table, `gateGroups` on the registry
row) — the shape Authelia's `subject:` rule had; the value that reproduces it is `admins`,
the operator's group, since `user:zhao` was the whole of the old admission (ADR-0085 D6).
Casdoor's
Site table, its Applications and Permissions were retired with Casdoor (2026-12-16).

Opens no files, holds no `Snapshot` or `Finding`, and imports nothing beyond the standard
library, `gateclass`, `hostclass`, and `yamlshape`.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass

import gateclass
import hostclass
import yamlshape

DEFAULT_SECURITY_POLICY_PATH = "infrastructure/edge/securitypolicy.yaml"
DEFAULT_CLIENT_TRAFFIC_POLICY_PATH = "infrastructure/edge/clienttrafficpolicy.yaml"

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
    opa_table: str = "apps/opa/configmap.yaml"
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


def _gate_policy_identity(sp_file: str, sp: object) -> list[str]:
    out: list[str] = []
    metadata = yamlshape.read_mapping(
        out,
        sp_file,
        sp,
        "metadata",
        why="the namespace this policy lives in cannot be read, so whether it is the "
        "SecurityPolicy in `networking` that gates the edge is not weighed here",
    )
    if metadata is None:
        return out
    kind = sp.get("kind") if isinstance(sp, Mapping) else None
    if kind != "SecurityPolicy" or metadata.get("namespace") != "networking":
        return [f"{sp_file} must declare a SecurityPolicy in `networking`"]
    return []


def _gate_policy_targets(sp_file: str, spec: dict) -> list[str]:
    out: list[str] = []
    targets = yamlshape.read_list(
        out,
        sp_file,
        spec,
        "targetRefs",
        why="which Gateway this policy attaches to cannot be read, so whether the edge "
        "is the object it gates is not weighed here",
    )
    if targets is None:
        return out
    rows_idx, errs = yamlshape.items(targets, "targetRefs", dict)
    if errs:
        return [
            err.format(
                sp_file,
                "a targetRef that is not a mapping names no Gateway, so whether this policy "
                "attaches to the edge is not weighed here",
            )
            for err in errs
        ]
    if not any(t.get("kind") == "Gateway" and t.get("name") == "edge" for _, t in rows_idx):
        return [
            f"{sp_file}: targetRefs must name Gateway `edge` — a route-scoped gate "
            f"makes every app opt IN again, which is the regression ADR-0020 removed "
            f"(5 hand-mounted routes of 28)"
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
            f"Gateway's default AND the switch that keeps an unreachable auth server from "
            f"becoming an OPEN edge; an absent key is a decision nobody can read"
        )
    if "http" in ext:
        out.append(
            f"{sp_file}: extAuth.http is the pre-ADR-0085 shape (Casdoor's forward-auth). The "
            f"gate answers from OPA over `extAuth.grpc` now"
        )
    grpc = yamlshape.read_mapping(
        out,
        sp_file,
        ext,
        "grpc",
        prefix="extAuth",
        why="the gRPC backend that answers every decision cannot be read here, so whether "
        "it reaches OPA is not weighed",
    )
    if grpc is None:
        return out
    backends = yamlshape.read_list(
        out,
        sp_file,
        grpc,
        "backendRefs",
        prefix="extAuth.grpc",
        why="the Service the gate calls for every decision cannot be read, so whether "
        "it reaches opa:9191 is not weighed here",
    )
    if backends is not None:
        backend_rows, errs = yamlshape.items(backends, "extAuth.grpc.backendRefs", dict)
        if errs:
            out.extend(
                err.format(
                    sp_file,
                    "a backendRef that is not a mapping names no Service, so whether the gate "
                    "reaches opa:9191 is not weighed here",
                )
                for err in errs
            )
        elif not any(
            b.get("name") == "opa"
            and b.get("namespace") == "opa"
            and str(b.get("port")) == "9191"
            for _, b in backend_rows
        ):
            out.append(
                f"{sp_file}: extAuth.grpc.backendRefs must reach opa/opa:9191 — the gate's "
                f"authorizer (apps/opa, ADR-0085 D2)"
            )
    to_auth = _header_names(sp_file, "extAuth.headersToExtAuth", ext.get("headersToExtAuth"), out)
    if to_auth is not None:
        for need in ("cookie", "authorization", "x-forwarded-for", "x-forwarded-proto"):
            if need not in to_auth:
                out.append(
                    f"{sp_file}: extAuth.headersToExtAuth is missing {need!r}. Envoy Gateway's "
                    f"ext-auth forwards ONLY Host/Method/Path/Content-Length/Authorization "
                    f"unless this list says otherwise, and it only copies what the request "
                    f"carries: no `cookie` = no session ever, no `x-forwarded-for` = the auth "
                    f"server sees the connector pod instead of the client."
                )
        if "x-id-token" not in to_auth:
            out.append(
                f"{sp_file}: extAuth.headersToExtAuth is missing 'x-id-token'. Envoy's oidc "
                f"filter forwards the ID token on that header (forwardIDToken, in the gated "
                f"policy) and OPA verifies it — drop the header and every gated request is "
                f"denied (ADR-0085 D4)"
            )
    return out


def diagnose_gate_policy(
    sp_doc: object | None,
    *,
    path: str = DEFAULT_SECURITY_POLICY_PATH,
) -> tuple[str, ...]:
    """Assert the Gateway-scoped, fail-closed `SecurityPolicy` and its Ext Auth headers."""
    if sp_doc is None:
        return (f"{path} is missing — nothing gates the edge",)
    out = _gate_policy_identity(path, sp_doc)
    spec = yamlshape.read_mapping(
        out,
        path,
        sp_doc,
        "spec",
        why="the targetRefs, the extAuth block and the header lists that decide the gate "
        "cannot be read here, so not one of them is weighed",
    )
    if spec is None:
        return tuple(out)
    out.extend(_gate_policy_targets(path, spec))
    out.extend(_gate_policy_ext_auth(path, spec))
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


# ------------------------------------- the live table and the filter order (ADR-0085)

# What a `SecurityPolicy` at the route level needs (ADR-0085): the oidc block that logs the
# user in against Rauthy, and the Gateway-level `extAuth` block repeated. The values are
# asserted in `diagnose_gated_policies`; the shape lives here so the reader is one place.
OIDC_TOKEN_HEADER = "x-id-token"

UNSET: object = object()


def _one_line(err: Exception) -> str:
    """One exception as a single bounded line — a diagnostic, not a traceback."""
    return " ".join(str(err).split())[:120]


def read_opa_hosts(
    doc: object,
    *,
    table_file: str = "apps/opa/configmap.yaml",
) -> tuple[dict[str, dict] | None, list[str]]:
    """`hosts.json` from the OPA policy ConfigMap as {host: {"class", "paths", "groups"}}."""
    if doc is None:
        return None, [f"{table_file} is missing — the live gate table cannot be read"]
    if not isinstance(doc, Mapping):
        return None, [f"{table_file} is not a mapping"]
    data = doc.get("data")
    if not isinstance(data, Mapping):
        return None, [f"{table_file}: `data` is missing — the hosts table is not there"]
    raw = data.get("hosts.json")
    if not isinstance(raw, str) or not raw.strip():
        return None, [f"{table_file}: `data['hosts.json']` is empty or absent"]
    try:
        table = json.loads(raw)
    except (ValueError, TypeError) as err:
        return None, [f"{table_file}: hosts.json does not parse: {_one_line(err)}"]
    hosts = table.get("hosts") if isinstance(table, Mapping) else None
    if not isinstance(hosts, Mapping):
        return None, [f"{table_file}: hosts.json has no `hosts` mapping"]
    out: dict[str, dict] = {}
    msgs: list[str] = []
    for host, row in hosts.items():
        if not isinstance(host, str) or not isinstance(row, Mapping):
            msgs.append(f"{table_file}: `hosts` entry {host!r} is not a row mapping")
            continue
        klass = row.get("class")
        if klass not in ("gated", "bypass"):
            msgs.append(
                f"{table_file}: `hosts[{host!r}].class` is {klass!r}, not 'gated' or 'bypass'"
            )
            continue
        paths = row.get("paths", [])
        if not isinstance(paths, list) or not all(isinstance(x, str) for x in paths):
            msgs.append(f"{table_file}: `hosts[{host!r}].paths` is not a list of path prefixes")
            continue
        groups = row.get("groups")
        admitted = (
            tuple(g for g in groups if isinstance(g, str) and g)
            if isinstance(groups, list)
            else ()
        )
        if klass == "gated" and not admitted:
            msgs.append(
                f"{table_file}: `hosts[{host!r}].groups` is {groups!r} — a gated row must name "
                f"the Rauthy groups it admits, as a NON-EMPTY list of bare names "
                f"(`\"groups\": [\"admins\"]`). Without the key the Rego rule is undefined "
                f"and the name answers 403 to everyone; an empty list is the hole the key "
                f"exists to close — the gate then asks for a signature and admits any account "
                f"that can sign in, self-registered included (ADR-0085 D6)"
            )
        elif klass == "bypass" and groups is not None:
            msgs.append(
                f"{table_file}: `hosts[{host!r}]` is a `bypass` row and carries `groups` — a "
                f"bypass asks for no identity at all, so a group list there names a condition "
                f"nothing reads; the key belongs to `gated` rows alone"
            )
        out[host] = {"class": klass, "paths": tuple(paths), "groups": admitted}
    return out, msgs


def _rego_reads_groups(doc: object, *, table_file: str) -> list[str]:
    """The Rego must READ the table's `groups`; a data key nothing reads is a false gate.

    A MENTION check, not an evaluation: the package is plain text here, so this asserts that
    the row's list reaches a rule at all — the alternative is a table full of group lists
    that are decorative the day someone simplifies `gated` back to `claims` alone.
    """
    data = doc.get("data") if isinstance(doc, Mapping) else None
    rego = data.get("policy.rego") if isinstance(data, Mapping) else None
    if not isinstance(rego, str) or not rego.strip():
        return [
            f"{table_file}: `data['policy.rego']` is empty or absent — the gate's ConfigMap "
            f"carries no policy, so the table beside it is never consulted"
        ]
    unread = [token for token in ("row.groups", "claims.groups") if token not in rego]
    if unread:
        return [
            f"{table_file}: policy.rego never reads {' and '.join(unread)} — every `groups` "
            f"list in hosts.json would then be decorative, and the gate back to \"any account "
            f"that can sign in\" (ADR-0085 D6). Verify the identity's groups against the "
            f"row's, or drop the lists"
        ]
    return []


def _rego_jwks_params(doc: object, *, table_file: str) -> list[str]:
    """The JWKS `http.send` must use keys THIS OPA accepts — `cache_duration` is not one.

    THE DEFECT THIS CLOSES, measured 2026-12-16 against opa 1.23.2: `v1/topdown/http.go`'s
    `allowedKeyNames` carries `force_cache_duration_seconds`, and a `"cache_duration"` key
    (the v0 spelling) reaches the `default:` arm — `eval_type_error: http.send: operand 1
    invalid request parameters(s): {"cache_duration"}`, `status_code: 0`. The policy passes
    `raise_error: false`, so nothing logged and nothing failed loudly: `jwks` came back
    undefined, `claims` with it, and every gated host answered 403 for EVERYBODY from the
    commit that introduced the gate until this check existed.

    A MENTION CHECK, for the same reason `_rego_reads_groups` is one: the package is text
    here. It asserts the one key OPA rejects is absent and the one `force_cache` requires is
    present — not that the request is otherwise well formed.
    """
    data = doc.get("data") if isinstance(doc, Mapping) else None
    rego = data.get("policy.rego") if isinstance(data, Mapping) else None
    if not isinstance(rego, str):
        return []
    out: list[str] = []
    if '"cache_duration"' in rego:
        out.append(
            f"{table_file}: policy.rego passes `\"cache_duration\"` to http.send, which this "
            f"OPA REJECTS (measured 2026-12-16: `eval_type_error: http.send: operand 1 invalid "
            f"request parameters(s)` with `status_code: 0`, because v1's allowedKeyNames has "
            f"`force_cache_duration_seconds` and no `cache_duration`). With `raise_error: false` "
            f"the error is swallowed, `jwks` is undefined and every gated host answers 403 to "
            f"everybody — which is exactly what happened. Use `\"force_cache_duration_seconds\": "
            f"300` (an integer)"
        )
    if '"force_cache"' in rego and '"force_cache_duration_seconds"' not in rego:
        out.append(
            f"{table_file}: policy.rego sets `\"force_cache\"` without "
            f"`\"force_cache_duration_seconds\"`, which OPA refuses outright ('force_cache' set "
            f"but 'force_cache_duration_seconds' parameter is missing — measured) and "
            f"`raise_error: false` swallows it, so the JWKS never loads"
        )
    return out


def diagnose_hosts_table(
    gate: "hostclass.HostClasses",
    doc: object,
    *,
    table_file: str = "apps/opa/configmap.yaml",
) -> tuple[str, ...]:
    """The LIVE table (OPA's `hosts.json`) against the registry's `edge:` column (4c)."""
    hosts, msgs = read_opa_hosts(doc, table_file=table_file)
    out: list[str] = list(msgs)
    if hosts is None:
        return tuple(out)
    out.extend(_rego_reads_groups(doc, table_file=table_file))
    out.extend(_rego_jwks_params(doc, table_file=table_file))
    servable = set(gate.hosts())
    for host in sorted(servable):
        answer = gate.class_of(host)
        if answer is None or answer.klass is None:
            continue
        row = hosts.get(host)
        if row is None:
            out.append(
                f"{table_file}: no row for {host} — the table denies an undeclared host "
                f"(fail-closed), so this {answer.klass.name} name is unreachable"
            )
            continue
        want = (
            "gated"
            if gateclass.row(answer.klass.name).ext_auth is gateclass.ExtAuth.NONE
            else "bypass"
        )
        if row["class"] != want:
            out.append(
                f"{table_file}: {host} is class {answer.klass.name} but its row says "
                f"{row['class']!r}, not {want!r}"
            )
            continue
        if want == "gated":
            hops = tuple(answer.row.get("machinePaths") or ()) if answer.row is not None else ()
            if tuple(row["paths"]) != hops:
                out.append(
                    f"{table_file}: {host} declares paths {list(row['paths'])} but its registry "
                    f"row declares machinePaths {list(hops)} — the Machine Hop must agree on "
                    f"both sides"
                )
            admitted = tuple(answer.row.get("gateGroups") or ()) if answer.row is not None else ()
            if tuple(row["groups"]) != admitted:
                out.append(
                    f"{table_file}: {host} admits groups {list(row['groups'])} but its registry "
                    f"row declares gateGroups {list(admitted)} — the gate's ADMISSION must "
                    f"agree on both sides, the way `paths`/`machinePaths` must (ADR-0085 D6): "
                    f"the row is the declaration a reviewer agreed to, the table is what OPA "
                    f"actually reads, and a group name typed in only one of them admits "
                    f"nobody (or everybody, if it is the table that lost it)"
                )
    for host in sorted(set(hosts) - servable):
        out.append(
            f"{table_file}: declares a row for {host}, which no HTTPRoute serves — it guards "
            f"nothing today and would silently gate (or ungate) the name the day a route appears"
        )
    return tuple(out)


def diagnose_filter_order(
    doc: object,
    *,
    path: str = "infrastructure/edge/envoyproxy.yaml",
) -> tuple[str, ...]:
    """`EnvoyProxy.spec.filterOrder` must run oauth2 BEFORE ext_authz (ADR-0085 D3)."""
    if doc is None:
        return (f"{path} is missing — the gate's filter order cannot be read",)
    out: list[str] = []
    spec = yamlshape.read_mapping(
        out,
        path,
        doc,
        "spec",
        why="the filterOrder this check asserts cannot be read here",
    )
    if spec is None:
        return tuple(out)
    order = yamlshape.read_list(
        out,
        path,
        spec,
        "filterOrder",
        why="the order Envoy runs oauth2 and ext_authz in cannot be read here",
    )
    rows_idx, errs = yamlshape.items(order or [], "spec.filterOrder", dict)
    if errs:
        out.extend(err.format(path, "a filterOrder entry that is not a mapping names no filter") for err in errs)
        return tuple(out)
    if not any(
        r.get("name") == "envoy.filters.http.oauth2"
        and r.get("before") == "envoy.filters.http.ext_authz"
        for _, r in rows_idx
    ):
        out.append(
            f"{path}: spec.filterOrder must place envoy.filters.http.oauth2 before "
            f"envoy.filters.http.ext_authz — Envoy Gateway's default order runs ext_authz "
            f"FIRST, so the authorizer would see no identity on a gated request and deny it "
            f"before the login redirect (ADR-0085 D3)"
        )
    return tuple(out)


def diagnose_gated_policies(
    gate: "hostclass.HostClasses",
    app_names: Iterable[str],
    policies: Mapping[str, object],
    *,
    gateway_ext_auth: object = None,
    sp_path: str = DEFAULT_SECURITY_POLICY_PATH,
) -> tuple[str, ...]:
    """Each `gated` app row needs its route-level SecurityPolicy: `oidc` + the extAuth block."""
    out: list[str] = []
    owners: dict[str, str] = {}
    for host in sorted(gate.hosts()):
        answer = gate.class_of(host)
        if answer is None or answer.klass is None or answer.owner is None:
            continue
        if gateclass.row(answer.klass.name).ext_auth is not gateclass.ExtAuth.NONE:
            continue
        if answer.owner in set(app_names):
            owners[answer.owner] = host
    for app in sorted(owners):
        path = f"apps/{app}/securitypolicy.yaml"
        doc = policies.get(app)
        if doc is None:
            out.append(
                f"{path} is missing — {owners[app]} is gated, and a gated name needs its "
                f"route-level SecurityPolicy (oidc + the extAuth block) or the Gateway-level "
                f"policy is all it gets (no login, every request denied)"
            )
            continue
        spec = yamlshape.read_mapping(
            out, path, doc, "spec", why="the oidc and extAuth blocks cannot be read here"
        )
        if spec is None:
            continue
        targets = yamlshape.read_list(
            out, path, spec, "targetRefs", why="the route this policy attaches to cannot be read"
        )
        if not any(
            isinstance(t, Mapping) and t.get("kind") == "HTTPRoute" for t in (targets or [])
        ):
            out.append(f"{path}: targetRefs must name the app's HTTPRoute")
        oidc = yamlshape.read_mapping(
            out,
            path,
            spec,
            "oidc",
            why="the oidc login block this policy must carry cannot be read here",
        )
        if oidc is not None:
            provider = oidc.get("provider") if isinstance(oidc.get("provider"), Mapping) else {}
            if not provider.get("issuer"):
                out.append(f"{path}: oidc.provider.issuer is empty — the IdP is Rauthy")
            fwd = oidc.get("forwardIDToken")
            header = fwd.get("header") if isinstance(fwd, Mapping) else None
            if header != OIDC_TOKEN_HEADER:
                out.append(
                    f"{path}: oidc.forwardIDToken.header must be {OIDC_TOKEN_HEADER!r} — that is "
                    f"the header OPA verifies (ADR-0085 D4)"
                )
            if not oidc.get("cookieDomain"):
                out.append(
                    f"{path}: oidc.cookieDomain is unset — every gated host would then have its "
                    f"own login instead of one session for the zone"
                )
            if not isinstance(oidc.get("clientSecret"), Mapping) or not oidc["clientSecret"].get("name"):
                out.append(f"{path}: oidc.clientSecret must name the Secret with the client secret")
        if gateway_ext_auth is not None:
            ext = yamlshape.read_mapping(
                out, path, spec, "extAuth", why="the repeated extAuth block cannot be read here"
            )
            if ext is None or dict(ext) != dict(gateway_ext_auth):
                out.append(
                    f"{path}: the route-level extAuth block differs from {sp_path}'s — a route "
                    f"policy overrides the Gateway-level one whole, so this copy is the one "
                    f"that answers, and it must be the same gate"
                )
    return tuple(out)


def diagnose(
    gate: hostclass.HostClasses,
    app_names: Iterable[str],
    route_rules: Sequence[tuple[str, Sequence[tuple[int, Mapping]]]],
    security_policy_doc: object | None,
    client_traffic_policy_doc: object | None,
    *,
    paths: GatePaths = GatePaths(),
    opa_table_doc: object = UNSET,
    envoy_proxy_doc: object = UNSET,
    gated_policies: object = UNSET,
) -> tuple[GateDiagnostic, ...]:
    """Run every Gate Class / Ext Auth assertion in report order."""
    out: list[GateDiagnostic] = []
    out.extend(
        GateDiagnostic("route_class", "route", msg)
        for msg in diagnose_route_class(gate, app_names)
    )
    out.extend(
        GateDiagnostic("gate_policy", "gate", msg)
        for msg in diagnose_gate_policy(security_policy_doc, path=paths.security_policy)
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
    if opa_table_doc is not UNSET:
        out.extend(
            GateDiagnostic("ext_auth_source", "edge", msg)
            for msg in diagnose_hosts_table(gate, opa_table_doc, table_file=paths.opa_table)
        )
    if envoy_proxy_doc is not UNSET:
        out.extend(
            GateDiagnostic("ext_auth_source", "edge", msg)
            for msg in diagnose_filter_order(envoy_proxy_doc, path=paths.envoy_proxy)
        )
    if gated_policies is not UNSET:
        sp_doc = security_policy_doc if isinstance(security_policy_doc, Mapping) else None
        spec = sp_doc.get("spec") if sp_doc is not None else None
        ext_auth = spec.get("extAuth") if isinstance(spec, Mapping) else None
        out.extend(
            GateDiagnostic("ext_auth_source", "edge", msg)
            for msg in diagnose_gated_policies(
                gate,
                app_names,
                gated_policies if isinstance(gated_policies, Mapping) else {},
                gateway_ext_auth=ext_auth,
                sp_path=paths.security_policy,
            )
        )
    return tuple(out)
