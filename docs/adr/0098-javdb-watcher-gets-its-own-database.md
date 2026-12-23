# javdb-watcher gets its own database; the legacy `javdb` stays parked

Status: Accepted (2026-12-23). It reads [ADR-0080](0080-legacy-data-parks-in-a-non-app-database.md),
whose parked-database shape stands; it amends only the forward-looking sentence that a future
app consuming `javdb` should inherit it with `ALTER DATABASE javdb OWNER TO <app>`.

## The problem

ADR-0080 parked the old cluster's `javdb` database — 21 `movie_*`/`toprank` tables of scraped
title metadata — under `NON_APP_DB_STEMS`, with `owner: postgres` and no consumer. It also
anticipated its own exit: an app that eventually consumes that data takes the usual four legs
and then `ALTER DATABASE javdb OWNER TO <app>`, inheriting the rows in place.

`javdb-watcher` is not that consumer, despite the name. It reads JavDB's App API live and keeps
its own state — four tables (`task`, `version`, `subscription`, `subscription_skip`) created by
its embedded goose migrations — and reads none of the legacy 21 tables. Reusing `javdb` would
put an app-owned migration chain into a database which already carries 21 postgres-owned
foreign tables: the exact shape ADR-0080 itself rejected when it refused to restore the dump
into an existing app's database.

## The decision

`javdb-watcher` gets a new database named `javdb-watcher` and the usual four legs
(`pg-javdb-watcher.yaml`, `role-password-javdb-watcher.sops.yaml`, the `javdb-watcher` managed
role in `cluster-pg.yaml`, and the App Registry row declaring `infra-database-cluster` +
`reflector`). `javdb` stays parked exactly as ADR-0080 left it — `NON_APP_DB_STEMS` keeps its
entry, `owner: postgres`, `databaseReclaimPolicy: retain` — waiting for whatever app eventually
reads the scraped metadata.

## Considered Options

- **Claim the legacy `javdb` database** (`ALTER DATABASE javdb OWNER TO javdb-watcher`) — the
  ADR-0080 exit read literally. Rejected: nothing in `javdb-watcher` reads those tables, and
  the goose migration runner would own a database shared with 21 foreign tables.
- **Delete the legacy `javdb` database now** — rejected: ADR-0080's whole reason is that the
  dump is the only copy of a crawl that cannot be redone; the app's arrival changes nothing
  about that value.
- **Record the reason only as a file comment** — rejected: a reader who knows ADR-0080 would
  ask why the new `javdb-*` app did not inherit the existing `javdb` database; the answer is a
  deliberate boundary, so it is written here.

## Consequences

- `pg-javdb-watcher.yaml` is a normal app Database (`owner: javdb-watcher`,
  `databaseReclaimPolicy: delete`): dropping the app's Database CR drops only the app's own
  state, never the parked legacy data.
- The legacy `javdb` database's exit procedure from ADR-0080 remains open and unchanged for a
  future consumer of the scraped metadata.
