# Hypervisor (PVE host): capacity ledger, block layer, and the guest-freeze runbook

One physical PVE host, six VMs, one NVMe. Every **Node** the cluster has (CONTEXT.md "Cluster
topology") is a VM on that host, so the cluster's real floor is the hypervisor: a failure there
presents as three "node" failures at once, and no Kubernetes lever can reach it. Two failure modes
live at this layer — cp-1's Tesla P4 dropping off the bus ([docs/gpu.md](gpu.md)) and the **Guest
Freeze** of 2026-11-03 (#175). This document holds the host-side invariants that keep the second one
from coming back, the evidence that diagnosed it, and the runbook that recovers it. The freeze is
the one worth writing down precisely because it *reads* as a cluster problem from the inside: node
NotReady, "Kubelet stopped posting node status", every API surface of the Node dead — and none
of it is Kubernetes' or Talos's to fix.

## Host capacity invariants (the committed-memory ledger)

The host has **62.6 GiB** physical. Ballooning is off on every VM (`balloon=0`), so a VM's `memory`
value is not a ceiling — it is memory QEMU has committed and the kernel has handed out. The ledger:

| VM | role | before #275 | after #275 | after #618 (2026-12-10) |
| --- | --- | ---: | ---: | ---: |
| 110/111/112 — cp-0/1/2 | Talos control planes | 15 + 15 + 8 = 38 GiB | 12 + 12 + 12 = 36 GiB | 14 + 14 + 14 = 42 GiB |
| 100 — truenas | NAS (PCIe passthrough storage) | 18 GiB | 16 GiB (operator-side) | 8 GiB (operator-side) |
| 103 — dev-arch | dev desktop | 4 GiB | 4 GiB | 4 GiB |
| 102 — haos | home assistant | 2 GiB | 2 GiB | 2 GiB |
| **Σ committed** | | **62 GiB of 62.6** | **58 GiB of 62.6** | **56 GiB of 62.6** |

The invariant: **Σ committed VM memory must leave host `MemAvailable` ≥ 4 GiB in steady state.**
Before #175 the ledger summed to 62 of 62.6 GiB — 0.6 GiB of true headroom, dressed up as 5.6 GiB
of "available" that was almost entirely page cache. That is the **page-cache caveat**: on a KVM
host, "reclaimable" page cache is reclaimed by swapping out guest pages, and on *this* host swap
lives on the same NVMe as every VM image — so a MemAvailable number propped up by cache is not
headroom, it is deferred disk traffic. Judge the floor with swap quiescent (`si`/`so` flat,
`pswpout` not climbing), which is also how #275's acceptance is measured.

**4 vs 6 GiB, reconciled**: the invariant floor is **≥ 4 GiB** steady-state `MemAvailable` — #275's
number, the one the ledger and the soak checklist below are written against. #277's original brief
said "6 GiB host headroom"; that was the **pre-#275 status quo** — the ~5.6 GiB `MemAvailable`
reading above, of which only 0.6 GiB was physically uncommitted — recorded before the ledger
arithmetic existed and superseded by #275's floor. What the post-#275 ledger leaves: 58 of 62.6 GiB
committed → **4.6 GiB physically uncommitted**, meeting the floor with ~0.6 GiB to spare — and the
TrueNAS trim (18 → 16 GiB) is the 2 GiB that closes the gap: git's 12/12/12 with TrueNAS still at 18
commits 60 of 62.6 and sits below the floor, which is why #275 lands as one maintenance window.

**2026-12-10 (#618)** moved the sum again, in the same shape and for the same reason: the NAS
16 → 8 GiB and the three Nodes 12 → 14 GiB, so **56 of 62.6 GiB committed**. Measured once the
guests settled, the floor is met with room: Σ guest RSS 55.3 GiB, host `MemAvailable` **5.5 GiB**,
flat across ten minutes — against 2.12 GiB before the window. The first sample, taken ~25 minutes
after the cluster came back, read **2.03 GiB** and looked like the transfer had bought nothing: six
simultaneous boots had the guests still filling their page cache and the host still absorbing them,
and the reading climbed 3.5 GiB over the next half hour. **A single `grep MemAvailable` inside the
first hour after a cold boot understates this host by ~3 GiB** — sample over five minutes instead.
The window, its measurements and its own ORDER MATTERS are below.

The ledger has to be a document rather than a Terraform constraint because half of it is not in
git: TrueNAS, dev-arch and haos are operator-configured on the PVE host. Any memory change to *any*
VM — including those — re-checks the sum. The #175 sizing (15/15/8) was itself historical: cp-2 was
small because it alone used to carry the egress-pinned media workload; ADR-0032 moved egress to
follow the pod, so the three control planes are now symmetric.

### The 2026-12-10 window (#618): 2 GiB per Node out of the NAS's ARC, 50 → 80 GiB disks

The cluster outgrew the ledger, not the workload. Requests ended **3.10 GiB above the Survivable
budget** with cp-0 at **96 % of its allocatable** — and no Node has been under `MemoryPressure`
since the rebuild's first week (2026-11-17/21). That is a scheduling wall, not exhaustion: the
thing to fix was allocatable, not usage. Nothing in the cluster could produce 3 GiB (ADR-0068 had
just measured every request *down*), and the host had no free memory either — 58 of 62.6 GiB
committed, `MemAvailable` at 2.12 GiB, already below this document's floor. One allocation on the
box was soft: vm 100's **ARC**, 9.83 GiB of the 16 GiB VM, with the appliance itself at ~3.3 GiB,
no apps, no Docker, no k3s, pools on HDD disks with no L2ARC and no SLOG. It was taken from there.

| VM | before | after |
| --- | ---: | ---: |
| 110/111/112 — cp-0/1/2 | 12 + 12 + 12 = 36 GiB | **14 + 14 + 14 = 42 GiB** |
| 100 — truenas | 16 GiB (operator-side) | **8 GiB** (operator-side) |
| 103 — dev-arch | 4 GiB | 4 GiB |
| 102 — haos | 2 GiB | 2 GiB |
| **Σ committed** | **58 GiB of 62.6** | **56 GiB of 62.6** |
| Σ guest RSS (measured) | 57.7 GiB | 55.3 GiB |
| host `MemAvailable` | 2.12 GiB | **5.5 GiB** (2.03 GiB at +25 min — boot churn, not the state) |
| swap | `pswpout` 0 | `pswpout` 0 |

Kubelet allocatable goes **11.0 → 13.0 GiB** per Node (Talos reserves ~1 GiB of the VM either way),
so the cluster's **Survivable budget** goes **22.00 → 26.00 GiB** against the same ~25.1 GiB of
requests — measured after the window: **25.94 GiB against 25.72 GiB of raw requests**, i.e. inside
by 0.22 GiB raw and ~0.8 GiB by the rule's own dedup. Thin, and deliberately not re-derived in this
window (see the note on the alerts at the end of this section). The cost lands on the NAS's read
cache: demand-data hits were **88.3 % at 9.83 GiB** before the window and read **72.6 % with a 4.47
GiB ARC** an hour after it (cold cache, rising). Sequential media streaming does not care; directory
scans and re-reads do, and the 1.5 GiB of ARC *metadata* is what a smaller cache is worst at holding,
while the appliance grew a 1.6 GiB reclaimable slab of its own for the same file tree. No
`zfs_arc_max` was set — the adaptive target settled at 4.5 GiB against a 6.76 GiB `c_max` on its own,
so a cap would have bought the host ~1.5 GiB it does not need while costing the NAS hit rate it does.

The disk half is #618's second finding: `/var` on a 50 GiB virtio disk held **26.2 GiB of
containerd** (overlay snapshots plus the content cache, stored twice because Spegel requires
`discard_unpacked_layers = false`) inside an EPHEMERAL partition Talos sizes to the whole disk —
42.76 GiB of ephemeral-storage allocatable. Image GC could release only 0.5–3.3 GiB of *unused
images* against a bill that is not images, so kubelet never got back above its 15 % floor and
evicted pods on 2026-12-09. `vm_disk_size` 50 → 80 GiB gives **69.75 GiB** allocatable (capacity 77.8 GiB, kubelet's eviction
reserve deducted); the thin pool (419.4 GiB declared, 182.8 GiB free after the resize, ~93 GiB of it
already in dev-arch and the NAS boot disk) still keeps room, and thin provisioning consumes only what
is written — the three disks went 92/94/58 % at 50 GiB to 58/59/51 % at 80. **No reinstall and no
partition work**: the live `VolumeConfig/EPHEMERAL` carries `grow: true`, so Talos expanded the
partition on the Node's first boot — measured: 51,376,029,696 → **83,886,080,000 B (84 GB)**, node
filesystem available 11.7/19.2/20.1 GiB → **41.6/52.2/56.3 GiB**.

**The window, in order.** Every step's position is load-bearing — the first three are the ledger,
the fourth is an automation nobody expects:

| # | step | why here |
| --- | --- | --- |
| 1 | `for n in 192.168.9.10 192.168.9.11 192.168.9.12; do talosctl -n $n shutdown; done` | three sequential shutdowns is how etcd loses quorum repeatedly (2026-11-21) |
| 2 | `qm shutdown 100`, then `qm set 100 -memory 8192` | the NAS gives up its 8 GiB **before** the Nodes claim 6, or the intermediate ledger exceeds 62.6. Cluster already down → nothing to quiesce, no NFS/iSCSI client inside the drop |
| 3 | `qm set <vmid> -memory 14336` + `qm resize <vmid> scsi0 80G` on each stopped Node, then `mise run tf-apply` **only to prove it reports no changes** | both are config mutations on a stopped VM (`qm set` refuses a memory change on a running one). Doing them by hand rather than by apply means the apply that follows is a read-only assertion: `No changes. Your infrastructure matches the configuration.` is the proof that the PVE side and git agree, and it keeps the provider's `started = false → true` diff from booting the Nodes before the NAS is up |
| 4 | `qm start 100` | vm 100 starts the Nodes itself: a POSTINIT init script (`/mnt/nova/important/app/home/zhao/pve-qemu-start-home-server.sh`, visible via `midclt call initshutdownscript.query`) curls `status/start` for 110/111/112. That is why step 3 must not start them and why step 4 is the *only* thing that does — and it is also what makes `qm set <vmid> -memory` possible at all, since PVE refuses a memory change on a running VM |
| 5 | `kubectl get nodes -o custom-columns=…` (13.0 GiB memory, 69.75 GiB ephemeral), `talosctl get volumestatus EPHEMERAL -n <ip>` (84 GB), `kubectl top nodes`, `mise run sizing-audit`, and `grep MemAvailable /proc/meminfo` on the host | the numbers the window exists for — plus the one it does *not* move (see the note above) |
| 6 | #502: three `pool.dataset.delete` calls (`nova/k8s/pvc-5843c5fe…`, `…286fc1dc…`, `…2e43cb78…`, 573 MiB together — stuck on a kernel ZFS reference no userspace call releases), then `kubectl delete pv` for the same three, and confirm every Bound PVC came back | the reboot #502 was waiting for is this one. **Both halves succeeded on the first try after the restart** — the one thing the issue's two failed attempts established is that the reference survives `zfs unmount -f`, so a reboot is the only reset, and this is the record that it worked |

Rollback is `git revert` plus one `mise run tf-apply` and `qm set 100 -memory 16384` plus a Node
stop/start: the declared change is in git but the hardware change is not, so the revert alone does
nothing until something restarts each VM.

**What the window measured.** The disk half worked exactly as sized (above). The memory half did
both things it was for: **13.0 GiB of allocatable per Node** and a **25.94 GiB Survivable budget
against 25.72 GiB of requests**, and **3.4 GiB of host headroom** — `MemAvailable` 2.12 → 5.5 GiB
with Σ guest RSS at 55.3 GiB, over ten minutes of sampling, swap untouched throughout (`pswpout` 0,
`SwapFree` = `SwapTotal`). The one reading that looked like a failure was the first: 2.03 GiB at
+25 minutes, while the six guests were still booting. That is a measurement trap worth the space it
takes — on a KVM host, `MemAvailable` during and just after a cold start describes the boot, not
the steady state, and the whole point of this section is that the two get confused. Anything tuned to a Node's **percentage** is
stale by construction once these land — including the descheduler's `LowNodeUtilization` floors,
which now measure against 13 GiB Nodes; re-deriving them, and whether `KubeMemoryOvercommit` comes
back on, stays in #618 behind a 7-day measurement rather than riding this window.

## Block layer (why the `disk` block reads the way it does)

Declared in `terraform/main.tf` (the `disk { … }` block, #275). The pre-#175 settings that made the
freeze possible were `iothread=0, cache=writethrough, discard=ignore, ssd=0` with
`aio=io_uring` — and the #175 suspicion, later confirmed as root cause, was exactly the
**virtio-scsi + io_uring without a dedicated iothread** combination: block I/O ran on the vCPU main
loop, so a stalled disk stalled guest *execution*, producing "QEMU still running, guest all dead".
The other three VMs already had `iothread=1` — which is why dev-arch only ever *saturated* its read
cap during bursts instead of freezing.

- **`iothread = true`** — moves block I/O off the vCPU loop into its own thread. The direct fix
  for the freeze's blast radius: a wedged queue can no longer wedge the vCPU. **It is inert on the
  control planes as shipped** (`virtio-scsi-pci`, per the Talos #11173 workaround, is not a controller
  qemu-server accepts it on — measured, with the warning in `journalctl` and no iothread object in
  VMs 110/111/112's QEMU command line). See [ADR-0038](adr/0038-pve-host-rebuild-9-2-ext4-lvm-thin.md)
  D7, and the rebuild section below.
- **`cache = "none"`** — O_DIRECT; QEMU stops buffering guest I/O in host page cache. With
  `writethrough`, QEMU's cache competed for the zero-headroom host memory, and every burst forced
  the kernel to reclaim it — reclaim on this host meaning swap-out to the shared NVMe.
- **`discard = "on"`, `ssd = true`** — TRIM reaches the thin-provisioned storage and the device is
  modelled as the SSD it is. Hygiene, not freeze-related.
- **`speed.read = var.vm_disk_read_mbps` (default 500)** — a **guardrail, not a performance cap**:
  no single VM may eat the shared NVMe (`local`, one physical device behind every qcow2). #175
  proved it is not a recovery means either — the freeze's read stream pinned *exactly at* the cap
  because the queue drained at exactly the cap; at 500 MB/s the same churn would have taken 5.5 h
  instead of 9.2 h. The cap neither caused nor could have shortened the freeze. (`aio` stays
  `io_uring`; the original #175 idea of soaking `aio=threads` was superseded once the root cause
  showed the missing piece was the iothread, not the async backend.)

Rollback, for the record: the whole change is `git revert` of #275's terraform commit plus one
apply — back to `iothread=0, cache="writethrough", discard="ignore", ssd=0, mbps_rd=300` and
15360/15360/8192 MiB. The provider stops and starts each VM once to apply it, wipes no disk, and
the PVE-side TrueNAS trim is untouched by it; the operator checklist below carries the same steps
as a row.

## Rebuild to 9.2 on ext4 + LVM-thin (planned window)

The host is being wiped and reinstalled on Proxmox VE 9.2 with **ext4 root + LVM-thin data** instead
of upgraded in place. The decision, the LVM arithmetic and the full list of retrofits being dropped
are [ADR-0038](adr/0038-pve-host-rebuild-9-2-ext4-lvm-thin.md); this section is the operator sequence,
written to be executed top to bottom with the acceptance list at the end serving as the stop condition.
The work is tracked as #319 — status there, not here.

**Executed 2026-11-21 19:20–22:00 CST; the host is on 9.2 and the cluster is back on its 11-21
revision. The measured outcome, for the next operator: `MemAvailable` 4.8 → **20.1 GiB**, `VFree`
0 → **8 GiB**, thin pool 419 GiB at 36 % after six guests, swap-out **0 B/s**, `root` 32 GiB. The
seven guests became six — 101 was dropped on purpose. Three traps were fixed before the window and
two more were found *by* it (the NFS-write deadlock and the DHCP-DNS stall, both below).**

**Pre-window state, re-measured 2026-11-21 15:00 CST:** `pve-manager/8.3.2`, kernel `6.5.13-5-pve`,
`proxmox-boot-pin` still pinning 6.5, `pve` VG 475.94 GiB with `VFree 0`, `pvesm` `local` 55.6 % +
`truenas` NFS 1.6 %, seven guests (100,101,102,103,110,111,112), backup job `enabled 0`, three Nodes
`Ready` on Flux `main@4d60049`. Host `MemAvailable` 4 GiB of 62 GiB with swap 1 GiB in use — the
ledger is still as tight as it was when the freeze happened.

**Why not in place:** `qm move-disk` to a thin pool needs free VG space the current layout does not
have (root 467.94 GiB of a 475.94 GiB `pve` VG, `VFree 0`), and `pve8to9` would carry the pinned 6.5
kernel, the retired vGPU stack and the dead `tsunami`/`kvmgt` configuration across with it.

### Before the window (can run online)

1. The BMC (`192.168.9.146`, DHCP, Supermicro X11SSH-F, firmware 1.71) answers HTTP 200 and
   `ipmitool -I open` talks to it from the host — the out-of-band console is live. A DHCP reservation
   is still the polite thing to do (the router's lease outlives neither a reinstall nor a switch
   reboot), but the window no longer blocks on it.
2. `proxmox-ve_9.2-1.iso` (1.71 GB) is downloaded and hash-checked on the workstation against
   `download.proxmox.com/iso/proxmox-ve_9.2-1.iso.sha256` — `4e88fe416df9b527624a175f24c9aa07…
   ef2c6c`, matching. The operator writes the USB stick from that file; the BMC's virtual media is
   the fallback, not a second mandatory copy. Burn nothing before the hash checks.
3. **Space is already met — nothing to prune.** Measured 2026-11-21: `nova` (the NFS export every
   guest restores from) has 15.1 TiB free, and the `backup` pool 441 GiB. The 2026-07 dumps were
   pruned at the copy source on 2026-11-21; the freed blocks are still held by
   `nova/important/vmbackup@auto-2026-11-21_00-00` (`usedsnap` 2.15 T), which is the replication
   retention's business, not this window's. **Do not destroy or hand-edit the pool**: its readonly
   replication targets carry `backup/data/smb/user-private` (the only copy of two users' files),
   `backup/data/iscsi` and `backup/important/app/{config,db}`.
4. Capture the host's own configuration — none of it is in the guest archives, and part of it is
   irreplaceable identifiers, not files (ADR-0038 D5):

   **A hand-listed `tar` is not enough** — `pve-www.key`, `authkey.pub` and `pve-root-ca.pem` sit at
   the top of `/etc/pve`, so a subset that only carries `priv/authkey.key` restores a *private* key
   without its public half and the WebUI stops issuing tickets. Capture the whole of `/etc` plus the
   pmxcfs database, which is the thing `/etc/pve` really is:

```bash
OUT=/tmp/pve9-bak-v2; rm -rf $OUT; mkdir -p $OUT
tar czf $OUT/etc-full.tgz /etc                      # everything, not a subset
tar czf $OUT/root-ssh.tgz /root/.ssh
tar czf $OUT/local-bin.tgz /usr/local/bin/dosthold.sh
sqlite3 /var/lib/pve-cluster/config.db ".backup $OUT/config.db"   # pmxcfs datastore (D5)
sqlite3 $OUT/config.db "pragma integrity_check;" > $OUT/config-db-integrity.txt
smartctl -a /dev/nvme0n1 > $OUT/smart-before.txt; lsblk -o NAME,SIZE,FSTYPE,PARTTYPENAME > $OUT/lsblk-before.txt
lspci -nn > $OUT/lspci-before.txt; cat /proc/cmdline > $OUT/cmdline-before.txt
qm list > $OUT/qmlist-before.txt; pvesm status > $OUT/pvesm-before.txt; lvs -a > $OUT/lvs-before.txt
free -g > $OUT/free-before.txt; lsusb > $OUT/lsusb-before.txt; zfs --version > $OUT/zfs-version.txt
ipmitool -I open mc info > $OUT/bmc-info.txt; ipmitool -I open lan print 1 > $OUT/bmc-lan.txt
pveversion -v > $OUT/pveversion-before.txt; dpkg --get-selections > $OUT/dpkg-selections.txt
systemctl list-unit-files --state=enabled --no-legend > $OUT/enabled-services.txt
ip -br addr > $OUT/ip-br-addr.txt
for d in /sys/class/net/eth*; do b=$(basename $d); echo "$b $(cat $d/address) $(grep PCI_SLOT_NAME $d/device/uevent)"; done > $OUT/nic-mac-map.txt
{ for vm in 100 101 102 103 110 111 112; do echo "=== VM $vm ==="; qm config $vm; echo; done; } > $OUT/vm-configs.txt
cd $OUT && sha256sum $(ls -A | grep -v '^MANIFEST') > MANIFEST.sha256
cd /tmp && tar czf pve9-bak-v2.tar.gz pve9-bak-v2   # may exit 1 on /etc/pve (live FUSE files) — check MANIFEST
```

   Then encrypt it off-host, from the workstation, and verify the roundtrip **before** trusting it —
   `/etc` contains three API-token UUIDs, the ACME `dns_cf` account, the SMTP password and the host's
   SSH keys. The recipient is read from the key file's `# public key:` line, not a `grep` for
   `age1[a-z0-9]*`: a post-quantum key is ~1959 characters and contains digits, so that pattern
   truncates it (ADR-0054):

```bash
ssh root@pve.example.com 'cat /tmp/pve9-bak-v2.tar.gz' \
  | age -r "$(grep -oE '^# public key: \S+' ~/.config/sops/age/keys.txt | tail -1 | cut -d' ' -f4)" \
      -o pve9-bak-v2-$(date +%F).tar.gz.age
age -d -i ~/.config/sops/age/keys.txt pve9-bak-v2-$(date +%F).tar.gz.age | tar xz -C /tmp/vfy \
  && shasum -a 256 -c /tmp/vfy/pve9-bak-v2/MANIFEST.sha256 && sqlite3 /tmp/vfy/pve9-bak-v2/config.db \
  'pragma integrity_check;'
```

   **Captured 2026-11-21 (v2), 27 files, one artefact:** `pve9-bak-v2-2026-11-21.tar.gz.age`,
   sha256 `abf5975a7fc2613df17cb62b60eec66f92fcfbe52757f1bdfbe447699f6672a9` — three copies, and the
   roundtrip (26/26 manifest entries + `integrity_check` = ok) was run on all of them:

| location | reachable after the wipe as |
|---|---|
| `/mnt/backup/pve9-bak/` (backup pool, **root dataset, rw**) | the same path right after step 7's `zpool import -f backup` |
| `/mnt/nova/important/vmbackup/pve9-bak/` (nova pool) | NFS `/mnt/pve/truenas/pve9-bak/` once VM 100 is up |
| `vps-hk-langlang:/root/pve9-bak/` | off-site, off the box |

   The pool-root location is not a preference. `backup/important/vmbackup` is a **readonly**
   replication target (`readonly=on`; a `touch` there fails with `Read-only file system`), so nothing
   destined for this window can be written beside its July replica. `pve9-bak` on the pool root is
   the one writable surface a wiped host can still reach.

   The v1 artefact (74 645 B, sha256 `a42726fe…db9b`, `etc-pve.tgz` + `host-etc.tgz`) stays in the
   same three places as a fallback and as the record of what was captured first; it is **not** the
   one to restore from — it lacks `pve-www.key`, `authkey.pub` and the pmxcfs database.

5. Cheap cluster-side evidence (not required, minutes): `talosctl etcd snapshot ./etcd-$(date +%F).db
   -n 192.168.9.10` (taken 2026-11-21, revision 125919396, 6228 keys, 235 MB), and one `pg_dump -Fc`
   of every database as the pre-window comparison point (ADR-0012's rule, applied to a maintenance
   window rather than a migration). Sixteen databases, all dumped 2026-11-21 — of that set `bifrost`
   needed `-U postgres` explicitly (it was owned by role `bifrost`, so the default `pg_dump -d bifrost`
   into the pod's own user silently produces garbage and exits 0); it and its role were retired by
   ADR-0040, so the current set is fifteen.

### The window

```bash
# 1) Cluster down first, together — three separate shutdowns are how etcd loses quorum repeatedly
for n in 192.168.9.10 192.168.9.11 192.168.9.12; do talosctl -n $n shutdown; done
qm stop 103; qm stop 102; qm stop 101      # dev-arch, haos, openwrt-test

# 2) Six guests to the NFS target (serialised, ~5-7 min each at 200 MiB/s), VM 100 to LOCAL.
#    --prune-backups keep-all=1 is NOT optional: storage `truenas` carries
#    prune-backups keep-daily=1, and vzdump prunes the same VM's older archives the
#    moment a new one finishes — i.e. it would delete the only other copy of the
#    very guest it just backed up. (On this host /tmp is on the root fs, not tmpfs,
#    so tmpdir is only a concern after the reinstall — step 6 sets it.)
#    ONE GUEST AT A TIME, bounded, page cache dropped between. Six parallel archives
#    is six times the dirty NFS page set on a host with 4.8 GiB available, and the
#    trap below is what that buys: vhost parked in wait_on_commit, TrueNAS
#    unreachable, "nfs: server not responding" forever. Measured 2026-11-21.
for vm in 101 102 103 110 111 112; do
  vzdump $vm --storage truenas --mode snapshot --compress zstd \
    --bwlimit 204800 --prune-backups keep-all=1 || { echo "STOPPED at $vm"; break; }
  sync; echo 3 > /proc/sys/vm/drop_caches
  grep -E "^(Dirty|MemAvailable):" /proc/meminfo   # Dirty must come back down, not climb
done
# VM 100 LAST, and to LOCAL — never into the NFS it serves
vzdump 100 --storage local --mode snapshot --compress zstd --bwlimit 204800 --prune-backups keep-all=1
```

   `--bwlimit 204800` (200 MiB/s) is a deliberate reduction from `0`: the 10 GbE link sustains
   ~1 GB/s, but at that rate a 50 GiB archive reaches page cache faster than it is committed, and the
   dirty set is what stalls reclaim. Forty minutes of backup instead of twenty-five is the right trade
   against re-running the 2026-11-21 incident inside the window that exists to end them. Serialising
   costs the same wall clock as the two parallel invocations did, because the bottleneck was always
   one NVMe read stream.

```bash
# 3) Verify every archive, then prove ONE of them restores (301 MB guest, offline).
#    --unique stops qmrestore from reusing VM 101's MAC; link_down=1 keeps it off the bridge.
for f in /mnt/pve/truenas/dump/vzdump-qemu-*-$(date +%Y_%m_*).vma.zst; do zstd -t "$f" || echo "BROKEN $f"; done
qmrestore /mnt/pve/truenas/dump/vzdump-qemu-101-*.vma.zst 901 --storage local --unique
qm set 901 -net0 "$(qm config 901 | sed -n 's/^net0: //p'),link_down=1"; qm start 901
qm stop 901 && qm destroy 901
```

   Then, **on the TrueNAS shell** (not on the host), put VM 100's archive on the `backup` pool — the
   one surface a wiped host can still reach, because the SAS HBA is what carries both TrueNAS's data
   disks and that pool. **Into `pve9-bak/` at the pool root, not into `important/vmbackup/`**: the
   latter is a readonly replication target, so a `cp` into it fails with `Read-only file system`,
   and its July replica of VM 100 is not the archive this window produced.

```bash
install -m 600 /mnt/nova/important/vmbackup/dump/vzdump-qemu-100-*.vma.zst /mnt/backup/pve9-bak/
ls -l /mnt/backup/pve9-bak/          # the age artefact + the ~8-9 GB VM 100 archive, nothing else
```

```bash
# 4) The egg must go before the chicken: VM 100 provides the NFS target everything else restores from
qm shutdown 100 --timeout 60 && qm status 100          # expect "stopped"
sync; mount | grep -c truenas                            # expect 0
pvesh get /nodes/pve/tasks --limit 5                     # no running vzdump/backup job
```

5. **Boot the 9.2 ISO** (USB stick; the BMC's virtual media is the fallback). Installer: disk
   `/dev/nvme0n1`, filesystem **ext4**, Advanced → LVM `hdsize=476, maxroot=32, swapsize=8,
   minfree=8` (thin pool ≈428 GiB, see ADR-0038 D2), hostname `pve`, `192.168.9.90/24`,
   gw/DNS `192.168.9.1`, `Asia/Shanghai`.

```bash
# 6) First boot: latest 9.2 packages, the GRUB/EFI/root-on-LVM fix 9.2 needs, and the
#    two host settings that must exist BEFORE any vzdump runs on this host.
apt update && apt dist-upgrade -y
[ -d /sys/firmware/efi ] && apt install -y grub-efi-amd64
printf 'tmpdir: /var/tmp\n' > /etc/vzdump.conf      # /tmp is a tmpfs in Debian 13
# Append rather than sed the stock file: the autoextend defaults live in ~30 comment lines
# that include worked examples (`# thin_pool_autoextend_threshold = 70` *and* `= 100`), so a
# `s/^#*thin_pool_autoextend.*/` rewrite hits the examples too. LVM's parser lets a later
# assignment win, and `lvmconfig` is how you prove which value took.
printf '\nactivation {\n\tthin_pool_autoextend_threshold = 80\n\tthin_pool_autoextend_percent = 20\n}\n' \
  >> /etc/lvm/lvm.conf
systemctl enable --now lvm2-monitor                  # dmeventd is what grows a filling pool
reboot; pveversion; uname -r                           # 9.2.x / 7.0.x-pve
lvs -a; pvesm status                                    # pve/root, pve/swap, thin pool pve/data
lvmconfig activation/thin_pool_autoextend_threshold activation/thin_pool_autoextend_percent  # 80 / 20
```

```bash
# 7) Hand the SAS HBA to the host TEMPORARILY and recover VM 100 from the backup pool.
#    Step 9's host configuration is NOT restored yet — deliberately: the archived VM configs
#    name a dir-storage qcow2 path, and only the expansion inside the archive
#    (qemu-server.conf: local-lvm:vm-100-disk-0, plus MAC/UUID/VMGENID) is correct on this host.
zpool import                                              # sees backup (last used by another system)
zpool import -f backup
ls -l /mnt/backup/pve9-bak/                                # the age artefact + VM 100's archive
qmrestore /mnt/backup/pve9-bak/vzdump-qemu-100-*.vma.zst 100 --storage local-lvm
qm set 100 -delete hostpci0                                # do NOT boot it with the HBA yet
qm start 100 && echo 'confirm TrueNAS is up on 192.168.9.163'
qm shutdown 100 --timeout 60; zpool export backup           # ★ export, or host and guest both write it
qm set 100 -hostpci0 0000:02:00,pcie=1,rombar=0; qm start 100
```

   `backup/important/vmbackup` stays mounted (readonly) at its stored mountpoint after the import;
   no `zfs set mountpoint` is needed, and it would fail there anyway.

   **Do not run `zpool upgrade`.** The host is ZFS 2.4, TrueNAS 25.10 is 2.3.4: a new feature flag on
   `backup` makes it unimportable there, permanently. After the handback the host must not `import -f`
   it either — the pool belongs to the guest now.

```bash
# 8) The rest, onto the thin pool. Restore the ISOs first: 110-112's ide3 names the Talos ISO,
#    and it lived on the `local` dir storage that was just wiped.
install -m 644 /mnt/pve/truenas/pve9-bak/iso/*.iso /var/lib/vz/template/iso/   # then verify by sha256
for vm in 101 102 103 110 111 112; do
  qmrestore /mnt/pve/truenas/dump/vzdump-qemu-$vm-$(date +%Y_%m_*).vma.zst $vm --storage local-lvm
done

# TRIM, per drive. `qm set <vmid> -scsi0 discard=on` does NOT work — the value is the
# whole drive string, not the one attribute (`property is missing and it is not optional`,
# measured on 8.3.2 with a scratch VM). Feed the current string back with discard added.
for vm in 100 102 103 110 111 112; do
  for d in $(qm config $vm | sed -n 's/^\(scsi\|virtio\)[0-9]*:.*/&/p' | cut -d: -f1); do
    cur=$(qm config $vm | sed -n "s/^$d: //p")
    case "$cur" in *discard=on*) continue;; esac
    qm set $vm --$d "$cur,discard=on"
  done
done

# BEFORE trusting cp-0: the rebuilt node inherits DHCP, so check what DNS it got.
# `1.1.1.1`/`8.8.8.8` here is the 2026-11-21 stall (see the resolver trap below): the node
# resolves nothing, NTP never syncs, kubelet sits in `Waiting for time sync` and the API
# server never starts — while `etcd`/`cri` both report HEALTH OK and look fine.
qm start 110; sleep 30
talosctl -n 192.168.9.10 get resolvers                     # expect 192.168.9.1, NOT a public resolver
talosctl -n 192.168.9.10 service kubelet | head -4          # `Waiting for time sync` = the resolver trap
sleep 30; kubectl get nodes -w                              # cp-0 Ready before the peers
qm start 111; talosctl -n 192.168.9.11 read /proc/driver/nvidia/gpus/0000:01:00.0/information
qm start 112
```

   VM 103 carries `usb0: host=1a86:55d3` and `usb1: host=057e:2009` for devices that are not on the
   bus today (the host enumerates the UPS and the BMC's virtual keyboard only). QEMU tolerates that
   at start — measured: a scratch VM with an absent `usb-host` device reaches `running` — so 103
   boots without them, and the entries can be dropped later if the devices are gone for good.

9. Restore host configuration — **the pmxcfs database, not files, and after the guests exist.**
   Copying the archived `qemu-server/*.conf` over a restored guest is the trap: those files name
   `local:<vmid>/vm-<vmid>-disk-N.qcow2`, i.e. the dir storage that no longer exists, so every VM
   would come back unbootable with its disks sitting on `local-lvm` under a config that cannot see
   them. The steps below restore the *identifiers* and leave the guest configs alone.

```bash
# 9a) the pmxcfs datastore: tokens, ACME account, user/ACL, mapping, storage.cfg, jobs —
#     everything except the seven guest definitions, which the restores above already wrote.
systemctl stop pve-cluster
cp -a /var/lib/pve-cluster/config.db /root/config.db.fresh-$(date +%F)     # the installer's own
install -m 600 /root/pve9-bak-v2/config.db /var/lib/pve-cluster/config.db
systemctl start pve-cluster
qm list                                     # 7 guests, all on local-lvm

# 9b) drop exactly what came back stale — the seven references to the dir storage
for vm in 100 101 102 103 110 111 112; do rm -f /etc/pve/nodes/pve/qemu-server/$vm.conf; done
pvesh get /cluster/resources --type vm | grep -c '"vmid"'    # expect 0: nothing lost, nothing stale

# 9c) the host-side files (config.db does not hold /etc/network, /etc/default/grub, …).
#
#     RESTORE FROM A WHITELIST, NEVER BY UNPACKING etc-full.tgz OVER /. The whole-/etc
#     capture is the archive of record, not an overlay: it also carries four things that
#     must not come back, and each one breaks the new host in a different way —
#       * etc/fstab          `/dev/pve/root` + `UUID=D433-4F09 /boot/efi` — the reinstalled
#                            EFI partition has a NEW UUID, so the old fstab makes the box
#                            unbootable at the next reboot, i.e. right here;
#       * etc/kernel/proxmox-boot-pin (`6.5.13-5-pve`) — restores the exact pin whose
#                            removal is the point of the rebuild (ADR-0038 D1/D6);
#       * etc/apt/sources.list{,.d/*} — bookworm, on a trixie (Debian 13.5) install;
#       * etc/lvm/{backup,archive}/pve* — metadata for a VG layout that no longer exists.
#     It also carries /etc/pve as seen through pmxcfs, which a plain extraction would write
#     straight back into the fuse mount, re-introducing the qemu-server configs 9b removed.
cat > /root/restore-whitelist.txt <<'EOF'
etc/network/interfaces
etc/network/interfaces.d/vmbr0.ipv6
etc/hostname
etc/hosts
etc/default/grub
etc/modules
etc/modprobe.d/blacklist.conf
etc/modprobe.d/pve-blacklist.conf
etc/sysctl.d/99-vm-swappiness.conf
etc/systemd/system/mnt-pve-truenas.mount.d/override.conf
etc/vzdump.conf
etc/ssh/sshd_config
etc/ssh/ssh_host_rsa_key
etc/ssh/ssh_host_rsa_key.pub
etc/ssh/ssh_host_ed25519_key
etc/ssh/ssh_host_ed25519_key.pub
etc/ssh/ssh_host_ecdsa_key
etc/ssh/ssh_host_ecdsa_key.pub
EOF
cd /root/pve9-bak-v2 && rm -rf x && mkdir x && tar xzf etc-full.tgz -C x
(cd x && tar czf /root/host-restore-whitelist.tgz -T /root/restore-whitelist.txt)   # 8.4 KB, verified
cd / && tar xzf /root/host-restore-whitelist.tgz      # only the 18 paths above
tar xzf /root/pve9-bak-v2/root-ssh.tgz -C /          # /root/.ssh (authorized_keys is a symlink → /etc/pve/priv)
tar xzf /root/pve9-bak-v2/local-bin.tgz -C /         # dosthold.sh only
echo 'blacklist mpt3sas' > /etc/modprobe.d/blacklist-mpt3sas.conf   # ADR-0038 D6
# ADR-0038 D6's deletions, which a whitelist restore leaves alone but a reviewer should verify:
grep -q . /etc/kernel/proxmox-boot-pin 2>/dev/null && echo 'STILL PINNED — delete it'
grep -nE 'kvmgt|vfio_virqfd|tsunami' /etc/modules /etc/sysctl.conf   # expect: no hits
reboot
```

**The whitelist is a prepared artefact, not something to compose under pressure.** It was built from
the capture on 2026-11-21 and verified to hold exactly those 18 paths
(`host-restore-whitelist.tgz`, 8 575 B) — the window copies it out of `pve9-bak-v2.tar.gz.age`'s
`etc-full.tgz` with the loop above, or uses the ready-made file from the same three places.

   After the reboot: `pvecm updatecerts`, `pvenode acme cert order` (the `dns_cf` account came back
   with config.db, so this re-issues rather than re-registers), then re-check `pveversion`,
   `qm list`, `pvesm status`, `pvesh get /cluster/mapping/pci` (the `iommugroup=13` hint in the
   mapping was measured on the 8.3 kernel — if the 7.0 kernel renumbers it, fix the mapping before
   cold-plugging cp-1) and the three tokens in Datacenter → Permissions.

   One open question this step makes visible rather than answering: the restored `storage.cfg` still
   gives `local` the `images,rootdir` content types, which is how the freeze's layout was reachable
   at all. Trimming it to `iso,vztmpl,backup,snippets` is the point of the rebuild and is a
   one-line edit — decide it in the window, on the restored file.
10. **iSCSI aftermath**: TrueNAS was restarted, so every kubelet mount on `truenas-iscsi-retain` is
    read-only until its pods restart — the trap recorded above this section. Sweep the iSCSI-backed
    workloads (`vmsingle`, `vlsingle`, `pg-cluster`, the app pods on that class), then
    `mise run va-audit && mise run pv-audit && mise run ns-audit`.
11. Re-enable the backup job (`enabled=1`, currently 0) with `keep-daily=7, keep-weekly=4`. On
    lvmthin the snapshot mode is real block-level now, but **not for VM 100**: a backup whose target is
    served by the guest it is archiving is the one case that must stay `--mode stop`.
12. Re-point `terraform/` in the same window — already merged as #320 (`4d60049`) before the window,
    so the step is a `git pull`: `proxmox_storage` `local` → `local-lvm`, `efi_disk` + `disk`
    `qcow2` → `raw`, `iothread = true` deleted, and the new `proxmox_iso_storage` variable keeping the
    Talos ISO download and `cdrom.file_id` on `local`. Then `terraform plan` and confirm **0 to
    destroy** — and read the plan rather than assuming either extreme.

    Measured against the live 8.3.2 host on 2026-11-21 with provider `bpg/proxmox` 0.123.1, the plan is
    `0 to add, 6 to change, 0 to destroy`, and the block-layer diff is **in place**, no replacement:

    ```
    ~ disk {      datastore_id = "local" -> "local-lvm"
                  file_format  = "qcow2" -> "raw"
                  iothread     = true  -> false }
    ~ efi_disk {  datastore_id = "local" -> "local-lvm"
                  file_format  = "qcow2" -> "raw" }
    ```

    That is D7's promise arriving as an attribute update on three existing VMs — no `qm create`, no
    disk wipe, no VMID collision. What it means for the window is narrower than it looks: on the
    8.3.2 host this plan cannot be applied (there is no `local-lvm` to move to), and on the rebuilt
    host the three disks are **already** on `local-lvm` by way of `qmrestore`, so the same attributes
    come back as no-op or move-only. Either way the evidence to record is that one plan line:
    `0 to destroy`.

    There is no `tf-plan` task, and a bare `terraform -chdir=terraform plan` stops with `No value
    for required variable — ghcr_token`: ADR-0029's node credential exists only in
    `terraform/registry-credentials.sops.yaml` and `tf-apply` decrypts it into its own process. Export
    the pair first (`export SOPS_AGE_KEY_FILE=~/.config/sops/age/keys.txt` — with it unset, `sops`
    looks in `~/Library/Application Support/sops/age/keys.txt` and fails; the chezmoi key is at the
    former) and then

    ```bash
    cd terraform && export TF_VAR_ghcr_username=$(sops -d --extract '["GHCR_USERNAME"]' registry-credentials.sops.yaml) \
      TF_VAR_ghcr_token=$(sops -d --extract '["GHCR_TOKEN"]' registry-credentials.sops.yaml)
    terraform plan -lock=false
    ```

    `tf-apply` is **not** this window's step. It converges VM memory/CPU and the block layer too —
    fine — but it also re-applies the Talos machine config and re-downloads the ISO; the rebuild's
    acceptance is "the seven guests came back as themselves", so the plan review is the stop, and the
    apply belongs to the next ordinary change.

### Acceptance

**Executed 2026-11-21, all green** (per-item results on #319). Kept as the checklist it was, because
the next rebuild needs the same list, not this one's output.

- `pveversion -v` 9.2.x, `uname -r` 7.0.x-pve, `/etc/kernel/proxmox-boot-pin` absent (it is in the
  captured `/etc`; do not extract it back — the whole point of the reinstall is that it is gone)
- `lvs -a` shows the thin pool; `pvesm status` shows `local-lvm` active and `truenas` active
- seven guests at their original VMIDs/MACs/SMBIOS UUIDs/VMGENIDs, all disks on `local-lvm`
  (`qm config <vmid> | grep -E '^(scsi|virtio)[0-9]'` reads `local-lvm:vm-…`, not `local:<vmid>/…qcow2`)
- `pvesh get /cluster/mapping/pci` still resolves `telsa-p4`, and the P4 is in the group the mapping
  names — the 8.3 measurement was `iommugroup=13` with `pcie_acs_override` in the cmdline
- three Nodes `Ready`; `nvidia.com/gpu` allocatable 4 on cp-1; the P4 answers in the guest **and**
  is present on the host bus (the second "fallen off the bus" variant, [docs/gpu.md](gpu.md))
- `flux get kustomizations -A` all Ready, the 44 TrueNAS PVs bound, the three audits clean
- host `MemAvailable` ≥ 4 GiB after 24 h (the ledger, above), with swap quiescent
- the three API tokens still work: `curl -k -H "Authorization: PVEAPIToken=…" \
  https://192.168.9.90:8006/api2/json/version` — a restored `priv/token.cfg` with a regenerated
  `authkey.key` fails here and only here, which is why this is an acceptance item and not a step

## The freeze shape (evidence, 2026-11-03 — #175)

`home-cp-1` (VM 111) went silent at 15:51:46Z (last node heartbeat; `Ready` flipped at 15:52:52Z)
and stayed dead for **9 h 08 m** until a forced stop/start. From the cluster: `NotReady`,
`Kubelet stopped posting node status`, node Lease never renewed, `:6443`/`:10250`/`:2379`/`:50000`
all unresponsive, 22 pods `Terminating`/`Unknown` (the normal NotReady-eviction shape — a kubelet
that cannot ack deletions, not extra damage), etcd at 2/3 — quorum intact, **zero fault tolerance**.

From the hypervisor (PVE API) — the part the cluster cannot see:

| signal | before | during the 9 h |
| --- | --- | --- |
| vCPU (`cpu`) | 0.18–0.26 | **1.024 constant** (≈ one core, pinned) |
| `scsi0` read | 0.1 MB/s | **300.0 MB/s constant** — exactly the `mbps_rd=300` cap |
| `scsi0` write | 0.3 MB/s | **0** |
| net in / out | normal | **0 / 0** |
| `scsi0` cumulative read | 44 GB (cp-0 comparison) | **9.89 TB** — 29.5 M reads, avg 335 KB, 142 ms latency |

9.89 TB over a ~50 GiB image set is ~198 full passes — churn, not one stuck request: the host
swapped guest pages out under memory pressure and the guest read them back, endlessly, at exactly
the rate the throttle allowed. Host side, the same story: `pswpin`/`pswpout` 19.4 M/21.1 M pages
since boot (≈ 75 GB in / 82 GB out over 17 days), steady `si=3 so=4 wa=1%`, bursts of
`wa=66–76% id=1%` with `so` at 1300 pages/s — all against one NVMe (ZHITAI TiPlus7100 512G, `local`
57 % full, 247 lifetime unsafe shutdowns, 0 media errors).

Ruled out by the guest's own metrics (VictoriaMetrics, last scrape 15:52Z): OOM (`oom_kill` = 0,
guest `MemAvailable` 3.7 GiB steady), PSI ≤ 0.19 on all resources, `/var` 11.6 GiB free, disk
0.1–6 MB/s normal to the last sample, GPU idle (41 °C / 7.5 W). The values are flat and normal,
then the series simply stop — an **instant hard hang**, not gradual exhaustion. Also ruled out,
host side: backup jobs (`jobs.cfg` disabled), vzdump (idle since July), NVMe media errors, the
TrueNAS data disks (PCIe passthrough, not on the NVMe).

That is the shape to remember: **read pinned at the cap, write 0, network 0, vCPU ~1 core, QEMU
running** — a guest executing nothing but swap-in. If those five line up, stop reading Kubernetes;
nothing inside the guest is coming back on its own.

## Recovery runbook

Needs a root shell on the PVE host (`ssh root@pve.example.com`), exactly like the GPU runbook —
and check `qm status 11x` and `pvesh get /nodes/pve/tasks --limit 10` first in case someone is
already operating the VM.

1. **Recognize** (cluster + PVE): node `NotReady` with all node endpoints dead, VM still `running`
   with uptime identical to its peers, vCPU ≈ 1 core, read pinned at the `mbps_rd` value, network
   0. Guest freeze — proceed to the hypervisor; do not debug Kubernetes.
2. **Capture what you can** — optional, and only if you want the cause: the guest keeps no
   previous-boot log (see [docs/gpu.md](gpu.md) gotchas), so after a reset the evidence is gone.
   The QEMU monitor is reachable while the guest is not: `qm monitor 11x`, then `info status`
   (says `running` while the guest is dead — the tell) and `info registers` (vCPU state).
   The still-missing piece is a serial console log sink on the host (`-serial file:…` per VM) so a
   panic or hung-task trace survives the reset — not yet wired; that, plus freeze alerting, is
   #276's ground.
3. **Reset**: `qm stop 111` then `qm start 111`. Force stop is correct — ACPI needs userspace, and
   userspace is what died. Measured 2026-11-03: VM running at 00:59:36Z, node `Ready` at 01:00:21Z
   (**~40 s**); the same procedure was drilled twice on 2026-11-17 and held.
4. **Post-rejoin cleanup**: the kubelet clears its own `Terminating`/`Unknown` pods as it rejoins
   (all 22 did). What it cannot clear is what was pinned to the dead node — run
   `mise run va-audit` (VolumeAttachments left pointing at it) and `mise run pv-audit`
   (volumes that outlived claims). Both drills came back clean after this sequence.
5. **The Talos-side trap**: if a node service misbehaves after rejoin, **do not**
   `talosctl restart kubelet` — it leaves the service wedged in `Failed`
   (`cannot delete running task kubelet: failed precondition`), measured during the 2026-11-17
   drills and recorded in ADR-0033. `talosctl reboot` is the healing move — and a graceful guest
   reboot is safe for cp-1's GPU (only a *hard* reset drops the P4 off the bus, [docs/gpu.md](gpu.md)).
   A reboot costs ~40 s; a wedged kubelet costs another freeze-shaped incident.

### Trap: anything on `truenas-iscsi-retain` after a TrueNAS restart

Measured 2026-11-17, executing #275's window (the TrueNAS VM was restarted for its 18 → 16 GiB trim).
Stopping TrueNAS drops every iSCSI session; when it comes back the **existing** kubelet mounts on
that storage were left **read-only**, and the pods never recovered on their own:

- `vmsingle` / `vlsingle` panicked with `FATAL: cannot create lock file … read-only file system`
  (a CrashLoopBackOff, not a hang — easy to mistake for a broken volume);
- the CNPG primary and two app pods went the same way;
- `mise run va-audit` came back **clean**: the VolumeAttachments were healthy, so nothing pointed
  at the real cause.

Fix: delete the affected pods (`kubectl -n <ns> delete pod <p>` / `-l <selector>`) so the mounts are
established fresh — they came back inside a minute. `truenas-nfs-retain` volumes were not affected.
So a window that restarts TrueNAS also needs a pod sweep of every iSCSI-backed workload; expect
`vmsingle`/`vlsingle`/`pg-cluster` in the casualty list.

### Trap: writing to the NFS export can wedge the guest that serves it (2026-11-21)

The mirror image of the trap above, and the one that matters for **step 2 of the rebuild**, because
step 2 is six `vzdump`s writing to `/mnt/pve/truenas` back-to-back.

Measured 2026-11-21 while copying a 6.2 GB archive to the export. Timeline: the copy went into `D`,
`dmesg` started repeating `nfs: server truenas.example.com not responding, still trying`, and
`ping 192.168.9.163` went to 100 % loss — TrueNAS itself was unreachable. Its console, captured with
`qm monitor 100` → `screendump`, showed:

```
virtio_net virtio1 enp6s18: NETDEV WATCHDOG: CPU: 0: transmit queue 0 timed out 693248 ms
virtio_net virtio1 enp6s18: TX timeout on queue: 0, sq: output.0, vq: 0x1, name: output.0
```

The deadlock, in four steps:

1. host `MemAvailable` was **4.8 GiB of 62 GiB** — this host's steady state, not a spike (the ledger
   is the same number ADR-0038 opens with);
2. the write filled page cache with **dirty NFS pages**, and reclaim had nothing else to take;
3. dropping a dirty NFS folio requires `nfs_commit_inode`, i.e. a round trip to the *guest* that is
   not answering;
4. so the `vhost-*` thread sat in `wait_on_commit` holding a folio of VM 100's own guest RAM, and VM
   100 could not make progress on the very network stack it needed to answer the commit.

`ps -eo stat,wchan,comm` shows it plainly: `kvm`(100), the `install`, a `df` and an `ls` all in `D`,
`wchan` = `wait_on_commit` / `rpc_wait_bit_killable`. Nothing in the cluster sees this — the nodes
stay `Ready`, the watchdog stays green; it is a host-side shape, and it presents as *TrueNAS is down*.

**Recovery, measured:** `umount -f -l /mnt/pve/truenas` released the deadlock in seconds (all `D`
processes drained, `ping` UP, NFS reads fine). Nothing was lost — the authoritative copy was on
`local`, which is exactly why step 2's `vzdump 100 --storage local` ordering is load-bearing. The
partial file on the export was **corrupt** (`sha256` mismatch, `zstd -t` → `Data corruption
detected`) and had to be deleted: an interrupted NFS write leaves a file that looks like a backup.

**What step 2 must therefore do** (in addition to ADR-0038 D3's `--prune-backups keep-all=1`):

- **serialise**, do not run six guests at once: `--bwlimit` bounded and one `vzdump` per invocation —
   the archive size is what fills page cache, and six in parallel is six times the dirty set;
- **watch `MemAvailable`, not the archive**, while it runs: `watch -n5 'grep -E "MemAvailable" /proc/meminfo'`
  and `grep -E "^(Dirty|Writeback):" /proc/meminfo`; if `Dirty` climbs past ~1 GiB with
  `MemAvailable` under ~2 GiB, the next NFS write is the one that hurts;
- **`sync` between guests**, and `echo 3 > /proc/sys/vm/drop_caches` after each one (it is a clean
  cache — the archives are already on the server by then);
- if it wedges anyway, the escape is `umount -f -l /mnt/pve/truenas`, **not** `qm stop 100`: stopping
  the guest leaves the host's NFS pages dirtier for longer. Re-`mount` the export afterwards and
  delete any partial archive before retrying.

The iSCSI aftermath below applies too — a TrueNAS that went unreachable enough to drop `iscsid`
sessions comes back with the kubelet mounts read-only, so any incident here ends with the same pod
sweep.

### Trap: a reinstall inherits DHCP's DNS, and that can stall the kubelet forever (2026-11-21)

Found the hard way, executing this very runbook. After the 9.2 install and the etcd recovery, cp-0
came up with `etcd HEALTH OK`, `cri HEALTH OK`, `machined OK` — and `kubelet STATE Preparing /
HEALTH ?` for seventeen minutes, then again after a reboot and a config re-apply. The API server
therefore never started, and the VIP `192.168.9.20` was never ARPed.

The service's own event log names the blocker precisely: **`[Waiting]: Waiting for time sync`**.

Cause, from `dmesg` on the node:

```log
[time.SyncController] failed looking up server, ignored
  {"server": "ntp.aliyun.com", "error": "lookup ntp.aliyun.com on 127.0.0.53:53: server misbehaving"}
[dns-resolve-cache] error serving dns request
  {"error": "dial udp 8.8.8.8:53: connect: network is unreachable"}
```

The node's resolvers were `["1.1.1.1", "8.8.8.8"]` — **handed out by DHCP**. This LAN cannot reach
public DNS, so `ntp.aliyun.com` never resolved, so the clock never "first synced", so kubelet's
`time sync` condition never turned true, so kubelet never started. `kubectl` showed the three nodes
only because the *old* etcd data was still being served before the reset.

It had worked for two years because the router used to hand out `192.168.9.1`. **The lease is not an
invariant of this cluster**, so the resolver cannot be either.

The fix is in the repo, not in the node: `terraform/variables.tf` had carried
`dns_servers = ["192.168.9.1"]` since the beginning, but `control-plane.yaml.tpl` never rendered it —
the variable was declared and unused. The template now emits a `ResolverConfig` document from it
(one address: the LAN router, which is also the gateway and the NTP ingress, deliberately not a
public resolver), and `cp_configs` passes the variable through.

**Two things this trap teaches, for the next window:**

- **check `talosctl get resolvers` before bootstrapping a rebuilt node.** A one-line command turns a
  17-minute "why is kubelet stuck" into a five-second diagnosis;
- **a config change does not re-evaluate kubelet's dependency conditions.** `ResolverStatus` flipped
  to `["192.168.9.1"]` the moment the apply landed, and kubelet stayed in `Waiting for time sync` with
  the old timestamp. The fix was `talosctl reboot` — and it is `reboot`, not `restart kubelet`, for the
  reason ADR-0033 records (a restarted kubelet wedges in `Failed`).

The wider shape: on this host almost every "the node is up but nothing works" symptom traces back to
a network fact the node inherited rather than declared. `192.168.9.80/.81/.82` were moved into the
machine config for exactly this reason (ADR-0032 D2); the resolver has now joined them.

### Trap: an etcd recovery needs the OTHER members stopped first, or they refill it (2026-11-21)

The single-node `bootstrap --recover-from` path is documented and works, but only if no *other* etcd
member is alive to answer. Measured here: cp-0's EPHEMERAL was wiped and `etcd` correctly started
empty — its own log proves it (`kvstore restored {"current-rev":1}`) — and the next line in the same
log is `restored snapshot [index: 9851279, term: 34]`. It had pulled the old data straight back from
cp-1/cp-2, which had come up on their own because `onboot: 1` made PVE start them with the host.

So the sequence is:

```bash
qm set 110 111 112 --onboot 0          # ★ first: stop them rejoining on their own
qm stop 111; qm stop 112
talosctl -n 192.168.9.10,192.168.9.11,192.168.9.12 reset \
  --graceful=false --reboot --system-labels-to-wipe=EPHEMERAL
talosctl -n 192.168.9.10 service etcd         # STATE must be `Preparing` — not Running
# then the recover-from, then apply-config the others back in
```

**`--system-labels-to-wipe=EPHEMERAL` is the flag that empties etcd** (`/var/lib/etcd` lives on it).
`--wipe-mode all` alone re-images the system disk and leaves EPHEMERAL in place — the first attempt
here did exactly that and etcd came back with the same 138 MB.

### Trap: resetting a control-plane VM mid-write truncates the iSCSI volumes of its stateful pods (2026-11-21)

This one is self-inflicted, and it is recorded because it will happen to the next operator the same
way: the etcd recovery required `talosctl reset --system-labels-to-wipe=EPHEMERAL` on cp-1 and cp-2,
and those nodes were also running `pg-cluster-1`/`pg-cluster-2` — CNPG instances whose data lives on
`truenas-iscsi-retain`. Resetting a node is a hard kill from the guest's point of view, and
PostgreSQL was mid-write.

Symptom, four layers down from where it looks:

```
authelia: error pinging database: server error:
  FATAL: could not read file "base/16835/pg_filenode.map": read 0 of 524 (SQLSTATE XX001)
```

`read 0 of 524` is the whole diagnosis: a file that should be 524 bytes is **0 bytes on disk**. Every
app that owned an affected database went `CrashLoopBackOff`, and `pg-cluster` reported
`Instance Status Extraction Error: HTTP communication issue` — a status-collection failure, not a
storage failure, which is why the first hour looks like a network problem.

What was actually damaged, on **cp-1's** volume (`pg-cluster-2`, the primary):

| `base/<oid>` | database | primary | replica (cp-0) |
|---|---|---|---|
| 4 | template0 | **0** | 524 |
| 5 | postgres | **0** | 524 |
| 16833 | outline | **0** | 524 |
| 16834 | vaultwarden | **0** | 524 |
| 16835 | authelia | **0** | 524 |
| 214064 | qui | **0** | 524 |
| 438260 | oh-my-mdc | **0** | 524 |
| 467684 | homarr | **0** | 524 |
| 516988 | bifrost | **0** | 524 |

`app`, `immich`, `moviepilot`, `openlist`, `grafana`, `jellyfin`, `lldap`, `ops`, `template1` were
fine — the damage is per-database-directory, which is why half the cluster kept working and half did
not.

**The repair, which is worth knowing before the next window:** the replica's copy of each map is
byte-identical to the primary's (verified on `base/16385`), because it is a physical WAL copy. So:

```bash
# on the replica's node, extract the maps that are 0 on the primary
for d in 4 5 16833 16834 16835 214064 438260 467684 516988; do
  talosctl -n <replica-node> read \
    /var/lib/kubelet/pods/<pod-uid>/volumes/kubernetes.io~csi/<pvc>/mount/pgdata/base/$d/pg_filenode.map \
    > m$d.bin
done
# write them back inside the primary's postgres container (it cannot start, so nothing races)
kubectl -n database exec -i pg-cluster-2 -c postgres -- sh -s < fixjob.sh
```

`talosctl` has no upload (`cp` is node→client only), so the write happens through `kubectl exec` into
the container that already mounts the volume. Then delete the affected app pods so they re-connect;
`pg-cluster` returns to `2/2 READY, Cluster in healthy state` on its own.

**What the next operator should do instead of repairing afterwards** — reset is not the only tool:

- **suspend the stateful workloads first.** `kubectl -n database annotate cluster pg-cluster
  cnpg.io/hibernation=on` (or scale the CNPG cluster down) before touching a node that runs an
  instance, and un-hibernate after;
- **or reset one node at a time and verify the replica is caught up** between them (`pg_stat_replication`
  lag 0) — a primary and its replica must never be reset in the same pass;
- **or accept it and keep the recipe above**, because the replica is a complete physical copy and the
  repair is 9 `exec` writes, not a restore.

Either way, the rule generalizes past PostgreSQL: **a hard reset of a control-plane VM is a hard reset
of every iSCSI volume mounted on it.** The reset's own `--system-labels-to-wipe=EPHEMERAL` bounds what
Talos wipes; it says nothing about what the guests were writing.

## Operator checklist (backfill — PVE host, not in git)

Target state this document assumes; executed on the host, recorded here when done. Items 1–3 are
#275's maintenance window — kept here because the doc is where the next operator will look. The
**rebuild's** own steps are the runbook above (ADR-0038, #319), not this list; when that window lands,
its ledger row and soak numbers land here.

- [x] **`vm.swappiness=1` persisted** — `/etc/sysctl.d/99-vm-swappiness.conf` with
      `vm.swappiness = 1`; verify `sysctl -n vm.swappiness` → `1`. Rationale: the kernel default
      (60) treats swap as a normal memory tier; on a host whose swap shares the only NVMe with
      every VM image, any steady-state swap-out converts guest memory into future disk reads on
      the same queue as VM I/O — the 75/82 GB of measured churn that set up the #175 burst.
      `swappiness=1` reserves swap for near-OOM conditions only. It does **not** fix zero
      headroom — that is the ledger's job; it stops the background churn.
      **Done 2026-11-17:** file written, `sysctl -n vm.swappiness` → `1`.
- [x] **#275 window executed** — terraform apply (block layer + 12/12/12); `qm config 110|111|112`
      shows `iothread=1, cache=none, discard=on, ssd=1, mbps_rd=500`; three nodes `Ready`.
      **Done 2026-11-17:** plan `0 to add, 3 to change, 0 to destroy`, applied with
      `TF_CLI_ARGS_apply=-parallelism=1` so the three VMs restarted one at a time (etcd quorum
      never below 2/3); disk line verified on all three; nodes `Ready` ~40 s after each start.
      Host `MemAvailable` 5.30 → **9.2 GiB**; `pswpout` 21 187 794 pages before, 21 212 864 after
      the window's churn, unchanged since (the 24 h delta still to be read).
- [ ] **#275 rollback** (only if the freeze shape recurs and the block layer is the suspect):
      revert the terraform values — `vm_memory` back to 15360/15360/8192, `vm_disk_read_mbps`
      back to 300, disk block back to `iothread=0, cache="writethrough", discard="ignore",
      ssd=0` (cleanest: `git revert` of #275's terraform commit) — then `mise run tf-apply`.
      The provider does one stop/start per VM; no disk is wiped; the PVE-side TrueNAS trim is
      not part of the rollback.
- [x] **TrueNAS 18 → 16 GiB** (VM 100, PVE-side — the ledger row git cannot hold).
      **Done 2026-11-17:** `PUT /config memory=16384`, then a graceful shutdown (30 s) and start;
      module reads 16384. No balloon device, so the new size needs that restart. The restart's
      iSCSI fallout is the trap recorded above the checklist.
- [ ] **Soak observed** — host `MemAvailable` ≥ 4 GiB steady with swap quiescent; `pswpout`
      24 h delta recorded and far below the pre-fix baseline. (Window day: 9.2–9.6 GiB available,
      `swap-out 0 B/s` on successive watchdog runs — the 24 h `pswpout` delta is the open part.)
- [ ] **Swap resolved off the VM-data NVMe** — conclusion: **off**. The host has exactly one
      local device (the NVMe; TrueNAS's disks are passthrough, invisible to the host), so "move it
      elsewhere" has no elsewhere, and a shrunk swap on the same NVMe is the same burst path only
      slower. With the ledger honored, swap should never be needed; if it ever is, the OOM killer
      hard-resetting a QEMU process is the same recovery as this runbook's `qm stop`/`start`, in
      the same ~40 s class. Execute after the soak: `swapoff -a` (needs the freed headroom to read
      back current swap — hence the ordering), comment out the `/etc/fstab` swap entry, verify
      `/proc/swaps` empty.

## Measuring the soak (no new infrastructure needed)

The 24 h question (#275's acceptance) used to look like it needed a host-side collector,
because the kernel's cumulative `pswpin`/`pswpout` page counters have **no API path**: the
PVE node RRD serves `swapused`/`swaptotal` levels and no swapin/swapout columns (checked
live 2026-11-17). Two existing surfaces answer it instead — swap-out *bytes per second*
is what a soak is actually about, and pages-per-second is a unit, not a new fact:

```bash
# 24 h of swap-used levels straight from the hypervisor (70 samples, done now)
mise run pve-api '/nodes/pve/rrddata?timeframe=day' \
  '.data | {points: length, first: .[0].swapused, last: .[-1].swapused, max: (map(.swapused // 0) | max)}'
```

The RRD is the only source now. Until 2026-11-30 a CronJob sampled it every 3 minutes and
pushed `pve_host_swapout_bytes_per_second` (the `swapused` delta of the last complete minute)
into VMSingle, so the rate was a `vmq` away; that component was retired — ADR-0049 — and the
series stopped with it. Derive the rate from the samples above (bytes between consecutive
`swapused` points ÷ 60) and record it on the ticket when the soak lands.

## Pointers

- The host itself: `ssh root@pve.example.com`. There is **no `pve` short name** — the PVE API
  calls the node `pve`, so `ssh root@pve` fails with `Could not resolve hostname` and the
  natural next guess is that SSH is closed. It is not; it is the name.
- Declarations: `terraform/main.tf` (`disk { … }`, `memory { … }`), `terraform/variables.tf`
  (`vm_memory`, `vm_disk_read_mbps`).
- Why the control planes are symmetric at 12 GiB: ADR-0032 (egress follows the pod). The
  `restart kubelet` trap: ADR-0033. The other cp-1 failure mode: [docs/gpu.md](gpu.md).
- Detection and alerting for the next freeze (node NotReady, host-side watchdog): #276.
- Diagnosis, evidence and the ruled-out list in full: issue #175.
