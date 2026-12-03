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
resource "cloudflare_dns_record" "public" {
  for_each = var.manage_dns ? toset(local.public_host_list) : toset([])

  zone_id = var.zone_id
  name    = each.key
  type    = "CNAME"
  content = "${cloudflare_zero_trust_tunnel_cloudflared.edge.id}.cfargotunnel.com"
  proxied = true
  ttl     = 1
  comment = "public allowlist (ADR-0051) — terraform/cloudflare owns this"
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
