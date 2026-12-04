"""The Gate Model: pure policy, OIDC digest, bypass reconciliation, and Ext Auth judgements.

PURE INPUTS IN, DIAGNOSTICS OUT — deepens the Gate Class, OIDC digest, `SecurityPolicy`,
retired route-filter, and `ClientTrafficPolicy` / Ext Auth source rules behind plain data
interfaces (`HostClasses`, `AutheliaModel`, parsed YAML documents), leaving `scripts/checks/gate.py`
as thin `Snapshot` adapters.

`diagnose(...)` parses `apps/authelia/configmap.yaml`'s `configuration.yml` into `AutheliaModel`
ONCE across all Authelia consumers (`authelia_oidc`, `gate_bypass`, `ext_auth_source`) and keeps
cross-seam details (OIDC crypt(3) alphabet rules, `NOT_A_MAPPING` skipping, `NetworkScope`
checking, `KNOWN_NETWORKS`, and Envoy policy chain guards) inside this module.

Opens no files, holds no `Snapshot` or `Finding`, and imports nothing beyond the standard
library, `autheliamodel`, `gateclass`, `hostclass`, and `yamlshape`.
"""

from __future__ import annotations

from collections.abc import Iterable
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass

import autheliamodel
import gateclass
import hostclass
import yamlshape

DEFAULT_AUTHELIA_PATH = "apps/authelia/configmap.yaml"
DEFAULT_SECURITY_POLICY_PATH = "infrastructure/edge/securitypolicy.yaml"
DEFAULT_CLIENT_TRAFFIC_POLICY_PATH = "infrastructure/edge/clienttrafficpolicy.yaml"

_CRYPT_ALPHABET = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789./")

# KNOWN_NETWORKS is the ONE place a network may be named, for BOTH questions a CIDR
# answers (which peer the edge trusts, which network an Authelia rule may scope to).
# Measured, never derived: the terraform root once declared `pod_cidr` (10.42.0.0/16),
# which is NOT what the Nodes report (#165). A LAN-only app needs its client network added
# here first — that friction is the point.
KNOWN_NETWORKS: dict[str, str] = {
    "10.244.0.0/16": "the pod network — `kubectl get nodes -o jsonpath='{.spec.podCIDR}'` "
    "reports 10.244.{0,1,2}.0/24",
}


@dataclass(frozen=True)
class GatePaths:
    """Caller-supplied repository paths inserted into diagnostic messages."""

    authelia_config: str = DEFAULT_AUTHELIA_PATH
    security_policy: str = DEFAULT_SECURITY_POLICY_PATH
    client_traffic_policy: str = DEFAULT_CLIENT_TRAFFIC_POLICY_PATH


@dataclass(frozen=True)
class GateDiagnostic:
    """One Gate/Ext Auth diagnostic tagged with its check name and report label."""

    check: str
    label: str
    message: str


def known_networks_help() -> str:
    """The allowlist WITH its justifications — the why is what a reader needs."""
    return "; ".join(f"{cidr} ({why})" for cidr, why in KNOWN_NETWORKS.items())


def _require_known_network(out: list[str], cidr: str, where: str) -> None:
    """Reject a wildcard, then reject any network this cluster does not have."""
    if cidr in {"0.0.0.0/0", "::/0"}:
        out.append(
            f"{where} uses {cidr} — every peer may then forge X-Forwarded-For (the frp-era "
            f"PROXY-protocol rule this repo deleted for exactly that reason)"
        )
        return
    if cidr not in KNOWN_NETWORKS:
        out.append(
            f"{where} uses {cidr}, which is not a network this cluster has — a CIDR that "
            f"matches nothing fails silently (authelia logs no unmatched rule). Known: "
            f"{known_networks_help()}"
        )


def _read_mapping(
    out: list[str],
    where: str,
    root: object,
    *path: str,
    why: str,
    prefix: str = "",
) -> dict | None:
    val, err = yamlshape.mapping(root, *path, prefix=prefix)
    if err is not None:
        out.append(err.format(where, why))
        return None
    return val


def _read_list(
    out: list[str],
    where: str,
    root: object,
    *path: str,
    why: str,
    prefix: str = "",
    want: str = "a list",
) -> list | None:
    val, err = yamlshape.listing(root, *path, prefix=prefix, want=want)
    if err is not None:
        out.append(err.format(where, why))
        return None
    return val


def read_authelia_configmap(
    configmap_doc: object,
    *,
    config_file: str = DEFAULT_AUTHELIA_PATH,
) -> autheliamodel.AutheliaModel:
    """Parse an Authelia ConfigMap document's `data.configuration.yml` into `AutheliaModel`.

    A `data:` that is not a mapping is read as no text at all, which `autheliamodel.read`
    answers as empty/absent: a shape a file can contain must never be a traceback.
    """
    data = configmap_doc.get("data") if isinstance(configmap_doc, Mapping) else None
    config_text = data.get("configuration.yml", "") if isinstance(data, Mapping) else ""
    return autheliamodel.read(
        config_text,
        labels=autheliamodel.AutheliaLabels(config_file=config_file),
    )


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
            f"check 4b cannot weigh the Authelia bypass table against it, and `public: true` "
            f"(legal on native/machine only) cannot be judged"
        )
    return tuple(out)


# --------------------------------------------------------------- authelia_oidc


def diagnose_authelia_oidc(model: autheliamodel.AutheliaModel) -> tuple[str, ...]:
    """Every OIDC `client_secret` must decode under go-crypt's crypt(3) alphabet."""
    out: list[str] = [d.message for d in model.diagnostics_for("oidc")]
    for client in model.oidc_clients:
        secret = client.client_secret
        parts = secret.split("$")
        cid = client.client_id
        if not secret.startswith("$pbkdf2-"):
            out.append(f"authelia oidc client {cid}: client_secret is not a $pbkdf2-$ digest")
            continue
        if (
            len(parts) != 5
            or parts[1] != "pbkdf2-sha512"
            or not parts[2].isdigit()
            or not parts[3]
            or not parts[4]
        ):
            out.append(
                f"authelia oidc client {cid}: digest {secret[:40]}… is not "
                f"$pbkdf2-sha512$<iter>$<salt>$<key>"
            )
            continue
        for label, part, nbytes in (("salt", parts[3], 16), ("key", parts[4], 64)):
            chars = len(part) * 6 // 8  # raw (unpadded) base64: 4 chars per 3 bytes
            if set(part) - _CRYPT_ALPHABET:
                out.append(
                    f"authelia oidc client {cid}: digest {label} has characters outside the "
                    f"crypt(3) base64 alphabet (A-Za-z0-9./ — go-crypt, NOT standard +/); "
                    f"authelia will crashloop on this config. Regenerate with the header recipe"
                )
            elif chars != nbytes:
                out.append(
                    f"authelia oidc client {cid}: digest {label} is {len(part)} chars "
                    f"({chars}B decoded), expected the {nbytes}B encoding — regenerate"
                )
    return tuple(out)


# --------------------------------------------------------- 4b. gate_bypass


def _authelia_unenumerable(authelia_file: str) -> str:
    return (
        f"{authelia_file}: `configuration.yml`'s bypass rules name at least one domain that is not a "
        f"literal hostname, so the set of bypassed names cannot be enumerated offline — the "
        f"sso/native/machine direction (an app whose row asks for `bypass` and has no rule) is "
        f"declined for this run rather than decided from a list nobody read: a wildcard here "
        f"may be the very exemption such a name is looking for"
    )


def _authelia_cannot_judge(
    host: str, verdict: autheliamodel.Verdict, authelia_file: str
) -> list[str]:
    shadow = (
        f"; it sits below rule #{verdict.shadowed}, which may match the name first "
        f"(access_control is first-match-wins)"
        if verdict.shadowed is not None
        else ""
    )
    return [
        f"cannot judge {host}: {cause.message}{shadow} — the Gate Class table's "
        f"ext-auth column says this name's placement is decided by {authelia_file}, and a "
        f"placement nobody can read is not a placement the rows may assume"
        for cause in verdict.causes
    ]


def _authelia_missing(
    host: str, klass: str, verdict: autheliamodel.Verdict, model: autheliamodel.AutheliaModel
) -> str:
    shadow = (
        f" A bypass rule at #{verdict.shadowed} does name it, but rule #{verdict.rule} matches "
        f"first — access_control is first-match-wins, so that rule never runs."
        if verdict.shadowed is not None
        else ""
    )
    # A `networks:` rule's domains are as-written, so a non-string entry is skipped here.
    scoped = [
        r for r in model.scoped_rules if host in {d.lower() for d in r.domains if isinstance(d, str)}
    ]
    carve = (
        f" The only rule naming it is scoped to {list(scoped[0].networks)} — a `networks:` "
        f"carve-out answers for a slice of clients, not for the app."
        if scoped
        else ""
    )
    return (
        f"{host} is {klass} but authelia has no bypass rule for it — forward-auth will block "
        f"a client that cannot answer it (the Gate Class table's ext-auth column says "
        f"`bypass` for {klass}).{shadow}{carve}"
    )


def _authelia_stray(host: str, owner: str | None, row: Mapping[str, object] | None) -> str:
    if owner is None:
        return (
            f"authelia bypasses {host} but no row in either ResourceSet classifies it "
            f"sso/native/machine — a `gated` app listed here is ungated, and so is a name "
            f"nothing registers"
        )
    if row is None:
        return (
            f"authelia bypasses {host} but {owner} has no row in either ResourceSet — check 1 "
            f"names the app with no registration, and this rule is what exempts its name from "
            f"the gate in the meantime"
        )
    declared = row.get("edge")
    if declared is None:
        return (
            f"authelia bypasses {host} but its row ({owner}) declares no `edge:` Gate Class — "
            f"that absence is `route_class`'s finding, and the table cannot place a name it "
            f"does not classify, so this rule is what leaves it ungated"
        )
    return (
        f"authelia bypasses {host} but its row ({owner}) declares edge: {declared!r}, which is "
        f"not a Gate Class — check 1b names the typo, and the table says the name is gated, so "
        f"this rule would leave it ungated"
    )


def diagnose_gate_bypass(
    gate: hostclass.HostClasses,
    model: autheliamodel.AutheliaModel,
    *,
    authelia_file: str = DEFAULT_AUTHELIA_PATH,
) -> tuple[str, ...]:
    """Compare Authelia's `access_control` bypass rules against the Gate Class ext-auth column."""
    if not model.table_readable:
        return tuple(d.message for d in model.diagnostics_for("table"))

    out: list[str] = [d.message for d in model.diagnostics_for("rule")]
    enumerable = model.bypass_domains is not None
    if not enumerable:
        out.append(_authelia_unenumerable(authelia_file))

    candidates = set(gate.hosts())
    if enumerable and model.bypass_domains is not None:
        candidates |= model.bypass_domains
    for host in sorted(candidates):
        answer = gate.class_of(host)
        owner = answer.owner if answer is not None else None
        row = answer.row if answer is not None else None
        declared = row.get("edge") if row else None
        klass = answer.klass if answer is not None else None
        verdict = model.bypass(host)
        if verdict.placement is autheliamodel.Bypass.UNKNOWABLE:
            out.extend(_authelia_cannot_judge(host, verdict, authelia_file))
            continue
        if klass is not None and klass.ext_auth is gateclass.ExtAuth.BYPASS:
            if verdict.placement is autheliamodel.Bypass.ABSENT and enumerable:
                out.append(_authelia_missing(host, klass.name, verdict, model))
            continue
        if verdict.placement is autheliamodel.Bypass.BYPASS:
            if declared is None and answer is not None and answer.origin is hostclass.Registry.PIVOT:
                # Infra Pivot absence is `route_class`'s finding; avoid double-reporting it here.
                continue
            out.append(_authelia_stray(host, owner, row))
    return tuple(out)


# --------------------------------------------------------------- gate_policy


def _gate_policy_identity(sp_file: str, sp: object) -> list[str]:
    out: list[str] = []
    metadata = _read_mapping(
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
    targets = _read_list(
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
    ext = _read_mapping(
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
            f"Gateway's default AND the switch that keeps a broken Authelia from "
            f"becoming an OPEN edge; an absent key is a decision nobody can read"
        )
    http = _read_mapping(
        out,
        sp_file,
        ext,
        "http",
        prefix="extAuth",
        why="the ext-authz path, the Service it reaches and the headers it forwards "
        "cannot be read here, so none of them is weighed",
    )
    if http is None:
        return out
    if http.get("path") != "/api/authz/ext-authz/":
        out.append(
            f"{sp_file}: extAuth.http.path is {http.get('path')!r} — the ext_authz "
            f"endpoint is /api/authz/ext-authz/ (the forward-auth endpoint answers a "
            f"different request shape)"
        )
    backends = _read_list(
        out,
        sp_file,
        http,
        "backendRefs",
        prefix="extAuth.http",
        why="the Service the gate calls for every decision cannot be read, so whether "
        "it reaches authelia:9091 is not weighed here",
    )
    if backends is not None:
        backend_rows, errs = yamlshape.items(backends, "extAuth.http.backendRefs", dict)
        if errs:
            out.extend(
                err.format(
                    sp_file,
                    "a backendRef that is not a mapping names no Service, so whether the gate "
                    "reaches authelia:9091 is not weighed here",
                )
                for err in errs
            )
        elif not any(
            b.get("name") == "authelia" and str(b.get("port")) == "9091" for _, b in backend_rows
        ):
            out.append(f"{sp_file}: extAuth.http.backendRefs must reach authelia:9091")
    to_auth = _header_names(sp_file, "extAuth.headersToExtAuth", ext.get("headersToExtAuth"), out)
    if to_auth is not None:
        for need in ("cookie", "authorization", "x-forwarded-for", "x-forwarded-proto"):
            if need not in to_auth:
                out.append(
                    f"{sp_file}: extAuth.headersToExtAuth is missing {need!r}. Envoy Gateway's "
                    f"HTTP ext-authz forwards ONLY Host/Method/Path/Content-Length/Authorization "
                    f"unless this list says otherwise: no `cookie` = no session ever, no "
                    f"`x-forwarded-for` = Authelia sees the connector pod instead of the client. "
                    f"Neither errors."
                )
    to_backend = _header_names(
        sp_file, "extAuth.http.headersToBackend", http.get("headersToBackend"), out
    )
    if to_backend is not None:
        for need in ("remote-user", "remote-groups", "remote-email", "remote-name"):
            if need not in to_backend:
                out.append(f"{sp_file}: extAuth.http.headersToBackend is missing {need!r}")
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
    spec = _read_mapping(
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
    route_docs: Sequence[tuple[str, object]],
) -> tuple[str, ...]:
    """Flag HTTPRoutes still mounting the retired `authelia-forward-auth` filter."""
    out: list[str] = []
    legacy_filter: set[str] = set()
    for rel, doc in route_docs:
        raw_spec = doc.get("spec") if isinstance(doc, Mapping) else None
        raw_rules = raw_spec.get("rules") if isinstance(raw_spec, Mapping) else None
        if not isinstance(raw_rules, list):
            continue  # check 12 (`routes`) owns unreadable route-level `spec` / `rules` shapes
        for ri, rule in enumerate(raw_rules):
            if not isinstance(rule, Mapping):
                continue  # check 12 (`routes`) owns non-mapping rule entries
            filters = _read_list(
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
                flt_map = _read_mapping(
                    out,
                    rel,
                    flt,
                    prefix=f"spec.rules[{ri}].filters[{fi}]",
                    why="a filter that is not a mapping names no Middleware, so whether "
                    "it is the retired one is not weighed here",
                )
                if flt_map is None:
                    continue
                ext = _read_mapping(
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
    metadata = _read_mapping(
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
    spec = _read_mapping(
        out,
        ctp_file,
        ctp,
        "spec",
        why="the targetRefs and the client-IP detection this check asserts — the whole "
        "X-Forwarded-For boundary — cannot be read here",
    )
    if spec is None:
        return out
    targets = _read_list(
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
    xff = _read_mapping(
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
    trusted = _read_list(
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
            f"so every request reaches Authelia as the connector's pod address with "
            f"nothing red anywhere"
        )
    for net in trusted_ips:
        _require_known_network(out, net, f"{ctp_file} clientIPDetection.xForwardedFor.trustedCIDRs")
    return out


def diagnose_ext_auth_source(
    gate: hostclass.HostClasses,
    model: autheliamodel.AutheliaModel,
    ctp_doc: object | None,
    *,
    ctp_path: str = DEFAULT_CLIENT_TRAFFIC_POLICY_PATH,
) -> tuple[str, ...]:
    """Assert `access_control` host/network soundness and `ClientTrafficPolicy` XFF trust."""
    out: list[str] = []
    servable_names = gate.hosts()

    for rule in model.rules:
        if autheliamodel.NOT_A_MAPPING in rule.predicates:
            continue  # `gate_bypass` reports non-mapping rules; no `policy` or `domain` here
        where = f"authelia access_control rule #{rule.number} ({rule.policy})"
        for host in rule.domains:
            if str(host) not in servable_names:
                out.append(
                    f"{where} names {host}, which no "
                    f"HTTPRoute serves — it guards no real object today, and the day a "
                    f"route with that name appears it exempts it without a word"
                )
        if rule.scope.kind is autheliamodel.NetworkScope.Kind.UNREADABLE:
            out.append(
                yamlshape.ShapeError(
                    "networks:",
                    type(rule.scope.raw).__name__,
                    "a string or a list of CIDRs",
                ).format(
                    where,
                    "the network this rule scopes its policy to cannot be weighed against the "
                    "networks this cluster has, and an unreadable scope is not the empty one "
                    "(which is every client)",
                )
            )
            continue
        if rule.scope.cidrs and not rule.domains:
            out.append(
                f"{where} scopes a policy to {list(rule.scope.cidrs)} but "
                f"names no literal `domain` — a `domain_regex` is not accepted for network "
                f"scoping: the rule must name the object it guards, and 'whatever matches the "
                f"regex' is the operator fallback's job (which takes no networks)"
            )
        for net in rule.scope.cidrs:
            _require_known_network(out, net, where)

    if ctp_doc is None:
        out.append(f"{ctp_path} is missing — the edge states no client-IP trust at all")
    else:
        out.extend(_client_traffic_policy_identity(ctp_path, ctp_doc))
        out.extend(_client_ip_trust(ctp_path, ctp_doc))
    return tuple(out)


# --------------------------------------------------- unified single-pass entry


def diagnose(
    gate: hostclass.HostClasses,
    app_names: Iterable[str],
    authelia_configmap_doc: object,
    route_docs: Sequence[tuple[str, object]],
    security_policy_doc: object | None,
    client_traffic_policy_doc: object | None,
    *,
    paths: GatePaths = GatePaths(),
) -> tuple[GateDiagnostic, ...]:
    """Run every Gate Class / Ext Auth assertion in report order, reading `AutheliaModel` once."""
    model = read_authelia_configmap(authelia_configmap_doc, config_file=paths.authelia_config)
    out: list[GateDiagnostic] = []
    out.extend(
        GateDiagnostic("route_class", "route", msg)
        for msg in diagnose_route_class(gate, app_names)
    )
    out.extend(
        GateDiagnostic("authelia_oidc", "oidc", msg)
        for msg in diagnose_authelia_oidc(model)
    )
    out.extend(
        GateDiagnostic("gate_bypass", "edge", msg)
        for msg in diagnose_gate_bypass(gate, model, authelia_file=paths.authelia_config)
    )
    out.extend(
        GateDiagnostic("gate_policy", "gate", msg)
        for msg in diagnose_gate_policy(security_policy_doc, path=paths.security_policy)
    )
    out.extend(
        GateDiagnostic("retired_route_filters", "retired", msg)
        for msg in diagnose_retired_route_filters(route_docs)
    )
    out.extend(
        GateDiagnostic("ext_auth_source", "edge", msg)
        for msg in diagnose_ext_auth_source(
            gate,
            model,
            client_traffic_policy_doc,
            ctp_path=paths.client_traffic_policy,
        )
    )
    return tuple(out)
