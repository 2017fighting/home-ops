# Bifrost: a published gateway whose provider catalog lives in the database

Status: **Superseded by [ADR-0040](0040-magpie-replaces-bifrost.md)** (2026-11-23, #336) — bifrost
never acquired a provider or a client, so it was retired unlaunched and magpie took its place.
Kept as history: D1's argument (a runtime-mutable catalog defeats the GitOps default for the
cluster's most-rotated credential) is the reasoning ADR-0040 inherits, and D2's `native` class
moved to the new app unchanged.

Originally: Accepted (2026-11-18). Follows **ADR-0036**, which retired omniroute as "a model
gateway about to be replaced (bifrost)" and left nothing here to replace it with yet.
Relates to **ADR-0020** (Gate Class — this is its first `native` app with a management
surface, not just a data surface) and **ADR-0016**/**ADR-0026** for the conventions every
app still follows.

## The problem

Bifrost (maximhq/bifrost v2.5.1) is an OpenAI-compatible AI gateway with its own dashboard,
a virtual-key governance layer, request logging and an MCP surface. Two things about it do
not fit this repo's defaults, and both are load-bearing:

1. **Its configuration is mutable at runtime.** Providers, API keys, virtual keys, budgets
   and routing rules are edited in the dashboard and persisted in the config store. The
   obvious GitOps answer — put `config.json` in git with `source_of_truth: "config.json"`
   and reference keys as `env.` — turns every provider-key rotation into an edit, a SOPS
   re-encrypt, a commit, a push and a reconcile. Rotating a provider key is the single most
   frequent operation this app has (it is why the app exists), so that answer optimises the
   wrong axis.
2. **Its two auth planes cannot be answered by a browser prompt.** Inference takes a
   virtual key (`x-bf-vk: sk-bf-…` / `Authorization: Bearer`), the dashboard takes an admin
   username+password, and OSS has no OIDC/SSO of its own (that page is a "Coming soon" stub;
   SSO, RBAC and clustering are Enterprise). An Authelia ext-auth gate in front of the
   hostname would therefore break every machine client — the reason the app is deployed.

## The decision

**D1 — the config store owns the provider catalog; git owns the plumbing.** `config.json`
in `apps/bifrost/configmap.yaml` declares only `client`, `config_store` and `logs_store`
plus the `encryption_key`/`setup_token` `env.` references, with
`"source_of_truth": "config.json"`. Because bifrost's strict mode makes a **present**
section authoritative and leaves an **absent** section untouched, omitting `providers`,
`governance` and `mcp` is what hands those three to the database: edited in the dashboard,
surviving restarts and reconciles, never reverted by a commit. Adding one of those sections
later would silently reclaim it (and prune whatever the dashboard created in it).

Consequences that follow from D1, and are not optional:

- **`BIFROST_ENCRYPTION_KEY` becomes the only copy of the decrypting material** for every
  provider key at rest. It lives in `apps/bifrost/bifrost-secret.sops.yaml` and nowhere
  else: CNPG backups carry the ciphertext, not the key, and bifrost's own schema says a
  changed key requires cleaning the database. Treat losing it as losing every stored
  provider credential.
- **The admin account is created from `BIFROST_SETUP_TOKEN`**, also in that SOPS file, and
  its password lands encrypted in the config store rather than in git. The token stays in
  the secret as break-glass: it is what authorizes re-enabling auth if the password is lost.
- **The dashboard is a first-class configuration surface** — the one place in this cluster
  where that is true by design. `config.json` is still authoritative for anything it names,
  so the client switches (inference auth, logging, retention) and both stores stay git-owned.

**D2 — `edge: native`, i.e. published with no ext-auth gate.** The App Registry row's class
is the whole wiring: Authelia bypasses the hostname and Terraform derives a Cloudflare
Access bypass plus a WAF skip from the same row. Bifrost's own admin password is the only
thing in front of `/api` from the internet; `/v1/*` is protected by
`client.enforce_auth_on_inference: true` plus virtual keys.

## Considered options

- **Providers in `config.json` via `env.` references** (the default GitOps shape). Rejected
  as the primary axis of friction: every key rotation is a commit, and the catalog's natural
  edit surface — a dashboard that shows spend, latency and failures per key — becomes a
  read-only view. Kept as the escape hatch: naming `providers` in the file reclaims it.
- **`source_of_truth: "split"`** (the default: hash-merge, never prune). Rejected because it
  makes the running config match neither git nor what was clicked, for the sections we DO
  want enforced.
- **`edge: gated`** (Authelia ext-auth). Rejected: it cannot be answered by a machine client,
  so it breaks the gateway's only real consumers. The hybrid — bypass the hostname but add an
  Authelia rule scoped to `resources: ['^/api/.*']` at one_factor — was considered and
  rejected for now: `resources:`-scoped rules exist nowhere else in this repo's one policy
  table, and the dashboard would become a two-login surface. Revisit if an admin password is
  ever suspected of leaking.
- **SQLite for one or both stores** (the vendor chart's default). Rejected: it pins the
  deployment to one process, wants a writable `/app/data` for an app that otherwise needs no
  persistence, and puts the log DB outside the CNPG backup path. Both stores are postgres in
  the single `pg-bifrost` database, so one Role-Password Mirror covers both.
- **The vendor Helm chart.** Rejected: a second chart style in a repo whose 26 apps all use
  the fleet-wide app-template `chartRef`, and it renders its own StatefulSet/PVC shapes.
- **MCP in the first deploy.** Deferred, not rejected: `/mcp` and `/v1/mcp` are OSS and one
  commit away, but there is no upstream MCP server to aggregate yet and `client.bifrost_url`
  is only needed once there is.

## Consequences

- The gateway runs **one replica**, enforced by the engine rather than by preference: OSS
  bifrost does not sync config between processes (clustering is Enterprise), so a second pod
  would answer from a stale view of the store.
- The log store persists prompt/response content for 30 days in the cluster's DB
  (`client.log_retention_days` + `logs_store.retention_days`, both set — the dashboard reads
  the first, the cleaner the second). Size is bounded by retention, not by volume management.
- **No liveness probe**: `/health` 503s when the config store, log store or vector store is
  unreachable, so it drives readiness only — a CNPG blip removes the pod from the Service
  instead of restarting a gateway that is merely unable to reach its own state.
- `timeouts.request: 0s` on the HTTPRoute is the first route-level timeout in the repo: Envoy
  Gateway's default 15s route timeout would cut every token stream at 15 seconds.
- **No metrics scrape**, measured rather than assumed: OSS `/metrics` sits behind the dashboard
  auth middleware and accepts only HTTP Basic with the admin credential (API keys for it are
  Enterprise), so vmagent gets a 401. The admin credential is DB-owned under D1, so there is no
  git-owned credential to scrape with — `whitelisted_routes: ["/metrics"]` would exempt it, but
  that publishes provider/model/usage series on a WAF-skipped hostname. Revisit if the admin
  ever moves into SOPS, or if Enterprise identity lands.
- **The first boot restarted twice**, and that is the expected shape rather than a fault: the
  app pod came up while the `Database` CR was still failing on `role "bifrost" does not exist`,
  so it hit `database "bifrost" does not exist` and exited 1 until CNPG created the role and
  the database. A registry `deps` entry orders Kustomizations, not a CR's own reconcile, so the
  race is possible on any first deploy of an app that needs a fresh database; it self-heals in
  under a minute.
- Recovery order after a database restore: restore CNPG, then confirm the encryption key in
  `bifrost-secret` matches the one the restored ciphertext was written with. A restore from
  before a provider key was added simply has fewer providers — that state is in the DB, not
  in git, which is the cost D1 accepts.
