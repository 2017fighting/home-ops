# The public allowlist (ADR-0051). This root no longer derives one Cloudflare surface per
# Gate Class: the zone is NOT published any more, three names are. The one field that decides
# which is `public:` on a registration row — everything else here is the projection of that
# field onto the three surfaces that still exist (the tunnel ingress, the DNS records and the
# zone WAF's skip rule), plus the two names that have no row and are written down once.
#
# ADR-0063 adds a SECOND permission beside `public:` — `mtls: true`, the Client Certificate
# Gate — and this file derives its one list too (`mtls_host_list`), which `mtls.tf` (the CA's
# hostname association) and `waf.tf` (the enforcing `block`) both read.
#
# `edge:` — the Gate Class — is deliberately NOT read here (ADR-0051). It keeps its meaning
# (CONTEXT.md; `scripts/gateclass.py`) and its one consequence (the gate's policy table,
# check 4c), but it no longer names a Cloudflare surface: the derivation below reads ONE row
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

  # THE CLUSTER DOMAIN IS A PLACEHOLDER IN A ROUTE FILE (ADR-0082): every HTTPRoute spells its
  # hostname `<label>.${cluster_domain}`, which Flux substitutes when it renders — but Terraform
  # reads the same file with `yamldecode` and substitutes NOTHING, so `spec.hostnames` arrives
  # here verbatim and the tunnel ingress, the DNS records and the WAF skip would all be planned
  # with `immich.${cluster_domain}` as a hostname (measured 2026-12-18 in `terraform console`).
  # `var.zone_name` is the same SOPS value the gate handed this root (`tfgate.py`'s
  # `_provider_env`), so the replacement keeps one declaration of the domain and both forms —
  # route file and Terraform — agree. `$${cluster_domain}` is HCL's escape for the literal token.
  cluster_domain_token = "$${cluster_domain}"

  all_route_hosts = {
    for owner, hosts in merge(local.app_hosts, local.infra_hosts) :
    owner => [for host in hosts : replace(host, local.cluster_domain_token, var.zone_name)]
  }

  # THE FIELD, projected once: which owners asked to stay on the internet.
  public_rows = { for name, row in local.all_rows : name => try(row.public, false) }

  # THE ALLOWLIST. Five names today (`flux-webhook`, `agent-swarm-webhook`, `router-ssh`, and
  # the two certificate-gated names ADR-0063 added); a sixth is a row with `public: true`, never
  # an edit here — except `router-ssh`, which has no row:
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

  # ── the CLIENT CERTIFICATE GATE (ADR-0063) ─────────────────────────────────────────────
  # `mtls: true` is a SECOND permission, not a stronger `public`: the row must say both, so
  # every name here already has the three surfaces above, and gains two more — the managed
  # CA's hostname association (`mtls.tf`) and one WAF `block` above the skip (`waf.tf`). Both
  # read this ONE list, which is what makes the association and the rule unable to disagree
  # about which names are gated. Legal on `native` rows only (check 1b): the classes whose
  # clients cannot join a tailnet are not one kind, and only some of those clients can hold a
  # certificate — a phone client and a GitHub webhook cannot (ADR-0063 fact 2).
  mtls_rows = { for name, row in local.all_rows : name => true if try(row.mtls, false) }

  mtls_hosts = toset(flatten([
    for owner, hosts in local.all_route_hosts : hosts
    if lookup(local.mtls_rows, owner, false)
  ]))

  mtls_host_list = sort(tolist(local.mtls_hosts))

  # ── the 优选 hop: the one name whose RESOLUTION is not Cloudflare's (ADR-0052, ADR-0053) ────────
  # `preferred: true` on a public row says "this name's record is a DNS-only CNAME at
  # `cdn.<zone>`, which is itself a DNS-only CNAME at a community edge list
  # (`var.preferred_cname`)". The client's resolver then picks the Cloudflare edge instead of
  # accepting the anycast address Cloudflare assigns — the whole point, and the reason the record
  # cannot stay proxied.
  #
  # WHY A HOP AND NOT THE LIST IN THE ROW: one place to switch the edge list for every preferred
  # name. No ingress rule and no HTTPRoute mentions it — but do NOT read it as belonging to the
  # preferred rows: seven dashboard-made names (`www`, `geodata`, `mihomo`, `assets`, `oci`, `track`,
  # `vps`) CNAME at it today, which is why `tunnel.tf` keeps the record unconditionally (ADR-0074).
  #
  # WHY THE NAME NEEDS CLOUDFLARE FOR SAAS (ADR-0053; measured 2026-12-03): a DNS-only record ALONE
  # is refused — `403`, "DNS points to prohibited IP" (error 1000) — because the edge does not
  # attribute a grey hostname to the zone. A custom hostname DOES attribute it, and the field
  # ADR-0052's failed attempt was missing is `custom_origin_server`: with the origin pinned to
  # `origin-<name>.<zone>` (below), the fetch reaches this cluster's tunnel, where a fallback origin
  # on the tunnel itself could not (`530 / 1016` — a Tunnel-backed origin resolves to Cloudflare's
  # own anycast addresses). `saas.tf` declares all of it. The Worker that served this shape before
  # is gone (ADR-0053): it was the same mechanism with one extra hop and no certificate of its own.
  #
  # WHY THE ORIGIN NAME AND NOT THE PUBLIC ONE: a custom hostname cannot fetch the name it is
  # serving (the fetch would be resolved again, and the public record is grey anyway).
  # `origin-<name>.<zone>` is a proxied CNAME at the tunnel, and its ingress rule rewrites `Host`
  # back to the public name, which is what lets the EXISTING HTTPRoute serve it with no second
  # route and no client-side rename (ADR-0042's `base-url` argument; that client is gone with
  # ntfy, ADR-0074). **No row sets `preferred: true` today**, so this map is empty and the three
  # consumers below derive nothing — kept rather than deleted because the next name whose clients
  # pick their own edge needs no edit beyond its own row (ADR-0053).
  preferred_rows = {
    for name, row in local.all_rows : name => true
    if try(row.preferred, false)
  }

  preferred_hosts = toset(flatten([
    for owner, hosts in local.all_route_hosts : hosts
    if lookup(local.preferred_rows, owner, false)
  ]))

  # One origin name per preferred NAME, derived from its first label: `<name>.<zone>` is fetched as
  # `origin-<name>.<zone>`. THREE consumers share this one key — the tunnel ingress rule, the
  # custom hostname's `custom_origin_server` (saas.tf) and the WAF skip below — so a second
  # preferred name needs no edit anywhere but its own row, and a mismatch between them is an
  # outage with no symptom until someone in the wrong country fetches it. `public_surface`
  # (scripts/checks/gate.py) pins that the two HCL consumers still read this map.
  preferred_origin_hosts = {
    for host in local.preferred_hosts : host => "origin-${split(".", host)[0]}.${var.zone_name}"
  }

  # The shared hop every preferred name CNAMEs at (a DNS-only chain; it answers nothing itself).
  preferred_cdn = "cdn.${var.zone_name}"

  # The fallback origin Cloudflare for SaaS requires before it will activate ANY custom hostname,
  # and the one name in this file that serves nothing: every preferred name pins its own
  # `custom_origin_server`, so no request ever falls back. `saas.tf` gives it a proxied record at
  # TEST-NET-1 (192.0.2.1) instead of a real origin — the field is a prerequisite, not a route
  # (ADR-0053 D4). Deleting the name is not an option: the zone then loses the custom hostname
  # with it.
  preferred_fallback = "fallback.${var.zone_name}"

  # geodata.<zone> is the fourth WAF-skip name and NOT a tunnel name: it is an R2 custom
  # domain serving the geosite/geoip dat files that honk (router) and mihomo (phone)
  # download. Both are headless — a terminal Managed Challenge is an outage, not a gate —
  # and the phone can be behind a US/JP exit while roaming, so no IP- or country-based
  # exemption reaches it. Same one-field reason as the public names: no browser, no cookie.
  extra_waf_skip_hosts = toset(["geodata.${var.zone_name}"])

  # THE 优选 ORIGINS ARE IN THE SET TOO (ADR-0053), and the reason is the client, not the name:
  # every request to a preferred name is FETCHED from `origin-<name>.<zone>` on behalf of the
  # person who made it, so the zone's geo challenge (`ip.src.country ne CN/HK/JP`) would answer
  # that fetch — not the visitor — with a page no browserless client can solve. The claim in ADR-0052's
  # consequences ("carries the same gate as the name it mirrors") was true of the app's own ACLs
  # and false of this file until now; the origin name is not a second door, it is the same door
  # seen from Cloudflare's side. NOT verified from a source outside `$my_vps` — a US VPS on that
  # list answers 200 either way, so this is defence, not a measurement (ADR-0053).
  waf_skip_host_list = sort(tolist(setunion(
    setunion(toset(local.public_host_list), toset(values(local.preferred_origin_hosts))),
    local.extra_waf_skip_hosts,
  )))

  # The ONE Access application left (ADR-0051): `router-ssh`, because a bare SSH port behind
  # a tunnel is the only shape here worth a person-shaped door. Not route-derived — the name
  # has no row to derive it from — and deliberately NOT `flux-webhook`/`agent-swarm-webhook`, whose clients
  # cannot answer a browser gate (that is what `machine` and `native` mean).
  access_host_list = sort(tolist(local.extra_public_hosts))
}
