# ---------- cluster ----------
variable "cluster_name" {
  type    = string
  default = "home"
}
variable "talos_version" {
  type    = string
  default = "v1.13.5" # latest stable
}
variable "k8s_version" {
  type    = string
  default = "v1.33.3" # matches kubectl 1.33.3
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
variable "proxmox_api_url" {
  type      = string
  sensitive = true
}
variable "proxmox_api_token_id" {
  type      = string
  sensitive = true
}
variable "proxmox_api_token_secret" {
  type      = string
  sensitive = true
}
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
variable "pod_cidr" {
  type    = string
  default = "10.42.0.0/16"
}
variable "service_cidr" {
  type    = string
  default = "10.43.0.0/16"
}

# ---------- nodes (3× CP+worker) ----------
variable "nodes" {
  type = map(object({
    vmid = number
    ip   = string
    mac  = string
  }))
  default = {
    "cp-0" = { vmid = 110, ip = "192.168.9.10", mac = "bc:24:11:09:00:0a" }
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
  # Per-node MiB. The original 3x4 GB budget was tight because the old homelab
  # cluster (k8s-cp-0 13 GB + k8s-wk-0 7 GB = 20 GB) was still running; that
  # cluster is now retired, freeing the RAM for this one. cp-2 is the only
  # no-proxy node and carries the media workload — qbt + qbt-private (~10.6k
  # torrents) + hath — so it's raised to 12 GB; cp-0/cp-1 stay at 4 GB (raise
  # if proxy-app pressure, e.g. moviepilot's 2Gi limit, appears).
  default = {
    # Rebalanced 2026-07-11: proxy nodes (cp-0/cp-1, 4 GB each, ~25 pods each)
    # were OOM-killing pods (iyuu, mdcng, even traefik) — raised to 10 GB each.
    # cp-2 (qbt + qbt-private 10.6k torrents + hath) measured ~11 GB peak during
    # load, so 12 GB steady-state; shrunk from the earlier 20 GB over-allocation.
    # Rebalanced 2026-07-12 (GPU Wave 6): cp-1 → 16 GB for emby + immich-ML +
    # nvidia device-plugin + the ~30 existing proxy pods; cp-0 reduced to 8 GB
    # to stay within the 62 GB PVE host budget. If the 30 pods evicted during
    # the cp-1 wipe struggle to fit on 8 GB, bump cp-0 after the GPU node is up.
    # 62 GB PVE host: truenas ~26 + 8 + 16 + 12 = 62 GB VMs, slim reserve.
    "cp-0" = 8192
    "cp-1" = 16384
    "cp-2" = 12288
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
