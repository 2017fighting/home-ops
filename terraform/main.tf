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
  for_each      = var.nodes
  vm_id         = each.value.vmid
  name          = "${var.cluster_name}-${each.key}"
  node_name     = var.proxmox_node
  tags          = ["talos", "controlplane"]
  bios          = "ovmf"            # Talos metal ISO requires UEFI
  machine       = "q35"             # Talos/Proxmox docs: q35 (modern PCIe)
  scsi_hardware = "virtio-scsi-pci" # shared SCSI ctrl; bpg's default (virtio-scsi-single) hangs Talos bootstrap (#11173)

  efi_disk {
    datastore_id = var.proxmox_storage
    file_format  = "qcow2" # match live; the 4m EFI disk the user created
    # Talos/Proxmox docs require a 4MB EFI disk. The 2m default is too small to
    # persist UEFI boot entries across reboots, so nodes fell back to the ISO
    # (maintenance mode) and bootstrap failed. This is the boot-persistence bug.
    type = "4m"
  }

  agent {
    enabled = false # Talos ships no qemu-guest-agent
  }
  cpu {
    cores = var.vm_cpu
    type  = "host" # qemu64 default lacks features Talos needs
  }
  memory {
    dedicated = var.vm_memory[each.key]
  }

  disk {
    datastore_id = var.proxmox_storage
    size         = var.vm_disk_size
    interface    = "scsi0" # under virtio-scsi-pci → /dev/sda (see install_disk)
    file_format  = "qcow2"
    cache        = "writethrough" # docs: write through
  }

  cdrom {
    file_id = "${var.proxmox_storage}:iso/${proxmox_download_file.talos_iso.file_name}"
  }

  network_device {
    bridge      = var.proxmox_bridge
    mac_address = each.value.mac
  }

  boot_order = ["scsi0", "ide3"]
  on_boot    = true # auto-start with PVE
  started    = true

  depends_on = [proxmox_download_file.talos_iso]
}

locals {
  # control-plane endpoint — the VIP that Talos networkd ARPs on ens18.
  cluster_endpoint = "https://${var.control_plane_vip}:6443"

  # Per-node machine config patch: install target, native VIP, kubePrism,
  # flannel disabled, and Cilium (values + install job) as inline manifests so
  # Talos brings up CNI at bootstrap — no extra provider/helm step.
  cp_configs = {
    for k, v in var.nodes : k => templatefile("${path.module}/control-plane.yaml.tpl", {
      install_disk     = var.install_disk
      talos_version    = var.talos_version
      vip_ip           = var.control_plane_vip
      allow_scheduling = var.allow_scheduling_on_control_planes
      cilium_values    = file("${path.module}/cilium-values.yaml")
      cilium_install   = file("${path.module}/cilium-install.yaml")
    })
  }

  # Per-node workload-profile config (CONTEXT.md). cp-2 is the no-proxy node
  # (router MAC-filters 192.168.9.12 for direct internet); cp-0/cp-1 are general
  # proxy nodes. Strategic-merge patches: nodeLabels reconcile live (no reboot);
  # cp-2 ALSO registers the proxy=false:NoSchedule taint via kubelet extraArgs so
  # it persists across rebuilds (the kubectl-taint one-shot would be lost on
  # terraform re-apply, and cp-2 is LAN-isolated — the taint is the only thing
  # keeping arbitrary no-nodeSelector pods off it).
  node_label_patches = {
    for k, v in var.nodes : k => k == "cp-2" ? (
      <<-EOT
machine:
  nodeLabels:
    proxy: "false"
    priority: "low"
  kubelet:
    extraArgs:
      register-with-taints: "proxy=false:NoSchedule"
EOT
      ) : (
      <<-EOT
machine:
  nodeLabels:
    proxy: "true"
    priority: "normal"
EOT
    )
  }
}

# apply controlplane config (install mode) to each node, then it reboots into Talos
resource "talos_machine_configuration_apply" "controlplane" {
  for_each                    = var.nodes
  node                        = each.value.ip
  client_configuration        = talos_machine_secrets.this.client_configuration
  machine_configuration_input = data.talos_machine_configuration.controlplane.machine_configuration
  config_patches              = [local.cp_configs[each.key], local.node_label_patches[each.key]]
  apply_mode                  = "auto"

  depends_on = [proxmox_virtual_environment_vm.node]
}

# bootstrap etcd on cp-0 once all configs applied
resource "talos_machine_bootstrap" "this" {
  node                 = var.nodes["cp-0"].ip
  client_configuration = talos_machine_secrets.this.client_configuration

  depends_on = [talos_machine_configuration_apply.controlplane]
}

# retrieve kubeconfig
resource "talos_cluster_kubeconfig" "this" {
  node                 = var.nodes["cp-0"].ip
  client_configuration = talos_machine_secrets.this.client_configuration

  depends_on = [talos_machine_bootstrap.this]
}
