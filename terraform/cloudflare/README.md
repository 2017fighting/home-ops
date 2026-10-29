# Cloudflare edge (Access + tunnel)

The public edge's declarative half (ADR-0020): the **Edge Gate** — Cloudflare Access
federated to Authelia over OIDC — plus the tunnel's ingress. `apps/` and Flux own
everything inside the cluster; this root owns everything Cloudflare-facing, in its
own state (`terraform/cloudflare/terraform.tfstate`, same R2 bucket as `terraform/`).

It is deliberately **outside Flux**: a Cloudflare dashboard edit is invisible until
someone runs `terraform plan`. That is the price of having the edge declarative at
all — and why nothing here is hand-copied: the bypass applications are DERIVED from
the App Registry rows (`edge:` / CONTEXT.md "Gate Class") and the HTTPRoutes those
apps own, so the rows stay the single input.

## What is created

| object | derived from | why |
|---|---|---|
| `access_identity_provider.authelia` | — | the only IdP: lldap is the only account store |
| `access_policy.allow_lldap` | — | "any identity Authelia accepted", not an email list |
| `access_application.edge` | — | ONE wildcard `*.<zone>` app: adding an app never touches Cloudflare |
| `access_application.bypass[*]` | `edge: native` / `edge: machine` rows | clients that cannot answer a browser gate |
| `tunnel_cloudflared.edge` + `_config` | — | remotely managed ingress, one wildcard rule |
| `dns_record.wildcard` | `manage_dns` | the `*.<zone>` CNAME → the tunnel |

Two staged switches exist because both change live traffic: `enable_access` starts
**enforcing** the gate, `manage_dns` **moves traffic** onto the new tunnel.

## Credentials

The token needs two policies: account-scoped `Access: *` / `Cloudflare Tunnel: Edit`,
**and** a zone-scoped policy with `DNS Write` whose resource includes the zone
(`com.cloudflare.api.account.zone.<zone_id> = "*"` — an account-only scope cannot
read DNS records, and it fails as a bare `Authentication error` that looks like a
bad token).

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
#    Until then, note that `flux-webhook.<zone>` is an explicit A record to vps-hk
#    (ADR-0019's cutover meant to delete it), so it shadows the wildcard and GitHub
#    webhooks do not reach the cluster; `terraform output gated_hosts` still lists it
#    as a name the tunnel would serve. Both facts go away together with the VPS.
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
already carries the origin (`https://networking-traefik.networking.svc.cluster.local`,
`originServerName: edge.<zone>`, http2).

## Verifying

```bash
terraform output gated_hosts    # everything an lldap account may reach
terraform output bypass_hosts   # native/machine names — one gate: the app's own

# from OUTSIDE the LAN (inside, Cluster DNS answers and every check passes anyway):
curl -sI https://jellyfin.<zone> | head -1        # 200 — bypass class
curl -sI https://lanraragi.<zone> | head -1       # 302 to Cloudflare, then Authelia
curl -sI https://flux-webhook.<zone> | head -1    # reaches the receiver, not vps-hk
```
