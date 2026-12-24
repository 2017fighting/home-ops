# magpie's SQLite moves to a block volume, and the rolling handover stays

Status: Accepted (2026-12-24). It amends [ADR-0046](0046-magpie-rolling-upgrade-on-an-rwx-volume.md)
D1's ReadWriteMany premise and D6's "no affinity", [ADR-0075](0075-the-protocol-boundary-is-block-nfs-or-the-node.md)'s
list of volumes that stay on NFS, and [ADR-0094](0094-excluding-the-gpu-node-is-not-a-selector.md)'s
one-affinity-shape rule for magpie. It supersedes nothing: ADR-0046's RollingUpdate, drain pair and
lock probe all stand, and the probe's conclusion is now a property of the filesystem underneath.

## The problem

Since **v0.1.7000** (commit `695e4d6`, reported by a Kubernetes user whose SQLite files on an
NFS-backed `/config` were corrupted with nothing said), magpie prints one amber line at start when
its folder `/config/magpie` or its cache folder `/config/cache/magpie` is on a network filesystem:

> `! magpie's folders /config/magpie and /config/cache/magpie are on NFS, a network filesystem,
> whose locks SQLite can't rely on: the databases magpie keeps there (Artifacts' data, the Sessions
> search index) can be corrupted. Keep magpie's folder on a local disk or block storage (a cloud
> disk, a ReadWriteOnce volume), not NFS or SMB`

`docs/docker` names the two databases: `/config/magpie/artifacts/data.db` and
`/config/cache/magpie/said-v3.db`. The log line is in this pod: its `/config` is the
`magpie-state` claim on `truenas-nfs-snap30d` (RWX), which is NFS.

This is the boundary ADR-0075 already drew — block for metadata-dense state, NFS for sharing —
with magpie on the wrong side for one reason: ADR-0046 moved the claim to ReadWriteMany so a
rolling update could run two pods on one volume, and `truenas-nfs-*` is the class that serves
RWX. The same ADR recorded the lock worry and probed it: NFSv4.1 holds `flock` well enough for
`gateway.serving.lock`. That probe answered the question it asked (can two magpies coordinate a
handover) and never answered SQLite's (are POSIX byte-range locks on a cached remote filesystem
sound). Upstream says no, and magpie is not a place to bet against SQLite's own documentation.

Measured in the running pod on 2026-12-24: `/config` is **760 MiB across 15,969 files**
(`magpie/` 354M — `runtimes/` 204M, `gemini-signatures/` 64M, `routing/` 39M, `icons/` 22M;
`data/` 250M; `cache/` 111M; `home/` 43M; `state/` 1.3M), and `/config/home` carries its own
SQLite databases (the Gemini CLI conversation `.db` files) that benefit from the same move.

## The decision

**D1 — the whole `/config` claim becomes ReadWriteOnce on `truenas-iscsi-snap30d`.** A new claim
`magpie-state-block` (`apps/magpie/magpie-state-block-pvc.yaml`, 20Gi, RWO, `Retain`, 30-day
snapshots) — new because `storageClassName` and `accessModes` are immutable
(docs/storage-snapshots.md › "Migrate one PVC onto a tier"). Whole, not the two warned-about
folders: `/config` is the app, the app-template 2→1 rename trap argues against splitting a release
into chart-created plus standalone claims, and a second claim for two subfolders would buy
nothing (D2 needs the same-node pin either way). `truenas-iscsi-snap30d` and not a scratch class:
`/config` is irreplaceable and small (ADR-0055).

**D2 — RollingUpdate stays, and the two pods are pinned to one node.** ADR-0046's
`maxSurge: 1` / `maxUnavailable: 0`, its `MAGPIE_DRAIN: "300"` + 310s grace pair, and its
`gateway.serving.lock` handover all stay. What changes is the scheduler constraint:
`defaultPodOptions.affinity` carries the ADR-0094 `gpu NotIn true` node exclusion **plus** a
required `podAffinity` on the app's own label,
`app.kubernetes.io/name: magpie`, `topologyKey: kubernetes.io/hostname`. That is upstream's own
ReadWriteOnce template (`docs/reference.md`: "A ReadWriteOnce volume needs the new pod on the old
one's node, so the example Deployment … has a required `podAffinity` on its own label with
`topologyKey: kubernetes.io/hostname`").

It works because a ReadWriteOnce claim constrains the **node**, not the pod: on one node the
kubelet stages the block device once and bind-mounts it into both pods, so the new pod mounts the
same ext4 filesystem the old one has, with no detach/attach in between. And because that
filesystem is local to the node, the locks the two pods share over it are the kernel's own —
SQLite's POSIX byte-range locks and `flock` on `gateway.serving.lock` both. The corruption
warning is about the network lock manager, and it is answered by removing the network from the
lock path rather than by trusting it.

**D3 — the exception is named and checked, like ADR-0094's.** `scripts/checks/registration.py`
gains `SAME_NODE_ROLLOUT_AFFINITY = {"magpie": "ADR-0099"}`: only a listed app may carry a
`podAffinity` in `defaultPodOptions.affinity`, and only in one exact shape — a single required
term, `labelSelector.matchLabels` equal to `app.kubernetes.io/name: <app>`, `topologyKey:
kubernetes.io/hostname` — beside the exact `gpu NotIn true` node exclusion. A `podAffinity` on
any other app, a wrong topology key, a wrong label, a preferred (soft) term, or any extra key is
a `scheduling` finding, and the contract tests pin each half. #217's default (a resource request
is the pin) is untouched for every other app.

**D4 — the costs, stated rather than discovered.**

- **A rollout is bound to the old pod's node.** If that node is cordoned, tainted or too full for
  the new pod, the rollout waits `Pending` until the old pod is deleted by hand. That is the
  price of zero-drop on a single-writer volume; it is the same condition upstream's RWO template
  has.
- **A node change is a detach/attach.** It happens only when the pod is evicted or its node
  fails, because descheduler protects `truenas-iscsi-*` claims (`PodsWithPVC`, ADR-0075's
  2026-12-16 cost note) and will not move magpie itself.
- **A zvol is fully reserved.** 20Gi reserves ~24 GiB of the `nova` pool the day it is created,
  whether or not the data reaches it (ADR-0075). Growing it later needs a pod restart.
- **`magpie-state` does not disappear; its dataset outlives it.** The cutover is the two-PR copy
  (`docs/storage-snapshots.md` › "Migrate one PVC onto a tier"): PR 1 declares
  `magpie-state-block`, a mover pod rsyncs `/config` while magpie keeps serving, the app is
  scaled to zero for a delta pass, and PR 2 points the HelmRelease at the new claim. The old
  claim/PV/dataset are deleted only after providers and sign-ins are seen intact.

## Considered options

- **Stay on NFS and rely on the ADR-0046 lock probe.** Rejected: that probe measured `flock`
  between two magpies, not SQLite's POSIX locks under NFS caching; upstream reports real
  corruption, and the target filesystem of the warning is exactly this one.
- **`truenas-iscsi-snap30d` + `strategy: Recreate`.** The simple shape every other RWO app here
  uses (`qbittorrent`, `mdcng`), and rejected by the operator: it gives back ADR-0046's
  zero-drop handover, and every upgrade becomes an outage window for the cluster's only model
  gateway.
- **Keep RWX on `/config` and split only the two SQLite folders onto a second RWO claim.**
  Rejected: the RWO claim still cannot be mounted by two pods on different nodes, so it needs
  the same `podAffinity` anyway, and it buys a second claim, two mounts and a partial copy for
  a strictly worse shape.
- **Ask upstream for an NFS-safe SQLite mode or a configurable database path.** Worth an issue
  later, but not a fix today; no upstream issue tracks it (searched 2026-12-24: the warning
  shipped from a user report in v0.1.7000 and has no follow-up on Kubernetes/RWO).
- **A block class with `ReadWriteMany`.** Impossible by construction: two writers on one zvol is
  corruption, not contention (ADR-0075 counter-example).

## Ran

**2026-12-24.** PR 1 (`#62`) declared `magpie-state-block`; Flux created it (PV
`pvc-0ec76a6f-b653-4624-a103-809b7b22ab03`, `nova/home-ops/iscsi/snap30d/pvc-0ec76a6f-…`, snapshot
task id 71, `30DAY` at 03:20 — verified on the appliance before any data moved). A `pvc-mover` pod
mounted both claims: the first `rsync -aHA --numeric-ids --delete` pass ran while magpie kept
serving (4m13s), then `kubectl -n magpie scale deploy/magpie --replicas=0` for the delta pass
(15986 files / 1.19 GB on both sides, `sha256sum` manifests identical line for line).

**One finding the copy carried over.** On the NFS export the files show `root:65532` mode 0600 —
the export's `mapAll` runs the server's permission check as root, so uid 65532 could read them
over NFS. On the block device the kernel checks the real owner, so the first pod on
`magpie-state-block` got `permission denied` on `providers.json`, `logins.json`, `settings.json`
(and said so in its log, no NFS warning). `kubectl -n magpie scale deploy/magpie --replicas=0`, a
root pod on the claim (`chown -R 65532:65532 /new`), then back to 1: every file now `65532:65532`,
no permission-denied lines, `magpie healthcheck` exit 0, providers/sign-ins intact. The lesson for
the next NFS→block copy here: `--numeric-ids` faithfully copies the NFS owner, and that owner is
an export artifact, not the uid the app runs as.

**The handover, measured on the block claim.** `kubectl -n magpie rollout restart deploy/magpie`:
the new pod stayed `Pending` on `home-cp-2` (the old pod's node, `podAffinity`), started, went
Ready, the old pod drained and left — two pods on one node over the one zvol, the log showing
`another magpie serves from /config/magpie` and then `the other magpie on /config/magpie let go`
14s later. No NFS warning line, zero `permission denied`.

**Old claim cleanup (one leftover).** Flux pruned the `magpie-state` PVC; its PV went `Released`
and was patched `Retain` → `Delete`. The CSI driver removed the NFS share, but `DeleteVolume`
fails `EBUSY` on the dataset (`zfs destroy -f -r` cannot unmount it): the appliance's
`nfs.get_nfs4_clients` still lists an open state `magpie/log-v1.bin` for `home-cp-2`, while no
node mounts the dataset (`/proc/mounts`) and no process holds the file. The external-provisioner
keeps retrying; the 788 MiB dataset (and the Released PV object) clears once that stale client
state is released — a node reboot or nfsd restart — and `pv-audit` reports the PV until then.
