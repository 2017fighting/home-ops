# Edge Gate (CONTEXT.md, ADR-0020 as amended 2026-10-30): Cloudflare Access gates
# EXACTLY the tunnel names — one application per route hostname the App Registry
# classifies `gated` or `sso`, federated to Authelia over generic OIDC. Names that
# are not tunnel routes (workers/Pages/R2 custom domains, the apex) are open by
# construction: they have no application, and the wildcard application that used to
# catch them no longer exists — it gated Cloudflare-edge names this repo has no say
# over (the cfst/mihomo workers, the R2 bucket), which is what killed it.
resource "cloudflare_zero_trust_access_identity_provider" "authelia" {
  account_id = var.account_id
  name       = "Authelia"
  type       = "oidc"

  # Authelia is the only IdP on purpose: lldap is the only account store, so
  # "may this person exist" has exactly one answer. The account's pre-existing
  # onetimepin / GitHub / Google IdPs stay untouched and unused by this app.
  #
  # Endpoints are Authelia 4.39's: the OIDC discovery document lives at
  # /.well-known/openid-configuration and the key set at /jwks.json. `groups` is
  # requested even though nothing reads it yet — a later per-group Access policy
  # would otherwise need an IdP edit, and Authelia already answers it (see the
  # `cloudflare` claims_policy in apps/authelia/configmap.yaml).
  config = {
    client_id        = var.authelia_oidc_client_id
    client_secret    = var.authelia_oidc_client_secret
    auth_url         = "https://authelia.${var.zone_name}/api/oidc/authorization"
    token_url        = "https://authelia.${var.zone_name}/api/oidc/token"
    certs_url        = "https://authelia.${var.zone_name}/jwks.json"
    scopes           = ["openid", "profile", "email", "groups"]
    email_claim_name = "email"
    pkce_enabled     = true
    # Cloudflare has to be TOLD which claims to read: its OIDC client does not follow
    # the spec's userinfo flow (see the Authelia integration guide's "Known Bugs"), and
    # with an empty list it failed the login with "user email was not returned" after a
    # successful authentication. The Authelia side answers these from the
    # `cloudflare` claims_policy, which is why both halves must list them.
    claims = ["email", "email_verified", "preferred_username"]
  }
}

# "Any identity Authelia accepted" — not an email list. A person exists here
# exactly when an lldap account exists, which is what makes friend onboarding a
# single `lldap` action (ADR-0020 §1).
resource "cloudflare_zero_trust_access_policy" "allow_lldap" {
  account_id = var.account_id
  name       = "allow-lldap"
  decision   = "allow"
  include = [{
    login_method = {
      id = cloudflare_zero_trust_access_identity_provider.authelia.id
    }
  }]
}

# One application per gated/sso route hostname, derived — never a hand-written list.
# The retired shape was the opposite polarity: ONE wildcard application plus a
# derived bypass list for everything that must NOT be gated. That list could only
# ever cover tunnel names (it derives from HTTPRoutes), so every zone-proxied name
# outside the repo sat behind the gate with no way out. Gating the declared names
# inverts the failure: an undeclared name is edge-open, and the gates behind the
# edge (Forward Auth, the app's own OIDC) still hold.
#
# authelia.example.com needs no application either — its row is `edge: native`, so
# the IdP stays reachable before any session exists (without that, the gate that
# needs the IdP would sit behind the gate).
resource "cloudflare_zero_trust_access_application" "gated" {
  for_each = var.enable_access ? local.gated_hosts : toset([])

  account_id = var.account_id
  name       = "gate ${each.key}"
  type       = "self_hosted"

  # The exact hostname the app's HTTPRoute declares. `gated_hosts` is flattened
  # per host, so an app with two hostnames simply gets two applications.
  destinations = [{
    type = "public"
    uri  = each.key
  }]

  # Exactly one IdP + auto_redirect_to_identity: the user never sees an IdP picker,
  # they land in the Authelia portal. Adding a second allowed IdP here would break
  # that (the provider/API rejects the combination).
  allowed_idps              = [cloudflare_zero_trust_access_identity_provider.authelia.id]
  auto_redirect_to_identity = true
  skip_interstitial         = true
  session_duration          = "24h" # the longer half of ADR-0020 §5 (Authelia: 12h)

  policies = [{
    id         = cloudflare_zero_trust_access_policy.allow_lldap.id
    precedence = 1
  }]
}
