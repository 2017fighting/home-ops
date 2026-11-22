# On-demand GPU apps: git declares both forms, one runtime writer picks one

Status: **Superseded by [ADR-0039](0039-retire-the-gpu-form-switch.md)** (2026-11-22, #326) — the CPU form it
selects has nowhere to run once cp-1 is away, so the mechanism was retired five days after it
landed. The text below is the record of what #285's four tickets built (merges
`5111b41`, `6c00d56`, `336b346`) against the #285 spec, reviewed as one branch before #290 left
draft — the review's findings are folded in where they belong rather than kept as a second document
(the review's own labels were D1–D6 and S1–S8; they are cited by name below, never by this
document's D-numbers, which are a separate sequence). `infrastructure/gpu-mode/` **was** the
implementation (deleted; `apps/<app>/gpu-modes.yaml`, the `valuesFrom` seam and the `gpu-mode`
vocalabulary went with it) and its program header was the operational detail; this ADR argues the
choices and names the bounds. It is the repo's **first runtime writer**, which is why most of what
follows is about what the writer may not do rather than about what it computes. The operator's half
was [`docs/gpu.md`](../gpu.md) — the P4 runbook there survives the retirement, its mechanism half
does not.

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

The seam has a second precondition that the research missed and the 2026-11-18 drill found: **the
watched object has to carry `reconcile.fluxcd.io/watch: Enabled`**. helm-controller's
`--watch-configs-label-selector` defaults to exactly that label (fluxcd/pkg
`runtime/controller/watch.go`, `apis/meta/labels.go`), so an unlabelled source is never enqueued and
the mode change would wait for the HelmRelease's own `interval` — 30 minutes here. The drill showed
it plainly: the body emptied at 10:01:02 and helm-controller never reconciled until the label was
added by hand. The writer sets the label on every object it creates or patches, and the label being
absent is drift like any other.

**D3 — One writer, one object per app, and the declaration side is never written.** The writer is
one stdlib-Python CronJob (`*/1`, `concurrencyPolicy: Forbid`, `backoffLimit: 0`) that copies the
selected key's body verbatim into `data["values.yaml"]` of the SINGULAR `<app>-gpu-mode` in the
app's namespace, plus four annotations (`verdict`, `reason`, `since`, `samples`). The plural object
is read-only to it, no manifest for the singular object may exist in git (a manifest would give the
object two writers and let Flux prune the CronJob's copy — a contract test asserts this), no inline
values, no object outside `gpu-mode`/`jellyfin`/`immich`, no Secrets, and no `update`/`delete` on
ConfigMaps anywhere. helm-controller rolls the release off the ConfigMap content; the writer never
touches the release itself.

**D4 — A sample is not a mode; both edges are debounced.** The verdict is one sentence with five
conjuncts — `Ready` ∧ `allocatable[nvidia.com/gpu] > 0` ∧ not cordoned ∧ **no `NoSchedule`/
`NoExecute` taint** ∧ the latest CUDA canary succeeded — and it is only a sample.

The taint conjunct (added 2026-11-18, #295) is not a fifth fact but the cordon question asked
honestly. The cordon bit is how a *human* says "do not schedule here"; kubelet says the same thing
with taints, and `node.kubernetes.io/disk-pressure:NoSchedule` refuses the app pods exactly as a
cordon does. The drill showed the cost of the narrow reading: cp-1 came back from a VM restart
tainted for six minutes, the writer kept calling it available (`Ready`, `allocatable=4`, not
cordoned), and every GPU pod — the canary included — sat `Pending` with `1 node(s) had untolerated
taint(s)`. One conjunct was doing all the work, and `GPUModeDegraded` would have been *resolved* by a
GPU nothing could take. `PreferNoSchedule` is excluded: the scheduler still places a pod there, so
treating a hint as a refusal would report a healthy node as unusable. Nothing here is tolerated —
these apps carry no tolerations, which is what makes "a blocking taint exists" equivalent to "the
scheduler would refuse the pod"; a future node that legitimately needs one has to arrive with the
matching toleration *and* a judge change, deliberately. Degrade after 2 consecutive samples without a usable GPU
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

**D6 — The manual lock is the one place a human may disagree, and it MOVES the apps.** `mise run
gpu-mode -- gpu|cpu` writes the locked form's BODY into both mode objects along with the four
annotations (`reason=manual`, `samples=0`); `-- auto` clears the reason and lets the next run
converge the body. Annotations alone were the review's first behavioural finding (review item D1,
not D1 of this document): the object said `cpu` while `values.yaml` still requested the GPU, so `gpu_mode` and the
transition mail described a form no pod was running. A lock that cannot be made true is refused —
an unreadable plural object means exit 2 and nothing written, not half a lock. While locked the
writer reports the disagreement and writes nothing (the ledger keeps tracking reality, so releasing
converges on the next run without a fresh 10-minute window), and `gpu_mode_manual` stays 1 for the
runbook to read.

**D7 — The #175 deadlock, broken once, on a LEDGER-BACKED declaring sample.** A naive `Recreate`
deadlocks in the freeze shape: the old pod is still `Running` on a node that will never run anything
again, it holds the RWO PVC, and the CPU form cannot start. So the sample that declares the degrade
force-deletes (`gracePeriodSeconds=0`) these two apps' pods bound to a node this run saw `NotReady`
— and only those, because the selection in `stuck_pods()` is the safety property: a pod on a `Ready`
node is unreachable by construction, not by review. Three guards, and the middle one is a #290
review finding (D2 of that review): the trigger is the TRANSITION; the declaration must have the
debounce's evidence behind it (`samples` ≥ the degrade threshold), so a bootstrap run — which
declares from one raw sample — can never delete a live pod; and the ledger records
`cleanup_since=<that declaration>` BEFORE the deletion, so a retry, replay or interrupted run cannot
fire it twice. A deletion that fails is therefore not retried: the acceptance case is "the old pods
are gone", and firing again at a live pod is the worse error. Every read the run needs — including
both apps' pod lists — happens before the first write, so the cleanup cannot report blindness after a
partial write (finding D3 of the same review).

**D8 — The two forms must never overlap.** Both apps mount RWO NFS PVCs, so a mode switch deletes
before it creates: `strategy: Recreate` on both Deployments. app-template already defaults to it;
the line is spelled out so a chart default flip cannot quietly turn a mode switch into a
Multi-Attach deadlock.

**D9 — "Degrade" means a different thing per app, and the difference is not smoothed over.** What
each form actually does is glossary work — [`CONTEXT.md`](../../CONTEXT.md) "CPU Form" says it once,
and [`docs/gpu.md`](../gpu.md) gives the operator's consequences (immich's startup-probe budget,
jellyfin's untouched NVENC settings). The decision recorded here is only that it is accepted, not
repaired: the per-form override is not a place to teach jellyfin to transcode, and the world does not
turn the mode into "degraded, mostly".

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
canonical ledger is all-zero streaks, so a quiet cluster produces zero writes. `samples` is also a
TRIGGER, not only a record: the force-delete requires it to clear the degrade threshold (D7), which
is how "one bootstrap sample" and "a declaration the debounce argued for" stay distinguishable
without another field.

**D12 — The alert surface is THREE alertnames, and "one notification per transition" is really two
mails per app.** `gpu_mode` is a level per app, so `GPUModeDegraded` fires on the degrade edge and
resolves on the return; because the route groups by `alertname, namespace, severity`, one round trip
is **two firing and two resolved mails**, not one. `GPUModeCPUPersists` (30 min) is the second
question the spec asked for — "this happened" versus "it is still true". `GPUModeBlind` (in
`vmrule.yaml`) is the third, and it is the judge's own blindness, not the device's.

The rest of the questions the write path raised in #288 are answered WITHOUT a mail, and that is a
deliberate shrink of the surface (decision of the #290 review, D5), recorded here because two of them
depart from the spec's letter:

- **The manual lock** (spec decision 6 says "only alerts that the mode is locked") is the gauge
  `gpu_mode_manual` plus the `LOCK`/`release` line the command itself prints. Whoever holds a lock
  set it at a keyboard and has the release command on the same terminal; the runbook's one query is
  the durable form, and a repeated mail 12h later reaches the same person more slowly.
- **The force-delete** (spec decision 8 says "logged and notified") is the gauge
  `gpu_mode_forced_delete` plus a greppable `FORCED DELETE <ns>/pod/<name> on NotReady node <node>`
  log line. It happens on the run that already mailed `GPUModeDegraded`; a second mail per pod would
  be one incident counted twice.
- **A writer that stopped publishing** is not alerted at all. A suspended or crash-looping CronJob
  pushes nothing, so no rule over a pushed series can see it — and `flux suspend` is a state the
  first-deploy procedure (below) creates on purpose. It is visible as a Flux-managed object in
  trouble (`kubectl -n gpu-mode get cronjob,jobs`), which is where an operator looks when an expected
  mail does not arrive. A `timestamp(gpu_mode)` staleness rule existed in #288 and was removed with
  the rest of the surface.

**D13 — The debounce ledger is its own object, not annotations on the mode object.** A deliberate
deviation from decision 4 of #285, which puts "state ... in annotations" on `<app>-gpu-mode`. Two
reasons, both structural: those annotations are the mode AS THE APPS understand it and a human is
explicitly allowed to hand-edit them (D6), so a ledger living there would be reset by the very thing
it must survive; and with two apps there would be two copies that have to agree. The cost is one more
runtime object (`gpu-mode-state`, `data["state.json"]`) and one more `get`/`patch`/`create` on
`configmaps` in the component's own namespace — which is the smallest durable state Kubernetes
offers, is apiserver-replicated, and is readable by a human in one `jsonpath`. Losing it is safe by
construction (a missing or unparsable ledger is re-seeded from the modes the apps are running), which
is also why it needs no PVC.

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
11. **Making the manual lock write annotations only** (D6). That was the shipped bug: the object said
    `cpu`, `values.yaml` still requested the GPU, and both the gauge and the transition mail described
    a form no pod was running. If a lock cannot write the body (an unreadable plural object), it must
    refuse instead — half a lock is worse than none.
12. **Letting the force-delete fire on a bootstrap declaration** (D7). A first run (or a deleted
    ledger) declares from one raw sample; deleting live pods on that turns a fresh cluster into an
    outage. The evidence bound (`samples` ≥ the degrade threshold) is the guard, and it is a test.
13. **Reading a gauge as an alert.** The lock and the force-delete are `gpu_mode_manual` and
    `gpu_mode_forced_delete` (D12); nothing mails for them. Removing the alertnames was a decision,
    not a regression, and adding them back means arguing with the contract test that pins the three.
14. **Writing the mode object without `reconcile.fluxcd.io/watch: Enabled`** (D2) — by hand, by
    another tool, or by "simplifying" the writer. The object still looks right and the apps still
    run the form it names, so nothing fails loudly: the mode change simply stops arriving until the
    HelmRelease's 30-minute interval, which is 15× the degrade budget the design promises. The
    label is the reason `valuesFrom` is a seam rather than a queue.

15. **Reading "not cordoned" as "the scheduler would take a pod"** (D4). A tainted node passes that
    test and refuses every GPU pod; the drill found six minutes of exactly that, with the verdict
    saying `gpu` and nothing able to schedule. Taints are part of the question, and `PreferNoSchedule`
    is not — the scheduler still places pods there.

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

**The second registry, accepted.** `APPS` in `gpu-mode.py` is a hand-wired tuple (decision 11), and
it is now the SECOND place a GPU app is listed — the App Registry row is the first. That is accepted
rather than abstracted, because two consumers is exactly the count at which an abstraction is still a
guess, and the tuple buys something a registry field would not: RBAC is generated from the same list
by hand and asserted equal to it by contract tests (`RbacSurface`, and the test that walks
`apps/*/gpu-modes.yaml` for a GPU limit), and so is the ADR-level agreement between the tuple and the
forms. A third
GPU consumer is the trigger to fold this into the App Registry (decision 11's own retirement
condition), not a backlog item.

## How it lands: one merge, staged with Flux

The spec staged the work as three merges (objects write-only → a hand-written mode-switch test → open
the write path). Four tickets landing at once cannot reproduce that, so the staging lever moved to
the cluster: `flux suspend kustomization gpu-mode` as the merge lands (the pivot row creates that
Kustomization, so it cannot be suspended beforehand unless an earlier attempt left it there), which
keeps the component's objects off the cluster; let the app-side `valuesFrom`/`Recreate` changes
reconcile — both apps are on the CPU form then, so nothing rolls — then run `mise run gpu-mode --
--write` by hand a few times and watch the ledger, the log and the mails, then `flux resume`. A
suspend that loses the race to the first reconcile lets one run happen (and a healthy cluster's run
writes the GPU form), which is why the procedure says to confirm `Suspended True` before going on. A suspended Kustomization publishes NOTHING,
so the two apps stay on the CPU form for the whole window (the ref is `optional: true`); that window
is exactly what the manual runs are for. The procedure, with the commands, is
[`docs/gpu.md`](../gpu.md) "First deploy".

## If `gpu-mode.py` has to be split

It is ~1660 lines in one file, and that is deliberate while it is one component: the CronJob mounts
one ConfigMap generated from one script, and every seam is already marked in the source by a `──`
banner. The seam to cut along is the one the banners draw:

- **pure judgement** — `node_view`/`canary_result`/`judge` (the verdict), `decide`/`Ledger` (the
  debounce), `stated_verdict`/`mode_plan` (what to write, as a function of the objects read),
  `stuck_pods`/`cleanup_plan` (what may be deleted), `render_metrics` (the published text). No HTTP,
  no clock, no environment; every contract test in `scripts/tests/test_gpu_mode.py` is a test of this
  half.
- **transports** — `ApiTransport`/`KubectlTransport`, `open_cluster`, `get_or_none`, the path
  builders, and `main`'s read-then-write orchestration.

The cut is worth making when the pure half has a second caller (a controller, a CLI, a webhook) or
when the transports need their own tests; it is not worth making because the file is long. Whoever
does it keeps the rule the file already states: the judgement must not be able to move when a
transport is rewritten.

## Covered but not exercised

Said plainly, because the difference matters on the day it is needed:

- **The offline pass proves the judgement, not the cluster.** 100 contract tests pin the four
  conjuncts on recorded node/canary shapes, the debounce as arithmetic, the write protocol, the lock
  (including that it writes the BODY), the force-delete once and never on a bootstrap sample, that
  every read precedes the first write, and that a blind run writes nothing. What no offline test can
  show: that helm-controller really rolls the release off a `values.yaml` change (fact 3 is a source
  reading), that two firing and two resolved mails per round trip reach a mailbox (D12), that a real
  403 produces the blind path, and that the force-delete fires at a pod that is actually wedged.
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

The premise this whole mechanism rests on is "a CPU form has somewhere to run", and that premise
did not survive contact with the cluster: **it is retired** (ADR-0039, 2026-11-22, #326). The
condition below was written for the hardware premise (a second GPU, or both apps tolerating a
missing device); what actually went was capacity — with cp-1 away, cp-0 and cp-2 sat at 97 % of
their memory *requests*, so the writer's CPU form was as `Pending` as the GPU form. Nothing below
is live; the traps are kept because each one cost somebody a session.

## Consequences

All of these ended on 2026-11-22 with the retirement (ADR-0039); they are listed as what the
mechanism was while it existed, not as the current state.

- New: `infrastructure/gpu-mode/` (namespace, ServiceAccount + RBAC, judge/writer CronJob, CUDA canary
  CronJob, two VMRules), `apps/<app>/gpu-modes.yaml`, and per app the `valuesFrom` ref, `Recreate` and
  the inline-limit removal in its HelmRelease, `mise run gpu-mode`, and the pivot row.
- Removed: the last reason for jellyfin and immich to be `Pending` during a GPU outage — and, with
  it, the assumption that a `Pending` GPU pod means somebody has to look. `autosubs`' on-demand GPU
  Jobs keep working exactly as before (they stay `Pending` and catch up; decision 10 of #285).
- The repo now has a runtime writer, and a place to read what it wrote: `gpu-mode-state` for the
  debounce, the four annotations for the mode, and `gpu_mode`/`gpu_mode_manual`/`gpu_mode_blind` for
  the level each alert fires on. Any future runtime writer should be held to the bounds above.
- Two accepted-but-visible costs, recorded so they are not mistaken for bugs: two alertnames can
  mail for one incident (the transition and the 30-minute persistence are two questions, not one, and
  the transition is per app — [`docs/gpu.md`](../gpu.md) says how to quieten it), and the judge's
  exit code follows the sample rather than the effective mode (trap 10).
