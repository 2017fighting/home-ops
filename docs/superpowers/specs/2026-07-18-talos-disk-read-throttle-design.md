# Talos VM Disk Read Bandwidth Throttle

**Date:** 2026-07-18
**Scope:** `terraform/main.tf` — `proxmox_virtual_environment_vm.node` `disk {}` block

## Problem

All three Talos control-plane nodes (cp-0/cp-1/cp-2) run as Proxmox VMs backed
by the same dir-backed `local` storage on the PVE host. A single node doing
large disk reads (media scans, backup reads, qbt/hath churn) can saturate that
shared storage and starve the host plus co-located VMs (truenas, etcd on the
other CP nodes). There is no per-node read ceiling today.

## Goal

Cap disk **read** throughput at **300 MB/s** per Talos node. Writes untouched.
Applied to all 3 CP nodes.

## Approach considered

| | Approach | Verdict |
|---|---|---|
| A | Proxmox `disk.speed { read = 300 }` — declarative in Terraform; QEMU/PVE-layer throttle on `scsi0`; governs whole VM; maps to PVE `bps_rd`. | **Chosen** |
| B | Talos-side cgroup v2 `io.max` — no native Talos machine-config field; needs custom extension/files script + device major:minor; throttles a cgroup, not the node. | Rejected |
| C | Per-pod k8s IO limits — k8s has no native disk-IO throttling. | Rejected |

## Design

Add a nested `speed {}` block to the existing `disk {}` in
`terraform/main.tf`:

```hcl
disk {
  datastore_id = var.proxmox_storage
  size         = var.vm_disk_size
  interface    = "scsi0"
  file_format  = "qcow2"
  cache        = "writethrough"
  speed {          # read cap in MB/s (PVE bps_rd). Write untouched.
    read = 300
  }
}
```

- The bpg/proxmox provider (v0.111.1) `disk.speed.read` field is documented as
  "the maximum read speed in **megabytes per second**", so `300` = 300 MB/s.
- One `disk {}` block in the `for_each`'d `proxmox_virtual_environment_vm.node`
  resource → applies identically to cp-0/cp-1/cp-2.
- Hard cap: no `read_burstable` set.
- No `iothread` change — throttle does not require it.

## Operational notes (apply, not edit)

- PVE disk changes may force a VM **stop/start** rather than hot-apply.
  `terraform plan` reveals the real action.
- All 3 CP nodes are etcd members → applying in one shot risks losing quorum.
  If plan shows stop/start, **apply rolling, one node at a time**, keeping
  2-of-3 etcd members up throughout.
- This is a config patch only — no disk wipe, no data risk.
- Rollback: delete the `speed {}` block and re-apply.
