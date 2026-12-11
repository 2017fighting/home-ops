# The zone's WAF custom ruleset — the third gate on the public edge, and the only
# one that is not ours in concept: it decides which REQUESTS may reach Cloudflare's
# edge at all, before Access or Authelia ever see them.
#
# It was written in the dashboard long before this root existed, so the first run is
# an import, not a create:
#
#   terraform import cloudflare_ruleset.zone_custom \
#     '<zone_id>/c64b490199b74375a8252312e840cf62'
#
# The two dashboard rules are carried over verbatim, with `ref` pinned to the rule
# ids the import produced so that adopting them is a no-op instead of a recreate.
#
# FOUR rules today, two of them derived:
#
#   1. block             not cert_verified (∨ not our fingerprint) and host in <mtls>   ← derived (ADR-0063)
#   2. skip              http.host in <the public allowlist>                  ← derived (ADR-0051)
#   3. skip              (ip.src in $my_vps)                                   ← dashboard
#   4. managed_challenge (ip.src.country ne CN/HK/JP)                          ← dashboard
#
# ORDER IS THE DECISION, and one ordering fact is load-bearing: the mTLS block goes
# ABOVE both skips. A `skip` written with `ruleset = "current"` ends evaluation of
# this phase, so a certificate rule below it would never run for a published name —
# which is exactly the set of names it exists to gate.
#
# WHAT RETIRED, so a reader does not go looking for it: the two blocks that stood
# here from 2026-11-27 to 2026-12-08 — `扫描器指纹路径` (16 path fingerprints) and
# `ip.geoip.asnum in {135377}` (UCloud HK) — went with their subject (ADR-0063 D6).
# They were written against ADR-0041's measurement of a PUBLISHED ZONE (9,169
# internet requests in three days against thirty names, 7,486 of them one campaign),
# and ADR-0051 removed that world; the five names left cannot be found by a scanner
# that does not already know them, and two of them answer nothing without a client
# certificate. Deleting them is also what paid for the mTLS rule inside the Free
# plan's five, rather than a plan upgrade.
#
# WHY the public names skip (2026-10-30, narrowed by ADR-0051). The geo challenge is
# a browser-shaped answer applied to clients that have no browser: a terminal Managed
# Challenge is unsolvable for GitHub's webhook POST, for a phone app posting to a push
# server, for `cloudflared access ssh`, and for a Bitwarden or Immich app holding a certificate.
# Every webhook delivery answered `403` with `Cf-Mitigated: challenge` (proven from
# `gh api repos/…/hooks/<id>/deliveries`), and so does every `native`/`machine` name
# the moment its user is outside China/HK/Japan.
#
# THE SET IS NOW `public: true` AND NOT THE CLASS (ADR-0051). While the whole zone was
# published, "this client cannot answer a browser gate" (the `native`/`machine` classes)
# was the right rule: those were the names that could be reached at all. With five names
# on the internet the set is what the rows SAY is published, which is a smaller and more
# direct statement — a name nobody publishes needs no exemption. `geodata.<zone>` stays
# on top of it: an R2 custom domain whose clients (honk, mihomo) are headless too, and the
# phone can roam behind a US/JP exit, so no geo exemption reaches it. Since ADR-0053 the
# 優選 origin names are in it as well, and the reason is that they are not a second door:
# every request to a preferred name is FETCHED from `origin-<name>.<zone>` on behalf of the
# visitor, so a challenge there is answered to the visitor's client, not to Cloudflare.

# ── the one derived rule (ADR-0063) ──────────────────────────────────────────────────────
# TWO predicates, and the second is the one the Cloudflare docs do not suggest:
#
#   not cf.tls_client_auth.cert_verified                     — nothing to verify, so refuse
#   or not (… cert_fingerprint_sha256 in { <ours> } )        — something verified, but not one
#                                                              of THIS repo's certificates
#
# WHY THE FINGERPRINT SET AND NOT THE ISSUER SKI. Pinning `cert_issuer_ski` (what the mTLS docs
# recommend) says "any certificate from this CA", and the CA set is an ACCOUNT-level object the
# dashboard can widen without a diff here. Pinning the issued certificates' SHA-256 says "these
# devices" — strictly narrower, exactly as cheap, and DERIVABLE from the same resources that
# issued them (`cloudflare_client_certificate.device`), so the rule has no hand-written value to
# read off a certificate after the fact and no bootstrap ordering to get wrong. Adding a device
# is a CSR; RETIRING one is a revocation plus deleting its CSR, and the next apply drops its
# fingerprint from this set.
#
# WHY THE `cert_verified` CONJUNCTION IS NOT REDUNDANT: with no certificate issued yet the
# fingerprint set is empty, and `in {}` is not a valid expression — so the guard collapses to
# `not cert_verified`, which (no certificate existing that this CA could verify) refuses every
# request. Fail-closed by construction, including in the window before the first device enrols.
locals {
  mtls_fingerprints = sort([
    for device, cert in cloudflare_client_certificate.device : lower(cert.fingerprint_sha256)
  ])

  mtls_guard = length(local.mtls_fingerprints) == 0 ? "not cf.tls_client_auth.cert_verified" : format(
    "(not cf.tls_client_auth.cert_verified or not (cf.tls_client_auth.cert_fingerprint_sha256 in {%s}))",
    join(" ", [for fingerprint in local.mtls_fingerprints : format("%q", fingerprint)]),
  )

  mtls_expression = format(
    "%s and http.host in {%s}",
    local.mtls_guard,
    join(" ", [for host in local.mtls_host_list : format("%q", host)]),
  )

  # An `http.host in {}` set is not a valid expression, so the rule is ABSENT rather than
  # disabled while no row asks for it — a disabled rule still occupies one of the Free plan's
  # five custom rules.
  mtls_rules = length(local.mtls_host_list) == 0 ? [] : [{
    ref         = "block-mtls"
    action      = "block"
    description = "仅接受持有客户端证书的访问（mtls: true 派生，ADR-0063）"
    enabled     = true
    expression  = local.mtls_expression
    # `logging` stays on, like the retired blocks': a block nobody can see in Security Events
    # looks exactly like a rule that never matched.
  }]
}

resource "cloudflare_ruleset" "zone_custom" {
  zone_id = var.zone_id
  name    = "default"
  kind    = "zone"
  phase   = "http_request_firewall_custom"

  rules = concat(
    # ── the certificate gate, ABOVE the skips on purpose (see the header) ──────────────
    local.mtls_rules,
    [
      {
        ref         = "bypass-class-skip"
        action      = "skip"
        description = "公网白名单不质询（public: true 派生，ADR-0051）"
        enabled     = true
        expression  = "http.host in {${join(" ", [for h in local.waf_skip_host_list : format("%q", h)])}}"

        # Same depth as the `$my_vps` rule below, because the reason is the same: a
        # challenge is unsolvable for both. Keeping it to `current` would leave the
        # managed-rules and rate-limit phases free to challenge the identical clients
        # the day the Free managed ruleset stops being empty — a breakage nobody would
        # connect back to this file.
        action_parameters = {
          ruleset = "current"
          phases  = ["http_ratelimit", "http_request_firewall_managed"]
        }
        logging = { enabled = false }
      },
      {
        ref         = "972052a8193647acb00ae0e7e893ec45"
        action      = "skip"
        description = "白名单ip跳过waf"
        enabled     = true
        expression  = "(ip.src in $my_vps)"
        action_parameters = {
          ruleset = "current"
          phases  = ["http_ratelimit", "http_request_firewall_managed"]
        }
        logging = { enabled = false }
      },
      {
        ref         = "af0ebf909da04ac4bfed215153bda43d"
        action      = "managed_challenge"
        description = "质询非正常流量过高的"
        enabled     = true
        expression  = "(ip.src.country ne \"CN\" and ip.src.country ne \"HK\" and ip.src.country ne \"JP\")"
      },
    ],
  )
}
