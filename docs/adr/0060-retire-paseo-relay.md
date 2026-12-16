---
# paseo-relay retired: the tailnet is the rendezvous now, and none of it is kept

Status: Accepted (2026-12-07). Supersedes [ADR-0048](0048-paseo-relay-not-a-daemon.md) (which put
the relay here instead of a daemon, and recorded the `machine` class's unauthenticated capacity
surface as accepted). ADR-0019, ADR-0020 and ADR-0051 stay as history: the Gate Classes and the
public allowlist are unchanged, only this row leaves them. **Amended 2026-12-16
([ADR-0085](0085-envoy-answers-the-gate.md)): a `machine` name's bypass is one row in
`apps/opa/configmap.yaml` now, and Authelia — whose `configmap.yaml` this ADR names as where that
bypass lived — is retired.**

## The problem

`apps/paseo-relay` was three manifests and one registry row: the relay
(`ghcr.io/getpaseo/paseo-relay`, Elixir/BEAM, tag `latest`), one HTTPRoute on
`relay.example.com`, one `VMServiceScrape` — one replica, no PVC, no SOPS secret, sessions and the
capacity ledger in memory, and a `machine`-class bypass entry in `apps/authelia/configmap.yaml`.

Nothing connects to it any more. The reason is not a preference, it is a measurement taken at
retirement time:

- **The name was already off the internet.** `dig @1.1.1.1 relay.example.com` answers nothing:
  ADR-0051 left the relay without `public: true`, so its record is derived for nobody and the only
  resolvers that answer it are the tailnet's own (they return the edge VIP, `192.168.9.64`). Control
  on the same run: `ntfy.example.com`, a `public: true` row, answers five Cloudflare addresses.
- **So every daemon that could still reach the relay was on the tailnet**, which is also a path the
  daemon holds itself. The rendezvous it was built to be — the one thing a relay buys that direct
  and SSH transport do not (ADR-0048's own framing, "one of them behind CGNAT") — went with the
  public record on 2026-12-03. What was left was a second hop for sessions whose two ends could
  already see each other.

A relay nobody needs is not free here in the way a small pod usually is. It is the only workload in
the repo whose own ADR accepted an unauthenticated capacity surface (D5, `/metrics` and `/ws` on one
listener), whose only version is a `latest` nobody can pin, and whose restart drops every session it
holds at once (`replicas: 1`, in-memory state, D3 — deliberate then, and still correct for a relay
that is worth running).

## The decision

Retire it end to end, and keep none of its state on any surface:

- **Cluster**: the App Registry row and `apps/paseo-relay/` are deleted together (lint check 1 keeps
  them 1:1), then the registry's prune-disarm runbook: `flux delete kustomization paseo-relay -n
  flux-system` (the finalizer prunes the app's objects and helm-controller uninstalls the release)
  → `kubectl delete ns paseo-relay` (the Namespace carries both prune markers too, and ADR-0016's
  `ns-audit` would otherwise keep reporting an undeclared namespace). The door in front of it goes in
  the same commit: the `relay.example.com` entry and its comment leave `apps/authelia/configmap.yaml`,
  because `scripts/lint.py` asserts the `machine` bypass entries and the registry rows agree.
- **Edge, derived from the row that is gone**: there is nothing to apply. The relay's row never
  carried `public: true`, so `terraform/cloudflare` never held a DNS record, an ingress rule or a WAF
  skip for it — `public_host_list` is built from rows and routes, and this row contributed neither.
  A plan that shows the zone changing is drift, not this retirement; stop and look.
- **Data, deliberately not kept**: nothing to keep. No PVC (sessions, route ownership and the ledger
  were in memory) and no SOPS secret — deleting the namespace deletes everything it ever owned.
- **Monitoring**: the `VMServiceScrape` goes with the app, so the `paseo_relay_*` families
  (`active_websockets`, `system_memory_available_bytes`, `connection_rejections`, `oom_*`) stop
  arriving. No `VMRule` or alert rule in `infrastructure/monitoring/` named them — verified at
  retirement, not assumed, because an alert on a series that never returns is a page nobody can act
  on (the `javdb-rss` lesson, ADR-0031).
- **Test surface**: untouched. No fixture in `scripts/tests/` captures the namespace (ADR-0016's
  `ns.json` pairs with the declarations as they are now), so there is no coupling to break here.
- **Outside this repo**: each machine's own Paseo daemon still holds `daemon.relay.endpoint`/`useTls`/
  `enabled` pointing at `relay.example.com:443`, and the pairing offers it already printed name that
  endpoint. Those machines were never in git — `docs/paseo-relay.md` was the contract, and it goes
  with the app — so the remainder is a daemon-side setting to clear and a re-pairing per machine.
  Nothing in the cluster depends on any of them.

## Alternatives rejected

- **Keep the row and let it idle** — rejected: a live route, a live bypass entry and a pod holding
  memory, for a service the record above finds no client for. An idle row is also the shape that
  makes the next reader's `ns-audit` disagree with the manifests.
- **Delete only the HTTPRoute and keep the Relay running** — rejected: a relay with no session
  surface is a pod that can never be reached and never observed, i.e. a cost with no expression.
- **Keep it as a fallback rendezvous "in case a daemon leaves the tailnet"** — rejected: the
  fallback already exists and is cheaper. A machine that is off the tailnet and needs a rendezvous
  can use the official relay, which is the dependency ADR-0048 existed to avoid and whose cost is
  now the only thing left of it.
- **Re-derive it, or replace it with a daemon here** — rejected: a daemon in the cluster was
  ADR-0048's rejected shape then (no agents run here, and it would hold `hosts.json` credentials for
  every other daemon), and nothing has changed in its favour since.

## Consequences

- The cluster loses its only WebSocket rendezvous. Remote sessions that used it fall back to the
  transport they already have: direct or SSH, and the official relay for machines that cannot reach
  each other. No in-cluster consumer of the relay existed — nothing in `apps/` or `infrastructure/`
  dialled it.
- `apps/authelia/configmap.yaml`'s `machine` bypass list drops from three names to two
  (`punch.example.com` and `flux-webhook.example.com`); the Gate Class itself stays, and so does its
  hour-long reasoning in ADR-0020.
- ADR-0048's facts about the relay stay true as facts (it is self-hostable, it publishes no semver,
  it authenticates nobody) — they are simply no longer the reason the cluster runs something. The
  `latest`-on-purpose precedent it carried survives in `lancache` alone, which is where
  `apps/moviepilot`'s comment now points.
- The image stays published at `ghcr.io/getpaseo/paseo-relay`; unreferenced it costs nothing, and a
  future relay is one row and one route away — the reasoning to re-add it is ADR-0048, read against
  the measurement above.
