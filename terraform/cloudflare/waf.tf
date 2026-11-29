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
#   1. block             扫描器指纹路径                            ← new 2026-11-27
#   2. block             ip.geoip.asnum in {135377}               ← new 2026-11-27
#   3. skip              http.host in <native/machine hosts>       ← derived
#   4. skip              (ip.src in $my_vps)                       ← dashboard, operator's own hosts
#   5. managed_challenge (ip.src.country ne CN/HK/JP)              ← dashboard, the geo challenge
#
# ORDER IS THE DECISION, and the two blocks go ABOVE the skips (2026-11-27). A
# `skip` written with `ruleset = "current"` ends evaluation of this phase, so a
# block below the native/machine skip never runs for those ten hosts — and those
# hosts are where the scans land. Read out of the access-log stream (ADR-0041,
# `source_stream="envoy-access"`, three days, 2026-11-24→27): 9,169 internet
# requests, of which 7,486 were one UCloud HK campaign (AS135377, 15 IPs, 375
# paths, peak 781 req/min) aimed at jellyfin and ntfy, and 441 were an
# `/.env`-family + phpinfo sweep against a name no HTTPRoute owns. The geo
# challenge could not have stopped one of them: UCloud is HK, the `.env` sweep
# came from Google Cloud Osaka and AWS Tokyo (JP), and the remaining 931 requests
# were 333 Chinese residential IPs — the three countries that rule EXEMPTS. That
# is why this file gained blocks rather than a fourth skip: the geo rule is a
# defence against the US/EU scanner, and the scanners on this line are all inside
# its exemptions.
#
# Both blocks fail OPEN, the opposite of the hostname-vs-CIDR argument further
# down, and that asymmetry is what makes them safe: a hostname skip that rots
# stops exempting (a 403, visible), while a block that rots stops blocking (one
# scanner keeps its noise, invisible — the state this change is leaving). So an
# ASN may be written down where a hostname may not, `probe_paths` may gain a line
# whenever a scan shows a new fingerprint, and neither list can reach a real
# client: both match things no app here serves.
#
# WHY the native/machine skip (2026-10-30). The geo challenge is a browser-shaped
# answer applied to clients that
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
#
# The block lists live HERE rather than in `locals.tf` on purpose: `locals.tf` is
# the derivation that Gate Class check 18 models out of rows and routes, and a
# path list derives from nothing in this repo — it is evidence about the internet.
# Keeping it beside its only consumer leaves that model's input untouched.
locals {
  # `contains`, not equality: one token covers the family a scanner rotates
  # through (`/.env`, `/.env.prod`, `/.env.bak`, `/data/json/.env`). Every entry
  # must be a path NO app in this repo serves — this is a block rule, so a false
  # positive is an outage, not a challenge — and that is also why it stays short
  # and boring instead of becoming a wordlist.
  probe_paths = [
    "/.env",
    "phpinfo",
    "/.git",
    "/.svn",
    "/.aws",
    "/wp-",
    "xmlrpc.php",
    "/cgi-bin",
    "/server-status",
    "/actuator",
    "/phpmyadmin",
    "/druid",
    "/solr/",
    "/nacos",
    "/jolokia",
    "/telescope",
  ]
  probe_expression = join(" or ", [for p in local.probe_paths : format("http.request.uri.path contains %q", p)])
}

resource "cloudflare_ruleset" "zone_custom" {
  zone_id = var.zone_id
  name    = "default"
  kind    = "zone"
  phase   = "http_request_firewall_custom"

  rules = [
    # ── the two blocks, ABOVE the skips on purpose (see the header) ────────────
    # `logging` is left at its default (on): a block nobody can see in Security
    # Events looks exactly like a rule that never matches, and this pair's whole
    # value is "it fired".
    {
      ref         = "block-probe-paths"
      action      = "block"
      description = "扫描器指纹路径（本集群无任何 app 提供这些路径）"
      enabled     = true
      expression  = "(${local.probe_expression})"
    },
    {
      ref         = "block-hostile-asn"
      action      = "block"
      description = "已观测的扫描来源 ASN（UCloud HK 135377）"
      enabled     = true
      # ASN, not the 15 addresses: one campaign rotated through 101.36.x,
      # 123.58.x, 152.32.x and 165.154.x inside eleven hours, so an IP list would
      # have been stale before it was committed. This is a hosting ASN — there is
      # no visitor behind it to lose.
      expression = "(ip.geoip.asnum in {135377})"
    },
    # THE EGRESS GATE (ADR-0047 D1, third amendment). `enrolled_host_list` is the same derived
    # set the redirect rule renders when the redirect form is available — the rows that opt in,
    # and nothing else (which is why `authelia` is absent: gating the IdP closes the login the
    # enrollment page needs).
    #
    # WHY A BLOCK HERE AND NOT THE REDIRECT IT WAS DESIGNED AS: `ip.src in $my_vps` is accepted
    # in a redirect filter but not *evaluated* on every PoP (measured 2026-11-29 from an address
    # ON that list: SEA 10/10 gated, LHR/LAX/SJC allowed). In a PoP that ignores the list the
    # redirect fires for enrolled clients too, which loops them. Here, in the WAF phase, the
    # same reference has been reliable for as long as the geo skip has existed.
    #
    # THE COST IS THE 403: Free cannot customise a block page, so an un-enrolled human gets a
    # bare "Sorry, you have been blocked" instead of a link to `enroll.<zone>`. The escape is
    # documented (README, ADR) and the enrollment page itself is not in this set, so it stays
    # reachable. It sits ABOVE the native skip because a `skip` with `ruleset = "current"` ends
    # the phase — the same ordering rule the two blocks at the top already answer to.
    {
      ref         = "block-unenrolled-egress"
      action      = "block"
      description = "未登记的出口不允许访问 native 主机（ADR-0047）"
      enabled     = true
      expression  = "(http.host in {${join(" ", [for h in local.enrolled_host_list : format("%q", h)])}} and not ip.src in $my_vps)"
    },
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
      ref         = "af0ebf909da04ac4bfed215153bda43d"
      action      = "managed_challenge"
      description = "质询非正常流量过高的"
      enabled     = true
      # `not ip.src in $my_vps` USED TO BE A STANDALONE `skip` (ref 972052a8…, adoptered from
      # the dashboard) covering every phase this rule can reach. It is folded in here to free
      # the fifth and last custom-rule slot for the egress gate above. What that trades, in one
      # line: our own addresses no longer skip `http_ratelimit` and the managed ruleset, only
      # this challenge — acceptable while both are empty on Free, and revisit if the managed
      # ruleset stops being empty (ADR-0047 third amendment).
      expression = "(ip.src.country ne \"CN\" and ip.src.country ne \"HK\" and ip.src.country ne \"JP\" and not ip.src in $my_vps)"
    },
  ]
}
