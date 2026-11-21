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

| VM | role | before #275 | after #275 |
| --- | --- | ---: | ---: |
| 110/111/112 — cp-0/1/2 | Talos control planes | 15 + 15 + 8 = 38 GiB | 12 + 12 + 12 = 36 GiB |
| 100 — truenas | NAS (PCIe passthrough storage) | 18 GiB | 16 GiB (operator-side) |
| 103 — dev-arch | dev desktop | 4 GiB | 4 GiB |
| 102 — haos | home assistant | 2 GiB | 2 GiB |
| **Σ committed** | | **62 GiB of 62.6** | **58 GiB of 62.6** |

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

The ledger has to be a document rather than a Terraform constraint because half of it is not in
git: TrueNAS, dev-arch and haos are operator-configured on the PVE host. Any memory change to *any*
VM — including those — re-checks the sum. The #175 sizing (15/15/8) was itself historical: cp-2 was
small because it alone used to carry the egress-pinned media workload; ADR-0032 moved egress to
follow the pod, so the three control planes are now symmetric.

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

**Why not in place:** `qm move-disk` to a thin pool needs free VG space the current layout does not
have (root 467.94 GiB of a 475.94 GiB `pve` VG, `VFree 0`), and `pve8to9` would carry the pinned 6.5
kernel, the retired vGPU stack and the dead `tsunami`/`kvmgt` configuration across with it.

### Before the window (can run online)

1. Fix the BMC (`192.168.9.146`, currently DHCP) so the out-of-band console is reachable after the
   host's own networking is gone. This is the only way back in if the install misconfigures `vmbr0`.
2. Download `proxmox-ve_9.2-1.iso` (1.71 GB, sha256 `4e88fe41…ef2c6c`), verify, put it on a USB
   stick **and** on the BMC's virtual media. Burn nothing before the hash checks.
3. Free space on the `backup` pool by pruning the 2026-07 archives inside
   `backup/important/vmbackup` — **do not destroy the pool**: it also holds the replication targets
   `backup/data/smb/user-private` (the only copy of two users' files), `backup/data/iscsi`,
   `backup/important/app/{config,db}`. Target ≥ 100 GiB free for this window.
4. Capture the host's own configuration — none of it is in the guest archives, and part of it is
   irreplaceable identifiers, not files (ADR-0038 D5):

```bash
mkdir -p /tmp/pve9-bak && cd /tmp/pve9-bak
tar czf etc-pve.tgz /etc/pve/storage.cfg /etc/pve/user.cfg /etc/pve/domains.cfg \
  /etc/pve/notifications.cfg /etc/pve/datacenter.cfg /etc/pve/mapping /etc/pve/vzdump.cron \
  /etc/pve/jobs.cfg /etc/pve/nodes/pve /etc/pve/qemu-server /etc/pve/priv
tar czf host-etc.tgz /etc/network/interfaces /etc/network/interfaces.d /etc/hostname /etc/hosts \
  /etc/resolv.conf /etc/default/grub /etc/modules /etc/modprobe.d /etc/sysctl.d \
  /etc/systemd/system/mnt-pve-truenas.mount.d /root/.ssh /etc/kernel
smartctl -a /dev/nvme0n1 > smart-before.txt; lsblk -o NAME,SIZE,FSTYPE > lsblk-before.txt
lspci -nn > lspci-before.txt; cat /proc/cmdline > cmdline-before.txt
```

   Then encrypt it off-host — `/etc/pve/priv` contains three API-token UUIDs, the ACME `dns_cf`
   account and the SMTP password:

```bash
# on the workstation (age/sops identity from chezmoi)
ssh root@pve.example.com 'cd /tmp/pve9-bak && tar czf - .' \
  | age -r "$(grep -o 'age1[a-z0-9]*' ~/.config/sops/age/keys.txt | head -1)" -o pve9-bak-$(date +%F).tar.gz.age
```

5. Cheap cluster-side evidence (not required, minutes): `talosctl etcd snapshot ./etcd-$(date +%F).db
   -n 192.168.9.10`, and one `pg_dump -Fc` of every database as the pre-window comparison point
   (ADR-0012's rule, applied to a maintenance window rather than a migration).

### The window

```bash
# 1) Cluster down first, together — three separate shutdowns are how etcd loses quorum repeatedly
for n in 192.168.9.10 192.168.9.11 192.168.9.12; do talosctl -n $n shutdown; done
qm stop 103; qm stop 102; qm stop 101      # dev-arch, haos, openwrt-test

# 2) Six guests to the NFS target (10 GbE, ~1.0 GB/s, 5-7 min each), VM 100 to LOCAL
vzdump 101 102 103 110 111 112 --storage truenas --mode snapshot --compress zstd --bwlimit 0
vzdump 100 --storage local --mode snapshot --compress zstd --bwlimit 0

# 3) Verify every archive, then prove ONE of them restores (301 MB guest, offline)
for f in /mnt/pve/truenas/dump/vzdump-qemu-*-$(date +%Y_%m_*).vma.zst; do zstd -t "$f" || echo "BROKEN $f"; done
qmrestore /mnt/pve/truenas/dump/vzdump-qemu-101-*.vma.zst 901 --storage local
qm set 901 -net0 virtio=BC:24:11:5E:6B:EF,bridge=vmbr0,link_down=1; qm start 901
qm stop 901 && qm destroy 901
```

   Then, **on the TrueNAS shell** (not on the host), copy VM 100's archive onto the `backup` pool —
   the one surface a wiped host can still reach, because the SAS HBA is what carries both TrueNAS's
   data disks and that pool:

```bash
cp /mnt/nova/important/vmbackup/dump/vzdump-qemu-100-*.vma.zst /mnt/backup/important/vmbackup/
```

```bash
# 4) The egg must go before the chicken: VM 100 provides the NFS target everything else restores from
qm shutdown 100 --timeout 60 && qm status 100          # expect "stopped"
sync; mount | grep -c truenas                            # expect 0
pvesh get /nodes/pve/tasks --limit 5                     # no running vzdump/backup job
```

5. **Boot the 9.2 ISO from the BMC's virtual media.** Installer: disk `/dev/nvme0n1`, filesystem
   **ext4**, Advanced → LVM `hdsize=476, maxroot=32, swapsize=8, minfree=8` (thin pool ≈428 GiB, see
   ADR-0038 D2), hostname `pve`, `192.168.9.90/24`, gw/DNS `192.168.9.1`, `Asia/Shanghai`.

```bash
# 6) First boot: latest 9.2 packages, and the GRUB/EFI/root-on-LVM fix 9.2 needs
apt update && apt dist-upgrade -y
[ -d /sys/firmware/efi ] && apt install -y grub-efi-amd64
reboot; pveversion; uname -r                            # 9.2.x / 7.0.x-pve
lvs -a; pvesm status                                     # pve/root, pve/swap, thin pool pve/data
```

```bash
# 7) Hand the SAS HBA to the host TEMPORARILY and recover VM 100 from the backup pool
zpool import                                             # sees backup (last used by another system)
zpool import -f backup
zfs set mountpoint=/mnt/backup backup/important/vmbackup 2>/dev/null || true
qmrestore /mnt/backup/important/vmbackup/vzdump-qemu-100-*.vma.zst 100 --storage local-lvm
qm set 100 -delete hostpci0                               # do NOT boot it with the HBA yet
qm start 100 && echo 'confirm TrueNAS is up on 192.168.9.163'
qm shutdown 100 --timeout 60; zpool export backup          # ★ export, or host and guest both write it
qm set 100 -hostpci0 0000:02:00,pcie=1,rombar=0; qm start 100
```

   **Do not run `zpool upgrade`.** The host is ZFS 2.4, TrueNAS 25.10 is 2.3.4: a new feature flag on
   `backup` makes it unimportable there, permanently. After the handback the host must not `import -f`
   it either — the pool belongs to the guest now.

```bash
# 8) The rest, onto the thin pool. Restore the Talos ISO first: 110-112's ide3 names it
qmrestore /mnt/pve/truenas/dump/vzdump-qemu-{101,102,103,110,111,112}-*.vma.zst $vm --storage local-lvm
for vm in 100 102 103 110 111 112; do for d in $(qm config $vm | grep -oE '^(scsi|virtio)[0-9]+'); do
  qm set $vm -$d discard=on                               # the thin pool's TRIM, per drive; done; done
qm start 110; sleep 60; kubectl get nodes -w              # cp-0 Ready before the peers
qm start 111; talosctl -n 192.168.9.11 read /proc/driver/nvidia/gpus/0000:01:00.0/information
qm start 112
```

9. Restore host configuration, then re-mint nothing: `cp -a etc-pve/* /etc/pve/` with `pve-cluster`
   stopped; `/etc/network/interfaces` (+`interfaces.d/vmbr0.ipv6`), `/etc/default/grub`,
   `/etc/modules`, `/etc/modprobe.d/blacklist.conf` (plus the new `mpt3sas` blacklist, ADR-0038 D6),
   `/etc/sysctl.d/99-*.conf`, `/etc/systemd/system/mnt-pve-truenas.mount.d/`, `/etc/vzdump.conf`
   (`tmpdir: /var/tmp` — `/tmp` is a tmpfs in Debian 13), `/etc/lvm/lvm.conf` autoextend +
   `systemctl enable --now lvm2-monitor`. Then `pvecm updatecerts`, `pvenode acme cert order`,
   `reboot`, and re-check `pveversion`, `qm list`, `pvesm status`, the token list in
   Datacenter → Permissions.
10. **iSCSI aftermath**: TrueNAS was restarted, so every kubelet mount on `truenas-iscsi-retain` is
    read-only until its pods restart — the trap recorded above this section. Sweep the iSCSI-backed
    workloads (`vmsingle`, `vlsingle`, `pg-cluster`, the app pods on that class), then
    `mise run va-audit && mise run pv-audit && mise run ns-audit`.
11. Re-enable the backup job (`enabled=1`, currently 0) with `keep-daily=7, keep-weekly=4`. On
    lvmthin the snapshot mode is real block-level now, but **not for VM 100**: a backup whose target is
    served by the guest it is archiving is the one case that must stay `--mode stop`.
12. Re-point `terraform/` in the same window — `proxmox_storage`, `file_format = "raw"`, and the
    `iothread` decision (ADR-0038 D7) — then `terraform plan` and confirm **0 to destroy**.

### Acceptance

- `pveversion -v` 9.2.x, `uname -r` 7.0.x-pve, `/etc/kernel/proxmox-boot-pin` absent
- `lvs -a` shows the thin pool; `pvesm status` shows `local-lvm` active and `truenas` active
- seven guests at their original VMIDs/MACs/SMBIOS UUIDs/VMGENIDs, all disks on `local-lvm`
- three Nodes `Ready`; `nvidia.com/gpu` allocatable 4 on cp-1; the P4 answers in the guest **and**
  is present on the host bus (the second "fallen off the bus" variant, [docs/gpu.md](gpu.md))
- `flux get kustomizations -A` all Ready, the 44 TrueNAS PVs bound, the three audits clean
- host `MemAvailable` ≥ 4 GiB after 24 h (the ledger, above), with swap quiescent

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
- [ ] **Watchdog on its own READ-ONLY PVE token** — mint an API token scoped to `Sys.Audit` on
      `/` (PVE UI: Datacenter → API Tokens) for the freeze watchdog, and swap it into the Secret
      with `sops edit infrastructure/pve-freeze-watchdog/pve-api.sops.yaml`. Today the pod uses
      the SAME token as `mise run tf-apply` (chezmoi env.d) — dual-homed, so rotating one home
      but not the other desyncs the pod from terraform. A dedicated read-only token removes both
      the privilege sharing (a CronJob has no business holding an admin token) and the dual-home
      rotation rule — each home then rotates independently.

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

# the same story as a rate, from the freeze watchdog's push (history starts 2026-11-17)
mise run vmq 'max_over_time(pve_host_swapout_bytes_per_second[24h])'
```

The watchdog derives its rate from `swapused` deltas on the last complete RRD minute every
3 minutes (`infrastructure/pve-freeze-watchdog/`), so it is the same source the RRD query
reads — one sampled per minute, the other every third minute. Record both numbers on the
ticket when the soak lands.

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
