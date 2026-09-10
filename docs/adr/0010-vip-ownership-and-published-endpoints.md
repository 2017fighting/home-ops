# VIP ownership: the Edge VIP is pinned, every Service VIP is exclusive, published endpoints are declared

Status: Accepted (2026-09-10)

Every LoadBalancer address in the pool has exactly one owner, and a name resolves to whichever address actually serves it *from where you ask*. So `syncthing.example.com` answering with the Edge VIP (the edge terminates its web UI) while the same app's P2P listener sits on its own Service VIP is the intended shape — not an inconsistency to be "unified". Four rules follow: the **Edge VIP** is pinned in git, because it was only ever whatever address Cilium handed out first, yet every HTTP name in the cluster is derived from it; each non-HTTP Service gets its **own** Service VIP and no two Services share one (the `lbipam.cilium.io/sharing-key` pattern is retired); an **L4 Name** is declared per Service with `coredns.io/hostname`; and any VIP reachable from outside the LAN is recorded as a **published endpoint** together with its tunnel path. VIP addresses are written down in exactly one place — the ownership table in `infrastructure/cilium/ippool.yaml`.

## Considered Options

- **Unify an app onto a single address** — bring the P2P listener onto the Edge VIP via the sharing key, so one app's name and its P2P endpoint are the same IP. This is how a homelab is usually reasoned about ("this app is at this IP") and is what prompted this ADR. Rejected: it makes the shared edge carry app L4 traffic, requires `sharing-cross-namespace: "*"` on the edge Service (any namespace could then claim the edge address), and couples any future edge move to every app's listeners. It is also unnecessary — a name per address already removes bare IPs from every client config.
- **Leave the Edge VIP implicitly allocated** — rejected once it became clear nothing in git named it: a re-created traefik Service taking another pool address would repoint every HTTP name silently.
- **Keep the shared VIP** (one address held by both `gitea-ssh` and `syncthing-p2p`) — rejected. Cilium elects the L2 announcement leader **per Service**, so two Services on one address can ARP-announce the same VIP from different nodes. It worked only because both leases happened to land on the same node.

## Consequences

- `syncthing-p2p` therefore holds **two names**, and that is structural rather than redundant: the LAN answer for `syncthing.example.com` must stay the Edge VIP (it is an HTTP name served by the edge), while port 22000 is served by the app's own VIP. One name per address; no name that means two things on one network.
- Address drift becomes a reviewable diff: the pool file is the only file carrying VIP literals. The incident this ADR responds to was a `.67` left in two comment blocks after the address had moved, which made an operator misread their own cluster.
- A published endpoint fails invisibly from the LAN: if the tunnel still targets an address the Service no longer holds, remote peers fail while everything local looks healthy.
- Migration order is load-bearing and asymmetric: declare the L4 name **first** (the name then simply follows the VIP), move peers onto the name, move the VIP, and only **then** retire the sharing keys. Removing a sharing key while its partner still holds the shared address leaves two Services claiming one address without permission.
- Publishing a name requires an explicit record. A `*.example.com` wildcard will happily answer a name nobody declared, and a Cloudflare-proxied (orange-cloud) record silently breaks any non-HTTP port.

## Published endpoints

- **HTTP edge** — cloud Caddy → frps → frp tunnel → the Edge VIP. The tunnel source arrives PROXY-protocol-announced as `127.0.0.1`, which is why `forwardedHeaders.trustedIPs` is exactly `127.0.0.1`/`::1` (`infrastructure/traefik/values.yaml`).
- **Syncthing P2P** — the same L4 name resolves per location: inside the LAN to its Service VIP via Cluster DNS (ADR-0005), outside it to the VPS. frps carries **22000 tcp+udp only**; 21027 is LAN-local discovery and is never forwarded.
