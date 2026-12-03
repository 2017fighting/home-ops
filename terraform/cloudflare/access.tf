# The ONE Cloudflare Access application left (ADR-0051), and the smallest shape it can take.
#
# WHAT THIS FILE USED TO BE, because the absence is the decision: one application per
# `gated`/`sso` route hostname — 16 of them — federated to Authelia over generic OIDC, plus
# the `allow-lldap` policy ("any identity Authelia accepted"). All of it existed to gate names
# the tunnel published to the whole internet, and all of it went with the wildcard.
#
# WHAT REMAINS IS NOT A GATE ON AN APP. It is the one place where a PERSON-shaped door is
# still worth paying for: `router-ssh` (locals.tf `extra_public_hosts`) is a bare SSH port,
# reached by `cloudflared access ssh` from a laptop, and the break-glass path for when the
# tailnet itself is down — the one thing a tailnet-only design cannot otherwise offer itself.
# Its client CAN answer a browser (that is the whole difference from `flux-webhook` and
# `ntfy`), so a challenge is an authenticator here rather than an outage.
#
# NO AUTHELIA, AND THAT IS LOAD-BEARING. Access authenticates the browser against the IdP
# configured here, and the OIDC token exchange is made from CLOUDFLARE's servers to the
# `token_url` — so an Authelia-backed identity provider requires `authelia.<zone>` to be
# reachable from the internet. ADR-0051 takes it off the public edge, so this file cannot
# federate to it: the IdPs are the account's own (GitHub, Google, One-time PIN), and
# `access.tf` deliberately creates none of them — they pre-exist and this root only names
# their UUIDs.
#
# WHY A VARIABLE AND NOT A LOOKUP. The provider's data source takes `identity_provider_id`
# (a UUID) and no name, and there is no "list the IdPs" data source, so a lookup here would
# have to read the API itself. `var.access_allowed_idp_ids` is the honest seam: the list is
# per-account, it changes when someone edits the Zero Trust dashboard, and a plan that needed
# it in the shell would be a credential-shaped friction for three non-secret UUIDs.
resource "cloudflare_zero_trust_access_policy" "allow_operator_idps" {
  account_id = var.account_id
  name       = "allow-operator-idps"
  decision   = "allow"

  # OR, not AND: one `login_method` per IdP, so any of them gets you in. Empty is legal here
  # (the application's precondition is what refuses it) — an `allow` policy with an empty
  # `include` allows nobody, which is the fail-closed answer for the one name left.
  include = [
    for idp in var.access_allowed_idp_ids : {
      login_method = {
        id = idp
      }
    }
  ]
}

resource "cloudflare_zero_trust_access_application" "ssh" {
  for_each = var.enable_access ? toset(local.access_host_list) : toset([])

  account_id = var.account_id
  name       = "break-glass ${each.key}"
  type       = "self_hosted"

  destinations = [{
    type = "public"
    uri  = each.key
  }]

  # NO `auto_redirect_to_identity`: that field only accepts exactly ONE IdP (the provider and
  # the API both reject the combination), and this application deliberately offers several.
  # The user sees the picker, which for a break-glass path is a feature — the day GitHub is
  # down, Google is still there.
  skip_interstitial         = true
  session_duration          = "24h"
  app_launcher_visible      = false
  auto_redirect_to_identity = false

  policies = [{
    id         = cloudflare_zero_trust_access_policy.allow_operator_idps.id
    precedence = 1
  }]

  lifecycle {
    # A name behind an Access application with NO identity provider is reachable by nobody —
    # which for the break-glass path means "the tunnel is up and the door is welded shut".
    # This is a plan-time refusal rather than a runtime surprise: pass the UUIDs
    # (`Settings → Authentication` in the Zero Trust dashboard, or `GET
    # /accounts/<id>/access/identity_providers` with this root's token).
    precondition {
      condition     = length(var.access_allowed_idp_ids) > 0
      error_message = "access_allowed_idp_ids is empty: the one remaining Access application would allow nobody. Pass the UUIDs of the account's IdPs (GitHub / Google / One-time PIN) via TF_VAR_access_allowed_idp_ids, or set enable_access=false to take router-ssh off the internet entirely."
    }
  }
}
