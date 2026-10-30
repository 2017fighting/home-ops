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

  # The ONE Cloudflare surface this set feeds is the zone WAF's "do not challenge
  # this class" rule (waf.tf) — since the wildcard Access application was retired
  # (2026-10-30) there is no Access bypass left to feed: Access gates `gated`/`sso`
  # names only, so `native`/`machine` needs no Cloudflare exemption beyond the WAF.
  # WAF wants one expression string, so sort it here once — a toset has no
  # defined iteration order, and an unsorted `join()` would rewrite the expression
  # (and dirty the plan) between runs for no change of meaning.
  bypass_host_list = sort(tolist(local.bypass_hosts))

  # Exactly the names Access gates — access.tf renders one application per member.
  # Tunnel names only: a Cloudflare-edge name (workers/Pages/R2) has no HTTPRoute in
  # this repo, so it is open by construction. Kept as data so `terraform plan` shows
  # the surface.
  gated_hosts = toset(flatten([
    for owner, hosts in local.all_route_hosts : hosts
    if !contains(["native", "machine"], lookup(local.gate_class, owner, ""))
  ]))
}
