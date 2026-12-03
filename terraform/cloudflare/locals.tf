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
  # consumer grew a SECOND SHAPE in ADR-0052 (`preferred` rows resolve DNS-only) but it is still
  # this one list: `dns_record.public` keeps one record per name and switches attributes, never a
  # second allowlist.
  public_host_list = sort(tolist(setunion(local.public_hosts, local.extra_public_hosts)))

  # The HTTP half: what the tunnel sends to the edge's data plane. `router-ssh` is not in
  # here — it is an SSH origin, and sending it to Envoy would answer 400.
  public_http_host_list = sort(tolist(local.public_hosts))

  # ── the 优选 field: the names whose RESOLUTION is not Cloudflare's (ADR-0052) ───────────────
  # `preferred: <host>` on a public row says "this name's record is a DNS-ONLY CNAME to
  # <host>" — a community edge list (`cloudflare.182682.xyz` today) whose IPs answer faster
  # from mainland China than the anycast address Cloudflare would have assigned. A DNS-only
  # answer is returned to the client verbatim, so the CLIENT's resolver picks the edge; that
  # is the whole mechanism, and it is why the record cannot stay proxied.
  #
  # It is a row field rather than a switch here for ADR-0051's reason: the decision belongs to
  # the row that publishes the name. The target is a THIRD PARTY's DNS name, which is also why
  # it lives in a row and not in `tunnel.tf` — `scripts/checks/gate.py`'s literal sweep refuses
  # a hostname typed there (that is how a name gets published that no row asked for), and
  # `scripts/checks/registration.py` type-checks the value as a bare DNS name.
  #
  # NOTHING ELSE DERIVES FROM THIS MAP except the records: the ingress stays keyed on
  # `public_http_host_list` and the WAF skip on `waf_skip_host_list`, because a preferred name
  # still enters through the same tunnel and still answers from this zone — only the edge it
  # lands on changes (saas.tf holds the rule that keeps it answering).
  preferred_targets = {
    for name, row in local.all_rows : name => try(row.preferred, null)
    if try(row.preferred, null) != null
  }

  preferred_hosts = {
    for pair in flatten([
      for owner, hosts in local.all_route_hosts : [
        for host in hosts : { host = host, target = local.preferred_targets[owner] }
      ]
      if lookup(local.public_rows, owner, false) && contains(keys(local.preferred_targets), owner)
    ]) : pair.host => pair.target
  }

  # A list as well as a map: the map carries the target into the record (`tunnel.tf`), the list
  # is what `proxied` is inverted against — one record, two attribute values.
  preferred_host_list = sort(keys(local.preferred_hosts))

  # The fallback origin Cloudflare for SaaS fetches a preferred name from (`saas.tf`). It has
  # to be a PROXIED record in this zone whose target is the tunnel, and the request keeps the
  # CUSTOM HOSTNAME in `Host` — so `ntfy.<zone>`'s existing ingress rule and HTTPRoute answer
  # it, and no second name, route or listener appears anywhere. What this name does NOT have is
  # an ingress rule, so a request that types it into a browser gets the tunnel's
  # `http_status:404` catch-all: it exists for Cloudflare to fetch, which is the honest shape
  # for a landing pad (a name that answers 404 is not a published app).
  saas_fallback_origin = "saas-origin.${var.zone_name}"

  # geodata.<zone> is a WAF-skip name and NOT a tunnel name: it is an R2 custom
  # domain serving the geosite/geoip dat files that honk (router) and mihomo (phone)
  # download. Both are headless — a terminal Managed Challenge is an outage, not a gate —
  # and the phone can be behind a US/JP exit while roaming, so no IP- or country-based
  # exemption reaches it. Same one-field reason as the public names: no browser, no cookie.
  #
  # The SaaS fallback origin (ADR-0052) joins it for the same reason, and only while a preferred
  # row exists: Cloudflare fetches a custom hostname FROM that name, with ITS OWN `Host`, so the
  # skip rule's hostname test would not match the preferred name it is fetching for — a Managed
  # Challenge would be delivered to a machine as if it were the app. Empty set = no name added,
  # so a root with no `preferred:` row has exactly the skip list ADR-0051 left it.
  extra_waf_skip_hosts = setunion(
    toset(["geodata.${var.zone_name}"]),
    length(local.preferred_hosts) > 0 ? toset([local.saas_fallback_origin]) : toset([]),
  )
  waf_skip_host_list = sort(tolist(setunion(toset(local.public_host_list), local.extra_waf_skip_hosts)))

  # The ONE Access application left (ADR-0051): `router-ssh`, because a bare SSH port behind
  # a tunnel is the only shape here worth a person-shaped door. Not route-derived — the name
  # has no row to derive it from — and deliberately NOT `ntfy`/`flux-webhook`, whose clients
  # cannot answer a browser gate (that is what `machine` and `native` mean).
  access_host_list = sort(tolist(local.extra_public_hosts))
}
