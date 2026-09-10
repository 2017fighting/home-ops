# Cluster DNS: k8s_gateway CoreDNS serving example.com + lancache zones

Status: Accepted (2026-09-04)

The router's hand-written hosts table (gitea-ssh.example.com → .65, domain:lancache.steamcontent.com → .67, wildcard example.com → .64) is replaced by an in-cluster DNS server on a Cilium L2 LoadBalancer VIP (192.168.9.68) that the router conditionally forwards to. Records are never stored: the `k8s_gateway` CoreDNS plugin derives answers live from cluster state — every HTTPRoute hostname resolves to its parent Gateway's LB (.64), and LoadBalancer Services carrying `coredns.io/hostname` resolve to their own VIP (gitea-ssh → .65). Adding an app is adding its HTTPRoute; deleting it stops the name resolving. The wildcard example.com → .64 catch-all is deliberately dropped: names with no cluster resource now fall through to public resolvers (example.com lives on Cloudflare), so NXDOMAIN means "does not exist" again.

The lancache half finally gets its companion DNS: 113 zones from `uklans/cache-domains` (the list `lancachenet/dns` is generated from; steam.txt is exactly `lancache.steamcontent.com` — the router hack was this one zone copied by hand) are served by CoreDNS `template` blocks, every name → the monolithic cache VIP (.67), completing the "REMAINING TODO" in apps/lancache.

## Considered Options

- **k8s_gateway (chosen)** — zero state, no external-dns, no secrets, no PVC: DNS answers are a pure function of cluster state, which matches the repo's derive-don't-store instincts (App Registry, Edge ParentRef). Wart accepted: requires the plugin's own coredns build (`ghcr.io/k8s-gateway/k8s_gateway` — the actively-maintained fork; `ori-edge/k8s_gateway` is unmaintained upstream).
- **external-dns + PowerDNS (RFC2136/TSIG)** — a real record store with annotation-driven records for arbitrary Services; rejected as strictly more moving parts (PowerDNS + SQLite PVC + SOPS'd TSIG key + a second controller) for one L4 hostname.
- **CoreDNS + etcd backend for external-dns** — same record-store idea with an etcd cluster as the store; rejected for the same reason, plus etcd.

## Consequences

- **Loop rule (inviolable):** this server's upstreams are public resolvers, never the router (192.168.9.1). The router conditionally forwards example.com + the lancache zones here; asking it about any of them back is a resolution loop. "Cluster never asks the router" makes loops unrepresentable no matter what the router forwards later.
- **Upstream transport is DoT, not DoH** (2026-09-07 amendment on implementation): `forward` in the fork's coredns base (v1.14.4) has no DoH client — `https://` upstreams and `doh_method` exist only in unreleased upstream master. Chosen instead of an dnsproxy sidecar to keep the component single-container. Upstreams `tls://223.5.5.5` (AliDNS) + `tls://120.53.53.53` (DNSPod), dialed by IP — both certs carry matching IP SANs so no SNI is needed (verified, as was an end-to-end DoT resolve against the actual k8s_gateway binary). Swap to `https://` endpoints when the fork rebases past the DoH merge.
- Split-horizon: cluster resources win for example.com; the remainder (public TXT/ACME records, any future public-only names) resolves via public DNS. The apex `example.com` itself has no cluster resource — it stops answering .64 (nothing listened there anyway; no HTTPRoute claims the apex).
- L4 hostnames (non-HTTP Services) are opt-in per Service via `coredns.io/hostname` — today `gitea-ssh.example.com` and `syncthing-p2p.example.com`. The `svc.namespace.example.com` form also answers for every LB Service for free. Ownership of the underlying addresses is governed by ADR-0010.
- Lancache zones are a regenerated artifact, not curated: the list lives inline in `infrastructure/dns/configmap-corefile.yaml` (normalized: `*.` stripped, subzones of listed zones dropped, `test.txt` skipped). Regen: fetch `cache_domains.json` + each domain file from `uklans/cache-domains`, rebuild the zone list, re-wrap into the Corefile.
- The router's DHCP DNS is untouched — general LAN resolution never depends on the cluster. Only example.com + the 113 lancache zones do; cluster down ⇒ those names stop resolving (SERVFAIL/timeout), which is the accepted blast radius of this design. Two DNS replicas bound to one L2-announced VIP (.68) shrink the window to cluster-level failure.

## Router cutover runbook (manual, once)

0. **Status 2026-09-10 — steps 2-4 are not complete.** Verified from inside the cluster (a pod, never a workstation: a resolver that hijacks UDP/53 makes workstation `dig` report answers no queried server ever gave): `cdn.blizzard.com` asked at the router still returns public CDN addresses while this server answers the cache VIP, so the bulk zone forwards are absent. The decisive test is now cheap — `syncthing-p2p.example.com` is declared *only* here (an L4 name, ADR-0010), so once that Service exists, `dig @192.168.9.1 syncthing-p2p.example.com` must return its Service VIP; `.64` or a public address means the router is still answering from its own retired hosts table and no newly declared cluster name is reachable by LAN clients that ask it.
1. Verify from LAN: `dig @192.168.9.68 gitea.example.com` (→ 192.168.9.64), `dig @192.168.9.68 gitea-ssh.example.com` (→ 192.168.9.65), `dig @192.168.9.68 lancache.steamcontent.com` (→ 192.168.9.67), `dig @192.168.9.68 nonexistent.example.com` (→ NXDOMAIN via public fallthrough).
2. Delete the three hosts entries (`gitea-ssh…`, `domain:lancache.steamcontent.com`, `domain:example.com`).
3. Add conditional forward: `example.com` → 192.168.9.68.
4. Add conditional forwards for the lancache zones → 192.168.9.68 (bulk — the zone list mirrors the Corefile; a practical alternative is pointing game devices' DNS at .68 directly, the lancachenet/dns convention).
5. Steam client: clear the download cache once so it re-resolves past the old hosts pin.
