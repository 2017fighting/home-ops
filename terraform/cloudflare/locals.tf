# The public allowlist (ADR-0051). This root no longer derives one Cloudflare surface per
# Gate Class: the zone is NOT published any more, three names are. The one field that decides
# which is `public:` on a registration row — everything else here is the projection of that
# field onto the three surfaces that still exist (the tunnel ingress, the DNS records and the
# zone WAF's skip rule), plus the two names that have no row and are written down once.
#
# `edge:` — the Gate Class — is deliberately NOT read here (ADR-0051). It keeps its meaning
# (CONTEXT.md; `scripts/gateclass.py`) and its one consequence (the Authelia bypass table,
# check 4b), but it no longer names a Cloudflare surface: the derivation below reads ONE row
# field, and a `gated`/`sso` name that is not published simply does not resolve.
#
# WHAT WENT, so a reader does not go looking: `gated_hosts` (one Access application per
# `gated`/`sso` route hostname) and the per-row WAF skip derivation. Both were consequences
# of ADR-0020's "the tunnel routes every name", which ADR-0051 retires. The `gated`/`sso`
# classes keep their MEANING (CONTEXT.md, scripts/gateclass.py) — they no longer have a
# Cloudflare consequence, because a name in neither class is reachable from the tailnet only.
locals {
  repo = "${path.module}/../.."

  # Rows from BOTH registries: `flux-webhook` is an Infra Pivot row and is one of the three
  # public names, so a projection that read `app-registry.yaml` alone would publish nothing
  # for GitHub to call. The App Registry row wins a name both register (`{**pivot, **app}`),
  # the precedence `scripts/checks/hostclass.py` states and `test_no_name_is_registered_by_-
  # both_resourcesets` pins as impossible today.
  app_rows   = { for r in yamldecode(file("${local.repo}/clusters/home/app-registry.yaml")).spec.inputs : r.name => r }
  infra_rows = { for r in yamldecode(file("${local.repo}/clusters/home/infra-pivot.yaml")).spec.inputs : r.name => r }
  all_rows   = merge(local.infra_rows, local.app_rows)

  # Route hostnames keyed by the directory that owns the route file: the HTTPRoute IS the
  # record (CONTEXT.md "Cluster DNS"), so reading it beats restating it.
  app_hosts = {
    for f in fileset("${local.repo}/apps", "*/httproute.yaml") :
    dirname(f) => try(yamldecode(file("${local.repo}/apps/${f}")).spec.hostnames, [])
  }
  infra_hosts = {
    for f in fileset("${local.repo}/infrastructure", "*/httproute.yaml") :
    dirname(f) => try(yamldecode(file("${local.repo}/infrastructure/${f}")).spec.hostnames, [])
  }

  all_route_hosts = merge(local.app_hosts, local.infra_hosts)

  # THE FIELD, projected once: which owners asked to stay on the internet.
  public_rows = { for name, row in local.all_rows : name => try(row.public, false) }

  # THE ALLOWLIST. Three names today (`flux-webhook`, `ntfy`, `router-ssh`); a fourth is a
  # row with `public: true`, never an edit here — except `router-ssh`, which has no row:
  # it is a non-HTTP tunnel origin (CONTEXT.md "Gate Class"), the same exception ADR-0020
  # needed for its Access application, declared once in `extra_public_hosts` below.
  public_hosts = toset(flatten([
    for owner, hosts in local.all_route_hosts : hosts
    if lookup(local.public_rows, owner, false)
  ]))

  # The one name no derivation can reach: an SSH origin with no HTTPRoute and no row. The
  # tunnel rule and the DNS record for it are both derived from this set, so the literal
  # `ssh://192.168.9.1:22` in tunnel.tf is the only hand-written thing about it.
  extra_public_hosts = toset(["router-ssh.${var.zone_name}"])

  # Everything the internet may resolve. One list, three consumers (tunnel ingress, DNS
  # records, WAF skip), and `sort` because a `toset` has no iteration order — an unsorted
  # rendering would rewrite all three (and dirty the plan) between runs for no change. The DNS
  # consumer grew a SECOND SHAPE (ADR-0052: `preferred` rows are DNS-only at `cdn.<zone>`) but it
  # is still this one list — `dns_record.public` keeps one record per name and switches attributes.
  public_host_list = sort(tolist(setunion(local.public_hosts, local.extra_public_hosts)))

  # The HTTP half: what the tunnel sends to the edge's data plane. `router-ssh` is not in
  # here — it is an SSH origin, and sending it to Envoy would answer 400.
  public_http_host_list = sort(tolist(local.public_hosts))

  # ── the 優選 hop: the one name whose RESOLUTION is not Cloudflare's (ADR-0052) ────────────────
  # `preferred: true` on a public row says "this name's record is a DNS-only CNAME at
  # `cdn.<zone>`, which is itself a DNS-only CNAME at a community edge list
  # (`var.preferred_cname`)". The client's resolver then picks the Cloudflare edge instead of
  # accepting the anycast address Cloudflare assigns — the whole point, and the reason the record
  # cannot stay proxied.
  #
  # WHY A HOP AND NOT THE LIST IN THE ROW: one place to switch the edge list for every preferred
  # name. `cdn.<zone>` exists only as that chain — no ingress rule and no HTTPRoute mention it.
  #
  # WHY THE NAME NEEDS A WORKER (measured 2026-12-03, ADR-0052): a DNS-only record ALONE is
  # refused — `403`, "DNS points to prohibited IP" (error 1000), because the edge does not
  # attribute a grey hostname to the zone. A Worker route changes that: the hostname becomes zone
  # traffic and the Worker runs, which is also why NO Cloudflare-for-SaaS layer is needed
  # (measured: a grey name with a route answered 200; the same shape via a custom hostname answered
  # 1000, and the custom hostname's origin fetch could not reach the tunnel at all — `530 / 1016`).
  # The Worker calls this cluster's tunnel by name (`preferred_origin_hosts`), and that ingress rule
  # rewrites `Host` back to the public name, which is what lets the EXISTING HTTPRoute serve it with
  # no second route and no rename.
  preferred_rows = {
    for name, row in local.all_rows : name => true
    if try(row.preferred, false)
  }

  preferred_hosts = toset(flatten([
    for owner, hosts in local.all_route_hosts : hosts
    if lookup(local.preferred_rows, owner, false)
  ]))

  # One origin name per preferred NAME, derived from its first label: `ntfy.<zone>` is fetched as
  # `origin-ntfy.<zone>`. The Worker's mapping and the ingress rule share this key, so a second
  # preferred name needs no edit anywhere but its own row.
  preferred_origin_hosts = {
    for host in local.preferred_hosts : host => "origin-${split(".", host)[0]}.${var.zone_name}"
  }

  # The shared hop every preferred name CNAMEs at (a DNS-only chain; it answers nothing itself).
  preferred_cdn = "cdn.${var.zone_name}"

  # geodata.<zone> is the fourth WAF-skip name and NOT a tunnel name: it is an R2 custom
  # domain serving the geosite/geoip dat files that honk (router) and mihomo (phone)
  # download. Both are headless — a terminal Managed Challenge is an outage, not a gate —
  # and the phone can be behind a US/JP exit while roaming, so no IP- or country-based
  # exemption reaches it. Same one-field reason as the public names: no browser, no cookie.
  extra_waf_skip_hosts = toset(["geodata.${var.zone_name}"])
  waf_skip_host_list   = sort(tolist(setunion(toset(local.public_host_list), local.extra_waf_skip_hosts)))

  # The ONE Access application left (ADR-0051): `router-ssh`, because a bare SSH port behind
  # a tunnel is the only shape here worth a person-shaped door. Not route-derived — the name
  # has no row to derive it from — and deliberately NOT `ntfy`/`flux-webhook`, whose clients
  # cannot answer a browser gate (that is what `machine` and `native` mean).
  access_host_list = sort(tolist(local.extra_public_hosts))
}
