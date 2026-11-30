# THE ENROLL GATE (ADR-0047 D1): a Single Redirect rule, and the only thing in this root
# that answers a client with a LINK instead of a wall.
#
# WHY A REDIRECT IN THIS PHASE — the plan ceiling, the phases that cannot redirect and the
# ordering against the WAF are ADR-0047's facts 1-2 and D1. Read them there rather than here;
# this file is the rule, not the argument for it.
#
# WHY THE EXPRESSION IS HALF DERIVED AND HALF WRITTEN DOWN — and which half is which:
#
#   http.host in {<hostnames of the rows saying `enroll: true`>}   DERIVED   locals.tf
#                                                                  (`local.enrolled_host_list`)
#                                                                HAND-    the operator's own
#   not ip.src in $my_vps                                      WRITTEN  escape hatch
#
# The host half is derived for the reason the whole root exists: a name typed here is the
# retired per-name allowlist coming back, in the one place where it decides who may reach
# an app at all. The `$my_vps` half is the opposite — it names a DASHBOARD-MANAGED list by
# reference, so a rename there fails the next apply loudly instead of quietly dropping the
# exemption. It is also why there is no `var.enable_enroll_gate` (D8): the first apply cannot
# lock the operator out of their own name, because the operator's egress is on that list. Do
# not soften it — dropping the half turns the first apply into a self-lockout whose only way
# back is an SSH session to a VPS on the same list.
#
# THE ORDER THIS FILE LANDS IN IS IN THE README. `terraform/cloudflare/README.md` ("The enroll
# gate") carries the pre-apply confirmations and the go-live order — the rule must not be the
# first thing applied, or the redirect answers before the page it points at can.
#
# ROLLBACK: README.md, "Rollback: one line" (drop `enroll: true` from the row; the set goes
# empty and the rule disappears with it).
resource "cloudflare_ruleset" "zone_redirect" {
  zone_id = var.zone_id
  name    = "default"
  kind    = "zone"
  phase   = "http_request_dynamic_redirect"

  # An empty host set renders `http.host in {}`, which the API refuses, so the enroll rule is
  # ABSENT while nothing is enrolled rather than present and always false. That also makes
  # the empty set the rollback state (see the header) instead of a special case.
  #
  # THIS RULESET IS NOT THIS FILE'S ALONE (2026-11-29). The phase's entry point already
  # existed when this root first adopted it, and it held one dashboard-written rule:
  # `example.com/*` -> `www.example.com/${1}`. Adopting a ruleset makes this root the owner of
  # ALL its rules, so that rule is declared here first and unchanged — otherwise the first
  # apply of the gate would have deleted a redirect nobody asked to remove. Same lesson, same
  # shape as `waf.tf`'s two adopted rules: `ref` is pinned to the id the API reports, so
  # adoption is a no-op instead of a recreate, and the list is the whole truth about the
  # phase.
  # An empty host set renders `http.host in {}`, which the API refuses, so the gate rule is
  # ABSENT while nothing is enrolled rather than present and always false — and the empty set is
  # the rollback state, not a special case.
  rules = concat(
    [
      {
        ref         = "list-canary"
        action      = "redirect"
        description = "探针：这个 PoP 是否对 $my_vps 求值（ADR-0047 第三个修订）"
        enabled     = true
        expression  = "(http.host eq \"list-probe.${var.zone_name}\" and not ip.src in $my_vps)"

        action_parameters = {
          from_value = {
            status_code = 302
            target_url  = { expression = "concat(\"https://${local.enroll_page}/?canary=\", http.host)" }
          }
        }
      },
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
              # `$${1}` is HCL's escape for CEL's `${1}` wildcard reference — one dollar fewer
              # and Terraform would try to interpolate it.
              expression = "wildcard_replace(http.request.full_uri, r\"https://example.com/*\", r\"https://www.example.com/$${1}\" )"
            }
            preserve_query_string = true
          }
        }
      },
    ],
    length(local.enrolled_host_list) == 0 ? [] : [
      {
        ref         = "enroll-gate"
        action      = "redirect"
        description = "未登记的出口先去登记（ADR-0047 D1）"
        enabled     = true

        # One expression, rendered from the sorted list — the order is what keeps a no-op run
        # from rewriting this string (a `toset` has none).
        expression = "(http.host in {${join(" ", [for h in local.enrolled_host_list : format("%q", h)])}} and not ip.src in $my_vps)"

        action_parameters = {
          from_value = {
            status_code = 302
            target_url = {
              # The page is `local.enroll_page` (locals.tf, typed once) and `next` is this
              # request's own HOST — a client that enrolls comes back to exactly the name it
              # asked for. The PATH IS DROPPED on purpose: the page's contract is
              # `<name>.<zone>` (D7) and it appends `/` itself.
              expression = "concat(\"https://${local.enroll_page}/?next=\", http.host)"
            }
            # The request's query belongs to the app: preserving it would append it to `next`
            # and land the browser on `/path?…?…`.
            preserve_query_string = false
          }
        }

        # NO `logging`: a CDN phase rejects that toggle ("it can only be used with the skip
        # action" — measured 2026-11-29, as the provider's dry run during plan). The evidence
        # that the gate fired is the 302 itself plus the enrollment page's own record.
      },
    ],
  )
}
