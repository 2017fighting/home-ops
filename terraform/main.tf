# ============================================================================
#  DRAFT — first pass. `terraform plan` before `apply`. TODO where a value
#  needs you.
# ============================================================================

provider "proxmox" {
  endpoint  = var.proxmox_api_url
  api_token = "${var.proxmox_api_token_id}=${var.proxmox_api_token_secret}"
  insecure  = var.proxmox_insecure
  ssh {
    agent    = true
    username = "root"
  }
}

provider "talos" {}

# cluster secrets (CA, etcd/client certs) — generated once, held in state
resource "talos_machine_secrets" "this" {}

# base controlplane machine config (per-node IP/hostname patched at apply)
data "talos_machine_configuration" "controlplane" {
  cluster_name       = var.cluster_name
  machine_type       = "controlplane"
  cluster_endpoint   = local.cluster_endpoint
  kubernetes_version = var.k8s_version
  talos_version      = var.talos_version
  machine_secrets    = talos_machine_secrets.this.machine_secrets
  docs               = false
  examples           = false
}

# download the Talos metal ISO into PVE local storage (once)
resource "proxmox_download_file" "talos_iso" {
  node_name    = var.proxmox_node
  datastore_id = var.proxmox_storage
  content_type = "iso"
  url          = "https://github.com/siderolabs/talos/releases/download/${var.talos_version}/metal-amd64.iso"
  file_name    = "talos-${var.talos_version}-metal-amd64.iso"
  overwrite    = true
  # ~150 MB ISO over slow WAN; the default 600s upload_timeout timed out on a
  # cold download. 30 min gives headroom for a sluggish GitHub release CDN.
  upload_timeout = 1800
}

# one VM per control-plane + worker node
resource "proxmox_virtual_environment_vm" "node" {
  for_each  = var.nodes
  vm_id     = each.value.vmid
  name      = "${var.cluster_name}-${each.key}"
  node_name = var.proxmox_node
  tags      = ["talos", "controlplane"]
  bios      = "ovmf" # Talos metal ISO requires UEFI

  efi_disk {
    datastore_id = var.proxmox_storage
    file_format  = "raw"
  }

  agent {
    enabled = false # Talos ships no qemu-guest-agent
  }
  cpu {
    cores = var.vm_cpu
    type  = "host" # qemu64 default lacks features Talos needs
  }
  memory {
    dedicated = var.vm_memory
  }

  disk {
    datastore_id = var.proxmox_storage
    size         = var.vm_disk_size
    interface    = "scsi0"
  }

  cdrom {
    file_id = "${var.proxmox_storage}:iso/${proxmox_download_file.talos_iso.file_name}"
  }

  network_device {
    bridge      = var.proxmox_bridge
    mac_address = each.value.mac
  }

  boot_order = ["scsi0", "ide3"]
  started    = true

  depends_on = [proxmox_download_file.talos_iso]
}

locals {
  # control-plane endpoint — the VIP that Talos networkd ARPs on ens18.
  cluster_endpoint = "https://${var.control_plane_vip}:6443"

  # per-node machine config patches: install disk + native control-plane VIP.
  cp_configs = {
    for k, v in var.nodes : k => yamlencode({
      machine = {
        install = {
          disk  = var.install_disk
          image = "ghcr.io/siderolabs/installer:${var.talos_version}"
        }
        # hostname intentionally omitted: the router DHCP reservation
        # hands each node a unique name (home-cp-0/1/2), and Talos rejects
        # setting a static hostname when one is already provided by DHCP.
        network = {
          # Native control-plane VIP: Talos networkd ARPs <control_plane_vip>
          # on ens18 and floats it across CP nodes via leader election. This
          # replaces the kube-vip static-pod pattern used on kubeadm/k3s — no
          # extra image, and the VIP comes up before the API server needs it.
          interfaces = [{
            interface = "ens18"
            dhcp      = true
            vip = {
              ip = var.control_plane_vip
            }
          }]
        }
      }
    })
  }
}

# apply controlplane config (install mode) to each node, then it reboots into Talos
resource "talos_machine_configuration_apply" "controlplane" {
  for_each                    = var.nodes
  node                        = "${each.value.ip}:50000"
  endpoint                    = "https://${each.value.ip}:50000"
  client_configuration        = talos_machine_secrets.this.client_configuration
  machine_configuration_input = data.talos_machine_configuration.controlplane.machine_configuration
  config_patches              = [local.cp_configs[each.key]]
  apply_mode                  = "auto"

  depends_on = [proxmox_virtual_environment_vm.node]
}

# bootstrap etcd on cp-0 once all configs applied
resource "talos_machine_bootstrap" "this" {
  node                 = "${var.nodes["cp-0"].ip}:50000"
  endpoint             = "https://${var.nodes["cp-0"].ip}:50000"
  client_configuration = talos_machine_secrets.this.client_configuration

  depends_on = [talos_machine_configuration_apply.controlplane]
}

# retrieve kubeconfig
resource "talos_cluster_kubeconfig" "this" {
  node                 = "${var.nodes["cp-0"].ip}:50000"
  endpoint             = "https://${var.nodes["cp-0"].ip}:50000"
  client_configuration = talos_machine_secrets.this.client_configuration

  depends_on = [talos_machine_bootstrap.this]
}
