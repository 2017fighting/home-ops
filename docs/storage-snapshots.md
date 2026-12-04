# PVC snapshots: migrate, restore, delete

The procedures ADR-0055 owes. Read the ADR for the *why*; this is the *how*, and it assumes the
five classes in `infrastructure/storage/storageclass-truenas-nfs-snapshots.yaml` exist.

The one sentence that explains every step below: **the schedule is the StorageClass's, and the
driver reads it exactly once, when it creates the volume.** Everything here exists because of that
— a volume cannot be re-tiered in place, and a volume that is not created by a `CreateVolume` the
driver performed has no schedule at all.

## Verify that a volume is actually scheduled

Read the task back out of the appliance; do not infer it from the PVC's class. The PV's
`volumeHandle` names the dataset, and the task is keyed to that name.

```bash
# 1. the dataset
kubectl get pv -o json \
  | jq -r '.items[] | select(.spec.claimRef.name=="<pvc>") | .spec.csi.volumeHandle'
#   -> nova/home-ops/nfs/snap30d/pvc-<uuid>

# 2. the task, on the NAS (bearer token from the driver's Secret)
sops -d infrastructure/storage/truenas-csi-secret.sops.yaml \
  | yq '.stringData."api-key"' > /dev/shm/tn.key && chmod 600 /dev/shm/tn.key
curl -s -H "Authorization: Bearer $(cat /dev/shm/tn.key)" \
  "https://truenas.example.com/api/v2.0/pool/snapshottask" \
  | jq -r '.[] | select(.dataset|test("pvc-<uuid>")) | "\(.id) \(.enabled) \(.dataset) \(.lifetime_value)\(.lifetime_unit)"'
rm -f /dev/shm/tn.key

# 3. what it has produced so far
curl -s -H "Authorization: Bearer <key>" \
  "https://truenas.example.com/api/v2.0/pool/snapshot?limit=0" \
  | jq -r '.[] | select(.id|test("pvc-<uuid>@")) | .id'
```

A task exists from the moment `CreateVolume` returns, but **its first snapshot is not until the
next scheduled minute on the appliance's clock** — a volume migrated at 14:00 has nothing to restore
from until 03:20 the next morning.

## Migrate one PVC onto a tier

`spec.storageClassName` is immutable, so this is always "a new PVC, then move the data". The copy
is `rsync` **on the NAS**, not over NFS: same pool, disk-bound, and it leaves the driver's bookkeeping
(NFS share, `nfsPath`, `refquota`) untouched.

```bash
ns=<namespace>; pvc=<pvc>; tier=<snap90d|snap30d|snap14d|snap7d|scratch>

# 1. the desired class, in git — this is the change the PR carries
#    (app-template: persistence.<name>.storageClass; standalone: a pvc.yaml)

# 2. quiesce the app
kubectl -n "$ns" scale deploy/<app> --replicas=0     # or the StatefulSet / HelmRelease's replicas

# 3. let Flux create the new PVC. The driver now creates the dataset, the NFS share and —
#    because this is a CreateVolume and not a restore — the snapshot task.
flux reconcile kustomization apps -n flux-system
kubectl -n "$ns" get pvc                          # both the old and the new claim, both Bound

old=$(kubectl -n "$ns" get pv $(kubectl -n "$ns" get pvc "$pvc" -o jsonpath='{.spec.volumeName}') \
        -o jsonpath='{.spec.csi.volumeHandle}')     # nova/k8s/pvc-<old-uuid>
new=$(kubectl -n "$ns" get pv <new-pv> -o jsonpath='{.spec.csi.volumeHandle}')  # nova/home-ops/...

# 4. copy on the NAS. -aHAX --numeric-ids keeps ownership, ACLs and xattrs; running as root on
#    the appliance bypasses the driver's mapall, so what lands is what the source held.
ssh truenas.example.com \
  "rsync -aHAX --numeric-ids /mnt/$old/ /mnt/$new/ && du -sh /mnt/$old /mnt/$new"

# 5. start the app and check its data before step 6 makes the old copy unreachable-by-accident
kubectl -n "$ns" scale deploy/<app> --replicas=1
```

Budget the copy at the pool's write speed (~300 MB/s), not the network's: 200 GiB is 11–22 minutes
of downtime, which is why the large volumes migrate in their own window.

```bash
# 6. retire the old claim. ORDER MATTERS — see "Deleting" below.
kubectl -n "$ns" delete pvc "$pvc"
```

For a `scratch` volume — and for a cache whose contents are cheaper to regenerate than to copy —
skip step 4 entirely: create the new claim and let the app fill it.

## Restore from a scheduled snapshot

These are ZFS snapshots, so k8s cannot see them. Recovery adopts one into a
`VolumeSnapshotContent` using the "pre-provisioned" convention. Three objects, in this order.

```bash
# the exact handle, from the appliance (see "Verify" above)
handle='nova/home-ops/nfs/snap30d/pvc-<uuid>@auto-2026-12-05_03-20'
```

```yaml
# 1. the VolumeSnapshot, deliberately Pending — it names content that does not exist yet
apiVersion: snapshot.storage.k8s.io/v1
kind: VolumeSnapshot
metadata:
  name: restore-vaultwarden
  namespace: vaultwarden
spec:
  volumeSnapshotClassName: truenas-csi
  source:
    volumeSnapshotContentName: restore-vaultwarden
```

```bash
kubectl -n vaultwarden get volumesnapshot restore-vaultwarden -o jsonpath='{.metadata.uid}'
# 2. paste that uid into volumeSnapshotRef.uid below, then apply
```

```yaml
# 3. the Content that adopts the ZFS snapshot. deletionPolicy: Retain — no CSI path may ever
#    delete this snapshot, and `source.snapshotHandle` is the whole point of the object.
apiVersion: snapshot.storage.k8s.io/v1
kind: VolumeSnapshotContent
metadata:
  name: restore-vaultwarden
spec:
  volumeSnapshotClassName: truenas-csi
  deletionPolicy: Retain
  driver: csi.truenas.io
  source:
    snapshotHandle: nova/home-ops/nfs/snap30d/pvc-<uuid>@auto-2026-12-05_03-20
  volumeSnapshotRef:
    name: restore-vaultwarden
    namespace: vaultwarden
    uid: <uid from step 1>
```

```yaml
# 4. a PVC from it. storageClassName: truenas-nfs-scratch, NOT the app's tier — a volume created
#    from a snapshot gets no snapshot task (ADR-0055), so putting it on a snap* class would be a
#    lie the class cannot keep.
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: restore-vaultwarden
  namespace: vaultwarden
spec:
  accessModes: [ReadWriteOnce]
  storageClassName: truenas-nfs-scratch
  dataSource:
    apiVersion: snapshot.storage.k8s.io/v1
    kind: VolumeSnapshot
    name: restore-vaultwarden
  resources:
    requests:
      storage: 5Gi
```

Mount it in a throwaway pod, take what you need, then delete the PVC (`Delete` on `scratch` really
does free the dataset). If the restore is meant to *become* the app's volume, recreate it as a plain
PVC on the right tier and `rsync` into it — the same walk as a migration, for the same reason.

## Deleting a `snap*` PVC

`Retain` means `DeleteVolume` never runs, and `DeleteVolume` is what calls
`deleteSnapshotTaskForDataset`. A PVC deleted without the steps below leaves a dataset whose
periodic task keeps snapshotting it **forever** — invisible, unbilled, and on a pool with 20 TiB
free of 87. Fixed order, or the task outlives the data it was protecting:

```bash
handle=nova/home-ops/nfs/snap30d/pvc-<uuid>

# 1. the task — this is what stops new snapshots appearing
curl -s -X POST -H "Authorization: Bearer <key>" -H 'Content-Type: application/json' \
  https://truenas.example.com/api/v2.0/pool/snapshottask/delete <task-id>

# 2. confirm nothing new arrived (compare against step 1's list after a few minutes)

# 3. the dataset, and with it every snapshot it held
ssh truenas.example.com "zfs destroy -r $handle"

# 4. the Released PV, and any KEEP entry in scripts/pv-audit.py that named it
kubectl delete pv <pv>
```

Deleting the PVC before step 1 is recoverable (do 1–3 anyway); deleting the dataset before step 1
is not, because the task then has nothing to snapshot and TrueNAS will start failing it silently.

## Known gaps

- **Nothing alerts on a stopped task.** A `pool.snapshottask` that stops does not fail, does not age
  and cannot be seen from k8s — the shape ADR-0013 recorded for a suspended `ScheduledBackup`. Until
  the deferred alert exists, a tier that stopped working looks exactly like one that is working, and
  the only detector is the "Verify" section run by hand.
- **A tier change is a migration**, not an edit: the `snapshot.*` keys reach no volume that already
  exists.
- **`pg-cluster` and the three monitoring iSCSI volumes are not on this path.** `pg-cluster` has its
  own recovery-point chain (ADR-0013); the monitoring volumes wait for the reserved
  `home-ops/iscsi/<tier>` path.
