# Storage foundation — per-app datasets + static media PV

Status: Approved (2026-07-09)
Realizes: [ADR-0001](../../adr/0001-hybrid-storage-model.md) (hybrid storage model)
Related: [ADR-0003](../../adr/0003-big-bang-cutover.md) (big-bang cutover), [CONTEXT.md](../../../CONTEXT.md) (Hardlink Substrate)

## Goal

Stand up the last foundational layer of the Talos cluster before app migration:
the two provisioning mechanisms ADR-0001 calls for, plus the secret machinery every
migrated app will need. After this spec is implemented, an app can request an isolated
ZFS dataset with one PVC, and the media pipeline's hardlink substrate is mounted and
proven.

**Scope is the foundation only.** No app datasets are created here; app migration is
Phase 2 (ADR-0003). GPU apps (emby, immich) are out of scope.

## Decisions (from brainstorm, 2026-07-09)

| Decision | Choice | Why |
|---|---|---|
| Secret management | Bootstrap Flux **SOPS+age** as part of this spec | The TrueNAS API key is the first real secret and the user's CLAUDE.md names SOPS+age as the intended path; doing it now amortizes across every migrated app. |
| Per-app dataset parent | `nova/k8s/<app>` | Backup selects `nova/k8s` as a unit; media stays a sibling at `nova/data/media`, naturally excluded. |
| CSI driver | iX **official `truenas-csi`** (`csi.truenas.io`) | User upgraded TrueNAS to **25.10.4**, enabling the WebSocket `/api/current` driver. Official/upstream, survives TrueNAS-26's REST-API removal. Chosen over `democratic-csi` (REST-only, breaks at 26) and `fenio/tns-csi` (also viable now, but third-party). |
| ZFS pool | `nova` | Inferred from old cluster's NFS share `/mnt/nova/data/k8s-pv-location`; same box (`truenas.example.com`). |

> **ADR-0001 annotation.** ADR-0001 names "fenio/k8s-truenas," which is a *guide* for
> installing democratic-csi. The realized tool is the official `truenas-csi`. Rationale
> recorded in [ADR-0001 amendment](../../adr/0001-hybrid-storage-model.md#amendment-2026-07-09).

## Architecture

Two provisioning mechanisms coexist (per ADR-0001):

1. **Per-app datasets** — dynamic PVCs on the `truenas-csi` driver (NFS protocol). Each
   PVC materializes as one ZFS dataset under `nova/k8s/<pvc-name>`, individually
   compressed (lz4), quota'd, and snapshotted. This is the default for app config/db/cache.
2. **Hardlink substrate** — a *static* NFS `PersistentVolume` pinned to the existing
   `nova/data/media` dataset, co-mounted by every media app (qbt, emby, moviepilot, mdcng,
   iyuu). Hardlinks cannot cross ZFS datasets, so the media pipeline must share one
   filesystem; a static PV keeps it a single shared dataset while everything else is per-app.

Secrets flow through SOPS+age so no credential is committed in plaintext.

## Components

| Component | Purpose | Notes |
|---|---|---|
| `snapshot-controller` | VolumeSnapshot CRDs + controller | Generic prerequisite for CSI snapshots; vendored upstream manifests. |
| `truenas-csi` driver | CSI controller (Deployment) + node plugin (DaemonSet) | Vendored `deploy/truenas-csi-driver.yaml`. Non-sensitive connection detail in a ConfigMap; API key in a SOPS-encrypted Secret. |
| `truenas-nfs-retain` StorageClass | Per-app PVCs → datasets under `nova/k8s` | `provisioner: csi.truenas.io`, `reclaimPolicy: Retain`, `datasetPath: k8s`, compression lz4, `nfs.mountOptions: hard,nfsvers=4.1`, `nfs.networks` = node + pod CIDRs. |
| `VolumeSnapshotClass` | Per-app snapshots (ADR-0001 goal) | `csi.truenas.io`, `deletionPolicy: Retain`. |
| `media` static PV (template) | The hardlink substrate | Static NFS PV to `nova/data/media`, `ReadWriteMany`, `Retain`. Documented pattern; each consuming app instantiates its own PV+PVC (static PVs are 1:1) all pointing at the identical export, so they share one filesystem and hardlinks hold. |

## Secret & data flow

```
age keypair generated out-of-band
  ├─ public key  →  .sops.yaml (committed, repo root)
  └─ private key →  Secret `sops-age` in namespace `flux-system`
                    (one manual `kubectl apply`, stored in 1Password)

TrueNAS API key → SOPS-encrypted Secret in infrastructure/storage/
  → `storage` Kustomization carries spec.decryption {provider: sops, secretRef: sops-age}
  → Flux decrypts → truenas-csi controller reads API key
  → authenticates to wss://truenas.example.com/api/current (truenasInsecure: true)
```

The `sops-age` private-key Secret is the **only** manually-applied secret. Everything
else (TrueNAS API key now; authelia/vaultwarden/DB credentials later) is a SOPS-encrypted
file decrypted by Flux.

## Flux chain

Two new Kustomizations, both placed before apps:

```
infra-sources ─► snapshot-controller ─► storage ─► (Phase 2 apps)
```

- `snapshot-controller` (path `./infrastructure/snapshot-controller`) — depends on `infra-sources`.
- `storage` (path `./infrastructure/storage`) — depends on `snapshot-controller`; carries the
  `spec.decryption` block. Phase-2 app Kustomizations will `dependsOn: storage`.

### File layout

```
.sops.yaml                                    # age public key + creation rules (repo root)
infrastructure/
  snapshot-controller/
    kustomization.yaml
    # vendored upstream: 3 VolumeSnapshot CRDs + rbac + setup for snapshot-controller
  storage/
    namespace.yaml                            # truenas-csi namespace
    truenas-csi-config.yaml                   # ConfigMap: truenasURL, defaultPool=nova, nfsServer, truenasInsecure
    truenas-csi-driver.yaml                   # vendored deploy manifest (Deployment/DaemonSet/CSIDriver/SA/RBAC)
    truenas-csi-secret.sops.yaml              # SOPS-encrypted API-key Secret
    storageclass-truenas-nfs.yaml             # truenas-nfs-retain StorageClass
    volumesnapshotclass.yaml                  # VolumeSnapshotClass
    media-static-pv.example.yaml              # documented static-PV pattern for media apps
clusters/home/main.yaml                       # +2 Kustomization entries
docs/superpowers/specs/2026-07-09-storage-foundation-design.md   # this file
```

## TrueNAS-side prerequisites (operator, one-time)

1. **API key** created in TrueNAS (profile → API Keys) with permissions to manage datasets,
   NFS shares, and snapshots.
2. **`nova/k8s` parent dataset** created (the driver creates child datasets under it per PVC).
3. **`nova/data/media` NFS export** confirmed to exist and its path verified (old cluster used
   `/mnt/nova/data/k8s-pv-location`; media is expected at `/mnt/nova/data/media`). The static PV
   points here.
4. **NFS service** enabled (already true — old cluster mounts this box).

## Verification (definition of done = *proven*, not just applied)

1. `snapshot-controller` pods Running; `VolumeSnapshot` CRDs present.
2. `truenas-csi` controller + node DaemonSet Running on all 3 nodes; `CSIDriver/csi.truenas.io`
   registered; controller authenticates to TrueNAS (no API errors in logs).
3. **Per-app proof**: a test PVC on `truenas-nfs-retain` → a dataset appears at `nova/k8s/<name>`
   on TrueNAS → a pod mounts it RWX and writes a file visible from the TrueNAS shell.
4. **Hardlink proof** (the real validation of ADR-0001's premise, run before migration): two
   pods, each with its own static media PV pointing at the same `nova/data/media` export →
   create a file in one, hardlink it from the other → confirm identical inode. Imperative test,
   not a committed resource.
5. **Snapshot proof**: a `VolumeSnapshot` of the test PVC succeeds.

## Talos-specific verification

The upstream manifest assumes kubelet at `/var/lib/kubelet`. Talos uses this standard path, so
the default should work — but CSI mount propagation on Talos is verified by step 3 (a pod
actually writing through the NFS mount). If mount propagation fails, the README's kubelet-path
+ mount-propagation guidance applies.

## Risks & consequences

- **`truenas-csi` is v0.1.0.** Mitigated by keeping the PVC layer driver-agnostic: swapping
  drivers later only touches the StorageClass provisioner and the single `storage`
  Kustomization; app PVCs are unaffected.
- **No migration cliff** (unlike democratic-csi) — the WebSocket driver survives TrueNAS 26.
- **One manual secret persists** (`sops-age` private key). Acceptable and standard for SOPS.
- **`nfs.networks` must include both node and pod CIDRs** or per-PVC exports reject cluster
  traffic. Pod CIDR to be confirmed from the Cilium config at implementation time.

## Out of scope

- Phase 2 app migration and per-app dataset creation (ADR-0003).
- GPU apps (emby, immich) — stay on the old cluster.
- The unrelated `kube-proxy` Talos machine-config housekeeping noted from the prior session.
