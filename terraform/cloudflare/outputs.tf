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
  description = "The zone WAF challenge-skip set AS ENFORCED: the public allowlist, every 優選 origin name (the SaaS layer fetches those on the visitor's behalf, so a challenge there is an outage) and `geodata` (an R2 custom domain whose clients are headless too). A Managed Challenge is unsolvable for a GitHub POST, an ntfy iOS client and `cloudflared access`, which is why this set exists at all."
  value       = local.waf_skip_host_list
}

output "preferred_hosts" {
  description = "The 優選 names AS ENFORCED (ADR-0053): each resolves DNS-only through `cdn.<zone>` at `var.preferred_cname`, and is attributed to this zone by a Cloudflare for SaaS custom hostname whose `custom_origin_server` is the matching `origin-<label>.<zone>.` Empty unless a row says `preferred: true`."
  value       = local.preferred_hosts
}

output "preferred_origin_hosts" {
  description = "The names each 優選 custom hostname fetches, per preferred name (ADR-0053), and the names in the WAF skip set. Each has a tunnel ingress rule that rewrites `Host` back to the public name, and a proxied record at the tunnel."
  value       = local.preferred_origin_hosts
}

output "access_hosts" {
  description = "The names carrying a Cloudflare Access application — exactly `router-ssh`. Not derived from a Gate Class: ADR-0051 retired the per-row application, and this is the one person-shaped door left."
  value       = local.access_host_list
}
