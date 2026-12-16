# Talos and Kubernetes upgrades: the order, the budget, and the window that proved it

This is the record of the 2026-10-31 window — Talos v1.13.5 → **v1.14.5**, Kubernetes v1.33.3 →
**1.34.13** → **v1.35.10**, Cilium 1.18.6 → 1.19.10 moved into Flux first, and the `ImageVolume`
feature gates retired ([ADR-0006](adr/0006-cnpg-official-operand-imagevolume-vchord.md)) — plus the
nine things that window hit which no plan of its size would have predicted.

Result: **zero data loss, zero cluster-wide outage.** The only multi-app blip was postgres moving off
cp-1 (three planned pod moves, ~1 min each). It is written down as a dated record rather than a standing
runbook because the *order and the gates* are the reusable part and the version numbers are not: the next
window re-derives its own from `terraform/variables.tf`.

Read with [`docs/agents/commands.md`](agents/commands.md) › "Pre-upgrade image verification" (the one
pre-flight that is a command rather than a judgement), [`docs/hypervisor.md`](hypervisor.md) (the PVE-side
constraints and the guest-freeze failure mode a reboot window is exposed to) and
[ADR-0034](adr/0034-machine-config-in-talos-1-14-document-format.md) (the config-document format this
window had to validate against).

## The order is not arbitrary

Every node here is control-plane **and** etcd **and** worker — there are no dedicated workers — so an
upgrade is an etcd operation, not a workload migration.

- **Never two control planes down at once.** Etcd quorum is 2/3; one node at a time, and the next node
  starts only after the previous one is Ready *and* its etcd member is healthy.
- **cp-2 → cp-0 → cp-1, and cp-1 last, always.** cp-1 carries postgres (which must evict and reschedule)
  and the Tesla P4 (the only GPU). Doing it last means the one multi-app blip happens once, at the most
  observed point of the window.
- **Talos OS on all three nodes first, then the k8s minor.** Kubelet may trail the apiserver by up to
  three minors, which is what makes the split safe; it is not a licence to stretch the window.
- **The stage the cluster depends on goes to Flux before the first node is touched.** In 2026-10 that was
  Cilium: it was a bootstrap-inline `cilium-cli` install, not a Flux app, and that version was not
  e2e-tested on the target minor. It was adopted into a `HelmRelease` at the same name and upgraded in
  place *first* — a reinstall on a live cluster is a full-cluster outage, so adoption is the only shape.

## Before the first node

- **`mise run verify-images --talos <v> --k8s <v>`** — a full serial `talosctl image pull` of the whole
  target image set on every node, including every intermediate k8s minor step's `kube-*` set and both
  installer schematics. A manifest answering 200 proves nothing: the 2026-10 window kept finding images
  whose blobs were missing. `--dry-run` prints the plan.
- **An offline snapshot, if the nodes are already stopped.** In 2026-10 the cluster was found stopped
  (a deliberate maintenance window), which made the rollback anchors clean: PVE snapshots of all three
  VMs with `vmstate=0` **and** `mise run tf-snapshot` went down *before* power-on.
- **Bump the two pins by hand** (`terraform/variables.tf`): `talos_version`, `k8s_version`. Renovate is
  deliberately disabled for both — `k8s_version` is not inert, it drives `talos_machine_configuration`
  and the `kube-*` images, so a merge plus any `terraform apply` flips the control plane on up to three
  nodes at once. See `renovate.json5`'s `packageRules` for the reasoning and this page for the procedure.
- **Validate the machine config against the target Talos, not the current one.** 1.14 moved kubelet
  config, labels, taints and the service range into typed documents; our patches hit exactly that. Render
  the config for the target version and diff it before any `terraform apply` — in the event 1.14 still
  accepted `v1alpha1` and zero changes were needed, but the check is the point, not the outcome.

## One node at a time

`talosctl upgrade` reflashes the OS from the schematic's installer image; the machine config survives.

```bash
NODE=192.168.9.12 # cp-2 first, then .10 (cp-0), then .11 (cp-1)
# the schematic ids are content-addressed and live in terraform/control-plane.yaml.tpl / main.tf;
# `mise run verify-images --dry-run` reads them out and cross-checks outputs.tf
talosctl -n $NODE upgrade --image factory.talos.dev/installer/<schematic>:<talos_version>
```

Gate between nodes on all four, not just the first:

```bash
talosctl -n $NODE version                       # the new Talos
talosctl -n $NODE etcd health                   # member healthy
kubectl get node home-cp-N                      # Ready
kubectl get pods -A -o wide | grep home-cp-N    # nothing Pending/CrashLoop
```

Then `terraform apply` with the bumped `talos_version` to keep the config's source of truth aligned —
expect only `talos_machine_configuration_apply` changes, and inspect the plan for VM drift before
approving.

## The k8s minor, in more than one step

`talosctl upgrade-k8s` **refuses a two-minor jump**, so 1.33 → 1.35 was two orchestrated steps
(1.33.3 → 1.34.13 → 1.35.10). Each step's image references must be given explicitly when the defaults are
unreachable from the nodes; `mise run verify-images` is what lists the exact set to pass.

`upgrade-k8s` sequences correctly on its own — control-plane static pods first, then kubelets node by
node — so the gate is the same three commands as above, plus the operand itself
(`kubectl get cluster -n database`: the window moved `pg-cluster`, which ADR-0057 later copied to `pg`).
A k8s bump does not restart the database beyond the ordinary kubelet evictions.

## What the window actually hit

Nine findings, all of which cost time, none of which a plan predicted. Kept because each one is a trap
the next window can walk into:

1. **The NAS-side proxy registry wedged under concurrent pulls** (three times). Serial per-node
   `talosctl image pull` never corrupted; three nodes pulling blobs at once did. An app restart unwedged
   it every time. The registry itself is retired now ([ADR-0026](adr/0026-registry-retired-images-from-upstream.md)),
   but "pull serially and attribute a failure to its node" is why `verify-images` is serial.
2. **Two minor steps, not one** — see above; the single-jump assumption was simply wrong.
3. **Three system-image wedges on the no-WAN node**, all first-ever pulls: etcd (Talos 1.14 bumped etcd
   to 3.7.3), the `pause` sandbox, and kubelet (which defaults to `ghcr.io`). Two of them are now pins in
   `terraform/control-plane.yaml.tpl`; the third is why mirror config is declared in machine config rather
   than written by a pod.
4. **`cluster.proxy.disabled: true` had always been missing.** Cilium's install-time deletion of the
   kube-proxy DaemonSet had masked it until `upgrade-k8s`' manifest phase resurrected kube-proxy, which
   then raced Cilium.
5. **`talosctl upgrade`'s default drain aborts on CNPG's PodDisruptionBudget** and leaves the node
   cordoned. Moving the postgres pod off the target node first, then `--drain=false` with manual
   cordon/uncordon, is the working shape.
6. **A fail-closed admission webhook blocked all pod creation during the cordon window** — including the
   ones the recovery needed. Uncordoning is what unblocks it; a webhook does not distinguish "the cluster
   is missing a node" from "this pod is bad".
7. **The peer-distribution mirror directory is generated by Talos**, and a pod that writes it gets its
   work deleted on the next apply — silently, because mirror misses fall back upstream. The declaration
   moved into machine config.
8. **The nvidia schematic id survived the OS bump** (content-addressed on the extension set), so no
   rebuild was needed; the driver came up on the new kernel.
9. **A chart that renames an image repository** (Cilium 1.19's operator) renders a doubled suffix if the
   old `values` override is left in place. Read the first render, not the third retry.

## Rollback

- **One node's OS:** restore that VM's PVE snapshot. A same-node restore keeps the etcd member identity.
- **The k8s minor:** `talosctl upgrade-k8s --to <previous>` — supported by the same orchestration, rarely
  exercised. Prefer fixing forward unless etcd or data integrity is at stake.
- **Data:** the postgres PVC is untouched by an OS or k8s upgrade. A pre-window `truenas-csi` snapshot is
  insurance, not a step.

## The pins belong to this window, not to Renovate

`talos_version` and `k8s_version` carry `renovate:` annotations that are *documentation* — the
`packageRules` entry disables both, because a bot cannot schedule a maintenance window and
`k8s_version` is not inert. The same goes for the `talosctl`/`kubectl` pins in `.mise/config.toml`, which
match by `depName`: they move with a cluster upgrade and never on their own.
