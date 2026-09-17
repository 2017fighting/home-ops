# cnpg NFS→iSCSI Migration — Design

**Date:** 2026-07-10 **Status:** Approved (operator, 2026-07-10) **Predecessors:** [app-foundation](./2026-07-09-app-foundation-design.md), [storage-foundation](./2026-07-09-storage-foundation-design.md)

## Problem

`pg-cluster` (cnpg) runs on the `truenas-nfs-pg-retain` StorageClass, which exists only to paper over a fundamental NFS ownership mismatch:

- The vectorchord postgres image runs as **uid 26 / gid 999**.
- The truenas-csi driver (v1.1.1) provisions NFS datasets `root:root 0755` and defaults `mapall_user` to `root`.
- So `pg-cluster` only works because of a three-part workaround: a dedicated `truenas-nfs-pg-retain` SC with `nfs.mapAllUser: postgres` / `nfs.mapAllGroup: docker`, a one-time **manual `chown 26:999`** of the PVC dataset via the TrueNAS REST API, and a `postgresGID: 999` override on the Cluster.

The manual `chown` is the blocker: it must be re-run by hand every time the PVC is recreated. This violates the repo's GitOps discipline (no out-of-band state) and blocks fully-automatic cnpg rebuilds.

## Goal

Move `pg-cluster` to **iSCSI raw-block** storage so postgres owns its data _natively_ via kubelet fsGroup — eliminating the mapAll SC, the manual chown, and the `postgresGID` override's reason for existing. Future PVC recreates must require zero manual steps.

## Why this is low-risk now

Three things that looked like work are already done:

1. **truenas-csi driver is already iSCSI-configured.** The driver ConfigMap (`infrastructure/storage/truenas-csi-driver.yaml`) sets `iscsiPortal: truenas.example.com:3260`, `iscsiIQNBase`, and the controller reads `TRUENAS_ISCSI_PORTAL` / `TRUENAS_ISCSI_IQN_BASE`.
2. **The node DaemonSet already wraps the host `iscsiadm`.** Its `postStart` hook rewrites `/usr/sbin/iscsiadm` to `nsenter` into PID 1's mount namespace, and it mounts `/etc/iscsi` + `/var/lib/iscsi` from the host (`type: DirectoryOrCreate`). The driver is waiting for the host to provide `iscsiadm` + the iSCSI kernel modules — which on Talos only exist via the `iscsi-tools` system extension. **The extension is the only missing piece.**
3. **`fsGroupPolicy: File` is already set on the CSIDriver.** This is what makes kubelet apply fsGroup(999) to the iSCSI block device — the entire reason the migration eliminates the chown.

The data is disposable: the six databases (authelia, gitea, immich, outline, vaultwarden, app) total ~45 MB and are empty bootstrap schemas. The old `homelab-ops` cluster still serves production traffic; this cluster has not been cut over. Dropping and recreating `pg-cluster` loses no real data — apps re-run their migrations on reconnect.

## Decisions

| Decision | Choice | Rationale |
| --- | --- | --- |
| Data handling | **Drop + recreate** | ~45 MB bootstrap schemas, no real users; old cluster still serves prod. Cleanest. |
| Extension scope | **All 3 CP nodes** | Uniform; future-proofs any node for iSCSI workloads. cnpg is pinned to proxy nodes, so cnpg stays available throughout a single-node reboot. |
| Extension install mechanism | **Talos Image Factory schematic** | Reproducible; factory resolves extension/Talos version compatibility; the schematic installer image works for both live `talosctl upgrade` and fresh terraform installs. |
| Old NFS pg SC | **Remove** | Nothing references it post-migration; removing it also deletes the now-misleading chown documentation. |

## Design

### 1. Talos `iscsi-tools` extension via Image Factory

Build a Talos Image Factory schematic for v1.13.5 that adds the official `siderolabs/iscsi-tools` system extension:

```yaml
# schematic (posted to factory.talos.dev/schematics)
customization:
  systemExtensions:
    officialExtensions:
      siderolabs/iscsi-tools: ""
```

The factory returns a schematic ID; the installer image becomes `factory.talos.dev/installer/<schematic-id>:v1.13.5`.

- **IaC (fresh installs / rebuilds):** change `terraform/control-plane.yaml.tpl` `install.image` from `ghcr.io/siderolabs/installer:${talos_version}` to the factory schematic image. (Originally "persist the schematic id in `terraform.tfvars`" — that file was retired 2026-09-17, ADR-0011; the id lives in `outputs.tf` and the template.)
- **Live nodes:** rolling `talosctl upgrade --image factory.talos.dev/installer/<schematic-id>:v1.13.5` on each CP node, **one at a time**, order cp-0 → cp-1 → cp-2. Before advancing to the next node, gate on: node `Ready`, etcd member healthy, and the upgraded node's `talosctl get extensions` listing `iscsi-tools`. Quorum (2/3) is preserved throughout because only one node is down at a time.

**cp-2 egress pre-check:** confirm cp-2 can pull the factory installer image before starting its upgrade. Low risk — DaemonSets (cilium, truenas-csi node) already pull images on cp-2 today, so the router MAC-filter is inbound-only.

### 2. New `truenas-iscsi-retain` StorageClass

New file `infrastructure/database/cnpg-cluster/storageclass-iscsi.yaml`, mirroring the NFS SC's structure but with iSCSI params (sourced from the official `truenas-csi/examples/storageclass-iscsi.yaml`):

```yaml
apiVersion: storage.k8s.io/v1
kind: StorageClass
metadata:
  name: truenas-iscsi-retain
provisioner: csi.truenas.io
reclaimPolicy: Retain
allowVolumeExpansion: true
volumeBindingMode: Immediate
parameters:
  protocol: iscsi
  pool: nova
  compression: LZ4
  volblocksize: "16K"
  iscsi.blocksize: "4096"
```

No `datasetPath` / `nfs.*` — iSCSI provisions ZVOLs; the portal and IQN come from the driver ConfigMap. No `mountOptions` (block device, not an NFS mount). No CHAP (LAN-only — acceptable for this homelab).

Wired into `infrastructure/database/cnpg-cluster/kustomization.yaml`.

### 3. De-risk: iSCSI proof PVC

Before touching `pg-cluster`, create a throwaway PVC on `truenas-iscsi-retain` and a pod with `securityContext.fsGroup: 999` + `runAsUser: 26`. Confirm:

- the PVC binds (iSCSI login succeeds, ZVOL created on TrueNAS),
- the pod mounts it,
- the mount is owned by `26:999` with group-write (proving native fsGroup),
- a write + read succeeds.

Delete the proof resources after. This isolates any iSCSI-login/fsGroup issue from the cnpg recreate.

### 4. Repoint + recreate `pg-cluster`

1. Edit `infrastructure/database/cnpg-cluster/cluster.yaml`: `spec.storage.storageClass: truenas-iscsi-retain`. Commit. (cnpg ignores `storageClass` on an existing Cluster — it only applies at bootstrap — so committing early is safe.)
2. Delete the live cluster + PVC: `kubectl -n database delete cluster pg-cluster` then `kubectl -n database delete pvc pg-cluster-1`. This drops the ~45 MB of bootstrap data. The old NFS dataset lingers on TrueNAS under `Retain` (non-urgent manual cleanup).
3. Flux reconciles `cluster.yaml` → cnpg bootstraps a fresh `pg-cluster` on `truenas-iscsi-retain` → kubelet applies fsGroup(999) → **no chown**.
4. The five `pg-<app>` Database CRs + the `managed.roles` reconcile against the new cluster (same flow as the original app-foundation Tasks 4/5); apps reconnect and re-run migrations against the empty schemas.

### 5. Cleanup

Remove `infrastructure/database/cnpg-cluster/storageclass-pg.yaml` (the `truenas-nfs-pg-retain` SC + its chown documentation). With `prune: true` on the Flux Kustomization this deletes the live SC; by this point no PVC references it (the old NFS PVC was deleted in step 4.2). Also update the `cluster.yaml` contingency comment that references the iSCSI SC as a future option — it is now the active SC.

## Verification

- **Per node after upgrade:** `talosctl --nodes <ip> get extensions` lists `iscsi-tools`; `talosctl --nodes <ip> services` shows `iscsid` running.
- **Proof PVC** binds and a fsGroup-999 pod writes+reads with `26:999` ownership.
- **`pg-cluster`** reaches `Cluster in healthy state` on iSCSI; primary running.
- **No manual chown performed anywhere** — `kubectl -n database exec pg-cluster-1 -- ls -la /var/lib/postgresql/data` shows `postgres` ownership natively.
- **`pg-cluster-1` PVC** is `Bound` on `truenas-iscsi-retain`; `mount` inside the pod shows an iSCSI block device, not an NFS mount.
- **Five databases** recreated; one app (e.g. authelia) reconnects and migrates cleanly.

## Risks

- **Rolling-upgrade timing** — strict one-node-at-a-time with an etcd-quorum + Ready gate between each. cnpg is pinned to proxy nodes (cp-0/cp-1), so never reboot both proxy nodes concurrently.
- **cp-2 image pull** — verified via existing DaemonSet pulls; pre-check before its upgrade.
- **Brief `pg-cluster` downtime** during recreate — acceptable pre-cutover; apps reconnect after.
- **iSCSI CHAP not configured** — LAN-only exposure, accepted.
- **Prune deletes live `truenas-nfs-pg-retain` SC** — only safe after the NFS PVC is gone; the plan sequences cleanup last.

## Out of scope

- App cutover from the old `homelab-ops` cluster.
- valkey (stays on `truenas-nfs-retain` — no fsGroup issue).
- Other memory-listed follow-ups (qbt/hath resource limits, CiliumBandwidthPolicy, valkey digest pinning, authelia non-root, vectorchord image currency).
