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
    # This node's own DIRECT-POOL address, pinned on its ens18 IN ADDITION to
    # DHCP (Talos networkd allows both). One per node since ADR-0032 D2: `.80`
    # on cp-0, `.81` on cp-1, `.82` on cp-2, all inside 192.168.9.80/30 (which
    # leaves one spare for a fourth node). It is that node's `egressIP` — the
    # source address its own `egress: direct` pods are SNATed to, since each
    # node carries its own CiliumEgressGatewayPolicy and a pod therefore egresses
    # through the node it runs on, not through a gateway role.
    #
    # The pool is deliberately outside the router's DHCP pool (.100-.249) and
    # outside the Cilium LB pool (.64-.79), and it must live HERE rather than as
    # a hand-added `ip addr add`: a rebuilt node would otherwise silently lose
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
