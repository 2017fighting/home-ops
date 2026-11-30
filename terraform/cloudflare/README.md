# Cloudflare edge (Access + tunnel)

The public edge's declarative half (ADR-0020): the **Edge Gate** — Cloudflare Access
federated to Authelia over OIDC — plus the tunnel's ingress. `apps/` and Flux own
everything inside the cluster; this root owns everything Cloudflare-facing, in its
own state (`terraform/cloudflare/terraform.tfstate`, same R2 bucket as `terraform/`).

It is deliberately **outside Flux**: a Cloudflare dashboard edit is invisible until
someone runs `terraform plan`. That is the price of having the edge declarative at
all — and why nothing here is hand-copied: the applications are DERIVED from
the App Registry rows (`edge:` / CONTEXT.md "Gate Class") and the HTTPRoutes those
apps own — one application per `gated`/`sso` route hostname, nothing for anything
else — so the rows stay the single input.

Nothing else reads this root, on purpose, except two readers, and neither one executes
Terraform — a `plan` needs the token above, a state lock and a network, and the failure
they exist for has to be caught on a laptop:

- `scripts/lint.py` check 18 (#333) reads `locals.tf`/`variables.tf`. It reconstructs both
  derived sets from the rows and the routes and compares them to what this root would
  enforce — so a Gate Class that classifies nothing (the probed `edge: machin` on the
  pivot's `flux-webhook` row), or a name typed straight into
  `gated_hosts`/`bypass_host_list`, fails the gate instead of reaching the next apply. The
  two `extra_*` sets are read as INPUTS: a name added there with no route is legitimate, a
  name there that contradicts a row is not.
- `scripts/tests/test_gateclass.py` reads `enroll.tf` **as text**, for the half check 18
  deliberately leaves alone (`enroll.tf`'s file header): the redirect rule's host set must
  be the one `local.enrolled_host_list` renders.

## What is created

| object | derived from | why |
|---|---|---|
| `access_identity_provider.authelia` | — | the only IdP: lldap is the only account store |
| `access_policy.allow_lldap` | — | "any identity Authelia accepted", not an email list |
| `access_application.gated[*]` | `gated`/`sso` rows' HTTPRoute hostnames | one app per tunnel name; Cloudflare-edge names (workers/R2/apex) are open by construction |
| `tunnel_cloudflared.edge` + `_config` | — | remotely managed ingress, one wildcard rule |
| `dns_record.wildcard` | `manage_dns` | the `*.<zone>` CNAME → the tunnel |
| `ruleset.zone_custom` | `waf.tf` (adopted; `local.bypass_host_list` for the skip) | the zone's own WAF custom ruleset — the five-rule ceiling `enroll.tf` exists to stay under |
| `ruleset.zone_redirect` | rows saying `enroll: true` (`local.enrolled_host_list`) | the **Enroll Gate** (`enroll.tf`): `302` to `enroll.<zone>` for an egress the Exemption List has not admitted — no WAF slot |

Two staged switches exist because both change live traffic: `enable_access` starts
**enforcing** the gate, `manage_dns` **moves traffic** onto the new tunnel.

### The one non-route ingress rule

`router-ssh.<zone>` → `ssh://192.168.9.1:22` (the router's dropbear) is the only
rule not derived from an HTTPRoute: the router is not an app — no registry row,
no route — so the rule in `tunnel.tf` is its whole declaration, and its Access
gate + WAF skip come from the explicit `extra_gated_hosts` / `extra_bypass_hosts`
sets in `locals.tf`. It is the first name that is gated **and** WAF-exempt at
once: the client is `cloudflared access ssh` (ProxyCommand stanza, chezmoi
`~/.ssh/config`) — no browser, so it must skip the geo challenge, yet it still
logs in through the Edge Gate before dropbear (key-only) sees anything. The LAN
keeps its own paths untouched: `ssh root@192.168.9.1`, the `router` alias, and
the frp :2022 path until the VPS teardown.

On the client side this name is a **rescue path**: it resolves to a Cloudflare
edge IP, not to `192.168.9.1`, so the roaming mihomo profile must not hand it to
the `example.com → tailscale` suffix rule (that rule is the thing it exists to
survive). It is exempt on both the routing and the DNS side — the「排障通道域名」
ruleset plus its own「排障出口」select group, default `DIRECT` — see
`mihomo-headless-worker` `docs/adr/0002` (2026-11-05 update). Nothing here has to
change when that exemption does; this paragraph exists so a reader of the tunnel
does not go looking for a route that is deliberately absent.

> The unwind trap: `enable_access=false` is a documented legal apply — it deletes
> the Access applications but leaves the WAF skip derived. For every HTTP name
> that merely removes the SSO gate; for `router-ssh` it would leave a WAF-exempt,
> ungated, public name whose only gate is dropbear — which is why password auth
> on the router is OFF (key-only, console as the fallback).

## The zone's own WAF (`waf.tf`)

There is a third gate, older than this root: the zone's custom-ruleset challenges
**everything outside China/HK/Japan** (`managed_challenge`), plus skips the operator's
own hosts from an IP list (`$my_vps`). Both rules were dashboard-written and are now
adopted here — `ruleset.zone_custom` is the whole `default` ruleset, so **a plan diff
is the only record of a WAF edit**, exactly like the rest of this root.

Two `block` rules sit ABOVE those three (2026-11-27), and the position is the decision:
a `skip` with `ruleset = "current"` ends the phase, so anything placed below the
native/machine skip never runs for those ten hosts — the ones the scans hit. They
answer three days of the access-log stream (ADR-0041): 7,486 requests from UCloud HK
AS135377, 441 `/.env`-family probes from two cloud IPs, and 931 distributed CN
requests, not one of which the geo challenge could stop, because every source was
inside its CN/HK/JP exemption. `block-probe-paths` renders from a short `probe_paths`
list (paths no app here serves, so a match is never a real client); `block-hostile-asn`
names the abusing ASN. Both fail open — a stale blocklist keeps its noise — which is
why a block list may be written down where the hostname skip may not.

The zone is on the **Free** plan, so this now sits at both ceilings: 5 custom rules
(all five used) and 1 rate-limiting rule (unused). The rate-limit route is not the
obvious upgrade it looks like: Free's window and block are both 10 s, the skip rule
currently exempts the native/machine hosts from the `http_ratelimit` phase (so it
would not reach jellyfin/ntfy without narrowing that `phases` list), and a 10 s wall
is a speed bump against a scanner that comes straight back. Reaching for it means
reopening all three of those, not adding a rule.

The `/hook/<token>` and `/<device-key>` credentials still reach the log store as
`path`; masking them is the aggregator's job
(`infrastructure/vector/configmap-aggregator.yaml`), not a WAF rule's.

Why it belongs here at all: that challenge is a browser-shaped answer, and three of
the four Gate Classes are not a browser. A terminal Managed Challenge cannot be
solved by GitHub's webhook POST, a Jellyfin TV app or the Bitwarden phone app, so for
those clients the geo challenge is not a gate — it is an outage. It read as one: on
2026-10-30 every GitHub delivery answered `403` with `Cf-Mitigated: challenge`, and
only `CN`/`HK`/`JP` and the `$my_vps` list were reaching the origin at all.

The fix is rule 1 of `ruleset.zone_custom`: `skip` for `http.host in {<native/machine
hosts>}`, derived from the App Registry's native/machine rows
(`local.bypass_host_list`, sorted so the expression is stable) — the set's only
Cloudflare surface since the Access bypass applications were retired with the
wildcard gate (2026-10-30). Adding a `machine` app is still ONE edit — the row —
and the class never sees the challenge (Access does not gate it at all).
Keying it on `http.host` and not on GitHub's published IP ranges is deliberate: those
ranges move, and a stale CIDR list fails silently in the direction nobody tests.

The list is not only route-derived: `extra_bypass_hosts` (locals.tf) carries names no
derivation can reach. `router-ssh` was the first (a non-HTTP origin). `geodata.<zone>`
is the second, and a different kind again (2026-11-18): it is an **R2 custom domain**,
not a tunnel origin, serving the two `geosite.dat`/`geoip.dat` files that the router's
`honk` and the phone's `mihomo` download. Both are headless — a terminal Managed
Challenge is an outage, not a gate — and the phone may be behind a US/JP exit while
roaming, so no IP- or country-shaped exemption reaches it either. Its token is the URL.
Leaving the challenge on is what `rules-dat`'s CI verify step caught the first time:
objects perfectly uploaded, every non-CN client answered `403 cf-mitigated: challenge`.

`$my_vps` stays dashboard-managed (it is the operator's own VPS set, not an app
property); the expression references the list by name, so a rename there makes the
next apply fail loudly rather than quietly drop the exemption.

## The enroll gate (`enroll.tf`)

`jellyfin` is `edge: native` — the class ADR-0020 accepted as *knowingly* exposed, because
its clients are TVs and phones that cannot answer a browser gate. The gate closes that name
at the edge for every egress the **Exemption List** has not admitted, and it closes it with
a LINK rather than a wall: an un-enrolled request is `302`'d to `enroll.<zone>`, a browser
behind the same NAT logs in there once, and the address is written into the list's enrolled
partition with a 7-day expiry (ADR-0047; CONTEXT.md "Egress Enrollment").

One rule, two halves — and they are different kinds on purpose:

```
http.host in {<hostnames of the rows saying `enroll: true`>}   DERIVED (local.enrolled_host_list)
and not ip.src in $my_vps                                      the operator's escape hatch
  -> 302 https://enroll.<zone>/?next=<http.host>
```

`?next=` is the bare host and nothing else: the page's own contract is `<name>.<zone>` and it
appends the `/` itself (ADR-0047 D7), so a path in the value is a shape it would have to
refuse. Why this is a **Single Redirect** and not a sixth WAF rule — the plan ceilings, the
phases that cannot redirect, and the ordering against the WAF — is ADR-0047, facts 1-2 and
D1; the `not ip.src in $my_vps` half is D8's whole argument for shipping without a feature
flag.

An empty host set renders `rules = []` (the rule is absent, not always-false) — which is
also the rollback state, below.

### Go-live order (the rule is LAST)

ADR-0047's migration order, as the steps a human runs. The order is the safety property: the
redirect is stateless, so the moment it lands every un-enrolled egress (the operator's
except on `$my_vps`) that reaches `jellyfin` is sent to a page — and a page that is not
converged yet turns that `302` into a dead end.

1. **Fill the page's configuration.** `sops edit apps/enroll/enroll-secret.sops.yaml`:
   `CF_API_TOKEN`, `CF_ACCOUNT_ID`, `CF_LIST_ID` — all three, one edit. Commit, push.
2. **Let Flux converge the page** (`flux get kustomizations -A | grep enroll`, then
   `kubectl -n enroll rollout status deploy/enroll`). The pod refuses to start while one of
   the three is missing and names it in the log — that is the check, not a curl.
3. **Open `https://enroll.<zone>/` from a phone on the LAN that is NOT your usual browser**
   (a device whose egress is not on `$my_vps`): you should get the Access/Authelia login and
   then the page answering `200`. A `500` here means the ids are placeholders — stop and go
   back to step 1.
4. **Only now apply the rule:** `mise run tf-cloudflare-apply` (with the two pre-apply
   confirmations below already answered).
5. **Confirm a TV client works:** after enrolling from the phone's browser, open Jellyfin on
   the TV (or `curl -sI https://jellyfin.<zone>` from the same egress) and expect the app, not
   a `302`.

**No `logging` on a rule in this phase.** The API rejects the toggle outside the firewall
phases ("it can only be used with the skip action", measured 2026-11-29 — the provider's dry
run during `plan` is where it surfaces, so it looks like a plan failure, not a rule error).
`waf.tf`'s rules carry `logging`; this file's rules cannot.

**ALARM: `mise run enroll-canary`.** The redirect phase carries one rule that measures the
missing capability with no blast radius: `list-probe.<zone>` plus `not ip.src in $my_vps`.
From an egress that IS on the list, `302` means this PoP does not resolve the list and
`404` means it does. Run it before any attempt to turn the gate back on.

**PAUSED (2026-11-29, the same day it first applied).** `ip.src in $my_vps` is accepted in a
redirect filter but not evaluated on every PoP yet — SEA gates an address the list
exempts, LHR does not, so an already-enrolled client loops. Every row's `enroll: true` is
commented out and `rules = []`; ADR-0047's second amendment carries the PoP check that
must pass before any of them is uncommented.

The failure mode this avoids, in one sentence: applying the rule before the page answers
redirects every un-enrolled egress — the operator's own included, if `$my_vps` were empty —
into a `500`, with no way to reach the page that would fix it until the pod converges.

### Two things to confirm BEFORE the first apply

Neither is visible from this repository, and both change what the apply does:

1. **Does the zone already hold Single Redirects written in the dashboard?** **Answered
   2026-11-29: yes, the entry point exists** — `http_request_dynamic_redirect`,
   ruleset `4ae168895cb8412180320924a31d1e47`, name `default` (visible from
   `GET /zones/<zone_id>/rulesets`, which the token *can* read). So the first run
   **adopts** it; it does not create one:

   ```bash
   # Two things a hand-run needs that the gate supplies for you (measured 2026-11-29):
   #   * BOTH values from `secrets.sops.yaml` — without the OIDC one the import dies on
   #     "No value for required variable: authelia_oidc_client_secret";
   #   * provider v5 wants the discriminator segment `zones/<zone_id>/<ruleset_id>`; the bare
   #     form v4 accepted fails with "invalid discriminator segment".
   # The env-var prefix keeps both credentials inside this one process (ADR-0011).
   # run from the REPO ROOT (the paths below are relative to it, like the rest of this file)
   CLOUDFLARE_API_TOKEN=$(sops -d --extract '["CLOUDFLARE_API_TOKEN"]' terraform/cloudflare/secrets.sops.yaml) \
   TF_VAR_authelia_oidc_client_secret=$(sops -d --extract '["TF_VAR_authelia_oidc_client_secret"]' terraform/cloudflare/secrets.sops.yaml) \
   PATH="$PWD/scripts/bin:$PATH" terraform -chdir=terraform/cloudflare import \
     cloudflare_ruleset.zone_redirect zones/5f26a0199769b30d91ada57d28a3e89e/4ae168895cb8412180320924a31d1e47
   ```

   Same shape as `waf.tf`'s two dashboard rules, and the same caveat: adopting a ruleset
   makes this root the owner of **all** its rules, so look at dashboard → Rules →
   Redirect Rules first and express anything hand-made there in `enroll.tf` before the
   import — otherwise the first apply is a deletion nobody asked for. The phase's own
   `entrypoint` endpoint cannot answer that question yet (see the fourth policy below);
   the dashboard can.

2. **Does a redirect filter accept a list reference** (`ip.src in $my_vps`) in this
   account? Using IP/ASN lists in response-side and other CDN rule filters is a very
   recent capability (Cloudflare changelog, 2026-11-27), and this is the first rule here to
   rely on it. `terraform plan` cannot answer it — the expression is validated by the API,
   on apply. If it is rejected, the rule still works and simply loses the operator
   exemption, so the first apply redirects the operator too and the only way back is an SSH
   session to a VPS on that same list (ADR-0047's pre-apply note). Verify it on a scratch
   zone, or be at the keyboard with that SSH path open.

### Rollback: one line

Delete `enroll: true` from a row in `clusters/home/app-registry.yaml` (2026-11-29: `jellyfin`,
`immich`, `magpie`, `ntfy`, `vaultwarden`; `authelia` is never one of them — gating the IdP
closes the enrollment page's own login) and re-run
`mise run tf-cloudflare-apply`: the host set goes empty, `length(local.enrolled_hosts) == 0`
renders `rules = []`, and the name is edge-open again — no revert commit, no flag, and no
dashboard edit.

## Credentials

The token needs three policies: account-scoped `Access: *` / `Cloudflare Tunnel: Edit`,
a zone-scoped `DNS Write` whose resource includes the zone
(`com.cloudflare.api.account.zone.<zone_id> = "*"` — an account-only scope cannot
read DNS records, and it fails as a bare `Authentication error` that looks like a
bad token), **and** a zone-scoped `Zone WAF: Edit` on the same zone, which is what
lets plan/apply read and rewrite `ruleset.zone_custom` (WAF read alone is not
enough; `Edit` implies it). Missing the WAF policy fails the same opaque way as a
missing DNS one.

A **fourth** policy is needed for the enroll gate, and it is the one that fails most
opaquely (measured 2026-11-29): zone-scoped **`Zone → Single redirect: Edit`**. Without
it, `zones/<zone>/rulesets` and the `http_request_firewall_custom` entry point answer
`200` while `.../phases/http_request_dynamic_redirect/entrypoint` answers
`"request is not authorized"` — a message that reads like a bad token and is really a
missing *phase* permission (the docs tracked the same confusion: cloudflare-docs
#22808). `terraform import` and the apply both fail on it, so add it before the import.

Both secrets live in `secrets.sops.yaml` **beside this root**, not in the shell:

```bash
sops edit terraform/cloudflare/secrets.sops.yaml
#  CLOUDFLARE_API_TOKEN               account token described above
#  TF_VAR_authelia_oidc_client_secret plaintext half of the `cloudflare-access` client
#                                     (its pbkdf2 hash lives in apps/authelia/configmap.yaml)
```

`mise run tf-cloudflare-apply` decrypts them into the terraform process only. That is
deliberate: `~/.config/zsh/env.d/cloudflare.zsh` already exports a `cfut_` user token
for wrangler under the same name, so a shell-sourced value would make terraform
authenticate as the wrong identity — and the resulting failure names no cause.

Rotating the edge token: refresh it in the dashboard (same two policies, zone
included), `sops edit` the new value in, and the next `tf-cloudflare-apply` picks it
up. Rotating the OIDC secret needs both halves: update the hash in
`apps/authelia/configmap.yaml`, push, then the `TF_VAR_` value here.

## Cutover (once), in this order

The order is load-bearing: a connector serves exactly one tunnel, so the public edge
is down between step 3 and step 5. Budget a minute, do it at the keyboard.

```bash
cd terraform/cloudflare && terraform init

# 0. Free the name. The existing tunnel is locally managed; `config_src` is
#    RequiresReplace, so this root creates a NEW tunnel rather than editing it.
curl -X PATCH -H "Authorization: Bearer $CLOUDFLARE_API_TOKEN" -H 'Content-Type: application/json' \
  "https://api.cloudflare.com/client/v4/accounts/$ACCOUNT/cfd_tunnel/$OLD_TUNNEL" \
  -d '{"name":"homelab-edge-retired"}'

# 1. Tunnel + ingress + IdP + policies. No Access app yet, no DNS change: traffic
#    still flows through the OLD tunnel, which still has healthy connectors.
terraform apply            # defaults: enable_access=false, manage_dns=false

# 2. Give the connector the new token (Flux commit — see the runbook below).
#    -> from here the old tunnel has no connectors; the edge is briefly down.

# 3. Gate + flip. The IdP must be tested FIRST (log in to a bypassed name such as
#    jellyfin in an incognito window; if the Authelia round-trip is wrong, every
#    gated name becomes unreachable and only `terraform apply -destroy` helps).
terraform apply -var='manage_dns=true' \
  -var='enable_access=true'
#    first run of manage_dns only: adopt the existing record instead of colliding
#    terraform import -var='manage_dns=true' \
#      'cloudflare_dns_record.wildcard[0]' '<zone_id>/7f9904984ea18316960c7161dc1bdd22'

# 4. Delete the retired tunnel. Deliberately NOT `frps.<zone>` / `flux-webhook.<zone>`:
#    the VPS teardown (frps + Caddy) is still pending, so those two records go with
#    it, in one deliberate pass — deleting them before the box is gone would only
#    turn a working-by-accident path into a broken one with no upside.
#    `flux-webhook.<zone>`'s old A record to vps-hk is GONE (verified 2026-10-30: the
#    zone holds only the wildcard CNAME, so the name resolves through the tunnel). The
#    webhook's outage that day was the zone WAF, not DNS — see `waf.tf`.
```

## The connector commit (step 2)

`apps/cloudflared` stops mounting a config file and a credentials JSON; it carries a
token instead:

```bash
terraform -chdir=terraform/cloudflare output -raw tunnel_token | \
  sops --encrypt --input-type yaml /dev/stdin > apps/cloudflared/tunnel-token.sops.yaml
```

…with `stringData.TUNNEL_TOKEN: <token>` as the payload, the HelmRelease reading it
via `secretKeyRef`, `args: [tunnel, --no-autoupdate, run]`, and
`cloudflared-credentials.sops.yaml` + `configmap.yaml` deleted. The remote config
already carries the origin (`https://envoy-edge.envoy-gateway-system.svc.cluster.local`,
`originServerName: edge.<zone>`, http2) — the service NAME is pinned in
`infrastructure/edge/envoyproxy.yaml`, ADR-0030 D6.

## Verifying

```bash
terraform output gated_hosts    # tunnel names Access gates — everything an lldap account may reach
terraform output bypass_hosts   # native/machine names + router-ssh — the WAF skip set; no Access gate on the native/machine half

# from OUTSIDE the LAN (inside, Cluster DNS answers and every check passes anyway):
curl -sI https://jellyfin.<zone> | head -1        # 302 to enroll.<zone>/?next=… (the Enroll Gate)
                                                 # for an egress the Exemption List has not
                                                 # admitted; 200 once enrolled. `native`, so no
                                                 # Access app either way.
curl -sI https://lanraragi.<zone> | head -1       # 302 to Cloudflare, then Authelia
curl -sI https://router-ssh.<zone> | head -1      # 302 to Cloudflare — the gated SSH origin answers HTTP with the Access login, never dropbear
ssh router-ssh                                    # end-to-end: ProxyCommand → browser Authelia (24h session) → dropbear (key-only)
curl -sI https://flux-webhook.<zone> | head -1    # reaches the receiver, not vps-hk
curl -sI https://<worker>.<zone> | head -1        # 200 — edge-surface name, open by construction
```

And the one check the LAN cannot do, because Cloudflare is only in the path outside
it: **a country that is not `CN`/`HK`/`JP`**. The geo challenge and its exemption are
invisible from inside the zone's own geography, which is how the webhook stayed broken
with every local probe passing:

```bash
# any non-CN/HK/JP vantage: expect the origin's answer (302/404) or the Enroll Gate's 302 to
# enroll.<zone>, never 403
curl -sI https://jellyfin.<zone> | head -1
curl -sS -o /dev/null -D - -X POST -H 'User-Agent: GitHub-Hookshot/x' \
  https://flux-webhook.<zone>/hook/<token> | grep -iE '^(HTTP|cf-mitigated)'

# and the real thing: GitHub's own delivery log, plus a redelivery of an old one
gh api repos/<owner>/<repo>/hooks --jq '.[].last_response'
gh api -X POST repos/<owner>/<repo>/hooks/<hook_id>/deliveries/<delivery_id>/attempts
```

`Cf-Mitigated: challenge` in that output means the zone's WAF answered, not the
cluster — the receiver itself answers `404` for a wrong token and `200` for a good
one.
