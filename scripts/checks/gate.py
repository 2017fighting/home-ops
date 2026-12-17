"""Gate Class, OIDC, Envoy policy, and public surface checks: thin `Snapshot` adapters.

Pure domain logic lives in `scripts/gatemodel.py`, `scripts/hostclass.py`,
`scripts/gateclass.py`, and `scripts/publicsurface.py`.
This module adapts `Snapshot` to those pure interfaces: `evaluate_all(snap)` runs the six
Gate/Ext Auth checks in a single `gatemodel.diagnose(...)` pass, and `public_surface(snap)`
runs `publicsurface.diagnose(...)`. Both share `hostclasses_of(snap)` via `Snapshot` caching.
"""

from __future__ import annotations

from lintrepo import Finding
from lintrepo import Snapshot

import gatemodel
import publicsurface
from ._common import (
    EDGE,
    ENVOY_GATEWAY_CHART,
    ENVOY_PATCH_POLICY,
    _find,
    all_rows,
    hostclasses_of,
    read_routes,
)

GATE_CHECKS = (
    "route_class",
    "gate_policy",
    "retired_route_filters",
    "ext_auth_source",
)


def evaluate_all(snap: Snapshot) -> dict[str, list[Finding]]:
    """Run every Gate Class / Ext Auth check in one `gatemodel.diagnose(...)` pass."""
    routes = read_routes(snap)
    resolved_gate = hostclasses_of(snap)
    sp_file = f"{EDGE}/securitypolicy.yaml"
    ctp_file = f"{EDGE}/clienttrafficpolicy.yaml"
    ctp_doc = snap.first_doc(snap.abs(ctp_file)) if snap.exists(ctp_file) else None
    ep_file = f"{EDGE}/envoyproxy.yaml"
    epp_file = ENVOY_PATCH_POLICY
    ep_doc = snap.first_doc(snap.abs(ep_file)) if snap.exists(ep_file) else None
    epp_doc = snap.first_doc(snap.abs(epp_file)) if snap.exists(epp_file) else None
    # The GATEWAY-level policy is asserted ABSENT with extAuth (ADR-0091 D3 amended): the gate
    # is each gated row's own apps/<app>/securitypolicy.yaml, collected below.
    gateway_sp_doc = snap.first_doc(snap.abs(sp_file)) if snap.exists(sp_file) else None
    security_policy_docs: dict[str, object] = {}
    for rel in sorted(snap.tracked):
        parts = rel.split("/")
        if len(parts) == 3 and parts[0] == "apps" and parts[2] == "securitypolicy.yaml":
            doc = snap.first_doc(snap.abs(rel))
            if doc is not None:
                security_policy_docs[rel] = doc
    chart_text = (
        snap.read_text(snap.abs(ENVOY_GATEWAY_CHART)) if ENVOY_GATEWAY_CHART in snap.tracked else None
    )
    route_rules = [(route.rel, route.rule_mappings) for route in routes]
    diagnostics = gatemodel.diagnose(
        resolved_gate,
        snap.apps,
        route_rules,
        ctp_doc,
        paths=gatemodel.GatePaths(
            security_policy=sp_file,
            client_traffic_policy=ctp_file,
            envoy_patch_policy=epp_file,
            envoy_proxy=ep_file,
            envoy_gateway_chart=ENVOY_GATEWAY_CHART,
        ),
        security_policy_docs=security_policy_docs,
        gateway_security_policy_doc=gateway_sp_doc,
        envoy_patch_policy_doc=epp_doc,
        envoy_proxy_doc=ep_doc,
        envoy_gateway_chart_text=chart_text,
    )
    grouped: dict[str, list[Finding]] = {name: [] for name in GATE_CHECKS}
    for diag in diagnostics:
        grouped[diag.check].append(_find(diag.label, diag.message))
    return grouped


TF_CLOUDFLARE = "terraform/cloudflare"
TF_CLOUDFLARE_LOCALS = f"{TF_CLOUDFLARE}/locals.tf"
TF_CLOUDFLARE_TUNNEL = f"{TF_CLOUDFLARE}/tunnel.tf"
TF_CLOUDFLARE_SAAS = f"{TF_CLOUDFLARE}/saas.tf"
TF_CLOUDFLARE_WAF = f"{TF_CLOUDFLARE}/waf.tf"
TF_CLOUDFLARE_MTLS = f"{TF_CLOUDFLARE}/mtls.tf"
TF_CLOUDFLARE_ENROLL = f"{TF_CLOUDFLARE}/enroll.tf"


def public_surface(snap: Snapshot) -> list[Finding]:
    """The public allowlist (ADR-0051) and the certificate gate on part of it (ADR-0063)."""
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

    resolved_gate = hostclasses_of(snap)
    zone = _zone_of(resolved_gate)
    allowed = set(resolved_gate.public_hosts()) | ({f"router-ssh.{zone}"} if zone else set())
    # The mTLS declarations are handed over only when they are TRACKED, so a fixture that predates
    # them is not accused of missing files — but a row that says `mtls: true` makes the model
    # REQUIRE them (`expect_mtls`), so the leniency cannot hide a half-landed gate.
    optional = {
        path: (snap.read_text(snap.abs(path)) if path in snap.tracked else None)
        for path in (TF_CLOUDFLARE_WAF, TF_CLOUDFLARE_MTLS)
    }
    expect_mtls = any(row.get("mtls") is True for row in all_rows(snap).values())
    messages = publicsurface.diagnose(
        snap.read_text(snap.abs(TF_CLOUDFLARE_TUNNEL)),
        snap.read_text(snap.abs(TF_CLOUDFLARE_LOCALS)),
        snap.read_text(snap.abs(TF_CLOUDFLARE_SAAS)),
        allowed_hosts=allowed,
        waf_text=optional[TF_CLOUDFLARE_WAF],
        mtls_text=optional[TF_CLOUDFLARE_MTLS],
        expect_mtls=expect_mtls,
        paths=publicsurface.PublicSurfacePaths(
            locals=TF_CLOUDFLARE_LOCALS,
            tunnel=TF_CLOUDFLARE_TUNNEL,
            saas=TF_CLOUDFLARE_SAAS,
            waf=TF_CLOUDFLARE_WAF,
            mtls=TF_CLOUDFLARE_MTLS,
        ),
    )
    out.extend(_find("edge", msg) for msg in messages)
    return out


def _zone_of(gate: object) -> str:
    """The zone, read off the hostnames the routes serve — never a second constant."""
    for host in sorted(gate.hosts()):
        if "." in host:
            return host.split(".", 1)[1]
    return ""
