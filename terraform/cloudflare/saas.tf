# The 优选 exception's RULE layer (ADR-0052): one Cloudflare for SaaS custom hostname per name
# a row marked `preferred:`.
#
# WHY THIS FILE EXISTS, given the DNS record alone is what sends a client to a faster edge
# (`tunnel.tf`). A DNS-only record is not proxied, and the zone's settings only apply to proxied
# traffic — Cloudflare's "Certificate and hostname priority" says it outright ("if a hostname
# resource record is not proxied … that zone's settings are not applied"). Without a rule, the
# request that landed on the preferred edge would be answered as direct-IP access for a name
# nobody owns. A custom hostname IS that rule — and the same page ranks an EXACT custom hostname
# above the zone's own DNS record — so the name keeps answering from this zone, through this
# zone's WAF and this zone's tunnel, while the edge it lands on is chosen by the client's
# resolver instead of by Cloudflare.
#
# WHY THE SAME NAME AND NOT A SECOND ONE. A custom hostname may be a subdomain of the zone that
# provides it (only a hostname equal to the zone NAME is refused), which is what makes a
# single-domain 优选 possible at all: the record and the rule describe one name, and the request
# reaches the connector carrying that name in `Host`. The consequence is the good one — no
# second ingress rule, no second HTTPRoute, no rename, and therefore no `base-url` change on
# ntfy's iOS clients (ADR-0042: the poll topic is sha256(base-url + "/" + topic)).
#
# THE FALLBACK ORIGIN is the zone-level knob below: the proxied record (`dns_record.saas_origin`,
# `tunnel.tf`) Cloudflare fetches a custom hostname from. `custom_origin_server` would avoid it
# by naming a record per hostname and is deliberately NOT used — on the Free plan it drags in
# SNI rewriting, which is Enterprise. One knob, one name, nothing per-row to keep in step.

resource "cloudflare_custom_hostname_fallback_origin" "preferred" {
  count = var.manage_dns && length(local.preferred_hosts) > 0 ? 1 : 0

  zone_id = var.zone_id
  origin  = local.saas_fallback_origin

  # Cloudflare only accepts the origin once the record it names exists and is proxied.
  depends_on = [cloudflare_dns_record.saas_origin]
}

resource "cloudflare_custom_hostname" "preferred" {
  for_each = var.manage_dns ? local.preferred_hosts : {}

  zone_id  = var.zone_id
  hostname = each.key

  # `txt` DCV, for the reason the name lives in this zone at all: HTTP validation asks the
  # hostname to serve a token, and the hostname's record is re-pointed (DNS-only) exactly while
  # the rule does not exist yet — a chicken and egg. The TXT record below is created from this
  # resource's own `ownership_verification`, so activation takes no dashboard step.
  #
  # `type = "dv"` is the only value Cloudflare accepts here (domain validation); the fields this
  # leaves alone are certificate-authority preferences — Cloudflare issues from whichever CA it
  # uses for the zone.
  ssl = {
    method = "txt"
    type   = "dv"
    settings = {
      min_tls_version = "1.2"
    }
  }

  depends_on = [cloudflare_custom_hostname_fallback_origin.preferred]
}

# The ownership record, created from the resource rather than typed: Cloudflare picks the token,
# and `ownership_verification` is where it says which TXT to place. In this zone that record is
# ours to create — the whole reason a single-domain 优选 needs no second domain and no registrar
# detour.
resource "cloudflare_dns_record" "custom_hostname_verification" {
  for_each = cloudflare_custom_hostname.preferred

  zone_id = var.zone_id
  # `trimsuffix`: the API reports an FQDN, the record wants a name in this zone.
  name    = trimsuffix(each.value.ownership_verification.name, ".")
  content = each.value.ownership_verification.value
  type    = "TXT"
  ttl     = 1
  comment = "Cloudflare for SaaS ownership verification (ADR-0052) — from the custom hostname, do not hand-edit"
}
