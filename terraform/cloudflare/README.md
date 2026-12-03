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

Since ADR-0052 that set has **two resolution shapes**, and one name uses the second: a row that
says `preferred: <dns-name>` gets a **DNS-only** CNAME at that community edge list instead of a
proxied one at the tunnel, so the client's resolver picks the Cloudflare edge — and a Cloudflare
for SaaS custom hostname (`saas.tf`) is what keeps the name answering from this zone. It is still
one set and one record per name (`dns_record.public` switches `content` and `proxied` for a
preferred name — never a second record, which DNS and the API would both refuse), and the ingress,
the WAF skip and the Access surface are untouched by it. Today: `ntfy` only, because
`flux-webhook`'s caller is GitHub and `router-ssh` is break-glass — see the ADR for both.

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
| `dns_record.public[*]` | `local.public_host_list`, plus `local.preferred_hosts`/`preferred_host_list` for the shape | one CNAME per public name: **proxied** at the tunnel, or **DNS-only** at the row's `preferred:` target (ADR-0052 — same record, `content` and `proxied` switched). **No wildcard**: a name absent from the set does not resolve |
| `dns_record.saas_origin[0]` | `local.saas_fallback_origin` (present when any row is preferred) | the proxied record the SaaS fallback origin fetches from; **no ingress rule matches it**, so it answers the `404` catch-all |
| `custom_hostname_fallback_origin.preferred[0]` | `saas.tf`, `local.saas_fallback_origin` | zone-level knob: where Cloudflare fetches a custom hostname from |
| `custom_hostname.preferred[*]` | `local.preferred_hosts` (`saas.tf`) | the RULE layer that keeps a DNS-only name answering from this zone (TXT DCV) |
| `dns_record.custom_hostname_verification[*]` | the custom hostname's `ownership_verification` | the ownership TXT Cloudflare asks for, created from the resource so activation needs no dashboard step |
| `dns_record.wildcard[0]` | `manage_wildcard` (default **false**) | the RETIRED `*.<zone>` record, present only during the cutover window |
| `ruleset.zone_custom` | `waf.tf` (adopted; `local.waf_skip_host_list` for the skip) | the zone's own WAF custom ruleset |
| `ruleset.zone_redirect` | `redirect.tf` (adopted, one rule) | `example.com/*` → `www.example.com/*`; not ours in concept, owned here so a dashboard edit shows up in a plan |
| `access_application.ssh[*]` | `local.access_host_list` = `router-ssh` | the one person-shaped door left |
| `access_policy.allow_operator_idps` | `var.access_allowed_idp_ids` | OR across the account's own IdPs (GitHub / Google / One-time PIN) |

Three switches change live traffic: `enable_access` (enforce the one application),
`manage_dns` (own the explicit records), `manage_wildcard` (the cutover window only).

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
the phone's `mihomo` download. `saas-origin.<zone>` (ADR-0052) joins it whenever a row is
`preferred:` — Cloudflare fetches the custom hostname FROM that name with its own `Host`, so a
hostname-matched skip would otherwise challenge a machine's fetch and serve the challenge page in
place of the app. Both are headless — a terminal Managed Challenge is an outage,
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
  tracked the same confusion: cloudflare-docs #22808);
- zone-scoped **`SSL and Certificates: Edit`**, added by ADR-0052: `/zones/<zone>/custom_hostnames`
  and its `fallback_origin` accept `SSL and Certificates Read`/`Write` and nothing else, and
  Cloudflare's own permission catalog names the write scope exactly that. Without it the plan
  fails as `FORBIDDEN` on the custom-hostname read (an authenticating token, a missing
  permission — the shape that reads like a bad credential), and the four policies above do not
  imply it.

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

## 优选: the one name that resolves through a community edge (ADR-0052)

A row with `preferred: <dns-name>` publishes its names through a community Cloudflare edge list
instead of the anycast address Cloudflare assigns. Two objects make that work, and they are the
whole change:

- **the record stops being proxied** (`dns_record.preferred`) — a DNS-only answer is handed to
the client's resolver, which is the point; and
- **a SaaS custom hostname takes over the rule layer** (`saas.tf`) — Cloudflare's
  *Certificate and hostname priority* is the reason both are needed: a grey record's zone
  settings are not applied, and an EXACT custom hostname outranks the zone's own record, so the
  request that lands on the preferred edge is still answered from this zone.

The name itself does not move: `Host` stays the custom hostname, so the tunnel ingress rule and
the `HTTPRoute` that already match it serve the traffic unchanged — no second name, no second
route, and no `base-url` change on `ntfy`'s iOS clients (ADR-0042).

### 优选 cutover, in this order

Two applies again, and this time the first one carries no traffic change: the custom hostname
must be `active` before the record stops being proxied, or the name is unanswered for as long as
TXT validation takes. `-target` is the tool here — there is no flag to add, because unlike the
wildcard cutover the end state is the default.

```bash
cd terraform/cloudflare
# hand-run credentials, one `--extract` per key. NOT the `dotenv | sed 's/^/export /'` form used
# for a bare plan above: `TF_VAR_access_allowed_idp_ids` is a JSON ARRAY, so `export X=["a","b"]`
# is parsed by the shell as `X=[a,b]` and bash refuses the `export` — measured 2026-12-03, and
# the failure is quiet enough to leave the list empty (the Access precondition then refuses the
# plan, which is at least loud, but for the wrong reason).
export CLOUDFLARE_API_TOKEN="$(sops -d --extract '["CLOUDFLARE_API_TOKEN"]' secrets.sops.yaml)"
export TF_VAR_access_allowed_idp_ids="$(sops -d --extract '["TF_VAR_access_allowed_idp_ids"]' secrets.sops.yaml)"

# 1. the rule layer + its origin, while every public record is still proxied
PATH="$PWD/../../scripts/bin:$PATH" terraform apply -input=false \
  -target=cloudflare_dns_record.saas_origin \
  -target=cloudflare_custom_hostname_fallback_origin.preferred \
  -target=cloudflare_custom_hostname.preferred \
  -target=cloudflare_dns_record.custom_hostname_verification

# 2. wait for state=active on every preferred hostname
for h in $(PATH="$PWD/../../scripts/bin:$PATH" terraform output -json preferred_hosts | jq -r 'keys[]'); do
  curl -s -H "Authorization: Bearer $CLOUDFLARE_API_TOKEN" \
    "https://api.cloudflare.com/client/v4/zones/5f26a0199769b30d91ada57d28a3e89e/custom_hostnames?hostname=$h" \
    | jq -r --arg h "$h" '.result[0] | "\($h) \(.status)"'
done

# 3. the record flip — the only step a client can notice, and an IN-PLACE update (ADR-0052 D2)
PATH="$PWD/../../scripts/bin:$PATH" terraform plan -input=false -out=tfplan
PATH="$PWD/../../scripts/bin:$PATH" terraform apply -input=false tfplan && rm -f tfplan
```

`mise run tf-cloudflare-apply` cannot run step 1 (it takes no `-target`), so the hand-run above is
the sanctioned path — the same exception the ADR-0051 cutover already documents. Step 3 needs no
hand-run for the gate's sake: nothing is destroyed, because the preferred name keeps ITS record
and only changes two attributes.

### Verifying it, and telling the failure modes apart

```bash
dig +short ntfy.example.com                        # the edge list's IPs, not the tunnel's 104.x/2606:4700…
dig CNAME ntfy.example.com +short                  # the 优选 domain's chain, unhidden
curl -sI https://ntfy.example.com/v1/health        # 200 — served by the custom hostname, through this zone
```

- `NXDOMAIN` / a name that does not resolve at all → the third party's DNS is the problem
  (target gone, or no longer Cloudflare-fronted). Nothing here changed.
- resolves, but Cloudflare answers **direct-IP access / a 1xxx page** instead of the app → the
  custom hostname is not `active` (blocked, pending, deleted). The zone's own record no longer
  serves it, because the record is DNS-only.
- resolves and answers the tunnel's `404` → the request reached the connector with a `Host` no
  ingress rule matches; that is what `saas-origin.<zone>` (proxied, no rule) does on purpose.

One probe is not on this list and matters for expectations, not for correctness: if the client
resolves `*.example.com` through the tailnet (the phone's roaming profile carries
`domainSuffix('example.com','tailscale')`) or sits on the LAN (Cluster DNS answers the internal
VIP, ADR-0005), it never reaches a Cloudflare edge at all — the preferred path is only used by a
client resolving publicly with no tailnet in the way.

### Rollback

- **One name back on the proxy**: drop `preferred:` from its row and apply. The record returns to
  a proxied CNAME at the tunnel IN PLACE, and the SaaS objects disappear with the empty set. That
  apply destroys a `cloudflare_custom_hostname`, so the gate refuses it — hand-run it.
- **The rule layer alone is NOT a rollback**: destroying `custom_hostname.preferred` while the
  record stays DNS-only leaves a name that answers direct-IP access. Flip the record back in the
  same apply — which is what dropping the field does.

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
terraform -chdir=terraform/cloudflare output preferred_hosts               # the 优选 names as enforced (ADR-0052)
terraform -chdir=terraform/cloudflare output waf_skip_hosts                # the skip as enforced
```

From outside the LAN, `https://immich.<zone>/` must be NXDOMAIN and `https://ntfy.<zone>/`
must reach the origin (or a WAF block/challenge for a scanner-shaped request) — never
Cloudflare's `1033`. `docs/edge-debugging.md` is the per-PoP probe.
