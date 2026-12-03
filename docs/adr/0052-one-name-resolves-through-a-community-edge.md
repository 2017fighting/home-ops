# One published name resolves through a community edge list; a SaaS custom hostname keeps it answering

Status: Accepted (2026-12-03). **Amends** ADR-0051 D3: the DNS projection of the public
allowlist is no longer one shape for every name — it is still ONE set, split by subtraction.
Keeps ADR-0051 D1/D2 intact (three names, the same tunnel, one Access application) and adds
nothing to the WAF: the skip rule's expression grows by zero hostnames. ADR-0042 is the
constraint that chose the shape (D4), not something amended here.

## The problem

ADR-0051 D3 made DNS the enforcement: a published name is a **proxied** CNAME at
`<tunnel-id>.cfargotunnel.com`, so the answer a client gets is Cloudflare's, and Cloudflare
picks the edge that client lands on. That statement is exactly right about *which names exist*
and it says nothing about *which edge*. For a client in mainland China those differ: the
anycast address a proxied record hands out is frequently not the fastest Cloudflare edge
reachable from there, which is why the community maintains lists of faster ones
(`cloudflare.182682.xyz`, `saas.sin.fan`, `cf.090227.xyz`) — the 优选 ("preferred IP") practice
this ADR takes up.

A resolution is only 优选-able when the record's answer is the client's to use: a proxied record
is answered by Cloudflare's proxy, a DNS-only (grey) one is passed through verbatim. Turning the
proxy off is therefore the whole mechanism — and it is also what breaks the name, because a
grey record's traffic is no longer "proxied traffic" for this zone.

Of the three published names only one has a client that can be in China with no tailnet in the
path: `ntfy` (ADR-0042, class `native`). `flux-webhook`'s caller is GitHub, which a
China-optimised edge is the wrong direction for, and `router-ssh` is the break-glass path — a
rescue route that depends on a third party's DNS is not a rescue route. So the surface to change
is one name, and the decision is how to keep that one name answering.

## The facts that decide the shape

1. **The record is the switch, and no IP enters this repo.** 优选 is a grey CNAME at a third
   party's *name*; the IPs behind it are that party's business and change without us. So there is
   nothing to scan, refresh or schedule here — and nothing to hand-maintain either: the target is
   one string on one registration row (D1).

2. **A grey record loses the zone, and a custom hostname is what puts it back.** Cloudflare,
   *Certificate and hostname priority*: "If a hostname resource record is not proxied
   (gray-clouded) for a zone on Cloudflare, that zone's settings are not applied …". The same
   page ranks exact-hostname matches **new custom hostname → legacy custom hostname → the
   logical DNS zone's own record**, so a Cloudflare for SaaS custom hostname outranks the zone's
   grey record for the same name. That is the rule layer the practice depends on: the request
   lands on the preferred edge and is still answered *from this zone* — its WAF, its settings,
   its tunnel.

3. **The rule can name the SAME hostname.** Cloudflare for Platforms, *Custom hostnames*: "We
   support adding hostnames that are a subdomain of your zone (for example,
   `sub.serviceprovider.com`) … to your SaaS zone"; the only refusal is a custom hostname equal
   to the zone NAME. So a single domain is enough — no second domain, no registrar detour — and
   the name does not move, which is what keeps ADR-0042 intact (the iOS poll topic is
   `sha256(base-url + "/" + topic)`; a rename re-subscribes every topic on the phone, and
   `ntfy`'s `base-url` is that app's Default Server).

4. **`Host` stays the custom hostname, so nothing downstream changes.** Cloudflare forwards the
   custom hostname to the origin so the origin knows which customer it serves. The tunnel
   ingress rule and the `HTTPRoute` that already match `ntfy.<zone>` therefore serve this
   traffic unchanged — no second ingress rule, no second route, no Envoy change. (The corollary
   is the practice guide's Tunnel caveat: a deployment that had *not* published the name in the
   ingress would fall into the `http_status:404` catch-all.)

5. **Free plan, at no new ceiling.** Cloudflare for SaaS is available on every plan with 100
   custom hostnames included ($0.10/hostname/month beyond) — a quota three names cannot reach.
   ADR-0051 fact 5's WAF ceiling is untouched: the skip rule is matched by hostname and the
   hostname set does not change.

6. **The measurement is missing, and one of the intended clients does not take this path.**
   Nothing in this repo measures the edge a mainland client gets today. And the phone does not
   always resolve publicly: its roaming mihomo profile carries
   `at('home.suffix', domainSuffix('example.com','tailscale'))`
   (`docs/research/egress-split/03-rules-and-ports.md` §4), and LAN clients get Cluster DNS's
   internal answer (ADR-0005). So the preferred path is taken only by a client resolving
   publicly with no tailnet — the ntfy app with the proxy off, `curl`, a future consumer. This
   ADR records that so the win is not over-claimed later.

## The decision

**D1 — `preferred: <dns-name>` is a ROW FIELD, optional, and only on a public row.**
Its value is the CNAME target — a bare DNS name (`cloudflare.182682.xyz`), not a URL and not
`true`: the target is the decision, so the row carries it. It is legal only together with
`public: true`, which `conjunction_problems` checks (`scripts/checks/registration.py`): an
unpublished name has no record for the target to answer to, so the row would state something no
derivation reads. `edition`-style booleans are the reason this one is a string — `public`'s
reader supplies the only value it can have, this one cannot.

**D2 — One record, two attribute values — never a second record.**
`local.preferred_hosts` (hostname → target) is what the rows say; `dns_record.public` keeps ONE
`cloudflare_dns_record` per name in `public_host_list` and switches two attributes from it:
`content = lookup(local.preferred_hosts, each.key, "<tunnel>.cfargotunnel.com")` and
`proxied = !contains(local.preferred_host_list, each.key)`. A second record for the same name is
refused by more than taste: DNS allows one CNAME per name, so the API would reject the create
while the old record still exists — and a delete-then-create would leave the name unresolvable for
the length of an apply, the failure ADR-0051's cutover exists to avoid. In place, flipping a row's
field is one update of one id. The ingress and the WAF skip still read `public_*` /
`waf_skip_host_list` unchanged, and `public_surface` in `scripts/checks/gate.py` keeps its four
claims (no wildcard, both projections derived, the row field builds the set, no stray literal) —
the target lives in a row, which is also why the literal sweep would refuse it in `tunnel.tf`.

**D3 — The rule layer is a Cloudflare for SaaS custom hostname per preferred name.**
`terraform/cloudflare/saas.tf`: one `cloudflare_custom_hostname` per name (TXT DCV, because HTTP
validation would ask the name to serve a token while the name is exactly what is being
re-pointed), its ownership TXT record created from the resource's own `ownership_verification`
(no dashboard step, which is what makes this declarative at all), and ONE zone-level
`cloudflare_custom_hostname_fallback_origin` pointing at `saas-origin.<zone>`. That origin is a
proxied record at the tunnel (`dns_record.saas_origin`) and **no ingress rule matches it**, so it
answers the tunnel's `404` catch-all: it exists for Cloudflare's fetcher, not for a person.
`custom_origin_server` was refused — it would need a per-row origin name to stay in step, and on
the Free plan it drags in SNI rewriting, which is Enterprise. The fallback origin also joins the
zone WAF's skip set (`local.extra_waf_skip_hosts`) while any row is preferred, for the reason
`geodata.<zone>` is there: Cloudflare fetches a custom hostname from that name with its OWN
`Host`, so the skip rule's hostname test cannot match the name being fetched for, and a Managed
Challenge delivered to a machine is an outage rather than a gate.

**D4 — Same name, not a second one, and that is ADR-0042's doing.**
A second name (`ntfy-s.<zone>`) would have left today's record untouched — the safer rollout —
but the only client that resolves this name publicly is configured with the URL that IS the
`base-url`, and changing it re-subscribes every iOS topic. So the preferred name keeps its old
name, and the risk is retired by the cutover order instead (D5).

**D5 — The cutover is two applies, and the first one is the one with no traffic in it.**
Order and commands are `terraform/cloudflare/README.md` ("优选 cutover"): (1) apply the SaaS
resources and the origin record only (`-target`), while every public record is still proxied —
this creates the custom hostname and lets it reach `active`, with the name still served by the
proxy; (2) apply everything, which flips the record IN PLACE (D2 — nothing is destroyed, so the
apply gate does not refuse this one). The reverse order leaves the name unanswered for as long as
issuance and validation take.

## Consequences

- **Two new failure modes, both on a name that used to be "tunnel or nothing".** If the community
  target stops resolving (or stops being Cloudflare-fronted), the name NXDOMAINs or answers an
  error; if the custom hostname is blocked or deleted, the preferred edge answers direct-IP
  access instead of the tunnel's `404`. `terraform/cloudflare/README.md` records the two probes
  (`dig +short ntfy.<zone>`, and the hostname's `status`) so a reader can tell which one it is.
- **A third party is now in the resolution path** of a published name. The practice guide's own
  warnings apply: preferred-IP domains change their IP sets without notice, and some
  "bring your own IP" ranges redirect to their owner's site. The mitigation is the cheap one —
  the target is one string on one row, so switching providers (or replacing it with grey A
  records this repo computes) is a one-line diff plus an apply.
- **`saas-origin.<zone>` exists and serves nothing.** It resolves (proxied, at the tunnel) and
  matches no ingress rule, so it answers `404`. That is the smallest honest shape for a fetcher's
  landing pad; it is not a published app and no row claims it.
- **The rollback is the field, not a revert.** Drop `preferred:` from the row and apply: the
  record returns to a proxied CNAME at the tunnel IN PLACE (same id, D2), and the SaaS resources
  disappear with the empty set (`for_each` over `{}`). That apply DESTROYS a
  `cloudflare_custom_hostname`, so the apply gate refuses it and it needs a hand-run — the same
  exception every retirement in this root already takes.
- **Universal SSL already covers the name**, so the record flip has no certificate gap; the
  custom hostname's own certificate is not load-bearing for this zone.
- **What does not change, stated so nobody looks for it**: the tunnel ingress, the HTTPRoutes, the
  Envoy edge, the WAF skip set, the Access application, `ntfy`'s `base-url` and every subscribed
  topic.

## Considered options

- **A second name (`ntfy-s.<zone>`) resolving through the preferred edge.** Rejected on D4: it
  is the safer rollout, but the client that benefits is the one whose configured URL cannot
  change without re-subscribing every iOS topic (ADR-0042).
- **Grey A records this repo computes** (scan Cloudflare ranges, publish the best set). Rejected
  for now, not in principle: it removes the third party but buys a scheduler, a range list and a
  freshness question for one name — the CNAME is one row field, and the swap to A records is the
  same diff this ADR's "changing providers" mitigation already describes.
- **A Worker route instead of SaaS.** The practice guide offers it, and it needs no custom
  hostname — but it puts a Worker in the request path (a second hop to the same tunnel), inherits
  the Workers free-plan request budget, and adds a second place where this zone's edge is
  described. The custom hostname keeps one origin (the tunnel) and one rule (this zone's).
- **A separate domain for the preferred edge** (the two-domain shape the practice guides usually
  show). Rejected on fact 3: a subdomain of the zone is a legal custom hostname, so the second
  domain buys nothing and costs a registrar, a second zone and a second set of credentials.
- **Do nothing.** The honest baseline this ADR does not claim to have beaten: no measurement
  exists, and the client most likely to benefit is often on the tailnet (fact 6). Chosen
  against because the change is cheap, reversible by one row field, and the preferred path is
  taken precisely when the tailnet is not — which is the case the public names exist for.
