"""The Public Surface Model: ADR-0051/0053 Cloudflare HCL invariants in one pure module.

PURE TEXT IN, DIAGNOSTICS OUT — `diagnose(tunnel_text, locals_text, saas_text, *,
allowed_hosts=..., paths=...)` inspects the Cloudflare tunnel, locals, and custom-hostname
HCL declarations offline via `tfread`, and returns formatted diagnostic sentences. It opens
no files, holds no `Snapshot` or `Finding`, and imports nothing beyond the standard library
and `tfread`.

WHY A PURE MODEL: `scripts/checks/gate.py` previously embedded ~170 lines of raw HCL regex/block
inspection inline and forced pure-HCL unit tests through the 50-file `SPINE` `FixtureTree`.
Isolating the HCL analysis behind `diagnose()` lets `gate.py` act solely as a `Snapshot` +
`HostClasses` adapter while contract tests exercise every HCL invariant over plain strings.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
import re

import tfread

# A quoted string that IS a hostname: no scheme, no `:`/`/`, at least one dot. Enough to catch
# `immich.example.com` and leave `https://...`, `ssh://...`, `http_status:404`, and
# `edge.${var.zone_name}` alone.
_HOSTNAME_LITERAL = re.compile(r'"([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)"')


@dataclass(frozen=True)
class PublicSurfacePaths:
    """Caller-supplied file labels inserted into diagnostic messages."""

    locals: str = "locals.tf"
    tunnel: str = "tunnel.tf"
    saas: str = "saas.tf"
    waf: str = "waf.tf"
    mtls: str = "mtls.tf"


def _check_public_locals(locals_text: str, paths: PublicSurfacePaths, out: list[str]) -> None:
    """Verify `locals.tf` derives the allowlist from `row.public` + `extra_public_hosts`."""
    locals_code = tfread.hcl_without_comments(locals_text)
    body = tfread.hcl_locals_body(locals_code)
    if not body.ok or body.value is None:
        out.append(
            f"{paths.locals}: `locals` block is {body.reason.value if body.reason else 'unreadable'} "
            f"— cannot verify how `public_hosts` and `extra_public_hosts` are derived"
        )
        return
    attrs = tfread.hcl_locals_attrs(body.value)
    if not attrs.ok or attrs.value is None:
        out.append(
            f"{paths.locals}: `locals` attributes could not be parsed ({attrs.detail}) "
            f"— cannot verify how `public_hosts` and `extra_public_hosts` are derived"
        )
        return
    exprs = attrs.value
    if not any("row.public" in expr for expr in exprs.values()):
        out.append(
            f"{paths.locals} no longer derives from `row.public` — the field the allowlist "
            f"is projected from — so the derivation would have to be writing it somewhere else, and "
            f"the two files stop being one statement"
        )
    if "extra_public_hosts" not in exprs or not any(
        "local.extra_public_hosts" in expr for expr in exprs.values()
    ):
        out.append(
            f"{paths.locals} no longer derives from `local.extra_public_hosts` — the "
            f"rowless non-HTTP origin (`router-ssh`) — so the derivation would have to be writing it "
            f"somewhere else, and the two files stop being one statement"
        )
    # ADR-0082: a route file spells its hostname `<label>.${cluster_domain}` and Flux
    # substitutes it at render; Terraform's `yamldecode` does not, so the locals that feed a
    # route hostname into the tunnel/records/WAF must replace the token with `var.zone_name`.
    # Without that the plan carries `immich.${cluster_domain}` as a hostname everywhere and
    # nothing above sees it — measured 2026-12-18 after the domain sweep landed.
    route_hosts = exprs.get("all_route_hosts", "")
    if (
        "replace(" not in route_hosts
        or "cluster_domain" not in route_hosts
        or "var.zone_name" not in route_hosts
    ):
        out.append(
            f"{paths.locals} does not substitute the Cluster Domain placeholder in route "
            f"hostnames (`local.all_route_hosts` must replace `${{cluster_domain}}` with "
            f"`var.zone_name`) — yamldecode applies no substitution, so the tunnel ingress, "
            f"the DNS records and the WAF skip would be planned with a literal "
            f"`x.${{cluster_domain}}` hostname (ADR-0082)"
        )
    # ADR-0053: the skip set is the THIRD consumer of the 优选 origin names, and the one whose
    # absence is invisible from here — a challenged origin fetch answers 403 to a client in the
    # wrong country and to nobody else.
    if not any("local.preferred_origin_hosts" in expr for expr in exprs.values()):
        out.append(
            f"{paths.locals} no longer puts `local.preferred_origin_hosts` in the WAF skip "
            f"set — every request to a preferred name is FETCHED from `origin-<name>.<zone>` on "
            f"behalf of the person who made it (ADR-0053), so the zone's geo challenge would be "
            f"answered to their client, which cannot solve one"
        )


def _check_public_tunnel(
    tunnel_text: str,
    allowed_hosts: frozenset[str],
    paths: PublicSurfacePaths,
    out: list[str],
) -> None:
    """Verify `tunnel.tf` derives ingress/DNS without wildcards or stray literals."""
    tunnel_code = tfread.hcl_without_comments(tunnel_text)
    cfg = tfread.hcl_resource_body(tunnel_code, "cloudflare_zero_trust_tunnel_cloudflared_config", "edge")
    if not cfg.ok or cfg.value is None:
        out.append(
            f"{paths.tunnel}: resource `cloudflare_zero_trust_tunnel_cloudflared_config.edge` "
            f"is {cfg.reason.value if cfg.reason else 'unreadable'} — cannot verify tunnel ingress"
        )
    else:
        if re.search(r'hostname\s*=\s*"\*\.', cfg.value):
            out.append(
                f"{paths.tunnel} publishes a WILDCARD hostname — that is the decision "
                f"ADR-0051 reversed: a wildcard makes every name in the zone resolve, whether a "
                f"row asked for it or not, so the allowlist stops being one"
            )
        if "local.public_http_host_list" not in cfg.value:
            out.append(
                f"{paths.tunnel} no longer derives the HTTP half of the ingress from "
                f"`local.public_http_host_list` — a list restated here is the retired per-name "
                f"allowlist coming back (ADR-0020's objection was that nothing could assert 30 "
                f"hand-kept lines; the answer is the derivation, not a shorter copy)"
            )

    dns = tfread.hcl_resource_body(tunnel_code, "cloudflare_dns_record", "public")
    if not dns.ok or dns.value is None:
        out.append(
            f"{paths.tunnel}: resource `cloudflare_dns_record.public` is "
            f"{dns.reason.value if dns.reason else 'unreadable'} — cannot verify DNS allowlist"
        )
    elif "local.public_host_list" not in dns.value:
        out.append(
            f"{paths.tunnel} no longer derives the DNS records from `local.public_host_list` "
            f"— a list restated here is the retired per-name allowlist coming back (ADR-0020's "
            f"objection was that nothing could assert 30 hand-kept lines; the answer is the "
            f"derivation, not a shorter copy)"
        )

    named = {
        host
        for host in _HOSTNAME_LITERAL.findall(tunnel_code)
        if not host.endswith((".cluster.local", ".cloudflareaccess.com"))
    }
    stray = sorted(named - allowed_hosts)
    if stray:
        out.append(
            f"{paths.tunnel} names {', '.join(stray)} literally — every published "
            f"name comes from `local.public_http_host_list` / `local.public_host_list` "
            f"(rows with `public: true`, plus `router-ssh`). A literal here publishes, or "
            f"un-publishes, a name no row asked for, and nothing else in the repo can see it"
        )


def _check_public_saas(saas_text: str, paths: PublicSurfacePaths, out: list[str]) -> None:
    """Verify `saas.tf` keeps the 优选 origin a REFERENCE, not a copy (ADR-0053).

    `local.preferred_origin_hosts` is the one value three files must agree on: `tunnel.tf` gives
    each origin its ingress rule (and rewrites `Host` back), `saas.tf` names it as the custom
    hostname's `custom_origin_server`, and `locals.tf` puts it in the WAF skip set. Two of those
    are comprehensions and none can be executed offline, so the shape that would drift — a literal
    origin name in the hostname, or a hand-written fallback name — is what this pins.
    """
    code = tfread.hcl_without_comments(saas_text)
    host = tfread.hcl_resource_body(code, "cloudflare_custom_hostname", "preferred")
    if not host.ok or host.value is None:
        out.append(
            f"{paths.saas}: resource `cloudflare_custom_hostname.preferred` is "
            f"{host.reason.value if host.reason else 'unreadable'} — it is what attributes a DNS-only "
            f"published name to the zone (ADR-0053); without it every preferred name answers `1000`"
        )
        return
    # The body is an ATTRIBUTE SET, nested `ssl = { … }` object and all, so the reader that
    # understands multi-line expression values is the one that reads it (`hcl_attrs` refuses a
    # nested object on purpose; that refusal is check 17's shape guard, not this file's).
    attrs = tfread.hcl_locals_attrs(host.value)
    if not attrs.ok or attrs.value is None:
        # The parse failure is ONE claim; the two file-level rules below are about the rest of
        # the file and stay weighed, the same way an unreadable policy name in check 17 costs
        # the name and not its neighbour's comparison.
        out.append(
            f"{paths.saas}: `cloudflare_custom_hostname.preferred` attributes could not be "
            f"parsed ({attrs.detail}) — nothing here states that the origin stays a reference "
            f"to `local.preferred_origin_hosts` (ADR-0053)"
        )
    else:
        origin = attrs.value.get("custom_origin_server")
        if origin is None:
            out.append(
                f"{paths.saas} no longer sets `custom_origin_server` — the fetch then goes to "
                f"the fallback origin, which is a required field pointing at TEST-NET-1 here, and "
                f"ADR-0052 measured the real alternative at `530 / 1016`"
            )
        elif "local.preferred_origin_hosts" not in origin:
            out.append(
                f"{paths.saas} pins `custom_origin_server = {origin}`, which is "
                f"not a reference to `local.preferred_origin_hosts` — that map is the same key the "
                f"tunnel's ingress rule and the WAF skip read, so a literal is a second copy of the "
                f"derivation and a mismatch is an outage nothing offline would see"
            )
    if not any("local.preferred_fallback" in line for line in code.splitlines()):
        out.append(
            f"{paths.saas} no longer reads `local.preferred_fallback` — the fallback origin's "
            f"name is derived in `locals.tf` so that a second copy cannot drift from the record it "
            f"sits on"
        )
    # Same rule as `tunnel.tf`: a hostname typed here publishes, or fetches, a name no row asked
    # for. A token with no letter in it is not a hostname — `192.0.2.1` is the deliberate
    # TEST-NET-1 content and `1.0` is a TLS floor, and the regex cannot tell the three shapes apart.
    named = {
        host
        for host in _HOSTNAME_LITERAL.findall(code)
        if re.search(r"[A-Za-z]", host)
    }
    if named:
        out.append(
            f"{paths.saas} names {', '.join(sorted(named))} literally — the custom hostname "
            f"set comes from `local.preferred_hosts` and the fallback origin from "
            f"`local.preferred_fallback`; a literal is a name with no row behind it"
        )


def _check_public_mtls(
    waf_text: str | None,
    mtls_text: str | None,
    tunnel_text: str,
    allowed_hosts: frozenset[str],
    *,
    expect_mtls: bool,
    paths: PublicSurfacePaths,
    out: list[str],
) -> None:
    """The Client Certificate Gate (ADR-0063): two declarations, one order, one pin.

    WHAT IS UNVERIFIABLE OFFLINE AND THEREFORE NOT CLAIMED: whether Cloudflare actually received
    a certificate. What IS checkable is the shape whose absence is silent — the association with
    no enforcing rule, the rule ordered below a skip that would end the phase before it runs, a
    hostname typed where a derivation belongs, and an issuer pin left blank so that a second CA
    in the account would open the door nobody meant to open.
    """
    supplied = (waf_text, mtls_text)
    # The one ORDERING fact that lives in `tunnel.tf`: a record that exists before the gate does
    # leaves the name resolvable and ungated for the length of the apply.
    if expect_mtls:
        dns = tfread.hcl_resource_body(tfread.hcl_without_comments(tunnel_text), "cloudflare_dns_record", "public")
        published = dns.value or ""
        if "cloudflare_ruleset.zone_custom" not in published or (
            "cloudflare_certificate_authorities_hostname_associations" not in published
        ):
            out.append(
                f"{paths.tunnel}: `cloudflare_dns_record.public` carries no `depends_on` on the "
                f"certificate rule and the CA association — Terraform creates resources in "
                f"parallel, so the record can exist BEFORE the gate that refuses a "
                f"certificate-less request, and that window is exactly what the Client Certificate "
                f"Gate exists to close (ADR-0063 D7); the ordering belongs in the graph, not in a "
                f"runbook step somebody skips"
            )
    if expect_mtls and any(text is None for text in supplied):
        missing = ", ".join(
            name for name, text in ((paths.waf, waf_text), (paths.mtls, mtls_text)) if text is None
        )
        out.append(
            f"a registration row says `mtls: true`, and {missing} was not handed to this check "
            f"— a row claiming the Client Certificate Gate (ADR-0063) whose association, "
            f"enforcing rule or issuer pin cannot be read is a claim nobody weighs, which is the "
            f"fail-open shape this gate lives with"
        )

    if mtls_text is not None:
        code = tfread.hcl_without_comments(mtls_text)
        assoc = tfread.hcl_resource_body(
            code, "cloudflare_certificate_authorities_hostname_associations", "mtls"
        )
        if not assoc.ok or assoc.value is None:
            out.append(
                f"{paths.mtls}: resource "
                f"`cloudflare_certificate_authorities_hostname_associations.mtls` is "
                f"{assoc.reason.value if assoc.reason else 'unreadable'} — Cloudflare only ASKS for "
                f"a client certificate on a hostname associated with the CA, so without this the "
                f"enforcing rule refuses everything (or, with the rule gone too, nothing)"
            )
        elif "local.mtls_host_list" not in assoc.value:
            out.append(
                f"{paths.mtls} no longer derives the association from `local.mtls_host_list` — "
                f"a list restated here is a second copy of the derivation, and the rule in "
                f"{paths.waf} reads the first one, so the association and the gate would "
                f"disagree about which names are gated (ADR-0063 D3)"
            )
        if "cloudflare_client_certificate" not in code:
            out.append(
                f"{paths.mtls} declares no `cloudflare_client_certificate` — the certificates "
                f"are issued from the CSRs in `client-certs/`, and without that resource the "
                f"association is to a CA nobody in this repo was issued anything by"
            )
        named = {
            host for host in _HOSTNAME_LITERAL.findall(code) if not host.endswith(".cluster.local")
        }
        stray = sorted(named - allowed_hosts)
        if stray:
            out.append(
                f"{paths.mtls} names {', '.join(stray)} literally — the gated set comes from "
                f"`local.mtls_host_list` (rows with `public: true` + `mtls: true`); a literal "
                f"gates, or un-gates, a name no row asked for"
            )

    if waf_text is not None:
        code = tfread.hcl_without_comments(waf_text)
        if "cf.tls_client_auth.cert_verified" not in code:
            out.append(
                f"{paths.waf} no longer reads `cf.tls_client_auth.cert_verified` — associating a "
                f"hostname with the CA only makes Cloudflare ASK for a certificate; this predicate "
                f"is the whole gate, and its absence means the two `mtls: true` names answer the "
                f"internet with nothing but their own logins in front of them (ADR-0063 D3)"
            )
        if "cert_fingerprint_sha256" not in code:
            out.append(
                f"{paths.waf} no longer pins `cf.tls_client_auth.cert_fingerprint_sha256` — a rule "
                f"that stops at `not cert_verified` admits ANY certificate the account's CA set "
                f"verifies, and that CA set is an account-level object the dashboard can widen with "
                f"no diff here; the fingerprint set (ADR-0063 D3) is what makes the rule say "
                f"\"these devices\" instead of \"this CA\""
            )
        elif "cloudflare_client_certificate" not in code:
            out.append(
                f"{paths.waf} pins a fingerprint set that is not read from "
                f"`cloudflare_client_certificate` — the set must be DERIVED from the certificates "
                f"this root issued (`device[*].fingerprint_sha256`), or it is a hand-kept list of "
                f"the very values it is supposed to vouch for (ADR-0063 D3)"
            )
        body = tfread.hcl_resource_body(code, "cloudflare_ruleset", "zone_custom")
        if not body.ok or body.value is None:
            out.append(
                f"{paths.waf}: resource `cloudflare_ruleset.zone_custom` is "
                f"{body.reason.value if body.reason else 'unreadable'} — cannot verify the order "
                f"of the certificate rule against the public-name skip"
            )
        else:
            gate_at = body.value.find("local.mtls_rules")
            skip_at = body.value.find('"bypass-class-skip"')
            if gate_at < 0:
                out.append(
                    f"{paths.waf} no longer places `local.mtls_rules` in the ruleset — the "
                    f"certificate rule is derived (absent while no row asks for it), so a literal "
                    f"copy here is a rule that keeps blocking after the last `mtls` row is "
                    f"removed"
                )
            elif skip_at >= 0 and skip_at < gate_at:
                out.append(
                    f"{paths.waf} orders the certificate rule BELOW the public-name skip — a "
                    f"`skip` with `ruleset = \"current\"` ends evaluation of this phase, so the "
                    f"gate would never run for a published name, which is the entire set it exists "
                    f"to gate (ADR-0063 D3)"
                )
        named = {
            host for host in _HOSTNAME_LITERAL.findall(code) if not host.endswith(".cluster.local")
        }
        stray = sorted(named - allowed_hosts)
        if stray:
            out.append(
                f"{paths.waf} names {', '.join(stray)} literally — both hostname sets in this "
                f"ruleset are derived (`local.waf_skip_host_list`, `local.mtls_host_list`); a "
                f"literal is a name with no row behind it"
            )

def diagnose(
    tunnel_text: str,
    locals_text: str,
    saas_text: str,
    *,
    allowed_hosts: Collection[str] = (),
    paths: PublicSurfacePaths = PublicSurfacePaths(),
    waf_text: str | None = None,
    mtls_text: str | None = None,
    expect_mtls: bool = False,
) -> tuple[str, ...]:
    """Return ADR-0051/0053/0063 public-surface diagnostics across the Cloudflare HCL files."""
    out: list[str] = []
    allowed = frozenset(allowed_hosts)
    _check_public_tunnel(tunnel_text, allowed, paths, out)
    _check_public_locals(locals_text, paths, out)
    _check_public_saas(saas_text, paths, out)
    _check_public_mtls(
        waf_text,
        mtls_text,
        tunnel_text,
        allowed,
        expect_mtls=expect_mtls,
        paths=paths,
        out=out,
    )
    return tuple(out)
