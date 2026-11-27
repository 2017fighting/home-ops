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

Nothing else reads this root, on purpose, except one thing: `scripts/lint.py`
check 18 (#333). It **reads** `locals.tf`/`variables.tf` — it never executes
Terraform, because a `plan` needs the token above, a state lock and a network,
and the failure it exists for has to be caught in a pre-push hook on a laptop. It
reconstructs both derived sets from the rows and the routes and compares them to
what this root would enforce — so a Gate Class that classifies nothing (the
probed `edge: machin` on the pivot's `flux-webhook` row), or a name typed straight
into `gated_hosts`/`bypass_host_list`, fails the gate instead of reaching the next
apply. The two `extra_*` sets are read as INPUTS: a name added there with no route
is legitimate, a name there that contradicts a row is not.

## What is created

| object | derived from | why |
|---|---|---|
| `access_identity_provider.authelia` | — | the only IdP: lldap is the only account store |
| `access_policy.allow_lldap` | — | "any identity Authelia accepted", not an email list |
| `access_application.gated[*]` | `gated`/`sso` rows' HTTPRoute hostnames | one app per tunnel name; Cloudflare-edge names (workers/R2/apex) are open by construction |
| `tunnel_cloudflared.edge` + `_config` | — | remotely managed ingress, one wildcard rule |
| `dns_record.wildcard` | `manage_dns` | the `*.<zone>` CNAME → the tunnel |
| `ruleset.zone_custom` | `edge: native` / `edge: machine` rows + two adopted dashboard rules | the zone's WAF: it is the gate BEFORE both gates — see below |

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

## Credentials

The token needs three policies: account-scoped `Access: *` / `Cloudflare Tunnel: Edit`,
a zone-scoped `DNS Write` whose resource includes the zone
(`com.cloudflare.api.account.zone.<zone_id> = "*"` — an account-only scope cannot
read DNS records, and it fails as a bare `Authentication error` that looks like a
bad token), **and** a zone-scoped `Zone WAF: Edit` on the same zone, which is what
lets plan/apply read and rewrite `ruleset.zone_custom` (WAF read alone is not
enough; `Edit` implies it). Missing the WAF policy fails the same opaque way as a
missing DNS one.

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
curl -sI https://jellyfin.<zone> | head -1        # 200 — native class, no Access app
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
# any non-CN/HK/JP vantage: expect the origin's answer (302/404), never 403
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
