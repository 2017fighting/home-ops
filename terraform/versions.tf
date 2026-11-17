terraform {
  required_version = ">= 1.15.0"

  required_providers {
    proxmox = { source = "bpg/proxmox" }
    talos   = { source = "siderolabs/talos", version = "~> 0.12.0" }
    random  = { source = "hashicorp/random" }
  }
}
