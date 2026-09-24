# Database backups: the scheduled snapshot is dead, so recovery is a manual `pg_dump` before irreversible migrations

Status: Superseded by ADR-0013 (2026-09-24).

> **This ADR is retained for the record but its conclusions no longer stand.** ADR-0013
> re-examined the same incident and found that (a) the pause was mostly caused by the
> instance manager being unreachable, not by the snapshot path, (b) 22 recovery points were
> destroyed by a file move because of `snapshotOwnerReference: cluster`, and (c) the actual
> defect was that nothing consumed the freshness metrics CNPG was already exporting. The
> scheduled backup is un-suspended as of ADR-0013; read that instead.

`ScheduledBackup/pg-cluster-daily` (namespace `database`) has been `suspend: true` since **2026-07-18** — 66 days at the time of writing. It ran as designed from 2026-07-09 to 2026-07-18 (~164 snapshots of `pg-cluster-1`) and was paused once `truenas-csi` VolumeSnapshots of the cluster's PVC began failing with `DeadlineExceeded … stream terminated by RST_STREAM with error code: CANCEL`. The pause was pragmatic and became permanent; nothing has re-enabled it, and no replacement mechanism was stood up. The shared `pg-cluster` therefore carries 13 application databases (440 MB total) with **no recurring backup**.

Recovery is not zero, and the distinction matters: 166 VolumeSnapshots remain in the `database` namespace under the `Retain` deletion policy — the ~164 scheduler snapshots, plus two **manual** baselines taken at the PG 17→18 cutover (ADR-0006) on 2026-09-09 (`pg-cluster-pre-pg18-20260908`, `pg-cluster-post-pg18-baseline-20260908`). Those two are currently the most recent recovery points for every app database. Nothing produces new ones. This ADR records the resulting posture deliberately, because the `suspend: true` line looks like leftover debris to a future reader — and un-suspending it without fixing the underlying failure would only resume nightly failures against the same `truenas-csi` path.

## Considered Options

- **Manual `pg_dump` before any irreversible data operation (chosen, interim)** — the rule until automation returns. Precedent: the MoviePilot V2→V3 cutover (#43), whose alembic chain is **43 hops** (`a8c4e2f6b1d9` → `c8e4a1f7b2d6`) and cannot be reverted by swapping the image back, because V3's media-identity/music/event tables do not convert to V2. Dumps are small (moviepilot 5 MB compressed; the whole cluster 440 MB), so the cost is minutes. Recorded here so the habit is not mistaken for diligence and silently dropped.
- **Switch the Backup CR to `method: objectStore` (barman-cloud to R2/MinIO)** — sidesteps the failing `truenas-csi` snapshot path entirely by streaming WAL/base backups to object storage we already run. Not rejected on merit; deferred to the tracked issue (#44) rather than widened into the MoviePilot upgrade.
- **Fix the `truenas-csi` snapshot timeout, then un-suspend** — keeps the existing `volumeSnapshot` method and the retained-snapshot lineage. Also open in #44; it depends on the CSI driver rather than on anything in this repo.
- **Treat the pause as permanent and close the question** — rejected as a default: an unrecorded absent backup reads as an accident to everyone except whoever paused it, and the PG18 baselines will age into uselessness without anyone noticing.

## Consequences

- Every operation that rewrites application data irreversibly must be preceded by a manual `pg_dump`, recorded in the ticket. This is a procedural control, not a technical one — it fails silently if it is forgotten, which is why it is written down.
- The 166 retained snapshots are recovery points, not a backup strategy, and they never expire (`Retain`). They cover the PG18 cutover era; anything written since 2026-09-09 through 2026-09-23 is covered only by them, and everything after is covered by nothing.
- `suspend: true` in `infrastructure/database/cnpg-cluster/scheduled-backup.yaml` is intentional and carries its original comment. Fixing #44 means replacing this ADR, not editing that one line.
