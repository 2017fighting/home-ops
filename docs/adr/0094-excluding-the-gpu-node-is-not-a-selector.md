# Three apps are excluded from the GPU node: an exclusion is not a selector

Status: Accepted (2026-12-20). **Amended 2026-12-24: magpie also carries the same-node `podAffinity`
of [ADR-0099](0099-magpie-block-volume-keeps-the-rolling-handover.md)** — the one named exception
beside the GPU exclusion, checked by `SAME_NODE_ROLLOUT_AFFINITY` in `scripts/checks/registration.py`;
everything below still holds for outline and qbittorrent and for any other affinity shape. **Amended
2026-12-26: qbittorrent retired** (its config claim stays behind as a data-only file), so the set is
`magpie` and `outline` and qbittorrent's part below is history. It amends the scheduling rule #217 left behind (CONTEXT.md
"Retired: Workload Profile", which says scheduling is `resource limits` and nothing else) for
one shape only: an app may say **not the GPU node**, and still nothing may say *this* node.
The exception is declared in `scripts/checks/registration.py` as `NON_GPU_NODE_AFFINITY` and
its shape is asserted there, so it is a named rule rather than a lint relaxation.

## The problem

`home-cp-1` is the only node carrying the GPU, and it is also a control-plane node with no
taint (Talos' `allow_scheduling_on_control_planes`, every workload in this repository assumes
it). Those two facts are the whole incident:

- **2026-12-20 17:43:47–17:44:55 CST (~70 s)**: the control plane stalled. A transcription
  Job (`autosubs-558d3d04`) had landed on cp-1 and peaked at 3.1 GiB of working set; node
  MemAvailable fell from ~3.5 GiB to 0.8 GiB, kube-apiserver's own working set was pressed
  from 1.9 GiB to 0.5 GiB, and 15 containers across kcm, the scheduler, the Flux controllers,
  the cnpg operator and the CSI driver lost their leader leases and restarted. Nothing was
  lost, and every controller came back on its own.
- **Why the scheduler put it there** (measured 2026-12-20T10:29Z): cp-1 held 10.03 GiB of
  memory *requests* against 12.97 GiB allocatable, so ~2.94 GiB looked free. The Job asks for
  2 GiB (the `autosubs` LimitRange default) and so fits. It then uses 3.1 GiB, because a
  request is a promise the kernel does not enforce. cp-0 held 8.51 GiB of requests and cp-2
  9.32 GiB, so cp-1 was the emptiest of the three and the right answer to "where does 2 GiB
  go" — by requests.
- **What cp-1 was carrying that it did not need to**: qbittorrent (2.68 GiB of requests),
  magpie (0.50 GiB) and outline (0.38 GiB) — 3.56 GiB of non-GPU workloads. Moving all three
  off cp-1 leaves 6.47 GiB of requests there, i.e. more than twice the Job's request free
  before it starts.

The doctrine cannot fix this by itself. "#217: the resource request is the pin" is true when
what places a pod is scarcity — a GPU, 2 GiB of memory. It has nothing to say about a pod that
must **not** run somewhere, because nothing on cp-1 is scarce to qbittorrent: the node is
special for a reason (a device) and for a second reason (the control plane), and neither is
expressible as a request for any resource a pod can ask for.

## The decision

**1. Three apps exclude the GPU node explicitly.** `qbittorrent`, `outline` and `magpie` carry
`defaultPodOptions.affinity.nodeAffinity.requiredDuringSchedulingIgnoredDuringExecution` with
one match expression: key `gpu`, operator `NotIn`, values `["true"]`. `NotIn` matches a node
without the label, so this is exactly "not cp-1" and says nothing about cp-0 vs cp-2 — the
scheduler still balances those two by requests, and the descheduler still moves these pods
between them (`nodeFit: true` sees two valid targets).

**2. The label is the one Talos already writes and nothing new is invented.** `gpu: "true"` is
written by the nvidia schematic in `terraform/main.tf` and is documented as node *documentation*
(`docs/gpu.md`). This ADR does not add a node label, a registry field, a `valuesFrom`
ConfigMap, or a taint — the four pieces of the Workload Profile pipeline #217 dismantled. An
app is in the set by appearing in `NON_GPU_NODE_AFFINITY` and by nothing else.

**3. The lint allows that one affinity, in that one exact shape.** `scripts/checks/registration.py`
still reports `nodeSelector`, `tolerations` and any other `affinity` as findings, for every app;
for a listed app it also rejects an affinity that is not exactly the exclusion above, so a
`podAffinity`, a hostname pin or a second match expression cannot ride along. The suite pins
both halves (`test_the_gpu_exclusion_is_what_a_listed_app_may_write`,
`test_a_listed_app_may_not_write_any_other_affinity`, plus the two cases that keep
`nodeSelector` a finding and the set the only way in).

**4. The namespace that caused it is untouched.** The `autosubs` LimitRange stays 2 GiB request
/ 4 GiB limit. Raising the request to the Job's real peak is the doctrine's own answer and it
is the cheaper one on paper, but it is a separate decision about that namespace (it makes
every transcription wait whenever cp-1 is tight, and its peak has moved between 2.6 and 3.4 GiB
across the runs of the last month). This ADR moves load off the node instead of making the
GPU queue honest, and the two are independent: raising the request later does not undo this.

## Considered options

- **Taint cp-1 (`NoSchedule`) and tolerate it in the GPU apps.** The canonical "keep everything
  else off this node", and rejected: a custom taint is not tolerated by DaemonSets
  automatically, so cilium, spegel, the CSI node driver, monitoring and vector each grow a
  toleration — the taint-and-toleration vocabulary #217 retired, re-created at cluster scope,
  with a blast radius that includes the CNI.
- **`PreferNoSchedule` on cp-1.** Softer, no tolerations needed, and it does not do the job:
  it is a scoring preference, so it stops applying exactly when cp-0 and cp-2 are as full as
  cp-1 — which is the state in which the Job is most likely to be admitted.
- **`nodeSelector: {gpu: ...}` instead of affinity.** Same exception, worse expression: a
  selector can only say `gpu != true` by listing every value that is not `true`, or by
  `DoesNotExist`, which would also exclude a future second GPU node. Affinity is the form that
  states the intent.
- **A smaller cp-1 (`kubeReserved`/`systemReserved`).** It would shrink `allocatable` so the
  scheduler refused the Job sooner, and it protects the apiserver by construction. Rejected as
  the whole answer because it taxes cp-1's capacity permanently to reserve memory the Job is
  allowed to use — and because it changes every node's placement math, not the three pods that
  should not be there.

## Consequence

These three can no longer run on cp-1. If cp-0 and cp-2 are both full, they go `Pending`
instead of spilling onto the GPU node; that is the trade, and it is the same trade a GPU app
already makes. Their first move is a rollout: qbittorrent and outline are `Recreate` with RWO
claims (the old pod must end before the block volume detaches, so a cross-node move is safe),
magpie is `RollingUpdate` on an RWX claim (the two-pod overlap ADR-0046 relies on). qbittorrent
egresses through its node's pool address, `.80`/`.82` instead of `.81` — ADR-0032 made that
address per node precisely so a reschedule is not a change of WAN identity, and the inbound
path (the Egress VIP, `.70` while the app existed, plus the punch sidecar) does not depend on the node.

Adding a fourth app to the set is an edit to `NON_GPU_NODE_AFFINITY` plus an amendment here.
The list is meant to stay short: it is for pods that are large, steady, and indifferent to
which non-GPU node they land on.
