# Machine config in Talos 1.14's one-document-per-setting format

Status: **Accepted** (2026-11-17). The record of what #274 landed — commits `33e5a3c` (the migration)
and `2c99af9` (the guard fix it exposed). This ADR is also the anchor two comments already cite:
until it existed, `terraform/control-plane.yaml.tpl` (header comment) and `terraform/main.tf` (the
nvidia patch block) carried dangling `ADR-0034` references. #175 is the umbrella spec; the migration
was the prerequisite ADR-0033's implementation record deferred to its own ticket (its stage 3 —
`KubeCoreDNSConfig enabled: false`, the kube-dns flip — rode on it).

## The problem

ADR-0033 retires the Talos bootstrap coredns by flipping a machine-config setting, and in Talos 1.14
that setting is a standalone `KubeCoreDNSConfig` document — `cluster.coredns.disabled` is not a field
at all. The talos provider's patch decoder is version-gated on that kind: 0.11.0 rejects it, 0.12.0
(the first release built on the v1.14 SDK) is the minimum that decodes it.

But provider 0.12's `talos_machine_configuration` data source generates the base config in Talos
1.13+'s split-document format — one document per subsystem (`UnattendedInstallConfig`,
`KubeNetworkConfig`, `KubePrismConfig`, `KubeProxyConfig`, `KubeFlannelCNIConfig`, …). The repo's
patches were written against the monolithic v1alpha1 config: `machine.install`, `machine.files`,
`machine.network.interfaces`, `machine.features.kubePrism`, `cluster.proxy`,
`cluster.apiServer.extraArgs`, `cluster.network.cni`, `cluster.allowSchedulingOnControlPlanes`, plus
cp-1's `machine.kernel.modules`/`machine.nodeLabels` override. Every legacy path now collided with a
document the generated base already carried. The apply refused with seven `InvalidArgument` errors —
`…is incompatible with v1alpha1 config (.machine.install)` being the shape — on all three nodes:
refused before touching a node, zero live changes, twice reverted back to 0.11.0 while the patch
layer was rewritten.

## The decision

**D1 — One document per setting.** Every legacy path became the document Talos 1.13+ spells it as:

| legacy (v1alpha1) | document |
| --- | --- |
| `machine.install.disk` / `.image` | `UnattendedInstallConfig` (disk → CEL `diskSelector.match`, `wipe: false` keeps pre-split semantics) |
| `machine.network.interfaces` (link/DHCP/addresses/VIP) | `LinkConfig` + `DHCPv4Config` + `Layer2VIPConfig` — one subsystem, three documents |
| `machine.files` CRI `.part` | `CRICustomizationConfig` (Talos now refuses a user file managing `/etc/cri/conf.d`) |
| `machine.features.kubePrism` | `KubePrismConfig` |
| `cluster.proxy.disabled` | `KubeProxyConfig.enabled: false` |
| `cluster.network.cni.name: none` | `KubeFlannelCNIConfig` + `$patch: delete` |
| `cluster.apiServer.extraArgs.oidc-*` | `KubeAuthenticationConfig` (one jwt issuer; `prefix: ""` keeps raw claim values as the flags did) |
| `cluster.allowSchedulingOnControlPlanes` | `KubeNodeConfig` with the taint deleted (below) |
| `machine.kernel.modules` | one `KernelModuleConfig` per module |
| `machine.nodeLabels` | `KubeNodeConfig.labels` |

The base still carries a legacy `MachineConfig` document for what Talos did not split (machine type,
tokens, CAs, secrets, `features`) — which is why the template repeats none of it, and why a future
setting must still go in its own document, never back into a legacy path.

**D2 — A setting that must DISAPPEAR is `$patch: delete`, never `null`.** The 1.13+ base always
emits a `KubeFlannelCNIConfig` and always emits the control-plane taint; "no flannel" and "schedule
on control planes" are expressed by deleting those — `$patch: delete` on the whole document
(flannel) and on the map key (`node-role.kubernetes.io/control-plane`). A strategic-merge `null`
leaves the key in place (verified during the migration with `talosctl validate` and the rendered
output).

**D3 — A second document of the same kind OVERRIDES; it does not field-merge.** A patch document
merges field-by-field into the matching base document, and later patches win scalar conflicts — that
is how cp-1's nvidia `installer.image` beats the base one. But two documents of the same kind *within
the patch list* do not merge with each other: the later one replaces the earlier wholesale. Observed:
the nvidia override's `UnattendedInstallConfig` originally carried only `installer.image`, and the
`provisioning.diskSelector` from the base patch's document was swallowed — `talosctl validate`
refused the result. The override therefore repeats every block it shares with the document it
overrides (`provisioning` in this case), on purpose.

**D4 — The provider version binds the config contract.** `terraform/versions.tf` pins the talos
provider `~> 0.12.0`: its version decides the document set the base carries, which decides what the
patch layer must speak. A provider bump is a config change wearing a dependency costume — it gets
the same verification gate as the migration (below), never a ride-along merge. (The pre-migration
Renovate guard #274's brief called for became moot: the provider is ≥0.12 and the patches are
document-format, so no ignore rule exists to remove.)

**D5 — Template guards are written to the variable's real type.** `%{ if allow_scheduling == "true" ~}`
compares a bool variable to a string — always false — so the `KubeNodeConfig` taint-deletion document
was silently never rendered. The guard is the plain truthiness test now. This is not a style nit; see
what it cost below.

## The verification gate

A format migration's plan is useless for correctness — it shows hash changes, not content — and a
valid config is not necessarily the intended config. The gate is two checks on the **artifact
terraform will actually send**:

1. **Offline oracle**: all three rendered configs pass `talosctl validate --mode metal`. This is what
   caught D3's swallowed `provisioning.diskSelector` — the config refused to validate.
2. **Field-by-field diff against the live config**, per node: install disk+image, kernel modules,
   node labels, addresses/VIP/DHCP, CRI fragment, kubePrism, kube-proxy, flannel, scheduling taint,
   OIDC, time sync, registry mirror+auth — zero diffs across all three nodes.

The incident that defines the gate's edge condition: the hand-built render oracle invoked the
template with `allow_scheduling = "true"` — a *string*, making the broken guard true — so the oracle
verified a document the real `templatefile` call (bool variable) never rendered. The apply landed
with all three nodes still tainted, and nothing said so until the post-flip reboot drained cp-0 and
**32 pods could not schedule anywhere** (`3 node(s) had untolerated taint(s)`). Fix `2c99af9`
cleared the taints and the pods returned. The lesson is in the gate's wording: validate and diff the
rendered artifact itself, with variables at their real types — a hand-built test that re-types the
inputs hides exactly the class of bug that occurred.

## Considered options

**Stay on provider 0.11 and the legacy patches.** The cluster was healthy; nothing forced the
migration but the future. Rejected because the future had a name: ADR-0033 stage 3 — the kube-dns
takeover — is impossible on 0.11 (the patch decoder rejects `KubeCoreDNSConfig`), and it was the
standing commitment of that ADR.

**`null` instead of `$patch: delete` for the two deletions.** More idiomatic-looking YAML that does
not work: the strategic merge leaves the key in place. Verified during the migration, not assumed.

**Minimal same-kind override, relying on the merge to carry shared blocks.** There is no such merge
between patch documents (D3) — the earlier document's omitted fields are lost and the config fails
validation.

## What a future reader would otherwise break

1. **"De-duplicating" the repeated `provisioning` block in `nvidia_patch`** (D3) drops
   `diskSelector` from cp-1's config; `talosctl validate` refuses it, but a fresh install that
   skipped the gate would have no target disk pinned.
2. **"Tidying" `$patch: delete` into `null`** (D2) resurrects flannel (racing Cilium) and the
   control-plane taint (unschedulable workloads on all three nodes) — silently, since the config
   stays valid.
3. **Rewriting a bool guard as `== "true"`**, or testing the template through an oracle that passes
   strings for bools (D5) — the 32-pod outage is this exact edit.
4. **Merging a talos provider bump as a routine Renovate change** (D4) can change the generated base
   document set; it gets validate + live diff, like any config change.
5. **Adding a new setting via a legacy v1alpha1 path** because the base still carries one
   `MachineConfig` document — that is the original seven-conflict failure, reintroduced by hand.

## Consequences

- The patch layer is longer (one document per setting, three for the network) but each setting's
  fate is local and explicit: the two deletions are visible as deletions, and no setting's behavior
  depends on a distant path in a monolith.
- The talos provider version is part of the machine-config contract, pinned and gate-checked (D4).
- ADR-0033 stage 3 is unlocked and landed: the `KubeCoreDNSConfig enabled: false` flip, the async
  partial purge, and the zero-failure DNS drill are recorded in that ADR's implementation record.
- The oracle discipline (validate + live diff on the real rendered artifact) is now the template's
  stated verification method, not just this migration's.
