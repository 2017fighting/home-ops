# Egress directness is decided by source address and destination, not by the machine's identity

Status: **Amended by [ADR-0025](0025-egress-identity-from-the-cni.md) (2026-11-09, spec #206) — read
that one for the current mechanism.** What survives from this ADR is the *judge* ("where does it leave
from") and the traps that outlive any particular way of answering it: rule order in the router, the
port whitelist, the fact that identity does not survive the hop. What this ADR decided and ADR-0025
replaced: the derived `(source ∈ set) ∧ (destination ∈ derived list)` pair (now a pod label matched by
Cilium), the per-node source address(es) (now one gateway address, `192.168.9.80`), the `egress-sync`
app with its D1 registry and publish endpoint (deleted), the four rule-sets and three `AND` rules in
`mihomo-headless-worker` (deleted, replaced by one e-hentai family rule plus one source rule), and the
qbt subnet whitelist added by #193 (reverted). The `hostNetwork` precondition, the libtorrent
`announce_port` floor and the "gateway is a single point" shape moved into ADR-0025's own trap list.

History below is unchanged: it is what was decided on 2026-11-06, and why the parts that are gone
existed at all.

Original status: Accepted (2026-11-06). Supersedes the implicit rule behind `CONTEXT.md`'s **no-proxy**
profile — "this machine is MAC-filtered by the router, therefore everything on it egresses direct".
Spec: #191. Research (all claims below are measured, not assumed):
`docs/research/egress-split/0{1,2,3}-*.md`.

## The problem

Two goals the no-proxy node could not serve at the same time:

- **Apps must be schedulable anywhere.** `hath`, `qbittorrent-private` and `lancache` are pinned to
  `home-cp-2` by `profile: no-proxy` (`proxy=false` taint + nodeSelector), because the router
  MAC-filters that one machine for direct internet (`nikki.@lan_access_control[0]`,
  `mac=BC:24:11:09:00:0C, proxy=0`). Losing the node means losing three apps' egress.
- **The router's proxy stack must be replaceable.** The MAC judgement lives in nikki's generated
  nftables (`ether saddr <cp-2> return` in `lan_tun`), which is the one thing a bare mihomo core
  cannot express: mihomo has `tun.exclude-mac-address`, but it requires `auto-route` **and**
  `auto-redirect`, exactly the pair nikki turns off (`nikki.init:193/196`). So "which machine" is
  only sayable in the layer we want to delete.

What actually needs to be direct turns out to be tiny, because the router already proxies **only
whitelisted ports** (`nikki`'s `proxy_dport` = tcp 21,22,80,110,143,194,443,465,853,993,995,8080,8443
and udp 123,443,8443; every other port is `th dport != @proxy_dport → return`, i.e. already direct).
Measured on the live qbt pod over three sampling windows: of the ESTABLISHED outbound endpoints only
**6.0% / 8.2% / 12.5%** fall inside that set, and **not one of them was a peer connection** — the
whitelisted hits were Cloudflare-hosted tracker announces and an in-cluster app. Peers live on high
ports and were never at risk; the `MAC` row only ever changed the fate of the whitelisted ports.

That narrows the requirement to three destinations:

| app | what must be direct | why |
|---|---|---|
| `qbittorrent-private` | tracker announce endpoints (62 hosts; 25 of them are also the PT site, 39/62 are Cloudflare) | announce IP must be the home WAN IP |
| `hath` | the RPC channel — `rpc.hentaiathome.net` at startup, then 5 raw IPs pushed by the server | the RPC host syncs the reported IP into the PCDN network, where a domain is resolved to it |
| `lancache` | already covered — see below | — |

## Decision

Directness is `SRC-IP-CIDR,<cluster source set> AND <destination is in the egress-direct rulesets>`,
expressed entirely in mihomo rule syntax, with the destination lists **derived from live state**:

```
egress-src      ipcidr  → the nodes' InternalIPs, read at runtime from GET /api/v1/nodes
                          (terraform/variables.tf stays the source of truth for the
                          PROVISIONED addresses; the app reads the live ones, so a node
                          rebuilt or re-IPed cannot leave a stale copy in git)
egress-trackers domain  → hosts from qbt `GET /api/v2/sync/maindata` → `.trackers`
egress-rpc      domain  → `rpc.hentaiathome.net`
egress-rpc      ipcidr  → `rpc_server_ip` as written by our hath fork to `/hath/data/rpc_servers`
```

A new app, `egress-sync`, runs hourly: read → diff → write the worker's D1 table → `PUT
/providers/rules/<name>` on mihomo's external-controller so the change lands without waiting for the
provider interval → alert only when the refresh fails (`egress_sync_last_refresh_success_timestamp_seconds`
/ `egress_sync_refresh_failures_total`: a rotated controller secret or an unreachable router would
otherwise leave the sets published but never re-pulled, silently and forever). An empty or degraded
list is **refused** (previous revision stays published), so the failure direction is "still direct".

Retired by this: the cp-2 MAC row, the `no-proxy` profile (and its `proxy=false` taint), and with
them the "node ⇒ egress" coupling. **Completion note (2026-11-12, #199):** the MAC row went first
(#198), then ADR-0025 replaced this ADR's own judge, and the profile + taint — the last of the three —
were deleted last, because until qbt's state moved off cp-2's disk the pin was still doing real work
(a reschedule would have wiped its config). The `no-proxy` profile no longer exists; `proxy: "true"`
is on every node. `lancache` needs **no new rule**: its zone entry
(`mihomo-headless-worker/src/data.ts:175-184`, `+.lancache.steamcontent.com → DIRECT`) is what makes
its upstream direct — Valve resolves that name to **Hong Kong** (`103.28.54.137/.146`, AS32590), so
`GEOIP,cn` never saves it — and its second hop (the 302 target, e.g. `st.dl.eccdnx.com` →
`220.181.35.41`) is a CN IP resolved by the in-cluster DNAT-free resolver
(`infrastructure/dns/configmap-corefile.yaml:54`, `tls://223.5.5.5`), so `geoip_cn → DIRECT` covers it.

## Considered Options

**DSCP marking on the pod (`ip dscp set 4` in the host netns, per pod cgroup).** Verified viable —
`nikki`'s `bypass_dscp={0x04}` fires on a marked socket (measured: counter 0 → 4 from a `IP_TOS=0x10`
socket), the router's kernel 6.12.94 supports exact `ip rule dscp 4 lookup main pref 8999`, and
Talos' cgroupfs path makes `socket cgroupv2 level 3 "kubepods/burstable/pod<uid>"` precise. Rejected
because the mechanism still lives in nft, i.e. in the layer being deleted — mihomo's own `DSCP` rule
fires only on TProxy UDP (`listener/tproxy/udp.go:85-86`), so nothing about DSCP makes the core
portable. It also costs a privileged init container touching the host netns, a dedicated image, and a
fail-closed dual-probe gate (an unmarked pod silently announces from the VPS IP, the one failure that
can cost a PT account).

**A plain direct list, scoped by nothing.** Rejected: 25 of 62 tracker hosts are the PT site itself,
so an unqualified rule would send the owner's own browser to those sites direct — the thing the
current setup is buying with the MAC row.

**Machine identity instead of a packet property** — the node's MAC (status quo), each node's second
LAN IP, or per-app source binding (`qbittorrent`'s `Session\InterfaceAddress`, `hath --host`).
Rejected: all three are a hand-kept router-side list keyed on machine identity, which is the same
maintenance and the same failure mode as the MAC row; `hath --host` additionally moves its inbound
listener, coupling the marker to natmap.

**qBittorrent's own `peer_dscp` / DSCP-on-sockets.** Rejected on evidence: libtorrent applies it to
the listen sockets and to peer/web-seed sockets only, never to the HTTP(S) tracker connection — and
the mirror image (announce direct, peers proxied) is exactly the mixed-egress shape that gets
accounts flagged. Measured here: the image ships libtorrent 1.2.20, whose outbound TCP sets TOS only
in `on_connection_complete()`, so even peers' SYNs went unmarked.

**qBittorrent → SOCKS5 → a DIRECT listener on the router.** Rejected: it puts all BT traffic through
the router's userspace data path.

## What a future reader would otherwise break

1. **Rule order.** `egress-direct` must precede `geoipRule('cloudflare','节点选择')`
   (`mihomo-headless-worker/src/config.ts:442`). 39 of 62 tracker hosts resolve into AS13335 and carry
   89.4% of the endpoints; behind that rule they are pulled into the proxy and the announce leaks.
2. **Source set.** Keep it to node IPs (`192.168.9.10/32`, `.11/32`, `.12/32`), not the VLAN — see
   "25 of 62" above. `AND` accepts a rule-provider but not a nested `SUB-RULE`/`MATCH`
   (`rules/logic/logic.go:76-84`); we use the `src` form of `RULE-SET` (verified in the clone).
3. **`lancacheZones` is load-bearing**, not a DNS convenience — without it `lancache` fetches Valve's
   HK CDN through the proxy. Same for the CN resolver in `infrastructure/dns`: point it at a foreign
   upstream and the second hop stops being `GEOIP,cn`.
4. **The port whitelist is the reason peers never needed a rule.** Widening `proxy_dport` to high
   ports re-creates the original problem for every LAN client, not just the cluster.
6. **The source set must include the kube-vip VIP.** `192.168.9.20` floats between
   nodes (`terraform/variables.tf`), so `GET /api/v1/nodes` never lists it — but libtorrent
   enumerates interface addresses and binds it as its source on whichever node holds the VIP.
   Measured 2026-11-09, an hour after the MAC row was removed: qBittorrent was announcing from
   `.20`, the AND rules required `.10/.11/.12`, and those announces took the proxy path — PT saw
   the VPS IP. Fixed by `EXTRA_SOURCE_ENTRIES` (the one source entry that cannot be derived);
   a future reader who deletes it as "redundant" reintroduces exactly that leak. Its tell is a
   `/connections` row whose `sourceIP` is the VIP and whose chain is a proxy, not `DIRECT`.

5. **hath's RPC is not DNS-addressable after startup.** It is plain HTTP on port 80 to raw IPs
   (`src/rpc.rs:136-138`, `:564-576`), and `rpc.hentaiathome.net` currently resolves to only 3 of the
   5 IPs the server pushes — so the derived ipcidr set, not `dig`, is the source of truth.

## Consequences

- New: one app (`egress-sync`), one D1 table + two endpoints in `mihomo-headless-worker`, one SOPS
  worker token, one SOPS mihomo-API secret, one qbt runtime setting
  (`WebUI\AuthSubnetWhitelist += 10.244.0.0/16`, so an unprivileged pod may read the API without
  credentials — accepted exposure, and the existing `.209/.210/.212` entries are stale leftovers that
  this does not touch).
- New Kubernetes objects, all inside `apps/egress-sync/`: a **ClusterRole + ClusterRoleBinding** for
  `nodes` get/list (the source set; no other cluster-scoped grant in this app, no `watch`); a
  **read-only static NFS PV + PVC pair** (`hath-rpc-state`) because the hath state file is another
  app's dynamically provisioned RWO volume and cannot be mounted cross-namespace or off its node —
  a storage-model amendment, recorded in [ADR-0001](0001-hybrid-storage-model.md) §amendment
  2026-11-06, not a second storage model; a **VMPodScrape** (the app exists to be scraped: a resident
  ticker is what makes "last success" a series); and one **VMRule** set covering a stalled publish,
  an all-or-nothing refusal, the slow `partial` (skipped RPC pair), and the provider-refresh failure.
  None of these are optional packaging: they are the four ways this app can be wrong quietly.
- Removed: the MAC row in the router, the `no-proxy` profile, the `proxy=false` taint. After that,
  any node can host these apps, and `pool.ntp.org`-style "which machine" reasoning stops applying to
  egress.
- Follow-up: **closed by the honk migration (2026-11-14), differently than drafted** — the engine that replaced
  nikki is honk (`honk-router-eval`), and `proxy_dport` is mirrored as its first routing rules (`l4proto(tcp) &&
  !dport(…) -> direct` in `/etc/honk/config.dae`), not as mihomo `DST-PORT` rules or tun `exclude-dst-port-range`.
- **Unrotated credential, on purpose.** The router's `nikki.mixin.api_secret` (the value behind
  `MIHOMO_SECRET`) was printed once in a build session while its SOPS round-trip was being checked.
  It is deliberately **not** rotated: six characters, reachable only from the LAN, on a port
  (`9090`) that is outside the proxy port whitelist and answers `401` without the secret; and
  rotating it means editing router state for a credential the cluster merely reads. Recorded here so
  a future reader does not rediscover it as an incident. Rotate it if the LAN boundary ever weakens
  (e.g. the controller is tunneled or published).
- **Decommissioning the mirror is manual.** Both prune markers are set on the `hath-rpc-state` PV and
  PVC, so dropping the App Registry row GCs neither: delete the PVC first, then the PV, then the row
  (same shape as the hardlink-substrate rows). A half-done teardown is caught by `mise run pv-audit`
  as a declared-but-unclaimed PV — a finding, not a silent orphan.
