# Paseo relay — runbook

`apps/paseo-relay` runs the **Paseo relay** (`ghcr.io/getpaseo/paseo-relay`, Elixir/BEAM), not a
Paseo daemon. It carries Paseo's daemon↔client sessions between machines that cannot reach each
other, and it serves **no UI**. Read `docs/adr/0048-paseo-relay-not-a-daemon.md` first if you are
looking for "the web UI": the web UI is static files inside a daemon, so self-hosting it would mean
a second daemon in this cluster that executes no agents — the shape that ADR rejects.

- **Host**: `relay.example.com` (Gate Class `machine`; no Authelia, no Cloudflare Access, WAF skip)
- **Paths on one port (4000)**: `/ws` (sessions), `/health`, `/ready`, `/metrics`
- **State**: none. Sessions, route ownership and the capacity ledger are in memory; one replica.
- **Image**: `latest` on purpose — upstream publishes only `sha-<commit>`, `latest` and
  `staging-<date>`, so there is no semver for Renovate to track.

## What each side of a session must look like

Both ends authenticate **each other**, not the relay:

- the client verifies the daemon's pinned static key through the Noise-NK handshake
  (`packages/relay/src/secure-channel.ts` upstream), so an impostor claiming a victim's `serverId`
  cannot complete the channel;
- the daemon then requires its own `PASEO_PASSWORD` at the application layer.

The relay itself validates nothing beyond a canonical X25519 hello key and its own capacity limits.
That is why this name is `machine` and not `gated`.

## One-time setup on each machine that runs a daemon

Not in this repository — every daemon lives on its own host. On each one, point the daemon at this
relay and turn the relay on (`daemon config set` writes `config.json`; the environment variables are
the foreground/`daemon run` equivalent):

```bash
# persisted in ~/.paseo/config.json (managed `paseo daemon start` reads the file)
paseo daemon config set daemon.relay.endpoint 'relay.example.com:443'
paseo daemon config set daemon.relay.useTls true
paseo daemon config set daemon.relay.enabled true
paseo daemon restart

# equivalent for a foreground deployment
PASEO_RELAY_ENDPOINT=relay.example.com:443 PASEO_RELAY_USE_TLS=true PASEO_RELAY_ENABLED=true \
  paseo daemon run
```

Then pair the client:

```bash
paseo daemon pair --relay     # prints the pairing URL/QR; the offer carries THIS relay endpoint
```

Open the URL in Paseo Desktop/Mobile (or scan the QR). If an existing host was paired through the
official relay, pair again — the endpoint is part of the offer, not a client setting.

**Sanity check that the offer is right**: the pairing link contains `relay.example.com`. A link still
naming `relay.paseo.sh` means `daemon.relay.endpoint` did not take (a foreground override beating the
file, or a different home — `PASEO_HOME`).

## Verifying the cluster side

```bash
kubectl -n paseo-relay get pods,svc,httproute          # pod 1/1 Running, route Accepted
curl -sS https://relay.example.com/ready               # {"status":"ready"} (200)
kubectl -n paseo-relay logs deploy/paseo-relay | tail # session handshakes, rejects
mise run vmq 'paseo_relay_active_websockets'          # after the first client connects
```

A `200` on `/ready` means the node accepts new work. `503 {"status":"unready"}` means one of:
draining, below the configured cluster floor, the capacity ledger not answering, a memory-pressure
episode, or the WebSocket ceiling being full.

## Upgrading (image `latest`)

There is no version to bump, so an upgrade is a deliberate restart that pulls the current `latest`:

```bash
kubectl -n paseo-relay rollout restart deploy/paseo-relay
kubectl -n paseo-relay rollout status  deploy/paseo-relay
curl -sS https://relay.example.com/ready
```

Every live session drops once and both ends reconnect on their own (bounded backoff). Expect a
few seconds of "reconnecting" in the clients — not a lost turn: the daemon keeps running agents
regardless of whether a client is attached.

If the new build is bad, restart onto a known-good immutable tag instead of `latest` for that pod:

```bash
kubectl -n paseo-relay set image deploy/paseo-relay \
  app=ghcr.io/getpaseo/paseo-relay:sha-74de39d0498525436fababc49868ddebac6f8d2e
```

(Flux will revert `set image` on the next reconcile — commit the tag into
`apps/paseo-relay/helmrelease.yaml` instead if the rollback has to outlive one reconcile.)

## Troubleshooting

| Symptom | Likely cause | What to look at |
| --- | --- | --- |
| `/ready` 503 | draining / memory pressure / capacity ledger | `paseo_relay_system_memory_available_bytes`, `paseo_relay_oom_floor_bytes`, pod events |
| Client connects then everything freezes | an intermediary buffering or a too-short idle timeout | Cloudflare and Envoy are the only hops; the route sets no timeout, so look at the tunnel first |
| Sessions die after a long idle | an idle timeout outside this repo (Cloudflare) | compare a `kubectl port-forward` to the pod (bypassing the edge) — if that stays up, the edge is the cause |
| Close code `1013` | delivery deadline or memory pressure | `paseo_relay_oom_*`, `PASEO_RELAY_INGRESS_BUDGET_BYTES` vs the 512Mi limit |
| Close code `1008` | invalid handshake key (malformed hello) | the client build; the relay refuses a non-canonical X25519 key |
| Clients cannot find the daemon at all | the daemon's offer still names `relay.paseo.sh` | the sanity check above |
| Pod OOMKilled | the 512Mi limit is below what the sessions hold | raise the limit **and** the ingress budget together, or lower the budget |

`/metrics` is reachable publicly on `relay.example.com` (one listener, no per-path auth). The families
exposed are counters and gauges about connections, memory and delivery — never session content, which
the relay cannot read anyway (ADR-0048 records the exposure as accepted).

## Removing the app

Per the App Registry runbook (both rendered objects carry prune-disabled markers):

```bash
# delete the row from clusters/home/app-registry.yaml first, commit, then:
yes | flux delete kustomization paseo-relay -n flux-system
kubectl delete ns paseo-relay
# and on each daemon: back to the default relay (or disable it)
```

No PVC and no PV exist, so removal leaves no data behind — but every paired client stops reaching
its daemon until it re-pairs through another transport.
