# Edge Gate (CONTEXT.md, ADR-0020): ONE wildcard Access application for the whole
# zone, federated to Authelia over generic OIDC. Adding an app therefore never
# requires a Cloudflare change — the app only has to be reachable by an lldap
# account, and *which* app it may enter is Authelia's `access_control` decision.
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

# The one reusable policy behind every bypass application. `bypass` is not "allow
# without login by accident": it is the declared answer for a Gate Class whose
# clients cannot answer a browser gate at all (CONTEXT.md "Gate Class").
resource "cloudflare_zero_trust_access_policy" "bypass_edge" {
  account_id = var.account_id
  name       = "bypass-edge"
  decision   = "bypass"
  include = [{
    everyone = {}
  }]
}

resource "cloudflare_zero_trust_access_application" "edge" {
  count = var.enable_access ? 1 : 0

  account_id = var.account_id
  name       = "example.com edge"
  type       = "self_hosted"

  # `destinations` (not the deprecated `self_hosted_domains`): the wildcard form is
  # supported there and it is what the provider expects since v5.
  destinations = [{
    type = "public"
    uri  = "*.${var.zone_name}"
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

# Derived from the App Registry rows — never a hand-written list. Each of these
# names is reachable from outside without any edge authentication because its
# clients (a TV Jellyfin app, the Bitwarden mobile app, a webhook caller) cannot
# perform a browser login; their own credential is the gate.
#
# `authelia.example.com` is in this set because its row is `edge: native`, which is
# also what keeps the IdP reachable before any session exists.
resource "cloudflare_zero_trust_access_application" "bypass" {
  for_each = var.enable_access ? local.bypass_hosts : toset([])

  account_id = var.account_id
  name       = "bypass ${each.key}"
  type       = "self_hosted"

  destinations = [{
    type = "public"
    uri  = each.key
  }]

  skip_interstitial = true

  policies = [{
    id         = cloudflare_zero_trust_access_policy.bypass_edge.id
    precedence = 1
  }]
}
