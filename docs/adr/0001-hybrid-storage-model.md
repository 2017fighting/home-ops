# Hybrid storage: fenio per-app datasets + static shared media

Status: Accepted (2026-07-07)

We provision per-app ZFS datasets (fenio/k8s-truenas) for each app's config / db / cache so
state is isolated and individually snapshotted, BUT mount the `data/media` dataset as a
single static NFS PersistentVolume shared by qbt + emby + moviepilot + mdcng + iyuu. The split
exists because hardlinks cannot cross ZFS datasets, and the media pipeline depends on
hardlinks between qbittorrent downloads and the emby library — so the media dataset must stay
a single shared filesystem even though everything else is per-app.

## Considered Options
- **fenio everywhere (per-app media too)** — rejected: qbt and emby would land on separate
  datasets, breaking hardlinks; moviepilot/emby would have to copy instead of hardlink.
- **nfs-csi shared-subdirs (the current cluster's model)** — rejected: a few shared datasets
  with per-app subdirectories gives no per-app isolation, no per-app snapshots, and no
  per-app quotas — contradicting the per-app goal.

## Consequences
- Two provisioning mechanisms coexist: dynamic fenio PVCs (per-app) and a static NFS PV
  (media). Apps in the hardlink group reference the static PV by name.
- New `important` per-app datasets live under one parent dataset so the operator's TrueNAS-side
  backup can select them as a unit; the large media/cache datasets are excluded.

## Amendment (2026-07-09)

**Tool realized as the iX official `truenas-csi` driver (`csi.truenas.io`), not the
`fenio/k8s-truenas` guide.** On review, "fenio/k8s-truenas" is a recipe for installing
democratic-csi (REST API), not a driver itself. The operator upgraded TrueNAS to 25.10.4,
enabling the WebSocket `/api/current` drivers. The official `truenas-csi` was chosen over
democratic-csi and `fenio/tns-csi` because it is upstream-supported and survives the REST-API
removal in TrueNAS 26 — democratic-csi's known cliff. The hybrid *model* is unchanged: per-app
datasets under one parent (`nova/k8s/<pvc>`) for backup-selectable isolation, plus a static NFS
PV for the `nova/data/media` hardlink substrate. See
[storage-foundation design](../superpowers/specs/2026-07-09-storage-foundation-design.md).
