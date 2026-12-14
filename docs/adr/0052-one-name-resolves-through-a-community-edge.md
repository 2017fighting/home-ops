# One published name resolves through a community edge list, and a Worker is what serves it

Status: **Superseded by ADR-0053 (D2–D4), the same day.** Shape 2 below does work; what it was
missing is one field — `custom_origin_server` — and ADR-0053 declares it. D1 is **not** superseded:
`preferred:` is still the row field and every preferred name still resolves through the one
`cdn.<zone>` hop. The four measurements and the derived origin name are kept verbatim: they are
why ADR-0053 pins an origin instead of trusting the fallback, and shape 2 is the one it repairs.

Originally: Accepted (2026-12-03), after four shapes were built and measured — three of them did not
work, and the failures are the useful part of this record. Amends ADR-0051 D3: the DNS projection
of the public allowlist is no longer one shape for every name. Keeps ADR-0051 D1/D2 (three names,
one tunnel, one Access application) and adds nothing to the WAF.

## The problem

ADR-0051 D3 made DNS the enforcement: a published name is a **proxied** CNAME at
`<tunnel-id>.cfargotunnel.com`, so the answer a client gets is Cloudflare's, and Cloudflare picks
the edge that client lands on. That is exactly right about *which names exist* and says nothing
about *which edge*. For a client in mainland China those differ: the anycast address a proxied
record hands out is often not the fastest Cloudflare edge reachable from there, which is why the
community maintains lists of faster ones (`saas.sin.fan`, `cf.090227.xyz`, `cloudflare.182682.xyz`)
— the 优选 ("preferred IP") practice.

A name is only 优选-able when the record's answer is the client's to use: a proxied record is
answered by Cloudflare's proxy, a DNS-only one is passed through verbatim. Of the three published
names only `ntfy` has a client that can be in China with no tailnet in the path (ADR-0042, class
`native`); `flux-webhook`'s caller is GitHub and `router-ssh` is break-glass.

## What was measured (2026-12-03)

Four shapes, in the order they were tried. Each one's failure is a fact about Cloudflare, not about
this repo.

1. **DNS-only record, nothing else.** `403`, page title *"DNS points to prohibited IP"* —
   Cloudflare **error 1000**. The edge does not attribute a grey hostname to the zone, so no zone
   feature — including the origin — gets a say.
2. **Plus a Cloudflare for SaaS custom hostname** (the practice guides' shape: fallback origin at
   the tunnel, custom hostname for the published name, grey record at the edge list). This is where
   the guides stop being reproducible on one domain:
   - `status: active` immediately, but `ssl.status` sat at `pending_validation`: the CA is
     `ssl_com`, whose HTTP DCV does not complete for this shape, so the `_acme-challenge` TXT
     values from `ssl.validation_records` had to be placed by hand; and
   - with the certificate active it still answered **1000** — the zone's own record wins for a
     hostname inside the SaaS zone — and the custom hostname's origin fetch could not reach the
     tunnel at all: **`530 / 1016 origin DNS error`**, because a Tunnel-backed fallback origin
     resolves to Cloudflare's own anycast addresses (a loop). Cloudflare's documented escape is
     *Workers as your fallback origin*; the next shape showed the SaaS half of that is unnecessary.
3. **DNS-only record + a Worker route on the same hostname, no SaaS at all.** Served: a probe route
   on `cdn.<zone>` (grey, `saas.sin.fan`) answered `200` with the app's own body, where the same
   hostname without the route answered 1000. **This is the mechanism**: the route makes the
   hostname zone traffic, so the Worker runs before origin resolution and there is no origin fetch
   to fail.
4. **The same, on `ntfy.<zone>` itself.** `200` from a Japanese and a US vantage, before and after
   the whole SaaS layer was deleted. No rename: `Host` stays `ntfy.<zone>`.

Two side facts worth keeping: the Cloudflare-for-SaaS route needs `Zone → SSL and Certificates:
Edit` on the token, and `ownership_verification` is a create-time attribute the API nulls once a
hostname activates (so it cannot back a Terraform-managed TXT record). Neither matters for the
shape adopted here — they are recorded because a future attempt at the two-domain variant will hit
both.

## The decision

> **D2–D4 are superseded by ADR-0053**, which serves the preferred name with a Cloudflare for SaaS
> custom hostname instead of a Worker. **D1 below is still the decision**, and D3's derived origin
> name survives word for word — it is what the custom hostname's `custom_origin_server` now names.
> Everything here is kept as the record of what was tried, and of what failed trying it.

**D1 — `preferred: true` is a ROW FIELD, and it is the whole switch.** Bare `true`, legal only with
`public: true` (a preferred name is still published; an unpublished row has no record to change).
It carries no DNS name: every preferred row resolves through the same `cdn.<zone>` hop, and the
edge list behind that hop is `var.preferred_cname` — one string changes it for every name.

**D2 — The resolution is a two-hop DNS-only chain, and the rule is a Worker route.**
`<name>.<zone>` CNAME → `cdn.<zone>` CNAME → `var.preferred_cname`, both DNS-only; the record is
still ONE `cloudflare_dns_record` per name with two attribute shapes, so flipping the field is an
in-place update and never a delete/create on the same name (which the API refuses). The serving
half is Cloudflare's *Workers as your fallback origin* idea without the SaaS half: a zone Worker
route for the hostname, and `terraform/cloudflare/worker.js` fetches the tunnel for it.

**D3 — The Worker fetches a DERIVED origin name, and the tunnel rewrites `Host` back.**
`origin-<first-label>.<zone>` (proxied, at the tunnel) has its own ingress rule with
`http_host_header = <the public name>`. Two reasons, both structural: the Worker cannot fetch the
hostname it is serving (the route would match again), and the tunnel ingress matches on `Host`, so
without the rewrite a second HTTPRoute would be needed on the derived name. With it, the existing
HTTPRoute serves the traffic unchanged — no second route, no rename, and therefore no `base-url`
change on ntfy's iOS clients (ADR-0042: the poll topic is `sha256(base-url + "/" + topic)`).

**D4 — The Worker is DECLARED, like everything else it depends on.**
`worker.tf` owns `cloudflare_workers_script.preferred` (`content = file("worker.js")`) and one
`cloudflare_workers_route` per preferred name, with `script = cloudflare_workers_script…
preferred[0].id`. This started out of band — the root's token had no Workers scope, and a plan that
could not read the script would have failed for the whole root — and came in the moment
`Account → Workers Scripts: Edit` and `Zone → Workers Routes: Edit` were added to that token
(`terraform import` for both ids, then an in-place update that re-uploaded the same bytes). One
script serves every preferred name: it derives `origin-<first-label>.<zone>` from the request, the
same key the ingress rules use.

## Consequences

- **The request path grows by one hop**: client → the preferred Cloudflare edge (route) → Worker →
  tunnel → Envoy → the app. Three Cloudflare-side hops after the client, which is the price of
  choosing the edge yourself; the Worker's free plan (100,000 requests/day) is far above an ntfy
  poll.
- **`origin-<name>.<zone>` is a real published name.** It is proxied, it answers the same app, and
  it carries the same gate as the name it mirrors (for `ntfy`: its own `deny-all` ACL plus the
  zone WAF's skip). It exists so the Worker has something to fetch; nothing advertises it.
- **The edge list is a third party's DNS**, so it can change under the deployment. `var.preferred_cname`
  is the single place to switch it, and the README records the probe to run first: a list that
  resolves into a range which does not serve this hostname answers 1000 instead of the app.
- **Nothing else moves**: the tunnel ingress gains one rule per preferred name, the DNS records
  gain two shapes, and the WAF skip set, the Access application and the other two public names are
  untouched. `terraform plan` on the edge root is a no-op after the apply (`Plan: 0 to add, 0 to
  change`), which is the check that this is declared and not a leftover.
- **The rollback is the field**: drop `preferred: true` from the row and apply — the record returns
  in place to a proxied CNAME at the tunnel, and the `cdn`/`origin-*` names disappear with it
  (`count`/`for_each` over empty sets), and so do the Worker route and the script itself — every
  half of this shape is declared.

## Considered options

- **The SaaS shape the practice guides show** (custom hostname + fallback origin). Built, measured,
  refused on facts 2: 1000 for a same-zone hostname, and 1016 because a tunnel is not a fetchable
  origin. It also needs DCV records placed by hand here (`ssl_com`), and the token scopes.
- **A second domain as the SaaS provider** (the conventional two-domain shape). Viable and not
  refuted — but it needs a domain the operator does not have, and the Worker route makes it
  unnecessary for one name.
- **A VPS reverse-proxying the tunnel** as the origin. Refused: ADR-0051 retired exactly that
  chain, and the Worker does the same job with no server in the path.
- **Proxy the record and accept Cloudflare's edge.** The status quo; this ADR exists because
  Cloudflare's choice is not always the fast one from China.
