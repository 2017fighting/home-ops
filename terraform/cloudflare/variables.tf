# No terraform.tfvars and no secret in git in the clear (ADR-0011's pattern, applied
# to the edge). The two credentials this root needs live in `secrets.sops.yaml`
# beside it, decrypted by `mise run tf-cloudflare-apply` into that process only:
#   CLOUDFLARE_API_TOKEN               — account-scoped Access + Tunnel, plus a
#                                        zone-scoped DNS policy (the zone must be in
#                                        its resources or record calls answer 403)
#   TF_VAR_authelia_oidc_client_secret — plaintext half of the `cloudflare-access`
#                                        client; Authelia keeps only its pbkdf2 hash
# Why not chezmoi env.d like the PVE token: `CLOUDFLARE_API_TOKEN` is ALREADY
# exported there (a cfut_ user token for wrangler). An env var loses to whichever
# file sourced last, so terraform would authenticate as the wrong identity and fail
# with a permission error that names no cause.
# Bare `terraform plan` therefore needs them supplied by hand:
#   eval "$(sops -d --output-type dotenv secrets.sops.yaml | sed -e '/^#/d' -e 's/^/export /')"
#
# The `-e '/^#/d'` is load-bearing, not tidying: `secrets.sops.yaml` opens with a
# comment block, dotenv output passes comments through, so without the delete the
# first line becomes a bare `export` — which PRINTS the whole environment, and when
# that output is piped anywhere (a `| head`, a pager) the SIGPIPE lands inside the
# `eval` and the real assignments below it never run. Measured 2026-11-27: the token
# stayed the shell's `cfut_` user token while the sops one is `cfat_`, so the plan
# would have authenticated as the wrong identity — this header's stated failure,
# arriving through the hand-run fallback instead of the shell.
#
# The provider reads CLOUDFLARE_API_TOKEN from the environment by itself; it is
# deliberately NOT declared as a variable.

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

# --- two switches that were staged during the 2026-10-29 cutover --------------
# Both default to TRUE now that the cutover is done: a future plan must not silently
# DISABLE the gate or DELETE the wildcard record because someone forgot a -var flag.
# The staging was needed because each changes live traffic — `enable_access` starts
# enforcing (a broken IdP behind it locks out every gated name), `manage_dns` moves
# traffic to whichever tunnel the connector is attached to. Flip one back to unwind.
variable "enable_access" {
  description = "Create/enforce the Access applications (the Edge Gate). False = the root manages only the IdP and policies."
  type        = bool
  default     = true
}

variable "manage_dns" {
  description = "Own `*.<zone>`. False = the CNAME is left alone (prevent_destroy blocks an accidental delete either way)."
  type        = bool
  default     = true
}
