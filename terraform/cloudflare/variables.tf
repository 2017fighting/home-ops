# No terraform.tfvars and no secret in git in the clear (ADR-0011's pattern, applied
# to the edge). The ONE credential this root needs lives in `secrets.sops.yaml`
# beside it, decrypted by `mise run tf-cloudflare-apply` into that process only:
#   CLOUDFLARE_API_TOKEN — account-scoped Access + Tunnel, plus a zone-scoped DNS
#                          policy for Rulesets, DNS records and SSL and Certificates
#                          (the zone must be in its resources or record calls answer
#                          403). The Workers scopes ADR-0052 D4 added are unused
#                          since ADR-0053 retired the Worker.
# (ADR-0051 removed the second one: `TF_VAR_authelia_oidc_client_secret` was the
# plaintext half of Authelia's `cloudflare-access` OIDC client, and Access no longer
# federates to Authelia — its token exchange is made from Cloudflare's servers, so it
# needed the public edge Authelia no longer has.)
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
  # NO DEFAULT (ADR-0082): the value lives in `clusters/home/flux-system/cluster-settings.sops.yaml`
  # and reaches this root as `TF_VAR_zone_name` from `mise run tf-cloudflare-apply`. A default
  # here was a SECOND declaration of the same fact — the one a fork edits and the cluster then
  # disagrees with, because Flux reads the ConfigMap, not variables.tf.
}

variable "tunnel_name" {
  description = "Name of the remotely-managed tunnel this root owns. The old locally-managed tunnel must be renamed/deleted — see README."
  type        = string
  default     = "homelab-edge"
}

# The account's own IdPs, by UUID — GitHub, Google, One-time PIN, whatever is configured.
# A LIST because the one remaining Access application deliberately offers several (the
# picker is a feature for a break-glass path), and an EMPTY list is a plan-time refusal
# rather than a silently unreachable name (access.tf's precondition).
variable "access_allowed_idp_ids" {
  description = "Zero Trust identity-provider UUIDs allowed to reach router-ssh (Settings → Authentication)."
  type        = list(string)
  default     = []
}

# --- three switches, and only one of them is a leftover from a cutover ----------
# `enable_access` and `manage_dns` were staged during the 2026-10-29 cutover and default
# to TRUE: a future plan must not silently DISABLE the one Access application or stop
# owning the public records because someone forgot a -var flag. `enable_access=false` is
# also the sanctioned rollback for router-ssh (take the name off the internet).
#
# `manage_wildcard` is ADR-0051's cutover instead, and its default is FALSE — that is the
# whole point of the change. The rollout is two applies (README, "Cutover"): the first ADDS
# the explicit records with `-var='manage_wildcard=true'` while the wildcard still answers,
# the second runs with the default and deletes it. Putting the wildcard back therefore needs
# a `-var`, which is the guard the old `prevent_destroy` used to be.
variable "enable_access" {
  description = "Create/enforce the one remaining Access application (router-ssh). False = the name is exposed with SSH-key auth only."
  type        = bool
  default     = true
}

# NOT a cutover switch, whatever it looks like: `false` makes `for_each` empty, so every public
# record this root owns is DESTROYED — including `flux-webhook`, `router-ssh` and the two
# certificate-gated names, which have nothing to do with the change you were making. It exists
# for bootstrapping a zone whose records are still managed elsewhere. Ordering a cutover is `depends_on`'s job now (ADR-0063 D7).
variable "manage_dns" {
  description = "Own the explicit public records. FALSE DESTROYS THEM ALL — a bootstrap switch, not a cutover switch."
  type        = bool
  default     = true
}

variable "manage_wildcard" {
  description = "Keep the retired `*.<zone>` record for the cutover window. Default false: after ADR-0051 an undeclared name must not resolve."
  type        = bool
  default     = false
}

# The community edge list at the end of the 优选 hop (ADR-0052, ADR-0053): `cdn.<zone>` is a
# DNS-only CNAME at this value, and every `preferred:` row resolves through `cdn.<zone>` — so
# switching lists (or replacing it with A records this repo computes) is this one string.
#
# NOT every list works: the addresses have to be Cloudflare's, and the hostname has to be attributed
# to this zone — which is what the custom hostname in `saas.tf` does. A list that resolves elsewhere
# answers `1000 DNS points to prohibited IP` for every preferred name. Measured 2026-12-03 with the
# custom hostname in place: `cloudflare.182682.xyz` serves `200`, so ADR-0052's note that its chain
# "fails" described the shape WITHOUT a custom hostname, not this list. The default is `saas.sin.fan`
# — the list ADR-0052 measured directly. `terraform/cloudflare/README.md` has the probe.
variable "preferred_cname" {
  description = "Community edge list (优选) that `cdn.<zone>` CNAMEs at, for rows with `preferred: true`."
  type        = string
  default     = "saas.sin.fan"
}

