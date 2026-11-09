# Egress identity comes from the CNI, not from an address list

Status: Accepted (2026-11-09). **Amends [ADR-0024](0024-egress-directness-by-source-and-destination.md)**:
the judge is still "where does it leave from", but *how* a workload acquires that identity changes from
"an address somebody derived and published" to "a label the CNI matches". Spec #206. Supersedes #191's
derivation chain; the ADR-0024 traps that still apply (rule order, the kube-vip VIP, port whitelist) are
carried forward in "What a future reader would otherwise break".

## The problem

ADR-0024 made directness a rule over `(source address ∈ set) ∧ (destination ∈ derived list)`. It worked,
and it cost three things that only became visible once it ran:

- **A derived list that must never be wrong.** qBittorrent's tracker hosts were published hourly (63
  hosts) precisely so that a new tracker could not announce from the proxy. The residual window was one
  hour, and it failed silently — a new PT site would announce from the VPS IP until the next round.
- **A distinction nobody could express.** "The same domain, direct from this process, proxied from that
  one" was spelled as a *pair* of sets that had to agree. Every new direct-needing workload meant a new
  source address (per node: the aliases `.80/.81/.82` were the next step) plus its own destination list.
- **The identity never survived the hop.** By the time traffic reached the router, a `hostNetwork` pod was
  its node IP and a normal pod was the node IP after masquerade. Both facts are why the address list
  existed at all: the only enumerable thing left was addresses.

## Decision

A workload declares `home-ops.example.com/egress: direct`; **Cilium** steers its egress through one
gateway node and SNATs it to a single address, `192.168.9.80`:

```yaml
apiVersion: cilium.io/v2
kind: CiliumEgressGatewayPolicy
spec:
  selectors:
    - podSelector: {matchLabels: {home-ops.example.com/egress: direct}}
  destinationCIDRs: ["0.0.0.0/0"]
  egressGateway:
    nodeSelector: {matchLabels: {home-ops.example.com/egress-gateway: "true"}}   # home-cp-0
    egressIP: 192.168.9.80
```

mihomo then needs exactly two rules, in this order:

```
DOMAIN-SUFFIX,e-hentai.org   → 节点选择      # the one destination that must NOT be direct
SRC-IP-CIDR,192.168.9.80/32  → DIRECT        # everything else from the direct pool
```

Everything else follows: the tracker list, `egress-sync`, the D1 table, its publish endpoint, its token,
its VMRule, the four egress rule-sets and three AND rules in `mihomo-headless-worker`, and the qbt
subnet whitelist from #193 are **deleted**, not kept "just in case".

Inbound is rebuilt on Cilium LoadBalancer VIPs from the existing pool (`.70` qbt BT, `.71` hath 44388),
so an app's inbound address stops depending on which node it runs on.

## Considered Options

**Per-node aliases (`.80/.81/.82`, one per node, apps bind their node's).** Cheapest path — no CNI
feature, no app rewrite — and it was the plan until this ADR. Rejected because it keeps the whole
address-derived shape: an address exists for no reason other than to encode "this process", every new
participant needs a mapping, and `hostNetwork` binding also moves the listen socket, so each participant
needs its own inbound story anyway.

**DSCP marking per pod.** Measured to work at the router (a `IP_TOS=0x10` socket flipped a rule that had
never fired), and Talos' cgroupfs makes `socket cgroupv2` precise. Rejected: the mechanism lives in
nft/`ip rule`, which is the layer ADR-0024 exists to escape, and mihomo's own `DSCP` rule fires only on
TProxy UDP.

**Keeping `hostNetwork` and pinning egress with an address on the node.** Impossible with the CNI's
policy machinery: `CiliumEgressGatewayPolicy` selects **Cilium endpoints**, and a `hostNetwork` pod has
none. This is why both migrated apps leave `hostNetwork` — not a preference, a precondition.

**`interface: ens18` instead of `egressIP`.** Uses the gateway node's primary address, which is also the
address of *everything else* that node sends — the filter would stop distinguishing the app at all.

## What a future reader would otherwise break

1. **The gateway node is a single point of egress.** If `home-cp-0` dies, matching pods fall back to
   their node's address, which no longer matches the `.80` rule, so they are **proxied** — a PT announce
   would leave from the VPS IP. That must be alerted on (not discovered), and the policy must be treated
   as production, not as a convenience.
2. **`egressIP` must exist on the gateway node.** It is a static address on `home-cp-0`'s interface; if
   that node is rebuilt, the address must be in the machine config, not added by hand.
3. **qBittorrent's `announce_port` needs libtorrent ≥ 2.0.11.** qbt only forwards it to libtorrent behind
   `#if LIBTORRENT_VERSION_NUM >= 20011`; the `-libtorrentv1` image (1.2.20) accepts the setting and
   ignores it. With a fixed listen port and a dynamic public port, this is the *only* thing that lets
   announce and inbound agree — verify it on the running image before trusting an announce.
4. **Order of the two mihomo rules.** The e-hentai exception must come first; the `.80` rule catches
   everything else, including traffic that `geosite`/`geoip` rules would otherwise route.
5. **`natmap` targets and ports are now constants** (VIP + fixed port). The dynamic part is only the
   *public* port that STUN discovers. If someone reintroduces a node IP as `forward_target`, moving an
   app between nodes breaks its inbound again.
6. **The port whitelist still explains why peers were never at risk** (`proxy_dport`: tcp
   21,22,80,110,143,194,443,465,853,993,995,8080,8443 + udp 123,443,8443). It is untouched by this ADR;
   widening it re-creates the original problem for every LAN client.
7. **The kube-vip VIP is no longer a source address** — the rule matches `.80` only. If a future
   `hostNetwork` app needs directness, it does not get it by being on a node; it gets it by leaving
   `hostNetwork` and taking the label.

## Consequences

- New: `egressGateway.enabled=true` in Cilium (CRDs + agent restart), one `CiliumEgressGatewayPolicy`,
  one static address on `home-cp-0`, two LB VIPs (`.70`, `.71`), one mihomo rule pair, and the
  `natmap` re-pointing that follows.
- Removed: `apps/egress-sync` (Deployment, D1 table, guest token, VMRule, VMPodScrape), the four egress
  rule-sets and three AND rules in `mihomo-headless-worker`, and the qbt subnet whitelist added by #193.
- qBittorrent moves to a libtorrent-2 image (`5.2.0_v2.0.12-ls458`), which **invalidates libtorrent 1.x
  resume data**: ~6928 torrents recheck once. Scheduled in a low-traffic window; the PT sites' seeding
  credit is checked afterwards.
- `hath` and `qbittorrent-private` leave `hostNetwork`; `lancache` (already pod-networked) just takes the
  label. All three keep their existing inbound VIPs / get new ones.
- The `no-proxy` Workload Profile keeps its meaning only until #199 retires it: after this change no app
  needs to be *pinned to a machine* to get direct egress.
