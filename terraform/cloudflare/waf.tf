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
#   3. skip              http.host in <the public allowlist>       ← derived (ADR-0051)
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
# WHY the public names skip (2026-10-30, narrowed by ADR-0051). The geo challenge is
# a browser-shaped answer applied to clients that have no browser: a terminal Managed
# Challenge is unsolvable for GitHub's webhook POST, for the ntfy iOS client, for
# `cloudflared access ssh`. Every webhook delivery answered `403` with
# `Cf-Mitigated: challenge` (proven from `gh api repos/…/hooks/<id>/deliveries`), and
# so does every `native`/`machine` name the moment its user is outside China/HK/Japan.
#
# THE SET IS NOW `public: true` AND NOT THE CLASS (ADR-0051). While the whole zone was
# published, "this client cannot answer a browser gate" (the `native`/`machine` classes)
# was the right rule: those were the names that could be reached at all. With three names
# on the internet the set is what the rows SAY is published, which is a smaller and more
# direct statement — a name nobody publishes needs no exemption. `geodata.<zone>` stays
# on top of it: an R2 custom domain whose clients (honk, mihomo) are headless too, and the
# phone can roam behind a US/JP exit, so no geo exemption reaches it. Since ADR-0053 the
# 優選 origin names are in it as well, and the reason is that they are not a second door:
# every request to a preferred name is FETCHED from `origin-<name>.<zone>` on behalf of the
# visitor, so a challenge there is answered to the visitor's client, not to Cloudflare.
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
  ]
}
