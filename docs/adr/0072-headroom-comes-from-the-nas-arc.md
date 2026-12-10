---
# The cluster's headroom comes from the NAS's ARC: 14 GiB Nodes and 80 GiB disks

Status: Accepted (2026-12-10). Issue #618 (and #502 for the reboot it rides on). It continues
[ADR-0068](0068-requests-are-measurements-in-a-pooldefaults-map.md), which measured the gap it
closes, and reads [ADR-0038](0038-pve-host-rebuild-9-2-ext4-lvm-thin.md) for the host baseline.

## The decision

The three Nodes' memory requests sat **3.10 GiB above the Survivable budget** with cp-0 at **96 %**
of its allocatable — a scheduling wall, not exhaustion: no Node has been under `MemoryPressure`
since the rebuild's first week. The cluster could not produce the 3 GiB (ADR-0068 had just measured
every request *down*), and the host could not either: 58 of its 62.6 GiB were committed and
`MemAvailable` read 2.12 GiB against this repo's 4 GiB floor. The one *soft* allocation on the box
was the NAS's **ARC** — 9.83 GiB of vm 100's 16, with the appliance itself at ~3.3 GiB, no apps, no
Docker, no k3s. It was taken from there:

- **TrueNAS 16 → 8 GiB** (operator-side, not in git — the appliance's own supported minimum).
- **cp-0/1/2 12 → 14 GiB each**, in one window with the NAS *first*: 42 + 8 + 4 + 2 = **56 of
  62.6 GiB** committed. Allocatable goes 11.0 → 13.0 GiB per Node, so the **Survivable budget**
  goes 22.00 → **26.00 GiB** against ~25.1 GiB of requests — measured **25.94 vs 25.72 raw**, and
  3.4 GiB of host headroom with it: Σ guest RSS 55.3 GiB, `MemAvailable` 2.12 → **5.5 GiB**, swap
  untouched. The first post-window sample read 2.03 GiB and was a trap, not a result: six guests
  were still booting, and the reading climbed 3.5 GiB over the following half hour. A capacity
  window's acceptance is a settled multi-sample reading; `docs/hypervisor.md` records both numbers
  and why.
- **`vm_disk_size` 50 → 80 GiB** in the same window: the EPHEMERAL partition is what #618's
  evictions actually filled (26.2 GiB of containerd against 42.76 GiB of allocatable), Talos grows
  it on boot (`grow: true`), and 80 is the largest size the thin pool still pays for. Measured after
  the first boot: partition 51.4 → 84 GB, ephemeral allocatable 42.76 → **69.75 GiB**, node
  filesystem free 11.7/19.2/20.1 → **41.6/52.2/56.3 GiB**.

## Why not buy memory

62.6 GiB is 4 × 16 GB with **every slot filled** on the X11SSH-F, and SMBIOS declares
`Maximum Capacity: 64 GB`. Reaching 128 GiB means 32 GB UDIMMs the platform does not support — a
purchase, a test boot and a rollback path for ~64 GiB nobody has demonstrated a need for. The ARC is
the argument pointing the other way: 9.83 GiB of read cache in front of HDD pools whose workload is
sequential media streaming, where a demand-data hit rate of 88.3 % overstates what a *smaller* cache
costs — the reads that hurt are directory scans and re-reads, and the 1.5 GiB of ARC metadata is the
part a small cache holds worst.

## Considered options

- **Cap the ARC, leave the VM at 16 GiB** — zero downtime, and free-page reporting would have handed
  ~5 GiB back to the host. Rejected: the ledger would read 64 of 62.6 GiB, propped up by an in-guest
  tunable — the exact shape #175 froze on, and what the page-cache caveat in `docs/hypervisor.md`
  exists to forbid.
- **Take the 3 GiB from dev-arch (4 → 2) or haos (2 → 1) instead of the NAS.** Rejected: both use
  what they are given (RSS 3.93 / 2.00 GiB), and the NAS's read cache is the only allocation on the
  host whose absence costs latency rather than a broken desktop.
- **15 GiB per Node** — a 28.00 GiB budget and 2.3 GiB of margin. Rejected on arithmetic: it needs
  9 GiB, the NAS can give 8 without crossing its own minimum, and the remaining 3 would have to
  come out of the host floor.
- **100 GiB disks** — rejected against the pool: +150 GiB of declared size leaves ~36 GiB of thin
  pool, less than one Node's worth, with dev-arch already at 97 % of its 64 GiB.
- **Per-Node disk sizes** (only cp-0 was tight at the time) — rejected for the symmetry argument
  #275 already made, and because turning `vm_disk_size` into a map encodes a difference that normal
  writes erase within a month.

## Consequences

The NAS's demand-data hit rate falls from 88.3 % (at 9.83 GiB of ARC, 2026-12-10) to 72.6 % an hour
after the window with a 4.47 GiB ARC — cold, and it rises from there; sequential streaming is
unaffected, scans and re-reads pay. No `zfs_arc_max` was set: the adaptive target settled at 4.5 GiB
by itself, so a cap would have bought the host ~1.5 GiB it has no use for while costing the NAS hit
rate. `docs/hypervisor.md` carries the new ledger row, the measurements behind it and the window itself,
including the two things a future reader would trip on: the NAS gives up its memory **before** the
Nodes claim theirs, and vm 100's POSTINIT script is what starts the Nodes — so "start the NAS, then
change the cluster" boots them at the old value. What it records about the outcome matters just as
much: the transfer bought both allocatable *and* headroom, and the reading that made it look like it
had bought nothing was taken while the guests were still booting.

Anything tuned to a Node's **percentage** is stale by construction once this lands, the descheduler's
`LowNodeUtilization` floors included, now that a Node is 13 GiB of allocatable rather than 11. Their
re-derivation — and whether `KubeMemoryOvercommit` comes back on — stays in #618 behind a 7-day
measurement rather than riding a capacity window, because an alert retuned in the window that moved
its denominator measures nothing.
