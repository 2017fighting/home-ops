# A relay, not a daemon: the cluster's Paseo surface carries sessions and serves no UI

Status: Accepted (2026-11-30). **Superseded by [ADR-0060](0060-retire-paseo-relay.md) (2026-12-07):
the relay was retired end to end — the row, the app, the route and the `machine` bypass entry are
gone, and the runbook cited below (`docs/paseo-relay.md`) went with them.** The facts and the
reasoning below are kept as the record. It relates to **ADR-0020** (the Gate Classes — this is the second
`machine`-class row after `flux-webhook`, and the first one whose clients are long-lived WebSockets),
**ADR-0019** (the tunnel publishes every name; the gate is a separate object), **ADR-0026** (no app
names a registry — the image is written as upstream publishes it), **ADR-0047** (the enroll gate this
name deliberately does not join). Retires nothing: it replaces a July 2026 `apps/paseo` daemon that was
removed the same day it was created.

## The problem

Paseo's daemon executes agents on the machine it runs on. Its app, mobile app and CLI reach that
daemon directly, over SSH, or through a relay when neither end can dial the other. Every machine that
runs agents sits behind a different network, one of them behind CGNAT, so "reach my daemons from
wherever I am" needs a rendezvous point that both sides can dial outbound to.

The request that started this design was "self-host the web UI on the cluster and have the other
Paseos connect to it". Those are two different things, and conflating them is the whole ADR:

- The **web UI** is static files served by a daemon (`PASEO_WEB_UI_ENABLED`), same origin as the
  daemon's API and WebSocket. "Self-hosting the web UI" therefore means **running a daemon in this
  cluster** — a thing that would execute no agents here, since the agents are what the other machines
  are for.
- The **relay** (`paseo-relay`, Elixir/BEAM) forwards WebSocket frames between a `role=server` daemon
  socket and `role=client` client sockets. It serves no UI and reads no frame.

## The facts that decide the shape

1. **The relay has a self-hostable server.** `getpaseo/paseo-relay` is a standalone BEAM release with
   a plain Dockerfile and no deployment-provider dependency (`PASEO_RELAY_HOST/PORT` and friends), and
   it publishes `ghcr.io/getpaseo/paseo-relay`. The relay *inside* the Paseo monorepo
   (`packages/relay`) is a Cloudflare Durable Object and cannot run here — two servers exist, and only
   one of them is a container.
2. **No semver tags exist.** The image tags are `sha-<commit>`, `latest` and `staging-<date>`;
   `mix.exs` is 0.1.0 and its README calls the project active development. Renovate has no version to
   track, so `latest` is the only tag that means anything, and a bump is a deliberate restart.
3. **The relay authenticates nobody.** It validates a canonical X25519 hello key and enforces capacity;
   the session is Noise-NK end-to-end encrypted against the daemon's pinned static key and each
   daemon's `PASEO_PASSWORD` is the application credential (`packages/relay/src/secure-channel.ts`,
   `docs/relay-endpoint-security.md` upstream). Both facts are needed for D2.
4. **A daemon's pairing offer carries the relay endpoint** (`generateLocalPairingOffer` →
   `daemon.relay.endpoint`/`publicEndpoint`), so pointing each daemon here is a daemon-side setting,
   never a client-side one.
5. **A daemon in the cluster would need state and credentials**: its saved hosts live in
   `<HOME>/.paseo/hosts.json` (mode 0600, credentials for the other daemons), it would hold
   `PASEO_PASSWORD`, and its web UI would want a PVC and a decision about `enroll`. None of that buys
   anything the relay does not already do for the app/CLI clients.
6. **The zone's tunnel ingress is a wildcard** (`terraform/cloudflare/tunnel.tf`): a new hostname needs
   no tunnel edit, only a row and a route — and the Cloudflare surfaces follow from the row's class.

## The decision

**D1 — The cluster runs the relay, and no Paseo daemon.** `apps/paseo-relay`, one replica, no PVC, no
SOPS secret. The agents stay where they are; the cluster is the rendezvous.

**D2 — Gate Class `machine`.** Neither end of a session is a browser: daemons and clients hold
WebSockets and authenticate each other, so Ext Auth would be a gate with no door. The row joins
`flux-webhook`'s class, and `apps/authelia/configmap.yaml` carries the bypass entry that class implies
(scripts/lint.py asserts the two agree). Cloudflare sees no Access application and a WAF skip; the
exposure cost this class accepts — a public capacity surface with no request authentication — is
bounded inside the pod by `PASEO_RELAY_INGRESS_BUDGET_BYTES` (128 MiB, the smallest value that still
admits one 32 MiB message at the 4× weight) and by the relay's own cgroup-v2 OOM guard.

**D3 — One replica, memory only.** Sessions, route ownership and the capacity ledger are in memory, so
a restart drops every session once and both ends reconnect (client-side bounded backoff; a running
agent is unaffected by its client being detached). The BEAM cluster, `PASEO_RELAY_CLUSTER_QUERY`
discovery and session healing exist upstream and need a headless Service plus a discovery source; a
personal relay has single-digit sessions. Scaling out is a later decision, not a config flag to flip.

**D4 — `latest`, pinned by restart rather than by tag.** Upstream ships no version to pin (fact 2), so
the honest choice is `latest` + `pullPolicy: Always` (the lancache precedent, one class stricter: with
`IfNotPresent` the node's cached copy silently wins, which makes `latest` a lie). An upgrade is
`kubectl rollout restart`; the runbook records the immutable `sha-…` tag to roll back to.

**D5 — `/metrics` is public and unscraped-by-nobody.** One listener means the only way to keep it off
the internet is a second route rule and an Envoy filter — machinery this repo has nowhere else. The
families are connection and memory counters, never session content, and a `VMServiceScrape` makes them
useful in-cluster. Accepted, recorded here so nobody "fixes" it by guessing.

## Consequences

- The web UI has no cluster home: reading agents in a **browser on a device with no Paseo app** is not
  possible, and that is the one capability this ADR trades away. It comes back the day a daemon in the
  cluster is worth its PVC, `hosts.json` and `enroll` — not before.
- Each daemon needs a one-time `daemon.relay.endpoint`/`useTls`/`enabled` change and re-pairing; those
  machines are outside this repository, so `docs/paseo-relay.md` is the contract.
- `latest` means the pod's build drifts from `main` between restarts. That is the price of a project
  that does not tag, and it is visible in `/health`-adjacent metadata rather than in Git.
- The relay is a single point of failure for remote access: if the pod is down, clients that cannot
  reach their daemon directly cannot reach it at all. Direct and SSH transports remain available and
  are unaffected.

## Alternatives rejected

- **A daemon + bundled web UI in the cluster** (the July 2026 `apps/paseo`, the shape this started as).
  It would run no agents, hold credentials for every other daemon in `hosts.json`, need a PVC, a
  `PASEO_PASSWORD`, and a gate-class answer for browser plus app clients at once — all to serve a page
  whose real value (browser-only access) nobody asked for once the relay covered the app.
- **The official `relay.paseo.sh`.** Zero work, and correct for most people — but the whole point here
  is that the rendezvous sits on infrastructure this repo controls, and the official relay is the one
  dependency the self-hosted path exists to remove.
- **The monorepo's Cloudflare relay (`packages/relay`) on this cluster.** It is a Durable Object; there
  is no Node server to run (fact 1). Self-hosting *that* means deploying a Worker to Cloudflare, which
  is a second control plane for one process.
- **A `native`/`sso` gate in front of the relay.** An Authelia redirect in front of `/ws` is an outage
  for every daemon at once, and a browser that can complete the redirect will never hold a session.
- **Two replicas "for availability".** Without the cluster/reroute machinery the second pod is a
  standby that also drops every session it owns on restart — availability by wish. Recorded so a future
  reader does not read `replicas: 1` as an oversight.
