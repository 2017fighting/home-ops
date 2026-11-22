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
  vocabulary; the `gpu=true` node label stays as node documentation). The request is inline
  `spec.values` in each HelmRelease and is the whole pin: a GPU outage means those two pods are
  `Pending` (or worse, running against a dead device) until cp-1 returns. See *Planned stops and
  degraded operation* below — the switch built to avoid that was retired (ADR-0039).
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

1. `nvidia.com/gpu` becomes `0` (or, in the variant further down, stays `4` while nothing can
   allocate). Pods already running are **not** evicted — kubelet has no such path — so the two apps
   keep running against a dead device until somebody notices. A pod created in the meantime is the
   one that goes `Pending`: `0/3 nodes are available: 1 Insufficient nvidia.com/gpu, …`.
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

**Second variant (2026-11-14): the card can drop off the *host* bus while the guest still reports
it.** The guest then looks for all the world like a healthy one from the inside — `talosctl read
/proc/driver/nvidia/gpus/0000:01:00.0/information` still answers `Model: Tesla P4`, `/dev/nvidia0`
and `/dev/nvidia-caps/cap*` still exist — because that module had loaded while the device was still
there. The stale `/proc` entry is the trap: it reads as "GPU fine" while the kernel has nothing.
The only trustworthy check is on the host:

```bash
ssh root@pve.example.com 'lspci -nn | grep -i nvidia; ls -d /sys/bus/pci/devices/0000:01:00.0'
```

both empty = the function left the host's bus and the guest's `10de:1bb3` is QEMU's phantom. Guest
side, the equivalent is `talosctl -n 192.168.9.11 dmesg | grep -c 'load nvidia failed'` climbing
every few seconds, with `/proc/modules` reporting **no** nvidia module at all (symptom 3 above, but
now with the `/proc` entry present instead of absent — `dmesg` is the arbiter, not `/proc`).

**Trigger**: a hard reset of the VM while the driver owns the device (`qm reset`, PVE "Reset", host
reset). A graceful reboot does not do this. The 2026-11-14 drop needed no reset at all: the AER
stream above was already running, and it went from "raises errors" to "unreachable" on its own —
a guest reboot does not recover that, only the host-side rescan does.

**This is the shape nothing in the cluster watches any more.** The node stays `Ready` with
`allocatable` 4, `/proc` answers, and every metadata surface says healthy while nothing can run. The
CUDA canary that used to settle this question (`vectorAdd`, bounded by `activeDeadlineSeconds`) went
with the form switch it fed, so the only witnesses left are the DCGM series on the dashboard (they
keep reporting a device that answers *metadata* calls) and a failed encode. A real CUDA kernel is the
test: `kubectl -n gpu-operator get pods -o wide` for `nvidia-cuda-validator`'s
`cuda workload validation is successful`, or run one by hand (§ *Healthy state*). The device side of
the recovery is the runbook below — the app side is now "the pods stay put and misbehave".

## Recovery runbook

Needs root shell on the PVE host (`ssh root@pve.example.com`); the cluster side cannot reset a PCI
function.

**Rule that cost a cycle on 2026-11-07**: the device must be removed while VM 111 is **stopped**.
Removing/rescanning it underneath a running VM leaves the guest exactly as broken as before.

```bash
# 1. graceful stop — and make sure nothing (onboot, PVE HA, a human) starts the VM behind you
talosctl -n 192.168.9.11 shutdown
qm status 111                     # "status: stopped", re-check a few seconds later

# 2. pull the function off the host's bus and let the kernel re-enumerate it.
#    If `ls -d /sys/bus/pci/devices/0000:01:00.0` fails, the card already left the bus
#    and there is nothing to remove — the rescan alone brings it back (2026-11-14:
#    recovered this way, same 01:00.0 / iommugroup 13, no host reboot needed).
echo 1 > /sys/bus/pci/devices/0000:01:00.0/remove   # skip when the path is already gone
echo 1 > /sys/bus/pci/rescan                        # or just the root port: .../0000:00:01.0/rescan
lspci -nnks 01:00.0               # 10de:1bb3 + "Kernel driver in use: vfio-pci"; dmesg shows fresh BARs

# 3. start and verify
qm start 111
```

Verify from the cluster (allow ~1 minute for kubelet + device plugin):

```bash
kubectl get node home-cp-1 -o jsonpath='{.status.allocatable.nvidia\.com/gpu}'   # 4
talosctl -n 192.168.9.11 dmesg | grep NVRM    # "loading NVIDIA UNIX x86_64 Kernel Module 580.178.04"
kubectl -n gpu-operator get pods -o wide      # all four Running; nvidia-cuda-validator Completed
kubectl get pods -A --field-selector=status.phase=Pending   # empty, except transients below
```

`autosubs`' GPU Jobs sit `Pending` while no node offers `nvidia.com/gpu` and catch up when the
device returns — that is expected, not a stuck pod (`activeDeadlineSeconds` bounds each attempt).

`nvidia-cuda-validator` logging `cuda workload validation is successful` is the end-to-end proof: it
runs a real CUDA kernel, unlike `nvidia-smi -L` inside the dcgm-exporter pod (that container has no
device nodes, so "No devices found" there is expected and meaningless).

If `lspci`/rescan does not restore a *working* function (the driver falls off the bus again), only a
**host reboot** resets the device. That takes every VM on the NAS down with it — including the
TrueNAS storage every PersistentVolume sits on — so do it when no node is mid-upgrade and no PV
write is in flight. (When the registry ran on the NAS this also meant no node could pull an image
mid-reboot; images come from upstream now, ADR-0026.)

## Planned stops and degraded operation

**A planned stop of cp-1 means both GPU apps are `Pending` again. That is the accepted state** —
and it is why the form switch built for it was retired on 2026-11-22 (ADR-0039, #326) five days
after it landed: a CPU form needs somewhere to run, and it did not. Measured in the 2026-11-18 drill,
with cp-1 away cp-0 and cp-2 sat at **97 % of their memory *requests***; `immich-machine-learning`
(1200 Mi) went `Pending` with `2 Insufficient memory` on the CPU form, with the device request
already stripped. The writer could pick the form and not the room, so the switch traded one `Pending`
for another, and the `nvidia.com/gpu` request is now inline in both HelmReleases again.

What that means in practice:

- **jellyfin** and **immich machine-learning** are `Pending` for the length of the stop. kubelet never
  evicts a *running* pod, so during a **Guest Freeze** or a P4 fallen off the bus they instead keep
  talking to a dead device (`allocatable` is also stale in that branch — see below).
- **`allocatable` is the only signal left.** The CUDA canary that asked "can a GPU pod *do work*"
  went with the writer, so the 2026-11-14 variant (PCI function gone, device plugin still reporting
  healthy) is now silent until something else fails. "Healthy state" above is how a human checks.
- **No gauge, no alert, no mail.** `gpu_mode`, `gpu_mode_manual`, `gpu_mode_blind` and the
  `GPUMode*` alertnames ended with the component.
- The **database** half of the old pin is genuinely fixed and worth knowing: `pg-cluster` runs two
  instances with `podAntiAffinityType: required` (#294, #297), so a cp-1 stop promotes the standby
  (measured: ~90 s) and jellyfin can start on another node as soon as there is room for it.
- `autosubs`' on-demand GPU Jobs are unaffected: they stay `Pending` and catch up when the GPU
  returns (ADR-0004).


## Gotchas

- **The Pod stops for the whole stop, and that is the design.** Anything that looks like "why has
  jellyfin not moved to another node" during a cp-1 outage is answered by the `nvidia.com/gpu`
  request in its HelmRelease: a request only one machine can satisfy is a pin. Moving the app off the
  GPU is a `replicas: 0`-shaped decision somebody makes deliberately (ADR-0039), not something the
  cluster does on its own.
- Host `vfio-pci 0000:01:00.0: Relaying device request to user (#N)` is AER being relayed into the
  guest — one or two lines around a reset are noise, but **a steady stream is the early warning**. On
  2026-11-14 it had been firing every ~102 s (the counter climbs by 10 per line) for at least three
  days before the P4 dropped off the host bus. `dmesg -T | grep -c 'Relaying device request'` on pve;
  after a recovery the count should stop climbing (it did, once the function was rescanned).
  Likewise guest `NVRM: Attempting to remove device …` with a non-zero usage count is a
  module-unload attempt while the device is in use, not the failure itself.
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
- Consumers: `apps/jellyfin/helmrelease.yaml` and `apps/immich/helmrelease.yaml` — the inline
  `nvidia.com/gpu: 1` limit under `main` and `machine-learning` respectively is the pin, and the
  only thing that decides where those pods run.
- Degraded operation: *Planned stops and degraded operation* above — `Pending` until cp-1 returns.
  The retired mechanism, its canary and its alerts are ADR-0035 (superseded by ADR-0039).
