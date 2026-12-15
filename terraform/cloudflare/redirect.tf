# The zone's redirect phase — ONE rule, and it is not ours in concept: apex -> `www` was written
# in the dashboard before this root adopted the ruleset. The domain in it comes from
# `var.zone_name` (the Cluster Domain, ADR-0082), never from a literal: this rule is the one
# Cloudflare object whose EXPRESSION embeds the zone, so a fork that edits the ConfigMap alone
# would otherwise keep redirecting its apex to somebody else's `www`.
#
# WHY THIS FILE OUTLIVED `enroll.tf`. Adopting a ruleset makes this root the owner of ALL its
# rules, so when ADR-0051 retired the Egress Gate, deleting `enroll.tf` outright would have
# deleted this redirect with it — a change nobody asked for, in a phase where the root would
# then own nothing. The gate's two rules (`enroll-gate` and its `list-canary` probe) are gone;
# the adopted one stays, unchanged, with `ref` still pinned to the id the API reports so that
# adopting it remains a no-op instead of a recreate.
#
# THE GATE ITSELF is retired rather than moved: it answered an un-enrolled egress with a link
# to a page (ADR-0047 D1), and after ADR-0051 three names are on the public internet — all of
# them `native`/`machine`, none of them something an egress could "not be enrolled" for.
# `apps/enroll` and the `my_vps` partition of that name are gone with it.
resource "cloudflare_ruleset" "zone_redirect" {
  zone_id = var.zone_id
  name    = "default"
  kind    = "zone"
  phase   = "http_request_dynamic_redirect"

  rules = [
    {
      ref         = "b715e81d17864490ad906e9843c6d98d"
      action      = "redirect"
      description = "从@.${var.zone_name}重定向到www.${var.zone_name}"
      enabled     = true
      expression  = "(http.request.full_uri wildcard r\"https://${var.zone_name}/*\")"

      action_parameters = {
        from_value = {
          status_code = 301
          target_url = {
            # `$${1}` is HCL's escape for CEL's `${1}` wildcard reference — one dollar fewer
            # and Terraform would try to interpolate it.
            expression = "wildcard_replace(http.request.full_uri, r\"https://${var.zone_name}/*\", r\"https://www.${var.zone_name}/$${1}\" )"
          }
          preserve_query_string = true
        }
      }
    },
  ]
}
