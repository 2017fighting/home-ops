# App foundation — scheduling + shared redis/cnpg + authelia SSO

Status: Approved (2026-07-09) Builds on: [storage foundation](./2026-07-09-storage-foundation-design.md) (per-app datasets, SOPS+age) Related: [ADR-0003](../../adr/0003-big-bang-cutover.md) (big-bang cutover), [ADR-0002](../../adr/0002-traefik-v3-gateway-api-mode.md) (Traefik v3 Gateway API), [CONTEXT.md](../../../CONTEXT.md) (Workload Profiles)

## Goal

Stand up the shared-service + scheduling + SSO layer that every migrated app depends on, so that the big-bang cutover (ADR-0003) can proceed app-by-app with no further infrastructure blockers. After this spec is implemented, a migrated app has: a node to schedule on (proxy/no-proxy), a shared Postgres + shared Valkey to consolidate onto, and forward-auth SSO via authelia — all wired through SOPS-encrypted secrets.

**Scope is the foundation only.** No catalog app (qbt, gitea, outline, …) is migrated here; those are subsequent specs. GPU apps (emby, immich) stay on the old cluster per ADR-0003. `new-api` is decommissioned and not migrated.

## Decisions (from brainstorm, 2026-07-09)

| Decision | Choice | Why |
| --- | --- | --- |
| Stateful-data strategy | **All shared** — consolidate every SQL/cache app onto shared cnpg + redis | User chose consolidation: fewest stateful pods, centralized backup/snapshots, single substrate to operate. |
| `new-api` | **Dropped** (decommissioned) | Not in use; removes the old redis db3 collision and the MySQL-only-SQLite exception. |
| no-proxy node | **Reuse home-cp-2 (192.168.9.12)** as the no-proxy node | Avoids adding a 4th VM; router MAC-filter already in place. |
| Colocation mitigation | Resource limits + Cilium bandwidth policy on qbt/hath | cp-2 runs control-plane + no-proxy apps; caps prevent download traffic starving etcd. |
| squid | **Dropped** from the foundation | Never deployed on the old cluster; no-proxy is now node-based. Reinstate later only if proxy-app egress filtering is wanted. |
| authelia SSO mode | **Forward-auth only**; OIDC provider deferred | Old cluster provisioned OIDC but registered zero clients; YAGNI. |
| redis | **Valkey + auth** (bitnami chart, no operator) | Replaces the stale no-auth OT-Kit chart; auth fixes a latent issue. |
| cnpg instances | **Single instance** (HA deferred) | Matches old cluster; YAGNI for a homelab. HA is awkward on 3 nodes with one tainted. |
| cnpg storage | **NFS now, iSCSI as contingency** | NFS matches the existing foundation; if WAL/data corruption appears, switch to `truenas-iscsi-retain` (node DaemonSet already mounts iscsi-dir/modules as DirectoryOrCreate). |
| cnpg image | **vectorchord-enabled** (for immich's pgvector/vchord) | Honors all-shared; immich keeps its vector DB on the shared cluster. Verify the image is current; fallback is immich's bundled pg. |
| Namespace | **`database`** for redis+cnpg (was kube-system) | Cleaner separation; apps are rewritten for SOPS anyway so connection strings update. |
| Node labels | Keep old scheme (`proxy`, `priority`) + add a cp-2 **taint** | Minimal per-app rewrite; taint enforces no-proxy isolation (old cluster was advisory only). |

## Architecture

Four components, split across terraform (node-level) and Flux (cluster-level):

| Component | Lives in | Namespace | Depends on |
| --- | --- | --- | --- |
| Node labels + taint | `terraform/` (Talos machineconfig) | — | router MAC-filter (done) |
| redis (Valkey) | `infrastructure/database/redis/` | `database` | truenas-nfs-retain, SOPS |
| cnpg (Postgres) | `infrastructure/database/cnpg/` | `database` | truenas-nfs-retain, VolumeSnapshotClass, SOPS |
| authelia | `apps/authelia/` | `authelia` | redis, cnpg, SOPS, Traefik |

All secrets flow through the existing SOPS+age (`sops-age` Secret in `flux-system`, `.sops.yaml` at repo root). The `infra-database` and `authelia` Kustomizations carry `spec.decryption: {provider: sops, secretRef: sops-age}`.

## Components

### 1. Scheduling model (node labels + taint)

- **Talos `machine.nodeLabels`** in the terraform machineconfigs:
  - cp-0, cp-1 → `proxy=true`, `priority=normal`
  - cp-2 → `proxy=false`, `priority=low`
- **Taint** on cp-2: `proxy=false:NoSchedule` (via Talos kubelet `--register-with-taints`, or a post-boot one-shot — exact method verified at implementation time for Talos v1.13). Keeps general workloads off cp-2; control-plane static pods and DaemonSets (Cilium, truenas-csi) are unaffected (DaemonSets tolerate).
- **no-proxy apps** (qbt, qbt-private, hath, lancache): `nodeSelector: {proxy: "false"}` + toleration; qbt keeps `hostNetwork: true`.
- **general apps**: `nodeSelector: {proxy: "true", priority: "normal"}` → cp-0/cp-1.
- **Prerequisite (operator, DONE 2026-07-09):** router MAC-filters cp-2 (192.168.9.12) for direct internet, preserving LAN access (etcd peer sync, TrueNAS). Verified cp-2 still `Ready` post-change.
- **Colocation mitigation:** resource limits (qbt/hath ~2 CPU / 4Gi) + a Cilium `CiliumBandwidthPolicy` capping their egress, so they cannot starve etcd on cp-2.

### 2. Shared redis (Valkey)

- HelmRelease `redis` in `infrastructure/database/redis/`, ns `database`, via **bitnami/valkey** chart (maintained; replaces stale OT-Kit). Single primary (HA deferred).
- **Auth enabled** — password in SOPS Secret `redis-secret` (old cluster had none).
- Persistence: `truenas-nfs-retain` PVC. Service: `redis.database.svc:6379`.
- **db-index plan** (new-api dropped, no collisions): authelia=1, outline=2, immich=3.

### 3. Shared cnpg (Postgres)

- **cloudnative-pg** operator (pinned current chart) + a `Cluster` `pg-cluster` CR, ns `database`. Postgres 17, single instance.
- **Image:** vectorchord-enabled (so immich gets pgvector/vchord extensions). ⚠️ Verify `272567571/cnpg-postgres-vectorchord` is current; if stale, fallback is immich using its **bundled** pg (a controlled deviation from all-shared, immich only).
- **Storage:** `truenas-nfs-retain` for data. **Contingency:** if WAL/data issues appear, add a `truenas-iscsi-retain` StorageClass and repoint the Cluster (node DaemonSet iscsi mounts already present as DirectoryOrCreate).
- **Backups (improvement over old's `enabled: false`):** scheduled VolumeSnapshots via the existing `truenas-csi` VolumeSnapshotClass.
- **Per-app `Database` CRs + roles:** gitea, outline, immich, authelia, vaultwarden (+ others as they consolidate; `litellm` and `new-api` are decommissioned and not migrated). Role passwords in SOPS Secrets (`<app>-role-password`).
- Service: `pg-cluster-rw.database.svc:5432` (apps connect to the `-rw` ClusterIP).

### 4. authelia (SSO)

- HelmRelease in `apps/authelia/`, ns `authelia` with `kustomize.toolkit.fluxcd.io/prune: disabled`. Uses the existing bjw-s `app-template` OCIRepository.
- **Image pinned** to a `v4.39.x` tag (old ran `:latest`).
- **Auth backend:** file provider — migrate `users_database.yml` (argon2id hash for `zhao`), mounted readOnly from a ConfigMap. Caveat preserved: Web-UI password changes don't persist; edit ConfigMap + roll.
- **Session:** redis `redis.database.svc:6379` db 1; `session.secret` via SOPS.
- **Storage:** postgres `pg-cluster-rw.database.svc:5432`, db/role `authelia`, password via the cnpg role-password SOPS Secret; `storage.encryption_key` via SOPS.
- **Notifier:** SMTP `smtp.qiye.aliyun.com:465`, password via SOPS. `jwt_secret` via SOPS.
- **OIDC deferred** — no `hmac_secret`/JWK provisioned. Pure forward-auth SSO.
- **access_control:** migrate rules — `default_policy: deny`; `traefik.example.com` → two_factor; LAN sidecars → bypass; fallback `*.example.com` → one_factor.
- **Ingress:** Gateway API `HTTPRoute`, host `authelia.example.com`, attaches to the existing Traefik Gateway in `networking` (TLS terminates at the Gateway via the wildcard `wildcard-raenzo-com-tls`).
- **Forward-auth:** a Traefik `Middleware` `authelia-forward-auth` (forwardAuth → authelia's `/verify`) in `apps/authelia/`. Protected apps' `HTTPRoute`s reference it via an `ExtensionRef` filter. ⚠️ Verify Traefik v3.7's Gateway API provider supports `ExtensionRef`→Middleware (expected; known Traefik feature) — fallback is a Gateway-level SecurityPolicy.
- **Probes enabled** (startup + readiness via authelia's health endpoint — old had them disabled).

## Secret & data flow

```
existing sops-age keypair (flux-system Secret + .sops.yaml)
  │
  ├─ redis password         → redis-secret.sops.yaml
  ├─ cnpg role passwords    → <app>-role-password.sops.yaml (one per app DB)
  └─ authelia secrets       → authelia-secret.sops.yaml
        (jwt_secret, session.secret, storage.encryption_key,
         smtp password, postgres password)

infra-database + authelia Kustomizations carry spec.decryption {sops, sops-age}
  → Flux decrypts → pods read secrets from env/secret refs
  → no credential is committed in plaintext
```

**Regenerated fresh** (new cluster, new random values): `jwt_secret`, `session.secret`, `storage.encryption_key`, redis password, cnpg role passwords. **Migrated** (external value, re-encrypted): the SMTP password (Aliyun account credential). No value is copied in plaintext.

## Flux chain

```
infra-sources ─► snapshot-controller ─► storage ─► infra-database ─► authelia ─► selfhost-apps
                                                   (redis + cnpg)
```

- `infra-database` (path `./infrastructure/database`) — depends on `storage` (needs `truenas-nfs-retain` + SOPS); carries `spec.decryption`.
- `authelia` (path `./apps/authelia`) — depends on `infra-database` **and** `traefik-config` (needs redis+cnpg up, and the Traefik Gateway/Middleware CRDs); carries `spec.decryption`.

(The ingress chain `infra-sources → gateway-api-crds / cert-manager → cluster-issuers → traefik → traefik-config` runs in parallel, already deployed.)

## File layout

```
terraform/                                        # machine.nodeLabels + cp-2 taint (edited machineconfigs)
infrastructure/
  database/
    namespace.yaml                                # `database` namespace
    kustomization.yaml
    redis/
      helmrelease.yaml                            # bitnami/valkey, auth, truenas-nfs-retain PVC
      redis-secret.sops.yaml                      # SOPS password
    cnpg/
      helmrelease.yaml                            # cloudnative-pg operator (pinned)
      cluster.yaml                                # Cluster pg-cluster CR (pg17, vectorchord image, NFS, snapshots)
      role-password-<app>.sops.yaml               # SOPS basic-auth Secret per app DB
      pg-<app>.yaml                               # Database CR per app (gitea/outline/immich/authelia/litellm/vaultwarden/…)
apps/
  authelia/
    namespace.yaml                                # authelia ns, prune: disabled
    helmrelease.yaml                              # app-template, pinned v4.39.x
    configmap.yaml                                # configuration.yml + users_database.yml (non-secret)
    authelia-secret.sops.yaml                     # SOPS: jwt/session/encryption_key/smtp/pg-password
    middleware-forward-auth.yaml                  # Traefik Middleware (forwardAuth → /verify)
clusters/home/main.yaml                           # +infra-database, +authelia Kustomizations
docs/superpowers/specs/2026-07-09-app-foundation-design.md   # this file
```

## Prerequisites (operator)

1. **Router MAC-filter on cp-2 (192.168.9.12)** — DONE (2026-07-09). Direct internet preserved alongside LAN.
2. **Talos machineconfig edit** — `machine.nodeLabels` + cp-2 taint applied via `terraform apply` (out-of-band from Flux). This is the one terraform-side change; everything else is Flux.
3. **Existing storage foundation** — `truenas-nfs-retain` StorageClass, `truenas-csi` VolumeSnapshotClass, and SOPS+age must be reconciled (they are, per the storage-foundation spec).

## Verification (definition of done = proven, not just applied)

1. **Scheduling**: a `proxy:false` test pod lands on cp-2; a `proxy:true` pod lands on cp-0/cp-1; a plain pod does **not** land on cp-2 (taint enforced). Cilium + truenas-csi DaemonSets still run on cp-2.
2. **redis**: `valkey-cli -a <pass> ping` returns PONG from a shell pod in `database`; the SOPS password decrypted correctly.
3. **cnpg**: `Cluster pg-cluster` reaches `Ready`; `psql` connects from a temp pod; a test `Database` CR creates its DB + role; a scheduled VolumeSnapshot completes `readyToUse=true`.
4. **authelia**: `curl https://authelia.example.com/api/health` returns OK; login as `zhao` succeeds; the forward-auth Middleware redirects an unauthenticated request to authelia's login page.
5. **End-to-end SSO**: a protected test app (e.g. `whoami`) behind `authelia-forward-auth` → unauthenticated → redirect to authelia → authenticated → request passes through. Imperative test, not a committed resource.
6. **SOPS**: no plaintext secret in the repo (`grep -r` for known secret keys finds only `*.sops.yaml` files).

## Risks & consequences

- **cp-2 control-plane colocation** with qbt/hath (hostNetwork, high bandwidth) — mitigated by resource limits + Cilium bandwidth policy; documented trade-off (old cluster isolated these on a separate node).
- **cnpg-on-NFS for WAL** — known smell; iSCSI-block is the documented contingency (StorageClass swap + data migration).
- **vectorchord custom image** may be stale — verify currency; fallback is immich's bundled pg (deviates from all-shared for immich only).
- **Gateway API forward-auth via `ExtensionRef`** — verify Traefik v3.7 supports it; fallback is a Gateway-level SecurityPolicy. The SSO pattern depends on this mapping.
- **TLS cross-namespace** — authelia's HTTPRoute (ns `authelia`) attaches to the Gateway (ns `networking`); verify the Gateway's `allowedRoutes` accepts cross-namespace HTTPRoutes (likely already the case for the wildcard cert setup).
- **`database` namespace choice** — connection strings change from `*.kube-system.svc` to `*.database.svc`; apps are rewritten for SOPS anyway, so this is a one-time update per migrated app.

## Out of scope

- **Per-app DB data migration** (pg_dump from old cnpg → restore to new) — happens in each app's migration spec or the cutover runbook. The foundation stands up the **empty** shared services; authelia starts with its migrated `users_database.yml` but fresh session/storage state.
- The catalog apps themselves (qbt, gitea, outline, immich, vaultwarden, …) — subsequent specs.
- The big-bang DNS cutover — separate spec/operation (ADR-0003).
- squid, OIDC provider, cnpg/redis HA, iSCSI-block migration (contingency only).
- GPU apps (emby, immich-GPU) — stay on the old cluster per ADR-0003.
