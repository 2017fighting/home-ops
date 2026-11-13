# Meilisearch v1.53.2 → v1.54.0 Dumpless Upgrade

> **Retired record — not runnable.** This plan was written with the retired superpowers tooling; it is history, not instructions. See [the tombstone](../README.md) (ADR-0028).

> **Status:** EXECUTED 2026-09-23 — code change in `apps/meilisearch/helmrelease.yaml`, pre-upgrade snapshot taken. Backout = re-import the snapshot (Task 3). **Scope:** the single-instance `meilisearch` app behind `apps/karakeep`; no other consumer.

**Goal:** Move `apps/meilisearch` from `v1.53.2` to `v1.54.0` without losing the search/vector index, and without leaving karakeep broken.

## Why this needs more than a tag bump

Meilisearch's on-disk DB format is **tied to the binary version**. A v1.54.0 binary refuses to open a `data.ms` stamped `1.53.2`:

```
Your database version (1.53.2) is incompatible with your current engine version (1.54.0).
Alternatively, you can set the `--upgrade-db` flag (or the `MEILI_UPGRADE_DB` environment variable)…
```

Verified: the container exits 1 (`CrashLoopBackOff` under Flux). There is **no** soft path — the upstream karakeep workaround ("delete `data.ms`, then Admin → Background Jobs → Reindex All Bookmarks") throws the whole index away and only works because karakeep can rebuild it from SQLite.

Two properties make the migration a deliberate operation rather than a Renovate merge:

- **Not atomic.** Upstream's own guide says a partial failure can corrupt the DB → a pre-upgrade snapshot is mandatory.
- **No in-place downgrade.** Once migrated, a v1.53.2 binary *also* refuses to start (`Downgrade is not supported`). The version file and the DB move together; rolling back is a **restore**, not a revert.

### What `v1.54.0`'s declared breaking change actually is

The release notes' breaking-change section covers **only** the experimental `dynamicSearchRules` feature: `actions` changes from a list to `{pin: [...], scale: [...]}`, and `__meilisearch_metadata` becomes a reserved rule uid.

This deployment does not use it, confirmed three ways (2026-09-23):

| Check | Result |
| --- | --- |
| `GET /experimental-features` | `"dynamicSearchRules": false` |
| DSR internal index | absent — data dir holds only the 2 karakeep indexes |
| karakeep source | no reference to `/dynamic-search-rules`; it calls only `search`/`similar`/`documents`/`settings`/`tasks`/`version`/`health` |

So the declared breaking change is inert here — **the version file is the only real obstacle**.

### Pre-flight verification done (not assumed)

Against a copy of the production `data.ms` (18 bookmarks + 18 vectors), upgrading in a container and diffing 1.53.2 vs 1.54.0:

- `upgradeDatabase` task `succeeded` in ~2ms; `VERSION` → `1.54.0`; document/index counts unchanged.
- `settings` (filterable `["id","userId"]`, sortable `["createdAt"]`) and the embedder (`userProvided`, 4096 dims) byte-identical.
- Full-text, filter (`=`, `IN`, `!=`), sort, pagination, vector/hybrid search, `similar`, facet errors → **identical responses**, including vector scores (`0.5242384…`, `0.5161232…`).
- Driven through karakeep's real client (`meilisearch` npm 0.58.0) exercising the plugin code paths: search, vector store, settings read, add/delete, `health` — all pass on both versions.
- karakeep 0.33.2 pins v1.41.0 but checks only a **lower** bound (`<1.38` warns), so 1.54.0 is in range.
- `MEILI_UPGRADE_DB=true` is **idempotent** — re-running on a migrated DB enqueues one more no-op `upgradeDatabase` task.

## Task 1 — Back up (hard prerequisite)

Use the engine's own snapshot, not a live `tar` of `data.ms`: LMDB `data.mdb`/`lock.mdb` are not consistent under a running process (and the `kubectl exec` stream truncated mid-archive on the first attempt).

```bash
K=$(kubectl -n meilisearch get secret meilisearch-secret -o jsonpath='{.data.master_key}' | base64 -d)
kubectl -n meilisearch exec deploy/meilisearch -- \
  sh -c "curl -s -X POST -H 'Authorization: Bearer $K' http://localhost:7700/snapshots"

# wait for the snapshotCreation task to reach "succeeded", then:
POD=$(kubectl -n meilisearch get pod -l app.kubernetes.io/name=meilisearch -o jsonpath='{.items[0].metadata.name}')
kubectl cp -n meilisearch "$POD:/meili_data/snapshots/data.ms.snapshot" \
  /root/backups/meilisearch/meili-snapshot-1.53.2-$(date +%Y%m%d-%H%M%S).snapshot

# verify the transfer, then restore-test it (this is what makes it a backup)
md5sum /root/backups/meilisearch/*.snapshot   # == md5 of the in-cluster file
docker run --rm -p 17710:7700 -v /path/to/dir:/restore \
  -e MEILI_MASTER_KEY=testkey123 -e MEILI_NO_ANALYTICS=true \
  getmeili/meilisearch:v1.53.2 /bin/meilisearch --import-snapshot /restore/data.ms.snapshot
```

> The image entrypoint is `tini --`, so `--import-snapshot` must be passed as `… /bin/meilisearch --import-snapshot <path>`, not as bare args.

- [x] Snapshot created + `snapshotCreation` succeeded
- [x] Transferred; MD5 `8d54f6875f9d6d4105d098fa09131fb0` matches
- [x] Restore-tested: 18 bookmarks + 18 vectors
- [x] Local copy at `/root/backups/meilisearch/meili-snapshot-1.53.2-20260923-100624.snapshot` (in-cluster copy deleted so the next scheduled snapshot cannot clobber it)

## Task 2 — Land the change

`apps/meilisearch/helmrelease.yaml`: `tag: v1.54.0` **plus** `MEILI_UPGRADE_DB: "true"`.

```yaml
            image:
              repository: getmeili/meilisearch
              tag: "v1.54.0"
              pullPolicy: IfNotPresent
            env:
              - name: MEILI_MASTER_KEY
                valueFrom:
                  secretKeyRef:
                    name: meilisearch-secret
                    key: master_key
              - name: MEILI_NO_ANALYTICS
                value: "true"
              - name: MEILI_UPGRADE_DB   # dumpless upgrade on startup
                value: "true"
```

The env var is the whole point: a tag-only bump is a guaranteed `CrashLoopBackOff`.

- [x] Snapshot taken (Task 1)
- [x] Branch `chore/meili-1-54-upgrade`; tag + env in one commit
- [x] Merged to `main` as PR #42 (`ce4ec6f`); Flux reconciled the KS to that revision

> The Renovate `all minor/patch` PR (#41) also carries a `v1.53.2 → v1.54.0` line for this file. It is now stale — drop it (or let the next Renovate run rebase it away) rather than merging a tag-only change on top.

## Task 3 — Verify (and the only rollback that exists)

**Executed 2026-09-23, all green:**

| Check | Result |
| --- | --- |
| Rollout | `deployment "meilisearch" successfully rolled out` (image `v1.54.0`) |
| `upgradeDatabase` task | `succeeded`, `v1.53.2 → v1.54.0`, duration 0.47s |
| `data.ms/VERSION` | `1.54.0` |
| `/version` | `pkgVersion 1.54.0` |
| Counts | 18 bookmarks + 18 vectors, 18 embeddings — unchanged |
| `/stats` | indexes and field distributions intact |
| HR / KS | both `Ready`; pod `0` restarts |
| karakeep | 0 restarts, no search errors in logs |

End-to-end through karakeep's own `meilisearch` 0.58.0 client against the live cluster (11/11 pass): full-text, keyword, sort, `!=`, `IN`, vector/hybrid search, search + vector settings, live **add → search → delete** round-trips on both indexes, `health`. The top vector score came back `0.5242384` — identical to the pre-flight measurement, confirming the index migrated rather than rebuilt.

```bash
flux reconcile kustomization meilisearch --with-source
kubectl -n meilisearch rollout status deploy/meilisearch

kubectl -n meilisearch exec deploy/meilisearch -- cat /meili_data/data.ms/VERSION   # 1.54.0
kubectl -n meilisearch exec deploy/meilisearch -- \
  sh -c 'curl -s -H "Authorization: Bearer $MEILI_MASTER_KEY" \
    "http://localhost:7700/tasks?types=upgradeDatabase"'                  # status: succeeded
```

Then exercise karakeep (full-text search + semantic search). Startup logs show `A batch of tasks was successfully completed with 1 successful tasks and 0 failed tasks.`

**Rollback** (only if 1.54.0 is broken after migrating): the DB is already at 1.54.0 and cannot be reopened by 1.53.2, so this is a **restore**, not a `git revert`.

1. Scale the Deployment to 0 (or let `Recreate` hold it down).
2. Put the snapshot on the PVC and clear the migrated DB (`data.ms`):
   ```bash
   kubectl cp -n meilisearch /root/backups/meilisearch/<snapshot> <pod>:/meili_data/restore/data.ms.snapshot
   kubectl -n meilisearch exec deploy/meilisearch -- sh -c 'rm -rf /meili_data/data.ms'
   ```
3. Import it with the **1.53.2** binary — `--import-snapshot` recreates `data.ms` at the configured db path:
   ```bash
   … getmeili/meilisearch:v1.53.2 /bin/meilisearch \
     --import-snapshot /meili_data/restore/data.ms.snapshot
   ```
4. Set the tag back to `v1.53.2` **and drop `MEILI_UPGRADE_DB`** — the snapshot is stamped 1.53.2, so the binary and the flag move together. Leaving the flag on with a 1.53.2 binary is harmless but meaningless.

Verify the restore with `cat /meili_data/data.ms/VERSION` (`1.53.2`) and the `/stats` document counts.

## Task 4 — Decide the flag's long-term home

`MEILI_UPGRADE_DB=true` left in place makes every future Renovate minor/major merge a **self-migrating deploy**. Left off, the next bump `CrashLoopBackOff`s and forces a human window.

- Keep it (default here) — convenience; the migration rides along with the merge. **Mitigation:** snapshot before merging a ~minor bump.
- Remove it — every DB-format bump becomes deliberate, matching how `terraform apply` (`mise run tf-apply`) and `talos_version`/`k8s_version` (Renovate-disabled, PR #13 precedent) are gated.

- [ ] Decide after 1.54.0 has run clean for a few days

## Maintenance notes

- **`infrastructure/database/cnpg-cluster/scheduled-backup.yaml` is not a template for this.** That `volumeSnapshot` path is `suspend: true` because truenas-csi snapshots of `pg-cluster-1` were timing out (`RST_STREAM`/`DeadlineExceeded`). Do not build the Meilisearch backup on it — the engine snapshot is ~2MB and completes in 0.5s.
- **The DSR machinery is where v1.54.0's breaking change lives.** If `dynamicSearchRules` is ever enabled, that is the thing to re-check — and it needs its own migration window (rules are rewritten on upgrade).
