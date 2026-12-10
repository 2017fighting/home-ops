# The tiers get a watcher, and it ships timestamps rather than ages

Status: Accepted (2026-12-06). **Superseded by [ADR-0073](0073-the-snapshot-watch-is-retired.md)
(2026-12-10): the watch was retired after four days**, its run having outgrown its own deadline once
the NAS lost half its memory. D1–D3 and D8 below remain the record of how to build one; the
component, its rules and its test stage are gone. Continues ADR-0055 (the five NFS tiers) and
ADR-0057 (the iSCSI ones,
and the reaper). #486 is the issue; the term is **Snapshot class** in `CONTEXT.md`.

ADR-0055 ended with a bullet that named this work and deferred it: "**Nothing watches these tasks
yet.** A `pool.snapshottask` that stops does not fail, does not alert and does not age — the exact
shape ADR-0013 recorded for a suspended `ScheduledBackup`, which read as 'healthy' for 68 days." This
is that alert, and building it changed four things the issue had already written down.

## What was actually there

Measured on 2026-12-06, before anything was written:

- **34 `pool.snapshottask` entries.** 25 tier tasks under `nova/home-ops/nfs/` (the batch 3 count in
  ADR-0055), **5** under `nova/home-ops/iscsi/` — the iSCSI tiers ADR-0057 added after #486 was
  filed — and 4 hand-made ones (`nova/data`, `nova/data/media`, `nova/important/app`,
  `nova/important/vmbackup`).
- **Nothing in the cluster could see any of them.** No k8s object represents a `pool.snapshottask`,
  so the only detector was the runbook's "Verify" section, run by hand.
- **The estate was healthy, which is why the gap was cheap to close.** Every tier dataset had a task
  and 2–3 `auto-…` snapshots; `nova/important/app` is the only disabled task (`enabled: false`,
  `state: {state: PENDING}`), by the decision recorded in ADR-0055.
- **The four facts the watch needs are all on the appliance already**: `pool.snapshottask` (present,
  `enabled`, `lifetime_value`/`lifetime_unit`, a structured `schedule` object), `pool/dataset?id=…`
  (the tier's `children[]`, each with its `creation`), and `pool/snapshot?dataset=…` (each
  snapshot's `properties.creation.parsed.$date`, epoch ms). Not `zfs/snapshot`, which is 404 on
  TrueNAS-25.10.4, and not the `*/query` REST verbs, which are 404 too.

## Decision

**1. It pushes the fact, not the derivative.** #486 sketched `truenas_snapshot_age_seconds` = now
minus the newest snapshot. That number is computed at push time, so it **freezes when the pusher
stops**: the last sample keeps reading "2 hours old" forever, and a dead watcher looks like a stable
tier. What goes out instead is `truenas_snapshot_newest_timestamp`, the snapshot's own epoch, and the
rule subtracts it from `time()`. A dead watcher then freezes a timestamp that keeps getting older,
which is the property that makes both failures one alert.

**2. The threshold is the task's cadence, not the tier's retention.** #486 sketched
`truenas_snapshot_max_age_seconds` = the class's retention, so that the rule needs no per-class table.
It needs no table and it does not work: a stopped `snap90d` task would stay silent for **90 days**,
i.e. until the coverage it was meant to provide had already expired — the #44 shape at tier scale. The
interval is derived from the class's own `snapshot.schedule` (`20 3 * * *` → 86400) and published as
`truenas_snapshot_interval_seconds`; the rule fires at 1.5x it, the same reasoning `VMRule/cnpg-backup`
uses for a 20h window against a twice-daily backup. Retention is still published, as information.

**3. The denominator is the live StorageClass list.** "Which datasets must have a task" is answered by
the objects that declare it: every StorageClass carrying `snapshot.schedule`, and the datasets under
its `datasetPath`. Three things follow, and all three are why this beat the alternatives (an appliance
path prefix, or the cluster's PVs). `truenas-nfs-scratch` drops out **by construction** rather than by
an exemption list in a program; a new tier is watched the day its class ships; and the half-created
volume from ADR-0055's batch 2 — a dataset with no task, `Bound`, healthy by every Kubernetes-side
check — is inside the denominator and therefore visible. It costs one cluster-scoped `get/list` on
`storage.k8s.io/storageclasses` and nothing else.

**4. Every consuming expression reads through `last_over_time(x[3h])`.** This is the decision the
issue could not have anticipated and the one a future reader will otherwise delete as noise. Measured
against VMSingle on 2026-12-06, with samples pushed at explicit timestamps exactly as the job does:

| Age of the newest sample | bare selector | `last_over_time(x[3h])` |
|---|---|---|
| 10 minutes | **0 rows** | 1 row |
| 30 minutes | **0 rows** | 1 row |
| 2 hours | **0 rows** | 1 row |
| 5 hours | 0 rows | 0 rows |

An instant selector stops seeing a pushed sample within minutes, so with an hourly push a bare
selector is empty for most of every hour: every `for:` would reset forever, and a genuinely disabled
task would email on the hour, every hour, for as long as it stayed disabled. A 3h range window is
three pushes — enough that one lost run does not blank the rules, and short enough that a stopped
watcher **resolves** the data alerts instead of leaving 30 frozen series firing against a 7-day
retention. That second property is why there is no inhibit rule and no silencing choreography.

**5. Five data alerts and four about the watcher, all `warning`.** `SnapshotTaskAbsent` (15m — a task
exists from the moment `CreateVolume` returns, so there is no "still being created" window), 
`SnapshotTaskDisabled` (15m — a decision, not a symptom), `SnapshotStale` (1.5x the interval, 30m,
gated on `task_present` so one cause is not reported as two), `SnapshotNeverProduced` (below), and the
watcher's own `SnapshotWatchNotRunning` / `Stopped` / `Suspended` / `RunFailed`, scaled to an hourly
cadence (3h, not the reaper's 24h/48h, which are sized for a six-hourly job). Severity stays `warning`
because that is the only severity anything else in this repo emits.

**6. `SnapshotNeverProduced` needs its own threshold, and the threshold is not a `for:`.** This is the
fifth shape #486's list did not have: a dataset with **no** `auto-…` snapshot pushes no
`newest_timestamp` at all, so no age comparison can see it — which is exactly what
`truenas_snapshot_task_present` was invented for. The grace is `time() - created > 1.5 x interval`,
read from the dataset's own creation epoch (already in the `pool/dataset` response, so it costs no
call). A volume created at 14:00 is not news until 03:xx the next morning has come and gone, and the
same rule stays right for a weekly tier — where a hardcoded 26h would fire constantly.

**7. The push is all or nothing.** Every fact is collected before a single line is sent; any failure
(an unreachable appliance, a schedule the program cannot turn into a period, a rejected push) exits
non-zero **without pushing**. A partial push is worse than none: the datasets that did not get pushed
age out of the 3h window and read as "watch broken" while the others read healthy — the failed run
would look like a storage incident. A schedule shape the reader cannot model (`*/15`, a `dow` list, a
sixth field) is a refusal too, not a guess: a wrong interval is a wrong threshold, silently.

**8. It runs in `monitoring`, and the API key arrives by reflection.** The CronJob lives in the
directory whose namespace it runs in — what `cnpg-reaper` does — because a row that declares a
namespaced object into another row's namespace has to buy `deps:`, and here that dependency points the
wrong way (the `monitoring` row's PVCs are on `truenas-iscsi-snap7d`/`snap30d`, which the `storage` row
creates). The key is a `truenas-csi/truenas-api-credentials` Secret that cannot cross namespaces, so
`infrastructure/storage/truenas-csi-secret.sops.yaml` gains the three
`reflector.v1.k8s.emberstack.com/reflection-*` annotations and reflector mirrors it — the pattern the
six `role-password-*` sources already use, and **not** a second SOPS copy of the key.

**9. The task's own `state` field is not trusted.** `pool.snapshottask` reports
`state: {state: FINISHED|PENDING, datetime, last_snapshot}`, which would save ~30 calls. It is not
used because whether that state is persisted or in-memory across an appliance reboot was never
established, and a healthy task reading `PENDING` for a day after a reboot would be reported as
producing nothing. The snapshots on disk are the fact, and they are also what ADR-0055's restore path
consumes.

## What this costs, stated

- **Up to 3h of blindness after the watcher dies**, and no more: the `last_over_time` window is what
  bounds it, and `SnapshotWatchStopped` fires at the same 3h. A tighter window would blank the rules
  on one lost run; a longer one would stretch 30 false `SnapshotStale` alerts across the retention.
- **~37 appliance calls an hour** (one class list, six tier directories, 30 snapshot listings). About
  900 a day against a NAS that serves NFS and iSCSI for every pod; the run takes seconds.
- **The hand-made tasks stay unwatched.** `nova/data` and `nova/data/media` cover the hardlink
  substrate and `nova/data` also covers the cnpg iSCSI volume as a side effect of the pool layout;
  they are not created by a class, so no class's `datasetPath` reaches them. Naming them would be a
  second, hand-kept list of things to watch — the drift this whole design avoids. They are
  deliberately out of scope, not forgotten.
- **The interval is read from the class, not from the task.** ADR-0055's premise is that the two agree
  (the `snapshot.*` keys are read once at `CreateVolume`, and a class is permanent), so a disagreement
  only arises from a task edited by hand on the appliance — which would make the threshold lie rather
  than fail. Detecting that drift is a separate rule, and it is not in this one.
- **A restored volume is reported as `SnapshotTaskAbsent`**, because `createVolumeFromSource` creates
  no task (ADR-0055). That is correct — a restore is not a schedule — but the operator who adopts one
  as an app's PVC will read the alert as a bug until they read its description, so the description
  says so.

## Consequences

- `CONTEXT.md` gains **Snapshot watch** and two sentences elsewhere become false: **Snapshot class**'s
  claim that a class-created task is "a **Host snapshot task** in every respect except that a manifest
  declared it" (it is now also the only kind something watches), and its `_Avoid_` line "nothing
  alerts when the task stops". **Host snapshot task** keeps its own sentence true by narrowing it to
  a hand-made one.
- `docs/storage-snapshots.md` loses its first Known gap ("**Nothing alerts on a stopped task.**") and
  gains a "When this alert fires" section, which is where the per-alert procedure lives.
- `renovate.json5`'s `library/python` manager widens from the reaper's file path to
  `/infrastructure/.+/cronjob\.ya?ml$/`: this is the second CronJob under `infrastructure/`, and the
  alternative is editing a literal path every time one is added — the exact "no version signal"
  failure ADR-0017 records.
- The `storage` root is unchanged. Nothing in the tier scheme knows this thing exists; the watch reads
  the classes, and a new tier or a migrated volume enters the denominator without a manifest edit.
