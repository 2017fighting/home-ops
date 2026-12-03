# The 優選 Worker (ADR-0052): what makes a DNS-only published name work at all.
#
# A public name whose record is DNS-only is refused by the edge — `403`, "DNS points to prohibited
# IP", error 1000 — UNTIL a Worker route matches it. With the route the hostname is zone traffic,
# the Worker runs before origin resolution, and no Cloudflare-for-SaaS layer is needed (measured
# 2026-12-03: the SaaS shape answered 1000 for a same-zone hostname, and its origin fetch could not
# reach a tunnel at all — `530 / 1016`, because Tunnel-backed origins resolve to Cloudflare's own
# anycast addresses). `worker.js` beside this file is the script; its header has the rest.
#
# WHY THE SCRIPT NAME IS `ntfy-preferred`: it predates the second preferred name. ONE script serves
# every preferred name (it derives `origin-<first-label>.<zone>` from the request host, which is the
# same key the ingress rules use), so the name is cosmetic — renaming it would replace the script
# under a live route for nothing.
#
# WHY ONE ROUTE PER NAME, and not a wildcard: routes match hostnames, and the derivation has to name
# exactly the published names — a `*.<zone>/*` route would put every grey name in the zone behind
# this Worker, which is the wildcard publication ADR-0051 removed.
resource "cloudflare_workers_script" "preferred" {
  count = length(local.preferred_hosts) > 0 ? 1 : 0

  account_id  = var.account_id
  script_name = "ntfy-preferred"
  content     = file("${path.module}/worker.js")
}

resource "cloudflare_workers_route" "preferred" {
  # `script` wants the script NAME here, and `.id` is the name in this provider version (the v5
  # upgrade guide points at `.id`) — the route is what makes the DNS-only record serveable, so this
  # reference is the load-bearing half of ADR-0052.
  for_each = var.manage_dns ? local.preferred_hosts : toset([])

  zone_id = var.zone_id
  pattern = "${each.value}/*"
  script  = cloudflare_workers_script.preferred[0].id

  depends_on = [cloudflare_dns_record.public, cloudflare_dns_record.preferred_cdn]
}
