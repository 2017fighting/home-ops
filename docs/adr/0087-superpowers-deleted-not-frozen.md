# superpowers deleted: the record goes, its four live subjects are migrated, and the gate narrows to a shape

Status: Accepted (2026-12-16). Issue #805. **Supersedes
[ADR-0028](0028-superpowers-retired.md) in whole** — the freeze it established, the tombstone, and the
check that asserted both. It is read beside
[ADR-0001](0001-hybrid-storage-model.md)/[ADR-0075](0075-the-protocol-boundary-is-block-nfs-or-the-node.md)
(the storage facts one migrated subject needed), [ADR-0026](0026-registry-retired-images-from-upstream.md)
(whose body names the deleted tree twice and now carries an amendment saying so), and
`docs/agents/issue-tracker.md` (where a design goes instead). It retires nothing else: the four
subjects it migrates are written up in the same change, and the two subjects it *deliberately* does not
migrate are named below rather than dropped silently.

## The problem

ADR-0028 froze `docs/superpowers/` on 2026-11-13: 34 files — 16 plans and 18 specs, written with a
spec-driven-development tooling this repo no longer has — kept **in place** behind a tombstone, with
check 16 asserting that nothing was added and nothing was removed. It rejected deletion explicitly and
gave three reasons.

Eight of the reasons that made freezing look cheap have since expired, and the record itself has aged
past the point where "frozen history" describes it:

- **Nothing has been added since 2026-09-23**, and the tombstone is wrong about its own contents: it
  reads "dated 2026-06-26 to 2026-11-02", and the newest tracked file is
  `plans/2026-09-23-meilisearch-1-54-upgrade.md`. The 2026-11-02 date names a file that is not there.
- **The links inside it are already broken.** `specs/2026-07-11-wave4-media-pipeline-design.md` cites
  `../../../../homelab-ops/docs/app-migration-roadmap.md` — a *different repository*, one that no longer
  exists on any machine that builds this cluster. Several specs describe mechanisms retired by later
  ADRs (the LAN registry, the Workload Profile, `hapi-hub`, glance).
- **Its 34 files are mostly already stated elsewhere.** An audit of every file against `docs/adr/`
  (86 at the time), `CONTEXT.md`, `CLAUDE.md`, `docs/agents/`, `docs/research/` and the live manifests:

  | verdict | files | what it means |
  | --- | --- | --- |
  | recorded elsewhere | 23 | the decision is stated by an ADR that outlived it, or by `CONTEXT.md`'s term and its Implementation line |
  | implemented but unexplained | 7 | the artifact is live; the *reasoning* is written nowhere outside the tree |
  | carried nowhere | 4 | neither a doc nor a live artifact; two of the four are about apps retired since |

  So the tree's remaining value was 11 files, not 34 — and the cost was 34 files a reader must be told
  not to trust, a tombstone whose job is to say "do not read this", 34 frozen paths to maintain in three
  tuples, a marker line asserted verbatim, seven tests, and one `EXTRA_GLOBS` entry.

The one thing ADR-0028 was right about is that the *hazard* is real: a `docs/…/specs/<date>-<name>-design.md`
reads as this repo's way of recording a design, so the next one written "where the others live" lands
looking current. That hazard is not the tree. It is what a check on the tree's shape catches, and a
check on the tree's shape does not need the tree to exist.

## The decision

**Delete the 34 files. Migrate the 11 that were not recorded anywhere. Narrow check 16 from a frozen
path list to a shape assertion.** Deleting the record and keeping its guard are one decision, not two:
the guard is what made the freeze worth having, and the guard was never the directory's name.

### The four subjects that were migrated

| subject | where it went | why it could not simply go |
| --- | --- | --- |
| every SQL/cache app on one cnpg cluster and one Valkey, in the `database` namespace | [ADR-0088](0088-one-postgres-one-valkey.md) | `infrastructure/database/*` is live and was unexplained; `CONTEXT.md`'s glossary covered only the retired scheduling half of that foundation |
| `pg` on iSCSI because `fsGroupPolicy: File` makes kubelet apply fsGroup(999) natively, which is what removed the `mapAll` StorageClass, the manual `chown` and the `postgresGID` override | a Status-line amendment on [ADR-0075](0075-the-protocol-boundary-is-block-nfs-or-the-node.md) | ADR-0017 records that iSCSI carries `pg-cluster` as a *fact*, and ADR-0001 states the opposite fact for NFS ("fsGroup is ignored"). The mechanism that chose between them was written down nowhere else |
| the zero-outage order for a Talos + Kubernetes upgrade: cp-2 → cp-0 → **cp-1 last**, one control plane at a time gated on etcd quorum, offline PVE snapshot before power-on, Talos OS on every node before the k8s minor, Cilium adopted to Flux before a node is touched, images pre-pulled | [`docs/talos-upgrades.md`](../talos-upgrades.md) | `terraform/variables.tf` holds only the resulting pins and ADR-0034 covers one precondition. The ordering, the budget and the nine deviations the window actually hit existed in one deleted plan |
| a kustomize `namespace:` transformer rewrites a SOPS-encrypted `metadata.namespace` to plaintext before Flux decrypts, and strict mode then rejects the file | a new **Encrypted Secret** term in `CONTEXT.md` | this is the 2026-08-21 incident's root cause, and it was written down in exactly one place — the spec for a Workload Profile delivery mechanism that has since retired |

Four files are **not** migrated, on purpose, and git history is where they stay:
`specs/2026-06-26-new-api-deploy-design.md` (an app this cluster never had — the k3s-era plan, not this
one), `specs/2026-07-16-gitea-secrets-sops-design.md` + its plan (Gitea retired, ADR-0036; the
`GITEA__<section>__<key>` mechanism is the app's, not the repo's), and
`plans/2026-09-23-meilisearch-1-54-upgrade.md` (Meilisearch retired, ADR-0036; its `data.ms`
version-coupling died with the app). Grafana-on-`pg-grafana`'s rationale also went unmigrated: it is one
consequence of the first row above, and its manifests say the rest.

### The gate: same number, different assertion

Check 16 keeps its number and becomes **`design_docs`** (`scripts/checks/docs_order.py`): every tracked
path under `docs/**/plans/`, `docs/**/specs/`, or `docs/superpowers/` is a finding. Three differences
from the freeze it replaces, and each one is an improvement rather than a compromise:

- **It fails on a NEW tree, not on a new file in one known tree.** The hazard is a design doc landing
  anywhere in `docs/`, so a guard that only knows one directory name guards the instance and not the
  class — this is strictly stronger than what it replaces, and it costs ~15 lines instead of ~140.
- **It has no list to maintain.** Adding a file these patterns match *is* the failure; there is no
  tuple a deliberate change must edit, which is ADR-0028's own argument turned around — 34 frozen paths
  existed to say "nothing new goes here", and the pattern says it without them.
- **Zero matches is the pass.** The old check called a vanished record a finding ("a tombstone that
  guards nothing asserts nothing") because it asserted presence; this one asserts absence, so the state
  that broke #330 — a `git rm --cached` leaving files in front of a reader — cannot arise, and no
  tombstone has to exist in order to be asserted about.

The number is not retired because check numbers are citation keys (`CLAUDE.md`, `CONTEXT.md` and the
ADRs write "check 16"), and check 15's hole is the precedent for the other choice: a number retires with
its subject and is never reused. Here the subject — "no design-doc tree in `docs/`" — outlives the
freeze, so the number stays with it.

## Answering ADR-0028's three reasons

They were the three honest arguments against this change, and each one is now a smaller problem than
the files it was protecting:

1. **"Six files outside the tree reference these paths, so a deletion points into nothing."** They are
   four comments in live config (`clusters/home/app-registry.yaml`, `clusters/home/hardlink-substrate.yaml`,
   `infrastructure/sources/cilium.yaml`, `renovate.json5`) and two quotation citations in
   `docs/research/dscp-egress/03-hath-and-platform.md`. Each comment was repointed to the live carrier of
   the fact it named — the two registry-side ones to the `CONTEXT.md` term that owns the mechanism, the
   Cilium and Renovate ones to `docs/talos-upgrades.md`, which is where their fact now lives. The two
   research citations stay as quotations with a note that the source is in git history: a research
   document records what was measured on a date, and rewriting a quotation's provenance would be worse
   than pointing at history.
2. **"ADR-0026's own sentence — the record must keep saying it — would need rewriting to remain true."**
   It gets a Status-line amendment instead of an edit, exactly as ADR-0069/0077/0078 do. The body of an
   accepted ADR is not rewritten; the amendment says what changed and when.
3. **"Deleting a record to prevent additions is the more destructive way to solve a naming problem."**
   The check was always what prevented additions, and it survives — narrower and cheaper. What the 34
   files bought was six stable paths and a directory name to assert on; both are cheaper to replace than
   to keep, and the audit above put the tree's actual content at 11 files.

## Alternatives rejected

- **Move to `docs/archive/superpowers/`** — ADR-0028's own rejected alternative, and still rejected for
  the same reason plus a new one: a path-only check over `docs/` covers the moved tree for free, so
  moving buys nothing the gate does not already buy, and it rewrites 17 internal and 6 external links to
  arrive at a directory whose name still says "design docs live here".
- **Keep the freeze** — the status quo, and the one that costs 34 unreadable files plus ~140 lines of
  machinery to protect 11 files' worth of content. It also keeps a tombstone that is already wrong about
  its own date range and a spec that cites another repository.
- **Delete without migrating the eleven** — the cheapest change, and it loses four subjects whose only
  copy was in the record: `git log` answers "what did the upgrade window hit" only to someone who already
  knows to ask.
- **Retire check 16 with the tree, prose only** — ADR-0028 rejected "prose only" for the right reason
  ("an instruction that cannot fail a push is not a guardrail in this repo") and check 15's precedent is
  that a number retires with its *subject*. The subject here does not retire: the next design doc is
  still the hazard.
- **A replacement tree (`docs/specs/`)** — ADR-0028 rejected creating a new home for designs in the same
  change that retires one, and this change does not create one. A design is a GitHub issue.
- **Keep the number for a narrower list** (same 34 paths, minus the deleted ones) — that is a check
  asserting nothing, since a list of paths that no longer exist matches nothing by construction. The
  freeze would be replaced by a `# nothing to see here` comment pretending to be a guardrail.

## Consequences

- **Adding a design doc fails a push.** Any tracked path matching `docs/**/plans/*`, `docs/**/specs/*`
  or `docs/superpowers/*` reports `[design]` and names ADR-0087's rule. `bash scripts/validate.sh`, the
  pre-push hook and CI all carry it, unchanged in wiring.
- **Nothing in `docs/superpowers/` exists.** A reader arriving from an old citation — a commit message,
  a closed issue, a plan's own internal links — finds a 404 in the working tree and the files in
  `git log --diff-filter=D -- docs/superpowers`. This ADR's appendix is the index of what was there.
- **ADR-0075 carries the fsGroup mechanism**, so "why is `pg` on a block device" is answerable from the
  ADR that decides protocols rather than from a deleted plan.
- **ADR-0088 owns the shared-substrate decision**, and it says explicitly which two halves of that
  foundation are *not* re-established: the node-label/taint scheduling half (retired, `CONTEXT.md`
  "Retired: Workload Profile") and the Authelia forward-auth half (retired with Authelia, ADR-0084/0085).
- **`CONTEXT.md` gains one term** — **Encrypted Secret** — for the `namespace:`-transformer trap, because
  the next person to "tidy" an app kustomization will otherwise meet the 2026-08-21 failure from scratch.

## Appendix: the 34 deleted paths

Plans:

```
plans/2026-07-09-app-foundation.md
plans/2026-07-09-storage-foundation.md
plans/2026-07-10-cnpg-iscsi-migration.md
plans/2026-07-16-gitea-secrets-sops.md
plans/2026-07-16-grafana-cnpg-migration.md
plans/2026-07-21-authelia-lldap-backend.md
plans/2026-07-21-flux-notifier.md
plans/2026-08-16-flux-notifier-v2.md
plans/2026-08-22-workload-profile-patch-components.md
plans/2026-08-27-app-registry-resourceset.md
plans/2026-08-28-hardlink-substrate-resourceset.md
plans/2026-08-29-cnpg-role-password-mirror.md
plans/2026-08-29-edge-parentref-component.md
plans/2026-09-08-cnpg-official-image-imagevolume.md
plans/2026-09-09-k8s-1-35-talos-1-14-upgrade.md
plans/2026-09-23-meilisearch-1-54-upgrade.md
```

Specs:

```
specs/2026-06-26-new-api-deploy-design.md
specs/2026-07-09-app-foundation-design.md
specs/2026-07-09-storage-foundation-design.md
specs/2026-07-10-cnpg-iscsi-migration-design.md
specs/2026-07-11-wave4-media-pipeline-design.md
specs/2026-07-13-glance-configmap-annotations-design.md
specs/2026-07-16-gitea-secrets-sops-design.md
specs/2026-07-16-grafana-cnpg-migration-design.md
specs/2026-07-18-renovate-selfhost-design.md
specs/2026-07-18-talos-disk-read-throttle-design.md
specs/2026-07-21-authelia-lldap-backend-design.md
specs/2026-07-21-flux-bark-notifier-design.md
specs/2026-08-16-flux-notifier-v2-notification-controller-design.md
specs/2026-08-22-workload-profile-patch-components-design.md
specs/2026-08-27-app-registry-resourceset-design.md
specs/2026-08-28-hardlink-substrate-resourceset-design.md
specs/2026-08-29-cnpg-role-password-mirror-design.md
specs/2026-08-29-edge-parentref-component-design.md
```

Every path above is prefixed with `docs/superpowers/`. The tree's `README.md` — ADR-0028's tombstone —
went with them; it was the one file whose content was an instruction not to read the other 34.
