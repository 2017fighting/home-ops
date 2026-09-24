# Database backups: the daily snapshot stays, ownership moves off the Cluster, and recovery-point freshness becomes an alert

Status: Accepted (2026-09-24). Supersedes ADR-0012.

`ScheduledBackup/pg-cluster-daily` was `suspend: true` from **2026-07-18 to 2026-09-24** (68 days). ADR-0012 recorded that pause as the posture. Investigating it overturned three of that ADR's premises and one of them was load-bearing, so this ADR replaces it rather than amending it.

## What the investigation actually found

**The pause was not caused by a broken snapshot path.** Classifying all 211 `Backup` objects in `database` by their `status.error`:

| Failure | Count | Cause |
|---|---|---|
| instance manager unreachable | 7 | `while getting pod: could not get instance status` — nothing to do with snapshots |
| CSI snapshot RPC deadline | 4 | the RST_STREAM / `DeadlineExceeded` the issue quotes |
| other | 1 | `Failed to check and update snapshot content` |

**58% of failures had nothing to do with snapshots**, and of the four that did, the snapshot itself was captured anyway: the operator's error is the k8s→CSI *handshake* timing out, not TrueNAS failing to snapshot. The sidecar's `--timeout=60s` (`infrastructure/storage/truenas-csi-driver.yaml`) is the cap, while the driver's own budget is 5 minutes — so a slow-but-working snapshot reads as a hard failure. Worst observed latency: **1024s**, which succeeded. Two consequences: raising the timeout reduces the failure rate but cannot fix the majority, and **the snapshot is not the thing that needs replacing**.

**The real defect is that nothing watched recovery-point freshness.** The instance manager already exposes exactly the right numbers on `:9187/metrics`:

```
cnpg_collector_last_available_backup_timestamp  → 2026-07-18T15:03:31Z
cnpg_collector_last_failed_backup_timestamp     → 2026-07-18T16:04:37Z
cnpg_collector_first_recoverability_point       → 2026-07-11T15:04:11Z
```

The cluster had three `VMPodScrape` objects in total (hath, traefik, smtp-relay) and **none in `database`**. A suspended `ScheduledBackup` does not fail, does not alert and does not age — so "no backup has run for 68 days" and "backups are healthy" were indistinguishable. That is the bug.

**22 recovery points were destroyed by moving one file — and `Retain` did not save them.** `snapshotOwnerReference` was `cluster`, so every `VolumeSnapshot` was a descendant of the `Cluster`. Commit `5f7229e` (2026-07-10T00:27 +0800) moved `cluster.yaml` into `infrastructure/database/cnpg-cluster/`; the live `Cluster` CR carries a **new uid and a creation timestamp of 2026-07-11T13:06:42Z**. Every snapshot taken in the intervening window is gone from **both** k8s and TrueNAS (the three pvc-5fbaf10f… objects that predate it survived *only* because the file move happened to leave that CR's uid alone). The `VolumeSnapshotClass` has been `deletionPolicy: Retain` since 2026-07-09 — it did not help, because Retain protects a `VolumeSnapshotContent` from the **CSI deletion path**, not a ZFS snapshot from an operator-invoked recursive dataset delete (the TrueNAS CSI driver's `DeleteVolume` passes `{recursive: true, force: true}`). This is the single most instructive fact in the incident: **ownership, not deletion policy, decides whether a recovery point survives.**

**A `volumeSnapshot` backup cannot be rolled back to an arbitrary point.** Verified three ways: CSI has no `GetSnapshotTimestamp` RPC; CNPG's `restore_command` is operator-owned (`/controller/manager wal-restore`), so a self-built script is not a valid value; and the WAL currently in `pg_wal` is byte-identical to the last archived WAL, so there is no redo to replay even if one could be pointed somewhere. `volumeSnapshot` recovers **to the snapshot**, and its `pg_controldata` budget is written at `startedAt` — i.e. ~13s *before* the snapshot is taken. Recovering "to the budget point" is not a thing this mechanism can do.

## Decision

1. **Keep `method: volumeSnapshot`.** The snapshot path works; only its timeout budget was misconfigured. Switching to `barmanObjectStore` (the issue's "objectStore" is not a valid enum value) or the Barman Cloud Plugin is **irreversible** — `spec.method` is CEL-immutable on `Backup` and `spec.backup.barmanObjectStore` is immutable on `Cluster`, each requiring a new Cluster CR, i.e. a second database instance. It is also *riskier*: configuring an object store makes `archive_command` a hard dependency of the primary (CNPG returns archiving errors to PostgreSQL, and a full `pg_wal` stops writes), where today an unconfigured `BarmanObjectStore` makes WAL archiving a silent no-op.
2. **`snapshotOwnerReference: cluster` → `backup`.** Verified against CNPG 1.30 source: the operator locates snapshots by the `cnpg.io/cluster` **label** (`volumesnapshot/catalog.go`), never by ownerRef, and nothing in the operator deletes `Backup` or `VolumeSnapshot` objects. Ownership therefore decides exactly one thing — the catastrophic one. Under `cluster`, deleting or replacing the `Cluster` garbage-collects every recovery point; under `backup` it does not, because the snapshot's owner is the operator-created `Backup`, which the `ScheduledBackup` in turn owns and nothing GCs. The new failure mode is strictly narrower: a `VolumeSnapshot` needs *some* `Cluster` to reference it, but not the same one and not the one that existed when it was taken — a fresh `Cluster` bootstraps from a named `VolumeSnapshot` via `spec.bootstrap.recovery.volumeSnapshots.storage` (API-verified to accept `kind: VolumeSnapshot`). **This is what makes recovery points outlive the thing that created them**, and it is the direct answer to the July incident.
3. **Un-suspend, densify the schedule to twice daily (03:17 / 15:17), and raise the snapshot deadline to 20 minutes** (`cnpg.io/volumeSnapshotDeadline`). Twice daily turns "one missed slot = one lost day" into half a day — and a missed slot is a real risk, since CNPG names a scheduled `Backup` deterministically per slot and **does not retry** it. 20m is wider than the worst observed success (17.1 min).
4. **Freshness and suspend become alerts, not hopes.** `VMPodScrape/database/cnpg-pg-cluster` plus `VMRule/monitoring/cnpg-backup` fire on a recovery point older than 20h, on a failure newer than the newest success, on `spec.suspend: true`, and on policy drift (target/online/snapshotOwnerReference) read back out of the API via kube-state-metrics custom-resource-state.
5. **`target: primary` is stated explicitly** in both the `ScheduledBackup` and the `Cluster`. The live value was `prefer-standby`, which is the CRD default rather than a repo decision; on `instances: 1` it degrades to the primary anyway, but an unstated default that silently decides which timeline every recovery point is taken on is worth pinning.

## Consequences

- **"Roll back the 43-hop alembic migration" is still a manual `pg_dump`, and now provably so.** The ADR-0012 habit survives, but for a sharper reason: the mechanism cannot express it. A pre-migration dump is the rollback artifact; a snapshot is a *floor* to cold-start from, not a point to rewind to.
- **Recovery points are a k8s-state asset, not a ZFS asset.** Recovering one requires the `VolumeSnapshot` (or `VolumeSnapshotContent` for orphan-adoption) plus a `Cluster` that references it. `VolumeSnapshotContent` **cannot** be a `bootstrap.recovery` source (API-enforced: only `VolumeSnapshot` / `PersistentVolumeClaim`), so a lost CR cannot be substituted by a handle.
- **PGDATA is protected by the PV's `Retain` reclaim policy, not by any finalizer.** `kubernetes.io/pvc-protection` is an in-use guard that the PVC-protection controller adds and removes based on whether a pod is using the claim — so when the `Cluster` is deleted and its pods go with it, the finalizer is removed and the PVC is collected. There is no manifest that can prevent that; the PV survives as `Released` and must be re-bound by hand (`spec.volumeName`) or bypassed via a bootstrap from a `VolumeSnapshot`.
- **Recovery points now outlive the `Cluster`, deliberately.** Under the old ownership they were descendants of it, and a `Cluster` recreate destroyed them. Under the new one a recovery point survives the cluster's deletion, and recovery is done by bootstrapping a *new* `Cluster` from the named `VolumeSnapshot` (`spec.bootstrap.recovery.volumeSnapshots.storage`), optionally with a `recoveryTarget` when a WAL source is configured. That is the shape the July incident needed and did not have.
- **Deleting or replacing `Cluster/pg-cluster` is no longer a recovery-point-destroying edit** — that was the whole point of the ownership change. It is still a serious operation (it takes the live `PGDATA` path with it, and there is no manifest-level guard against that: `kubernetes.io/pvc-protection` is an in-use guard the controller removes as soon as no pod uses the claim), so it still wants a ticket — but the blast radius is now "this cluster's downtime", not "every recovery point we have".
- Host-level ZFS snapshot tasks (`nova/data` daily/8d, `nova/important/app` daily/14d) and the `nova`+`backup` scrub schedule are the real silent safety net beneath all of this, and until now were documented nowhere. They are noted here because the volumeSnapshot path does not supersede them.
- The orphaned `VolumeSnapshotContent` objects (whose `volumeHandle` points at dataset paths that no longer exist after the `datasetPath: k8s` change) are inert: they cannot be restored from and hold no TrueNAS space, but they cannot be deleted from the k8s side either. Left in place deliberately — each is evidence of the July deletion, and clearing them would erase the only remaining trace of the 22 lost recovery points.
