# Hybrid storage: fenio per-app datasets + static shared media

Status: Accepted (2026-07-07)

We provision per-app ZFS datasets (fenio/k8s-truenas) for each app's config / db / cache so state is isolated and individually snapshotted, BUT mount the `data/media` dataset as a single static NFS PersistentVolume shared by qbt + emby + moviepilot + mdcng + iyuu. The split exists because hardlinks cannot cross ZFS datasets, and the media pipeline depends on hardlinks between qbittorrent downloads and the emby library — so the media dataset must stay a single shared filesystem even though everything else is per-app.

## Considered Options

- **fenio everywhere (per-app media too)** — rejected: qbt and emby would land on separate datasets, breaking hardlinks; moviepilot/emby would have to copy instead of hardlink.
- **nfs-csi shared-subdirs (the current cluster's model)** — rejected: a few shared datasets with per-app subdirectories gives no per-app isolation, no per-app snapshots, and no per-app quotas — contradicting the per-app goal.

## Consequences

- Two provisioning mechanisms coexist: dynamic fenio PVCs (per-app) and a static NFS PV (media). Apps in the hardlink group reference the static PV by name.
- New `important` per-app datasets live under one parent dataset so the operator's TrueNAS-side backup can select them as a unit; the large media/cache datasets are excluded.

## Amendment (2026-07-09)

**Tool realized as the iX official `truenas-csi` driver (`csi.truenas.io`), not the `fenio/k8s-truenas` guide.** On review, "fenio/k8s-truenas" is a recipe for installing democratic-csi (REST API), not a driver itself. The operator upgraded TrueNAS to 25.10.4, enabling the WebSocket `/api/current` drivers. The official `truenas-csi` was chosen over democratic-csi and `fenio/tns-csi` because it is upstream-supported and survives the REST-API removal in TrueNAS 26 — democratic-csi's known cliff. The hybrid _model_ is unchanged: per-app datasets under one parent (`nova/k8s/<pvc>`) for backup-selectable isolation, plus a static NFS PV for the `nova/data/media` hardlink substrate. See [storage-foundation design](../superpowers/specs/2026-07-09-storage-foundation-design.md).

## Amendment (2026-11-03)

**Membership is no longer stated here — it is the substrate's rows.** `mdcng` was decommissioned (App Registry row, substrate row and `apps/mdcng` removed together), which leaves the co-mount set at qbittorrent-private, jellyfin, moviepilot, iyuu, autosubs, neokikoeru, oh-my-mdc and qui. The two names in the paragraph above (`qbt`, `emby`) are the 2026-07-07 catalog and stay for the record; `clusters/home/hardlink-substrate.yaml` is the live answer, and the model itself — one shared dataset because hardlinks cannot cross ZFS datasets — is unchanged.

## Amendment (2026-11-06) — cross-app read-only mirror, added to the model rather than beside it

> **Retired 2026-11-09 (spec #206, ADR-0025).** The consumer is gone: direct egress is now decided by a
> pod label matched by Cilium, so the app that published the derived rule-sets — and with it the
> read-only mirror PV, its PVC, its RBAC and the path-in-git coupling this amendment accepted — was
> deleted rather than repaired. The model below is kept as the record of a *shape* (one file, one
> direction, read-only, owner unchanged) that a future case may legitimately need again; the mitigation
> for "the path is another app's PV UID" is worth reading before inventing a second way to do it. What
> did **not** survive: the `egress_sync_skipped_total` symptom named at the end, which no longer exists.

**A second shape of sharing, for one file.** `egress-sync` needs the RPC address list `hath`'s
fork writes into hath's own `data` volume (spec #191, tickets #195/#196), so it mounts that
subPath **read-only** through a static inline-`nfs:` PV of its own
(`apps/egress-sync/hath-rpc-state-pv.yaml`: ReadOnlyMany, `ro` mountOptions, `readOnly: true`
on the pod's mount). Nothing is written; the dataset, its lifecycle and its snapshots stay
hath's, and the only thing that moved into git is a path.

**Why hath's claim cannot simply be referenced.** Two independent blockers, either sufficient:

1. A PVC is namespaced. `hath/hath` is mountable only by pods in namespace `hath`, and
   Kubernetes has no cross-namespace claim reference.
2. hath's claim is **ReadWriteOnce** on `csi.truenas.io`, whose `CSIDriver` is
   `attachRequired: true`, and the volume is already exclusively attached on the node hath
   runs. `IsMultiAttachAllowed` admits only RWX/ROX, so a second attachment is refused
   ("Volume is already exclusively attached to one node") — and since `egress-sync` is a
   proxy-profile app on a **different** node, its pod would sit in `ContainerCreating`
   forever. A wedged pod is not an event anyone reads, which is the worst kind of failure.

An inline `nfs:` PV has no attach step at all and ReadOnlyMany is multi-node by definition,
so the pair mounts from any node. That is what makes this compatible with ADR-0024's whole
point (those apps are schedulable anywhere).

**The cost, stated plainly: the path is another app's dynamic-PV UID, in git.**
`/mnt/nova/k8s/pvc-<uid>/data` is the `data` subPath of hath's dynamically provisioned
volume, and `apps/hath/` owns both the layout and the mirroring relationship (this ADR owns
the model). If hath's **PVC is ever recreated** — a Retain-policy data migration; a restart
keeps the claim — the new claim mints a new uid path and the mirror keeps pointing at the
old dataset. The symptom is **`missing`/`unreadable` in `egress_sync_skipped_total`, with the
round classified `partial`** — never a silent empty rule-set, because the publish gate skips
the two `rpc-*` kinds instead of publishing them empty, and the worker keeps the previous
RPC revision. Repair is re-deriving the path with these two commands and updating
`spec.nfs.path` (and re-reading `apps/hath/helmrelease.yaml` for the subPath, which is
`data` today):

```bash
kubectl -n hath get pvc hath -o jsonpath='{.spec.volumeName}'
kubectl get pv <that volumeName> -o jsonpath='{.spec.csi.volumeAttributes.nfsPath}'
```

**Read permission is part of the contract, and NFS cannot be granted it by Kubernetes**
(fsGroup is ignored). The writer must keep the file world-readable (umask 022, as today); a
future hath that wrote 0640 surfaces as `unreadable`, not as an empty set.

**Why this is not the rejected `nfs-csi shared-subdirs` model above.** That rejection is about
*many writers* into shared datasets with no isolation and no per-app snapshots. This is one
file, one direction, read-only, with the dataset's owner unchanged — and if it ever needs a
write path, that is a signal the design is being replaced, not extended.

Cross-referenced from: `apps/egress-sync/hath-rpc-state-pv.yaml` (the object), ADR-0024
(whose apps this unblocks), and `apps/hath/helmrelease.yaml` (the owner's side of the
contract).

## Amendment (2026-11-28) — `iyuu` decommissioned

**The co-mount set is now seven.** `iyuu` was a self-hosted cross-seed scheduler whose only surviving
job — 辅种 — MoviePilot does itself (`IYUUAutoSeed` plugin, running daily since before the removal),
so its App Registry row, its Hardlink Substrate row and `apps/iyuu` went together, exactly as `mdcng`
did in 2026-11-03. Set: qbittorrent-private, jellyfin, moviepilot, autosubs, neokikoeru, oh-my-mdc,
qui. Nothing about the model moved — this is a member leaving, not a meaning changing.

**It also took the last live instance of the 2026-11-06 shape with it.** iyuu read qBittorrent's
config directory through a static ReadOnlyMany PV of its own (`apps/iyuu/qbt-config-pv.yaml`), whose
`spec.nfs.path` was qbt's dynamically provisioned PV UID — the cross-app read-only mirror, path and
all. With it gone, no manifest under `apps/` declares a `PersistentVolume` at all; the only ones left
are the substrate's rendered pairs. The shape stays written down above as a record of what a
one-direction cross-app read costs (a path into another app's volume, updated by hand), not as a
pattern currently in use. qbt's own `qbittorrent-config` claim keeps `ReadWriteMany`: access modes are
immutable on a bound PVC, so dropping its second reader would mean recreating the volume the whole
2026-11-12 migration moved onto the cluster, and the comments in `apps/qbittorrent-private/config-pvc.yaml`
say so.

## Amendment (2026-12-15) — `oh-my-mdc` retired

**The co-mount set is now six.** `oh-my-mdc` (the JAV metadata scraper) went the same way the two
above did: its App Registry row, its Hardlink Substrate row and `apps/oh-my-mdc/` left together
([ADR-0083](0083-oh-my-mdc-retires.md)). Set: qbittorrent-private, jellyfin, moviepilot, autosubs,
neokikoeru, qui. This is again a member leaving, not a meaning changing — the pairing rule, the
substrate template and the row-removal runbook are untouched.
