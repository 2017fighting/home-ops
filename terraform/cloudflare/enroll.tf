# THE REDIRECT PHASE BELONGS TO THIS ROOT — AND THIS IS NOT (ANY MORE) WHERE THE GATE LIVES.
#
# WHY THIS RESOURCE EXISTS AT ALL. The zone's `http_request_dynamic_redirect` entry point was
# created by the dashboard long before this root, and it held one rule nobody here wrote:
# `example.com/*` → `www.example.com/${1}`. Adopting a ruleset makes this root the owner of ALL
# its rules, so the choice is "declare that rule here" or "the first apply deletes it". The `ref`
# is pinned to the id the API reports, which is what makes adoption a no-op instead of a
# recreate — the same shape as `waf.tf`'s two adopted rules.
#
# So: deleting this resource does not "remove the gate", it deletes an apex redirect the
# operator wants. The gate is elsewhere — see the next paragraph — and that is a deliberate
# asymmetry: whoever reads this file next must not conclude the file is dead.
#
# WHY THE GATE IS NOT HERE (ADR-0047, third amendment). It shipped here first: one Single
# Redirect rule answering an un-enrolled client with a `302` to the enrollment page, excluded by
# `not ip.src in $my_vps`. The API accepted that expression — and did not EVALUATE it on every
# PoP. Measured from an address that IS on `$my_vps`: SEA redirected 10/10, LHR/LAX/SJC allowed.
# In SEA the exclusion silently became "no exclusion", so the redirect fired for clients that had
# already enrolled and looped them between the app and the page. The gate therefore lives in
# `waf.tf` as a `block` — same derived host set, same `$my_vps` reference, in the phase where
# that reference has been reliable for as long as the geo skip has existed. The trade is the
# 403's missing "go here to enroll": Free cannot customise a block page.
#
# WHEN THE CAPABILITY IS GLOBAL the redirect comes back here (its expression and its handler
# contract are recorded in ADR-0047 D1/D7 and in git history), and the WAF block goes away
# because the fifth custom-rule slot it occupies is worth more than the second form of one gate.
#
# THE OPERATOR NOTES (go-live order, the pre-apply confirmations, the rollback) are in
# `README.md` under "The enroll gate"; the decisions are ADR-0047. This file is one rule.
resource "cloudflare_ruleset" "zone_redirect" {
  zone_id = var.zone_id
  name    = "default"
  kind    = "zone"
  phase   = "http_request_dynamic_redirect"

  rules = [
    {
      ref         = "b715e81d17864490ad906e9843c6d98d"
      action      = "redirect"
      description = "从@.example.com重定向到www.example.com"
      enabled     = true
      expression  = "(http.request.full_uri wildcard r\"https://example.com/*\")"

      action_parameters = {
        from_value = {
          status_code = 301
          target_url = {
            # `$${1}` is HCL's escape for CEL's `${1}` wildcard reference — one dollar fewer and
            # Terraform would try to interpolate it.
            expression = "wildcard_replace(http.request.full_uri, r\"https://example.com/*\", r\"https://www.example.com/$${1}\")"
          }
          preserve_query_string = true
        }
      }
    },
  ]
}
