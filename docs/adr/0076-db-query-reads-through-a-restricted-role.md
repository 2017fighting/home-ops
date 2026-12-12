# `db-query` gets its own reader: a login that owns nothing and can only SELECT

Status: Accepted (2026-12-12). Continues [ADR-0062](0062-an-app-off-app-template-and-a-public-webhook.md)
(the app whose `db-query` this turns on, and the Postgres it moved to) and reads `CONTEXT.md` ›
Role-Password Mirror (the one-way Secret mirror this adds a second member to). It supersedes
nothing and amends nothing: the mirror already describes a role whose name is not the consuming
namespace's, because its namespace regex IS the membership.

## The problem

`db-query` has been a disabled tool since the swarm moved onto Postgres. The nightly
self-improvement loop (`dreaming-gather`) and the seeded `schedule-health`,
`task-failure-audit` and `heartbeat-jev-gate` scripts all run SQL through `ctx.db.query`, which on
this engine logs in from `DATABASE_QUERY_URL`. That variable is unset here, so every probe fails,
the run posts a degraded report, and the Slack gate suppresses it — a failure mode that reads as
silence.

It cannot be fixed through the swarm's own config: `DATABASE_QUERY_URL` is a reserved key, and
`swarm_config` refuses it with "set it as an environment variable instead". It has to be a
manifest.

The obvious manifest is wrong. `ctx.db.query` runs whatever SQL the agent wrote, so pointing it at
the owner's DSN (`agent-swarm-role-…`) hands an LLM-written query the owner's authority: DDL, DML,
and read access to the seven tables whose rows are credentials (`oauth_authorizations`,
`oauth_apps`, `oauth_pending`, `user_tokens`, `session_tokens`, `script_apis`,
`codex_oauth_device_flows`). A `DROP TABLE tasks` or a `SELECT * FROM user_tokens` would be one
prompt injection away, and the swarm's own memory of every conversation is in scope of the same
database.

Upstream anticipated exactly this: `db-query` is designed to run on a restricted role and
`packages/storage-postgres/src/query-reader.ts` probes the role at API boot. When the probe fails
the tool stays off with a named reason in the log, which is a much better failure than a wide-open
reader.

## The decision

**A second Postgres login, owned by the Cluster's `managed.roles`, reconciled hourly by a
CronJob, and pointed at by the API's environment.**

- **The role owns nothing and is not an app.** `cluster-pg.yaml` declares `agent-swarm-reader`
  beside `agent-swarm`; its password Secret is `agent-swarm-reader-role-…`, mirrored into
  `agent-swarm`. It has no `pg-<x>.yaml`, because a `Database` CR would make it an owner — and the
  probe REFUSES a role that owns or can create any relation, schema or function. `NON_APP_ROLES`
  in `scripts/dbsetsmodel.py` is where that exception is declared, beside the ADR-0057
  `pgbootstrap` precedent.
- **The privileges are reconciled, not granted once.** CronJob `database/agent-swarm-reader-grants`
  runs hourly as the owner `agent-swarm` against `pg-rw`: `CONNECT` on the database, `USAGE` on
  `public`, `SELECT` on every existing table, `REVOKE SELECT` on the seven denied ones, and
  `ALTER DEFAULT PRIVILEGES … GRANT SELECT ON TABLES`, so a table a migration adds is readable
  without a second manual step.
- **The hourly re-run is the closing half of that default privilege.** A migration that re-creates
  a denied table gets SELECT on it from the default privilege, and the same timer takes it back
  within the hour. That is the only defence available: the app's migrations are the sole writer of
  this schema (no other role may create a table there), so a grant list maintained by hand would
  drift on the first migration.
- **The password stays on the cnpg side.** The reader's Secret is a
  `kubernetes.io/basic-auth` file beside every other app's, encrypted with SOPS and mirrored by
  Reflector into the consuming namespace. No app-local SOPS copy, no DSN in a SOPS value: the API
  composes the URL from `DATABASE_QUERY_PASSWORD` via kubelet's ordered `$(VAR)` expansion, the
  same shape casdoor/outline/vaultwarden already use for `DATABASE_URL`. That is also why the
  password is hex (`openssl rand -hex 32`) — `$(VAR)` does not URL-encode.
- **The probe is the boundary, and it is upstream's, not ours.** The role is accepted only when it
  is not a superuser, has no `BYPASSRLS`/`CREATEROLE`/`CREATEDB`, has no `CREATE` on the database,
  owns nothing, cannot write any table, cannot read a denied table, and cannot read a view over
  one. Our manifests can be wrong; the probe makes a wrong manifest a disabled tool with a reason
  rather than a reader that can read tokens.

## What this is not

- **Not a read-only database.** The reader still sees every non-credential table — that is the
  point of the tool (tasks, agents, schedules, memory vectors). The seven-table exemption list is
  the credential boundary, and it is upstream's `DB_QUERY_DENIED_TABLES`, not a local policy.
- **Not a role the swarm can widen.** It holds no GRANT option and owns nothing, so it cannot
  grant itself anything; the only writer of its privileges is the Job running as the owner.
- **Not a grant to the harness.** The tool is the API's; the reader's DSN exists only in the API
  StatefulSet's environment, and the pools reach `db-query` over MCP like every other tool.

## Alternatives rejected

- **Point `DATABASE_QUERY_URL` at the owner's DSN.** One line, and it hands LLM-authored SQL the
  whole database including the seven credential tables. The probe would refuse it anyway, which is
  the design saying no on purpose.
- **Postgres' built-in `pg_read_all_data`.** It is SELECT on every table by membership, and a
  membership grant cannot be revoked table by table — so it cannot carry the seven-table
  exemption at all.
- **A hand-run GRANT runbook (once, at cutover).** It drifts on the first migration that adds a
  table, and it has no answer for a migration that re-creates a denied one. The hourly Job is the
  same SQL with a schedule attached.
- **Granting only the tables the seeded scripts need today.** The next report wants another
  column, and the difference between "the tool works" and "the tool needs a commit" becomes
  invisible. Read-everything-minus-credentials is the one rule that survives a new question.
