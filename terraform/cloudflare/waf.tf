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
# Rule 1 is new, and it is the reason this file exists (see below).
#
#   1. skip              http.host in <native/machine hosts>   ← new, derived
#   2. skip              (ip.src in $my_vps)                   ← dashboard, operator's own hosts
#   3. managed_challenge (ip.src.country ne CN/HK/JP)           ← dashboard, the geo challenge
#
# WHY rule 1 (2026-10-30). Rule 3 is a browser-shaped answer applied to clients that
# have no browser: a terminal Managed Challenge is unsolvable for GitHub's webhook
# POST, for a Jellyfin TV app, for the Bitwarden mobile app. Every webhook delivery
# answered `403` with `Cf-Mitigated: challenge` (proven from `gh api
# repos/…/hooks/<id>/deliveries`), and so does every `native`/`machine` name the
# moment its user is outside China/HK/Japan — the whole class, not one host. The
# `edge:` field on an App Registry row already means "this client cannot answer a
# browser gate" (CONTEXT.md "Gate Class"), so the native/machine set generates this
# exemption — its only Cloudflare surface since the Access bypass applications were
# retired with the wildcard gate (2026-10-30): Access gates gated/sso names only.
#
# WHY by hostname and not by GitHub's IP ranges. GitHub publishes them
# (api.github.com/meta → `hooks`), but they change, they are per-service, and a
# stale CIDR list fails in the direction nobody tests: the day the ranges move, the
# webhook goes back to 403 and nothing in the repo can notice. A hostname is stable,
# already declared in an HTTPRoute, and drift is a one-line plan diff. The
# certificate of the `machine` class is the token in the URL, not the network path.
resource "cloudflare_ruleset" "zone_custom" {
  zone_id = var.zone_id
  name    = "default"
  kind    = "zone"
  phase   = "http_request_firewall_custom"

  rules = [
    {
      ref         = "bypass-class-skip"
      action      = "skip"
      description = "machine/native 类不质询（App Registry 派生）"
      enabled     = true
      expression  = "http.host in {${join(" ", [for h in local.bypass_host_list : format("%q", h)])}}"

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
  ]
}
