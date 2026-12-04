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
    # ADR-0053: the skip set is the THIRD consumer of the 優選 origin names, and the one whose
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
    """Verify `saas.tf` keeps the 優選 origin a REFERENCE, not a copy (ADR-0053).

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


def diagnose(
    tunnel_text: str,
    locals_text: str,
    saas_text: str,
    *,
    allowed_hosts: Collection[str] = (),
    paths: PublicSurfacePaths = PublicSurfacePaths(),
) -> tuple[str, ...]:
    """Return ADR-0051/0053 public-surface diagnostics across `tunnel.tf`, `locals.tf`, and `saas.tf`."""
    out: list[str] = []
    allowed = frozenset(allowed_hosts)
    _check_public_tunnel(tunnel_text, allowed, paths, out)
    _check_public_locals(locals_text, paths, out)
    _check_public_saas(saas_text, paths, out)
    return tuple(out)
