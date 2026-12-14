# Cloudflare for SaaS (ADR-0053): what serves a DNS-only published name at all, and the layer
# ADR-0052 refused on evidence that was true of every field except one.
#
# THE SHAPE, end to end, for one preferred row:
#
#   client → <name>.<zone>                  (DNS-only CNAME)
#          → cdn.<zone>                     (DNS-only CNAME at var.preferred_cname)
#          → a community list's edge IP     (the client's resolver picked it)
#          → Cloudflare edge, SNI <name>.<zone>
#          → the CUSTOM HOSTNAME below      ← this file; the only thing that attributes a grey
#                                             hostname to the zone, and the only thing that
#                                             answers it with a certificate of its own
#          → origin-<name>.<zone>           (custom_origin_server, proxied CNAME at the tunnel)
#          → tunnel ingress rewrites Host back to <name>.<zone> (tunnel.tf)
#          → Envoy → the app's existing HTTPRoute
#
# NO INSTANCE TODAY, AND THE WHOLE FILE IS COUNTED OUT TO ZERO. `ntfy` was the only row that ever
# set `preferred: true`, and it is retired (ADR-0074) — so `local.preferred_hosts` is empty, the
# custom hostname (with its certificate), the `origin-<name>` record, `cdn.<zone>` and the
# fallback origin all derive to nothing and the next apply destroys them. The code stays: a
# DNS-only name is a client-side decision that has nothing to do with push, and the next row that
# needs one should have to add a row, not rebuild this shape from ADR-0053. Note what a preferred
# row is FOR, though, because nothing here wants one now: it exists so a phone that FETCHES from
# this cluster gets a reachable edge, and a Slack webhook (ADR-0074) has no such phone — the sender
# only has to reach Slack.
#
# WHY THE ORIGIN IS A SECOND NAME IN THIS ZONE, and not the fallback origin: a custom hostname
# cannot fetch the name it is serving, and ADR-0052 measured the obvious alternative — a fallback
# origin pointed at the tunnel — answering `530 / 1016`, because a Tunnel-backed origin resolves to
# Cloudflare's own anycast addresses. `origin-<name>.<zone>` is a proxied RECORD in this zone, so
# the fetch enters Cloudflare's edge like any other request and the tunnel serves it.
#
# WHY `custom_origin_server` IS THE WHOLE DIFFERENCE. ADR-0052 built this shape too, without that
# field, and it failed twice over: `1000` for a same-zone hostname and `1016` on the origin fetch.
# With the field pinned, the origin fetch has somewhere to go — measured 2026-12-03 on `ntfy`, the
# only preferred row this zone has had: `200` through the 优选 chain from a CN source, certificate
# `CN=ntfy.example.com` (SSL Corporation / Cloudflare TLS Issuing ECC CA 4), `_cf-custom-hostname` TXT written by Cloudflare itself (a same-zone
# custom hostname validates its own DNS control — no hand-placed `_acme-challenge` record, which
# ADR-0052's fact 2 had needed).
#
# WHY THE `_cf-custom-hostname` TXT IS NOT DECLARED HERE. It is Cloudflare's, not ours: for a
# hostname inside the SaaS zone, Cloudflare creates the ownership record itself when the custom
# hostname is created, and the API NULLS `ownership_verification` once the hostname activates — so
# a Terraform-managed copy could not be removed or re-derived, and declaring it would leave a
# permanent plan diff. The record is visible in the zone (grey TXT, no comment); leave it.
#
# WHAT THE TOKEN NEEDS: `Zone → SSL and Certificates: Edit`. The Workers scopes ADR-0052 D4 added
# (`Account → Workers Scripts`, `Zone → Workers Routes`) are no longer used by this root.

# One custom hostname per preferred row. `for_each` over the SAME set the DNS shape and the ingress
# rule read, so a second preferred name needs no edit here either — and dropping `preferred: true`
# from its row destroys the hostname, the origin record and the ingress rule together.
resource "cloudflare_custom_hostname" "preferred" {
  for_each = local.preferred_hosts

  zone_id  = var.zone_id
  hostname = each.key

  # The load-bearing field (ADR-0053). A LITERAL here would be the one way to break this shape
  # without any file disagreeing with another: `public_surface` asserts it stays a reference.
  custom_origin_server = local.preferred_origin_hosts[each.key]

  # `txt` + `dv` + the CA and TLS floor the zone already holds: a same-zone hostname's DCV record
  # is created by Cloudflare itself, so the method states intent rather than a chore. Pinning them
  # is what keeps this resource a NO-OP on every plan — `ssl` is one nested object, so an unset
  # field reads as "remove it" and would re-order a certificate that is already issued and serving
  # (`ssl_com` with the same CA is what the live hostname has). A re-created hostname inherits the
  # same shape instead of silently asking for one the CA cannot complete here.
  #
  # `min_tls_version` is the LIVE value, not the API default. It read `"1.0"` from 2026-11-21 to
  # 2026-12-05 while the hostname served `1.3`: the API had been set to 1.3 by hand, the plan was
  # a no-op because the provider (≤ 5.29.0) kept the stored value across refresh, and so nothing
  # said the two disagreed. Provider 5.30.0 ("custom_hostname: stop custom certificate drift")
  # reads the field back honestly, and the first plan under it proposed `1.3 -> 1.0` — a TLS
  # downgrade of the one public name that terminates at Cloudflare for SaaS, asked for by a
  # line whose own comment called it "the floor the zone already holds". The floor is ADR-0056's
  # (1.3 on the origin); the edge-facing hostname holds it too. Re-pin it here if the zone's
  # minimum ever moves — never to the API default.
  ssl = {
    method                = "txt"
    type                  = "dv"
    certificate_authority = "ssl_com"
    settings = {
      min_tls_version = "1.3"
    }
  }

  # The origin name must exist before the hostname is created, and the grey public record before
  # Cloudflare will attribute it. On a fresh apply the order is otherwise Terraform's guess.
  depends_on = [
    cloudflare_dns_record.public,
    cloudflare_dns_record.cdn_hop,
    cloudflare_dns_record.preferred_origin,
  ]
}

# The zone-level prerequisite (ADR-0053 D4): Cloudflare refuses to activate any custom hostname
# until the SaaS zone names a fallback origin, and refuses to name one that is not a proxied record
# in the zone. Nothing routes through it here — every preferred name pins its own origin — which is
# why its record is TEST-NET-1 rather than an app.
resource "cloudflare_custom_hostname_fallback_origin" "preferred" {
  count = length(local.preferred_hosts) > 0 ? 1 : 0

  zone_id = var.zone_id
  origin  = local.preferred_fallback

  depends_on = [cloudflare_dns_record.preferred_fallback]
}

# `fallback.<zone>`: a REQUIRED FIELD's DNS record, not a route. `192.0.2.1` is TEST-NET-1 — an
# address that is never a server, so a request that reaches this name (nothing should) fails
# visibly instead of quietly serving whatever a real origin would. Proxied because that is the
# condition Cloudflare checks; the zone WAF's geo challenge would also answer it, which is fine for
# a name no client is given.
#
# TEARING IT DOWN IS TWO APPLIES (measured 2026-12-11, ADR-0074). Destroying the origin first and
# the record second is the correct order and it is what the graph does — and Cloudflare still
# refused the record DELETE with error 1039 ("configured as a fallback origin server for SSL for
# SaaS"), because the origin association was still visible to that check a moment after its own
# destroy reported complete. The retry a minute later was the record alone and it applied. So a
# 1039 on this record during a teardown is expected: plan again, do not reach for a `-target`.
resource "cloudflare_dns_record" "preferred_fallback" {
  count = var.manage_dns && length(local.preferred_hosts) > 0 ? 1 : 0

  zone_id = var.zone_id
  name    = local.preferred_fallback
  type    = "A"
  content = "192.0.2.1"
  proxied = true
  ttl     = 1
  comment = "fallback origin (ADR-0053) — a required field, not a route; nothing fetches it"
}
