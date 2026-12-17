# hath's cache-fill downloads leave through an in-cluster forward proxy

Status: Accepted (2026-12-16). Relates to **ADR-0025** (egress identity from the CNI) and
**ADR-0032** (one direct-pool address per node): the direct label still gates the RPC channel, and
this ADR records the one flow that label cannot carry. Amended by [ADR-0090](0090-configmap-python-blocks-are-generated-from-py-sources.md) (2026-12-17): the proxy's source is `apps/hath/proxy.py` and its ConfigMap block is generated from it; the in-cluster stdlib runtime is unchanged.

## The problem

hath fills a cache miss by fetching the file from other H@H nodes. The tracker's `srfetch` answer is
a list of **plain-HTTP URLs to bare IPs on port 80** (`http://62.112.9.66/om/…`,
`http://185.107.57.2/om/…`; 141 failures over 16 distinct IPs in 6 h on 2026-12-16, every one
`ConnectionReset`). Two facts make the current egress path wrong for that flow:

- **No domain to match.** honk runs `dial_mode: domain++`, but the request's Host header is the IP
  literal, so `domain(geosite: ehentai) -> 节点选择` (the rule that proxies the e-hentai control API
  and gallery fetches) never fires. The pod's `home-ops.internal/egress: direct` label SNATs it to
  the node's direct-pool address, `sip(192.168.9.80/30) -> direct` matches first, and it leaves via
  the home line — where it is reset on send. Measured from a throwaway pod: direct → RST in 0.23 s;
  unlabelled (router fallback, `节点选择`) → HTTP 404 from the same IP in 0.7 s.
- **The pool is shared.** `hath`, `qbittorrent-private`, `lancache` and `egress-canary` all carry the
  same label, and the router's only per-flow inputs are source address, destination and sniffed
  domain. `sip(192.168.9.80/30) && dport(80) -> 节点选择` would push qbt tracker announces through
  the VPS (a PT-account risk), send lancache's port-80 fetches through it, and proxy the canary's own
  HTTP echo probes — the canary would report its own failure. There is no router rule scoped to
  hath.

RPC cannot simply move to the proxy instead: it is the same shape (bare IPs on port 80) and it
**must** stay direct, because the tracker records the RPC source IP as the client's host
(`client_settings` shows `host=120.244.157.23`, the home WAN address); from the proxy it would
register the VPS IP.

## The decision

**A small in-cluster HTTP forward proxy, and `--proxy` on the hath client.**

- `apps/hath/helmrelease.yaml` gains a second controller, `egress-proxy`: a stdlib-only Python
  forward proxy (source `apps/hath/proxy.py`; its `apps/hath/egress-proxy-configmap.yaml` block is
  generated from it by `scripts/embeddedpy.py --write` — [ADR-0090](0090-configmap-python-blocks-are-generated-from-py-sources.md);
  `library/python:3.15-alpine`, same pattern as `egress-canary`), a ClusterIP Service
  `hath-egress-proxy:3128`, and a source allowlist of the pod CIDR.
- **It deliberately carries no `home-ops.internal/egress` label.** Its egress is masqueraded to the
  node address, matches no direct rule, and falls to honk's fallback (`节点选择`) — the proxied
  path. The direct label moves from `defaultPodOptions` to the `main` controller's pod only.
- The `main` container passes `--proxy=http://hath-egress-proxy.hath.svc:3128`. That flag covers the
  cache-fill client, the gallery downloader and the settings POST; `src/rpc.rs` hardcodes `None` →
  `.no_proxy()`, so the RPC channel stays on the direct pool with the home IP.

The router config does not change.

## Considered Options

- **Router rule `sip(<pool>) && dport(80) && !dip(<rpc ips>) -> 节点选择`** (rejected): breaks the
  other direct-pool apps as above (qbt announces, lancache, the canary), and would still pin the
  tracker-pushed RPC address list in another repo.
- **Drop hath's direct label and add `dip(<5 rpc_server_ip>) -> direct` to honk** (rejected): no new
  pod, but it reintroduces the hand-maintained RPC address list that ADR-0025 / #206 deleted with
  `egress-sync`. The list is pushed by the tracker; a stale copy silently sends RPC through the
  proxy, and the tracker then records the VPS IP.
- **A dedicated egress pool/address for hath per node** (rejected): still needs the RPC exclusion by
  destination, plus three Terraform addresses and three new `CiliumEgressGatewayPolicy` documents.

## Consequences

- The proxy is a new failure mode for cache fills only: if `egress-proxy` is down, cache fills fail
  again (the client also falls back to direct after a connect error, which fails the same way) while
  RPC, the control API, inbound serving and the punch are untouched. No leak direction: the pod has
  no direct label, so nothing it carries can leave directly.
- `--proxy` is back after being removed on 2026-11-09, pointing at an in-cluster pod instead of the
  router (honk has no inbound proxy listener since the mihomo migration).
- The `VMPodScrape` selector names `app.kubernetes.io/controller: main` so the proxy pod (which has
  no `main` port) is not scraped.
- The LB Service keeps its `hath` name via `forceRename: hath`; a second Service in the release
  would otherwise make app-template append the identifier to both names.
