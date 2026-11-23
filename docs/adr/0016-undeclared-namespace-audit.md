# Undeclared namespaces are audited from the cluster, not asserted from the repo

Status: Accepted (2026-10-12). The orphan cleanup below was performed on the live cluster;
`mise run ns-audit` is the standing check.

`scripts/lint.py` asserts that every namespace **this repo declares** carries a prune-disabled
marker. That check is correct, and it is scoped to declarations deliberately — it finds them by
what a manifest says, not by filename, so it covers namespaces declared inside other manifests
(`truenas-csi` lives with the storage driver's, `networking` with the edge component's).

It has a blind spot one level out, and this ADR is about that: **a namespace that exists in the
cluster and is declared nowhere is invisible to it.** Nothing is wrong with any manifest, so every
check stays green while the cluster accumulates orphans. This is not hypothetical — six such
namespaces had built up, four of them debris.

## What the investigation actually found

The issue that prompted this named three namespaces. Reading the cluster found **six**, and the
three it named were not quite the three that mattered:

| namespace | contents | how it got there | decision |
|---|---|---|---|
| `dls`, `drawio` | only `kube-root-ca.crt` and the `default` ServiceAccount | apps removed in `906bd85`; their protected namespaces outlived them | **deleted** |
| `multica`, `paseo` | same, plus three Released PVs | apps removed in `5c3b7af` / `af5f108` | **deleted**, PVs included |
| `cilium-secrets` | 2 Roles + 2 RoleBindings (TLS interception) | created by the Cilium chart, which **Terraform** installs | **allow-listed** — see below |
| `flux-system` | the Flux controllers themselves | bootstrapped before Flux exists | **allow-listed** — see below |

Two corrections to the issue's account are worth recording, because acting on it as written would
have destroyed live RBAC:

- **`cilium-secrets` is not empty.** The issue described it as "no secrets at all … arguably
  intentional". It holds two Roles and two RoleBindings for Cilium TLS interception, created by the
  Helm chart. It is deliberate infrastructure, not debris.
- **Two of the orphans were missed entirely** (`multica`, `paseo`), and they were the two that had
  left storage behind.

## Decision

**Delete the four debris namespaces and their Released volumes; allow-list the two legitimately
undeclared ones; check the cluster rather than the repo for this class.**

The four were removed from the live cluster on 2026-10-12, along with three Released PVs
(`csi.truenas.io`, reclaim `Retain`) still pointing at TrueNAS datasets through orphaned claims:

| claim | volumeHandle |
|---|---|
| `paseo/paseo-config` | `nova/k8s/pvc-2a7021fb-9838-401a-ae6f-0b85a6e6f6e6` |
| `paseo/paseo-workspace` | `nova/k8s/pvc-d35c9876-0862-4ddc-b703-e5e7b27bde4e` |
| `multica/multica` | `nova/k8s/pvc-f5036223-0cda-4f39-9fb7-ad836c86c108` |

The handles are recorded here on purpose. `Retain` means deleting a PV object does **not** delete
the backing dataset, so the data is still on TrueNAS — but the PV was the only object naming it,
and without the handle the only way back would be hunting ZFS datasets by hand.

**The two allow-listed namespaces are not declared, and must not be.** Both are created by
something outside Flux, and declaring them would make Flux a second writer of a namespace it does
not own — precisely the ownership conflict the prune-marker invariant exists to prevent:

- `flux-system` is where Flux runs. It exists before Flux can manage anything, so no Flux-managed
  manifest could have created it.
- `cilium-secrets` belongs to the Cilium chart installed by Terraform
  (`terraform/cilium-values.yaml`), which is outside this repo's Flux scope entirely. Declaring it
  in `infrastructure/` would put two owners on one namespace. *(Corrected 2026-11-23: the
  conclusion stands, its premise does not — Cilium became a Flux HelmRelease on 2026-10-31
  (`infrastructure/cilium/helmrelease.yaml`, 0a580cc) and `terraform/cilium-values.yaml` went with
  it, so the namespace is now rendered by that chart's own templates. It is still not declared by
  any manifest here, and must not be: the chart owns it, and a file would make Flux a second
  writer. `scripts/ns-audit.py`'s `ALLOW` entry is the current statement of the reason, with the
  live label `helm.toolkit.fluxcd.io/name: cilium` it was re-verified against.)*

## Where the check lives, and why not in lint

`scripts/ns-audit.py`, run as `mise run ns-audit`. It derives the declared set the way lint does (a
`Namespace` document anywhere in the manifest tree, plus one per App Registry row, since the
registry renders namespaces through `spec.steps`), reads the live set from `kubectl`, and reports
anything in neither.

It is a separate, deliberate command rather than a lint check because **lint never touches the
cluster** — it is the offline pre-push gate, which is what lets it run in CI and on a laptop with
no kubeconfig. An invariant about objects that exist only in the cluster cannot live there. The
allow-list is in the script with its reasons, so an exception is indistinguishable from
documentation rather than from drift.

It began as `scripts/ns-audit.sh` and became a member of the audit family like its siblings (#334):
the three exit codes and the single OK line come from `scripts/audit_common.py` rather than being
restated in bash, the cluster is read only through the family's one read verb, and the derivation
is a function a test can call. Two properties are now asserted rather than trusted — every
allow-list entry states its reason and is still undeclared by this repo, and an empty derivation
still refuses to report (2, "this script is broken, not the cluster").

It exits 1 on anything found, so it can gate a manual step now and a scheduled job later.

**The volumes are covered separately**, by `scripts/pv-audit.py` (`mise run pv-audit`), which is
the same idea one object kind over: a PersistentVolume that still exists while no manifest declares
it. It exists because this audit could not see them — the three volumes above were found by hand,
only because the namespaces still held their `claimRef`. Once a namespace is gone even that trace
is gone.

A PV is reported when it is not `Bound` and no ResourceSet template would render its name. The
`hardlink-substrate` volumes are therefore never reported: they are declared by template even while
unclaimed, which is the distinction that makes the check useful rather than noisy. Each finding
carries the `volumeHandle`, because that is what names the backing dataset once the claim is gone,
and it flags a `claimRef` whose namespace no longer exists. Like this audit it reports and never
deletes — a `Released` volume may be a deliberate recovery point.

Because that judgement is the human's, the volume audit also carries a `KEEP` map: the place a
deliberate recovery point is recorded, with its reason. Without it, keeping a volume would mean
failing the audit with exit 1 forever, which pressures the next reader into deleting the very
thing someone chose to keep. It is a list in the repo rather than an annotation on the object
(the shape this audit uses for the same reason) so the decision is reviewable and versioned.

## Volumes removed on 2026-10-12

The first `pv-audit` run found five, not the three this ADR originally recorded. All five were
removed, and the handles are kept here for the same reason as above:

| claim | phase | volumeHandle |
|---|---|---|
| `jellyfin/jellyfin` | Released | `nova/k8s/pvc-4da342ce-06b5-4bb8-884f-80425ab19718` |
| `default/gitea` | Released | `nova/k8s/pvc-8efeaeb2-a406-47fd-bfd1-3d232572e03a` |
| `emby/emby` | Released | `nova/k8s/pvc-962ba8c1-53b7-4eab-b47e-8366f1d9bb16` |
| `moviepilot/moviepilot-shadow-config` | Released | `nova/k8s/pvc-e2c0ef74-258c-4734-aef6-e6c9c6be950e` |
| `zz-marker-pv-zz-sso` | Available | — (static NFS; never claimed) |

The last one was this repo's own debris: the #70 verification created it, and its own cleanup
missed it. It survived *because* the check was proving that a prune-disabled annotation keeps an
object alive — the annotation worked, and nothing then noticed the object. That is the failure
mode this whole ADR is about, reproduced by the work that found it.

## Consequences

- The audit turns a silent failure mode into a loud one, but only when someone runs it. The class
  is otherwise still unguarded: `mise run ns-audit` is not wired into CI, because CI has no
  cluster credentials and should not need them.
- A namespace that is undeclared *and* unprotected is the dangerous combination, and the audit
  reports the first half while the existing lint check covers the second only for declared
  namespaces. Deleting a declared-but-unprotected namespace is what the marker prevents; deleting
  an undeclared one cascades the same way. The audit's output summarises what is inside each namespace
  — a count of resources excluding the two Kubernetes creates in every namespace — for exactly this
  reason: an empty one is debris, a populated one needs a human. It reports a COUNT rather than a
  listing, because a namespace like `flux-system` holds hundreds of objects and dumping them buries
  the finding (verified: it did).
- Adding an app no longer needs any namespace file: the registry row declares it (via the
  `namespace` step) and the audit sees the row. Removing an app is where this class comes from, and
  the removal runbook in the app-registry guidance is the place to point at this ADR — the
  namespace survives by design (it is prune-protected), so the removal is what has to clean up.

## Amendment (2026-10-13): two more members, and the claims invariant

The class this ADR names did not stop at namespaces and volumes. Two more objects turned out to be
invisible the same way, and each is now a sibling sharing the family's contract: exit 0 clean /
1 found / 2 cannot run, stdout carrying only the OK line, and a report that never deletes. The
`KEEP` escape hatch is per-script, and belongs where a human judgement can legitimately outweigh
the finding — a volume someone decided to keep, a claim someone decided to keep. `va-audit.py`
deliberately has none: an attachment left behind is never something to preserve, so there is no
judgement for it to record. That is the distinction, not an oversight:

- **`scripts/va-audit.py` (#84) — VolumeAttachments.** `pv-audit` cannot see them for two separate
  reasons: it steps over claimed volumes by design, and an attachment is not a volume at all. It
  looks for one stuck mid-detach (a `deletionTimestamp` its finalizer is not progressing past) and
  one whose `persistentVolumeName` no longer exists while it is *not* terminating — the "not
  terminating" guard is what keeps the ordinary teardown path, PV deleted first and attachment
  released moments later, from firing on every volume removal. Two had been stuck since
  2026-07-14/15; the attacher logged `failed to detach: persistentvolume not found` about ten times
  per object per 20 minutes, which is how they went unnoticed for three months, and
  `kubectl delete volumeattachment` (the obvious remedy) hangs on them, so the finding prints the
  finalizer removal instead.
- **`scripts/pvc-audit.py` (#85) — PersistentVolumeClaims.** This is the side `pv-audit` skips by
  construction (`if phase == "Bound": continue  # in use by a claim; not this audit's business`).
  **The invariant is not "is this name declared in a manifest", and that is the substance of this
  amendment.** Claim names come from four generators — PVC documents, ResourceSet rows, HelmRelease
  `persistence` blocks (where the *chart* picks the name), and operator/StatefulSet templates — so a
  name-matching audit would have to model three charts' and several operators' naming rules, and
  would report all of them the day a rule changed. Instead it asks what this ADR already asks of
  namespaces: does the live object carry evidence of a declaring source? Accepted: a Flux inventory
  label (suffix-matched against `*.fluxcd.{io,controlplane.io}/name`, because three families already
  exist and enumerating them is how the fourth slips through), an `ownerReferences` entry, or a live
  StatefulSet's `volumeClaimTemplates`. Deliberately not caught, so nobody mistakes it for more: a
  claim Flux applied and then stopped managing keeps its label, and a hand-made StatefulSet
  legitimises the claims it owns.

**The Consequence above — "only when someone runs it" — is now half-addressed.** The audits' CLI
contracts run offline in `scripts/validate.sh`, against a stubbed `kubectl` (`scripts/tests/`). That
scope is deliberate: exit codes, the single OK line, and what a finding says are exactly where every
regression in this family has been (pv-audit's `safe_load`/`safe_load_all` swallowing a declaration
set, ns-audit's failed inspection reading as a detection, pv-audit refusing an empty read). What it
cannot cover is the cluster, which is still what `mise run ns-audit|pv-audit|va-audit|pvc-audit` is
for. The claim audit's first live run reported exactly one claim and no false positives across the
other 47 — and that one was resolved the same day (the table below records what was inside it).

First live findings, recorded with their handles for the reason the tables above give — `Retain`
means the dataset survives the object, and the PV is the only thing naming it:

| claim | state | volumeHandle |
|---|---|---|
| `openlist/openlist-old-data` | removed 2026-10-13, after being inspected read-only first: a **pre-migration data directory**, not debris — `config.json` (it holds a `jwt_secret`, so it was inspected by key only), a 72 KB SQLite `data.db`, `local/cc-switch-sync/v2`, logs | `nova/k8s/pvc-b68281cb-65b7-4bbc-aa37-77d5851c8ed6` |
| `default/storage-test` | removed 2026-10-13; contents were one 19-byte `probe` file from an earlier smoke test | `nova/k8s/pvc-92e585f0-b486-434b-b307-9f56f0d989bb` |

Both were counted by `pv-audit` among "in use" — they were `Bound`, so it stepped over them — which
is precisely why this audit had to exist for the count to mean anything. Removing the first took the
count from 48 to 47.

The `openlist` one is worth keeping as the worked example of the contract, because it is the case
where the audit had to *not* act: it was reported for a while with nothing touching it, and the
inspection that decided the outcome found a real database where a simpler assumption would have
said "unused claim, delete it". The report-only rule and the inspection-before-deletion habit are
what kept a one-way door from being opened on a guess — and the deletion, once a human had seen what
was inside, is what turned `mise run pvc-audit` green again.
