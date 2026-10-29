# No terraform.tfvars and no secret in git (ADR-0011's pattern, applied to the edge):
#   CLOUDFLARE_API_TOKEN                 → chezmoi ~/.config/zsh/env.d/private_*.zsh.age
#   TF_VAR_authelia_oidc_client_secret   → same file (the plaintext half of the
#                                          `cloudflare-access` client in
#                                          apps/authelia/configmap.yaml)
# The provider reads CLOUDFLARE_API_TOKEN from the environment by itself; it is
# deliberately NOT declared as a variable, so a missing token fails loudly instead
# of silently picking up another credential (same reasoning as terraform/main.tf).

variable "account_id" {
  description = "Cloudflare account id (also the R2 endpoint's subdomain in ../backend.tf)."
  type        = string
  default     = "5f53ad3c8be24cd8ab64dc0fea85c9bc"
}

variable "zone_id" {
  description = "Zone id of the public domain — the edge app and the wildcard record both hang off it."
  type        = string
  default     = "5f26a0199769b30d91ada57d28a3e89e"
}

variable "zone_name" {
  description = "Public domain served through the tunnel."
  type        = string
  default     = "example.com"
}

variable "team_name" {
  description = "Zero Trust team name — the `<team>.cloudflareaccess.com` host, i.e. the OIDC redirect target Authelia has to allow."
  type        = string
  default     = "raenzo"
}

variable "tunnel_name" {
  description = "Name of the remotely-managed tunnel this root owns. The old locally-managed tunnel must be renamed/deleted — see README."
  type        = string
  default     = "homelab-edge"
}

variable "authelia_oidc_client_id" {
  description = "OIDC client id of Authelia's `cloudflare-access` client (the IdP Cloudflare federates to)."
  type        = string
  default     = "cloudflare-access"
}

variable "authelia_oidc_client_secret" {
  description = "PLAINTEXT client secret of that client — Authelia stores only its pbkdf2 hash."
  type        = string
  sensitive   = true
}

# --- two staged switches, because both of these change live traffic ------------
# `enable_access` creates the Access applications, i.e. it starts ENFORCING the gate
# on every `*.example.com` request the moment it is applied. Apply it only once the
# Authelia IdP has been tested, and apply it when you are at the keyboard.
variable "enable_access" {
  description = "Create/enforce the Access applications (the Edge Gate). Off = the root only manages the IdP."
  type        = bool
  default     = false
}

# `manage_dns` takes over the wildcard CNAME. Separate from the tunnel on purpose:
# the CNAME is what sends traffic to the NEW tunnel, and the connector can only
# serve one tunnel at a time — so the order is create → switch connector → flip DNS.
variable "manage_dns" {
  description = "Adopt and own `*.<zone>` (needs a token with DNS Write AND the zone in its resource scope)."
  type        = bool
  default     = false
}
