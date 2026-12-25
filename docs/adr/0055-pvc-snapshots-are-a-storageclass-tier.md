# PVC snapshots are a StorageClass tier, and a tier is permanent

Status: Accepted (2026-12-04). It records a gap that had existed since the k3s migration, and it
supersedes nothing.

## The gap, measured rather than assumed

Snapshots were "on" in the sense that the machinery was installed, and off in the sense that no
PVC depended on it.

- `infrastructure/snapshot-controller/` runs the CRDs and a two-replica controller; the `storage`
  component runs a `csi-snapshotter` sidecar; `VolumeSnapshotClass/truenas-csi` is the cluster's
  default. That stack worked: 316 `VolumeSnapshot` objects were `ReadyToUse` when this was written.
- **315 of those 316 belonged to `pg-cluster`.** The path ADR-0013 built — `ScheduledBackup` →
  `Backup` → `VolumeSnapshot` — is real, and it is the only thing that ever exercised it.
- The other tree, `nova/k8s/`, held **52 datasets and exactly one ZFS snapshot**, a hand-taken
  `@migrate`. That tree is every dynamic PVC in the cluster (29 live PV handles; 23 were orphans
  left by `Retain`).
- The two TrueNAS `pool.snapshottask` entries that look like coverage do not provide it:
  `nova/data` daily/8-day covers the hardlink substrate only, and `nova/important/app`
  daily/14-day — the **k3s-era** tree, 62 GiB with no PV referencing it — has been disabled since
  2026-11-04.

So the estate had one recoverable application, and 28 of them with nothing. The migration to
`truenas-csi` moved app state from a tree that was snapshotted (`nova/important/app`) to a tree
that was not (`nova/k8s`), and nothing noticed. That is the finding this ADR acts on.

## Decision

**1. Snapshots are declared by the StorageClass, one class per retention window.** Five classes in
`infrastructure/storage/storageclass-truenas-nfs-snapshots.yaml`, each carrying `snapshot.schedule`,
`snapshot.retention` and `snapshot.retentionUnit`: `snap90d`, `snap30d`, `snap14d`, `snap7d`, and
`scratch` (no schedule, `reclaimPolicy: Delete`). Tier membership is the app manifest's
`storageClass` field, and the table is in the PR that migrates each batch.

**2. Not a host snapshot task.** Option (a) — one `pool.snapshottask` on `nova/k8s`, created by hand
in the TrueNAS UI — was rejected. It is the same mechanism (the driver's `snapshot.schedule`
becomes a `pool.snapshottask` entry too), so it buys no simplicity; what it loses is the thing this
repo is for. It cannot be declared, reviewed, or diffed, and it cannot express "this volume keeps
7 days and that one keeps 90" without one task per dataset, maintained by hand.

**3. Five tiers, not one.** Retention is a class-level property, so every additional window is
another class. The split follows what the data is: 90 days for the three volumes that are both
large and the only copy (`immich-upload`, `syncthing-data`, `lanraragi-content`); 30 days for the
irreplaceable-but-small (`vaultwarden`, `lldap`, `lanraragi-db`, and `qbittorrent-config`, whose
`BT_backup` holds ~10.6k `.fastresume` files); 14 days for configuration that is a chore to
rebuild; 7 days for regenerable-but-slow (transcode and model caches, a redis instance);
`scratch` for the two multi-hundred-GiB caches the pool cannot afford to keep copies of.

**4. `datasetPath: home-ops/nfs/<tier>`.** The tier is visible in `zfs list`, one subtree is one
tier (`zfs destroy -r nova/home-ops/nfs/snap7d` retires it), and the intermediate datasets are
created by the driver (`create_ancestors`, `pkg/client/storage.go`). `home-ops` rather than `k8s`
because the old tree stays frozen and destroyable as a unit, and `nfs/` because `iscsi/` is
reserved: `truenas-iscsi-retain` sets no `datasetPath` at all, so today's iSCSI volumes sit flat at
the pool root as `nova/pvc-<uuid>` (which is where `pg-cluster`'s and the monitoring volumes'
handles point).

## The two costs this decision accepts, in full

**A class's `snapshot.*` keys are read once, at volume creation.** The three call sites are
`createNFSVolume`, `createNVMeOFVolume` and `createISCSIVolume`; there is no update path anywhere in
the driver. Editing a retention changes nothing for a volume that already exists, and the only way
to move a PVC between tiers is to create it again — which is what the migration does. **These five
numbers are therefore permanent in a way ordinary StorageClass fields are not**, and a future
"let's bump 30 to 60" is a migration, not an edit.

**A volume created from a `VolumeSnapshot` gets no schedule at all.** `CreateVolume` returns through
`createVolumeFromSource` whenever `req.VolumeContentSource != nil`, one branch before the three
volume-creating functions, and that function does not call
`createSnapshotTaskFromParameters`. Cloning from a snapshot is the obvious way to move a volume
between classes and it is the one path that silently produces an unscheduled volume. This is why
the migration copies data with `rsync` onto a volume the driver provisioned empty, and why every
migrated volume is verified by reading its `pool.snapshottask` entry back out of the appliance
rather than by trusting the class it claims.

## Consequences

- **`Retain` plus a schedule is a leak with a long fuse.** `DeleteVolume` is what calls
  `deleteSnapshotTaskForDataset`, so a PVC deleted under a `Retain` tier leaves a dataset whose
  periodic task keeps snapshotting it indefinitely — on a pool that had 20.18 TiB free of 87 when
  this was written, and already carried 23 such orphans. The runbook
  (`docs/storage-snapshots.md`) therefore makes deleting a `snap*` PVC a three-step operation with
  a fixed order — delete the task, then the dataset — and the orphan audit is a separate issue.
- **~~Nothing watches these tasks yet.~~** ~~A `pool.snapshottask` that stops does not fail, does
  not alert and does not age — the exact shape ADR-0013 recorded for a suspended `ScheduledBackup`,
  which read as "healthy" for 68 days. [ADR-0059](./0059-the-tiers-get-a-watcher-that-ships-timestamps.md)
  closes this: a **Snapshot watch** reads the classes, measures every tier dataset hourly and alerts on
  absent / disabled / stale / never-produced.~~ **Open again since 2026-12-10**: ADR-0059's watch was
  retired by [ADR-0073](0073-the-snapshot-watch-is-retired.md), so the bullet is true as first written
  — a task that stops does not fail, does not alert and does not age, and the hand check is
  `docs/storage-snapshots.md` › "Verify that a volume is actually scheduled". Recorded rather than
  deleted because the bullet is what the issue (#486) was filed against.
- **Restoring is a procedure, not a `kubectl` one-liner.** These snapshots are ZFS snapshots, so
  recovery goes through a hand-built `VolumeSnapshotContent` with an explicit `snapshotHandle`
  adopting the ZFS snapshot back into k8s, then a PVC from that `VolumeSnapshot`. That path is
  documented in `CONTEXT.md` (**Host snapshot task**) as verified possible but has never been run
  on an NFS volume in this cluster — every snapshot ever restored here was `pg-cluster`'s iSCSI
  volume. The first migration batch is deliberately one 5 GiB volume (`vaultwarden`) *because* it
  ends in that drill.
- **A restored volume is not the same as a scheduled volume.** See above: the recovery path creates
  a clone-shaped volume with no task. A scratch restore is fine; adopting one as the app's new PVC
  is not, unless the task is created afterwards by hand.
- **`snapshot.retention` bounds are 1–365 with a unit of HOUR/DAY/WEEK/MONTH/YEAR**, and the driver
  validates the cron shape (five fields) at `CreateVolume` — a malformed schedule fails the volume,
  not the class, so a typo would surface as one PVC stuck `Pending`.
- **`pg-cluster` and the three monitoring iSCSI volumes are out of scope**, deliberately. The former
  already has a recovery-point path with an ADR and an alert, and migrating it is a restore drill in
  disguise; the latter keep the `truenas-iscsi-retain` class until the reserved
  `home-ops/iscsi/<tier>` path has a consumer. Both are tracked, not deferred indefinitely — **and
  [ADR-0057](./0057-iscsi-tiers-and-the-reaper-that-bounds-recovery-points.md) is that consumer**:
  it takes the reserved path, re-tiers all five volumes, and corrects the premise this ADR and #488
  shared about `retentionPolicy`.
- **Retiring the legacy `nova/k8s` tree is now a single operation** once the last PVC has moved —
  but it will also destroy the four hand-taken `VolumeSnapshotContent` objects whose handles point
  into it, and those are already undeletable from the k8s side (ADR-0013 left them as evidence of
  the July deletion). Whoever does it should expect the k8s objects to outlive the datasets.

## Amendment (2026-12-04) — the drill ran, and the first volume is live

The claims above were stated before anything had been migrated. `vaultwarden` (3.2 MiB, `snap30d`)
then went through the whole path, and every load-bearing assertion held:

| Assertion | Observed |
|---|---|
| `snapshot.*` becomes a per-volume `pool.snapshottask` | task `id=11`, `enabled`, `20 3 * * *`, `30DAY`, `auto-%Y-%m-%d_%H-%M` |
| `create_ancestors` builds `nova/home-ops/nfs/<tier>` | all three intermediate datasets created in the 13s `CreateVolume` |
| a snapshot restores through a hand-built `VolumeSnapshotContent` | `ReadyToUse=true` on the adopted handle, `Bound` PVC in 6s, `diff -r` identical, `rsa_key.pem` with its original mtime |
| a restored volume carries no task | confirmed: 0 tasks on the clone, whose `origin` is the source snapshot |
| `scratch`'s `Delete` really frees the dataset | PVC → PV → dataset all gone; the tier directory was left empty |

So the "never been run on an NFS volume in this cluster" sentence in **Consequences** is now
historical: it has, and it works.

It also exposed two things worth carrying forward, both in `docs/storage-snapshots.md`:

- **A clone cannot land in a tier directory that does not exist yet.** `createVolumeFromSource` calls
  `CloneSnapshot`, never `createNFSVolume`, so it does not set `create_ancestors` — and the failure
  surfaces as `NotFound: source snapshot … not found` against a snapshot that exists and lists fine.
  This is a driver bug, not a class misconfiguration: the error blames the wrong object, and it hits
  every first restore into a fresh tier, including any future `home-ops/iscsi/<tier>`.
- **Helm deletes the claim the chart used to own**, the instant a PR switches `persistence` to
  `existingClaim`. The old PVC went `Terminating` seconds after the merge without anyone asking.
  `Retain` kept the dataset, so the copy survived — but the window in which both claims are bound is
  zero, which is worth knowing *before* the first migration rather than after.

## Amendment (2026-12-04) — batch 1, and the trap that renaming costs

Six volumes moved, ~1.6 TiB of pool reclaimed, and one near-miss worth more than the rest of this
ADR.

Four caches went to their tiers — `hath-upload-cache` and `lancache-store` to `scratch`,
`jellyfin-transcode` and `immich-ml-models` to `snap7d` — with zero bytes copied, because a cache's
migration is "declare the replacement and let the app refill it". The appliance then showed exactly
four new tasks, and `scratch` contributed none: the tier that asks for no snapshots gets none.

The near-miss: `immich` had **two** chart-created claims, and batch 1 converted one. `app-template`
names a PVC it creates after how many it creates — two or more gives `<release>-<key>`, exactly one
gives the release name — so the merge renamed `upload` into a brand-new empty 200 Gi volume called
`immich` and `immich-main` crashlooped on its own integrity check. `jellyfin`, converted 3 → 2, was
untouched: only the 2 → 1 case renames the survivor. No data was lost (`Retain` kept the dataset of
the claim Helm pruned; the library was copied into a fresh `snap90d` claim, 5,545,910,392 bytes,
`diff -r` identical), and out of it comes a rule this ADR would otherwise not have stated:

**A migration converts an app's whole persistence set or none of it.** A volume nobody touched can
be renamed by one they did, and the failure is silent — the apply succeeds, the pod starts, and the
data is simply not there.

Two smaller findings from the same pass:

- **A PVC created by a FAILED Helm upgrade is unreachable by later reconciles.** The `immich` claim
  was created by an upgrade that timed out, so it never became the release baseline; the next
  successful upgrade could not see it, and 200 Gi of nothing stayed `Bound`. Failed upgrades leave
  manual cleanup, and no alert covers it.
- **Destroying a dataset through the API removes its NFS shares.** Seven datasets destroyed, zero
  dangling shares. That is the half `DeleteVolume` normally does, and it means the runbook's
  task → dataset → PV order is complete rather than missing a step.

## Amendment (2026-12-04) — batch 2, where the scheme meets its own scale

Fourteen config volumes moved, and for the first time the driver was asked to create more than a
handful of claims at once. It did not hold. Fourteen concurrent `CreateVolume` calls dropped the
controller's TrueNAS websocket session (`truenas: not connected`, `context canceled`), and the
sidecar's `--timeout=60s` finished the job — **every PVC came back `Bound`**, four without an NFS
share (unmountable) and four with a share but **no snapshot task**: mountable, healthy by every
Kubernetes-side check, and exactly the unscheduled volume this ADR is about.

That is a new failure mode and it belongs here rather than in the runbook alone, because it changes
what "the class declares the schedule" is worth. The class is a *request*; the task exists only if
`CreateVolume` ran to completion. The driver's idempotent early return then makes the breakage
self-perpetuating: a retry against the half-created dataset returns the class parameters as
`volumeAttributes` and creates nothing, so the PVC never repairs itself. The volume has to be torn
down and created again.

Three rules come out of it, all now in `docs/storage-snapshots.md`: create a few claims per
reconcile, not fourteen; verify dataset, share **and** task on the appliance after any bulk create;
and rebuild rather than patch a broken volume. And an upstream report is owed — a half-created
volume should fail `CreateVolume` instead of succeeding.

The rest of the batch went as designed. Eight apps switched onto thirteen tiered claims (twenty
counting batch 0–1), every copy verified on three axes and re-synced to a zero delta with the app
stopped, eight apps back at 1/1 with no errors, and the appliance left with exactly one task per
non-`scratch` volume — **18 tasks for 18 volumes**, nothing leaked. One old dataset is stuck on a
ZFS unmount (`dataset is busy`, the ADR-0013 shape) and needs `zfs unmount -f` from the appliance's
root; nothing references it while it waits.

Two conventions settled here for the volumes still to come. **Claim names describe contents, never
tier** (`jellyfin-metadata`, `moviepilot-settings`, `qbittorrent-state`), and where a chart's own
name was already the good one, a sharper word replaces it because the old object still exists at
apply time and cannot share the name. And **a claim's name can live outside its PVC file**:
`autosubs` reads `MODELS_PVC` from a ConfigMap to build the GPU Job it creates at runtime, and
renaming the claim without that line would have left every subtitle job `Pending` on a claim that
does not exist — hours later, in a Job, where nobody would connect it to a migration.

## Amendment (2026-12-05) — batch 3, and the estate on the tiers

The last three multi-claim apps moved (`hath`, `lanraragi` ×4, `syncthing` ×2), and with them the
NFS side of the migration is done. The appliance now carries **25 `pool.snapshottask` entries for
25 non-`scratch` volumes** — one per volume, nothing leaked, nothing unscheduled — across
`snap90d` (3), `snap30d` (13), `snap14d` (7) and `snap7d` (2), with `scratch` holding the two
regenerable caches and contributing none. `nova/k8s` is down from 52 datasets to 28, of which one
is live (`valkey`, the last `-retain` claim) and three are stuck.

Two things batch 3 added to the record, both about time rather than correctness:

- **A copy's cost is its file count, not its size.** `lanraragi-library` (46 GiB, 25,653 files) took
  75 minutes over NFS; `syncthing-folders` (11 GiB, **95,383** files — a code workspace under
  `.git`, migrated whole by decision) took 3 h 20. Every file is a round trip, so the small-object
  tree crawls at ~10 files/s whatever the link does. Anyone budgeting a future migration from the
  volume's size will be wrong by an order of magnitude; budget from `find -type f | wc -l`.
- **`dataset is busy` is not a timer.** Three retires stuck on a ZFS unmount that not even
  `zfs unmount -f` as root clears; they wait for a NAS reboot (#502). They stuck at 15 s, 15 s and
  95 s after the last unmount, so the "wait for the lease" reading is wrong. The one ordering every
  clean retire shared and the stuck ones did not: **all copy pods in the namespace finished and gone
  before the app pod stops.** That is the runbook's rule now, and it is labelled a hypothesis.

The decision itself — five classes, one `datasetPath` per tier, the schedule read once at
`CreateVolume` — has needed no amendment through 27 volumes. What the batches changed is only the
procedure around it.

## Amendment (2026-12-25) — the stuck unmount has a release that is not a reboot

The batch-3 note above ("not even `zfs unmount -f` as root clears; they wait for a NAS reboot") is
half right. `-f` really does nothing on Linux — OpenZFS maps it to `MNT_FORCE`, which the kernel
honours only for filesystems that implement `umount_begin`, and ZFS does not — but the reboot was
never the ingredient. The kernel's lazy unmount is: `umount -l /mnt/<handle>` on the appliance
returned at once on `snap30d/pvc-ed6ebd31…` (25.10.8, OpenZFS 2.3.9), in the state the batch-3
three were recorded in — share gone, export table empty, nothing in `fuser`. Underneath sat the
second shape, ADR-0099's stale NFSv4 open (`magpie/log-v1.bin`, still listed for `home-cp-2`),
which a lazy unmount does not touch: it frees the mount, not the superblock, and the `DELETE`
kept refusing until that one client's lease was expired by hand
(`echo expire > /proc/fs/nfsd/clients/<id>/ctl`); the next `DeleteVolume` deleted it, PV and all. The holder is knfsd's
cernel-side reference, not a wedge, and the reboots that released the earlier ones were the blunt
version of both steps. The decision is untouched; `docs/storage-snapshots.md` › "Deleting" carries
the procedure in place of the reboot window: `umount -l`, read `/proc/fs/nfsd/clients/*/states`,
expire the one client if an open is still there, `DELETE`.
