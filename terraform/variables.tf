# ---------- cluster ----------
variable "cluster_name" {
  type    = string
  default = "home"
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
  type    = string
  default = "local" # dir-backed, fast → good for etcd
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

# ---------- nodes (3× CP+worker) ----------
variable "nodes" {
  type = map(object({
    vmid = number
    ip   = string
    mac  = string
    # Static address pinned on the node's ens18, IN ADDITION to DHCP (Talos
    # networkd allows both). Only the egress gateway node has one: it is the
    # `egressIP` of the CiliumEgressGatewayPolicy (spec #206, ADR-0025), i.e.
    # the single source address every `egress: direct` pod leaves from. It must
    # live HERE rather than as a hand-added address, or a rebuilt node silently
    # loses direct egress — the policy then has no address to SNAT to and drops
    # the traffic. Deliberately outside the router's DHCP pool (.100-.249) and
    # outside the Cilium LB pool (.64-.79).
    egress_ip = optional(string, "")
  }))
  default = {
    "cp-0" = { vmid = 110, ip = "192.168.9.10", mac = "bc:24:11:09:00:0a", egress_ip = "192.168.9.80" }
    "cp-1" = { vmid = 111, ip = "192.168.9.11", mac = "bc:24:11:09:00:0b" }
    "cp-2" = { vmid = 112, ip = "192.168.9.12", mac = "bc:24:11:09:00:0c" }
  }
}

# ---------- VM sizing ----------
variable "vm_cpu" {
  type    = number
  default = 4
}
variable "vm_memory" {
  type = map(number)
  # Per-node MiB. cp-2 is sized for the media workload it historically carried
  # (qbt + qbt-private ~10.6k torrents + hath, pinned there by the retired
  # `no-proxy` profile — the workload floats since #199/#217). 2026-07-18: pinned
  # to the live
  # PVE allocation (cp-0/cp-1 = 15 GB, cp-2 = 8 GB) — the operator-confirmed
  # desired sizing. This supersedes the earlier 8/20/10 right-sizing targets,
  # which were never applied to PVE; the live values are the source of truth so
  # `terraform apply` no longer drifts on memory (only the disk read-throttle
  # change in main.tf remains).
  # 62 GB PVE host: truenas ~26 + 15 + 15 + 8 = 64 GB → oversubscribed by 2 GB,
  # acceptable with typical PVE mem overcommit.
  default = {
    "cp-0" = 15360
    "cp-1" = 15360
    "cp-2" = 8192
  }
}
variable "vm_disk_size" {
  type    = number
  default = 50 # GB; 3x50 fits local ~184GB
}
variable "install_disk" {
  type    = string
  default = "/dev/sda" # virtio-scsi-pci (scsi0) → /dev/sda
}
