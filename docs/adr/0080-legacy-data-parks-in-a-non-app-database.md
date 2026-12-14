# Legacy data parks in a non-app Database CR: javdb arrives with no consumer

Status: Accepted (2026-12-14). It uses the shape [ADR-0057](0057-iscsi-tiers-and-the-reaper-that-bounds-recovery-points.md)
left behind for "a database that belongs to no app's lifecycle" — the `ops` database from #310 —
and it asks that shape to hold something ADR-0057 never had in mind: data carried over from a
cluster that no longer exists. Nothing here supersedes.

## The problem

The old cluster's postgres held a database called `javdb`: 21 `movie_*`/`toprank` tables of
scraped title metadata, 9,072,134 rows, dumped with `pg_dump` 17.12 in custom format. Its app
retired before this repository's current shape existed, so nothing in git names it, nothing in
the cluster runs it, and the only surviving copy was a **single 453 MB file** at
`truenas:/mnt/nova/important/app/home/zhao/javdb-restore/javdb.dump`, next to a
`javdb_globals.sql` and a `javdb_schema.sql` from the same session. One file, one NAS dataset,
nothing verifying it, and a crawl that cannot be redone because the source application and its
credentials are gone. Losing it was one `rm` away and nobody would have noticed.

That is the whole of the pressure: **the data had no home in the model**.

The Database CRs under `infrastructure/database/cnpg-cluster/` are governed by the DB Sets Model
(check 3): `pg-<x>.yaml` + `role-password-<x>.sops.yaml` + an App Registry row declaring
`infra-database-cluster` and `reflector` + a `spec.managed.roles` entry. Four declarations, one
fact, and **no "not yet an app" state** — a `pg-<x>.yaml` without the other three reads as an app
whose database half is broken, not as a deliberate parking lot. The one exemption that exists,
`NON_APP_DB_STEMS` (then named `SYSTEM_DB_STEMS`, holding `ops` alone), was written for
pg_stat_statements' home: a database that exists for tooling and will never have an owner role.

`javdb` is not that. It is somebody's data waiting for a consumer.

## The decision

**Declare it in git as a Database CR that the model knows is not an app's**, and restore the dump
into it. Nothing else in the tree changes: no `apps/javdb/`, no registry row, no managed role, no
role Secret.

`infrastructure/database/cnpg-cluster/pg-javdb.yaml` is `pg-ops.yaml`'s shape with a different
reason in the comment: `spec.name: javdb`, `spec.owner: postgres`, `databaseReclaimPolicy: retain`,
`cluster: pg`. In `scripts/dbsetsmodel.py` the exemption set is renamed
`SYSTEM_DB_STEMS` → `NON_APP_DB_STEMS` and becomes `{ops, javdb}`, because the old name said
"system" and the new member is not one — it is legacy data with no owner, which is exactly what
"non-app" describes. The comment there states the rule that follows from this ADR: adding a name
to that set is the **only** way to declare such a database, because the three legs have no
"not yet" state to express it otherwise.

`owner: postgres` for two measured reasons. Nothing logs in as an app yet, and the restored
tables are already postgres-owned (they were on the source cluster too), so the restore needs no
ownership rewrite at all. A future app does not get a second database: it takes the usual four
legs and then one statement **outside git** — `ALTER DATABASE javdb OWNER TO <app>` — inheriting
the rows in place.

`databaseReclaimPolicy: retain` is load-bearing for the same reason pg-ops.yaml's is, and for one
more: the default `delete` runs `DROP DATABASE` when the CR is garbage-collected, so deleting a
manifest would be the mechanism by which four years of scraping disappears. Deleting the data has
to be a separate, deliberate `DROP DATABASE`.

The restore, and the three constraints that shaped the command (each measured on 2026-12-14):

- **stdin, not `kubectl cp`** — the CNPG operand pods carry no `tar`, so `cp` fails outright. The
  archive is piped instead: `pg_restore` reads a custom-format archive sequentially without
  complaint.
- **single-threaded** — `-j` needs a seekable archive and a pipe is not one. 453 MB took 6m50s
  through one connection, which is not worth a temp file inside the pod.
- **`--single-transaction`** — the restore is all or nothing, so a failed import cannot be
  mistaken for a short one. `--no-owner --no-privileges` alongside it, because the archive's
  `postgres` ownership is what we want anyway and its ACLs are the old cluster's.

```bash
ssh truenas cat …/javdb-restore/javdb.dump | kubectl -n database exec -i pg-1 -c postgres -- \
  pg_restore -d javdb --no-owner --no-privileges --single-transaction -v
```

**`javdb_globals.sql` was deliberately not applied**, and this is the part a later reader is most
likely to "fix": it is the old server's entire role list — `app`, `authelia`, `gitea`, `immich`,
`litellm`, `outline`, `postgres`, `streaming_replica` — with its old SCRAM password hashes. Applied
here it would have reset `postgres`'s and `streaming_replica`'s passwords (the two roles this
cluster does have) and created four logins (`gitea`, `litellm`, `immich`, `app`) that no manifest
declares and no Secret feeds. `javdb_schema.sql` was ignored too, as the schema-only copy of the
same database.

## What this costs

- **2.5 GB of a 20Gi volume.** PGDATA went 1.7G → 5.0G (26%), 15G free. That is comfortable, but
  it is not free: the class states the size and the datasetPath once, at `CreateVolume`
  (ADR-0057), so a future enlargement is a migration rather than an edit. Worth knowing before
  the next database is parked.
- **The model cannot see staleness.** Nothing fails when an app later claims this database and the
  `NON_APP_DB_STEMS` entry stays behind — the same class of silence ADR-0064 found in
  `managed.roles`, one level up. The exit below is a procedure, not a check.
- **No role, so no login.** Reading this data today means `postgres` or an explicit grant. That is
  the intended friction: the first consumer is the one that should be forced to say who it is.
- **The dump on truenas is now redundant** and stays until somebody deletes it on purpose. It is
  no longer the only copy, which was the point.
- **The data is inside `pg`'s recovery points**, not beside them: it rides the twice-daily
  VolumeSnapshot chain ([ADR-0013](0013-database-backup-recovery-points.md)) and the 30 snapshots
  `cnpg-reaper` keeps (ADR-0057). A database inside the Cluster is one more thing a restore of
  that Cluster brings back — which is why this is a better home than a second,
  separately-backed-up volume would have been.

## Alternatives rejected

- **Keep the dump as the only copy.** It is one file on one dataset, nothing reads it, nothing
  checks it, and its checksum was never recorded. The whole point of the exercise was to stop that
  being true.
- **Scaffold the app now** — `apps/javdb/` + registry row + managed role + SOPS password Secret —
  so the model needs no exemption. Four declarations for an image that does not exist, an
  HTTPRoute that would 404, and a role name chosen before there is anything to need one. The
  model's legs would then describe a fiction, and lint check 1 would keep the empty directory and
  the row agreeing about it.
- **Restore into an existing app's database.** Lifecycles would mix, and the nearest candidate is
  actively hostile: `oh-my-mdc` has a table called `javdb`, but it holds an integration token and
  a last-test verdict, not movies. An app's migrations own its schema; adding 21 foreign tables to
  it is how a migration runner's next big version goes wrong.
- **`pg_restore -C` and leave it undeclared** (the archive carries its own `CREATE DATABASE`). The
  fastest path, and exactly how the retired `pg-cluster` copy left an `app` database behind: it
  exists, git has never heard of it, and every later audit has to decide by hand whether it is
  load-bearing. Declaring it costs one file.
- **Name the file so the model cannot see it** (e.g. `import-javdb.yaml`, since the model reads
  `pg-*.yaml`). It would pass check 3 by hiding from it — a Database CR the model claims does not
  exist is worse than one it classifies as non-app.

## Verification

Measured after the restore, 2026-12-14: `pg_restore` exit 0 with no warnings; 21 tables, 2
sequences, 21 indexes; **9,072,134 rows** total, largest `movie_preview_image` 4,292,584,
`movie_tag_relation` 1,782,807, `movie_page_preview_image` 1,172,665; every table owner
`postgres`; `pg_database_size('javdb')` 2538 MB. `kubectl -n database get database pg-javdb`
reports `applied: true`, Cluster `pg` stays `Cluster in healthy state` with 2/2 instances ready,
and no role was created by the import. `bash scripts/validate.sh` is green with 12 databases, and
`mise run validate:server-dry-run` accepts the rendered root against the live API.

The row counts are the record to compare against if this database is ever migrated, re-imported or
reclaimed: an import that reports success with 9,072,134 rows is a different claim from one that
reports success with fewer.
