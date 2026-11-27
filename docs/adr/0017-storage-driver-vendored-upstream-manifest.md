# The storage driver is a vendored upstream manifest, tag-pinned and re-vendored by hand

Status: Accepted (2026-10-12). It supersedes nothing — it records a choice that had been implicit
since 2026-07-09, when the file was first copied — and it was written the day that choice cost us an
outage.

`truenas-csi` is not an app. It is the CSI driver behind **every** PersistentVolume in this cluster
(49 of them when this was written, 44 on 2026-11-27 as retired apps gave theirs up: NFS for app state,
iSCSI for `pg-cluster`, `valkey` and `vmsingle`), so a change to it
changes the mount, expand and snapshot paths of all of them at once. Upstream publishes three ways
to install it — one deploy manifest (`deploy/truenas-csi-driver.yaml`), a Helm chart (since v1.3.0)
and an OLM/operator bundle — and this repo takes the first: a **copy** of that manifest in
`infrastructure/storage/`, image-pinned by release tag, with a list of local deviations re-applied
by hand on every re-vendor.

## Why the copy, not the chart, not the operator

- **Distribution.** The chart is published only as an index file on
  `raw.githubusercontent.com/truenas/truenas-csi/master/charts` — there is no OCI repository. Adding
  it means a `HelmRepository` pointed at a moving branch of someone else's GitHub, which is weaker
  provenance than a tag we diff against.
- **Scope.** The chart also manages the `StorageClass`, the `VolumeSnapshotClass` and the API-key
  Secret. All three are already declared here — including the SOPS-encrypted secret, which would
  have to move into chart values or be handed over via `existingSecret`. The migration is a rework
  of the `storage` component, not an upgrade of one file.
- **Shape.** The operator path is OLM/OpenShift-shaped: a CRD plus a custom resource that then owns
  the workloads. It buys multi-tenancy (many TrueNAS appliances) we do not have, and it makes the
  thing being debugged one level further from the manifest.

The cost of the copy is real and is the reason for this ADR: **the pin is the only version signal we
have, and nothing was watching it.**

## What not watching it cost (2026-10-12)

The pinned tag was `v1.1.1`. Upstream had released `v1.1.2`, `v1.2.0`, `v1.3.0` and `v1.4.0`, none of
which Renovate proposed — its built-in `kubernetes` manager only scans `k8s/` directories, and the
Dependency Dashboard did not list the driver at all.

The driver's TrueNAS websocket session had gone unauthenticated at some unknown earlier point. The
container had been running 30 days with 0 restarts, and its health was *visually* green because
`core.ping` needs no session: the log line `TrueNAS ping successful` kept repeating while every call
that mattered failed. Worse, a failed lookup was wrapped as `code = NotFound, "volume not found"` —
so the error pointed at the volumes, not at the session, and sent the first hour of investigation at
the wrong layer (the API key itself was valid; the same key returned 200 for the same call from
inside the same pod).

| what it broke | how it surfaced |
|---|---|
| the `jellyfin-cache` expansion | PVC stuck `Resizing` with `ControllerResizeError`; spec `50Gi`, capacity still `10Gi` |
| the 15:17 `pg-cluster-daily` Backup | `failed`: "deadline exceeded" after the 20-minute snapshot budget, every retry re-reading `ENOTAUTHENTICATED` |
| the `vmsingle` volume | same "volume not found" errors in the controller log, for a volume that was healthy and mounted |

Two things about that day are worth keeping. First, ADR-0013's documented backstop held: the failed
Backup's ZFS snapshot still completed on TrueNAS 4 minutes later, so the data was captured even
though the k8s→CSI handshake timed out — but the `Backup` CR is `failed`, which means it is not a
recovery point. Second, the mitigation was one command (`kubectl -n truenas-csi rollout restart
deploy/truenas-csi-controller`): the driver re-authenticates at connect, which is exactly what
v1.2.0's fix (#54, commit `d9689e6`) makes it do on its own once the session dies.

This is the failure mode the missing version signal produced: **a silently dead session looks like a
storage bug in whatever happens to need storage next.**

## The deviations, and what the re-vendor did to them

Seven differences from upstream's file, and nothing else. The list lives in the header of
`infrastructure/storage/kustomization.yaml`, next to the provenance, so a re-vendor does not have to
rediscover it:

| # | deviation | why |
|---|---|---|
| 1 | namespace carries the prune-disabled marker + `pod-security.kubernetes.io/*: privileged` | it is declared here (ADR-0016's rule) and the node plugin is privileged |
| 2 | upstream's plaintext Secret removed | ours is `truenas-csi-secret.sops.yaml` |
| 3 | real config values in `truenas-csi-config` | upstream ships `YOUR-TRUENAS-IP` placeholders |
| 4 | driver image pinned to the release tag (2 places) | upstream ships `:latest` |
| 5 | `csi-provisioner` cpu request 25m | local tuning |
| 6 | `/lib/modules` and `/etc/iscsi` as `DirectoryOrCreate` | neither exists on Talos until created |
| 7 | two whitespace-only lines dropped | oxfmt runs over the copy |

A previous deviation — the iscsiadm shim hardcoded to `/usr/local/sbin/iscsiadm`, the Talos path —
was **deleted** by this re-vendor rather than carried forward: v1.4.0 solves the same problem
generically (the shim searches `PATH`, because "distributions disagree on where iscsiadm lives …
and naming a path makes execvp skip the search and fail with a bare exit 127"). A deviation that
upstream adopts should leave, or the list stops meaning anything.

The re-vendor itself is a three-way merge, not a re-copy: base = the previously pinned tag, ours =
this file, theirs = the new tag. That keeps the deviation comments and rationale intact and turns the
merge conflicts into the deviation list, which is how the seventh item (`DirectoryOrCreate`) was
found again.

## Consequences

- Renovate now extracts the driver and its five sidecar images from the vendored file (custom regex
  manager, own group so a driver bump is never merged as a rider on the weekly app-image PR). The
  pin still needs a human window: it touches every volume's paths (49 of them on 2026-10-13, 44 on
  2026-11-27).
- Verification after a re-vendor, in order: workloads Ready at the new tag, every PVC `Bound`, the
  cnpg cluster (`database/pg-cluster` — singular; this phase said "both clusters" until 2026-10-13,
  when a run of the protocol found the second one does not exist) healthy, and a real `Backup`
  completing end to end. **Not** a PVC resize — expansion is irreversible. Throwaway NFS and iSCSI PVCs
  exercised through provision → attach → mount → delete are the reversible smoke test.
- Open knob: tag vs digest. Harbor's ghcr proxy has served stale tags before (the reason
  `ADR-0006`'s operands are digest-pinned), so if a re-vendor ever lands a binary that does not match
  its tag, the answer is `pinDigests` and `@sha256:…` in this file.
- Deliberately not adopted this round: the driver's Prometheus metrics (`--http-endpoint` on the
  sidecars, `deploy/monitoring/` upstream). Separate change, separate blast radius.
- Two hazards that cost time during the *upgrade* itself, both benign, both worth recognising next time:
  the mirror's **first** pull of a new tag can show `ImagePullBackOff` while Harbor fetches it
  upstream (the digest then matches ghcr exactly — verified `sha256:f388c67b…` for v1.4.0 — so the
  tag is not stale, the pull is just slow; deleting the stuck pod re-pulls immediately), and an
  iSCSI `DeleteVolume` can answer `EBUSY: cannot destroy …` until the reference drains and then
  succeed on a provisioner retry (5 retries, ~3 min). That second one is ADR-0013's "dataset is
  busy" under a different name — the answer is to let the retries run, not to clean by hand.
- Recovery points taken on the day: `pg-cluster-pre-csi-v140-20261012` (before the re-vendor,
  hand-made `Backup` CR, completed in 21s) and `pg-cluster-post-csi-v140-20261012` (after it, 26s,
  which is also what proves `CreateSnapshot` works at v1.4.0 — the call that failed silently all
  day). Neither exists in a manifest: one-off ops artifacts, recorded here because ADR-0016's audits
  only cover namespaces and volumes.

## Amendment (2026-10-13): the sidecar tags moved out of the vendored file

The Consequences bullet above says Renovate "extracts the driver and its five sidecar images from
the vendored file". The driver still lives there — it *is* the re-vendor pin. The sidecars no longer
do, and that is what this amendment records. ("Five" was wrong anyway: it is six,
`livenessprobe` appearing in both the controller Deployment and the node DaemonSet.)

Renovate did exactly what it was configured to do and opened PR #78, bumping six sidecar tags
*inside* the copy: `csi-provisioner` v6.1.1→v6.4.0, `csi-attacher` v4.11.0→v4.13.0,
`csi-snapshotter` v8.5.0→v8.6.0, `csi-resizer` v2.1.0→v2.3.0, `livenessprobe` v2.18.0→v2.20.0,
`csi-node-driver-registrar` v2.16.0→v2.18.0. Merging it would have left the file disagreeing with
upstream's `deploy/truenas-csi-driver.yaml` at a tag upstream never wrote — upstream's `master` *is*
the v1.4.0 tree (`git diff v1.4.0 master -- deploy/` is empty) — i.e. an **eighth** deviation on the
one file whose premise is "upstream + seven, and the seven are the merge conflicts". The next
re-vendor's three-way merge would then either conflict on those lines or silently keep ours, and the
deviation table would be wrong either way.

So the sidecar versions moved to a kustomize `images:` override in
`infrastructure/storage/kustomization.yaml`, and the copy keeps upstream's tags as dead weight.
Renovate tracks the override instead — a file this repo owns outright, so a bump can never dirty the
copy. The deviation count stays seven, and sidecar lines need no attention when re-vendoring.

Four things about that split are worth keeping, because they are not obvious from either file:

- **The override wins in the rendered output, and that is checked, not assumed.** Rendering with the
  override set to upstream's tags reproduces the pre-change output byte for byte (a pure refactor),
  and raising a tag *only* in the override changes the rendered image while the copy still shows the
  old one. The second check is the one that matters: had the `name:` strings been mistyped, the
  transformer would silently no-op and the copy's tags would quietly have stayed authoritative.
- **`renovate.json5` now carries two managers with disjoint file patterns** — driver in the copy,
  sidecars in the override. The copy's seven sig-storage lines are still present and still match the
  sidecar regex, so a single manager spanning both files would have proposed PRs against images the
  override ignores: green CI, no behaviour change, and a dirty vendored file. That is the trap this
  split exists to avoid.
- **The snapshotter/controller pair — both halves now watched, the same day.** `csi-snapshotter` is
  one half of an `external-snapshotter` release whose other half is `snapshot-controller`, pinned at
  v8.0.1 here with CRDs vendored from v8.2.0 — halves upstream never ships apart, and here it is the
  controller that lags its own bundle. The packageRule grouping `registry.k8s.io/sig-storage/**` was
  written expecting both halves to be tracked, but the Dependency Dashboard showed
  `infrastructure/snapshot-controller/` detected by **no** manager: the built-in `kubernetes` manager
  scans `k8s/` dirs only, which is precisely how the same gap produced the driver outage this ADR
  records. Both halves were brought in the same day, and the `images:`-override split above is what
  made that a one-file change rather than a second vendored-manifest special case.
- **The CRD half's signal is a work item, not a version bump — the one place this repo wants a
  comment-only dependency.** `00-crds.yaml` has no version field, so the only thing Renovate can hold
  is the last tag the bundle has been **reconciled** with, recorded as a `re-vendor-target` line in
  that directory's `kustomization.yaml`. A PR against it therefore *does not* deploy anything: it says
  "upstream released <tag>", and the work is to reconcile the CRDs with that tag's — copy them if they
  changed **and** move the controller image to the same release, because the two halves are one release
  upstream and are validated together. The first run of that procedure, v8.2.0 → v8.6.0, resolved as a
  **no-op**: all three `snapshot.storage.k8s.io` CRDs are md5-identical between the two tags upstream,
  so the bundle was already at the newer content. Worth knowing for the next one — the comparison has to
  be *parsed* YAML, because this repo's formatter re-indents YAML sequences and a raw diff against
  upstream therefore shows every line as changed while meaning nothing. It is
  grouped with the rest of the storage stack so the person reading it sees that. Two design notes
  worth keeping: the obvious alternative — `enabled: false` to keep it quiet — is a trap, because a
  disabled dependency disappears from the Dependency Dashboard entirely (`terraform/variables.tf`
  lists its two `enabled: false` pins as an empty file entry), which would reproduce this ADR's
  original failure mode; and adding the pin exposed a latent fragility in the shared
  `# renovate:` comment manager, whose `\n.+` captured across lines under multiline semantics
  (`siderolabs/talos` captured `/dev/sda`, and `kubernetes/kubernetes` was captured not at all).
  `[^\n]+` is provably identical under the current semantics and correct under either, so the fix
  came with the pin.
- An image-only bump of the controller is tolerable because the VGS CRD existence check *degrades*
  rather than failing — but **which** reason has changed once already. Up to v8.6.0 the reason was the
  feature gate: `CSIVolumeGroupSnapshot` defaulted to `false` and the check is gated on the gate, so
  passing no `--feature-gates` skipped it entirely. **From v8.7.0 the gate defaults to `true`** (GA,
  upstream #1475), which retires that reason; what holds now is the check's own shape, read in the
  source at the tag rather than inferred from a release note: both `cmd/snapshot-controller/main.go`
  and `cmd/csi-snapshotter/main.go` list the VGS CRDs first and, when that fails, log
  `VolumeGroupSnapshot CRDs were not found; disabling the VolumeGroupSnapshot feature for this run`
  and continue. Not vendoring the three `groupsnapshot.storage.k8s.io` CRDs therefore costs one
  warning per controller start, and nothing else — `truenas-csi` does not implement
  `GroupControllerCreateVolumeGroupSnapshot`, so group snapshots would buy nothing here even if they
  were installed. Note also that upstream's own `v8.6.0` deploy manifest still pins the v8.5.0 image:
  the manifest tag is not the release tag, so a re-vendor that copies it verbatim gets a binary older
  than the tag it thinks it vendored.
- **The failure class this ADR names is now watched on charts too (2026-11-13, #232).** Every chart
  pin in the repo had this file's shape — a version, and nothing reading it: `ref.tag` on the
  `OCIRepository` sources that 31 `chartRef` consumers share, the `gateway-api` `GitRepository` tag, and
  `chart.spec.version` on the ten `HelmRepository`-backed releases. Renovate's built-in `flux` manager —
  the only stock parser of Flux manifests — defaults its `managerFilePatterns` to `gotk-components.y(a)ml`
  alone, so the Dependency Dashboard listed **zero** chart dependencies while victoriametrics sat 12
  minors behind and the fleet-wide app-template pin a whole major. `renovate.json5` now carries two file
  patterns (`infrastructure/sources/`, `infrastructure/**/helmrelease*.yaml`) and the pins report as
  ordinary dashboard rows. The vendored manifests here keep their regex and `kustomize` managers: their
  pins live in files no stock manager parses, which is why this ADR's lesson — *a pin is only as visible
  as the updater that knows where it lives* — has no single fix, only a per-surface one. The general term
  is CONTEXT.md's **Version Signal**.
The bump #78 proposed landed on 2026-10-13 as the first run of this protocol against the override:
seven deps on one release, merged as `1772cc2` (PR #82). It went through
clean: the eight image lines rolled with no restarts and **the documented Harbor first-pull stall did
not occur**, so that hazard is a "may", not a "will". The reversible smoke test round-tripped the same
token through both an NFS and an iSCSI throwaway volume and removed both, and the two recovery points
of the day are `pg-cluster-pre-csi-v860-20261013` (70s) and `pg-cluster-post-csi-v860-20261013` (20s) —
the latter being the end-to-end proof that `CreateSnapshot` works at v8.6.0. `scripts/validate.sh`
remained offline-only throughout and proved none of it.

## Amendment (2026-11-27): v8.7.0 turned the gate on, and the graceful path is what holds

`v8.7.0` made `CSIVolumeGroupSnapshot` GA and **default-on** (upstream #1475), which retires the
reason the Consequences bullet used to give for tolerating an image-only controller bump. Merging
Renovate's #99 therefore owed two things beyond version numbers, and both were paid before the merge:

- **The CRD half reconciled as a NO-OP, again.** All three `snapshot.storage.k8s.io` CRDs are
  md5-identical between v8.6.0 and v8.7.1 (parsed YAML compared as well), so `re-vendor-target` moved
  to v8.7.1 truthfully and no re-vendor was owed. Upstream's `groupsnapshot.storage.k8s.io` bundle
  stays out of `00-crds.yaml` on purpose: even with it installed, the driver would also have to
  implement `GroupControllerCreateVolumeGroupSnapshot`, which `truenas-csi` does not.
- **The graceful path was observed on the live cluster, not trusted from the release note.** Both
  processes log at startup: `VolumeGroupSnapshot CRDs were not found; disabling the
  VolumeGroupSnapshot feature for this run`. Worth knowing for the next upgrade: the two halves reach
  it by **different errors**. The snapshot controller in `kube-system` has RBAC for the group, so its
  list is answered `404` and it exhausts the retry window (`context deadline exceeded`); the driver's
  sidecar has no such rule, and an unregistered resource type cannot match one, so it gets `403
  forbidden`. Same degrade, same warning — the code path is the error return, not the error kind.

The run, for the next person: the eight image lines rolled with **no restarts** (both
`snapshot-controller` replicas and `truenas-csi-controller`), 44/44 PVCs `Bound`, `pg-cluster`
healthy on 2 instances, and the reversible smoke test round-tripped one token through an NFS and an
iSCSI throwaway volume provisioned at the new tags (provision → attach → mount → write/read → delete;
`Volume deleted` in the provisioner log, no PVs left, namespace removed). Both recovery points
completed — `pg-cluster-pre-csi-v871-20261127` (17s) and `pg-cluster-post-csi-v871-20261127` (42s,
20Gi) — and the latter was taken *after* the roll, which is what proves `CreateSnapshot` works at
v8.7.1. The `.sops` secret, the seven deviations and the `images:` override needed no attention:
the override owns those tags, so the render changed in image lines and nothing else. Once again
`scripts/validate.sh` was green offline and proved none of this.
