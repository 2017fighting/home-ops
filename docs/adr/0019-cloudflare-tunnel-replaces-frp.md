# The public HTTP edge is a Cloudflare Tunnel; nothing public carries L4 any more

Status: Accepted (2026-10-28). **Amended 2026-11-15** (ADR-0030): §4a's four probes were re-run against the Envoy Gateway edge, and one answer CHANGED — the edge no longer overwrites `X-Forwarded-For` from an untrusted peer (Traefik `insecure: false` did), because Envoy appends and forwards the client-supplied entries. A LAN peer can now choose the address Authelia sees; the measurement and the accepted-gap reasoning are ADR-0030 D4. **Amended 2026-10-29**: the connector's metrics are now scraped (see the
amendment at the end). **Amended 2026-10-30**: the tunnel now has an alert on top of those metrics — a
tunnel with no registered connection pages instead of waiting for a user to find the 502 (#156).
**Amends ADR-0010** (its published-endpoints table had two rows; one is rewritten, the other deleted) and
completes ADR-0003's cutover story, which had left `example.com` reachable from outside through a chain
this repo did not own.

Outside access used to be two paths: `cloud Caddy → frps → frpc → the Edge VIP` for HTTP, and
`headscale → tailnet` for everything else. Caddy held the hostname allowlist and answered `404` for
everything it did not know. The HTTP path is now a **Cloudflare Tunnel connector running in this
cluster** (`apps/cloudflared`, App Registry row `cloudflared`, Workload Profile `proxy`), with the
allowlist in `apps/cloudflared/configmap.yaml`, and `frps`/`frpc`/Caddy are retired: vps-hk keeps
headscale and nothing else.

Three facts made this cheap rather than a migration: the zone is **already on Cloudflare** (the same
account whose API token signs every certificate via DNS-01, so no ACME path depended on Caddy), the
edge already terminates TLS on a `example.com` + `*.example.com` certificate (so the connector has a
valid origin to talk HTTPS to), and the zone already carried two `cfargotunnel.com` CNAMEs — the
account had a working tunnel before this ADR existed.

## What is load-bearing, and what a future reader would otherwise break

**1. The tunnel is locally-managed, and that is why the allowlist is real.** A token-based
(remotely-managed) tunnel ignores the mounted configuration file's `ingress` entirely — cloudflared
reads routing from the Cloudflare API in that mode (upstream `cloudflare/cloudflared` #633, #1029).
So this app carries a **credentials JSON Secret** (SOPS) and no `TUNNEL_TOKEN`, and
`apps/cloudflared/configmap.yaml` is the source of truth. "Simplify to `TUNNEL_TOKEN`" would leave
that file looking authoritative while every request was routed by whatever the dashboard last said.
(The pattern this repo *copied* the shape from — a sibling homelab repo's `cloudflared` app — runs on
`TUNNEL_TOKEN` with a wildcard ingress in its config file, so its committed routing is decorative.)

**2. Explicit hostnames, closed by `http_status:404` — and the edge enforces the list first.** All 30
in-cluster HTTPRoute hostnames are listed in v1 at the operator's request (curation comes later). A
locally-managed connector uploads its ingress to Cloudflare, so a name that is not listed is refused
**at Cloudflare's edge**: the TLS handshake is aborted (`curl: (35) unexpected eof`) and nothing
reaches the cluster. The trailing catch-all only serves requests that do arrive unowned — plain-HTTP
(port 80) probes get a 404 from it, HTTPS does not get that far. So the gate is real and one layer
earlier than expected, but it is a *weak* gate in one specific way: a forgotten name looks like a
dead site with a TLS error, not like a policy decision, and the offline lint cannot see the cluster to
catch it. Convention: a new app with a route adds a line here, and if a public name "suddenly breaks",
check this list before the app.

**3. Origin is the Traefik Service, not the Edge VIP — and its name is `networking-traefik`.** The
connector dials `https://networking-traefik.networking.svc.cluster.local` with
`originServerName: edge.example.com` (the wildcard certificate covers it) and `http2Origin: true`. The
first attempt used `traefik.networking.svc…` — the *Gateway*'s name, not the Service's — and every
request answered 502 with `lookup traefik.networking.svc.cluster.local: no such host`, because Flux
leaves helm-controller's default `releaseName` as `<namespace>-<name>` and app-template names the
Service after the release. (This cluster's app offers carry an explicit `releaseName: <app>` for
exactly that reason; the infrastructure chart does not.) The public path therefore does not depend on Cilium
L2 announcing the Edge VIP from inside a pod, and moving that VIP cannot cut the tunnel.

**4. The client-IP trust chain moved with the tunnel.** `forwardedHeaders.trustedIPs` is now
`10.244.0.0/16` (the pod CIDR) instead of `127.0.0.1`, so Cloudflare's `CF-Connecting-IP` survives into
`X-Forwarded-For` and Authelia's per-IP bans and the access log still see the real client. In the same
change the frp-era `--entryPoints.{web,websecure}.proxyProtocol.trustedIPs=0.0.0.0/0` arguments are
**deleted**: they existed because cloud Caddy dialled frps over loopback, and with frp gone they
would have been a LAN-wide header-spoofing hole.

**4a. That chain is now measured, not argued** (#153). Until 2026-10-29 the sentence above was the
only evidence it worked; the probes below were run against the live cluster and are re-runnable from
the `server:` block of `apps/authelia/configmap.yaml`. Authelia v4.39 has no trusted-proxy option (the
image's binary has no `trusted_proxies` key), so it takes the **first** `X-Forwarded-For` entry and
never looks at the peer — which makes Traefik's pair the entire boundary, and makes "is the first
entry the client?" the only question worth asking:

| client | how it reached the cluster | Traefik logged | Authelia `remote_ip` |
|---|---|---|---|
| off-LAN host `156.238.232.31` | `*.example.com` → tunnel → connector pod | 156.238.232.31 | **156.238.232.31** |
| the router `192.168.9.1` (LAN) | Cluster DNS → Edge VIP → Traefik | 192.168.9.1 | **192.168.9.1** |
| a tailnet client `100.64.0.4` sending `X-Forwarded-For: 1.1.1.1` | Edge VIP → Traefik | 100.64.0.4 (its real address) | 100.64.0.4 — spoof dropped |
| **a pod** sending `X-Forwarded-For: 1.1.1.1` | in-cluster → Edge VIP → Traefik | 1.1.1.1 | **1.1.1.1** — believed |

The last row is the price of the trust domain being the whole pod network, and it is why a
`networks:` rule is a shape filter, not an authorization boundary (ADR-0020 §6). The third row is the
anti-spoof leg of the same boundary: the peer is outside the CIDR, so Traefik REPLACES its header
rather than appending to it — which is also why "the first XFF entry is the client" holds for both real
clients above.

What the probes do *not* cover: a public request to a `gated` app is intercepted by the Cloudflare
Access gate before forward-auth, so the end-to-end public forward-auth decision needs a logged-in
Access session — the off-LAN row exercises the identical entrypoint, middleware and header chain on
the name that bypasses Access (`authelia.example.com`). Two failure modes are now asserted offline by
`scripts/lint.py` check 4c instead of trusted: an empty/wildcard `trustedIPs` (every client collapses to
the connector pod) and `forwardedHeaders.insecure` left unstated or true (any peer forges its own
address).

**5. DNS is one wildcard plus one exception.** `*.example.com` becomes a proxied `CNAME →
<tunnel-id>.cfargotunnel.com` (proxied wildcard records have been available on every plan since
2024-03, so this is Free-plan-legal). `headscale.example.com` gets an **explicit** `A` to vps-hk
*before* the wildcard moves, because it lived off the wildcard and nothing else serves it. Explicit
records win over the wildcard, so mail (`imap`/`pop3`/`smtp`), `assets` (R2) and the two existing
tunnels are untouched.

**6. The public L4 surface is gone, deliberately.** A Cloudflare Tunnel publishes HTTP(S); arbitrary
public TCP/UDP needs Spectrum (paid) or a client-side `cloudflared`, and the free plan drops UDP
either way. Syncthing's `22000 tcp+udp` forward was frp's only non-HTTP job, so it retires: remote
peers reach `syncthing-p2p.example.com` over the tailnet (the router's tailscale node routes
`192.168.9.0/24`), and the L4 name keeps working inside the LAN from Cluster DNS. **This is the part
of the change someone will want back** — restoring public P2P means paying for Spectrum or keeping a
tunnel-of-a-different-kind alive, not adding a line to the allowlist.

## Considered Options

- **Keep frp** — two extra hosts (vps-hk's frps, the router's frpc) in the path of every request, an
  allowlist in a config file outside this repo with no diff and no review, and a PROXY-protocol trust
  rule wide enough to be a spoofing hole. Rejected: the zone was already on Cloudflare, so the tunnel
  costs one connector instead of three moving parts.
- **Remotely-managed tunnel (`TUNNEL_TOKEN`) with ingress in the dashboard** — the least code, and how
  the zone's existing tunnels appear to run. Rejected: it contradicts the allowlist-in-git decision
  outright (see point 1), and the "config in git" would be a lie a reviewer could not detect.
- **Remotely-managed with ingress managed by Terraform** — keeps git authoritative and the connector
  dumb, but puts the public edge behind `mise run tf-apply` and outside Flux self-healing. Rejected as
  more new surface than the credentials file it replaces.
- **Per-name CNAMEs instead of the wildcard, with external-dns** — the shape ADR-0010 writes down, and
  the honest one if non-HTTP names were still published. Rejected for now: this repo has no
  external-dns by design (ADR-0005 derives DNS from cluster state), so it would mean ~30 hand-kept
  records. ADR-0010's wildcard hazard is about a wildcard *answering* a non-HTTP port; with the public
  surface HTTP-only, an undeclared name now gets a 404 rather than a wrong service.
- **Cloudflare Access in front of the allowlist** — real defence in depth at the CF edge. Rejected:
  a second identity system beside Authelia, an Access application per hostname, and service tokens for
  every non-browser consumer (webhooks, Gatus, API clients).
- **hostNetwork connectors, trusting the three node addresses** — a tighter XFF trust domain (three
  pinned literals instead of the pod CIDR). Rejected: hostNetwork, three connector slots and a second
  pinned address list, for a trust domain that is already "any pod can talk to the edge" — this
  cluster carries no east-west policy on the Gateway.

## Consequences

- **Cloudflare is now an actor in every public request**: it terminates TLS at its edge, sees
  plaintext, and may cache static assets. Authelia still authorizes; CF is not a second gate.
- **Free-plan limits are now the edge's limits**: a 100 MB request-body cap, and ToS 2.8 forbids
  proxying video for non-Enterprise accounts. `jellyfin` and `immich` are on the v1 allowlist at the
  operator's request, so that exposure is known and accepted — not an oversight to "discover" later.
- **Off-cluster rollback is not a CNAME flip**: with frps and Caddy deleted, going back means
  reinstalling a tunnel entry and a reverse proxy on the VPS. The DNS record is the only fast lever.
- **`tunnel:` is a hand edit**, so a fresh cluster crashes the connector until `cloudflared tunnel
  create` prints the UUID. It is loud and it is before the DNS flip, which is the right ordering.
- **Metrics exist but nothing scrapes them yet** (Service `cloudflared` :8080); a `VMPodScrape` in
  `infrastructure/monitoring/` is the follow-up, not part of this change. (Closed 2026-10-29 — see the
  amendment at the end.)
- **A config edit blips the public edge for a few seconds**: app-template renders `strategy: Recreate`
  and exposes no strategy field, so both connectors are replaced at once. Accepted because the
  allowlist changes rarely; the fix would be a hand-patched Deployment, which is worse than a rare 502.
- One more verification trap, recorded because it produced a wrong answer here first: querying the
  zone **cannot be done with a plain `dig`** on this network. The router's mihomo intercepts `:53`
  *regardless of destination* (ADR-0005's loop rule, from the other side) — a TCP/53 query straight at
  Cloudflare's authoritative nameserver is answered by Cluster DNS, so app names appeared to have
  public records pointing at the LAN VIP. Public truth required DoH (`cloudflare-dns.com` / `dns.google`).
- **The first real failure looked like a firewall and was DNS.** The connector came up and dialled
  `104.17.168.107:7844` until it timed out — CDN addresses, not tunnel endpoints, even though the true
  answer (`198.41.192.x`/`198.41.200.x`) is what every DoH resolver returns. Cause: the router's mihomo
  enables the fork's `preferred-ip`, which rewrites **any** answer inside a Cloudflare CIDR to the top
  CDN IP from its preferred pool — and the tunnel endpoints live in those CIDRs. TCP 7844 was open the
  whole time (`nc 198.41.192.167 7844` from a pod succeeds), so no router port policy was ever involved.
  The fix is a `hosts` pin for `region1/region2.v2.argotunnel.com` in `mihomo-headless-worker`
  (`hosts` is the only layer that runs *before* the rewrite; `nameserver-policy` cannot help). Recorded
  there as ADR-0005, with the rotation cost. Corollary for this repo: verifying tunnel connectivity with
  a name lookup is meaningless here — probe the literal endpoint IP.
- **The pod CIDR is `10.244.0.0/16`, not `10.42.0.0/16`.** `terraform/variables.tf`'s `pod_cidr` default
  was not what the running cluster uses (the nodes report `10.244.{0,1,2}.0/24`) — the variable was wired
  into no template, and #165 deleted it and `service_cidr` rather than leave a declaration that lies; an
  XFF trust list built from any declared default fails silently — traffic still flows, but Authelia sees
  one pod address for every request.

## Cutover runbook (manual, once)

Ordered so that nothing public depends on a step that has not happened yet.

```bash
# 1. Create the tunnel (needs a browser login; run anywhere with cloudflared installed)
cloudflared login                                   # one-time cert.pem
cloudflared tunnel create homelab-edge              # prints the UUID + writes ~/.cloudflared/<uuid>.json

# 2. Put the credentials into git
#    - replace the four placeholders in apps/cloudflared/cloudflared-credentials.sops.yaml
#      with that JSON, then:  sops --encrypt --in-place <that file>
#    - replace REPLACE_WITH_TUNNEL_UUID in apps/cloudflared/configmap.yaml with the UUID
sops -d apps/cloudflared/cloudflared-credentials.sops.yaml >/dev/null   # round-trip check
bash scripts/validate.sh && oxfmt --check .
git add -A && git commit && git push

# 3. Confirm the connector is up and reached Cloudflare
flux get kustomizations -A | grep cloudflared
kubectl -n cloudflared get pods            # both Ready
kubectl -n cloudflared logs deploy/cloudflared | grep -i "registered tunnel connection"

# 4. Prove the egress path before publishing anything. The trap: asking for the name
#    over plain :53 returns CDN addresses (see the second verification note below),
#    where 7844 is closed — probe a REAL tunnel endpoint instead.
kubectl -n cloudflared run probe --rm -it --image=nicolaka/netshoot --restart=Never -- \
  nc -zv -w 5 198.41.192.167 7844            # must succeed
#    If that fails too, the connector cannot run from this network and frp stays.

# 5. explicit records: the wildcard only catches names that have no record of their own.
#    Live zone at cutover time carried three grey A records -> vps-hk:
#      headscale     KEEP  (the tailnet control plane stays on the VPS)
#      flux-webhook  DELETE (in-cluster app, in the allowlist: an explicit record would
#                           keep it pointed at the VPS and it dies with Caddy)
#      frps          DELETE (names the retired tunnel server)

# 6. Flip the wildcard: *.example.com  A 156.238.232.31 (DNS-only)
#                   -> CNAME <tunnel-id>.cfargotunnel.com (proxied / orange cloud)
#    Then prove it end-to-end from outside the LAN, on a client whose DNS is NOT the router:
curl -sI https://whoami.example.com | head -1      # 200 (or the app's own status)
curl -sI https://not-declared.example.com | head -1 # nothing -> 404 from the tunnel allowlist
curl -sI https://flux-webhook.example.com | head -1 # reaches the receiver, not the VPS
curl -sI https://headscale.example.com | head -1    # still the VPS, unchanged

# 7. Only after step 6 holds: retire the old path
#    router:  remove the frpc container/unit
#    vps-hk:  systemctl disable --now frps caddy  (then uninstall; Caddy's cert renewals die with it)
```

Verification note for step 6: run the curls from a network that does not resolve through the router —
inside the LAN the names answer from Cluster DNS (ADR-0005) and every check passes while the tunnel is
still broken.

## Amendment (2026-10-29): the tunnel's metrics are scraped

The consequence above ("metrics exist but nothing scrapes them yet") is closed by
`VMPodScrape/cloudflared` in `infrastructure/monitoring/` — pod-targeted, named port, 30s, the same
shape as `traefik-vmpodscrape.yaml`. Nothing public is added: the pods are scraped over the pod
network, the Service of the same name stays ClusterIP, and Tunnel Ingress still routes only
`*.example.com` at Traefik.

The prerequisite was the port name, not the CR. The `--metrics 0.0.0.0:8080` listener arrived with the
remotely-managed switch (ADR-0020's token migration), but the container declared **no ports at all** —
its probes used a bare `8080` — and a pod scrape matches a container port BY NAME, while app-template
derives none from the Service. So the `metrics` port was named in
`apps/cloudflared/helmrelease.yaml` first; without that the CR would look configured and find 0
targets, silently (`javdb-rss` precedent).

Series, read off both live connectors rather than from the docs: `cloudflared_tunnel_ha_connections`
(each connector reports the **tunnel-wide** count — both pods read 4 on a 2-replica tunnel, so
`count()` = replicas and `max()` = the live pool; `sum()` double-counts to 8 — the reading of this gauge
is **the original, now superseded**: see the 2026-10-30 amendment, it is not a connection count at all),
`cloudflared_tunnel_total_requests`, `cloudflared_tunnel_request_errors`, and
`cloudflared_tunnel_concurrent_requests_per_tunnel`.

Scope: this makes the tunnel **queryable**. No `VMRule` was added, so the tunnel still has no alert —
that remains open work, and it is the half of the original complaint that dashboards alone do not fix.

## Amendment (2026-10-30): the tunnel is watched for having no registered connection

The scope note above — "the tunnel still has no alert" — is closed by
`infrastructure/monitoring/vmrule-cloudflared-tunnel.yaml`: one VMRule, one group (`cloudflared-tunnel`),
one alert (`CloudflaredTunnelDown`, `severity: warning`), on the same path as every other rule in this
repo (vmalert → the `email` receiver, `send_resolved: true`). No new route, no new notification channel,
no new component.

**The expression is `absent(cloudflared_tunnel_server_locations{namespace="cloudflared"})`, and the
reason it is not `cloudflared_tunnel_ha_connections == 0` is measured.** The 2026-10-29 amendment read
that gauge as "the live pool"; it is not one. Two throwaway connectors were started from the same image
(2026.10.5) in a scratch namespace, one with a token whose tunnel cannot be registered and one with its
egress to the edge blocked by a `CiliumNetworkPolicy`, and their `/metrics` read back in both cases:

| probe (0 registered connections) | `cloudflared_tunnel_ha_connections` | `cloudflared_tunnel_server_locations` |
|---|---|---|
| egress blocked → dial timeout to `198.41.192.x:7844` (the first failure this ADR records) | **1** | no series |
| edge rejects the registration (`Failed to get tunnel`, `tunnel_register_fail{error="server_error"}` climbing) | **1** | no series |
| connector gone (Deployment scaled to 0) | no series | no series |

The source explains the 1: `haConnections.Inc()` / `defer haConnections.Dec()` wrap each `Serve` call
(`supervisor/tunnel.go`, gauge declared in `supervisor/metrics.go`), so the gauge counts serve attempts
in flight — 4 when all four connections are being served, 1 when a single one is stuck retrying, and
never 0 while the process lives. A `== 0` rule would have stayed green through exactly the incident that
motivated this ticket.

`cloudflared_tunnel_server_locations` is written on one path only — a successful registration
(`connection/observer.go` → `connection/metrics.go` `registerServerLocation`) — as one series per
registered connection, labelled by `connection_id` + `edge_location`, value 1: 4 per pod, 8 across the
two live connectors, and **nothing at all** on a connector that has not registered since it started. So
its **absence** covers every row above without a second expression, plus "the scrape itself broke" —
unknown is not healthy, the same stance as `vmrule-router-log-freshness`.

**What the rule cannot see, because the metric does not exist.** The same function only `Inc()`s on
registration and `Dec()`s the series of a connection that re-registers at a *different* edge location
(the old series is left at 0, never deleted). A connector that registered and *then* lost its
connections therefore keeps its series at 1 and this rule stays silent — a mid-life partition is
invisible in the pod's own metrics. Closing that gap needs the edge-side tunnel status behind the
Cloudflare API (`GET /accounts/{account}/cfd_tunnel/{id}`), which is a different shape than the VMRule
this ticket asked for and is recorded here rather than assumed to be covered.

**One measurement that came out of testing the "block its egress" variant:** a `CiliumNetworkPolicy`
dropping everything but the cluster and DNS, applied to the two running connectors on 2026-10-30T02:27Z,
did **not** interrupt the tunnel — the registered-connection count stayed at 8 for the ~50 s it was in
place, because the established TCP:7844 sessions survive a policy change (conntrack). The alertable
state is reached when the connector cannot *register*, i.e. a restart under the block or a lost session,
not by the block alone; the policy was deleted again and the edge never went down in that attempt.

**`for: 5m` is calibrated against the legitimate gap, not chosen.** Deleting one of the two connectors
(2026-10-30T01:24:48Z) and sampling the registered-connection count at 15s resolution: 8 up to 01:25:00,
**4 at 01:25:15 and 01:25:30, back to 8 at 01:25:45** — a pod replacement costs at most ~45s, and that is
also what an app-template `Recreate` rollout exposes. 5m is 6-10x that, so a rollout cannot page.

**The drill (live, 2026-10-30, both directions of the acceptance criteria).** The public edge was down for
the duration, deliberately: the cloudflared Kustomization and HelmRelease were suspended, the Deployment
scaled to 0, and everything below read back from VMSingle (`ALERTS` + the connection series), except the
two Mail Relay lines, which are its own log —

| UTC | event |
|---|---|
| 01:58:29 | Deployment scaled to 0 → both connectors terminated; nothing at Cloudflare can reach the cluster any more |
| 01:58:30 | last `cloudflared_tunnel_server_locations` sample (8 series); the count's last sample is 01:58:40 at 4, as the two pods' series are stale-marked one by one |
| 01:59:00 | first `pending` evaluation of `CloudflaredTunnelDown` (so no lookback lag: the absence is visible at the first evaluation) |
| 02:04:00 | `firing` — exactly 5m of `for` at vmalert's 60s `evaluationInterval` |
| 02:04:49.29 | Mail Relay **accepts** the email (30s `group_wait` later), delivered 02:04:50 — i.e. **6m21s after the edge went dark** |
| 02:06:35 | Deployment scaled back to 2 (the resumed HelmRelease alone did not: its stored manifest was unchanged, so there was no release diff to roll) |
| 02:06:49 | connection series reappear — the first connector is registered again |
| 02:07:00 | that evaluation clears the alert (`inactive` by itself — no silence to lift, no manual clear). It clears on the FIRST registered connector, which is the right boundary: one connector carries the whole tunnel |
| 02:07:30 | all 8 series back: the second connector registered, edge fully serving again |
| 02:09:49.28 | second email, the group's `group_interval` flush: the resolved notification |

The quiet direction is validated too, if only briefly: the VMRule was created 01:57:35 and its first
evaluation at 01:57:49, so it sat `inactive` with all 8 series present for the 40s before the drill
started.

**Still not covered, on purpose:** a PARTIAL outage. One live connector holds 4 registered connections
and carries all the traffic, so "one of two replicas is down" does not fire — that the surviving replica
suffices is the scheduling decision in `apps/cloudflared/helmrelease.yaml`, and a degraded-but-serving
edge is a different incident from a dark one. Also outside this rule: a dead vmalert or a dead
Alertmanager silences this like every other rule, and the notification path itself (Mail Relay → the
external SMTP relay) is not observable from inside the tunnel it is reporting on.

## Amendment (2026-10-30): preferred-ip now exempts `+.argotunnel.com` — the hosts pin is retired

The DNS failure above is fixed where it lived: the fork's `preferred-ip` grew a per-entry
`exclude-domain` (mihomo fork ADR-0005, commit `be1fa85b`; `mihomo-config` 0.3.0 carries the field),
and the router profile ships `'exclude-domain': ['+.argotunnel.com']` — matched names pass through
untouched, ahead of `ipv6: block`, on both rewrite paths (DNS server middleware and the internal
`lookupIP` exit). Verified live: the router's A answer for both `region1/region2.v2.argotunnel.com`
equals DoH, and a tunnel-served name answers 200 through the edge.

`mihomo-headless-worker` deleted the `hosts` pin (its ADR-0005 is Superseded), so the endpoint list
follows Cloudflare's rotation again and there is nothing left to drift-check — #155 closes as
root-caused, not by shipping the drift check it asked for.

What stays true from the original entry:

- A dial timeout to 7844 **with a CDN address (104.17.x) in the connector log** still means the egress
  path resolved wrong — but with the exemption in place that shape now indicates the exclusion config
  is gone, or the router runs a build older than `be1fa85b` (the config decoder is non-strict: an old
  binary silently ignores `exclude-domain`, so "shipped" ≠ "effective"; verify by comparing the
  router's answer against DoH). AAAA cannot be judged on this network — corrected 2026-11-15: the
  router's resolver is **honk** now, not nikki (the mihomo-bare migration, `honk-router-eval`); its
  `ipversion_prefer: 4` suppresses AAAA to NODATA whenever the A sibling has addresses (measured),
  so the conclusion stands while the mechanism named here did not.
- The plain-`:53` dig trap and the "probe the literal endpoint IP" corollary are unchanged.
- Runtime watching stays with the no-registered-connection alert (previous amendment); no separate
  drift check was built.
