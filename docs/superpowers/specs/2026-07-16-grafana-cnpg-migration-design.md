# Grafana CNPG Database

**Date:** 2026-07-16
**Status:** Approved

## Summary

Grafana is deployed as part of the VictoriaMetrics k8s-stack (monitoring namespace),
currently using PVC-backed SQLite storage. Since Grafana is newly created with no
data to migrate, switch it to use the shared CNPG PostgreSQL cluster (pg-cluster,
database namespace) — the same pattern used by all other stateful apps in the
cluster (moviepilot, openlist, gitea, outline, etc.).

## Changes

### 1. CNPG resources (`infrastructure/database/cnpg-cluster/`)

- **`cluster.yaml`** — add `grafana` role to `managed.roles`, referencing
  `grafana-role-password` secret (type: basic-auth, cnpg.io/reload=true label).
- **`pg-grafana.yaml`** — `Database` CR: `name: grafana`, `owner: grafana`,
  `cluster: pg-cluster`.
- **`role-password-grafana.sops.yaml`** — SOPS-encrypted secret with
  `username=grafana` / `password=<random>`. This is how CNPG knows the login
  password for the grafana role.
- **`kustomization.yaml`** — register `pg-grafana.yaml` + `role-password-grafana.sops.yaml`.

### 2. Grafana config (`infrastructure/monitoring/`)

- **`grafana-db-secret.sops.yaml`** — SOPS-encrypted secret in the monitoring
  namespace containing the same database password. Needed because Grafana runs
  in the `monitoring` namespace and cannot directly reference secrets in the
  `database` namespace.
- **`kustomization.yaml`** — register `grafana-db-secret.sops.yaml`.
- **`helmrelease.yaml`** — update the `grafana` values block:
  - Remove PVC persistence (`persistence.enabled: false`; Grafana state lives
    in PostgreSQL now — temp data uses emptyDir).
  - Add environment variables via `grafana.env`:
    - `GF_DATABASE_TYPE: postgres`
    - `GF_DATABASE_HOST: pg-cluster-rw.database.svc:5432`
    - `GF_DATABASE_NAME: grafana`
    - `GF_DATABASE_USER: grafana`
    - `GF_DATABASE_SSL_MODE: disable`
  - Add `grafana.envValueFrom` to inject `GF_DATABASE_PASSWORD` from the new
    grafana-db-password secret.

## Rationale

- **No migration** — Grafana is freshly created; the SQLite database has no data.
  We skip the export/import step that a migration would require.
- **Consistency** — matches the established pattern used by all other CNPG-backed
  apps. Single CNPG cluster, one Database CR + role-password secret per app.
- **Password handling** — Grafana env vars override grafana.ini at runtime
  (`GF_DATABASE_PASSWORD`), so the password from the secret takes effect without
  needing to bake it into the HelmRelease values.
- **Security** — password is in a SOPS-encrypted Secret; the HelmRelease stays
  clean of secrets.
