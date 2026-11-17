# kube-dns belongs to the repo, not to the Talos bootstrap

Status: **Accepted** (2026-11-17). Not an amendment — a consequence of [ADR-0026](0026-registry-retired-images-from-upstream.md)'s
blind side, measured during the #264 egress drill: the registry retirement cleaned **git** and left
**live** drift invisible to every git-faced check. Decided in #269; implemented by its takeover ticket.

## The problem

The kube-dns Deployment — in-cluster service discovery, the one component whose failure silences
*every* pod's outbound DNS — has no owner in this repository. Talos ships it as a **bootstrap
manifest** (`config.k8s.io/owning-inventory: talos-bootstrap-manifests-inventory`): applied at
cluster bootstrap, never reconciled afterwards, and outside every guarantee this repo is built on —
Flux doesn't converge it, the retired-literal lint can't see it, no Renovate pin watches it.

That is not theoretical. During the registry era someone `kubectl set image`'d the live Deployment
to `harbor.example.com:8443/...`. The retirement (ADR-0026, #226) scrubbed the literal from git —
where it no longer existed — and the live Deployment kept running on cached images for months. The
drill's hard stop of `home-cp-0` rescheduled two replicas onto nodes whose containerd had no such
reference; the pulls hit the retired registry's 502, `ImagePullBackOff` took kube-dns to zero
endpoints, and **all pod DNS in the cluster stopped** — reading, at first, exactly like an egress
failure (`egress_canary_exit_absent=1` on every node at once). The fix that day was another manual
`kubectl set image` back to upstream: the same unowned lever that created the drift.

The post-hoc guard (the live `image-audit` task, #267) catches this *after* it exists. For the one
workload whose outage is cluster-wide, after-the-fact is the wrong posture.

## The decision

**D1 — kube-dns is declared in this repo.** An official `coredns` Helm chart (OCI, chartRef pattern,
Renovate-watched like every other pin) owns the Deployment, its ConfigMap, and the `kube-dns`
Service. The Talos bootstrap copy is retired by setting `cluster.coredns.disabled: true` in the
machine config (Terraform-rendered).

**D2 — The takeover is parallel-new-name + repoint, never same-name co-ownership.** Talos ≥1.13
applies bootstrap manifests with inventory-backed server-side apply **and purges the ones that leave
its set** — what exactly a purge removes when another manager co-owns the object (the whole object,
or only Talos's fields) is unverified. The shape that doesn't care: deploy the repo's stack under a
*new* name first, repoint the `kube-dns` Service's selector to it, then flip `disabled`. If the
purge deletes the old objects wholesale, the Service was already ours; if it only withdraws fields,
nothing changes. Two coredns stacks briefly coexist — the cost is megabytes, not a window.

**D3 — The `kube-dns` Service's ClusterIP is pinned.** kubelets point at it from the machine config;
a replacement Service that lets the allocator pick a new IP breaks every node's `clusterDNS` at
once. The chart values must set it explicitly to the live value.

**D4 — The Corefile's semantics are read from the live object, then preserved.** The bootstrap
Corefile (forward targets, `kubernetes` plugin, loop guard) is the contract the chart's values must
reproduce — captured before the switch, diffed after.

**D5 — The flip is drilled, not trusted.** The takeover ticket's acceptance includes a low-peak
drill: flip `disabled`, watch the API for what the purge actually deletes, keep the canaries and a
live DNS query in view. The morning of 2026-11-17 was this component failing; the change that
re-homes it does not get to assert safety from a green Flux badge.

## Considered Options

**Pin `cluster.coreDNS.image` in the machine config.** One line, and Talos's own template then
carries the upstream reference — but the bootstrap remains the owner: the Corefile and the Service
stay un-owned, the git-faced lint still sees nothing, and the next manual `kubectl set image` drifts
again with only the audit to notice. It treats the symptom (one wrong image) and keeps the disease
(no declarative owner).

**Leave it bootstrap-owned + rely on the image audit (#267).** Zero new components, and the audit
*would* have caught the harbor drift. Rejected for the same reason the egress work rejected
"discover, don't prevent": the failure is cluster-wide and the guard is periodic and after-the-fact.
Also leaves the version of the cluster's most critical addon unwatched — Talos bumps it only on
`upgrade-k8s`, which this repo doesn't run.

**Same-name takeover then flip `disabled`.** One apply fewer, and a bet on unverified purge
semantics with all-cluster DNS as the stake. D2 is the explicit refusal of this bet.

## What a future reader would otherwise break

1. **The ClusterIP pin is load-bearing** (D3). Removing it to "let Kubernetes allocate" looks like
   tidying and breaks every node's resolver simultaneously.
2. **Do not flip `cluster.coredns.disabled` before the repo stack serves.** The order is: deploy →
   repoint → verify → flip. The reverse order is a guaranteed DNS outage window.
3. **Two DNS stacks exist on purpose** — kube-dns (in-cluster service discovery, this ADR) and the
   **Cluster DNS** k8s_gateway component (`infrastructure/dns/`, ADR-0005: LAN-facing names, no
   `kubernetes` plugin, must never gain one). CONTEXT.md's terms hold the boundary. Neither may
   absorb the other's job.
4. **`upgrade-k8s` no longer maintains coredns.** Ownership moved to Renovate: a Kubernetes minor
   bump that used to carry a coredns bump along now doesn't, and a coredns release arrives as a
   routine Renovate PR that someone must actually look at.
5. **The bootstrap Corefile is gone, not wrong.** After the flip, the chart's values ARE the
   Corefile. If forwarding looks odd, the place to read is the chart values, not `talosctl get mc`.

## Consequences

- New: one HelmRelease (+ Service/ConfigMap) for kube-dns, `cluster.coredns.disabled: true` in the
  machine config, a pinned ClusterIP, a drill, and a CONTEXT.md term.
- Removed: the last unowned critical workload. Every component whose failure is cluster-wide
  (Cilium, the edge, kube-dns) now has a declarative owner in git.
- The 2026-11-17 outage's root cause becomes un-reproducible in its original form: an image
  reference that only ever existed in live state can no longer exist without a Flux badge behind it.

## Implementation record (2026-11-17, partial)

Stages 1 and 2 landed and are verified live; stage 3 is blocked on a machine-config format
migration and carries its own ticket.

1. **Stage 1** merged clean: the official coredns chart (1.50.8, OCI) deployed `kube-dns` 2/2,
  idle — the chart's Service is named `kube-dns-verify` precisely so it cannot shadow `kube-dns`,
  and its pods' labels (`k8s-app=coredns`) don't match the live selector (`k8s-app=kube-dns`).
  Two brief corrections to this ADR's assumptions, discovered in implementation: the chart has
  no `service.create=false` (renaming is the mechanism), and `cluster.coredns.disabled` is not a
  Talos 1.14 field — the spelling is a standalone `KubeCoreDNSConfig` document.
2. **Stage 2** landed as one line wiring the repo-owned Service manifest: Flux SSA-applied it
  over the bootstrap object and the selector flipped atomically — `kubernetes.default.svc`
  resolved before and after from the same pods' perspective, ClusterIP 10.96.0.10 never moved,
  endpoints moved to the new pods, all three egress canaries stayed `is_direct=1` (they resolve
  their echo hosts every cycle — a live proof the new stack answers).
3. **Stage 3 needed the machine-config migration first, and that was its own ticket** (#274):
  the flip requires talos provider ≥0.12 (0.11's patch decoder rejects `KubeCoreDNSConfig`),
  and 0.12 generates the base in Talos 1.14's split-document format, which collided with the
  repo's legacy v1alpha1 patches seven ways. The migration landed with field-by-field
  equivalence against the live config for all three nodes (zero diffs, all three renders
  passing `talosctl validate --mode metal`), then the flip went in as its own apply.
4. **The purge is asynchronous and partial — measured, not assumed.** After the flip the
  bootstrap objects were still there; minutes later Talos's inventory prune removed
  `deployment/coredns` and `clusterrolebinding/system:coredns`, leaving `configmap/coredns`,
  `serviceaccount/coredns`, `clusterrole/system:coredns` and five stale inventory entries
  behind. Those three were deleted by hand — finishing a prune Talos had begun, not bypassing
  it, since the node's manifest set no longer contained them. A continuous DNS probe (every
  3 s, in-cluster + public name, from a pod on a node that was not the one being changed) saw
  **zero failures** across the flip, the prune, and the cleanup; the repo stack answered
  throughout and the ClusterIP never moved.
5. **Two findings that only the live apply could produce.** (a) A template guard written as
  `if allow_scheduling == "true"` compared a BOOL to a string, so the document that deletes
  the control-plane taint was never rendered — the apply left all three nodes tainted and the
  next node restart could not schedule 32 pods anywhere. A hand-built render oracle passed the
  literal string `"true"` and hid exactly this. (b) `talosctl restart kubelet` leaves the
  service in `Failed` (`cannot delete running task kubelet: failed precondition`); one
  `talosctl reboot` healed it, including a missing `/var/lib/kubelet/pki/kubelet.crt` that the
  old instance could not regenerate in place.
6. **Residual risk**: Talos's bootstrap inventory still lists a `kube-dns` Service entry from
  the pre-takeover era. A future prune that re-runs against it could delete the Service —
  Flux recreates it within seconds, but the ClusterIP would have to be re-asserted by the
  manifest (it is pinned there, which is why it survives). No mechanism was found to remove
  a single entry from that inventory ConfigMap.
7. **The cutover had one consumer that was not DNS.** The monitoring chart ships its own
  headless metrics Service for CoreDNS (`victoria-metrics-k8s-stack-core-dns` in kube-system,
  9153, port `http-metrics`) with the chart's default pod selector `k8s-app: kube-dns`. After
  stage 2 that selector matched nothing — the pods are `k8s-app: coredns` and the bootstrap
  Deployment was pruned — so vmagent's `ScrapePoolHasNoTargets` fired (2026-11-17 04:31 UTC,
  minutes after the flip) and `coredns_*` metrics went dark with it: no alert rule references
  `job="core-dns"`, so nothing else noticed. Fixed in the monitoring HelmRelease by pinning
  `coreDns.service.selector: {k8s-app: coredns}`. Lesson for stage 3 and for any future label
  migration: a Service **selector** is a cross-owner contract here — grep every Service and
  PodMonitor selector for the labels being changed, not just the objects inside the patch.
