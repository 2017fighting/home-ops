# magpie replaces bifrost: a page-and-gateway app on one port, pinned by digest

Status: Accepted (2026-11-23). Issue **#336**. Supersedes **ADR-0037** (bifrost), the app that
was deployed 2026-11-18 to replace the omniroute ADR-0036 retired and then never acquired a
provider or a client. Inherits ADR-0037's D2 verbatim (a published gateway is `native`), and
relates to **ADR-0020** (Gate Class), **ADR-0016** (the namespace this leaves behind) and
**ADR-0026** (image pins written as upstream names).

**D3 is superseded by [ADR-0046](0046-magpie-rolling-upgrade-on-an-rwx-volume.md) (2026-11-26).** Its
premise — that upstream's zero-drop rollout could not be expressed here because it needs a
`podAffinity` #217 forbids — held only for a ReadWriteOnce claim: `truenas-nfs-retain` serves RWX, and
upstream leaves the affinity out on such a volume. The rest of this ADR stands, and its D3 text is
kept as written, as the record of a decision whose premise failed.

## The problem

The cluster has had no working model gateway since 2026-11-18. ADR-0037 built bifrost to be
one, and got the hard part right — its reasoning about a runtime-mutable provider catalog, and
about `native` being the only viable Gate Class for a gateway — but the app never got a
provider key or a caller. What it did get was a live row, a route, a derived Cloudflare WAF
skip, a cnpg database with its own role and backup footprint, an Authelia bypass entry and an
ADR documenting a gateway nobody used. Keeping it costs more than removing it, and removing it
is safe precisely because nothing was ever inside it.

magpie (`ghcr.io/yetone/magpie`) is the app that takes the job: an OpenAI-compatible front
door for `vider/model` (`/v1/chat/completions`, `/v1/responses`, `/v1/messages`,
`/v1beta/models/…`), a browser page for providers, gateway keys, routing groups, usage and
subscription sign-ins, and MCP servers — with **all state in a volume and no database**. Three
of its properties are decisions for this repo rather than defaults of the app.

## The decision

**D1 — `edge: native`, and the registry row is the whole wiring.** The page is gated by
`MAGPIE_WEB_KEY` (the `?k=` link becomes a cookie, 400 days), inference by gateway keys
(`sk-magpie-key-…`, presented as `Authorization: Bearer` or `x-api-key`). No client that calls
`/v1` can answer an Authelia prompt, so `gated` would break the only consumers the app exists
for — ADR-0037's argument, unchanged. The one thing said here that ADR-0037 could not say is
what the page's gate actually is: a bearer URL, not a password form, so it is only as private
as the channel that carried it. That is why `MAGPIE_WEB_KEY` lives in
`apps/magpie/magpie-secret.sops.yaml` (rotatable by `sops edit` + the reloader) instead of
being generated per boot and read out of `kubectl logs`, and why the row inherits bifrost's
Authelia bypass line rather than adding one.

**D2 — one published port: 3430.** Upstream's page port answers the gateway's client routes as
well (`/v1/…`, `/v1beta/…`, `/mcp/…`), so `magpie web --addr 0.0.0.0:3430 --no-open` plus one
Service port plus one HTTPRoute serves the page at `/` and the agents at `/v1` under one
hostname. `MAGPIE_ADDR` keeps the image's `0.0.0.0:3425` for the gateway the same process runs
beside the page: that is the address `magpie healthcheck` asks — from inside the container,
where no key is needed — which is what makes the probe `exec: [/magpie, healthcheck]` and not
an `httpGet` (an httpGet arrives from outside the container and gets 401).
`MAGPIE_TRUST_PROXY` is deliberately unset: this edge does not authenticate its clients, so a
request arriving with a forwarding header must be judged as one from another machine.

**D3 — `Recreate` instead of upstream's zero-drop rollout, and the outage written down.**
`/config` is the app — providers, gateway keys, routing, sign-ins, plugins, usage, all files —
so it is a 20Gi `truenas-nfs-retain` PVC and losing it means re-doing the deployment. Upstream
recommends a rolling update on that ReadWriteOnce volume: `maxSurge: 1`, `maxUnavailable: 0`,
and a required `podAffinity` that puts the new pod on the old pod's node so both can mount it.
This repo forbids hand-rolled `defaultPodOptions.affinity` (scheduling is resource limits alone,
#217), so the choice is between a zero-drop rollout nobody can express and an honest
`strategy: Recreate` — the shape every other stateful app here already uses. The drain makes it
survivable rather than merely declared: `terminationGracePeriodSeconds: 30` is MAGPIE_DRAIN's
in-pod default of 20s plus 10s to save state, and it is the pair to raise together if a long
agent turn ever needs more.

**D4 — the pin is `daily@sha256:…`.** magpie publishes `0.1.N` per release and re-points three
floating tags at them: `latest`, `daily` and `stable`. A bare `daily` with `pullPolicy: Always`
would let the running version change without git saying so — the silent-ageing failure
CONTEXT.md's **Version Signal** names. `daily@sha256:…` gives Renovate something to watch
(helm-values, digest updates) while keeping the version in the digest graph, and `IfNotPresent`
keeps a reconcile from re-pulling. Upgrades are merges of Renovate's PRs, or one `sops`-free
two-line edit.

## Considered options

- **Keep bifrost and configure it.** Rejected by the operator: it never ran a request. Its
  D1 apparatus (a DB-owned provider catalog, an encryption key that is the only copy of the
  decrypting material) is the right answer for a gateway that is in use, and 100% overhead for
  one that is not.
- **LAN/VPN-only magpie (`edge:` unset, no HTTPRoute).** Rejected: the app's value is calling
  it from a laptop or phone away from home, and every caller still needs a gateway key either
  way — the public path adds a WAF-skipped hostname, not an unauthenticated one.
- **Cloudflare Access in front, with service tokens for the machine clients.** Rejected for
  now: no app here has ever done it, so it would be a new Terraform shape plus an Access client
  on every agent, for a gate magpie already has. Revisit if a leaked `MAGPIE_WEB_KEY` is ever
  suspected.
- **Publish both 3425 and 3430.** Rejected: 3430 already answers every route 3425 does for a
  caller outside the pod, so the second port would only be a second way in.
- **`stable` or an immutable `0.1.N` tag instead of `daily`.** Rejected as the default because
  the point of this deployment is to track a fast-moving upstream; `stable` is one word away in
  the same line, and an immutable tag is what the Daily channel will hand back if it ever needs
  to stand still.
- **`readOnlyRootFilesystem: true` + a `/tmp` emptyDir** (bifrost's posture). Rejected: the
  image keeps a terminal, and downloads Bun, uv's Python, the Claude Code build and the Grok CLI
  at first use through vendors' `curl … | bash` installers. Those are expected under `/config`,
  but a read-only root bets the pod on that being the whole story, and the losing state is a
  CrashLoop inside an installer.

## Consequences

- **No liveness probe**, for a different reason than bifrost's: SIGTERM makes `GET /` answer 503
  at once so readiness pulls the pod out of the Service before the drain, and a liveness probe
  on the same endpoint would read that 503 as a failure. There is no external dependency to
  watch either — the app has no database.
- **No `infra-database-cluster` / `reflector` dep and no Database CR**: the whole
  Role-Password-Mirror apparatus ADR-0037 built for bifrost has no counterpart here.
- **`timeouts.request: 0s`** moves with the app: Envoy Gateway's 15s default route timeout
  would cut every token stream an agent opens.
- **The `?k=` link is the operational credential.** There is no browser on the box to copy it
  from, so it is read out with
  `sops -d apps/magpie/magpie-secret.sops.yaml | yq -r .stringData.MAGPIE_WEB_KEY` and opened
  as `https://magpie.example.com/?k=<value>`; rotating it signs every browser out.
- **bifrost is removed in the same change**: `apps/bifrost/`, its registry row, `pg-bifrost`,
  `role-password-bifrost.sops.yaml`, the `managed.roles` entry, the two `cnpg-cluster`
  kustomization lines and the Authelia bypass line. Its database is empty, so nothing is
  exported; `BIFROST_ENCRYPTION_KEY` is deleted with the app and the ciphertext it protected
  goes with the database.
- **The rendered Namespace and Kustomization survive the row** (both carry the prune markers),
  so removal is the ADR-0016 runbook: `flux delete kustomization bifrost -n flux-system`, then
  `kubectl delete ns bifrost`. `mise run ns-audit` reports that class when it is forgotten.
- **One fewer database** (13 → 12) and one more app (26 → 27): the app count nets out, the
  `pg-*` set does not, so the lint golden line changes in this same commit.
