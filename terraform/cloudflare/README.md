# Cloudflare edge (the public allowlist + the tunnel)

The public edge's declarative half: **three names, one tunnel, one Access application**
(ADR-0051). `apps/` and Flux own everything inside the cluster; this root owns everything
Cloudflare-facing that the repo has a say over, in its own state
(`terraform/cloudflare/terraform.tfstate`, same R2 bucket as `terraform/`).

It is deliberately **outside Flux**: a Cloudflare dashboard edit is invisible until someone
runs `terraform plan`. That is the price of having the edge declarative at all — and why
nothing here is hand-copied: the ingress, the DNS records and the zone WAF's skip rule are
three projections of ONE set, derived from the rows that say `public: true`
(`local.public_hosts`) plus the one rowless origin (`local.extra_public_hosts`, `router-ssh`),
with the route hostnames read from the HTTPRoutes those rows own.

**What this root used to be, so a reader does not go looking**: 16 Cloudflare Access
applications (one per `gated`/`sso` route hostname, federated to Authelia over OIDC), a
`*.<zone>` wildcard record, and the Egress Gate's redirect rule. All of it retired with the
publication of the whole zone (ADR-0051). `scripts/cfmodel.py` and lint check 18 — the model
that distrusted that derivation — retired with them; what replaced it is `public_surface` in
`scripts/checks/gate.py`, which asserts the four facts whose decay would be silent: no
wildcard hostname, both projections present, no stray hostname literal, `enroll.tf` absent.

## What is created

| object | derived from | why |
|---|---|---|
| `tunnel_cloudflared.edge` + `_config` | `local.public_http_host_list` + `local.extra_public_hosts` | remotely managed ingress: one rule per public HTTP name, one SSH origin, a `404` catch-all |
| `dns_record.public[*]` | `local.public_host_list` + `local.preferred_hosts` for the shape | one CNAME per public name: **proxied** at the tunnel, or **DNS-only** at `cdn.<zone>` for a `preferred:` row (ADR-0052 — same record, `content`/`proxied` switched). **No wildcard**: a name absent from the set does not resolve |
| `dns_record.preferred_cdn[0]` | `local.preferred_cdn` (`cdn.<zone>`, present when any row is preferred) | the shared hop every 優選 name CNAMEs at; its own target is `var.preferred_cname` |
| `dns_record.preferred_origin[*]` | `local.preferred_origin_hosts` | `origin-<name>.<zone>`, proxied at the tunnel — what `worker.js` fetches |
| `worker.js` + its zone route | **out of band** (ADR-0052 D4) | the Worker that serves a DNS-only name at all, and fetches the ingress name above |
| `dns_record.wildcard[0]` | `manage_wildcard` (default **false**) | the RETIRED `*.<zone>` record, present only during the cutover window |
| `ruleset.zone_custom` | `waf.tf` (adopted; `local.waf_skip_host_list` for the skip) | the zone's own WAF custom ruleset |
| `ruleset.zone_redirect` | `redirect.tf` (adopted, one rule) | `example.com/*` → `www.example.com/*`; not ours in concept, owned here so a dashboard edit shows up in a plan |
| `access_application.ssh[*]` | `local.access_host_list` = `router-ssh` | the one person-shaped door left |
| `access_policy.allow_operator_idps` | `var.access_allowed_idp_ids` | OR across the account's own IdPs (GitHub / Google / One-time PIN) |

Three switches change live traffic: `enable_access` (enforce the one application),
`manage_dns` (own the explicit records), `manage_wildcard` (the cutover window only).

### 優選: the one name that resolves through a community edge (ADR-0052)

A row with `preferred: true` publishes its names through a community edge list instead of the
anycast address Cloudflare assigns. The chain, as enforced:

```
ntfy.<zone>          CNAME cdn.<zone>                 (DNS-only)   ← one record, two shapes
cdn.<zone>           CNAME $var.preferred_cname       (DNS-only)   ← the one place to switch lists
Worker route         ntfy.<zone>/*  -> worker.js  ->  fetch origin-ntfy.<zone>
origin-ntfy.<zone>   CNAME <tunnel>.cfargotunnel.com  (proxied)    ← ingress rewrites Host back
<zone> ingress       origin-ntfy.<zone> -> envoy, httpHostHeader = ntfy.<zone>
```

Two measured facts decide that shape, and both are counter-intuitive:

- **A DNS-only record alone is refused** (`403`, *"DNS points to prohibited IP"*, error 1000): the
  edge does not attribute a grey hostname to the zone. **A Worker route is what fixes it** — the
  hostname becomes zone traffic and the Worker runs before origin resolution.
- **No Cloudflare-for-SaaS layer is needed, and it does not work here.** The custom-hostname route
  answered 1000 for the same shape (the zone's record wins inside its own SaaS zone) and could not
  fetch a Tunnel-backed fallback origin at all (`530 / 1016`). ADR-0052 has the four shapes and
  their measurements.

**The Worker is deployed out of band** — the root's token has no Workers scope, and a plan that
could not read the script would fail for the whole root. `worker.js` beside this file is the source
of truth; deploy it with the account's user token (`cfut_…`, the one `wrangler` uses):

```bash
ACCOUNT=5f53ad3c8be24cd8ab64dc0fea85c9bc
# PUT the script (classic syntax; the API rejects a module body as application/javascript)
curl -X PUT -H "Authorization: Bearer $CLOUDFLARE_API_TOKEN" \
  -H 'content-type: application/javascript' --data-binary @worker.js \
  "https://api.cloudflare.com/client/v4/accounts/$ACCOUNT/workers/scripts/ntfy-preferred"
# the route is per preferred name, and it is what makes the grey record work at all
curl -X POST -H "Authorization: Bearer $CLOUDFLARE_API_TOKEN" -H 'content-type: application/json' \
  "https://api.cloudflare.com/client/v4/zones/<zone_id>/workers/routes" \
  -d '{"pattern":"ntfy.example.com/*","script":"ntfy-preferred"}'
```

Adding the two scopes (`Account → Workers Scripts: Edit`, `Zone → Workers Routes: Edit`) to the
root's token would let `cloudflare_workers_script` take this over; until then the deploy is a
documented manual step and everything around it is declared.

**A second preferred name** needs nothing but its own row: the cdn hop is shared, the origin name
(`origin-<first-label>.<zone>`), its ingress rule and its record all derive from the field — plus
one Worker route for it, which is the manual half above.

**Before trusting a list**, probe it — a name that resolves into a range which does not serve this
hostname answers `1000` instead of the app:

```bash
dig +short cdn.<zone>                       # the chain you expect
curl -sI --resolve ntfy.<zone>:443:<ip> https://ntfy.<zone>/v1/health   # 200, not a 1xxx page
```

**Rollback**: drop `preferred: true` from the row and apply — the record returns in place to a
proxied CNAME at the tunnel and the `cdn`/`origin-*` names go with it. Delete the Worker route if
you want the manual half gone too.

### Why there is no 優選 (preferred-IP) here — ADR-0052

A community edge list (优选) would need a name whose record is **DNS-only** so the client's
resolver, not Cloudflare, picks the edge, with a Cloudflare for SaaS custom hostname keeping the
name served from this zone. That was built, applied and measured in 2026-12-03, and it does not
work **on one domain**: a custom hostname that is a subdomain of the zone providing it is not
served from a DNS-only record — the edge answers `403`, page title *"DNS points to prohibited
IP"* (error 1000) — reproduced on a fresh name with `ssl.status: active`, so it is the same-zone
precedence, not a stale object. Two more facts from the attempt, worth keeping: `ssl_com`'s
certificate needs the `_acme-challenge` TXT values placed by hand (HTTP DCV does not complete for
it), and `ownership_verification` is nulled by the API once a hostname activates (so it cannot
back a Terraform-managed TXT record). Re-opening it needs a second domain outside this account —
`docs/adr/0052-preferred-ip-is-refused.md` has the measurements and the reasoning.

### The one non-route public name

`router-ssh.<zone>` → `ssh://192.168.9.1:22` (the router's dropbear) is the only public name
not derived from an HTTPRoute: the router is not an app — no registry row, no route — so the
literal in `tunnel.tf` is its declaration, and `locals.tf`'s `extra_public_hosts` is what puts
it in DNS, in the WAF skip and in front of the Access application.

It is the **break-glass path**: a tailnet-only design has no other way in when the tailnet
itself is what broke. The client is `cloudflared access ssh` (ProxyCommand stanza, chezmoi
`~/.ssh/config`) — no browser, so it must skip the geo challenge, yet it still signs in
through Access (see below) before dropbear (key-only) sees anything. On the client side it is
a rescue path in the routing sense too: it resolves to a Cloudflare edge IP, not to
`192.168.9.1`, so the roaming mihomo profile must not hand it to the
`example.com → tailscale` suffix rule (that rule is the thing it exists to survive) — see
`mihomo-headless-worker` `docs/adr/0002` (2026-11-05 update). Nothing here changes when that
exemption does; this paragraph exists so a reader of the tunnel does not go looking for a
route that is deliberately absent.

> The unwind trap: `enable_access=false` is a legal apply — it deletes the one application
> and leaves the WAF skip derived, i.e. a WAF-exempt, ungated, public SSH name whose only gate
> is dropbear. That is why password auth on the router is OFF (key-only, console as the fallback).

### The Access application (why it is not Authelia any more)

Access authenticates the browser against the IdP configured here, and the OIDC token exchange
is made **from Cloudflare's servers** to the IdP's `token_url`. An Authelia-backed IdP
therefore requires `authelia.<zone>` to be reachable from the internet — and after ADR-0051 it
is tailnet-only. So this root federates to the account's own IdPs and creates none of them:
`var.access_allowed_idp_ids` is the list of UUIDs (`Settings → Authentication` in the Zero
Trust dashboard, or `GET /accounts/<id>/access/identity_providers` with this root's token).
An EMPTY list fails the plan (a precondition) rather than creating a door nobody can open.

`auto_redirect_to_identity` is deliberately OFF: it only accepts exactly one IdP, and this
application offers several so that one dead provider does not close the break-glass path.

## The zone's own WAF (`waf.tf`)

There is a third gate, older than this root: the zone's custom-ruleset challenges
**everything outside China/HK/Japan** (`managed_challenge`), plus skips the operator's own
hosts from an IP list (`$my_vps`). Both rules were dashboard-written and are now adopted here
— `ruleset.zone_custom` is the whole `default` ruleset, so **a plan diff is the only record of
a WAF edit**, exactly like the rest of this root.

Two `block` rules sit ABOVE those three (2026-11-27), and the position is the decision: a
`skip` with `ruleset = "current"` ends the phase, so anything placed below the public-name
skip never runs for those names — the ones the scans hit. They answer three days of the
access-log stream (ADR-0041): 7,486 requests from UCloud HK AS135377, 441 `/.env`-family
probes from two cloud IPs, and 931 distributed CN requests, not one of which the geo challenge
could stop, because every source was inside its CN/HK/JP exemption. `block-probe-paths` renders
from a short `probe_paths` list (paths no app here serves, so a match is never a real client);
`block-hostile-asn` names the abusing ASN. Both fail open — a stale blocklist keeps its noise —
which is why a block list may be written down where a hostname skip may not.

The zone is on the **Free** plan, so this sits at both ceilings: 5 custom rules (all five
used) and 1 rate-limiting rule (unused). Do not plan a sixth.

**The skip set is `public: true`, not the Gate Classes** (ADR-0051 amended this in
`waf.tf`). While the whole zone was published, "this client cannot answer a browser gate" (the
`native`/`machine` classes) was the right rule; with three names it is the narrower and more
direct statement. `geodata.<zone>` stays on top of the list and is not a tunnel name: it is an
**R2 custom domain** serving the `geosite.dat`/`geoip.dat` files that the router's `honk` and
the phone's `mihomo` download. Both are headless — a terminal Managed Challenge is an outage,
not a gate — and the phone may be behind a US/JP exit while roaming, so no IP- or
country-shaped exemption reaches it either. Its token is the URL. Leaving the challenge on is
what `rules-dat`'s CI verify step caught the first time: objects perfectly uploaded, every
non-CN client answered `403 cf-mitigated: challenge`.

`$my_vps` stays dashboard-managed (it is the operator's own VPS set, not an app property); the
expression references the list by name, so a rename there makes the next apply fail loudly
rather than quietly drop the exemption.

## Credentials

The token needs four policies, and each one's absence fails differently:

- account-scoped **`Access: *`** and **`Cloudflare Tunnel: Edit`**;
- zone-scoped **`DNS Write`** whose resource includes the zone
  (`com.cloudflare.api.account.zone.<zone_id> = "*"` — an account-only scope cannot read DNS
  records, and it fails as a bare `Authentication error` that looks like a bad token);
- zone-scoped **`Zone WAF: Edit`**, which lets plan/apply read and rewrite
  `ruleset.zone_custom` (WAF read alone is not enough; `Edit` implies it);
- zone-scoped **`Zone → Single redirect: Edit`**, needed by `redirect.tf`'s phase and the one
  that fails most opaquely (measured 2026-11-29): without it, `zones/<zone>/rulesets` and the
  `http_request_firewall_custom` entry point answer `200` while
  `.../phases/http_request_dynamic_redirect/entrypoint` answers `"request is not authorized"`
  — a message that reads like a bad token and is really a missing *phase* permission (the docs
  tracked the same confusion: cloudflare-docs #22808).

The token lives in `secrets.sops.yaml` **beside this root**, not in the shell:

```bash
sops edit terraform/cloudflare/secrets.sops.yaml
#  CLOUDFLARE_API_TOKEN   the account token described above
```

`mise run tf-cloudflare-apply` decrypts it into the terraform process only. That is
deliberate: `~/.config/zsh/env.d/cloudflare.zsh` already exports a `cfut_` user token for
wrangler under the same name, so a shell-sourced value would make terraform authenticate as the
wrong identity — and the resulting failure names no cause.

Rotating it: refresh it in the dashboard (same policies, zone included), `sops edit` the new
value in, and the next `tf-cloudflare-apply` picks it up. (ADR-0051 removed the second secret
this root used to need: `TF_VAR_authelia_oidc_client_secret` was the plaintext half of
Authelia's `cloudflare-access` client, and Access no longer federates to Authelia.)

## Cutover (ADR-0051), in this order

Two applies, and the order is load-bearing: the explicit records must exist BEFORE the
wildcard disappears, or the three names are unresolvable for as long as the apply takes.

```bash
cd terraform/cloudflare && PATH="$PWD/../../scripts/bin:$PATH" terraform init
```

**0. The IdP list comes from the root's own secrets file**, not the shell (`tfgate` requires
and exports it; today `onetimepin`, `GitHub`, `Google` — never the `Authelia` oidc IdP, see
`access.tf`). For a hand-run plan, read it out of the same file:

```bash
export TF_VAR_access_allowed_idp_ids="$(sops -d --extract '["TF_VAR_access_allowed_idp_ids"]' secrets.sops.yaml)"
```

**1. First apply — records in, wildcard still alive.**

> **`mise run tf-cloudflare-apply` REFUSES this plan, on purpose and correctly.** The gate
> stops at `plan_has_non_exempt_delete(...)` when a plan destroys a type it is not configured
> to expect, and this one destroys 19 objects (17 Access applications, the Authelia IdP, the
> `allow-lldap` policy) — retiring them IS the change. The gate's own message says what to do
> instead: *"plan destroys or replaces something; inspect it, then apply by hand if intended"*.
> Do that, and do not add these types to `exempt_types`: a permanent exemption would let a
> later plan delete an Access application or a DNS record with no gate at all, and this is a
> one-time retirement rather than a standing class of change.

```bash
export TF_VAR_access_allowed_idp_ids="$(sops -d --extract '["TF_VAR_access_allowed_idp_ids"]' secrets.sops.yaml)"
PATH="$PWD/../../scripts/bin:$PATH" terraform plan -input=false -out=tfplan -var='manage_wildcard=true'
PATH="$PWD/../../scripts/bin:$PATH" terraform apply -input=false tfplan && rm -f tfplan
```

This creates the three explicit CNAMEs, narrows the tunnel ingress to the three names, creates
the `router-ssh` Access application + policy, updates both rulesets, and **keeps** the wildcard
record. A specific record wins over a wildcard, so nothing breaks while both exist. The 16 old
Access applications and the Authelia IdP are destroyed by this same apply — nothing reaches
them any more.

**2. Verify, from a vantage that is NOT the tailnet** (the tailnet sees everything either way):

```bash
for n in flux-webhook ntfy router-ssh; do dig +short $n.example.com; done   # three answers
dig +short immich.example.com                                              # the wildcard, still
```

Then the three consumers, because each fails differently: a GitHub **redelivery** from the
hook's delivery log (expect `200`), one ntfy message that arrives WITH its body on the phone,
and `ssh router` through the `cloudflared access` ProxyCommand.

**3. Second apply — the wildcard goes.** Same shape (this plan only deletes the record, but
`cloudflare_dns_record` is not exempt either, so the gate would stop here too):

```bash
PATH="$PWD/../../scripts/bin:$PATH" terraform plan -input=false -out=tfplan
PATH="$PWD/../../scripts/bin:$PATH" terraform apply -input=false tfplan && rm -f tfplan
```

Now `immich.example.com` answers NXDOMAIN, which is the decision. If anything still depended on
a public name, this is the step that says so — and the rollback is one row edit (below) plus the
cutover again, not `manage_wildcard=true` (which would re-publish all 25 names).

### Rollback

- **One name back on the internet**: add `public: true` to its row and re-apply. The ingress,
  its DNS record and its WAF skip all follow from the field.
- **The old world back**: `-var='manage_wildcard=true'` re-creates the wildcard (and the tunnel's
  ingress has to regain its `*.<zone>` rule — `tunnel.tf` would need the rule back, which is a
  code change, deliberately, rather than a flag).
- **`router-ssh` off the internet**: `-var='enable_access=false'` deletes the Access
  application — do NOT stop there (the unwind trap above); also drop `router-ssh` from
  `extra_public_hosts`.

## Verifying

```bash
PATH="$PWD/scripts/bin:$PATH" terraform -chdir=terraform/cloudflare plan   # the only WAF record
terraform -chdir=terraform/cloudflare output public_hosts                  # the allowlist as enforced
terraform -chdir=terraform/cloudflare output waf_skip_hosts                # the skip as enforced
```

From outside the LAN, `https://immich.<zone>/` must be NXDOMAIN and `https://ntfy.<zone>/`
must reach the origin (or a WAF block/challenge for a scanner-shaped request) — never
Cloudflare's `1033`. `docs/edge-debugging.md` is the per-PoP probe.
