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
  in `infrastructure/` would put two owners on one namespace.

## Where the check lives, and why not in lint

`scripts/ns-audit.sh`, run as `mise run ns-audit`. It derives the declared set the way lint does (a
`Namespace` document anywhere in the manifest tree, plus one per App Registry row, since the
registry renders namespaces through `spec.steps`), reads the live set from `kubectl`, and reports
anything in neither.

It is a separate, deliberate command rather than a lint check because **lint never touches the
cluster** — it is the offline pre-push gate, which is what lets it run in CI and on a laptop with
no kubeconfig. An invariant about objects that exist only in the cluster cannot live there. The
allow-list is in the script with its reasons, so an exception is indistinguishable from
documentation rather than from drift.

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
