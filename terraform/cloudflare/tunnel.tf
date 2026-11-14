# The tunnel is REMOTELY managed from here on (ADR-0020): this root owns its
# ingress, so `apps/cloudflared` carries a `TUNNEL_TOKEN` and no config file. The
# provider marks `config_src` as RequiresReplace, which is why this is a NEW tunnel
# rather than an edit of the existing locally-managed one — see README for the
# cutover order (create → switch connector → flip DNS → delete the old tunnel).
resource "cloudflare_zero_trust_tunnel_cloudflared" "edge" {
  account_id = var.account_id
  name       = var.tunnel_name
  config_src = "cloudflare"
}

# One wildcard rule, not 30 hostname lines. The retired allowlist decided which
# names could be served; nothing needed that decision — an undeclared name is
# answered by Traefik's own 404, and who may enter is Edge Gate + Forward Auth.
#
# `origin_request.access` (JWT enforcement at the connector) is deliberately OFF:
# it would reject every request to a bypass application, because a bypass decision
# issues no Cf-Access-Jwt-Assertion — and those are exactly the native/machine
# clients this design exists to let through.
resource "cloudflare_zero_trust_tunnel_cloudflared_config" "edge" {
  account_id = var.account_id
  tunnel_id  = cloudflare_zero_trust_tunnel_cloudflared.edge.id

  config = {
    ingress = [
      # The router's dropbear — the first NON-HTTP tunnel origin (CONTEXT.md
      # "Gate Class"): no HTTPRoute, no App Registry row, so no derivation can
      # reach it and this rule IS its declaration. The connector reaches
      # 192.168.9.1:22 directly over the LAN (verified 2026-11-05). Client is
      # `cloudflared access ssh` via a ProxyCommand
      # stanza (chezmoi) — a bare port-22 connection to the edge does not exist,
      # Cloudflare proxies no SSH port. Its Access gate and WAF skip are the
      # explicit `extra_*` sets in locals.tf — NOT this file.
      {
        hostname = "router-ssh.${var.zone_name}"
        service  = "ssh://192.168.9.1:22"
      },
      # TEMPORARY — the staged Envoy edge (ADR-0030 D10). ONE name, so the PUBLIC
      # path is proven before the flip: the wildcard below still lands on Traefik,
      # every real name keeps working, and this rule is deleted in the flip commit
      # that repoints the wildcard at the new edge.
      #
      # ORDER IS THE MECHANISM: cloudflared evaluates ingress top-down and takes
      # the first match, so this must stay ABOVE the wildcard — below it, the
      # wildcard would swallow verify.example.com and the rule would never fire.
      # The new edge is healthy on the LAN already (Gateway Programmed on the
      # spare address, gate answering 302), so a failure here is a tunnel-side
      # fact, not a guess about the edge.
      {
        hostname = "verify.${var.zone_name}"
        service  = "https://envoy-edge.envoy-gateway-system.svc.cluster.local"
        origin_request = {
          http2_origin       = true
          origin_server_name = "edge.${var.zone_name}"
        }
      },
      {
        hostname = "*.${var.zone_name}"
        service  = "https://networking-traefik.networking.svc.cluster.local"
        origin_request = {
          http2_origin       = true
          origin_server_name = "edge.${var.zone_name}"
        }
      },
      {
        service = "http_status:404"
      },
    ]
  }
}

data "cloudflare_zero_trust_tunnel_cloudflared_token" "edge" {
  account_id = var.account_id
  tunnel_id  = cloudflare_zero_trust_tunnel_cloudflared.edge.id
}

# The wildcard CNAME. Gated by `manage_dns` because it is the step that moves live
# traffic onto the new tunnel — the connector has to be serving the new tunnel
# BEFORE this flips, or the public edge answers 1033 until it does.
#
# The record already exists (created by hand during the ADR-0019 cutover), so the
# first run is an import, not a create:
#   terraform import -var='manage_dns=true' \
#     'cloudflare_dns_record.wildcard[0]' '<zone_id>/<record_id>'
resource "cloudflare_dns_record" "wildcard" {
  count = var.manage_dns ? 1 : 0

  zone_id = var.zone_id
  name    = "*.${var.zone_name}"
  type    = "CNAME"
  content = "${cloudflare_zero_trust_tunnel_cloudflared.edge.id}.cfargotunnel.com"
  proxied = true
  ttl     = 1
  comment = "public edge (ADR-0020) — terraform/cloudflare owns this"

  lifecycle {
    # `proxied` + `ttl=1` are the two fields whose drift silently turns the edge
    # into a DNS-only record pointing at cfargotunnel.com (which resolves to
    # nothing), so a change here is worth a plan warning rather than a shrug.
    prevent_destroy = true
  }
}
