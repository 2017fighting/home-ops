# One Postgres, one Valkey: the shared substrate, and what "HA deferred" actually meant

Status: Accepted (2026-12-16). Written up in ADR-0087's change from a deleted spec
(`docs/superpowers/specs/2026-07-09-app-foundation-design.md`), because the substrate it decided has
been live ever since and nothing else stated the decision. It **amends nothing** — it records a decision
that was executed in 2026-07 and never written down — and it reads
[ADR-0006](0006-cnpg-official-operand-imagevolume-vchord.md) (the operand image),
[ADR-0013](0013-database-backup-recovery-points.md) (the recovery points),
[ADR-0055](0055-pvc-snapshots-are-a-storageclass-tier.md) /
[ADR-0057](0057-iscsi-tiers-and-the-reaper-that-bounds-recovery-points.md) (the tiers and the reaper) and
[ADR-0075](0075-the-protocol-boundary-is-block-nfs-or-the-node.md) (which protocol each volume takes).
The rest of that foundation's context is `CONTEXT.md`'s **Role-Password Mirror** term and the comments
in `infrastructure/database/`.

## The question this ADR exists to answer

One database cluster for the whole estate, or one per app? One cache, or one per app? Both questions
were answered once in 2026-07, executed, and then left to the manifests — so "why is `jellyfin`'s state
in a `Database` CR in the `database` namespace" has had no answer outside the live files, and the
deleted spec was the only place the reasoning survived.

## The decision

**Every app's SQL state lives in ONE CloudNativePG cluster, and every app's cache in ONE Valkey, both in
a `database` namespace of their own.** An app does not run its own postgres, and it does not run its own
redis.

- `database/pg` is the Cluster. Each app owns a `Database` CR in the same namespace
  (`pg-jellyfin`, `pg-outline`, `pg-rauthy`, …, plus the non-app ones `pg-ops` and `pg-javdb`), and
  reads its password through the reflector mirror (`CONTEXT.md` "Role-Password Mirror").
- One `infrastructure/database/redis` HelmRelease (bitnami `valkey`, `architecture: standalone`, chart-level
  auth from `redis-secret`, AOF on `truenas-iscsi-snap7d`) — the block twin of the shortest NFS tier, since
  AOF puts `fsync` on the write path and that is the one thing NFS should not be asked for.
- The namespace is `database`, deliberately: not `kube-system` (this is app state, and it is backed up
  and snapshotted as app state), not a per-app namespace (that is the arrangement this replaces).

**Why one: the arithmetic of three nodes.** Every stateful pod is a volume, a backup target and a thing
to operate; a homelab with three nodes and one NAS gains nothing from N app-local databases except N
copies of that cost, and loses the one thing that matters — a single place a `pg_dump` or a recovery
point has to be right. Consolidation is what made ADR-0013's recovery-point model and ADR-0057's reaper
possible at all: they are statements about *the* cluster's volume.

**"HA deferred" meant at inception, and it has since been paid.** The Cluster was created with
`instances: 1`, HA explicitly deferred as YAGNI on three nodes. That call was revisited, not overturned:
`instances: 2` with `podAntiAffinityType: required` (#294), because one instance holding every app's
database makes one node a single point of failure for all of them — and a StatefulSet will not replace a
pod whose object still exists on a dead node. The principle stands: consolidation concentrates risk, so
the substrate's own redundancy is what buys it back.

## What this ADR deliberately does not re-establish

The 2026-07 foundation decided three things, and only the substrate half survived. The other two were
retired later and must not be resurrected by reading this as a foundation document:

- **The scheduling half** — node labels (`proxy`/`priority`), a `proxy=false:NoSchedule` taint on cp-2,
  and a Workload Profile vocabulary delivered through ConfigMaps and `valuesFrom`. All of it retired
  (#217) and recorded as **Retired: Workload Profile** in `CONTEXT.md`. Scheduling is expressed where it
  is felt: resource limits, and `nvidia.com/gpu` for the GPU.
- **The SSO half** — Authelia as the forward-auth provider, with OIDC explicitly deferred. Both gone:
  the gate is Envoy's OIDC filter + OPA (ADR-0085) and the directory and issuer are Rauthy (ADR-0084).

So: a reader who finds an old reference to "the app foundation" should read it as *this* decision, not as
the three-layer foundation the deleted spec described.

## Alternatives rejected (as recorded then, and still true)

- **One postgres per app** (the pre-2026-07 shape, and where Gitea/Grafana/Outline were individually
  headed) — N backup targets for one operator, N upgrade windows, N opportunities for a version skew
  nobody notices. The state volume count, not the pod count, is what decides this.
- **A cache per app** — same arithmetic, smaller numbers: redis state here is rebuildable by design
  (`immich`/`outline` caches, `pi-slack-signal`'s keyspace), so the *only* thing consolidation buys is
  one fewer thing to run, and the only thing it costs is a shared blast radius that the tier already
  admits to.
- **The `database` namespace declared once and apps deployed into it** — mixing app pods into the
  substrate's namespace makes the namespace's RBAC, its network policy and its prune boundary mean two
  things at once. The databases live there; the apps do not.

## Consequences

- A new app's database is one `Database` CR + one SOPS role password in `infrastructure/database/cnpg-cluster/`,
  never a manifest in the app dir. Rotation is ADR-0087's-world: one file, mirrored (`CONTEXT.md`
  "Role-Password Mirror").
- Every app's availability is coupled to `database/pg`'s. The coupling is stated, not hidden: `instances: 2`
  with required anti-affinity is the answer, and an upgrade window that moves a postgres pod is a
  cluster-wide blip (see `docs/talos-upgrades.md`'s ordering rule, which is derived from it).
- `postgresGID: 999` is inherited from the retired self-built image and is **immutable** on a live
  Cluster (ADR-0006's amendment). It is harmless — `fsGroupPolicy: File` re-applies whatever is declared
  — and resets to 26 only at a future cluster recreation, not as a cleanup.
