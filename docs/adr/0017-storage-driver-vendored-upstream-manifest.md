# The storage driver is a vendored upstream manifest, tag-pinned and re-vendored by hand

Status: Accepted (2026-10-12). It supersedes nothing — it records a choice that had been implicit
since 2026-07-09, when the file was first copied — and it was written the day that choice cost us an
outage.

`truenas-csi` is not an app. It is the CSI driver behind **every** PersistentVolume in this cluster
(49 of them: NFS for app state, iSCSI for `pg-cluster`, `valkey` and `vmsingle`), so a change to it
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
  pin still needs a human window: it touches all 49 volumes' paths.
- Verification after a re-vendor, in order: workloads Ready at the new tag, every PVC `Bound`, both
  cnpg clusters healthy, and a real `Backup` completing end to end. **Not** a PVC resize — expansion
  is irreversible. Throwaway NFS and iSCSI PVCs exercised through provision → attach → mount → delete
  are the reversible smoke test.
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
