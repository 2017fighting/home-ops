---
# The Snapshot watch is retired: a stopped task is a hand check again

Status: Accepted (2026-12-10). Supersedes [ADR-0059](0059-the-tiers-get-a-watcher-that-ships-timestamps.md)
(the watcher's design, which stays as history). Continues [ADR-0072](0072-headroom-comes-from-the-nas-arc.md),
whose capacity window is what the watcher could not survive. Nothing replaces it: the gap ADR-0059
closed is open again and is written down as a **Known gap** in `docs/storage-snapshots.md`.

## The problem

ADR-0059 shipped an hourly CronJob that asked the appliance for every tier dataset's snapshot task
and newest `auto-…` snapshot, pushed one fact per dataset into VictoriaMetrics, and let nine rules
judge them. It was live from 2026-12-06 to 2026-12-10 and **never reported a wrong tier**: in that
window `SnapshotTaskAbsent`, `SnapshotTaskDisabled`, `SnapshotStale` and `SnapshotNeverProduced` fired
zero times, against an estate of 33 datasets on 7 tiers.

What it did report was its own plumbing. On 2026-12-10, four hours after the #618 capacity window
shrank the NAS from 16 to 8 GiB, the 15:11 UTC run failed all three of its attempts and
`SnapshotWatchRunFailed` fired:

```text
FAILED: GET /api/v2.0/pool/snapshot?dataset=nova%2Fhome-ops%2Fiscsi%2Fsnap30d%2Fpvc-ed448698-… -> HTTP 504
FAILED: GET /api/v2.0/pool/snapshot?dataset=nova%2Fhome-ops%2Fiscsi%2Fsnap30d%2Fpvc-863d0980-… -> HTTP 504
```

A `504` is the appliance's own gateway giving up on its middleware after 60 s. It was not an outage:
the same read answered nine seconds later, and every other endpoint was fast.

## The facts that decide the shape

Measured on 2026-12-10, from a pod in this cluster using the watcher's own ServiceAccount and the
same mirrored API key, after the capacity window.

1. **The watcher's cost was already its deadline.** Each of the three runs before the failure took
   **5 m 18 s to 5 m 28 s** (`kube_job_status_completion_time - start_time`), against an
   `activeDeadlineSeconds` of 600. The design note in ADR-0059 — "the run takes seconds" — had
   stopped being true before anything broke.
2. **The per-dataset read is the whole bill.** One pass over the estate, making exactly the calls the
   program made: 1 task list (0.6 s), 7 tier listings (0.6–4.5 s) and 33 per-dataset snapshot reads.
   The 31 that answered took **8.9–10.3 s each**; the 2 that did not returned 504 at 60 s.
3. **The filter is what is slow, not the data.** One unfiltered `pool/snapshot?limit=0` returned all
   **1 317** snapshots in **11 s** — less than two of the filtered reads — and a re-read of a dataset
   that had just timed out answered in 8.8 s. The per-dataset query is a listing the middleware
   narrows after the work, not an index lookup.
4. **The reader is gone, so the cost is unowned.** No workload in this repo needs the per-dataset
   path. `scripts/dataset-audit.py` reads `pool/snapshot` once, unfiltered, and runs by hand.
5. **The operator asked for it to go.** The alert was read, the failed Job was deleted, and the
   decision was to remove the watcher rather than tune it — the same call ADR-0049 records for the
   freeze watchdog, and for the same reason: a detector whose every visible signal is about itself.

## The decision

**D1 — The watch is retired, whole.** CronJob, ConfigMap, RBAC (ServiceAccount, ClusterRole,
ClusterRoleBinding), `VMRule/truenas-snapshot-watch`, the `validate:test-snapshot-watch` stage and
its suite go in one change. A half-removal would leave either a rule evaluating a series nobody
pushes — `SnapshotWatchNotRunning` would fire within three hours of the last run — or a CronJob
with nothing reading it.

**D2 — Nothing replaces it, and the gap is stated rather than implied.** ADR-0055's closing bullet
is true again: *nothing alerts when a `pool.snapshottask` stops.* The manual check is the "Verify that
a volume is actually scheduled" section of `docs/storage-snapshots.md`, and the "Known gaps" list
says so in ADR-0055's own words. `CONTEXT.md`'s **Snapshot watch** entry is removed rather than kept
as *Retired*: unlike the GPU Form or the Registry, there is no vocabulary to ban — the term named one
job, and the job is gone.

**D3 — The three measurements that would rebuild it are kept, in ADR-0059.** They are the part of
the design that was right and cost the most to learn: push a timestamp and let the rule subtract
`time()`, because a precomputed age freezes when the pusher stops; alert at 1.5x the class's
**cadence**, never its retention; and read every pushed series through `last_over_time(x[3h])`,
because an instant selector stops seeing a pushed sample within minutes. A replacement that ignores
them will be wrong in ways that read as healthy.

## Considered options

- **Fetch once, group locally.** `pool/snapshot?limit=0` in one call and bucket by dataset in the
  program: measured 11 s for the whole estate against ~5 min, and it removes the per-dataset 504
  surface entirely. Rejected only because the operator wanted the component gone, not smaller — the
  watcher had produced no finding in four days and one more API shape to keep alive was not worth
  the coverage it had not yet delivered. **This is the shape to reach for if the watch comes back.**
- **Raise `activeDeadlineSeconds` and retry on 504.** Keeps the alert, keeps the 33 slow calls, and
  moves the deadline rather than the cost. A run that takes five minutes of NAS time every hour to
  say "still fine" is the thing ADR-0059 D8 was already nervous about.
- **Scrape the appliance with vmagent instead of a CronJob.** No Job, no `KubeJobFailed`, but it needs
  a credential path into vmagent and an exporter that does not exist for these three endpoints.
  Rejected for the same reason as in ADR-0049: not worth building for a detector whose target has
  not fired.

## Consequences

- `infrastructure/monitoring/truenas-snapshot-watch/` and `vmrule-truenas-snapshot-watch.yaml` are
  deleted; Flux prunes the nine objects on merge (`CronJob`, `ConfigMap`, `ServiceAccount`,
  `ClusterRole`, `ClusterRoleBinding`, `VMRule`, and the Jobs the CronJob's history limits kept).
  The three completed Jobs go with the CronJob; the failed one was deleted by hand on 2026-12-10.
- The `truenas_snapshot_*` series stop at the last push and leave VMSingle's retention on their own.
  Nothing reads them.
- `renovate.json5`'s `library/python` regex is **unchanged**: its pattern is every
  `infrastructure/**/cronjob.yaml`, and `cnpg-reaper` is still one. The comment that listed this
  CronJob as an example no longer does.
- `scripts/tests/test_dataset_audit.py` keeps the appliance payload shapes the watcher's ConfigMap
  was the source for. Its header now points at `git log` for that file instead of a path, because a
  citation of a deleted file is a lint failure waiting to happen.
- **The merge is the apply.** A snapshot task disabled on the appliance before the merge and still
  disabled after it is silent again from the moment Flux prunes the rule; the next evidence of it is
  a restore that finds no recent `auto-…` snapshot.
