output "tunnel_id" {
  description = "UUID of the new tunnel — the connector's TUNNEL_TOKEN and every public CNAME derive from it."
  value       = cloudflare_zero_trust_tunnel_cloudflared.edge.id
}

output "tunnel_token" {
  description = "Connector token. Goes into a SOPS Secret for apps/cloudflared; never into git in the clear."
  value       = data.cloudflare_zero_trust_tunnel_cloudflared_token.edge.token
  sensitive   = true
}

output "public_hosts" {
  description = "THE ALLOWLIST (ADR-0051) AS ENFORCED: every name the internet may resolve, derived from the rows that say `public: true` plus the one rowless extra (`router-ssh`). Three members today. This is how 'what is public' is read without a plan diff."
  value       = local.public_host_list
}

output "waf_skip_hosts" {
  description = "The zone WAF challenge-skip set AS ENFORCED: the public allowlist plus `geodata` (an R2 custom domain whose clients are headless too). A Managed Challenge is unsolvable for a GitHub POST, an ntfy iOS client and `cloudflared access`, which is why this set exists at all."
  value       = local.waf_skip_host_list
}

output "preferred_hosts" {
  description = "The 优选 names AS ENFORCED (ADR-0052): hostname → the community edge list its DNS-only CNAME points at. Each one is also a Cloudflare for SaaS custom hostname, which is what keeps it answering from this zone once its record stops being proxied. Empty unless a row says `preferred:`."
  value       = local.preferred_hosts
}

output "access_hosts" {
  description = "The names carrying a Cloudflare Access application — exactly `router-ssh`. Not derived from a Gate Class: ADR-0051 retired the per-row application, and this is the one person-shaped door left."
  value       = local.access_host_list
}
