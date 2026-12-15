# ============================================================================
#  DRAFT — first pass. `terraform plan` before `apply`. TODO where a value
#  needs you.
# ============================================================================

# Endpoint / token / insecure come from the environment (ADR-0011): the bpg
# provider reads PROXMOX_VE_ENDPOINT, PROXMOX_VE_API_TOKEN and
# PROXMOX_VE_INSECURE. They are deliberately NOT declared as variables — deleting
# the declarations is what makes a missing environment fail loudly instead of
# silently picking up some other spelling. Sources: the chezmoi-managed
# dot_config/zsh/env.d/private_proxmox.zsh.age file, so terraform runs from an
# interactive shell. `mise run tf-apply` asserts they are present.
provider "proxmox" {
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

# download the Talos metal ISO into PVE local storage (once). `proxmox_iso_storage`, not
# `proxmox_storage`: the latter is lvmthin after ADR-0038 and cannot hold an ISO.
resource "proxmox_download_file" "talos_iso" {
  node_name    = var.proxmox_node
  datastore_id = var.proxmox_iso_storage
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
    file_format  = "raw" # lvmthin accepts raw only (ADR-0038 D7)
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
    file_format  = "raw"   # lvmthin accepts raw only (ADR-0038 D7)
    # Block-layer hardening (#175), as it survived ADR-0038 D7. `iothread = true`
    # used to be declared here and never did anything: qemu-server honours it only
    # on a virtio-scsi-single or virtio-blk controller, and `scsi_hardware` above
    # is virtio-scsi-pci (the Talos #11173 workaround), so the attribute was
    # dropped with a warning in the host's journal — verified on the live VMs
    # 110/111/112, whose QEMU command lines carry no iothread object. The
    # declaration is deleted rather than left reading as protection; what did
    # reach these disks is cache=none, discard=on and ssd=1, and on lvmthin
    # cache=none becomes the storage's own semantics instead of a drive attribute.
    cache   = "none"
    discard = "on"
    ssd     = true
    # mbps_rd is a FAIRNESS GUARDRAIL, not a performance target or a recovery
    # means — the canonical telling lives with the variable it reads here
    # (variables.tf, vm_disk_read_mbps) and in docs/hypervisor.md "Block layer".
    speed {
      read = var.vm_disk_read_mbps
    }
  }

  cdrom {
    file_id = "${var.proxmox_iso_storage}:iso/${proxmox_download_file.talos_iso.file_name}" # iso content type: `local`
  }

  network_device {
    bridge      = var.proxmox_bridge
    mac_address = each.value.mac
  }

  # PCI passthrough: NVIDIA Tesla P4 — cp-1 only (the GPU node, per CONTEXT.md
  # "GPU" workload profile). Compute-only (no xvga). Uses the PVE cluster PCI
  # resource mapping `telsa-p4` (Datacenter → Resource Mappings → PCI), so only
  # an API token is needed — no root@pam creds. Cold-plug: terraform stops +
  # reconfigures + starts the VM (no disk wipe).
  dynamic "hostpci" {
    for_each = each.key == "cp-1" ? ["telsa-p4"] : []
    content {
      device  = "hostpci0"
      mapping = hostpci.value
      pcie    = true
      rombar  = true # keep enabled; P4 otherwise initialized as "fallen off the bus"
    }
  }

  boot_order = ["scsi0", "ide3"]
  # NOT auto-started by PVE. The three nodes depend on the TrueNAS VM (the NFS
  # backend for the media PVCs), so TrueNAS starts them itself once it is up —
  # a PVE-side `onboot` would race it. Must stay explicit: the provider's
  # default is `true`, and PVE reads an unset `onboot` back as `false`, so
  # omitting the line would drift back to on.
  on_boot = false
  started = true

  depends_on = [proxmox_download_file.talos_iso]
}

locals {
  # control-plane endpoint — the VIP that Talos networkd ARPs on ens18.
  cluster_endpoint = "https://${var.control_plane_vip}:6443"

  # Per-node machine config patch: install target, native VIP, kubePrism,
  # flannel disabled, and Cilium (values + install job) as inline manifests so
  # Talos brings up CNI at bootstrap — no extra provider/helm step.
  # k8s_version is deliberately NOT in this vars map: the tpl pins no kube-*
  # image (ADR-0026 D2) — Talos derives them from the k8s_version the data
  # source already carries.
  cp_configs = {
    for k, v in var.nodes : k => templatefile("${path.module}/control-plane.yaml.tpl", {
      install_disk     = var.install_disk
      talos_version    = var.talos_version
      # The Cluster Domain, for the OIDC issuer URL the kube-apiserver trusts (ADR-0077). It is
      # the ONE place this root names a host: every other name is derived by the cloudflare
      # root, which reads the same value from the same SOPS file (ADR-0082).
      cluster_domain   = var.cluster_domain
      vip_ip           = var.control_plane_vip
      allow_scheduling = var.allow_scheduling_on_control_planes
      # This node's own address, for the peer-distribution mirror endpoint
      # (RegistryMirrorConfig, ADR-0027 D6). Per node on purpose: a node must
      # mirror to ITSELF, so the value cannot live in a shared manifest, and a
      # peer's address — or localhost, which Spegel's own docs forbid — would
      # send the pull somewhere else.
      node_ip = v.ip
      # The LAN is a /24: a node's direct-pool address is pinned with the same
      # prefix its DHCP lease uses (verified on the live node:
      # `talosctl get addresses` → ens18/192.168.9.10/24), as a SECOND address
      # beside the DHCP one. Non-empty on all three nodes since ADR-0032 D2
      # (`.80`/`.81`/`.82`, inside `var.egress_pool`): each node's own `egressIP`,
      # rendered from the node table so a rebuild cannot lose it.
      interface_addresses = v.egress_ip == "" ? [] : ["${v.egress_ip}/24"]
      # Upstream resolvers — rendered into the template's ResolverConfig so the
      # node never has to trust the DHCP lease for DNS (see the template's comment:
      # the lease handed out an unreachable public resolver on 2026-11-21 and
      # kubelet never got past `Waiting for time sync`).
      dns_servers = var.dns_servers
      # Node registry credentials (ADR-0029). Rendered into the template's
      # RegistryAuthConfig documents; the values come from
      # registry-credentials.sops.yaml via TF_VAR_* (mise run tf-apply).
      ghcr_username      = var.ghcr_username
      ghcr_token         = var.ghcr_token
      dockerhub_username = var.dockerhub_username
      dockerhub_token    = var.dockerhub_token
    })
  }

  # Per-node labels: none are rendered from the node table any more. The
  # `home-ops.internal/egress-gateway: "true"` nodeLabel is deleted by ADR-0032
  # D3 — node selection is `kubernetes.io/hostname`, a fact Kubernetes maintains,
  # so a rebuilt node cannot come back with the wrong egress identity and Talos
  # no longer writes a home-ops word into `machine.nodeLabels`. The workload-
  # profile `proxy: "true"` label ("is a normal node") went earlier with the whole
  # vocabulary (#217): since #199 it sat on every node, so nothing it selected was
  # ever excluded, and GPU apps are pinned by their nvidia.com/gpu resource
  # request, not by a label. The one nodeLabel still rendered from here is
  # `gpu: "true"` inside local.nvidia_patch — documentation, not selection.
  # cp-1-only GPU patch (CONTEXT.md "GPU" workload profile). Overrides the base
  # iscsi-only schematic with the Talos Image Factory nvidia schematic so a fresh
  # cp-1 install boots straight into the proprietary driver (R580 LTS — the last
  # branch supporting Pascal; R595/production dropped it). The schematic bundles
  # iscsi-tools (truenas-csi-node on cp-1 needs iSCSI) + nonfree-kmod-nvidia-lts
  # + nvidia-container-toolkit-lts. Schematic ids are content-addressed on the
  # EXTENSION SET (stable across Talos version bumps — verified 2026-10-31:
  # the same id serves :v1.14.5). Applied AFTER cp_configs so machine.install.image
  # wins the strategic merge — on a fresh install the node boots this schematic
  # directly, so no separate `talosctl upgrade` is needed.
  # Talos 1.14 DOCUMENT format (ADR-0034, #274): the legacy `machine.install` /
  # `machine.kernel.modules` / `machine.nodeLabels` paths collide with the
  # documents the provider now generates, so each becomes its own document.
  # Same-kind documents merge, and patches later in `config_patches` win on
  # scalars — which is how this schematic override beats the base one.
  nvidia_patch = <<-EOT
apiVersion: v1alpha1
kind: UnattendedInstallConfig
installer:
  image: factory.talos.dev/installer/4ba64c429e0aa252d716a668cf66b056b6ee3805f0ee0d7258a3a71e81df8e50:${var.talos_version}
# Repeated on purpose: a SECOND document of the same kind overrides the first
# rather than field-merging into it (observed: leaving this out dropped
# provisioning.diskSelector and `talosctl validate` refused the config), so this
# override carries the block it shares with the base patch.
provisioning:
  diskSelector:
    match: disk.dev_path == "${var.install_disk}"
  wipe: false
---
apiVersion: v1alpha1
kind: KernelModuleConfig
name: nvidia
---
apiVersion: v1alpha1
kind: KernelModuleConfig
name: nvidia_uvm
---
apiVersion: v1alpha1
kind: KernelModuleConfig
name: nvidia_modeset
---
apiVersion: v1alpha1
kind: KernelModuleConfig
name: nvidia_drm
---
apiVersion: v1alpha1
kind: KubeNodeConfig
labels:
  gpu: "true"
EOT
}

# apply controlplane config (install mode) to each node, then it reboots into Talos
resource "talos_machine_configuration_apply" "controlplane" {
  for_each                    = var.nodes
  node                        = each.value.ip
  client_configuration        = talos_machine_secrets.this.client_configuration
  machine_configuration_input = data.talos_machine_configuration.controlplane.machine_configuration
  # cp-1 additionally gets local.nvidia_patch (schematic override + nvidia kernel
  # modules + gpu nodeLabel); cp-0/cp-2 keep only the base patch. Strategic merge:
  # later patches override scalars, so cp-1's nvidia install.image wins.
  config_patches = concat(
    [local.cp_configs[each.key]],
    each.key == "cp-1" ? [local.nvidia_patch] : []
  )
  apply_mode = "auto"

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
