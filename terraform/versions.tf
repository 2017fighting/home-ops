terraform {
  required_version = ">= 1.15.0"

  required_providers {
    proxmox = { source = "bpg/proxmox" }
    talos   = { source = "siderolabs/talos" }
    random  = { source = "hashicorp/random" }
  }
}
