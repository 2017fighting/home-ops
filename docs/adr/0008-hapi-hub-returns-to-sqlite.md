# hapi-hub: PostgreSQL → SQLite (the fork narrows to a docker-only overlay)

Status: Accepted (2026-09-09)

hapi-hub (image `ghcr.io/2017fighting/hapi-hub`, the user's fork of tiann/hapi) ran its hub store — sessions/messages — in the shared cnpg `pg-cluster` (Database `pg-hapi`, role `hapi`) for roughly two months, via a `-pg` image variant (`0.20.2-pg.*`) built from the fork's `postgres` branch. That port rewrote the hub's entire store layer: 34 commits converting the sqlite store classes to async PostgreSQL (schema.sql, per-store ports, a one-time sqlite→PG migrator). Upstream then moved ~576 commits past the port's base (~v0.20.2, PR #741 era), heavily refactoring the same store internals along the way. Rebasing the PG work onto current upstream is not economical, and the fork's `main` branch follows the opposite model — upstream code + a Docker-only overlay with tag-sync CI (the fork's own ADR 0001), which merges upstream release tags conflict-free and publishes plain `0.Y.Z` images. Keeping PG meant staying frozen at 0.20.2 forever. This ADR records the reversal: back to SQLite, on the fork's plain `main` image, so upstream tracking resumes.

## Considered Options

- **SQLite on the fork-main plain image `0.29.1` (chosen)** — image = upstream code + overlay, tags = upstream versions; the tag-sync pipeline resumes delivering upstream fixes/features unchanged. Hub store becomes a file on the NFS PVC again (no cnpg-level durability/backups — accepted; it ran exactly this way before and the PVC is retained).
- **Stay pinned on the `-pg` fork at 0.20.2** — rejected: frozen at an ancient upstream, accumulating feature and security drift by construction; the `-pg` line cannot follow upstream no matter how much effort is spent.
- **Redo the PG port on current upstream (v0.29.1)** — rejected: months of work re-porting a store layer that upstream's own async refactors already superseded, and it permanently breaks the fork's ADR-0001 zero-conflict merge model.
- **Upstream the PG support (maintain it as an official fork variant)** — rejected: upstream is sqlite-only by design; running a divergent public variant is exactly the sync tax that motivated this reversal.

## Decision and key facts

- **Store returns to `/data/hapi.db`** (node:sqlite; schema migrations v1→v26 auto-run at open) under image `0.29.1`. Identity lives on in `/data` — `settings.json` (contains `CLI_API_TOKEN` + VAPID keys), `jwt-secret.json`, `owner-id.json` — so no client re-pairing. `runAsUser: 0` is kept: `/data` is root-owned (700) on NFS and the image's default UID 1000 can neither read nor write it.
- **Data disposition (deliberate, both directions)**:
  - The ~2 months of PG-era sessions/messages in `pg-hapi` are **not migrated** into sqlite — no reverse tool exists (the port shipped only a sqlite→PG migrator), and writing one is not worth it for a personal hub.
  - The stale pre-PG `hapi.db` (an unclean Jul 2026 copy with an uncheckpointed WAL, schema < v26) is **moved aside, not auto-migrated** — it was already abandoned once at the PG cutover ("fresh DB start, no sqlite migration"), and gambling a six-major-version migration on an unclean WAL replay is not worth it.
  - `pg-hapi` (Database CR + `hapi` role + `role-password-hapi` source secret) stays **untouched for a ~1-month grace archive** — it is the rollback/forensics bottom card and costs nothing on the shared cluster. Teardown is a separate follow-up (Stage B), not part of this change.
- **Cutover mechanics**: before the new image's first boot, rename `/data/hapi.db{, -wal,-shm}` aside on the running pod (the PG image never reads them); the 0.29.1 first boot then creates a fresh empty db next to the untouched identity files.
- **Rollback within the grace window** is a git revert of this change: `-pg.4` image + `DATABASE_URL` env come back, and `pg-hapi` was never dropped so the data is intact.
- **Role-Password Mirror membership**: hapi-hub stops consuming (helmrelease env refs removed; the `reflector` dep is dropped). The `infra-database-cluster` dep stays through the grace window — the repo consistency lint requires every live `pg-*` Database CR to map to a registry DB app — and leaves together with `pg-hapi` at Stage B.
- **Stage B ordering (≈1 month out)**: drop the `pg-hapi` Database CR first (cnpg drops the database), then remove the role row from `cluster.yaml` `spec.managed.roles` + `role-password-hapi.sops.yaml` + their `kustomization.yaml` refs (reflector auto-cleans the mirrored secret in `hapi-hub`). Fork-side deletion of the `postgres` branch and `-pg.*` GHCR tags comes only after Stage B — they are the last rollback artifact.

## Update (2026-09-09)

The grace window was compressed to the same day: the sqlite cutover verified clean, so the PG archive was retired immediately rather than after ~1 month. Executed in the ADR's own order: `pg-hapi` Database CR dropped (cnpg `DROP DATABASE`, `databaseReclaimPolicy: delete`), then the `hapi` role row + `role-password-hapi.sops.yaml` + kustomization refs removed, then the hapi-hub `infra-database-cluster` registry dep dropped (the repo lint moves pg-* / role-password-* / registry DB deps together). The stale sqlite files in `/data` (`hapi.db{,-shm,-wal}.stale-20260909`) were deleted once the new store was confirmed writing.

## Consequences

- Upstream feature/security flow resumes for the hub (the 0.20.2 → 0.29.1 gap closes by construction).
- Hub data resilience drops to a single retained NFS file; acceptable for a personal hub. The grace archive keeps the option to change this mind.
- The mirror/DB docs, CONTEXT.md and the helmrelease header comment now match the sqlite reality; this ADR is the "why did it go backwards?" answer.
