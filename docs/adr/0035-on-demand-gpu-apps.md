# On-demand GPU apps: git declares both forms, one runtime writer picks one

Status: **Accepted** (2026-11-17). The record of what #286, #287 and #288 landed (merges
`5111b41`, `6c00d56`, `336b346`) against the #285 spec. `infrastructure/gpu-mode/` is the
implementation and its program header is the operational detail; this ADR argues the choices and
names the bounds. It is the repo's **first runtime writer**, which is why most of what follows is
about what the writer may not do rather than about what it computes. The operator's half is
[`docs/gpu.md`](../gpu.md).

## The problem

`jellyfin` (NVENC) and `immich`'s machine-learning (CUDA) ask for `nvidia.com/gpu`, and that
request is the whole scheduling mechanism here: one Tesla P4, on cp-1, time-sliced ×4
([`docs/gpu.md`](../gpu.md), #217). A request only one machine can satisfy is a pin, so when cp-1
cannot satisfy it both pods are unschedulable and both services are down for as long as it lasts.
Three recorded shapes produce that, and they are three different problems:

| shape | what the cluster shows | why it is the hard one |
| --- | --- | --- |
| planned stop of VM 111 | the node goes away | a human knows in advance and is present |
| the #175 guest freeze | the node OBJECT survives; `Ready` eventually flips, `allocatable` still 4 | nothing inside the guest can act, and the stale number reads as health |
| the P4 falls off the bus | `allocatable` 0 — or, in the branch that motivated the canary, still 4 while nothing can allocate | nobody is watching, and the metadata can lie |

So the goal is narrow: both apps should run their no-GPU form wherever there is capacity, and come
back when the device does. Not "high availability" — there is one GPU and one machine, and this
does not change that.

## The decision

**D1 — A GPU app is a PAIR of value bodies, and git declares both.** `apps/<app>/gpu-modes.yaml` is
an ordinary ConfigMap (`<app>-gpu-modes`) with two keys, `gpu.yaml` and `cpu.yaml`, applied by the
app's own Kustomization — app dirs are plain build roots, so nothing new was needed to deliver it.
The forms are chart values, not manifests: oxfmt, `scripts/lint.py` and Renovate all still see them,
which is most of the reason they are in git at all. The CPU form is `""` — empty is the form,
because the app's inline values already ARE the no-GPU shape, and "the override adds nothing" is
exactly what a missing device request means.

**D2 — `spec.valuesFrom` is the seam, and the pin had to leave inline values.** helm-controller
merges `valuesFrom` refs first and inline `spec.values` last, and inline values cannot be overridden
or deleted (fact 3 of #285; `chartutil` in fluxcd/pkg, verified against the live CRD). An
`nvidia.com/gpu` written inline would therefore follow the app into CPU mode and pin it back to
cp-1 — the failure the whole change exists to prevent. The pin now appears in exactly one place per
app: `gpu.yaml`. `optional: true` on the ref is load-bearing, not defensive: the runtime object may
not exist yet, and absent must mean CPU form rather than a reconcile error.

**D3 — One writer, one object per app, and the declaration side is never written.** The writer is
one stdlib-Python CronJob (`*/1`, `concurrencyPolicy: Forbid`, `backoffLimit: 0`) that copies the
selected key's body verbatim into `data["values.yaml"]` of the SINGULAR `<app>-gpu-mode` in the
app's namespace, plus four annotations (`verdict`, `reason`, `since`, `samples`). The plural object
is read-only to it, no manifest for the singular object may exist in git (a manifest would give the
object two writers and let Flux prune the CronJob's copy — a contract test asserts this), no inline
values, no object outside `gpu-mode`/`jellyfin`/`immich`, no Secrets, and no `update`/`delete` on
ConfigMaps anywhere. helm-controller rolls the release off the ConfigMap content; the writer never
touches the release itself.

**D4 — A sample is not a mode; both edges are debounced.** The verdict is one sentence with four
conjuncts — `Ready` ∧ `allocatable[nvidia.com/gpu] > 0` ∧ not cordoned ∧ the latest CUDA canary
succeeded — and it is only a sample. Degrade after 2 consecutive samples without a usable GPU
(≈2 min at the */1 schedule); fail back only after the GPU has been CONTINUOUSLY usable for 10
minutes. Both directions, because one restart of a media server is a cost a single odd sample must
not be able to pay, and a 20-second canary success must not put the apps back on a form they are
about to lose. The state that makes this possible is one ConfigMap (`gpu-mode-state`, key
`state.json`) in the component's own namespace — not a PVC (losing it costs one debounce window: a
missing or unparsable ledger is re-seeded from the modes the apps are already running, never a
flip), and not the app-facing objects (a human is explicitly allowed to hand-edit those, so a
ledger living there would be reset by the very thing it must survive).

**D5 — Cannot judge means do nothing.** Every read the run needs happens before the first write; any
failure aborts with the blind gauge and exit 2, touching nothing. A degrade restarts a service, and
one apiserver hiccup must not be able to do that. A blind run publishes `gpu_mode_blind 1` and
NOTHING else — a `gpu_available` or `gpu_mode` written by a run that could not look would be a claim
about a cluster nobody looked at, indistinguishable from a real one.

**D6 — The manual lock is the one place a human may disagree, and it is loud.** `mise run gpu-mode
-- gpu|cpu` sets `reason=manual` on both objects; `-- auto` clears it. While locked the writer
reports the disagreement and writes nothing (the ledger keeps tracking reality, so releasing
converges on the next run without a fresh 10-minute window), and `GPUModeManualLock` repeats every
12h rather than once — a lock nobody remembers is the failure this alert exists for.

**D7 — The #175 deadlock, broken once, on the declaring sample only.** A naive `Recreate` deadlocks
in the freeze shape: the old pod is still `Running` on a node that will never run anything again, it
holds the RWO PVC, and the CPU form cannot start. So the sample that DECLARES the degrade
force-deletes (`gracePeriodSeconds=0`) these two apps' pods bound to a node this run saw
`NotReady` — and only those, because the selection in `stuck_pods()` is the safety property: a pod
on a `Ready` node is unreachable by construction, not by review. The ledger records
`cleanup_since=<that declaration>` BEFORE the deletion, so a retry, replay or interrupted run cannot
fire it twice. A deletion that fails is therefore not retried: the acceptance case is "the old pods
are gone", and firing again at a live pod is the worse error.

**D8 — The two forms must never overlap.** Both apps mount RWO NFS PVCs, so a mode switch deletes
before it creates: `strategy: Recreate` on both Deployments. app-template already defaults to it;
the line is spelled out so a chart default flip cannot quietly turn a mode switch into a
Multi-Attach deadlock.

**D9 — "Degrade" means something different per app, and we say so instead of smoothing it.** immich
is a real CPU fallback: `release-cuda` runs on a CPU-only node (ONNX Runtime falls back once,
`CUDA failure 35` → `CPUExecutionProvider`; `MACHINE_LEARNING_DEVICE` no longer exists in 3.x), so
the CPU form needs no second image, no second digest, and nothing but the absent limit. Inference
just gets slower. jellyfin has no runtime software fallback — the encoder is chosen from "was ffmpeg
compiled with `h264_nvenc`", not from probing `/dev/nvidia` — so its CPU form is DirectPlay only and
every TRANSCODE attempt hard-fails. We do not touch its NVENC settings and we do not pretend to
transcode (decision 9 of #285).

**D10 — The pivot row depends on `gpu-operator` only, never on the app Kustomizations.** A GPU app
cannot be healthy without cp-1, so `deps:` on `jellyfin`/`immich` would make the writer wait for the
two apps to become healthy exactly when they cannot be — the one moment it is needed. The cost is
paid on a fresh bootstrap instead: the row's `Role`/`RoleBinding` in `jellyfin` and `immich` may
apply before those namespaces exist, and they self-heal on the pivot template's `retryInterval: 10s`
once the app Kustomizations have landed. `wait: false` for the same family of reasons: a CronJob has
no ready condition, and a broken judge must never gate the chain.

**D11 — `samples` is evidence, not a counter.** The annotation carries the number of samples the
DECLARED mode rests on (2 for a degrade, the failback streak for a return, 1 for a first run, 0 when
the mode was adopted from what a human had already written). A counter that ticked every minute would
make every run a write and destroy the idempotency the contract tests pin: in both steady states the
canonical ledger is all-zero streaks, so a quiet cluster produces zero writes.

## Considered options

**Kyverno (or any admission-time policy).** The obvious-looking lever, and wrong three times over.
(1) Node admission is weakest exactly when a node is failing: a policy is consulted when an object is
CREATED, and nothing is created when a node dies — the trigger would have to be a `mutate existing`
background rescan (default `backgroundScanInterval: 1h`), whose subject is the Deployment's pod
template. (2) That rescan then fights the app's own reconcile (`interval: 30m` on both
HelmReleases): each side reverts the other, so the form would flap on a timer rather than follow
evidence. And a debounce is state: any Kyverno-shaped version of decision 2 would itself be a
ConfigMap a policy patches — the object we built, with a policy engine in front of it — while the
timer that drove it would still be the background scan, not the evidence. (3) It still cannot answer
the question D4 asks: Kyverno would read `allocatable`, which is precisely the number that lies in
the branch that motivated the canary. The only stable version of this rule is "write an object Flux
does not own, from a process that holds a debounce" — which is what was built — so adopting Kyverno
would mean adding a policy engine, its CRDs, its version pin and its failure mode (a mutating webhook
in the path of every pod creation cluster-wide) to express one rule that the engine cannot express
correctly anyway.

**KEDA.** KEDA owns replicas, not "does this pod need a device": the CPU form still runs exactly one
replica, so the only shape KEDA can express is `replicas: 0` — a scale-to-zero, which is the service
being DOWN, not degraded. And it would write `spec.replicas` on the same Deployment the chart owns,
the classic two-writer conflict resolved by whoever reconciles last (Flux, every 30 min). Its scaler
would have to be a Prometheus query over `gpu_available` — i.e. strictly downstream of the series
this writer already pushes.

**A manual `mise` flip.** This is what the repo had, and it covers exactly one of the three shapes:
the planned stop, where a human knows in advance and is at a keyboard. It covers neither of the two
cases that motivated the work — the #175 freeze (the old pod must be force-deleted before
`Recreate` can start, which a ConfigMap edit cannot do) nor the P4 falling off the bus (nobody is
watching: a new pod goes `Pending`, a running one keeps talking to a dead device, and both stay that
way until someone notices). It also needs the same human to be present to flip back. The command
survives as the manual override (D6) and as the local transport of the same judgement, not as the
mechanism.

**jellyfin software transcode, so the CPU form is a working transcode.** Rejected for now, and the
numbers belong here so nobody re-derives them: 1080p30 H.264→H.264 with jellyfin's default preset
(`veryfast`) runs at **≈2.75× realtime on 4 vCPUs** (83 fps, measured on a 4-vCPU machine against a
synthetic 8 Mbps source — 1.46× at `medium`; not measured on a cp-* node, and 4K / HDR tone-mapping /
subtitle burn-in eat the margin). It is not cheap even at that price, because the switch is not a
value: `encoding.xml` lives on the `config` PVC and is unreachable from HelmRelease values, so
turning hardware encoding off means an initContainer rewriting a shared XML on the PVC (a second
writer to a file another process owns, on every start) or a second config PVC (a second jellyfin
config to keep in sync, and the no-longer-shared state that the substrate work exists to avoid).
DirectPlay — the way this household actually watches — is unaffected either way, so the option buys
transcoding only, and it stays documented rather than done.

**Make the GPU redundant / move the apps.** Out of scope and out of hardware: one P4, one machine.
This is also the retirement condition (below).

## What a future reader would otherwise break

1. **Putting `nvidia.com/gpu` back into inline `spec.values`** (D2). It compiles, applies, and
   silently disables the CPU form — the app then stays `Pending` through every outage, with the mode
   object cheerfully saying `cpu`.
2. **Declaring the singular `<app>-gpu-mode` in git**, "so the first deploy has a mode". Two writers:
   Flux applies and prunes, the CronJob patches, and the loser is whichever reconciled second.
3. **Making the plural `<app>-gpu-modes` a write target** ("then the writer owns the whole thing").
   The forms' text would leave git, and with it oxfmt, lint and Renovate.
4. **"Fixing" jellyfin's CPU form** by rewriting `encoding.xml` or swapping the image (D9). That is
   the rejected alternative above, and half of it leaves a shared file two owners.
5. **Dropping the CUDA canary because `allocatable` already answers it.** Fact 4: the device plugin
   keeps reporting its devices healthy while its process lives, and kubelet believes it. `allocatable`
   is the number that lies in the one branch nothing else catches.
6. **Adding `deps:` on the app Kustomizations to the pivot row** (D10) — a bootstrap deadlock that
   reproduces exactly when the GPU is away.
7. **Tuning the debounce to "one sample"** (D4). Every canary blip, every ledger re-seed, every
   momentary apiserver hiccup would then restart a media server; `samples` and the failback window
   are the whole protection.
8. **Reading `samples` as a counter** (D11), or "fixing" it to tick: that makes every run a write and
   breaks the idempotency the tests assert.
9. **Dropping `strategy: Recreate`** (D8) because the chart defaults to it. That default is the
   reason it is written down.
10. **Reading exit code 1 as "the writer failed".** It is the audit family's contract and follows the
    SAMPLE, not the effective mode: a cluster locked to `cpu` with a perfectly good GPU still exits
    1, and a degraded cluster fails this Job every minute on purpose (that is why
    `failedJobsHistoryLimit` is 2, not 20).

## Bounds on the writer, in one place

One object per app, in that app's namespace; only `data["values.yaml"]` and four annotations, only by
merge patch; the git-declared plural object is read-only; the pin never lives in inline values (D2)
and no manifest for the runtime object exists; blind means no action; the ledger is one ConfigMap in
the component's own namespace; the only delete in the component is a pod of these two apps bound to
a node this run saw `NotReady`, once per declaration; `--write` is an explicit flag, so a laptop run
reports and never writes (it exists as the deliberate second-writer escape hatch for a drill — the
CronJob's `concurrencyPolicy: Forbid` protects the pod from itself, not the object from two
operators). RBAC is the same list read back: three `List` reads (nodes, the canary's Jobs, its pods),
`get` on `gpu-mode-state` and on each app's two objects, `patch` on the singular ones only, the one
`create` Kubernetes cannot narrow, and `pods list/delete` in `jellyfin` and `immich` only. A contract
test asserts that surface verb by verb, so widening it is a decision somebody makes on purpose.

## Covered but not exercised

Said plainly, because the difference matters on the day it is needed:

- **The offline pass proves the judgement, not the cluster.** 94 contract tests pin the four
  conjuncts on recorded node/canary shapes, the debounce as arithmetic, the write protocol, the lock,
  the force-delete once, and that a blind run writes nothing. What no offline test can show: that
  helm-controller really rolls the release off a `values.yaml` change (fact 3 is a source reading),
  that exactly one firing and one resolved mail per app reaches a mailbox, that a real 403 produces
  the blind path, and that the force-delete fires at a pod that is actually wedged.
- **The "device plugin alive, device gone" branch is covered by the canary and has never been
  drilled.** What the canary covers is the judgement: `allocatable` 4 with no proving kernel is a
  `cpu` verdict, and the drill in [`docs/gpu.md`](../gpu.md) can produce that state on purpose by
  taking the canary's evidence away (deleting its finished Jobs with the CronJob suspended, or
  shortening the freshness window) — so the branch where `allocatable` alone gets the answer wrong is
  exercised. What has NOT been produced on purpose is the HARDWARE state behind it: a PCI function
  that leaves the host bus while the plugin process stays up (`docs/gpu.md`'s 2026-11-14 variant). Its
  recovery is a host-side rescan, so it is a maintenance-window drill nobody has run. The canary is
  therefore not a claim that this has been proven; it is the reason that branch cannot pass silently.

## Retirement

The mechanism exists for one premise: a request only one machine can satisfy. Retire it when that
premise goes — a second schedulable GPU anywhere (the pin becomes a preference, and `Pending` stops
being the failure mode); or both apps tolerating a missing device without help (jellyfin shipping
encoder probing and failover, upstream #4389, plus immich's existing ORT fallback — then one form
serves both and the CPU form is free); or the GPU apps leaving this cluster. Adding an admission-time
policy engine for other reasons does not retire it: the debounce and the canary would still have to
live somewhere, and "a process that writes an object Flux does not own" is what remains after every
other mechanism is removed.

## Consequences

- New: `infrastructure/gpu-mode/` (namespace, ServiceAccount + RBAC, judge/writer CronJob, CUDA canary
  CronJob, two VMRules), `apps/<app>/gpu-modes.yaml`, and per app the `valuesFrom` ref, `Recreate` and
  the inline-limit removal in its HelmRelease, `mise run gpu-mode`, and the pivot row.
- Removed: the last reason for jellyfin and immich to be `Pending` during a GPU outage — and, with
  it, the assumption that a `Pending` GPU pod means somebody has to look. `autosubs`' on-demand GPU
  Jobs keep working exactly as before (they stay `Pending` and catch up; decision 10 of #285).
- The repo now has a runtime writer, and a place to read what it wrote: `gpu-mode-state` for the
  debounce, the four annotations for the mode, and `gpu_mode`/`gpu_mode_manual`/`gpu_mode_blind` for
  the level each alert fires on. Any future runtime writer should be held to the bounds above.
- Two accepted-but-visible costs, recorded so they are not mistaken for bugs: three alertnames can
  mail for one incident (the transition, the 30-minute persistence and the manual lock are three
  questions, not one — [`docs/gpu.md`](../gpu.md) says how to quieten it), and the judge's exit code
  follows the sample rather than the effective mode (trap 10).
