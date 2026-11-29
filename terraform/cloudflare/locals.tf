# The Gate Class is ONE field per App Registry row (CONTEXT.md "Gate Class",
# ADR-0020). This root does not keep its own copy of anything: it reads the rows and
# the routes they own, and derives the Cloudflare side from them. That is the whole
# point of the design — the retired per-name tunnel allowlist was 30 hand-kept lines
# mirroring routes by convention, and nothing could check it.
#
# Two different derivations exist on purpose, and they are NOT the same:
#   Authelia forward-auth bypasses   sso | native | machine   (apps/authelia/configmap.yaml)
#   Access gates                          gated | sso        (access.tf)
# `sso` still authenticates at the edge — it just logs itself in afterwards.
locals {
  repo = "${path.module}/../.."

  # The enrollment page's own name (ADR-0047 D1/D6): typed ONCE, here, so the gate rule
  # (enroll.tf) cannot spell a different one. The page's YAML cannot read a Terraform local —
  # `apps/enroll/httproute.yaml` and the Authelia rule stay the two literal lines they are,
  # and a generator for three lines would be a new seam for a string that moves with the zone.
  enroll_page = "enroll.${var.zone_name}"

  app_rows   = { for r in yamldecode(file("${local.repo}/clusters/home/app-registry.yaml")).spec.inputs : r.name => r }
  infra_rows = { for r in yamldecode(file("${local.repo}/clusters/home/infra-pivot.yaml")).spec.inputs : r.name => r }

  # Route hostnames keyed by the directory that owns the route file: the HTTPRoute
  # IS the record (CONTEXT.md "Cluster DNS"), so reading it beats restating it.
  app_hosts = {
    for f in fileset("${local.repo}/apps", "*/httproute.yaml") :
    dirname(f) => try(yamldecode(file("${local.repo}/apps/${f}")).spec.hostnames, [])
  }
  infra_hosts = {
    for f in fileset("${local.repo}/infrastructure", "*/httproute.yaml") :
    dirname(f) => try(yamldecode(file("${local.repo}/infrastructure/${f}")).spec.hostnames, [])
  }

  gate_class = merge(
    { for name, row in local.app_rows : name => try(row.edge, "") },
    { for name, row in local.infra_rows : name => try(row.edge, "") },
  )

  all_route_hosts = merge(local.app_hosts, local.infra_hosts)

  bypass_hosts = toset(flatten([
    for owner, hosts in local.all_route_hosts : hosts
    if contains(["native", "machine"], lookup(local.gate_class, owner, ""))
  ]))

  # Non-HTTP tunnel origins (CONTEXT.md "Gate Class"): hostnames the tunnel
  # serves that have NO HTTPRoute and NO App Registry row, so no derivation can
  # reach them. Declared here explicitly, one set per Cloudflare surface they
  # must join:
  #   extra_gated_hosts  -> the Access application (same for_each as route-derived
  #                         names, identical shape by construction)
  #   extra_bypass_hosts -> the zone WAF skip — the client is `cloudflared access`,
  #                         which has no browser and cannot solve the geo
  #                         challenge (the 2026-10-30 flux-webhook failure class)
  # A non-HTTP origin is the ONE legitimate case of a name in BOTH sets: an HTTP
  # gated name keeps its challenge (a browser can solve it, then log in); an SSH
  # client cannot, yet still logs in through the Edge Gate.
  #
  # geodata.<zone> (2026-11-18) is the second kind of exception, and it is an R2
  # custom domain, not a tunnel origin: it serves the two geosite/geoip dat files
  # that honk (router) and mihomo (phone) download. Both are headless — a terminal
  # Managed Challenge is an outage, not a gate — and the phone can be behind a
  # US/JP exit while roaming, so no IP- or country-based exemption reaches it.
  # Same one-field reason as above: the token is the URL, the client has no browser.
  extra_gated_hosts  = toset(["router-ssh.${var.zone_name}"])
  extra_bypass_hosts = toset(["router-ssh.${var.zone_name}", "geodata.${var.zone_name}"])

  # The ONE Cloudflare surface this set feeds is the zone WAF's "do not challenge
  # this class" rule (waf.tf) — since the wildcard Access application was retired
  # (2026-10-30) there is no Access bypass left to feed: Access gates `gated`/`sso`
  # names only, so `native`/`machine` needs no Cloudflare exemption beyond the WAF.
  # WAF wants one expression string, so sort it here once — a toset has no
  # defined iteration order, and an unsorted `join()` would rewrite the expression
  # (and dirty the plan) between runs for no change of meaning.
  bypass_host_list = sort(tolist(setunion(local.bypass_hosts, local.extra_bypass_hosts)))

  # EGRESS ENROLLMENT (ADR-0047 D1/D9) — the third surface, and the only one that is
  # derived and has NO hand-written exception set beside it: what a row may declare is
  # the Gate Class Table's fourth column (`native` = `enroll?`, the other three `none`,
  # enforced by the lint's row-field check), and the names it covers are those rows'
  # route hostnames. Two derivations, because the filter has to read a ROW FIELD where
  # the other two read a row's class:
  #   enroll_rows    THE FIELD, projected once. Both `try` calls are load-bearing: an app
  #                  row that says nothing has no `enroll` key, and `all_route_hosts`
  #                  also holds infra owners, which `app_rows` does not contain at all.
  #   enrolled_hosts the hostnames, derived exactly the way bypass_hosts is.
  # One row opts in (`jellyfin`, #425) and that field is the rule's WHOLE host set
  # (enroll.tf): a second enrolled name is another row, never an edit here.
  enroll_rows = { for name, row in local.app_rows : name => try(row.enroll, false) }

  enrolled_hosts = toset(flatten([
    for owner, hosts in local.all_route_hosts : hosts
    if lookup(local.enroll_rows, owner, false)
  ]))

  # The gate rule renders ONE expression string out of the set (enroll.tf), and a `toset`
  # has no defined iteration order — the same reason `bypass_host_list` exists above. Sorted
  # here, once, so a run that changes nothing does not rewrite the rule's expression (and
  # dirty the plan) for no change of meaning.
  enrolled_host_list = sort(tolist(local.enrolled_hosts))

  # Exactly the names Access gates — access.tf renders one application per member.
  # Tunnel names only: a Cloudflare-edge name (workers/Pages/R2) has no HTTPRoute in
  # this repo, so it is open by construction. Kept as data so `terraform plan` shows
  # the surface. Route-derived names PLUS the explicit extra_gated_hosts (non-HTTP
  # origins — see above).
  gated_hosts = setunion(
    toset(flatten([
      for owner, hosts in local.all_route_hosts : hosts
      if !contains(["native", "machine"], lookup(local.gate_class, owner, ""))
    ])),
    local.extra_gated_hosts,
  )
}
