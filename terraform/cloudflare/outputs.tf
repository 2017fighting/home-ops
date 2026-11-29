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
  description = "The WAF challenge-skip set AS ENFORCED: route-derived native/machine names plus the explicit non-HTTP extras (locals.tf). router-ssh is in here AND in gated_hosts — gated and skipped at once: its client (`cloudflared access`) has no browser to solve the geo challenge, the Access application is its gate."
  value       = toset(local.bypass_host_list)
}

output "gated_hosts" {
  description = "Tunnel hostnames with their own Access application (gated/sso rows) — everything an lldap account may reach; authorization stays in Authelia."
  value       = local.gated_hosts
}

output "enrolled_hosts" {
  description = "The enrollment gate's answer set (ADR-0047 D1) AS ENFORCED: the route hostnames of the rows that say `enroll: true`, derived in locals.tf. Sorted, because a `toset` has no order and an unsorted rendering would dirty the plan for no change of meaning. One member (`jellyfin`, #425) — the gate rule renders exactly this; this is how 'what will be gated' is read without a plan diff."
  value       = local.enrolled_host_list
}
