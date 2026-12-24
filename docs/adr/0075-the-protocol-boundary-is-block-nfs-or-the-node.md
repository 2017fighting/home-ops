# The protocol boundary: block for metadata, NFS for sharing, the Node for what its app rebuilds

Status: Accepted (2026-12-12). **Amended 2026-12-16: why `pg` is on a block device at all.** **Amended 2026-12-24: `magpie-state` leaves the NFS list** — upstream's SQLite-on-NFS warning ([ADR-0099](0099-magpie-block-volume-keeps-the-rolling-handover.md)) moved `/config` to `truenas-iscsi-snap30d` and kept the rolling handover with a same-node `podAffinity`. The mechanism this boundary rests on for metadata-dense state is the TrueNAS CSI driver's `fsGroupPolicy: File`: kubelet applies fsGroup (999, `postgresGID`) natively on a zvol, which is what eliminated the `mapAll` StorageClass, the one-time manual `chown` of the dataset through the TrueNAS REST API, and the reason the `postgresGID` override existed. ADR-0001 states the opposite for NFS ("fsGroup is ignored"), and choosing between those two facts is the decision this ADR makes; the migration that measured it is written up here rather than in the deleted plan that held it (ADR-0087). Continues [ADR-0055](0055-pvc-snapshots-are-a-storageclass-tier.md)
(the five NFS tiers) and [ADR-0057](0057-iscsi-tiers-and-the-reaper-that-bounds-recovery-points.md)
(their iSCSI twins, and the reserved `home-ops/iscsi/<tier>` path). It supersedes nothing. The two
findings it answers are #654 (a 56-minute `qbittorrent-private` startup) and the
`NodeSystemSaturation` alert that opened this work, whose root cause was four `agent-swarm` pools
running `bun install` on `/workspace/personal` over NFSv4.1 and dragging the whole `nova` pool down
with them.

## The question this ADR exists to answer

"Is it worth moving a volume off NFS onto iSCSI?" — asked once per volume, with the answer
re-derived from scratch each time, is how `hath-upload-cache` came to be classified as "bulk
sequential, leave it on NFS" in the very session that measured it as **3 000 000 small files**. So
the decision recorded here is not a list of volumes; it is **which question decides a volume's
protocol**, plus a check that fails when a manifest contradicts it.

## What the protocols actually are on this cluster

Both terminate on **one appliance**: vm 100, 4 cores, **8 GiB** since ADR-0072 took 8 GiB off its
ARC (which fell from 9.83 to ~4.5 GiB and lost its demand-data hit rate 88.3 % → 72.6 %), serving
HDD pools with **no SLOG and no L2ARC**. Three consequences, all measured rather than argued:

- **The protocol gives no bandwidth, no IOPS and no isolation.** That alert is the evidence: while
  four pools ran `bun install` over NFS, the **iSCSI** volumes on the same pool went from 12–21 ms to
  26–41 ms write latency (`pg-1/2`, `magpie`, `valkey`, `qbittorrent` all stalled). Moving a volume
  between protocols moves *how it asks the NAS*, never *how much the NAS has*.
- **What NFS charges is one round trip per file path.** #654's stalled loader thread has one kernel
  stack for 7842 torrents — `vfs_getattr → nfs_getattr → __nfs_revalidate_inode → nfs4_proc_getattr
  → rpc_wait_bit_killable` — and the storm is the same cost from the other side: `Open`/`Write`/
  `Link` at 30–49/s against 4 `nfsd` threads on 4 cores, all in `D`. A block device pays none of it:
  the metadata is XFS/ext4's, committed to a zvol, and the NAS sees one queue instead of a
  conversation.
- **What iSCSI costs is structural, and it is not performance.** One writer per volume
  (`ReadWriteOnce`); a detach/attach cycle per Node move; an iSCSI session in the Node's data path
  (the `iscsi-tools` extension is in the base Talos schematic, so all three Nodes can serve one);
  and a zvol that is **fully reserved** whether or not it holds data (measured below).

## The measurement that decided the batch, and the number it replaced

ADR-0055 and ADR-0057 both record migration cost as **~6–10 files/s** (`lanraragi-library` 5.7,
`syncthing-folders` 7.9), and this ADR was written expecting `hath-upload-cache`'s ~3 000 000 files
to be an **83-hour** copy. The first probes, taken on 2026-12-12 in the running pod, said the
estimate was wrong by three orders of magnitude:

| Probe (warm) | Result |
|---|---|
| `tar -cf /dev/null -C /hath/cache/00 .` (12 184 files, 2.0 GiB) | **2 s ≈ 6 000 files/s** |
| synthetic 2 000 × 100 KiB files into the Node's `/tmp` | 1 s |
| `dd if=/dev/zero of=/tmp/x bs=1M count=1024 oflag=direct` on a Node | 1 s ≈ 1 GB/s |
| the same 12 184 files through a `tar`→`tar` pipe into `/tmp` | **did not finish in 100 s — unexplained** |

**The 6 000 was the ARC.** That probe read a directory the same session had already read once, and
a 2 GiB directory fits in the appliance's ~4.5 GiB cache; the copy that actually ran — 24 concurrent
`tar` lanes over the same volume — measured **~44 files/s aggregate**, and one *cold* directory read
took over 200 s for ~12 000 files. So ADR-0055's ~10 files/s was much closer than the table above
claimed, and the 83-hour estimate was the right order of magnitude after all: the honest projection
for that volume is **~19 hours**.

Both directions are real and they are not symmetric, which is the part worth keeping:

| Side | Measured | Where |
|---|---|---|
| NFS **read**, cold, small files | ~40–60 files/s | this ADR, the copy that ran |
| NFS **write**, small files | 5.7–7.9 files/s | ADR-0055's two batches |
| block **write**, the same copy's destination | 1 GiB in 2 s; 2 000 × 150 KiB creates in 3 s | this ADR |

So the destination was never the wall, and neither was the link: **the appliance's per-file NFS
service is**, at ~50 files/s whatever the stream count once a handful of lanes have saturated it.
More lanes did not fix it (6 lanes ran at ~12 files/s; 24 at ~44), which is the same ceiling
`nfsd`'s four threads put under everything else in this repo.

What this changes about the batch, and what it does not:

- **`hath-upload-cache` is a ~19-hour background copy, not a window.** It runs while the app keeps
  serving from the old claim (an NFS source is mountable beside a live claim), so the cost is
  sustained appliance load rather than downtime — which is a cost this ADR's own premise says to be
  suspicious of, and the reason the refill path stays on the table for any cache this size.
- **The calibration step earned itself.** It was written into the batch on the strength of an
  unexplained probe, and the probe was the thing that was wrong.
- **The rule still holds**: a copy's cost is a per-file round trip, and a budget derived from a
  two-sided number will be wrong — just less often in the direction this ADR first guessed.

## Decision

**1. Three places, and each volume has exactly one judge.**

| Place | The volumes it is for | The judge |
|---|---|---|
| **Block** (`truenas-iscsi-*`) | metadata-dense, single-writer, can be stopped once | one round trip per file path is its enemy |
| **NFS** (`truenas-nfs-*`, the hardlink substrate) | shared (`ReadWriteMany`), or bulk sequential | many readers, or a few large reads |
| **Node-local** (emptyDir) | what its app can rebuild by itself | it should never have crossed the network |

The third place is new to this repo's vocabulary and it is the cheapest of the three: the Nodes'
`ephemeral-storage` is **69.75 GiB each, on the hypervisor's NVMe thin pool** (ADR-0072), measured
at ~1 GB/s, against a NAS whose pool is HDD. A build cache or a transcode scratch file does not need
to be on any NAS.

**2. The rule is enforced where it can be machine-checked.** `scripts/lint.py` check 24
(`storagemodel.protocol_problems`) files a finding for any declared `PersistentVolumeClaim` whose
`accessModes` contain `ReadWriteMany` while its StorageClass declares `parameters.protocol: iscsi`
(or `nvmeof`). A class that declares no protocol is declined rather than accused, because "which
protocol" is exactly what such a class has not said.

**3. `scratch` gets an iSCSI twin, and `hath-upload-cache` is its member.** `truenas-iscsi-scratch`
joins `snap30d`/`snap7d` in `storageclass-iscsi-tiers.yaml`: no `snapshot.*` keys and
`reclaimPolicy: Delete`, mirroring `truenas-nfs-scratch` — a cache's 544 GiB under `Retain` is the
leak `docs/storage-snapshots.md` exists to prevent. ADR-0057's rule that "a class earns its
existence from a member" is satisfied by that one volume, and `volblocksize: 16K` is free here
because the cache's p50 file is **111 KB** (p90 360 KB): nothing aliases below a 16 KiB record.

**4. The batch, in three windows, each a PR.** Tier membership is per volume and survives the
window; the *reasons* are in the table below.

| Volume | Now | To | Why |
|---|---|---|---|
| `qbittorrent-private/qbittorrent-state` | 10Gi `nfs-snap30d`, RWX | 10Gi `iscsi-snap30d`, RWO | SQLite + WAL, 1.2 GB db + 46 MB WAL, one GETATTR per torrent at startup (#654) |
| `agent-swarm/personal-*` × 11 | 20Gi `nfs-retain` (the legacy `nova/k8s` tree, no schedule) | 20Gi `iscsi-snap30d` | git worktrees and `bun install`; the 17 076-entry chown walk (#642) is a local-fs walk afterwards |
| `database/valkey-data` | 8Gi `nfs-snap7d` | 8Gi `iscsi-snap7d` | AOF `fsync` on NFS |
| `hath/hath-upload-cache` | 544Gi `nfs-scratch` | 544Gi `iscsi-scratch` (new class) | ≈3 000 000 files averaging 180 KiB served to peers — the estate's only random-small-read volume |
| `jellyfin/jellyfin-transcode`'s `transcodes/` | 50Gi `nfs-snap7d` | **emptyDir** | transcode output is scratch by definition; `cache/images` (trickplay, measured **50 MiB**) stays on the PVC |

**5. What stays on NFS is a decision too, not an omission.** The hardlink substrate's PVs (7 apps,
one dataset — hardlinks cannot cross a filesystem), `magpie-state` (ADR-0046's rolling upgrade needs
RWX), `immich-upload`, `lanraragi-library`, `lancache-store`, `hath-state`, `syncthing-folders`
(95 383 files, and its 3 h 20 m migration buys a sync daemon a little latency) and the sixteen 1–10 GiB
config volumes whose migration costs more than their I/O does.

## Counter-examples: when this rule does not apply

- **`ReadWriteMany` on a block class is not a tuning problem, it is a wrong volume.** Two writers on
  one zvol is corruption, not contention. There is no "block RWX" in this cluster and adding one
  (a filesystem cluster layer, or NFS re-exported from a zvol) re-adds every cost this ADR removes.
- **A cache may take a `Delete` class — but the test is "the app rebuilds it", not "I do not want to
  migrate it".** `hath-upload-cache` passes (`refillable purely by staying online`); a volume whose
  contents took a human a week to produce does not.
- **A cache that must hardlink into its consumer's tree cannot be node-local.** "Rebuildable" is
  necessary and not sufficient: `<emptyDir>` is a different filesystem, so a cache whose whole
  purpose is linking into a worktree would silently become a copy. See the 2026-12-14 amendment.
- **A large, incompressible, sequential volume gains nothing from block.** Same pool, same HDD, same
  NAS — a protocol swap there is pure migration cost.
- **A small, low-I/O config volume is not worth a window.** Twelve 1–5 GiB claims stay where they are
  even where the shape is nominally wrong; the boundary is a budget, and a migration is paid in the
  app's downtime, not in bytes.
- **Do not read this as "NFS is slow".** The read half measured 6 000 files/s. What is slow is the
  cross-network *write* of many small files, and the per-file metadata storm a client-side tree walk
  generates.

## What this costs, stated

- **A block volume's move is a detach/attach, and the descheduler no longer causes one.**
  `descheduler` runs in live mode and, since 2026-12-16, protects exactly these claims
  (`podProtections.extraEnabled: [PodsWithPVC]` with
  `config.PodsWithPVC.protectedStorageClasses` = the three `truenas-iscsi-*` classes), so a swarm pod
  no longer pays a session teardown for a rebalance it was not getting. #704 measured that: 19
  evictions in 7 runs since 2026-12-12, 8 of them block-backed, and the one case that could be
  followed end to end put the pod back on the node it left 31 s later. NFS claims stay evictable —
  a remount costs nothing, which is this ADR's own premise. A move caused by anything else still
  pays the detach/attach, and the alternative (pinning each pool to a Node) trades it for a worse
  one.
- **A zvol is fully reserved, so `hath-upload-cache` costs the pool its whole capacity on the day
  it is created.** Measured 2026-12-12 on the first block volume this ADR provisioned: a brand-new
  10 GiB claim came back with `refreservation` **12.16 GiB** and `used` at 12.16 GiB *before a byte
  was written* — the reservation is `volsize` plus the 16 KiB-block rounding and ZFS overhead, and
  there is no thin option in the class parameters. So the 544 GiB cache will hold **~660 GiB** of a
  pool that reads 15.42 TiB available, immediately and permanently, whether or not the app fills it.
  That is affordable here and it is still the number to budget from — not "it will grow as it
  fills". (This paragraph is the amendment: the first version of this ADR said the reservation was
  unknown and had to be read off the appliance. It was, and it was the less convenient answer.)
  Nothing else in the batch is big enough for the difference to matter: the eleven personal volumes
  reserve 20 GiB each out of a claim they fill to ~1 GiB, which is 220 GiB of pool for 11 GiB of
  data — stated here so the next reader does not discover it in `zpool list`.
- **Expansion on block works, but it is not online.** ADR-0055's class expansion is online because a
  dataset's `refquota` is; a zvol goes through `csi-resizer` and then the filesystem's own grow.
  Measured 2026-12-16 on a throwaway `truenas-iscsi-scratch` claim (1 → 2 GiB, #704): the zvol and
  its `refreservation` reached the new size within seconds and `/sys/block/<dev>/size` in the
  running pod already read it, while the ext4 filesystem stayed at the old size behind
  `Resizing`/`FileSystemResizePending` — the grow runs at NodePublish, so it waits for the next pod
  start. Recreating the pod cleared both conditions: `capacity: 2Gi`, `df` 1.9G, the pre-existing
  50 MiB byte-identical, a 1.2 GiB write at 790 MB/s. So `hath-upload-cache`'s 544 GiB can be
  raised, at the price of one pod restart and the new size's reservation on the pool at once
  (a zvol is fully reserved). Its header promised the NFS behaviour before this was run.
- **The migration's unit of cost is a file, and neither direction is free.** Cold NFS reads run at
  ~40–60 files/s and NFS writes at 5.7–7.9, so a budget taken from either alone is wrong — and
  `hath-upload-cache`'s ~3.0M files are therefore ~19 hours of sustained appliance load, not a
  window. The batch opens with a calibration for exactly this reason, and it is the step that
  caught the first estimate being an ARC hit. That copy then landed at 437.7 of 453.5 GiB (#685,
  measured 2026-12-13) with every directory complete and 1–4 files short per subdirectory — the
  intake it outran — and no second pass was affordable, because a re-walk costs the same hours
  whatever the byte delta is. So a live source is copied to a point in time, which
  `docs/storage-snapshots.md` › "Migrate one PVC onto a tier" now states as the rule.
- **`truenas-nfs-retain` outlives this batch without keeping its promise.** The eleven personal
  volumes are its only bound claims, and `docs/storage-snapshots.md` claims it has had none since
  2026-12-08 (they landed on the same day, in the same launch). After window 2 that sentence becomes
  true, and the class stays declared only for its four `Released` PVs.

## Consequences

- `CONTEXT.md` gains **Block-backed volume** and **Node-local cache**, tightens **Personal Volume**,
  and stops describing **Snapshot class** as two flat lists — the tier is the window, the protocol is
  the second dimension, and `scratch` now exists on both.
- `docs/storage-snapshots.md`'s `truenas-nfs-retain` bullet is corrected to say what is true now
  (eleven bound claims) rather than what was true before agent-swarm launched.
- #641 (`agent-swarm`'s `api-data` on `snap7d` while it holds an at-rest key) rides along in no
  window: it is a tier decision on an existing block volume, and it stays its own issue.
- The next volume that arrives gets one question, not a debate: does its access mode permit block,
  and is it metadata-dense enough to pay for the move?

## Amendment (2026-12-14) — a cache that must share a mount with its consumer is not node-local

#642 asked whether the eleven **Personal Volume**s' caches were the wrong side of this ADR, and #716
put the remainder as "three caches on a snapshot tier". For the largest of the three the answer is
**no, and it stays**, which is a rule exception this ADR has to state rather than leave to be
re-derived.

`BUN_INSTALL_CACHE_DIR=/workspace/personal/.bun-cache` is neither this repo's setting nor the
chart's: it is `ENV` in upstream's `Dockerfile.worker`, and the comment beside it gives the reason —
"Bun hardlinks node_modules from its cache only when both sit on one mount; agent worktrees live
under /workspace/personal, so the cache must too". `src/providers/acp-targets.ts` carries the same
variable into every provider session, so an agent's own `bun install` inherits it too.

**Measured on the volume, 2026-12-14.** A fresh cache dir and a fresh `bun install` under
`/workspace/personal/tmp` returned **one inode on both sides** (`ino=1179661 nlink=2`) — the link is
real, not documentation. `worktrees/` shows the same saving from the other end: `du -sh` 226M against
`du -sh --count-links` 434M on `coder-0`. An `emptyDir` for that cache is therefore a different
filesystem and every one of those links turns into a copy, paid inside the worktree rather than
inside the cache.

The other two are this repo's to move (`MISE_DATA_DIR`, `UV_CACHE_DIR` in the HelmRelease's
`config.extraEnv`), and moving them buys almost nothing: on `coder-0` — the largest claim, 3.6G of a
20Gi volume — `mise`+`uv` measure **4.0M** against `.bun-cache`'s **3.2G** (154,103 files). The
argument for keeping any of the three is also stronger than ADR-0070 stated it: the HelmRelease's
own history is **five revisions in the 36 hours those claims have existed** (2026-12-12T18:02 →
2026-12-14T03:11, the last two chart bumps each rolling all eleven pools), so an ephemeral cache is
cold several times a day rather than once a month.

**What this amendment does not decide is the tier's cost**, because it could not be measured. The
read `docs/storage-snapshots.md` documents (`usedbysnapshots` off the appliance) answers `401 Invalid
API key` for a key the CSI driver still authenticates with over `wss://…/api/current` (#718; newest
`VolumeSnapshot` `readyToUse: true`, 2026-12-13T19:19). A churning cache on a 30-day tier is
plausible cost and unproven cost, and this ADR does not get to call it either. #718 restores the
measurement; a tier change for this volume waits for it.

**Decision: no manifest change.** The bun cache stays on the **Personal Volume**, `mise`/`uv` stay
beside it, and this ADR's third place is narrowed by one sentence — it does not hold a cache whose
links must cross into the consumer's own filesystem.

## Amendment (2026-12-14) — the class the batch left behind is gone

The decision above says `truenas-nfs-retain` *"outlives this batch without keeping its promise… the
class stays declared only for its four `Released` PVs"*. All four of those PVs are now deleted:

- javdb-rss's `pvc-03fd36c6`, which `pv-audit` carried as a `KEEP` entry — a mislabel, since
  ADR-0031 had explicitly rejected keeping that data (its 2026-12-14 amendment records the
  correction);
- and the three stuck `personal-*` datasets from the same batch, which cleared with the NAS reboot
  and #502's cleanup.

So the class was declared with **zero bound claims and zero `Released` PVs**, and was retired on
2026-12-15 (#747). It was predicted that the object would need deleting by hand, on the reading that
the infra Kustomizations carry `prune: disabled`; **that reading was wrong**. Those markers protect
the Kustomization OBJECT from its parent's GC (`CONTEXT.md` › **Infra Pivot**), and the contents are
pruned by the Kustomization's own `spec.prune: true` — so the merge alone removed the StorageClass,
and the empty `nova/k8s` root was the only thing left to destroy by hand. What that drops is
`dataset-audit`'s denominator entry for the legacy tree — now a Known gap in
`docs/storage-snapshots.md`, with `--prefix nova` as the on-demand check.

Recreating the class is one file and one apply, and it would start from an empty `nova/k8s`: the
tier's declared `datasetPath` does not re-find anything this cleanup destroyed.
