output "tunnel_id" {
  description = "UUID of the new tunnel — the connector's TUNNEL_TOKEN and the wildcard CNAME both derive from it."
  value       = cloudflare_zero_trust_tunnel_cloudflared.edge.id
}

output "tunnel_token" {
  description = "Connector token. Goes into a SOPS Secret for apps/cloudflared; never into git in the clear."
  value       = data.cloudflare_zero_trust_tunnel_cloudflared_token.edge.token
  sensitive   = true
}

output "team_domain" {
  description = "Zero Trust team domain — the OIDC redirect_uri Authelia's client is registered against."
  value       = "${var.team_name}.cloudflareaccess.com"
}

output "access_identity_provider_id" {
  description = "Authelia's IdP id inside Zero Trust."
  value       = cloudflare_zero_trust_access_identity_provider.authelia.id
}

output "bypass_hosts" {
  description = "Hostnames derived from the App Registry as native/machine — the WAF challenge-skip set (Access does not gate them at all; their own credential is)."
  value       = local.bypass_hosts
}

output "gated_hosts" {
  description = "Tunnel hostnames with their own Access application (gated/sso rows) — everything an lldap account may reach; authorization stays in Authelia."
  value       = local.gated_hosts
}
