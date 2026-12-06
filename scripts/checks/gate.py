"""Gate Class, OIDC, Envoy policy, and public surface checks: thin `Snapshot` adapters.

Pure domain logic lives in `scripts/gatemodel.py`, `scripts/hostclass.py`,
`scripts/gateclass.py`, and `scripts/publicsurface.py`.
This module adapts `Snapshot` to those pure interfaces and keeps `checks.__init__.ORDER`
unchanged while letting `checks.evaluate` run the six Gate/Ext Auth checks in a single
`gatemodel.diagnose(...)` pass.
"""

from __future__ import annotations

from lintrepo import Finding
from lintrepo import Snapshot

import gatemodel
import hostclass
import publicsurface
from ._common import (
    AUTHELIA,
    EDGE,
    _find,
    hostclasses_of,
    read_routes,
)

GATE_CHECKS = (
    "route_class",
    "authelia_oidc",
    "gate_bypass",
    "gate_policy",
    "retired_route_filters",
    "ext_auth_source",
)


def _authelia_model(snap: Snapshot) -> gatemodel.AutheliaModel:
    return gatemodel.read_authelia_configmap(
        snap.first_doc(snap.abs(AUTHELIA)),
        config_file=AUTHELIA,
    )


def evaluate_all(
    snap: Snapshot,
    *,
    gate: hostclass.HostClasses | None = None,
) -> tuple[dict[str, list[Finding]], hostclass.HostClasses]:
    """Run all six Gate Class / Ext Auth checks in one `gatemodel.diagnose(...)` pass."""
    routes = read_routes(snap)
    resolved_gate = hostclasses_of(snap, routes) if gate is None else gate
    sp_file = f"{EDGE}/securitypolicy.yaml"
    ctp_file = f"{EDGE}/clienttrafficpolicy.yaml"
    sp_doc = snap.first_doc(snap.abs(sp_file)) if snap.exists(sp_file) else None
    ctp_doc = snap.first_doc(snap.abs(ctp_file)) if snap.exists(ctp_file) else None
    route_rules = [(route.rel, route.rule_mappings) for route in routes]
    diagnostics = gatemodel.diagnose(
        resolved_gate,
        snap.apps,
        snap.first_doc(snap.abs(AUTHELIA)),
        route_rules,
        sp_doc,
        ctp_doc,
        paths=gatemodel.GatePaths(
            authelia_config=AUTHELIA,
            security_policy=sp_file,
            client_traffic_policy=ctp_file,
        ),
    )
    grouped: dict[str, list[Finding]] = {name: [] for name in GATE_CHECKS}
    for diag in diagnostics:
        grouped[diag.check].append(_find(diag.label, diag.message))
    return grouped, resolved_gate


def route_class(snap: Snapshot) -> list[Finding]:
    """Every route-bearing row must declare an `edge:` Gate Class — in BOTH registries."""
    gate = hostclasses_of(snap)
    return [_find("route", msg) for msg in gatemodel.diagnose_route_class(gate, snap.apps)]


def authelia_oidc(snap: Snapshot) -> list[Finding]:
    """Every OIDC `client_secret` must decode under go-crypt's crypt(3) alphabet."""
    model = _authelia_model(snap)
    return [_find("oidc", msg) for msg in gatemodel.diagnose_authelia_oidc(model)]


def gate_bypass(snap: Snapshot) -> list[Finding]:
    """Check 4b: the policy table against the Gate Class table's ext-auth column."""
    gate = hostclasses_of(snap)
    model = _authelia_model(snap)
    return [
        _find("edge", msg)
        for msg in gatemodel.diagnose_gate_bypass(gate, model, authelia_file=AUTHELIA)
    ]


def retired_route_filters(snap: Snapshot) -> list[Finding]:
    """A route still mounting `authelia-forward-auth` names a Middleware nobody serves."""
    # Pre-parsed rules, not the raw documents (#476): `read_routes` already walked each
    # route once, so this check hands the model the one field it judges from `filters` down.
    route_rules = [(route.rel, route.rule_mappings) for route in read_routes(snap)]
    return [_find("retired", msg) for msg in gatemodel.diagnose_retired_route_filters(route_rules)]


def gate_policy(snap: Snapshot) -> list[Finding]:
    """The gate itself: Gateway-scoped, fail-closed `SecurityPolicy` and headers."""
    sp_file = f"{EDGE}/securitypolicy.yaml"
    sp_doc = snap.first_doc(snap.abs(sp_file)) if snap.exists(sp_file) else None
    return [_find("gate", msg) for msg in gatemodel.diagnose_gate_policy(sp_doc, path=sp_file)]


def ext_auth_source(snap: Snapshot) -> list[Finding]:
    """Check 4c: `access_control` host/network rules and `ClientTrafficPolicy` XFF trust."""
    gate = hostclasses_of(snap)
    model = _authelia_model(snap)
    ctp_file = f"{EDGE}/clienttrafficpolicy.yaml"
    ctp_doc = snap.first_doc(snap.abs(ctp_file)) if snap.exists(ctp_file) else None
    return [
        _find("edge", msg)
        for msg in gatemodel.diagnose_ext_auth_source(gate, model, ctp_doc, ctp_path=ctp_file)
    ]


TF_CLOUDFLARE = "terraform/cloudflare"
TF_CLOUDFLARE_LOCALS = f"{TF_CLOUDFLARE}/locals.tf"
TF_CLOUDFLARE_TUNNEL = f"{TF_CLOUDFLARE}/tunnel.tf"
TF_CLOUDFLARE_SAAS = f"{TF_CLOUDFLARE}/saas.tf"
TF_CLOUDFLARE_ENROLL = f"{TF_CLOUDFLARE}/enroll.tf"


def public_surface(
    snap: Snapshot,
    *,
    gate: hostclass.HostClasses | None = None,
) -> list[Finding]:
    """The public allowlist (ADR-0051): one field, one set, three projections, no wildcard."""
    out: list[Finding] = []
    for rel in (TF_CLOUDFLARE_TUNNEL, TF_CLOUDFLARE_LOCALS):
        if rel not in snap.tracked:
            return [_find("edge", f"{rel} is missing — the public surface has no declaration at all")]
    if TF_CLOUDFLARE_SAAS not in snap.tracked:
        return [
            _find(
                "edge",
                f"{TF_CLOUDFLARE_SAAS} is missing — a `preferred: true` row publishes a DNS-only "
                f"record, and a grey name with no custom hostname is refused by the edge with "
                f"`1000 DNS points to prohibited IP` (ADR-0053). Nothing else in the repo declares "
                f"the thing that serves it",
            )
        ]
    if TF_CLOUDFLARE_ENROLL in snap.tracked:
        out.append(
            _find(
                "edge",
                f"{TF_CLOUDFLARE_ENROLL} is back — it was the Egress Gate's redirect rule "
                f"(ADR-0047 D1) and ADR-0051 retired the gate with the public edge: no name is "
                f"reachable by anyone any more, so there is no un-enrolled egress to redirect. "
                f"A redirect here needs a public page to point at, and `apps/enroll` is gone",
            )
        )

    resolved_gate = hostclasses_of(snap) if gate is None else gate
    zone = _zone_of(resolved_gate)
    allowed = set(resolved_gate.public_hosts()) | ({f"router-ssh.{zone}"} if zone else set())
    messages = publicsurface.diagnose(
        snap.read_text(snap.abs(TF_CLOUDFLARE_TUNNEL)),
        snap.read_text(snap.abs(TF_CLOUDFLARE_LOCALS)),
        snap.read_text(snap.abs(TF_CLOUDFLARE_SAAS)),
        allowed_hosts=allowed,
        paths=publicsurface.PublicSurfacePaths(
            locals=TF_CLOUDFLARE_LOCALS,
            tunnel=TF_CLOUDFLARE_TUNNEL,
            saas=TF_CLOUDFLARE_SAAS,
        ),
    )
    out.extend(_find("edge", msg) for msg in messages)
    return out


def _zone_of(gate: hostclass.HostClasses) -> str:
    """The zone, read off the hostnames the routes serve — never a second constant."""
    for host in sorted(gate.hosts()):
        if "." in host:
            return host.split(".", 1)[1]
    return ""
