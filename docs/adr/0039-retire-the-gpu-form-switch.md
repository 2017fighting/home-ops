# The GPU form switch retired: the CPU form had nowhere to run

Status: **Accepted** (2026-11-22). Issue #326. Supersedes **ADR-0035**
(`infrastructure/gpu-mode/`, the GPU Form/CPU Form pair, the Runtime Mode Object and the
Availability Verdict) five days after it landed. ADR-0004 (the ephemeral subtitle job) is untouched,
and `docs/research/gpu-on-demand-fallback/FINDINGS.md` stays as the record of what the work
established — including the facts that outlive it.

## The problem

ADR-0035 exists for one premise, and it stated it plainly: a request only one machine can satisfy is
a pin, so when cp-1 cannot satisfy it both GPU apps go `Pending` and both services are down. The
mechanism's answer was the **CPU Form** — the same app with the request absent — selected by a
runtime writer from a verdict about the hardware.

The premise that failed is not the hardware but the **room**. Both answers end in the same place:

| state | GPU Form | CPU Form |
| --- | --- | --- |
| cp-1 healthy | runs on cp-1 | — |
| cp-1 gone, memory free | `Pending` forever | runs, degraded |
| cp-1 gone, memory tight | `Pending` forever | **`Pending`** |

The third row is the real cluster. Measured in the 2026-11-18 drill (`docs/gpu.md`, first run): with
cp-1 away, cp-0 and cp-2 sat at **97 % of their memory *requests***, and `immich-machine-learning`
(1200 Mi) went `Pending` with `2 Insufficient memory` — on the CPU form, with the GPU limit already
stripped. The writer could pick the form and not the room (that is the sentence
`docs/gpu.md` wrote down at the time, and it is the whole finding). So the mechanism traded one
`Pending` for another, and bought nothing during the only outage it was built for.

## The decision

**Retire it end to end, and put the pin back where it was.** The GPU request is inline
`spec.values` again in `apps/immich/helmrelease.yaml` (under `machine-learning`) and
`apps/jellyfin/helmrelease.yaml` (under `main`), which is exactly ADR-0035 D2's trap read backwards
— the trap only existed because there was a second object to disagree with. Nothing else says the
pin: the request is the pin, and `deps: gpu-operator` is how a row says it uses the device (#217).

Deleted:

- `infrastructure/gpu-mode/` — namespace, ServiceAccount + both Roles, judge/writer CronJob, CUDA
  canary CronJob, two VMRules, and the ~1,660-line program;
- `apps/<app>/gpu-modes.yaml` (both apps) and the `spec.valuesFrom` refs that read them;
- the `gpu-mode` row of the infra pivot, plus `mise run gpu-mode` and `mise run gpu-mode-test`, the
  contract suite in `validate.sh` and `scripts/tests/test_gpu_mode.py`;
- CONTEXT.md's four terms — **GPU Form**, **CPU Form**, **Availability Verdict**, **Runtime Mode
  Object** — collapsed into one retirement note.

Kept, because each outlived its reason:

- `strategy: Recreate` on jellyfin's `main` and immich's `machine-learning`. ADR-0035 added it for
  form switches, but the controllers mount RWO NFS PVCs (`config`/`cache`/`fonts`/`media`,
  `model-cache`), so a rollout is a Multi-Attach deadlock without it. The comment now gives that
  reason instead of the seam.
- `gpu-operator` (device plugin, DCGM exporter, GFD) — `deps: gpu-operator` still marks the two
  rows, and the DCGM series on the GPU dashboard are unaffected.
- `docs/gpu.md`'s hardware half: the passthrough, the "fallen off the bus" chain, the P4 rescan
  ordering rule and the recovery runbook. The mechanism half (the writer's timings, the three
  `GPUMode*` alerts, the staged first deploy, the drills) is cut, with ADR-0035 titled as the
  record of it.

## What the cluster looks like afterwards

**A GPU outage is again a `Pending` pod somebody has to notice.** That is the accepted cost, stated
rather than smoothed over:

- `jellyfin` and `immich-machine-learning` stay `Pending` (or keep talking to a dead device, since
  kubelet never evicts a running pod) for the length of a cp-1 stop, a **Guest Freeze**, or a P4
  fallen off the bus.
- **The active liveness proof goes with the writer.** The CUDA canary was the only thing that
  answered "can a GPU pod *do work*", and it was built because `allocatable` is the number that lies
  in exactly the branch that matters (a device plugin whose process lives keeps reporting healthy
  devices while kubelet believes it). With it gone, `allocatable` is the sole signal again, and
  `docs/gpu.md` "Healthy state" is a human running three commands. The 2026-11-14 variant (PCI
  function gone, plugin still up) would now go unnoticed until something else failed.
- No gauge, no alert, no mail: `gpu_mode`, `gpu_mode_manual`, `gpu_mode_blind` and the three
  alertnames end with the writer. There is nothing to silence in `vmalertmanager-config`, because the
  rules were declared in the component's own VMRules.

## Alternatives rejected

- **Keep the mechanism and raise the memory headroom until a CPU form fits** — rejected as the
  premise-inverted fix: it costs the cluster ~2.4 Gi of requests permanently (both GPU apps, twice)
  to make a degraded form schedulable during outages, and ADR-0036 was fought to reclaim 5 Gi of
  exactly that. The cheap version of the same idea is "move the apps", below.
- **Keep the switch, drop only the writer** (`valuesFrom` kept, mode object hand-edited) —
  rejected: it leaves a runtime-writable seam with no automation behind it and no author. The
  hand-edited object is ADR-0035 D6's lock without the evidence that made the lock meaningful, and
  the repo would carry a second way to shape an app's values for one throwaway use.
- **Keep the CPU forms and never request the GPU** (jellyfin as CPU transcode, immich-ML on CPU
  inference) — rejected: jellyfin's encoder choice never probes the device, so the CPU form means
  *every* transcode hard-fails (DirectPlay and remux are unaffected) — the capability is currently
  used. immich's ORT fallback would work, at a memory cost the same cluster cannot pay.
- **Keep the CUDA canary as a passive health probe** (a `GPUCudaCanaryFailing` alert with no
  consumer but an operator) — rejected as scope creep with a maintenance tail: one namespace, one
  CronJob, one image and one alert rule to answer a question nothing acts on. If the device's
  liveness should be watched again, the canary is one file to re-add, and ADR-0035's header says
  what it must ask.
- **Delete ADR-0035 and the research instead of superseding** — rejected: the mechanism's traps
  (the merge order that makes inline values un-deletable, the unlabelled `valuesFrom` source that
  silently queues a mode change, the force-delete deadlock, the taint conjunct) are the reusable
  part, and they cost nothing to keep as history. Precedent: ADR-0031 keeps its research.

## Consequences

- `docs/gpu.md` shrinks to the hardware runbook + the "planned stops are `Pending` again" note;
  CONTEXT.md loses four terms and gains a retirement entry; the pivot loses a row; `validate.sh`
  loses one contract leg (and its closing line says `audit + watchdog`).
- **Cluster cleanup is manual and ordered** (the pivot row carries both prune-disarm markers, so a
  row drop collects nothing): `flux delete kustomization gpu-mode -n flux-system` (its finalizer
  prunes the namespace and its objects) → delete the two `<app>-gpu-mode` ConfigMaps → reconcile
  both apps so the inline limit rolls them. Both pods restart once (~1-2 min each; jellyfin's
  `Recreate` means a short outage, which is why it is not done on a whim).
- The repo has **no runtime writer** again. If a future component needs one, ADR-0035's "Bounds on
  the writer, in one place" is still where to start — but the bar it sets (a debounced verdict over
  evidence a cluster cannot fake) is a bar, not a template.
- Anything that cited the form switch as precedent now cites the deletion: the `valuesFrom` seam and
  the mode object are no longer patterns this repo has, so "add a ConfigMap the writer owns" is no
  longer a supported move.
