# GPU node (Tesla P4 passthrough)

One physical GPU, one node, and the recipe for the one failure mode it actually has. Everything an
operator needs lives here; how GPU workloads schedule (the `nvidia.com/gpu` resource limit, not a
profile) is CONTEXT.md "Cluster topology".

## How it is wired

- **Hardware**: NVIDIA Tesla P4, `10de:1bb3`, behind the PVE cluster PCI resource mapping `telsa-p4`
  (`path=0000:01:00.0, iommugroup=13`). It exists on **cp-1 only** — VM `111` on `pve.example.com`,
  `hostpci0: mapping=telsa-p4,pcie=1,rombar=1` (`terraform/main.tf`). `rombar=0` is not an option:
  the P4 then initialises as already fallen off the bus.
- **Driver**: cp-1 boots the Talos Image Factory schematic that bundles `nonfree-kmod-nvidia-lts`
  (R580 LTS — the last branch supporting Pascal) + `nvidia-container-toolkit-lts`, and the machine
  config loads `nvidia`, `nvidia_uvm`, `nvidia_modeset`, `nvidia_drm` at boot (`nvidia_patch` in
  `terraform/main.tf`). Node label `gpu=true`.
- **Sharing**: time-slicing **×4** — `nvidia.com/gpu: 4` on one physical GPU, configured by
  `gpu-operator/time-slicing-config` (`replicas: 4`, `nvidia.com/gpu.replicas=4` on the node). Time-slicing
  does **not** isolate VRAM: all four slots share 8 GB. ADR-0004 is the reason the subtitle job is
  ephemeral instead of a resident worker.
- **Consumers**: `jellyfin` (NVENC) and `immich` machine-learning (CUDA). Both schedule by the
  `nvidia.com/gpu` resource limit, which only cp-1 can satisfy (#217 retired the profile
  vocabulary; the `gpu=true` node label stays as node documentation).
- Everything else on the node — device plugin, DCGM exporter, GPU feature discovery, validator — is
  deployed by `gpu-operator`, keyed off the `nvidia.com/gpu.deploy.*` labels that the operator sets
  after GFD labels the node.

## Healthy state

```bash
kubectl get node home-cp-1 -o jsonpath='{.status.allocatable.nvidia\.com/gpu}'  # 4
talosctl -n 192.168.9.11 read /proc/driver/nvidia/gpus/0000:01:00.0/information  # Model: Tesla P4
kubectl -n gpu-operator get pods -o wide                                        # device-plugin 2/2, dcgm-exporter, gfd, validator Running on cp-1
```

Live signal: DCGM metrics in vmsingle (`DCGM_FI_DEV_GPU_TEMP`, `DCGM_FI_DEV_POWER_USAGE`,
`DCGM_FI_DEV_GPU_UTIL`) — ~41 °C / ~7.5 W idle.

## Failure: "fallen off the bus"

Symptom chain, in the order you will notice it:

1. `nvidia.com/gpu` becomes `0`, and `jellyfin` + `immich-machine-learning` go `Pending`
   (`0/3 nodes are available: 1 Insufficient nvidia.com/gpu, …`: cp-0 has no `gpu=true`, cp-2 is
   tainted `proxy=false:NoSchedule`).
2. The guest kernel says exactly what happened:

   ```text
   NVRM: The NVIDIA GPU 0000:01:00.0
   NVRM: (PCI ID: 10de:1bb3) installed in this system has
   NVRM: fallen off the bus and is not responding to commands.
   nvidia 0000:01:00.0: probe with driver nvidia failed with error -1
   ```

3. `talosctl -n 192.168.9.11 dmesg` also shows `KernelModuleSpecController` retrying
   `load nvidia failed: no such device` roughly every minute, and `/proc/driver/nvidia` does not exist.
4. The gpu-operator DaemonSet pods on cp-1 may be stuck in `Unknown` (the DaemonSet controller counts
   them as `CURRENT`, so it will **not** recreate them by itself). Delete them once the GPU is back:
   `kubectl -n gpu-operator delete pod -l app=gpu-feature-discovery` is not enough, delete the four
   pods by name (gfd / dcgm-exporter / device-plugin / operator-validator on cp-1).

Note that the PCI function still *looks* present in the guest (`/sys/bus/pci/devices/0000:01:00.0`
reports `0x10de`/`0x1bb3` with BARs assigned) — a visible device proves nothing, the driver's MMIO
probe is the test.

**Trigger**: a hard reset of the VM while the driver owns the device (`qm reset`, PVE "Reset", host
reset). A graceful reboot does not do this.

## Recovery runbook

Needs root shell on the PVE host (`ssh root@pve.example.com`); the cluster side cannot reset a PCI
function.

**Rule that cost a cycle on 2026-11-07**: the device must be removed while VM 111 is **stopped**.
Removing/rescanning it underneath a running VM leaves the guest exactly as broken as before.

```bash
# 1. graceful stop — and make sure nothing (onboot, PVE HA, a human) starts the VM behind you
talosctl -n 192.168.9.11 shutdown
qm status 111                     # "status: stopped", re-check a few seconds later

# 2. pull the function off the host's bus and let the kernel re-enumerate it
echo 1 > /sys/bus/pci/devices/0000:01:00.0/remove
echo 1 > /sys/bus/pci/rescan
lspci -nnks 01:00.0               # 10de:1bb3 + "Kernel driver in use: vfio-pci"; dmesg shows fresh BARs

# 3. start and verify
qm start 111
```

Verify from the cluster (allow ~1 minute for kubelet + device plugin):

```bash
kubectl get node home-cp-1 -o jsonpath='{.status.allocatable.nvidia\.com/gpu}'   # 4
talosctl -n 192.168.9.11 dmesg | grep NVRM    # "loading NVIDIA UNIX x86_64 Kernel Module 580.178.04"
kubectl -n gpu-operator get pods -o wide      # all four Running; nvidia-cuda-validator Completed
kubectl get pods -A --field-selector=status.phase=Pending   # empty
```

`nvidia-cuda-validator` logging `cuda workload validation is successful` is the end-to-end proof: it
runs a real CUDA kernel, unlike `nvidia-smi -L` inside the dcgm-exporter pod (that container has no
device nodes, so "No devices found" there is expected and meaningless).

If `lspci`/rescan does not restore a *working* function (the driver falls off the bus again), only a
**host reboot** resets the device. That takes every VM on the NAS down with it — including the
TrueNAS storage every PersistentVolume sits on — so do it when no node is mid-upgrade and no PV
write is in flight. (When the registry ran on the NAS this also meant no node could pull an image
mid-reboot; images come from upstream now, ADR-0026.)

## Gotchas

- Warnings that are **not** the failure: host `vfio-pci 0000:01:00.0: Relaying device request to
  user (#N)` (AER being relayed into the guest) and guest `NVRM: Attempting to remove device … with
  non-zero usage count` (a module-unload attempt while the device is in use). Both appeared once on
  2026-11-07 with the GPU healthy afterwards; only a repeating pattern is a problem.
- Someone may be operating the VM in parallel — `qm status 111` first, and
  `pvesh get /nodes/pve/tasks --limit 10` shows who did what (`root@pam`).
- Talos keeps no log of the previous boot. If the node hung *before* you restarted it, the reason
  (Xid, hung task, soft lockup) is gone: grab `talosctl -n 192.168.9.11 dmesg` before restarting
  if you still can. On 2026-11-07 12:22Z cp-1 hung with ~3.8 GiB available and load ~1.3 in the
  5-minute metrics — no resource exhaustion visible, cause undetermined; the P4 (Pascal + time-slicing)
  is the standing suspect.

## Pointers

- Declaration: `terraform/main.tf` (`hostpci` + `local.nvidia_patch`), PVE mapping `telsa-p4`,
  ConfigMap `gpu-operator/time-slicing-config`.
- Scheduling: the `nvidia.com/gpu` resource limit (CONTEXT.md "Cluster topology", "Retired:
  Workload Profile"). Why the P4 is shared and why work is ephemeral: ADR-0004.
- Consumers: `apps/jellyfin/helmrelease.yaml`, `apps/immich/helmrelease.yaml`.
