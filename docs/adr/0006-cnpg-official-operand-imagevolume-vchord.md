# CNPG operand: official image + imageVolume vchord (retire the self-built vectorchord image)

Status: Accepted (2026-09-08)

The shared `pg-cluster`'s operand image was self-built (`docker.io/272567571/cnpg-postgres-vectorchord:17-minimal-bookworm-vc0.4.3`): PostgreSQL 17 with VectorChord 0.4.3 baked in, mirroring tensorchord's all-in-one images. It exists solely because immich needs vector search; every PG patch meant a rebuild, and a custom Renovate regex manager existed just to version its tag. Meanwhile upstream immich-charts migrated its reference CNPG deployment away from all-in-one images to CloudNativePG's **imageVolume extension** mechanism (`spec.extensions[].image.reference` mounting a scratch image alongside the official operand), and CNPG 1.30 supports it in-cluster.

## Considered Options

- **Official operand + `vchord-scratch` via `spec.extensions` (chosen)** — `ghcr.io/cloudnative-pg/postgresql:18-standard-bookworm` + `ghcr.io/tensorchord/vchord-scratch:pg18-v1.1.1`. This is the supply chain both CNPG and immich-charts are converging on; vchord upgrades become a tag bump, never a rebuild. Costs accepted below (K8s alpha gate, PG major upgrade).
- **tensorchord official all-in-one (`cloudnative-vectorchord:17-1.1.1`)** — zero new prerequisites (no gate, no PG18, no major upgrade): would have been the minimal move. Rejected: upstream immich-charts just abandoned this shape, PG×vchord versions stay coupled in one tag, and it is not CNPG's blessed mechanism.
- **Dedicated `immich-database` cluster (immich-charts local parity)** — rejected: a second postgres instance and a second DB-secret topology (the auto-generated `<cluster>-app` secret) would fork the Role-Password Mirror model for exactly one app; the vector need does not justify a cluster of its own.
- **trixie operand (upstream parity)** — rejected: CNPG's offline in-place `pg_upgrade` only supports same-OS-distro image pairs, and we came from bookworm. `vchord-scratch` is itself built `FROM postgres:18-bookworm` (same glibc), so `18-standard-bookworm` is the natural pairing and keeps the in-place upgrade path. A future distro hop stays possible via blue-green; it is not forced today.

## Decision and key facts

- **PG 17.6 → 18 in-place** (`pg_upgrade --link`, offline minutes). Prereqs verified live: 17.6 ≥ 17.6 (the 17.0–17.5 `max_slot_wal_keep_size` bug does not apply; parameter already `-1`), and `.status.pgDataImageInfo` recorded so the upgrade Job gets an initContainer with the old image (which also satisfies the old server's `shared_preload_libraries=vchord` during the upgrade).
- **vchord 0.4.3 → 1.1.1 via drop + re-create, not the SQL chain.** The deb ships a full `0.4.3→…→1.1.1` upgrade chain, but no pg17 scratch image exists to carry 0.4.3 across the pg_upgrade, and immich re-indexes either way (506 assets → minutes). Sequence: remove the vchord row from `pg-immich` (Database CR), `DROP EXTENSION vchord CASCADE`, upgrade, re-add the row (Database CR creates 1.1.1), then immich's _Re-index clips_.
- **`postgresGID` stays 999 (amended at cutover).** The plan was to drop the 999 (the custom image's own group) and return to the default 26 — the cnpg webhook blocked it: `spec.postgresGID` is an immutable field (`GID is an immutable field in the spec`), caught by flux's server-side dry-run after kubectl's own server dry-run had passed it. Changing it would require recreating the cluster, which the migration does not justify. 999 is a harmless pod-level fsGroup number (uid stays 26); the official image runs fine under it and the existing PGDATA is already owned by 999. Reset to 26 only at a future cluster recreation (blue-green / restore).
- **`standard` flavor ships pgvector** (bake definition: pgaudit + pgvector + pg-failover-slots), which covers every extension the 13 databases actually use (vector: immich + multica; cube/earthdistance/pg_trgm/unaccent/uuid-ossp/pgcrypto: contrib). Only vchord needs the extension volume.
- **K8s `ImageVolume` alpha gate** is required on kubelet AND kube-apiserver at 1.33/1.34 (default-on from 1.35): `machine.kubelet.featureGates` + `cluster.apiServer.featureGates` in the Talos template, applied to live nodes at cutover. **TODO at k8s 1.35: remove both.**
- **Extension image references bypass the Kyverno registry rewrite** (they are volume refs inside a Cluster CR, not pod images seen at admission) — mirrored harbor names must be written literally: `harbor.example.com:8443/ghcr/…`, digest-pinned (Harbor's ghcr proxy has served stale tags before; see the immich digest-pin precedent).

## Consequences

- The self-built image and its Renovate regex manager are retired; two upstream images (operand + scratch) are digest-pinned instead, Renovate bumping digests through `registryAliases`.
- `shared_preload_libraries: vchord` is unchanged — valid on both sides of the upgrade (old server: 0.4.3 from the old image; new server: 1.1.1 from the mounted scratch at `$libdir`).
- Post-upgrade chores (one-off): `ALTER EXTENSION vector UPDATE` (immich, multica), `ANALYZE` (pg_upgrade does not carry planner statistics), immich _Re-index clips_, then a fresh truenas-csi snapshot as the new backup baseline.
- Rollback while off-plan: reverting `imageName` in git makes the operator delete the failed upgrade Job and restart on the old version (documented CNPG behavior; the pre-upgrade snapshot remains the last-resort restore point).
