# The iSCSI volumes carry a tier too, and something has to prune the recovery points

Status: Accepted (2026-12-05). Continues ADR-0055 — which built the five NFS tiers and reserved
`home-ops/iscsi/<tier>` for this — and supersedes nothing. Amended by [ADR-0090](0090-configmap-python-blocks-are-generated-from-py-sources.md) (2026-12-17): the reaper's source is `infrastructure/database/cnpg-reaper/reaper.py` beside its ConfigMap, whose `reaper.py` block is generated from it; the stdlib-in-a-ConfigMap runtime is unchanged. #488 is the issue; the runbook is
`docs/storage-snapshots.md`.

ADR-0055 ended by naming two things out of scope: `pg-cluster`, because migrating it is a restore
drill in disguise, and the three monitoring volumes, because they "wait for the reserved
`home-ops/iscsi/<tier>` path". This is that path, and doing it turned up a second, larger gap that
the issue had assumed was already closed.

## What was actually there

Measured 2026-12-05, before anything was written:

- **Five iSCSI PVCs, all flat.** `pg-cluster-1`, `pg-cluster-2`, `vmsingle`, `vlsingle`,
  `vmalertmanager`, every one behind `truenas-iscsi-retain` with no `datasetPath`, so every zvol sat
  at `nova/pvc-<uuid>`. **None of them had a `pool.snapshottask`** — the cluster's 25 tasks were all
  under `home-ops/nfs/*`. The driver was never asked to schedule anything for a block volume.
- **PGDATA was nevertheless full of snapshots**: 308 on `pg-cluster-1`'s zvol and 9 on
  `pg-cluster-2`'s, 29.3 GiB together, every one named `snapshot-<uuid>` — CNPG's `volumeSnapshot`
  path, not a task. 316 `VolumeSnapshot` objects and 363 `Backup` objects in `database`.
- **Every one of the 316 `VolumeSnapshotContent` is `deletionPolicy: Retain`** (verified on the
  objects, not inferred): the policy is copied from the class at creation, so it is a property of
  each content and not of anything that changes later.

## The gap the issue got wrong: `retentionPolicy` cannot prune these

#488 proposed deciding "`ScheduledBackup` sets no `retentionPolicy`" before migrating. That premise
is half right — nothing prunes these — and the implied fix does nothing. In CNPG 1.30.2, the
deployed version, **`spec.backup.retentionPolicy` is consumed in exactly one place**:
`pkg/management/postgres/backup.go:229`, inside `backupMaintenance`, where it is handed to
`barmanCommand.DeleteBackupsByPolicy(..., barmanObjectStore, ...)`. The CRD says the same ("currently
only applicable when using the BarmanObjectStore method"), `ScheduledBackupSpec` has no retention
field at all, and there is no pruner anywhere under `pkg/reconciler/`. Upstream tracks it as
cloudnative-pg#6009 (open since 2024-11, 46 👍); its sibling #11605 reports ~365 `Backup` objects per
cluster after a year — this cluster's number is 356.

One more trap, because it reads like a contradiction of ADR-0013: the snapshot appendix says
"VolumeSnapshot objects created by CloudNativePG are retained after deleting the Backup object that
originated them". That describes `snapshotOwnerReference: none`, which is the **CRD default**. This
cluster sets `backup`, and the live objects carry `ownerReferences → Backup (controller: true)`, so
deleting a `Backup` does garbage-collect its `VolumeSnapshot`. Ownership decides deletion here; the
sentence is about somebody else's default.

## Decision

**1. The iSCSI volumes get the same tier scheme, with a class per window that has a member.** Two
new classes in `infrastructure/storage/storageclass-iscsi-tiers.yaml`:
`truenas-iscsi-snap30d` (PGDATA) and `truenas-iscsi-snap7d` (the two stores), at the same minutes as
their NFS twins (`20 3`, `40 3`) and with the iSCSI parameter set carried per class — `16K`
volblocksize, LZ4, `iscsi.blocksize: 4096`, `datasetPath: home-ops/iscsi/<tier>`. `Retain` on both,
because PGDATA is the one volume whose dataset must outlive any CR mistake. Unlike the NFS set there
is no `snap14d`/`snap90d`/`scratch`: **a class earns its existence from a member**, and adding one
later is a class plus a migration, never an edit. (Amended 2026-12-09: `truenas-iscsi-snap30d`
takes its second member, agent-fs's claim; ADR-0062's amendment records why.)

**2. PGDATA's tier is a floor under CNPG's chain, not a second recovery mechanism.** CNPG's
twice-daily `volumeSnapshot` chain stays the recovery path (ADR-0013 owns it, and its freshness alert
is what makes a paused schedule visible). The class's 30-day task is the same ZFS mechanism with a
different scheduler, and its one unique property is what makes it worth the space: **it survives
losing the `VolumeSnapshot`/`Backup` objects the recovery path lives in**, and any of its snapshots
can be adopted back into k8s with a hand-built `VolumeSnapshotContent`. 30 days because PGDATA is
irreplaceable and small; the marginal cost was measured at ~89 MiB per snapshot.

**3. CNPG's snapshots move to a second `VolumeSnapshotClass`, `truenas-csi-pruned`, whose
`deletionPolicy` is `Delete`.** The cluster default stays `Retain`, so hand-taken and temporary
snapshots keep the policy that cannot lose data to an object delete, and "the object is the
snapshot's whole life" is confined to the family something prunes on purpose. Flipping the default
would have been simpler and would have made ADR-0013's own drill objects destructive.

**4. The pruning is a reaper this repo owns** — `CronJob/database/cnpg-reaper`, ~240 lines of
stdlib Python in a ConfigMap (source `infrastructure/database/cnpg-reaper/reaper.py`, its block
generated — [ADR-0090](0090-configmap-python-blocks-are-generated-from-py-sources.md)), per Cluster
that carries a `home-ops/reaper` annotation whose value is
its keep count. It keeps the newest N *completed* `Backup` objects, and it is bounded by three
interlocks: it never deletes the newest completed backup; it refuses the whole Cluster when the
newest completed backup is already older than 24h (a broken chain must not lose its remaining
evidence to the job that runs on a timer); and a delete that fails makes the run exit non-zero so the
Job goes red. It deletes each `VolumeSnapshot` **before** its `Backup` rather than trusting
owner-reference GC, because a `Retain` content makes the GC free the object and not the space. Its
own silence is watched (`VMRule/cnpg-reaper`): never-ran, stopped, suspended, and a run that failed
without a later success.

Membership is the annotation, never the namespace — on the day this shipped the namespace also held
`pg-cluster` and every recovery point in it, and a namespace-wide rule would have pruned them on the
reaper's first run. Count rather than age for the same class of reason: a paused schedule must not
shrink the window to nothing.

**5. `pg-cluster` becomes `pg`, by copy, not by restore.** A sixth decision hides in the fifth, and
it is the one the driver forced: **restoring onto the new class is not a migration**. In
`truenas-csi` v1.4.0 `createVolumeFromSource` returns one branch *before* the three create functions
that call `createSnapshotTaskFromParameters`, so a restored volume gets no task and no error at all;
it builds the iSCSI extent with `defaultISCSIBlocksize` (512) instead of the class's 4096; and the
new zvol is a ZFS clone whose origin is the old dataset, which then cannot be destroyed until the
clone goes. All three are silent, permanent, and on the one volume where they matter most. So the
new Cluster is bootstrapped with `pg_basebackup` into a volume the driver creates empty, which has
none of them.

The copy needs both Clusters alive, so the name had to change — and it is chosen once, because the
name is baked into 14 DSNs, `VMPodScrape`'s instance selector, two `VMRule` literals, the
`ScheduledBackup`'s name, and the Cluster's own certificates.

What that copy connects **as** is not what it looks like, and the first attempt got it wrong twice
in opposite directions. The login is `externalClusters[].connectionParameters.user`; without it
libpq uses the OS user, `postgres`, which has no hba entry. `bootstrap.pg_basebackup.secret` is the
credential for the NEW cluster's application owner, not the source's — so it was wiring
`pgbootstrap`'s password to the destination while the Job still logged in as `postgres`. And a
managed role with `replication: true` gets the attribute but **never an hba line**: the operator's
generated `pg_hba.conf` grants `replication` only to its own `streaming_replica` cert user, and
`host all all all scram-sha-256` does not match the `replication` database. So the source Cluster
carries one `spec.postgresql.pg_hba` line — `hostssl replication pgbootstrap all scram-sha-256`,
appended and reload-only — which is the only edit this migration makes to it. All three failures
have the same symptom: the Job logs "DB not available, will retry" every five seconds, forever,
having moved zero bytes. Worse, the operator sets `Initialized=True` as soon as the Job exists
(`Status.Instances > 0`), so a bootstrap that fails leaves a Cluster that believes it finished and
will never retry — it has to be deleted and recreated, not edited. `pg` (`pg-rw.database.svc.cluster.local`)
stops encoding a generation; `pg-cluster-next` would have been permanent.

## What this costs, stated

- **Two snapshot families now share PGDATA's zvol, deliberately.** They prune independently (the
  appliance by `auto-…` names and lifetime, the reaper by `snapshot-…` and count) and neither is
  a backup: both sit on the same pool. A reader who finds two families must know which is
  authoritative — CNPG's is, and the class's is the floor under it.
- **The reaper is now the only thing bounding recovery points, so its own failure is a storage
  event.** That is why it carries four alerts and an audit ConfigMap, and why "the job is green" is
  not the check — `kube_cronjob_status_last_successful_time` is.
- **The class keys are permanent in the way ADR-0055 described.** `snapshot.*` and `datasetPath` are
  read once; there is no update path. Changing these numbers is another migration.
- **`Retain` plus a schedule is a leak with a long fuse**, unchanged from ADR-0055: `DeleteVolume` is
  what deletes the task, so a `snap*` PVC deleted without the runbook's steps leaves a dataset whose
  task keeps snapshotting it forever.
- **The three monitoring claims were recreated empty rather than copied** (1.8 GiB of series, 14 days
  of logs, 544 KiB of silences). `storageClassName` is immutable and both claim shapes fix the name,
  so the class could only land on a claim created after the old one was gone; the copy alternative
  was a maintenance window plus binding each old PV to a temporary claim, for data that is bounded
  and replayable by definition. The runbook records the two deadlocks that walk produced — a
  `pvc-protection` guard held by the operator's own replacement pod, and a recreated StatefulSet
  adopting the claim it was supposed to replace — because the naive order hangs.
- **A 30-day rollback window is spent on the appliance, not in k8s.** The old Cluster's CR and
  `ScheduledBackup` are deleted at the cutover (their `Backup`/`VolumeSnapshot` objects are not, and
  survive because of `snapshotOwnerReference: backup`), and the two old datasets — with the 317 ZFS
  snapshots in them — are destroyed only after that window. Until then the cluster's most valuable
  data exists in two places, which is the point.

## Amendment (2026-12-05) — the cutover ran, and two of its premises were wrong

The migration is done: `pg` serves every app, `pg-cluster` is deleted, its 318-snapshot
datasets live out the window as Released PVs, and its 357 Backups + 314 VolumeSnapshots
survive as ownerless objects. Two things the plan stated turned out to be false, and both
would have destroyed recovery points if taken at face value.

**1. ADR-0013's "deleting the ScheduledBackup is safe" is only half true.** It is right that
`Backup` objects own their snapshots under `snapshotOwnerReference: backup` — but the Backups
themselves are owned by the **ScheduledBackup** (`backupOwnerReference: self`, `controller:
true` on all 357). Deleting `ScheduledBackup/pg-cluster-daily` would therefore have
garbage-collected every Backup, and with them the 150 snapshots they own. Separately, 164 of
the 314 snapshots were still owned by the **Cluster** itself — the pre-2026-09-24
`snapshotOwnerReference: cluster` ones ADR-0013 said it had stopped producing — so deleting
the Cluster would have taken those too. The cutover stripped `ownerReferences` from all 671
objects *before* deleting either owner (357 + 314, zero failures), verified the mechanism on
a throwaway owner/dependent pair in both directions, and counted afterwards: **357 / 314,
identical**. The rule for the next retirement: *the owner chain is read from the objects,
never from the ADR, and it is cut before any owner is deleted.*

**2. A DSN merge IS the cutover.** The runbook's "quiesce, verify, flip" assumed the flip was
a separate, human-gated step. It is not: the DSNs were on `main` from the Cluster-rename PR
onward, so the next unrelated merge made Flux roll all 13 writers at once. The copy landed at
~08:43Z and each app cut over when its pod restarted (08:46–08:54Z); seven rows were written
to the old cluster in that gap (moviepilot `outboxmessage` ×6, qui ×1). They are not lost
user data — both tables are append-only work-queue / transfer-history, and `pg` holds the same
`min(id)` plus everything newer — but the "quiesce first" step never ran as designed. The
correct procedure is to treat the merge that ships the DSN change as the window itself, or to
ship DSNs in a PR that is merged *inside* the window.

**3. The Database CRs move by delete-and-recreate under `retain`, not by edit.**
`Database.spec.cluster` is CEL-immutable (`self == oldSelf`); the first attempt to rename 14
CRs in place was refused by Flux's dry-run and blocked the whole Kustomization. `retain` was
verified live to make the delete a no-op on the server, and the recreated CRs **adopted** the
copied databases (validation only in the operator log, 15/15 intact, row counts
identical-or-higher). Adoption needed no credential work because `pg_basebackup` carried
`pg_authid`.

## Amendment (2026-12-14) — a 429 from the API server is not a failed run

The Job's first casualty was not a bug in the reaper. On 2026-12-13 at 16:17Z the pod
(`cnpg-reaper-29952977-npt9r`) died on `HTTPError: 429 Too Many Requests` while listing
`backups`, and `backoffLimit: 2` re-ran it ten seconds later into a clean 17-Backup run. The
refusal came from the **watch cache**, not from API Priority and Fairness: `Cacher.GetList`
(apiserver v1.35.10) returns `errors.NewTooManyRequests(...,
calculateRetryAfterForUnreadyCache(downtime))` whenever `ResilientWatchCacheInitialization`
(KEP-4568) finds that resource's cache uninitialized — a LIST that sets a selector is
refused rather than delegated to etcd. Both counters that would have indicted a limiter were
zero on every apiserver (`apiserver_flowcontrol_rejected_requests_total`,
`apiserver_dropped_requests_total`), while `apiserver_request_total{code="429",
resource="backups",verb="LIST"}` was 1 on `192.168.9.11`; that single sample, not the
traceback, is what names the mechanism.

The program now resends 429 and 503, honouring `Retry-After` (KEP-4568 sends
`min(30, max(1, exp(0.06 * downtime)))`), so the recovery happens inside the run instead of
after a whole Pod has died — which also means the audit ConfigMap is still written. The rule
this leaves behind: *a 429 on a LIST is the server's own cache state, and a client that
treats it as fatal reports a healthy cluster as broken.* The alert was already right —
`CNPGReaperRunFailed` requires `and ... succeeded == 0`, so this run never paged.

## Amendment (2026-12-16) — the window closed at day 11, and two of its close steps were wrong

The step #526 dated to 2027-01-04 ran on 2026-12-16, eleven days into the window, by operator
decision: the pool was 77% used with 19.5 TiB free, so the reclaim (≈59 GiB measured) bought list
hygiene rather than space, and the remaining nineteen days were a rollback target eleven days of
writes had already made expensive to use. Two of the close procedure's own steps were wrong, and
both would have produced the dangling-handle state the order exists to prevent.

**1. A dynamically provisioned `VolumeSnapshotContent` keeps its handle in `status.snapshotHandle`,
not `spec.source.snapshotHandle`.** The `jq` #526 printed read the spec, matched **0 of 317**, and
would have left every content behind while step 4 destroyed the datasets — the very failure the
issue's ordering warning names. `spec.source.volumeHandle` is the field to select on, because it is
the one that dangles. The order matters for a second reason the issue did not state: the contents
carry `volumesnapshotcontent-bound-protection` and sit in `Terminating` until the `VolumeSnapshot`
that names them is gone (that snapshot's own `volumesnapshot-as-source-protection` releases within
a couple of minutes).

**2. A hand-made milestone `VolumeSnapshot` carries no `cnpg.io/cluster` label**, so the label-driven
steps never see it. Three of them — `pre-pg18`, `post-pg18-baseline` and `pre-talos114`, 46 to 98
days old — lived inside the primary dataset with their ZFS snapshots present, and only the recursive
destroy would have taken them; they went with it, by explicit decision recorded in #526. The 21
`nova/k8s` `Retain` contents ADR-0013 keeps as July evidence are the same shape found from the other
direction: by content, never by label.

The rule this leaves behind: *a close procedure is verified by what it would leave behind, not by
what it deletes.* `0 Backups / 0 VolumeSnapshots / 0 contents / 404 on both datasets` is the
assertion; "the label filter ran" is not. As measured after the run: 357→0, 314→0, 317→0, 2 PVs→0,
pool free 19965→20024 GiB, `mise run pv-audit` clean.

## Consequences

- `CONTEXT.md` gains **Recovery-point reaper** and loses the "five NFS classes" reading of **Snapshot
  class**; **Recovery point** now names `pg`.
- The follow-up is a second, dated step: delete the old `Backup`/`VolumeSnapshot` objects, destroy the
  two old datasets, then delete their `Released` PVs (#526, due 2027-01-04 — it ran on 2026-12-16 at
  day 11 instead; see the amendment above). **The class did not wait
  for it.** `truenas-iscsi-retain` was deleted with the `pg-cluster` CRs in #524, so the window's two
  `Released` PVs named a class that does not exist — the exact puzzle the next clause was written
  to avoid. Nothing was lost (both datasets and all 318 snapshots stayed on the appliance until the
  close), but using the rollback would have cost one hand-made `StorageClass` first; #526 carried that
  as a precondition.
  (Amended 2026-12-07, after the order was checked against the live cluster; closed 2026-12-16,
  before the class was ever rebuilt.)
- If CNPG ever implements volume-snapshot retention, #6009 is the signal: the reaper becomes
  redundant, and the correct move is to delete it rather than to keep two bounds. Nothing in this
  design depends on its staying.
