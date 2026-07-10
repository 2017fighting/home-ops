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
  type    = number
  # 4096 MiB (4 GB). PVE host has 62 GB total; with truenas (27 GB) + the old
  # homelab-ops cluster (k8s-cp-0 13 GB + k8s-wk-0 7 GB = 20 GB) + dev VMs all
  # running, only ~13 GB is free — 3x4 GB fits with ~1 GB buffer. Tight until
  # the old cluster is retired at cutover; raise then.
  default = 4096 # MiB
}
variable "vm_disk_size" {
  type    = number
  default = 50 # GB; 3x50 fits local ~184GB
}
variable "install_disk" {
  type    = string
  default = "/dev/sda" # virtio-scsi-pci (scsi0) → /dev/sda
}
