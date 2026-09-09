# CNPG Official Operand + imageVolume vchord Migration Runbook

> **Companion to:** [`docs/adr/0006-cnpg-official-operand-imagevolume-vchord.md`](../../adr/0006-cnpg-official-operand-imagevolume-vchord.md) **Executed:** 2026-09-08 (live, agent-driven from the home-ops clone; Talos steps are workstation-side).

**Goal:** Move the shared `pg-cluster` (13 app DBs) off the self-built vectorchord image onto `ghcr.io/cloudnative-pg/postgresql:18-standard-bookworm` + `vchord-scratch:pg18-v1.1.1` via CNPG `spec.extensions` (imageVolume), including the PG 17.6→18 in-place upgrade and vchord 0.4.3→1.1.1.

**Facts pinned before the window:** PG 17.6 / `max_slot_wal_keep_size=-1` (slot bug N/A); `.status.pgDataImageInfo` recorded; only immich uses vchord (506 assets, smart_search 0 rows, face_search 20 rows → re-index is minutes); vector 0.8.0 in immich + multica; all other extensions covered by the `standard` flavor. **Images (digest-pinned, harbor `ghcr/` mirror):**

- operand: `harbor.example.com:8443/ghcr/cloudnative-pg/postgresql:18-standard-bookworm@sha256:cdb5c283a473507f7c597ea7e045d1a5e8efcbc4c5101aada013af9bd37ccc43`
- extension: `harbor.example.com:8443/ghcr/tensorchord/vchord-scratch:pg18-v1.1.1@sha256:bdea43bed2a414e21bbf71767bf6f0739747ac480b267b51772dc214ac28dcb3`

**Constraints:** one CP node at a time for Talos config; never touch cp-0+cp-1 simultaneously while pg-cluster runs there; snapshot before the flip; commit A (vchord row removal) must reconcile and the extension be dropped BEFORE the flip commit B.

## Phase 0 — repo (inert changes, push anytime)

- [x] `terraform/control-plane.yaml.tpl`: kubelet `ImageVolume: true` (source of truth for rebuilt nodes)
- [x] ADR 0006 + this runbook
- [x] **CRD catch-up (2026-09-08, live fix)**: the live clusters CRD lagged at the bootstrap-era version — chart upgrades never carried it forward (chart 0.29.0 keeps CRDs in `templates/crds/` behind `crds.create=true`; helm-controller's `--skip-crds` upgrades did not apply it; root cause not fully chased — watch the next chart bump for CRD lag). Caught up by server-side-applying the chart 0.29.0 artifact (`kubectl apply --server-side --force-conflicts` on the rendered `templates/crds/crds.yaml`). Symptom that exposed it: `strict decoding error: unknown field "spec.extensions"`.
- [x] **Schema note**: ExtensionConfiguration lives at `spec.postgresql.extensions` (verified against the live CRD and operator 1.29/1.30 sources) — NOT top-level `spec.extensions`. The immich-charts example nests it correctly under `postgresql:`.
- [x] Prepared (validated via server dry-run against live webhook): `cluster.yaml` flip, `helmrelease.yaml` DEFAULT_IMAGE_NAME, `renovate.json5` managers; harbor ghcr proxy cache warmed for both images; talosctl v1.13.5 installed agent-side

## Phase 1 — enable ImageVolume gate (workstation; talosconfig built from terraform state)

One node at a time (cp-0 → cp-1 → cp-2), waiting for `Ready` + etcd health between nodes:

```bash
for n in 192.168.9.10 192.168.9.11 192.168.9.12; do
  talosctl -n $n patch mc --mode=auto -p 'machine:
  kubelet:
    extraArgs:
      feature-gates: ImageVolume=true
cluster:
  apiServer:
    extraArgs:
      feature-gates: ImageVolume=true'
done
```

BOTH sides are required (verified empirically on 1.33.3): the **kubelet** gate makes kubelet actually mount the volume; the **apiserver** gate stops it from PRUNING `volumes[].image` on persist (a server dry-run accepts the field, but without the apiserver gate the stored Pod silently loses the volume — the test pod ran with no mount and no error). Talos v1.13 has no `machine.kubelet.featureGates` schema key (merge patch fails "unknown keys"; JSON6902 additionally refuses multi-doc configs) — `extraArgs` is the supported form, same shape as cp-2's `register-with-taints`. (terraform `apply` against the updated template is the declarative alternative; the patch above matches it.)

Verify (agent side): server dry-run accepts `volumes[].image`, then a real test pod mounts `vchord-scratch` and reads `vchord.so`.

- [x] gate applied on 3 nodes (kubelet + apiserver extraArgs; verified: test pod mounts vchord-scratch and reads vchord.so)
- [x] test pod Succeeded with the extension image mounted

## Phase 2 — window: drain immich, drop vchord, snapshot

- [ ] `kubectl -n immich scale deploy --all --replicas=0`
- [ ] Commit A: remove the vchord row from `infrastructure/database/cnpg-cluster/pg-immich.yaml`; push; `flux reconcile`; verify `kubectl -n database get database pg-immich` applied
- [ ] `kubectl exec pg-cluster-1 -- psql -U postgres -d immich -c 'DROP EXTENSION vchord CASCADE;'` → `clip_index`/`face_index` gone
- [ ] Manual `VolumeSnapshot` (`truenas-csi`, online) of the pg-cluster PVC → **rollback point**

## Phase 3 — flip (single commit) → in-place pg_upgrade

- [ ] Commit B: `cluster.yaml` (imageName digest-pinned, `postgresGID` 999 **kept** — the cnpg webhook rejects GID changes on live clusters: "GID is an immutable field in the spec"; add `spec.postgresql.extensions` vchord block with upstream-validated paths), `cnpg/helmrelease.yaml` `DEFAULT_IMAGE_NAME` synced, `renovate.json5` vectorchord manager retired
- [ ] push + `flux reconcile` — operator detects major 17→18 → offline `pg_upgrade --link` Job
- [ ] Watch: `kubectl -n database get jobs -w`, cluster events, `.status.conditions`; (GID stays 999 — no chown event, mount time unchanged)
- [ ] Cluster healthy on 18: `kubectl get cluster pg-cluster` + `SHOW server_version`

Rollback (off-plan): revert commit B → operator deletes the failed upgrade Job and restarts on the old image.

## Phase 4 — post-upgrade

- [ ] Commit C: restore the vchord row in `pg-immich.yaml` → Database CR runs `CREATE EXTENSION vchord` (1.1.1)
- [ ] `ALTER EXTENSION vector UPDATE;` in immich + multica (pgvector minor catch-up), then `ANALYZE` each database
- [ ] `kubectl -n immich scale deploy --all --replicas=1`; immich Admin → Jobs → **Re-index clips** (minutes at 506 assets)
- [ ] Fresh truenas-csi snapshot = new backup baseline (pre-upgrade snapshot cannot serve PITR across the major boundary)
- [ ] (k8s 1.35, later) remove both ImageVolume gates from the Talos template + nodes
