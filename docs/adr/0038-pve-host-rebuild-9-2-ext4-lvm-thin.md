# PVE host rebuilt on 9.2: ext4 root + LVM-thin data, seven guests restored from vzdump

Status: Accepted (2026-11-20). Issue #319. Records the decision and the arithmetic; the maintenance window itself
is **not yet executed** — the operator runbook and its acceptance list live in
[`docs/hypervisor.md`](../hypervisor.md) § *Rebuild to 9.2 on ext4 + LVM-thin*.

## The problem

The PVE host (`pve.example.com`, Supermicro X11SSH-F, one 476.9 GiB NVMe) accumulated configuration it
no longer needs, and one of the leftovers is load-bearing in the wrong direction. Measured on
2026-11-20 (`pveversion` 8.3.2, running kernel **6.5.13-5-pve**):

| leftover | what it does today | why it is wrong |
|---|---|---|
| `/etc/kernel/proxmox-boot-pin` = `6.5.13-5-pve` | pins the running kernel to the 8.1-era one, with 6.8.12 installed and unused | the host never boots the kernel its packages ship |
| NVIDIA vGPU stack: DKMS `535.161.05`, `/opt/vgpu_unlock-rs`, `LD_PRELOAD` drop-ins on `nvidia-vgpud`/`nvidia-vgpu-mgr` | builds a kernel module per new kernel (and will not build against 7.0) | the Tesla P4 is now passed through **exclusively** ([docs/gpu.md](../gpu.md)); nothing uses vGPU |
| `/etc/modules`: `kvmgt`, `vfio_virqfd` | nothing (CC150 has no iGPU; `CONFIG_VFIO_VIRQFD=y` is built in, and `modinfo vfio_virqfd` reports MISSING) | two of five loaded modules are noise or a silent no-op |
| `/etc/sysctl.d/99-sysctl.conf`: `net.ipv4.tcp_congestion_control=tsunami` | nothing — `sysctl` reads back `cubic` and no such module exists anywhere | a knob that reads as tuned and is not |
| `/var/lib/vz/images` (dir-backed qcow2 `local`) | holds all seven guests' disks | the storage model is the one that made the 2026-11-03 **Guest Freeze** (#175) reachable at all |
| `ceph-reef` apt line, `/opt/bbr`, `/opt/MegaRAID`, `gdu` | nothing | no Ceph, no MegaRAID, no BBR install |

An in-place `pve8to9` would carry every one of those across, and the freeze-relevant part of the
migration — moving 243 GiB of qcow2 off a fully-allocated ext4 file inside the VG — cannot be done
in place anyway: `qm move-disk` to a thin pool needs free VG space that the current layout does not
have (root 467.94 GiB of a 475.94 GiB VG, `VFree 0`). That is what makes this a **rebuild** rather
than an upgrade, and it is the reason to do it once, cleanly, instead of twice.

## Decision

### D1 — Fresh 9.2 install, ext4 root + LVM-thin data; no `pve8to9`

Wipe and install `proxmox-ve_9.2-1` (Debian 13.5, kernel 7.0, QEMU 11.0). Filesystem: **ext4** (which
means LVM + GRUB). Not ZFS: one disk has no redundancy to offer, and the ARC would compete with the
58 GiB of committed guest memory that [`docs/hypervisor.md`](../hypervisor.md) protects as the host
capacity invariant. Not LVM-thick: it has no snapshots without PVE 9's volume-chain feature, and its
extents are drawn eagerly, which is the current problem.

Result: `local` (dir: iso, vztmpl, snippets, backup) + `local-lvm` (`lvmthin`, thinpool `data`:
images, rootdir). The NFS `truenas` storage stays the backup target.

### D2 — LVM arithmetic: `hdsize=476, maxroot=32, swapsize=8, minfree=8`

`datasize = hdsize − maxroot − swapsize − minfree` (the installer creates a thin pool only above 4 GiB).

| option | maxroot | swap | minfree | thin pool | free after 243 GiB of guests |
|---|---|---|---|---|---|
| **chosen** | 32 GiB | 8 GiB | 8 GiB | **≈428 GiB** | **≈170 GiB (40%)** |
| minimal swap | 32 GiB | 4 GiB | 8 GiB | ≈432 GiB | ≈185 GiB |
| installer default | 96 GiB | 8 GiB | 16 GiB | ≈356 GiB | ≈110 GiB (31%) |

The root volume holds only ISO/template/dump transit — today's `/var/lib/vz` is 1.6 GiB with every
guest on the dir storage — so 32 GiB is generous and the installer's 96 GiB default is 64 GiB spent
on nothing. Swap stays at **8 GiB** rather than shrinking: the choice is deliberate while the rebuilt
host's soak is unmeasured, and `vm.swappiness=1` (sysctl, carried over) is what keeps it from being
used as a memory tier. Free pool space *is* the snapshot budget on lvmthin, which is why the number
matters: 170 GiB covers rollbacks of six ~50 GiB control planes several times over.

Two follow-ups belong to the window, not to the decision: `activation/thin_pool_autoextend_threshold
= 80` + `percent = 20` in `/etc/lvm/lvm.conf` with `lvm2-monitor` enabled (dmeventd is the only thing
that grows a filling pool), and one `fstrim -av` after boot.

### D3 — Back up to NFS; VM 100's own backup goes to the **`backup` pool**, not to NFS

The chicken-and-egg is real and was verified rather than assumed: the `truenas` NFS export is
`/mnt/nova/important/vmbackup`, whose extents live on the SAS disks (BIOS `02:00.0`, LSI SAS2308)
that are passed through to VM 100 — so that data is *behind* the guest whose boot disk is *on* the
NVMe being wiped. The TrueNAS `backup` pool is a separate single disk (`sdh`, 4 TiB) that is also
behind that HBA, i.e. physically independent of the NVMe, and it is therefore the one surface a wiped
host can still reach. Plan:

- six guests → `vzdump --storage truenas --mode snapshot --compress zstd` (measured historical cost
  5–7 min per guest; the 10 GbE link to TrueNAS sustains ~1.0 GB/s), **always with
  `--prune-backups keep-all=1`**: the `truenas` storage in `storage.cfg` carries
  `prune-backups keep-daily=1`, and vzdump prunes *the same VM's* older archives as soon as a new one
  completes — so the default would delete the only other copy of the guest it just archived, inside
  the window that exists because a copy was needed;
- VM 100 → `vzdump --storage local` (never into the NFS it provides), then the archive is copied on
  TrueNAS into **`/mnt/backup/pve9-bak/`, i.e. the `backup` pool root** — not into
  `backup/important/vmbackup`, which is a `readonly=on` replication target and refuses writes
  (measured 2026-11-21: `touch` → `Read-only file system`). The pool root is writable and is where the
  host's own `age` artefact sits, so step 7 finds both in one place;
- every archive `zstd -t`-verified, then **one restore drill** (the smallest guest, VMID 901,
  `qmrestore --unique` so it cannot collide with VM 101's MAC, booted with `link_down=1`, destroyed
  after) — a `vzdump` log that says "Finished" is not a test.

**A runtime risk this topology carries, measured 2026-11-21:** writing to the NFS export can wedge
the guest that serves it. With `MemAvailable` at 4.8 GiB, a 6.2 GB copy filled page cache with dirty
NFS pages, reclaim could not drop them without `nfs_commit_inode`, and the commit needed the guest
whose `virtio-net` transmit queue had just timed out — `vhost-*` parked in `wait_on_commit` holding
folio of VM 100's own RAM. The host reports `nfs: server … not responding`, TrueNAS stops answering
`ping`, and the cluster sees nothing wrong. Escape: `umount -f -l /mnt/pve/truenas`; the partial
archive left behind is corrupt (`zstd -t` fails) and must be deleted, because it looks like a backup.
Step 2 therefore serialises the six `vzdump`s, bounds `--bwlimit`, and watches `Dirty` +
`MemAvailable` rather than the archive. The full account is in
[docs/hypervisor.md](../hypervisor.md) § *Trap: writing to the NFS export can wedge the guest that
serves it*.

**The `backup` pool must not be destroyed.** It is not only a scratch target: it currently holds the
3.39 TiB replication targets `backup/important/vmbackup` (2.40 TiB used, `usedsnap` 0 — the
`backup` side never accumulated the nova side's 2.15 T of now-deleted blocks), `backup/data/smb/user-private`
(180 G, the only copy of two users' files), `backup/data/iscsi` (477 G), `backup/important/app/{config,db}`.
Freeing space means pruning the 2026-07 dumps at their **copy source** (`nova/important/vmbackup/dump`,
which is what the 2026-11-21 prune did), not dropping the pool and not editing the readonly target.

### D4 — Guests are restored as themselves: same VMID, MAC, SMBIOS UUID, VMGENID, hostpci

All seven, onto `local-lvm`, in this order: **VM 100 first** (it is the NFS provider and the TrueNAS
CSI backend — see D3), then cp-0, then cp-1 (GPU), then cp-2, then the remaining three. This is not a
cluster rebuild: etcd stays with its disks, so the 44 PVs on TrueNAS rebind by themselves and the
Flux root never sees a new cluster. Nothing in `terraform/` is applied to recreate the Nodes.

A rebuild that *would* invalidate this — `mise run tf-apply` against an empty host — is explicitly
not the plan, because new PVC UIDs would orphan every `truenas-csi` dataset (the trap ADR-0001 and
the PVC-UID coupling in ADR-0013 both describe).

### D5 — The host's own configuration is a first-class backup artefact

It lives on the NVMe and in `/etc/pve`, and **none of it is in the seven guest archives**. The
irreplaceable part is not the files but the identifiers inside them:

- `/etc/pve/priv/token.cfg` — the API token UUIDs for `root@pam!home-ops` (terraform's `tf-apply`
  and the freeze watchdog, ADR-0011 / `infrastructure/pve-freeze-watchdog/`), `homepage@pve!homepage`
  and `truenas-ups@pve!truenas-ups-token` (the UPS-shutdown identity). A rebuilt token is a *new*
  secret and every consumer must be edited in its own SOPS file — which is why restoring the UUID is
  cheaper than reissuing.
- `/etc/pve/priv/{acme,notifications.cfg,shadow.cfg,authorized_keys}` — the `dns_cf` ACME account that
  keeps `pve.example.com` renewed, the aliyun SMTP password, and the SSH keys (`/root/.ssh/authorized_keys`
  is a **symlink into `/etc/pve/priv/`**, so losing it means losing the way back in).
- `/etc/pve/{storage.cfg,user.cfg,domains.cfg,datacenter.cfg,mapping/pci.cfg,qemu-server/*.conf,`
  `vzdump.cron,jobs.cfg,nodes/pve/config}`.
- `/etc/{network/interfaces,hostname,hosts,resolv.conf}`, `/etc/default/grub`, `/etc/modules`,
  `/etc/modprobe.d/`, `/etc/sysctl.d/`, `/etc/systemd/system/mnt-pve-truenas.mount.d/`.

These are captured as one `age`-encrypted tarball **before** the window (they contain secrets; a plain
`tar` on the NFS would put three admin tokens in an unencrypted directory).

**A correction the first capture earned (#319, 2026-11-21):** `/etc/pve` is a FUSE view of
`/var/lib/pve-cluster/config.db`, and a hand-listed `tar` of its files is the wrong artefact twice
over. First, it *splits a key pair*: the list above names `priv/authkey.key` but not the top-level
`authkey.pub`, `pve-www.key`, `pve-root-ca.pem` and `nodes/pve/{pve-ssl,pveproxy-ssl}.{key,pem}`, so a
restore from that subset issues tickets from a private key whose public half is the new install's.
Second, restoring `qemu-server/*.conf` as files is actively harmful **after** the guests have been
restored from their archives: the archived configs name `local:<vmid>/vm-<vmid>-disk-N.qcow2` — the
dir storage being wiped — while `qmrestore --storage local-lvm` wrote a config that names
`local-lvm:vm-<vmid>-disk-N`. An `etc-pve/*` overlay therefore silently retargets every restored VM at
disks that no longer exist.

The artefact is consequently `sqlite3 /var/lib/pve-cluster/config.db ".backup …"` (integrity-checked),
restored into `/var/lib/pve-cluster/config.db` with `pve-cluster` stopped **before** the guests are
restored, and followed by deleting the seven stale `qemu-server/*.conf` the database brought back. What
the database does **not** hold — `/etc/network`, `/etc/default/grub`, `/etc/modules*`, `/etc/sysctl.d`,
`/etc/lvm`, `/etc/vzdump.conf`, `/etc/systemd/system/mnt-pve-truenas.mount.d`, `/root/.ssh` — is a
plain `tar` of the whole of `/etc`, not of a subset: the subset approach is what produced the missing
half-key in the first place.

### D6 — Kernel parameters: keep three, delete four things that only look like configuration

| parameter | decision | evidence |
|---|---|---|
| `intel_iommu=on` | **keep** | without it neither the P4 nor the SAS2308 can be passed through |
| `iommu=pt` | **keep** | = `iommu.passthrough=1`; identity-maps host devices, the passthrough convention |
| `pcie_acs_override=downstream,multifunction` | **keep, then re-test** | the two CPU root ports (`00:01.0`, `00:01.1`) carry **no ACSCtl capability**, so without the override the P4/SAS share a group with the bridge and PVE refuses passthrough. Verified present in the 9.2 kernel: `strings vmlinuz-7.0.0-2-pve \| grep pcie_acs_override` → 3 hits, same patch as 6.5. Drop it only if the post-install grouping shows both devices owning a group with no bridge in it |
| `net.ifnames=0 biosdevname=0` | **keep** | `/etc/network/interfaces` names `eth0 eth1 eth2`; a rename after reinstall is the same as having no network |
| `quiet` | **drop for the window** | a failed boot has to be visible; add it back when the host is stable |
| `vm.swappiness=1` (sysctl) | **carry over** | the ledger invariant, [docs/hypervisor.md](../hypervisor.md) |
| `tsunami` congestion control | **delete** | the kernel serves `cubic`; if a different CC is wanted it is `fq` + `bbr` (`tcp_bbr.ko` ships with 7.0.0-2) |
| `kvmgt`, `vfio_virqfd` in `/etc/modules` | **delete** | no iGPU; `vfio_virqfd` is built in, not a module |
| vGPU DKMS + `vgpu_unlock-rs` + `LD_PRELOAD` drop-ins | **delete** | superseded by exclusive passthrough |

One addition, not a deletion: after the SAS HBA is handed back to VM 100, the host **blacklists
`mpt3sas`**. The only SAS device on this machine belongs to that guest; leaving the driver loadable
means a host boot with VM 100 stopped can import the `backup` pool behind the guest's back — two
writers on one ZFS pool, with the guest losing. The escape hatch is stated in the runbook (a
`modprobe -r`-free boot or a temporary removal of the modprobe file), because a blacklist that
cannot be lifted is a different trap.

### D7 — Terraform must be re-pointed in the same window, or the next `tf-apply` undoes the rebuild

`terraform/variables.tf` still says `proxmox_storage = "local"`, and `terraform/main.tf` asks for
`file_format = "qcow2"` on both `disk` and `efi_disk`. lvmthin accepts `raw` only. Two consequences:

1. the next `mise run tf-apply` would migrate the three control-plane disks back to `local` and
   re-create the freeze's precondition;
2. the `iothread = true` in that `disk` block is **inert today**, and the documented reason is wrong.
   `qemu-server` honours `iothread` only on `virtio-scsi-single` or virtio-blk controllers
   (`QemuServer.pm`, `iothread is only valid with virtio disk or virtio-scsi-single controller,
   ignoring`), and `scsi_hardware = "virtio-scsi-pci"` for the Talos #11173 workaround means the
   `iothread` drive attribute is dropped. Verified on the live host: VMs 110/111/112 run
   `virtio-scsi-pci,id=scsihw0` with **no** iothread object in their QEMU command line, while 100 and
   103 have one; `journalctl` on 2026-11-17 shows the warning fired for 110, 111 and 112 in the same
   second their `qm set` ran. So the block-layer hardening that actually reached the control planes is
   `cache=none` + `discard=on` + `ssd=1` + `mbps_rd`. Moving those disks to lvmthin makes `cache=none`
   the storage's own semantics rather than a drive attribute — that half of the fix stops being
   something a `qm set` can silently drop.

Which of the two resolutions is taken (delete the declaration, or move the control planes to
virtio-blk with `interface = "virtio"` + `install_disk = "/dev/vda"` at the cost of one `talosctl`
reinstall per Node) was left open on the tracking issue; both are correct, and writing a third
"iothread" that no controller honours is not. **Resolved 2026-11-21 (#319): the declaration is
deleted.** Honouring the attribute would cost one `talosctl` reinstall per Node and move the
control planes onto a controller they use for nothing else, to recover hardening that `lvmthin`
plus `cache=none` now provides structurally.

**A coupling the first pass missed:** `proxmox_download_file.talos_iso` and the `cdrom { file_id }`
both read `var.proxmox_storage`. lvmthin's content types are `images,rootdir`, so re-pointing
`proxmox_storage` alone would have sent the Talos ISO download to a datastore that cannot hold it
and left 110–112's `ide3` unresolvable — the same "the disk is back but the installer is not"
shape as the missing `grub-efi-amd64`. The window therefore also introduces `proxmox_iso_storage`
(default `local`) for exactly those two references.

### D8 — Two host behaviours are carried over unchanged, on purpose

- **`dosthol`** (`/usr/local/bin/dosthold.sh`, `dosthol.service`, UDP :9 magic packets → `qm
  start/stop/reset`) — a presence-dependent remote power control with no declaration in this repo.
  Whether it survives the rebuild is an operator question, recorded rather than silently answered:
  restoring it means restoring a service that lets any LAN host stop every guest.
- **The TrueNAS `iothread`/`cache=none` block layer on VMs 100 and 103** — they were never the
  freeze's VMs and their settings are the ones that demonstrably worked.

## Consequences

- Downtime is one window: three Nodes down ~1.5–2 h (backup 40 min, install 20 min, VM 100 + NFS
  ~20 min, six restores ~30 min, etcd/k8s convergence ~10 min). The alternative — in-place upgrade
  then a second window for the storage move — is two windows and keeps every leftover.- Host-side risk is now *one* moving part: the SAS HBA handback. Until VM 100 answers, the NFS target
  of every other restore is unavailable, which is why VM 100's archive alone lives on the `backup`
  pool and nowhere else. A second copy pulled to an operator workstation is the fallback if the
  handback misbehaves; the runbook lists it as optional and cheap.
- `zpool upgrade` on the host is now a **destructive** command: the host runs ZFS 2.4, TrueNAS 25.10
  runs 2.3.4, and an upgraded `backup` pool would never import there again. The runbook says so at the
  only place an operator would think to run it.
- GRUB + root-on-LVM + EFI is the known 9.2 shape (`disk lvmid/... not found`), hence the explicit
  `apt install grub-efi-amd64` step rather than a hope.
- **The rebuilt host's guests inherit DHCP, including its DNS.** Measured on the rebuilt cp-0
  (2026-11-21): the router's lease carried `1.1.1.1`/`8.8.8.8`, which this LAN cannot reach, so
  `ntp.aliyun.com` never resolved, kubelet's `time sync` condition never satisfied, and the API
  server never started — a `kubelet Preparing / HEALTH ?` that reads like a broken node and is a
  broken resolver. `terraform` had carried `dns_servers = ["192.168.9.1"]` since the beginning and
  never rendered it; the template now emits a `ResolverConfig` from it. D5's "identifiers, not files"
  logic applies to the resolver for the same reason it applies to the egress addresses (ADR-0032 D2):
  a value the node inherits from the LAN is a value a rebuild can silently change.
- `/tmp` is a tmpfs in Debian 13 (50% of RAM), so `vzdump` gets `tmpdir: /var/tmp` in `/etc/vzdump.conf`
  or a backup starts by filling memory.
- The capacity ledger does **not** change (16 + 4 + 2 + 3 × 12 GiB): the rebuild trades a filesystem
  layout, not a memory commitment. The soak's open items in [docs/hypervisor.md](../hypervisor.md)
  stay open and are re-measured on the new host, with `vm.swappiness=1` as the invariant that carries.
- snapshots become a thing this host can do: `qm snapshot`/rollback and block-level `vzdump --mode
  snapshot` work on lvmthin, sharing the pool rather than duplicating. What `lvmthin` does **not**
  accept is guest RAM state (`content = images,rootdir`), so a RAM-including snapshot is not available
  — disk-only snapshots and `vzdump` archives are, and PVE 9's snapshot-as-volume-chain feature is for
  thick LVM and file storages, not thin.
- One correction to the record, recorded here instead of quietly: the block-layer section of
  [docs/hypervisor.md](../hypervisor.md) implies the control planes got `iothread=1` in #275. They did
  not (D7). `cache=none` and `discard=on` did, and those two are what the lvmthin move makes
  structural.
