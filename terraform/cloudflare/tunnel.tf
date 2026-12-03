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
  # ONE resource, TWO shapes (ADR-0052), and no second record for the 优选 name: DNS allows one
  # CNAME per name, so a `dns_record.preferred` beside this one would collide at the API — and a
  # delete/create pair would leave the name unresolvable for the length of an apply. Flipping a
  # row's `preferred:` is therefore an IN-PLACE update of this record: same id, new target, and
  # `proxied` inverted.
  #
  # `proxied = false` is the mechanism: a DNS-only answer is handed to the client's resolver
  # verbatim, so the row's target (a community edge list) — not Cloudflare — decides which
  # Cloudflare edge the request lands on. The name still answers from THIS zone, because a
  # Cloudflare for SaaS custom hostname (`saas.tf`) outranks the zone's own record for it, and
  # the request reaches the tunnel carrying this very hostname in `Host` — so the ingress rule
  # and the HTTPRoute need no change at all.
  content = lookup(local.preferred_hosts, each.key, "${cloudflare_zero_trust_tunnel_cloudflared.edge.id}.cfargotunnel.com")
  proxied = !contains(local.preferred_host_list, each.key)
  ttl     = 1
  # Per shape, not one text for both: the comment is what a dashboard reader sees next to the
  # record, and "proxied at the tunnel" is a lie about a DNS-only one.
  comment = contains(local.preferred_host_list, each.key) ? "优选 (ADR-0052) — DNS-only, client picks the edge; served by the SaaS custom hostname in saas.tf" : "public allowlist (ADR-0051) — terraform/cloudflare owns this"
}

# The SaaS fallback origin (`saas.tf`): the one PROXIED record a preferred name needs, because
# Cloudflare for SaaS will only fetch a custom hostname from a proxied record of this zone. No
# ingress rule matches it, so it answers the `http_status:404` catch-all if anyone types it —
# its only reader is Cloudflare's fetcher. It is declared here, with the records, because it IS
# one: the same file owns every name this zone resolves.
resource "cloudflare_dns_record" "saas_origin" {
  count = var.manage_dns && length(local.preferred_hosts) > 0 ? 1 : 0

  zone_id = var.zone_id
  name    = local.saas_fallback_origin
  type    = "CNAME"
  content = "${cloudflare_zero_trust_tunnel_cloudflared.edge.id}.cfargotunnel.com"
  proxied = true
  ttl     = 1
  comment = "Cloudflare for SaaS fallback origin (ADR-0052) — fetched for the 优选 names, matched by no ingress rule"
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
