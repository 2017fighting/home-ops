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
  vocabulary; the `gpu=true` node label stays as node documentation). Each has **two forms** —
  the request in `apps/<app>/gpu-modes.yaml`'s `gpu.yaml`, absent in `cpu.yaml` — and the writer in
  `infrastructure/gpu-mode/` decides which one is live, so neither app is `Pending` for the length
  of a GPU outage. See *Planned stops and degraded operation* below; the decision is ADR-0035.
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
   keep running against a dead device until the mode writer moves them to the CPU form (≈2 min,
   below). A pod created in the meantime is the one that goes `Pending`: `0/3 nodes are available:
   1 Insufficient nvidia.com/gpu, …`.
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

**This is the shape the CUDA canary exists for.** The node stays `Ready` with `allocatable` 4,
`/proc` answers, and every metadata surface says healthy while nothing can run. The canary is the
only thing that cannot be fooled: its `vectorAdd` either fails or is killed by
`activeDeadlineSeconds: 120`, and once the newest Job is no longer a success the verdict is `cpu` a
sample later and the mode follows a sample after that — so both apps move to the CPU form
(`GPUModeDegraded`) without any node ever reporting a problem. From there the app side is handled;
the device side is the recovery runbook below. (Designed, and the branch the canary was built for —
not yet produced on purpose: see the drill notes in *Planned stops and degraded operation*.)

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

One expected transient: a `gpu-cuda-canary` pod in `gpu-mode` is `Pending` for a few seconds every
minute while no node offers `nvidia.com/gpu` (it asks for a device and is bounded by
`activeDeadlineSeconds: 120`) — that is the judgement working, not a stuck pod. `autosubs`' GPU Jobs
also sit `Pending` until the device returns; both read as normal once the canary's newest Job
succeeds.

`nvidia-cuda-validator` logging `cuda workload validation is successful` is the end-to-end proof: it
runs a real CUDA kernel, unlike `nvidia-smi -L` inside the dcgm-exporter pod (that container has no
device nodes, so "No devices found" there is expected and meaningless).

If `lspci`/rescan does not restore a *working* function (the driver falls off the bus again), only a
**host reboot** resets the device. That takes every VM on the NAS down with it — including the
TrueNAS storage every PersistentVolume sits on — so do it when no node is mid-upgrade and no PV
write is in flight. (When the registry ran on the NAS this also meant no node could pull an image
mid-reboot; images come from upstream now, ADR-0026.)

## Planned stops and degraded operation

A GPU outage no longer needs an operator: `infrastructure/gpu-mode/` (ADR-0035) judges once a
minute whether a pod requesting `nvidia.com/gpu` could run *and* do work, debounces that into a mode,
and writes the mode into the `<app>-gpu-mode` ConfigMap that both HelmReleases read through
`spec.valuesFrom`. What it changes for you is not whether the services are up, but what they can do
while the GPU is away.

**The database used to be the harder pin, and it no longer is.** Until 2026-11-18 `pg-cluster` had one
instance and it happened to live on cp-1, so a planned stop of that node took jellyfin down no matter
which form the writer picked — the CPU-form pod crash-looped on `Failed to connect to
10.109.91.18:5432`. It now runs **two** instances with `podAntiAffinityType: required` (#294, #297),
so the same drill promotes the standby instead: measured in the second run below, primary
`pg-cluster-1` → `pg-cluster-2` in **~90 s**, and jellyfin's CPU form then came up on cp-0 and answered
`/health` 200. The group holds seven application databases (authelia, gitea, grafana, homarr, immich,
jellyfin, lldap), which is why that was worth two instances rather than a runbook line.

**The other half is capacity, and it is not solved.** With cp-1 gone, cp-0 and cp-2 were at 97 % of
their memory *requests*; `immich-machine-learning` (1200 Mi) sat `Pending` with
`2 Insufficient memory` until cp-1 returned. A CPU form needs somewhere to run — the writer can pick
the form, not the room.

**Order of events, and how long each takes**

1. Every minute: the judge reads the nodes and the newest **finished** CUDA canary Job, and forms the
   verdict — `Ready` ∧ `allocatable[nvidia.com/gpu] > 0` ∧ not cordoned ∧ no blocking taint ∧ the
   canary succeeded (a `NoSchedule`/`NoExecute` taint is a refusal from kubelet, exactly like a
   cordon: #295). One
   bad sample changes nothing yet.
2. **≈2 minutes** (2 consecutive samples) with no usable GPU: both mode objects flip to the CPU
   form. helm-controller sees the referenced ConfigMap change and rolls each release (`Recreate`, so
   the old pod goes first — the RWO PVCs are shared by both forms).
3. On that same declaring sample, any pod of these two apps still bound to a `NotReady` node is
   force-deleted (`--grace-period=0`). That is the #175 deadlock: a frozen-node pod never goes away
   on its own, and `Recreate` cannot start while it holds the PVC. Once per declaration, recorded as
   `gpu_mode_forced_delete` and as a `FORCED DELETE` line in that run's log (grep it) — not as a
   mail. A *bootstrap* run (no ledger yet) never deletes: the trigger is a declaration with the
   debounce's evidence behind it, never one raw sample.
4. Both apps come up on the CPU form wherever there is capacity, within a rollout or two.
5. On the way back: one successful canary is **not** enough. The mode returns to the GPU form only
   after the GPU has been *continuously* usable for **10 minutes**; then the release rolls back and
   `nvidia.com/gpu` is visible on the pod's limits again.

**What the CPU form actually does** — accepted, not smoothed over (spec #285 decision 9):

- **jellyfin**: DirectPlay and remuxing are unaffected; **every transcode attempt hard-fails**. Its
  encoder is chosen from "was ffmpeg built with `h264_nvenc`", not from probing the device, and
  `encoding.xml` still says NVENC — nothing rewrites it, on purpose. Nothing to fix: this is the
  form.
- **immich machine-learning**: real CPU inference — slower, correct. The CUDA image falls back to
  `CPUExecutionProvider` on its own, so there is no second image. Watch the **first** CPU start: the
  startup budget is 60 × 10 s for the first model load, and a CPU load can overrun it (the pod then
  restart-loops rather than serving). If it does, the knob is a `probes` body in `cpu.yaml` — that is
  what the per-form override is for.
- **`autosubs` GPU jobs**: untouched and out of scope; they stay `Pending` and catch up when the GPU
  returns.

**The three alertnames, one by one** (all on the existing mail route; `send_resolved: true`,
`repeat_interval: 12h`)

| alert | expr / `for` | what it means |
| --- | --- | --- |
| `GPUModeDegraded` | `gpu_mode == 0`, 2m | the transition: this app is on the CPU form. Fires once per edge and resolves on the way back. The series is per app and the route groups by `alertname, namespace, severity`, so one round trip is **two firing and two resolved mails** |
| `GPUModeCPUPersists` | `gpu_mode == 0`, 30m | "it is still true" — the escalation. Correct and expected for a planned stop; for anything else it says nothing is coming back on its own |
| `GPUModeBlind` | `gpu_mode_blind == 1`, 3m | the judge cannot read the cluster, so it wrote nothing and moved nothing. The forms are unchanged and *unknown-to-be-right* |

Two questions that used to be alertnames are **gauges and a log line** now, by decision (ADR-0035
D12): a lock is something a human set at a keyboard, and a force-delete happens on the run that also
mailed `GPUModeDegraded`. Read them instead of waiting for a mail:

```bash
# the two gauges are in VMSingle (vmui/Grafana), not in the mailbox:
#   gpu_mode_manual{{app=~".+"}} == 1        # a human is holding the mode (per app)
#   gpu_mode_forced_delete{{app=~".+"}}      # set for the one run that deleted a pod
# and that run's log says it outright, with a marker worth grepping:
kubectl -n gpu-mode logs job/$(kubectl -n gpu-mode get jobs --sort-by=.metadata.creationTimestamp \
  -o jsonpath='{.items[-1:].metadata.name}') | grep 'FORCED DELETE'
```

**A writer that never runs is not alerted, and that is deliberate.** A suspended or crash-looping
CronJob pushes nothing, so no rule over a pushed series can see it — and a planned `flux suspend`
produces exactly that state (below). A dead CronJob is a Flux-managed object in trouble, which is
where to look: `kubectl -n gpu-mode get cronjob,jobs`, `flux get kustomizations`.

**Two of them can mail for one incident, and that is the design.** A stop that lasts: `GPUModeDegraded`
(the edge), then `GPUModeCPUPersists` half an hour later (a different question — "still true"). How to
quieten it: for a planned stop the two are the expected pair, so either accept them or add an
alertmanager silence for the known window. `GPUModeBlind` means "nobody is looking", and is answered
by reading the judge's log, not by a silence.

**Forcing a mode, and looking at it**

```bash
mise run gpu-mode                    # one read-only pass from a laptop: the sample, the mode it
                                     # would write, and what it would do. Exit 0 = gpu, 1 = cpu
                                     # (reason on stderr), 2 = could not look. WRITES NOTHING.
mise run gpu-mode -- cpu             # LOCK both apps on the CPU form: writes the form's BODY
                                     # and reason=manual, so the gauge and the mail describe the
                                     # form the pods are actually running. Mutates the cluster.
mise run gpu-mode -- gpu             # ... or hold the GPU form (a pinned app on a dead node is
                                     # Pending, which is what you asked for)
mise run gpu-mode -- auto            # release the lock (reason only); the next run (≤1 min)
                                     # converges the body
```

`--write` is the CronJob's flag and the local run does not have it: a laptop must never be a second
writer for an object a CronJob owns. It exists as a deliberate second-writer escape hatch for a drill
(`mise run gpu-mode -- --write`) — the CronJob's `concurrencyPolicy: Forbid` protects the pod from
itself, not the object from two operators. Neither drill below needs it: A is a real outage, B bends
the canary's evidence, and the interface for *holding* a form on purpose is the lock.

```bash
# what the judge decided, and why: the debounce ledger (declared mode, both streaks, cleanup guard)
kubectl -n gpu-mode get cm gpu-mode-state -o jsonpath='{.data.state\.json}'
# what each app is on, and the evidence behind it (verdict / reason / since / samples)
kubectl -n jellyfin get cm jellyfin-gpu-mode -o jsonpath='{.metadata.annotations}'
kubectl -n immich   get cm immich-gpu-mode   -o jsonpath='{.metadata.annotations}'
# the form itself: the GPU form adds the limit, the CPU form is an empty body
kubectl -n jellyfin get cm jellyfin-gpu-mode -o jsonpath='{.data.values\.yaml}'
# what the pod is actually running: the limit is the pin, so its absence IS CPU mode
kubectl -n jellyfin get deploy jellyfin -o jsonpath='{.spec.template.spec.containers[0].resources.limits}'
kubectl -n immich get deploy immich-machine-learning -o jsonpath='{.spec.template.spec.containers[0].resources.limits}'
# the run that decided it (exit 1 = cpu, exit 2 = could not look/write — nothing moved)
kubectl -n gpu-mode logs job/$(kubectl -n gpu-mode get jobs --sort-by=.metadata.creationTimestamp \
  -o jsonpath='{.items[-1:].metadata.name}')
```

`samples` on those annotations is the number of samples the *declared* mode rests on (2 for a
degrade, the failback streak for a return, 1 for a first run, 0 when the mode was adopted from what a
human had already written). It is not a counter that ticks: that is what keeps a steady cluster
write-free, and a value of 2 that stays 2 for an hour is the normal state, not a stalled judge (for a
judge that stopped running at all, read the CronJob's status — no alert covers it, see above).

**A note on the judge's exit code.** It follows the SAMPLE, not the effective mode: a cluster locked
to `cpu` with a perfectly good GPU still exits `1`, and a genuinely degraded cluster fails that Job
every single minute (that is what makes `kubectl -n gpu-mode get jobs` a readable history, and why
only two failures are kept). Exit `1` is a finding, never a malfunction. The history is an hour
deep, not forever: `ttlSecondsAfterFinished: 3600` reaps finished Jobs, because the built-in
`KubeJobFailed` rule pages on `kube_job_failed > 0` and its window is the failed Job's own lifetime
(`for: 15m` since the chart's rule sync, absent on 2026-11-19 when the measurement below was taken) —
the last two failures of a recovered incident would otherwise page for a day-plus (measured
2026-11-19: 31 h, on the two disk-pressure verdicts of a cluster that had been healthy since 01:30Z).
The freeze watchdog's namespace is separately silenced for this alert in `vmalertmanager-config`
(that component fails its Job on purpose); gpu-mode is not, because here a failure IS the verdict.

### First deploy: staged, because the merge and the deploy are not the same moment

All four tickets land in one merge, and the writer is part of it, so there is no "dry" version in git
to watch first. The staging lever is Flux itself, one suspension plus manual runs — which is what
replaces the spec's delivery steps 1–3 (objects write-only → a hand-written mode test → open the
write path), three separate merges this one merge cannot reproduce.

```bash
# 1. Keep the component's objects off the cluster: suspend the Kustomization. The root sync creates
#    it (the `gpu-mode` row of the infra pivot) when the merge lands, so do this as the first thing
#    after the merge — and if the Kustomization is already there from an earlier attempt, before it.
flux suspend kustomization gpu-mode
flux get kustomizations | grep gpu-mode        # want: Suspended True, Ready False

# 2. Let the app side reconcile: the two HelmReleases gain their `valuesFrom` ref and `Recreate`.
#    Both apps are on the CPU form at that point, so nothing rolls and nothing is `Pending`.
flux reconcile kustomization jellyfin && flux reconcile kustomization immich
kubectl -n jellyfin get pods -w   # expect: no restart
kubectl -n immich get pods -w

# 3. Now run the writer by hand, a few times, and watch the three things the offline pass cannot:
#    the ledger, the log line, and (once) the mail.
mise run gpu-mode -- --write          # the CronJob's own flag, on purpose
kubectl -n gpu-mode get cm gpu-mode-state -o jsonpath='{.data.state\.json}'
kubectl -n jellyfin get cm jellyfin-gpu-mode -o jsonpath='{.metadata.annotations}{"\n"}{.data.values\.yaml}'
kubectl -n jellyfin get pods           # a form change must roll: `Recreate`, limit gone

# 4. Hand the keys back. Every minute from here on is the CronJob's run, not yours.
flux resume kustomization gpu-mode
```

One caveat worth checking rather than assuming: a suspend that loses the race to the first reconcile
lets the CronJob run once, and one run of a healthy cluster writes the GPU form. That is not dangerous,
but it is the opposite of staging — so confirm `Suspended True` before you go on, and if a Job did run,
read what it wrote (`kubectl -n <app> get cm <app>-gpu-mode -o yaml`) before continuing.

While the Kustomization is suspended the component publishes **nothing** — no verdict, no mode, no
mail — so the two apps stay on the CPU form (the `valuesFrom` ref is `optional: true`, and that is
what "absent means CPU" is for) for the whole window. That is the window the manual runs exist for:
they are the only writer, and they write by hand what the CronJob would have written. Resume it
promptly and re-run `mise run gpu-mode` (read-only) to see what it now judges.

### Drill: prove the whole path

Two drills, and they prove different halves. **A** is the real thing on the real hardware. **B** is
the one nobody can arrange with the hardware, so it is arranged by taking the canary's evidence away —
and it is the drill that proves the verdict does not trust `allocatable`.

**A — the planned stop (~15 min, plus the return)**

Do it in a quiet window: this rolls both apps onto the CPU form, and jellyfin cannot transcode while
it lasts.

```bash
qm status 111                       # on pve.example.com: "status: stopped" before anything else
talosctl -n 192.168.9.11 shutdown   # the graceful stop; the device is only resettable while the VM
                                    # is stopped (the ordering rule in the recovery runbook)
kubectl get pods -n jellyfin -w     # a second terminal
kubectl get pods -n immich -w
```

A graceful stop leaves `home-cp-1` `NotReady` with the old pods still bound to it, so this drill also
exercises step 3's force-delete — the #175 line, observed without needing a freeze. Return with
`qm start 111` and the recovery runbook above.

**B — the canary conjunct, with the hardware healthy (~15 min)**

You cannot do this by "suspending the canary for one sample", which is what the spec originally said:
the verdict reads the newest **finished** Job and holds a success for up to 5 minutes
(`CANARY_MAX_AGE_SECONDS`), so one missed sample changes nothing, and the canary succeeds within
seconds of the next run anyway. Either take the evidence away completely — suspend the canary *and*
delete its finished Jobs — or shorten the window so a success is stale by the time it is read:

```bash
# one command, and reversible: any success older than 1 s is not evidence
kubectl -n gpu-mode set env cronjob/gpu-mode CANARY_MAX_AGE_SECONDS=1
# (alternative, no env touched: kubectl -n gpu-mode patch cronjob gpu-cuda-canary \
#    -p '{"spec":{"suspend":true}}'  then  kubectl -n gpu-mode get jobs -o name \
#    | grep gpu-cuda-canary | xargs -r kubectl -n gpu-mode delete)
kubectl -n gpu-mode logs -f job/...     # the next run: verdict cpu, allocatable still 4
```

The state you are producing is exactly fact 4 of the spec: `allocatable` 4, the device plugin alive
and reporting, and no kernel proving anything. Expect the same ~2-minute degrade. Note that the mode
cannot fail back while the window is 1 s (every sample reads as stale), so undo it to return:

```bash
kubectl -n gpu-mode set env cronjob/gpu-mode CANARY_MAX_AGE_SECONDS-   # removes it
# or simply wait: Flux reconciles this Kustomization every hour and reverts the patch
```

Both drills are cluster-side and reversible. **Not drilled, and not to be implied as proven**: the
hardware branch behind drill B — a PCI function that leaves the *host* bus while the device plugin's
process stays alive (`docs/gpu.md`'s 2026-11-14 variant). Reproducing it needs a host-side unbind and
the rescan recovery above, in a maintenance window nobody has spent yet; the canary is why that
branch cannot pass silently, not evidence that it has been seen.

**Fill this in on the way through** (it is the only timeline this repo will ever have for the path):

| what | expected | measured | notes |
| --- | --- | --- | --- |
| VM 111 stopped / drill B's window shortened | t+0 | **2026-11-18 10:00:34**, `talosctl -n 192.168.9.11 shutdown` (drill A) | graceful stop; Talos **cordoned** the node on the way out (`unschedulable: true`) and cleared the cordon itself on boot — a cordoned node offers no GPU to the verdict, so this matters |
| first sample with `verdict=cpu` | ≤ t+1 min | **t+0:28** (10:01:02) | canary had no finished Job: `node=Ready, allocatable=4` beside `canary=unproven`. `allocatable` did **not** flip until 10:04:44 — fact 4, seen live |
| mode flips to `cpu` (2nd consecutive sample) | ≈ t+2 min | **t+0:28** — same run, because the ledger already carried one cpu sample from the bootstrap minute | `since=2026-11-18T02:01:02Z` on both mode objects |
| pods of both apps `Running` on the CPU form | ≤ t+5 min | **never for jellyfin; immich-ml stuck in image pull** | two findings, both filed: the mode object was written but helm-controller never reconciled (**no watch label** — fixed, #293), and `pg-cluster` is single-instance on cp-1, so jellyfin cannot start anywhere while cp-1 is down (#294) |
| `nvidia.com/gpu` gone from the pod's limits | with the rollout | **10:10:55** (after the manual `requestedAt` nudge) | the nudge is what #293 removed the need for |
| `FORCED DELETE` lines, if pods were still bound | on the declaring sample | **yes** — old pods vanished at 10:01:18, `cleanup_since=02:01:02Z` in the ledger | one shot per declaration, as designed |
| `GPUModeDegraded` mails | t+~4 min (2m `for:`) | not verified from a mailbox in this session | gauge `gpu_mode=0` recorded; the route is vmalert → alertmanager |
| GPU usable again (`allocatable` 4 + canary success) | t_return | **t_return+1 min** (10:27:03, allocatable 4 at 10:27:02) | |
| mode returns to `gpu` | ≥ t_return + 10 min | **10:38:07** (t_return+11 min; streak hit 10 at 10:36:18 and the next run wrote it) | helm-controller reconciled **in the same second** (10:38:03 → 10:38:03) once the watch label was in place |
| `GPUModeDegraded` resolved mails | with the return | not verified from a mailbox | |
| **second run, 11:13–11:35 (the #297 verification)** | | | |
| `talosctl shutdown` on cp-1 while it held the **database** primary | t+0 | **11:13:08** | primary was `pg-cluster-1` |
| CNPG promotes the standby | ≤ 2 min | **~11:14:45** (≈90 s): `currentPrimary=pg-cluster-2`, `Cluster in healthy state`, rw endpoint ready | one instance would have waited forever — that was #294 |
| jellyfin's CPU form comes up (DB now reachable) | ≤ t+5 min | **11:16 on cp-0, `nvidia.com/gpu` absent, `/health` 200** | the form the first run could not prove |
| immich-ml CPU form | ≤ t+5 min | **`Pending`: `2 Insufficient memory`** (cp-0/cp-2 at 97 % of requests) | capacity, not the writer |
| GPU usable again after the VM restart | t_return | 11:23:34 (`allocatable=4`) | the node came back **uncordoned** |
| mode returns to `gpu` | ≥ t_return + 10 min | **11:35:15**, 10 continuous minutes exactly | both apps back on cp-1 with `nvidia.com/gpu: 1` |
| GPU form running again | 1–2 min after the flip | **jellyfin 10:39:35 on cp-1, `nvidia.com/gpu: 1`, `/health` 200**; immich-ml 10:45 blocked by a **`disk-pressure` taint** cp-1 carried for 6 min after boot (kubelet reclaim; it cleared itself) | #295: the verdict counts a disk-pressure-tainted node as offering, so a canary that cannot schedule is the only thing that noticed |

## Gotchas

- **The mode object must carry `reconcile.fluxcd.io/watch: Enabled`, or nothing happens.**
  helm-controller's `valuesFrom` watch is filtered by `--watch-configs-label-selector`, which defaults
  to that label, so an unlabelled source is never enqueued: the mode flips, the object looks right,
  and the Deployment keeps its old form until the HelmRelease's 30-minute interval. The writer sets it
  (`WATCH_LABELS`) and repairs it as drift; if you ever create or patch `*-gpu-mode` by hand, add it.
  Diagnose with `kubectl -n <app> get cm <app>-gpu-mode -o jsonpath='{.metadata.labels}'` and
  `kubectl -n flux-system logs deploy/helm-controller --since=5m | grep -i <app>`.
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
- Consumers: `apps/jellyfin/gpu-modes.yaml` and `apps/immich/gpu-modes.yaml` — the two forms, and the
  only place either app's `nvidia.com/gpu` limit appears. The HelmReleases no longer carry the pin;
  they carry `spec.valuesFrom` pointing at the runtime `<app>-gpu-mode`.
- Degraded operation: `infrastructure/gpu-mode/` (judge + CUDA canary + writer, ADR-0035), and
  *Planned stops and degraded operation* above.
