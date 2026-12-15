# ---------- cluster ----------
variable "cluster_name" {
  type    = string
  default = "home"
}

# The Cluster Domain (CONTEXT.md, ADR-0082): the zone the cluster publishes under, and the ONE
# value a fork has to replace. NO DEFAULT, deliberately — a default here would be a SECOND
# declaration of the same fact, and the whole point of ADR-0082 is that there is exactly one
# (`clusters/home/flux-system/cluster-settings.sops.yaml`, which Flux also reads).
#
# `mise run tf-apply` supplies it from that same file as `TF_VAR_cluster_domain` (ADR-0011's
# gate carries every value this root needs, the way it already carries the registry and R2
# credentials). A bare `terraform plan` in this directory therefore fails with "No value for a
# required variable" — the honest answer for a root that also has no state credentials outside
# the gate, and the failure mode ADR-0011 prefers to a stale default.
variable "cluster_domain" {
  type = string
}
variable "talos_version" {
  type = string
  # renovate: datasource=github-releases depName=siderolabs/talos
  default = "v1.14.5" # 2026-10-31: 1.13.5 → 1.14.5 (upgrade plan executed)
}
variable "k8s_version" {
  type = string
  # renovate: datasource=github-releases depName=kubernetes/kubernetes
  default = "v1.35.10" # 2026-10-31: 1.33.3 → 1.34.13 → 1.35.10 (two orchestrated steps; upgrade-k8s refuses 2-minor jumps)
}

# control-plane API VIP — Talos networkd ARPs this on ens18 (native VIP; no
# kube-vip needed). cluster_endpoint (https://<vip>:6443) is derived from it in
# main.tf, so the VIP has a single source of truth.
variable "control_plane_vip" {
  type    = string
  default = "192.168.9.20"
}

# homelab: run workloads on the 3 CP nodes (no dedicated workers yet). Flip to
# false once worker nodes are added.
variable "allow_scheduling_on_control_planes" {
  type    = bool
  default = true
}

# ---------- proxmox ----------
variable "proxmox_node" {
  type    = string
  default = "pve"
}
variable "proxmox_bridge" {
  type    = string
  default = "vmbr0"
}
variable "proxmox_storage" {
  type = string
  # lvmthin, not dir-backed "local" (ADR-0038): guest disks get real block-level
  # snapshots and TRIM (`discard=on` is the pool's own semantics, not a per-drive
  # attribute a `qm set` can drop), and the freeze's qcow2-file-inside-a-full-VG
  # layout stops existing. lvmthin accepts `raw` disks only — see main.tf.
  default = "local-lvm"
}

# ISO storage stays a DIR storage on purpose: `local-lvm` is lvmthin, whose
# content types are images+rootdir only, so it cannot hold an ISO. The Talos
# installer the control planes boot from — both the download and the cdrom
# `file_id` that names it — therefore has to keep pointing at `local`.
variable "proxmox_iso_storage" {
  type    = string
  default = "local"
}
variable "proxmox_insecure" {
  type    = bool
  default = true # PVE cert; flip to false + ca_file later
}

# ---------- network ----------
variable "gateway" {
  type    = string
  default = "192.168.9.1" # TODO confirm router IP
}
variable "dns_servers" {
  type    = list(string)
  default = ["192.168.9.1"] # TODO set pihole if any
}

# ---------- direct egress ----------
# The pool the node table's `egress_ip` addresses live in (ADR-0032 D2).
# ONE declaration: the router's `sip(<this pool>) -> direct` rule is written from it
# (outside this repo), `scripts/lint.py` check 17 asserts every `egress_ip` is inside
# it and that it does not overlap the Cilium LB pool, and the comments elsewhere point
# here instead of restating the CIDR. Terraform renders nothing from it — the addresses
# are per node, below — so the validation is what keeps a malformed override from
# reaching `apply` with a pool no address can be checked against.
variable "egress_pool" {
  type    = string
  default = "192.168.9.80/30"
  validation {
    condition     = can(cidrnetmask(var.egress_pool))
    error_message = "egress_pool must be a CIDR block: the node table's egress_ip addresses are asserted to live inside it."
  }
}

# ---------- nodes (3× CP+worker) ----------
variable "nodes" {
  type = map(object({
    vmid = number
    ip   = string
    mac  = string
    # This node's own DIRECT-POOL address, pinned on its ens18 IN ADDITION to
    # DHCP (Talos networkd allows both). One per node since ADR-0032 D2: `.80`
    # on cp-0, `.81` on cp-1, `.82` on cp-2, all inside `var.egress_pool` (a /30,
    # which leaves one spare for a fourth node). It is that node's `egressIP` — the
    # source address its own `egress: direct` pods are SNATed to, since each
    # node carries its own CiliumEgressGatewayPolicy and a pod therefore egresses
    # through the node it runs on, not through a gateway role.
    #
    # The pool is deliberately outside the router's DHCP range (.100-.249, a router
    # fact this repo cannot read) and outside the Cilium LB pool — check 17 asserts
    # the LB-pool gap and that every address above is inside `var.egress_pool`. It
    # must live HERE rather than as a hand-added `ip addr add`: a rebuilt node would
    # otherwise silently lose
    # direct egress, and because the address exists physically on exactly one
    # machine, Cilium DROPs gated traffic whose gateway node does not own its IP
    # rather than leaving from another node's address. The set of nodes that
    # declare an `egress_ip` is cross-checked against the policy file offline
    # (ADR-0032 D6), so dropping one here fails `validate.sh`, not the canary.
    egress_ip = optional(string, "")
  }))
  default = {
    "cp-0" = { vmid = 110, ip = "192.168.9.10", mac = "bc:24:11:09:00:0a", egress_ip = "192.168.9.80" }
    "cp-1" = { vmid = 111, ip = "192.168.9.11", mac = "bc:24:11:09:00:0b", egress_ip = "192.168.9.81" }
    "cp-2" = { vmid = 112, ip = "192.168.9.12", mac = "bc:24:11:09:00:0c", egress_ip = "192.168.9.82" }
  }
}

# ---------- VM sizing ----------
variable "vm_cpu" {
  type    = number
  default = 4
}
variable "vm_memory" {
  type = map(number)
  # Per-node MiB — 14 GiB on all three, symmetric on purpose. cp-2's old 8 GB was
  # sized for the media workload it once carried alone; since #199/#217 nothing
  # pins pods to a node, and since ADR-0032 egress follows the pod's own node
  # rather than a gateway node, no node deserves a different memory budget than
  # its peers. #275 took them to 12/12/12 to pay for cp-2's raise, which was
  # about rescheduling headroom (#175: cp-0/cp-2 sat at 81% memory requests and
  # could not absorb cp-1's evicted pods), not about new workloads; the
  # 2026-12-10 window (#618) raised all three to 14 for the same reason, once the
  # NAS had paid for it.
  #
  # Host arithmetic (62.6 GiB physical; invariant: host MemAvailable ≥ 4 GiB).
  # Pre-#275 commits 62 GiB to VMs (truenas 18 + haos 2 + dev-arch 4 + 15 + 15
  # + 8) — physically oversubscribed, propped up by page cache: MemAvailable
  # reads ~5.6G only because actual VM usage (~50G) sits well below the 62G
  # allocation. After #275: truenas 16 (PVE-side trim — not in git, a manual
  # operator step backfilled in #275) + haos 2 + dev-arch 4 + 3 × 12 = 58 GiB
  # committed → 4.6 GiB physically uncommitted for the host itself and the
  # invariant. ORDER MATTERS: raising cp-2 to 12 before the truenas trim lands
  # commits 60 GiB of 62.6 and breaks the invariant — do both in one window.
  #
  # After #618 (2026-12-10): truenas 8 (PVE-side, operator step — the appliance's
  # own supported minimum; the 9.8 GiB ARC that lived in the other 8 goes with it)
  # + haos 2 + dev-arch 4 + 3 × 14 = 56 GiB committed → 6.6 GiB physically
  # uncommitted. MEASURED after the 2026-12-10 window, and it did deliver: Σ guest
  # RSS 55.3 GiB and host MemAvailable 5.5 GiB, flat across ten minutes of samples,
  # against 2.12 GiB before the window. DO NOT judge this inside the first hour
  # after a cold boot — a sample taken ~25 minutes in read 2.03 GiB, because the
  # guests were still filling their page cache and the host was still absorbing
  # six simultaneous starts; it climbed 3.5 GiB after that. The window's own
  # acceptance is therefore a multi-sample reading, not a grep.
  # This is not a new workload: requests sat 3.10 GiB above the 22.00 GiB
  # survivable budget with cp-0 at 96% of its allocatable, and every request in
  # the cluster had just been measured down (ADR-0068). 14 GiB is the largest
  # raise 62.6 GiB of physical memory pays for at all: 4 × 16 GB, every slot of
  # the X11SSH-F filled, SMBIOS "Maximum Capacity: 64 GB" (ADR-0072). The NAS
  # row is not in git, so the sum above is the only guard — recompute it by hand
  # on any memory change; docs/hypervisor.md holds the 2026-12-10 window.
  #
  # CHANGING THESE INVALIDATES ANYTHING TUNED TO A NODE'S PERCENTAGE (2026-11-17:
  # the 15 → 12 GiB drop silently turned the descheduler into a no-op, because
  # its LOW-utilization floor was a memory percentage that no node could reach
  # any more — see infrastructure/descheduler/helmrelease.yaml). Re-measure both
  # after an edit here: the descheduler's thresholds (its helmrelease comment has
  # the probe recipe) and the cluster's request headroom, which every node
  # shrinking raises — infrastructure/monitoring/helmrelease.yaml carries the
  # current arithmetic next to KubeMemoryOvercommit, the alert that reports it
  # (disabled 2026-12-05: requests came back to within 200MiB of the survivable
  # budget and stayed there — measure by hand with the rule's own expression).
  default = {
    "cp-0" = 14336
    "cp-1" = 14336
    "cp-2" = 14336
  }
}
variable "vm_disk_size" {
  type = number
  # Per-Node GiB — 80 since the 2026-12-10 window (#618). At 50 the Nodes hold
  # 42.76 GiB of ephemeral-storage allocatable, of which containerd alone used
  # 26.2 GiB on cp-1 (overlay snapshots + the content cache, stored twice because
  # Spegel needs `discard_unpacked_layers = false`) — kubelet's image GC kept
  # freeing 0.5–3.3 GiB of *unused images* against a bill that is not images, could
  # not get back above the 15% floor, and evicted pods on 2026-12-09. 80 GiB is
  # what the thin pool pays for: local-lvm is 419.4 GiB with 186.4 GiB free, and
  # dev-arch + the NAS boot disk already occupy ~93 GiB of it, so +90 GiB of
  # declared size still leaves ~96 GiB (thin provisioning consumes only what is
  # written). 100 GiB would leave ~36 GiB — less than one Node's worth if all
  # three ever fill. No reinstall and no partition work: the live
  # `VolumeConfig/EPHEMERAL` carries `grow: true`, so Talos expands the partition
  # on the Node's next boot (docs/hypervisor.md, the 2026-12-10 window there).
  default = 80
}
# scsi0 read throttle (MB/s) — PVE mbps_rd via QEMU's throttle group. A FAIRNESS
# GUARDRAIL, not a performance target and not a recovery means: it exists so one
# VM's reads cannot eat the shared NVMe behind the dir-backed `local` storage
# while sibling VMs need it (#175 proved the cp-1 hard-freeze unrelated to this
# cap — the runaway read stream merely pinned at it; the fix was the block layer
# in main.tf, not this number). Write is left uncapped; one value for all three
# CP nodes via the shared disk block. 500 (#275) keeps the guardrail well above
# anything the nodes read in normal operation while still capping a runaway.
variable "vm_disk_read_mbps" {
  type    = number
  default = 500
}
variable "install_disk" {
  type    = string
  default = "/dev/sda" # virtio-scsi-pci (scsi0) → /dev/sda
}

# ---------- registry credentials (ADR-0029) ----------
# Node-level containerd credentials: ONE identity per node, applied to every image
# pull from that registry endpoint — Talos's own and every pod's, with no
# `imagePullSecrets` anywhere. The values live in `registry-credentials.sops.yaml`
# beside this root and are decrypted into `mise run tf-apply`'s process only (the
# Cloudflare root's pattern, ADR-0020), so a bare `terraform plan` needs that one
# decryption by hand — see README.md "Run".
#
# ghcr_token is REQUIRED on purpose (no default): a missing credential must fail
# loudly, not converge all three nodes back to anonymous pulls. Talos apply-config
# reports a config it merely reconciled as success, and anonymous ghcr pulls of a
# public package keep working — so "no credential" would look exactly like "fine"
# until the first private image (ADR-0011's reasoning, one layer down).
#
# Scope today: ghcr.io (every app image under ghcr.io/2017fighting is here).
# Docker Hub is wired but optional — it stays off until its pair is present in the
# SOPS file, and it needs BOTH spellings of the endpoint (see control-plane.yaml.tpl
# for why `docker.io` alone can silently not authenticate, talos#10617).
variable "ghcr_username" {
  description = "GitHub account the ghcr.io node credential authenticates as."
  type        = string
  default     = "2017fighting"
}
variable "ghcr_token" {
  description = "GitHub token with read:packages (sensitive; supplied as TF_VAR_ghcr_token — never in git)."
  type        = string
  sensitive   = true
}
variable "dockerhub_username" {
  description = "Docker Hub account for the node credential; empty leaves Docker Hub on anonymous pulls."
  type        = string
  default     = ""
}
variable "dockerhub_token" {
  description = "Docker Hub access token paired with dockerhub_username (sensitive; empty = not configured)."
  type        = string
  sensitive   = true
  default     = ""
}
