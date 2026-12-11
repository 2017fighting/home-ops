# The tunnel is REMOTELY managed from here on (ADR-0020): this root owns its ingress, so
# `apps/cloudflared` carries a `TUNNEL_TOKEN` and no config file. The provider marks
# `config_src` as RequiresReplace, which is why this is a NEW tunnel rather than an edit of
# the existing locally-managed one — see README for the cutover order.
#
# THE INGRESS IS AN ALLOWLIST AGAIN, AND THAT IS THE DECISION (ADR-0051). ADR-0020 replaced
# 30 hand-kept hostname lines with one `*.<zone>` rule, on the argument that the gates behind
# it (Access + Ext Auth) decided who entered. That argument only held while the zone was
# published to everyone; the operator's call is that it is not, so the wildcard is gone and
# the names that remain come from the rows that say `public: true` (`local.public_http_host_list`,
# locals.tf). An undeclared name now gets NO DNS RECORD AT ALL (see the records below), which
# is the difference that matters: with the wildcard, an unpublishable name still resolved and
# answered Cloudflare's 1033; without it, the name does not exist.
#
# WHY THAT IS NOT ADR-0020'S REJECTED SHAPE. Its objection to a hostname list was that it was
# unmaintainable AND not the protection it looked like — 30 lines mirroring 30 routes by
# convention, with nothing able to assert the agreement offline. Three names derived from one
# row field are the opposite: the list is generated, `scripts/checks/gate.py`'s `public_surface`
# fails on a wildcard or on a hostname literal that no row asked for, and the surfaces that
# must agree (ingress, DNS, WAF skip) are three projections of the same set.
resource "cloudflare_zero_trust_tunnel_cloudflared" "edge" {
  account_id = var.account_id
  name       = var.tunnel_name
  config_src = "cloudflare"
}

resource "cloudflare_zero_trust_tunnel_cloudflared_config" "edge" {
  account_id = var.account_id
  tunnel_id  = cloudflare_zero_trust_tunnel_cloudflared.edge.id

  config = {
    ingress = concat(
      # ── the HTTP allowlist, derived ──────────────────────────────────────────────────────
      # The origin is the edge's data plane (ADR-0030 D6): a Service NAME the repo pins
      # (`EnvoyProxy.spec.provider.kubernetes.envoyService.name`), not the controller's
      # generated `envoy-networking-edge-<hash>`. Pinning it here is what makes an Envoy
      # Gateway upgrade unable to silently break the public edge. `origin_request.access`
      # (JWT enforcement at the connector) stays OFF: it would reject every request to a
      # bypass application, because a bypass decision issues no Cf-Access-Jwt-Assertion —
      # and those are exactly the `native`/`machine` clients this design exists to serve.
      [for host in local.public_http_host_list : {
        hostname = host
        service  = "https://envoy-edge.envoy-gateway-system.svc.cluster.local"
        origin_request = {
          http2_origin       = true
          origin_server_name = "edge.${var.zone_name}"
        }
      }],
      # ── the 優選 origins (`local.preferred_origin_hosts`, ADR-0053) ───────────────────────
      # The SaaS custom hostname fetches THESE names (`custom_origin_server`, saas.tf) — it cannot
      # fetch the name it is serving — and each rule rewrites `Host` back to the public name, so the
      # HTTPRoute that already serves it answers. One rule per preferred name, derived; the
      # custom hostname and the WAF skip read the same key.
      [for host, origin in local.preferred_origin_hosts : {
        hostname = origin
        service  = "https://envoy-edge.envoy-gateway-system.svc.cluster.local"
        origin_request = {
          http2_origin       = true
          origin_server_name = "edge.${var.zone_name}"
          http_host_header   = host
        }
      }],
      # ── the one non-HTTP origin (`local.extra_public_hosts`) ───────────────────────────
      # The router's dropbear — the break-glass path for when the tailnet is DOWN, which is
      # the one thing a tailnet-only design cannot otherwise offer itself. No HTTPRoute and
      # no row, so no derivation can reach it and this rule IS its declaration. The connector
      # reaches 192.168.9.1:22 directly over the LAN. Client is `cloudflared access ssh` via
      # a ProxyCommand stanza (chezmoi) — a bare port-22 connection to the edge does not
      # exist, Cloudflare proxies no SSH port. Its Access application is `access.tf`.
      [for host in local.extra_public_hosts : {
        hostname = host
        service  = "ssh://192.168.9.1:22"
      }],
      [{
        service = "http_status:404"
      }],
    )
  }
}

data "cloudflare_zero_trust_tunnel_cloudflared_token" "edge" {
  account_id = var.account_id
  tunnel_id  = cloudflare_zero_trust_tunnel_cloudflared.edge.id
}

# ── the DNS records: one per public name, and no wildcard ──────────────────────────────────
# This is the half that makes the allowlist REAL. The tunnel refuses an undeclared Host; DNS
# is what decides whether a name exists at all, and a wildcard would keep answering for names
# nobody publishes (ADR-0020's accepted cost, now refused). NXDOMAIN is a better answer than
# Cloudflare's 1033: it says "no such host", which is the truth.
#
# Every `comment` below stays under 100 characters — Cloudflare's cap (error 9313), which has now
# refused an apply twice (2026-11-27, 2026-12-03). An interpolated name is the trap: the limit
# applies to the RENDERED string, so a comment written against one name and rendered with a longer
# one has already spent part of that budget.
resource "cloudflare_dns_record" "public" {
  for_each = var.manage_dns ? toset(local.public_host_list) : toset([])

  # THE GATE BEFORE THE PUBLICATION (ADR-0063 D7), and it is a graph edge rather than a runbook
  # step because a runbook step is what gets skipped. A record created before the ruleset and the
  # CA association exist leaves the name resolvable and UNGATED for the length of the apply — the
  # one window this design exists to close, and it would open silently, mid-apply, with no
  # failure to notice. The ruleset already depends on the client certificates (its fingerprint
  # set is read from them), so this orders the whole chain: certificates → association →
  # rule → records.
  depends_on = [
    cloudflare_certificate_authorities_hostname_associations.mtls,
    cloudflare_ruleset.zone_custom,
  ]

  zone_id = var.zone_id
  name    = each.key
  type    = "CNAME"
  # ONE record per name, TWO shapes (ADR-0052): proxied at the tunnel, or DNS-only at
  # `cdn.<zone>` for a `preferred:` row — same id either way, so flipping the field is an
  # in-place update and never a delete/create on the same name (which the API would refuse).
  content = contains(local.preferred_hosts, each.key) ? local.preferred_cdn : "${cloudflare_zero_trust_tunnel_cloudflared.edge.id}.cfargotunnel.com"
  proxied = !contains(local.preferred_hosts, each.key)
  ttl     = 1
  comment = contains(local.preferred_hosts, each.key) ? "優選 (ADR-0053) — DNS-only at cdn.<zone>; served by the SaaS custom hostname in saas.tf" : "public allowlist (ADR-0051) — terraform/cloudflare owns this"
}

# ── the 優選 hop ITSELF (ADR-0052) ──────────────────────────────────────────────────────────
# `cdn.<zone>`: the shared DNS-only hop a `preferred:` row CNAMEs at, and — the part that is easy
# to get wrong — the hop SEVEN hand-made names already point at, none of which this root declares:
# `www`, `geodata`, `mihomo`, `assets`, `oci`, `track` and `vps`. Its target is the community edge
# list (`var.preferred_cname`), the one string to change to switch lists.
#
# SO IT IS NOT CONDITIONAL ON A PREFERRED ROW EXISTING (measured 2026-12-11, ADR-0074). It used to
# be `count = ... && length(local.preferred_hosts) > 0`, and retiring the last preferred row deleted
# this record — which broke all seven names above at once, `www.example.com` (the apex redirect's
# target) included, because their CNAME pointed at a name that no longer existed. The row's absence
# says nothing about the hop: `preferred: true` decides how a name RESOLVES, while this record is
# what any name resolves *through*.
resource "cloudflare_dns_record" "cdn_hop" {
  count = var.manage_dns ? 1 : 0

  zone_id = var.zone_id
  name    = local.preferred_cdn
  type    = "CNAME"
  content = var.preferred_cname
  proxied = false
  ttl     = 1
  comment = "優選 hop (ADR-0052) — shared by seven hand-made names; not a preferred-row artefact"
}

# `origin-<name>.<zone>`: what the custom hostname fetches (proxied, at the tunnel). No ingress rule
# would match it without the `Host` rewrite in the ingress above, and nothing outside Cloudflare calls
# it — its only consumer is `saas.tf`'s `custom_origin_server`.
resource "cloudflare_dns_record" "preferred_origin" {
  for_each = var.manage_dns ? local.preferred_origin_hosts : tomap({})

  zone_id = var.zone_id
  name    = each.value
  type    = "CNAME"
  content = "${cloudflare_zero_trust_tunnel_cloudflared.edge.id}.cfargotunnel.com"
  proxied = true
  ttl     = 1
  comment = "優選 origin for ${each.key} (ADR-0053) — fetched as custom_origin_server"
}


# ── the retired wildcard, kept ONLY for the cutover window ─────────────────────────────────
# The rollout is two applies, in this order (README, "Cutover"):
#   1. add the three explicit records (above) with the wildcard still in place — a more
#      specific name wins over a wildcard, so nothing breaks while both exist;
#   2. flip `manage_wildcard` to false (the default) and re-apply, deleting it.
# Once step 2 has run, this block can be deleted outright.
#
# `prevent_destroy` is deliberately GONE. It was the right guard while the record was the
# whole edge; keeping it would turn the intended delete into a failed apply, and the guard
# now is the variable — whose default is `false`, so re-creating the wildcard needs an
# explicit `-var='manage_wildcard=true'`.
resource "cloudflare_dns_record" "wildcard" {
  count = var.manage_dns && var.manage_wildcard ? 1 : 0

  zone_id = var.zone_id
  name    = "*.${var.zone_name}"
  type    = "CNAME"
  content = "${cloudflare_zero_trust_tunnel_cloudflared.edge.id}.cfargotunnel.com"
  proxied = true
  ttl     = 1
  comment = "RETIRED by ADR-0051 — only present during the cutover window"
}
