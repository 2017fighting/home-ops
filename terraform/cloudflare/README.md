# Cloudflare edge (the public allowlist + the tunnel)

The public edge's declarative half: **five public names (`flux-webhook`, `agent-swarm-webhook`, `immich`, `vaultwarden`, `router-ssh`), one tunnel, one Access application**
(ADR-0051, extended by ADR-0062 and ADR-0063). `apps/` and Flux own everything inside the cluster; this root owns everything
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
| `dns_record.preferred_cdn[0]` | `local.preferred_cdn` (`cdn.<zone>`, present when any row is preferred) | the shared hop every 优选 name CNAMEs at; its own target is `var.preferred_cname` |
| `dns_record.preferred_origin[*]` | `local.preferred_origin_hosts` | `origin-<name>.<zone>`, proxied at the tunnel — the name each custom hostname fetches |
| `custom_hostname.preferred[*]` | `local.preferred_hosts`, `local.preferred_origin_hosts` | the Cloudflare for SaaS hostname that attributes a DNS-only published name to the zone and terminates TLS for it; `custom_origin_server` is the derived origin (ADR-0053) |
| `custom_hostname_fallback_origin.preferred[0]` | `local.preferred_fallback` | the zone-level prerequisite — SaaS will not activate a custom hostname until one is set |
| `dns_record.preferred_fallback[0]` | `local.preferred_fallback` | `fallback.<zone>`, proxied `A 192.0.2.1` — TEST-NET-1 on purpose, because nothing should ever be served from it |
| `dns_record.wildcard[0]` | `manage_wildcard` (default **false**) | the RETIRED `*.<zone>` record, present only during the cutover window |
| `ruleset.zone_custom` | `waf.tf` (adopted; `local.waf_skip_host_list` for the skip) | the zone's own WAF custom ruleset |
| `ruleset.zone_redirect` | `redirect.tf` (adopted, one rule) | `example.com/*` → `www.example.com/*`; not ours in concept, owned here so a dashboard edit shows up in a plan |
| `access_application.ssh[*]` | `local.access_host_list` = `router-ssh` | the one person-shaped door left |
| `access_policy.allow_operator_idps` | `var.access_allowed_idp_ids` | OR across the account's own IdPs (GitHub / Google / One-time PIN) |

Three switches change live traffic: `enable_access` (enforce the one application),
`manage_dns` (own the explicit records), `manage_wildcard` (the cutover window only).

### 优选: a name that resolves through a community edge (ADR-0052, ADR-0053) — **no instance today**

A row with `preferred: true` publishes its names through a community edge list instead of the
anycast address Cloudflare assigns. **No row says it any more**: `ntfy` was the only one and it is
retired (ADR-0074), so every object below derives to nothing and the next apply destroys them. The
code is kept — a DNS-only name is a client-side decision unrelated to push, and the next row that
needs one should add a row rather than rebuild this shape. What it is for is worth remembering
when the next notification path lands: a preferred name exists so a phone that FETCHES from this
cluster gets a reachable edge, and a Slack webhook (ADR-0074) has no such phone — the sender only
has to reach Slack.

The chain, as enforced:

```
<name>.<zone>        CNAME cdn.<zone>                 (DNS-only)   ← one record, two shapes
cdn.<zone>           CNAME $var.preferred_cname       (DNS-only)   ← the one place to switch lists
                     ^ SHARED, and unconditional: `www`, `geodata`, `mihomo`, `assets`, `oci`,
                       `track` and `vps` CNAME at it too, none of them declared here.
custom hostname      <name>.<zone>, origin = origin-<name>.<zone>  ← Cloudflare for SaaS (saas.tf)
origin-<name>.<zone> CNAME <tunnel>.cfargotunnel.com  (proxied)    ← ingress rewrites Host back
<zone> ingress       origin-<name>.<zone> -> envoy, httpHostHeader = <name>.<zone>
fallback.<zone>      A 192.0.2.1                      (proxied)    ← required field, serves nothing
```

Two measured facts decide that shape, and both are counter-intuitive:

- **A DNS-only record alone is refused** (`403`, *"DNS points to prohibited IP"*, error 1000): the
  edge does not attribute a grey hostname to the zone. **A Cloudflare for SaaS custom hostname is
  what fixes it** — and the field that makes the difference is `custom_origin_server`. The same
  shape without it (ADR-0052's shape 2) answered `1000` and could not fetch a tunnel origin at all
  (`530 / 1016`); with it pinned to `origin-ntfy.<zone>` the fetch is an ordinary request to a
  proxied record in this zone.
- **The origin name is not a second door, so it is in the WAF skip set too.** Every request to a
  preferred name is fetched *from* `origin-<name>.<zone>` on behalf of the person who made it, so
  the zone's geo challenge would be answered to their client, which cannot solve one. (Defence,
  not measurement: every foreign vantage available here is on `$my_vps`, which the WAF already
  skips — ADR-0053 fact 5.)

**Declared, and imported once** (`saas.tf`): the custom hostname, the fallback origin and the
fallback record were created in the dashboard while the shape was being tried, then imported
(`terraform import` of the hostname id, the zone id, and `zone/record-id`) — so they are in the
plan now. Three names and one ruleset entry is what a plan shows after a row changes; the
objects themselves are derived from `local.preferred_hosts`.

**A second preferred name** needs nothing but its own row: the cdn hop is shared, the origin name
(`origin-<first-label>.<zone>`), its ingress rule, its record, its custom hostname and its skip
entry all derive from the field. The one thing that does NOT multiply is the fallback origin —
the SaaS zone has exactly one, which is why it is a `count` over "any preferred name at all".

**Before trusting a list**, probe it — a list whose addresses do not serve this zone's names
answers `1000` instead of the app. Pin the resolver: from inside the LAN, a preferred name resolves
through the cluster's CoreDNS to the **Edge VIP** and a plain `curl` measures the LAN edge (which
is what makes its `*.example.com` certificate look like the wrong answer). The recipe, with the name
substituted (`ntfy` below is the last name it ran on):

```bash
curl -s -H 'accept: application/dns-json' \
  'https://1.1.1.1/dns-query?name=<name>.<zone>&type=CNAME'    # CNAME -> cdn.<zone>, then the list
dig +short @1.1.1.1 cdn.<zone>                                 # the addresses the list hands out
curl --doh-url https://1.1.1.1/dns-query -sI https://<name>.<zone>/ | head -1   # 200
echo | openssl s_client -servername <name>.<zone> -connect <one of those addresses>:443 2>/dev/null \
  | openssl x509 -noout -subject                              # CN=<name>.<zone>, not CN=<zone>
curl -s -H "Authorization: Bearer $CLOUDFLARE_API_TOKEN" \
  "https://api.cloudflare.com/client/v4/zones/<zone_id>/custom_hostnames/fallback_origin"  # active
```

**This is also the measured teardown, and it takes TWO applies.** ADR-0074 dropped `preferred: true`
from the one row, and the apply that followed is the rollback below, run for real (2026-12-11): the
custom hostname with its certificate, both `ntfy` records, `cdn.<zone>` and the fallback ORIGIN all
went in the first pass, which then FAILED on `fallback.<zone>` with error **1039** — *"Deletion of
this record is not allowed. This has been configured as a fallback origin server for SSL for
SaaS"* — even though the origin's destruction had already reported complete. A second plan a minute
later was that one record, and it applied. Expect the two passes; 1039 here is the shape, not a
mistake.

**`cdn.<zone>` is not deleted with the last preferred row** (it is `cloudflare_dns_record.cdn_hop`,
unconditional). The first run of this teardown DID delete it, because the record was still
`count = … && length(local.preferred_hosts) > 0` — and seven names this root does not declare went
down with it (`www`, `geodata`, `mihomo`, `assets`, `oci`, `track`, `vps`). If a future change ever
makes that count conditional again, this paragraph is the reason not to.

**Rollback**: drop `preferred: true` from the row and apply — the record returns in place to a
proxied CNAME at the tunnel, and the custom hostname, the fallback origin, the `cdn`/`origin-*`/
`fallback` names and the skip entry all go with it. The one thing left behind is Cloudflare's own
`_cf-custom-hostname.<name>.<zone>` TXT, which is not ours to declare (ADR-0053).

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
`native`/`machine` classes) was the right rule; with an explicit public allowlist it is the narrower and more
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

The token needs five policies, and each one's absence fails differently:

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
- zone-scoped **`SSL and Certificates: Edit`**, which lets plan/apply read and rewrite the
  custom hostnames and the fallback origin in `saas.tf` (ADR-0053). Read alone is not enough, and
  a GET on `/custom_hostnames` succeeding is not evidence that Edit is present.

The two Workers policies ADR-0052 D4 added (`Account → Workers Scripts`, `Zone → Workers Routes`)
are no longer used by this root — the Worker retired with ADR-0053. Leaving them on the token is
harmless but misleading; remove them the next time the token is rotated.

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
hook's delivery log (expect `200`), one push message that arrives WITH its body on the phone
(ntfy's — retired since, ADR-0074), and `ssh router` through the `cloudflared access` ProxyCommand.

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

## Cutover (ADR-0063): the two certificate-gated names

ONE apply, and the ORDERING is a graph edge rather than a runbook step. `cloudflare_dns_record.public`
depends on the certificate ruleset and on the CA's hostname association (`tunnel.tf`), and the
ruleset depends on the client certificates its fingerprint set is read from — so Terraform creates
certificates → association → rule → records, and there is no window in which a new name resolves
with nothing gating it. `public_surface` asserts the edge, so deleting it is a red check rather than
a silent regression.

```bash
mise run tf-cloudflare-apply     # creates: 1 client certificate, 1 association, 1 WAF rule, 2 records
```

**Do NOT reach for `-var='manage_dns=false'` to "publish later"**: `false` empties the `for_each`,
which DESTROYS every public record this root owns — `flux-webhook`, `router-ssh` and the two
certificate-gated names with them. It is a bootstrap switch for a zone whose records live elsewhere, and that is all it is.

Then install the certificate on the device (`client-certs/README.md`) and PROVE the gate refuses a
certificate-less request, from a machine that is neither in the tailnet nor exempted in `$my_vps` (a
probe from an exempted address proves nothing — ADR-0047's lesson):

```bash
curl -sS -o /dev/null -w '%{http_code}\n' https://vaultwarden.example.com/                                     # 403
curl -sS -o /dev/null -w '%{http_code}\n' --cert ~/.config/mtls/iphone-13-mini.crt \
  --key ~/.config/mtls/iphone-13-mini.key https://vaultwarden.example.com/                                     # 200
```

A `200` on the first line is the fail-open failure this design lives with: check
`terraform output mtls_hosts`, and that `block-mtls` is in the ruleset.

**Measured on the first apply (2026-12-08)**, from a host whose resolver answers the CLUSTER's Edge
VIP — which is the trap that makes an unpinned probe lie: `curl https://vaultwarden.<zone>/` returned
`200` from the LAN edge with no certificate at all, because it never reached Cloudflare. Pinned to an
edge address (`--resolve`, or `openssl s_client -connect <edge-ip>:443 -servername <name>`):

| request | result |
| --- | --- |
| `vaultwarden` / `immich`, no certificate | `403` from Cloudflare, `cfOrigin;dur=0` (never reached the origin) |
| `vaultwarden` / `immich`, with `client-certs/iphone-13-mini` | `200` from the app |
| `flux-webhook` (not gated) | handshake with NO "Acceptable client certificate CA names" |

The 403 is Cloudflare's WAF block, not a refused handshake: the client-certificate REQUEST is
visible on the gated names (`Acceptable client certificate CA names`) and both hosts complete the
handshake either way.

### Rollback

- **One name back behind the tailnet**: drop `mtls: true` from its row and apply — the rule stops
  gating it while the record stays, which is "public with only the app's own login". Almost never
  what you want; drop `public: true` as well to unpublish it entirely.
- **The gate off, the names still published**: delete the CSR(s) and apply. The fingerprint set
  empties and the guard collapses to `not cert_verified`, which refuses everyone (fail-closed by
  construction). Removing the hostname ASSOCIATION is what would make the names answer again — and
  that is an API/dashboard edit, because the provider reports the object as undestroyable from
  Terraform (`mtls.tf`). Nobody should reach that state by accident.
- **A lost device**: two halves, and neither alone is a revocation — revoke the certificate in the
  dashboard (the API is the only place that revokes, and every active certificate holds one of the
  zone's 100 quota slots) AND delete its CSR so the pin drops it at the next apply.

## Verifying

```bash
# hand-run plan requires TF_VAR_zone_name, TF_VAR_access_allowed_idp_ids, and CLOUDFLARE_API_TOKEN from SOPS (`mise run tf-cloudflare-apply` injects them)
PATH="$PWD/scripts/bin:$PATH" terraform -chdir=terraform/cloudflare plan   # the only WAF record
PATH="$PWD/scripts/bin:$PATH" terraform -chdir=terraform/cloudflare output public_hosts                  # the allowlist as enforced
PATH="$PWD/scripts/bin:$PATH" terraform -chdir=terraform/cloudflare output waf_skip_hosts                # the skip as enforced
PATH="$PWD/scripts/bin:$PATH" terraform -chdir=terraform/cloudflare output mtls_hosts                    # the certificate gate as enforced
```

From outside the LAN, an unpublished name (`https://jellyfin.<zone>/`) must be NXDOMAIN while a
published one must reach the origin (or a WAF block/challenge for a scanner-shaped request) —
never Cloudflare's `1033`. `docs/edge-debugging.md` is the per-PoP probe.
