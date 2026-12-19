# home-ops

![Validate](https://github.com/2017fighting/home-ops/workflows/Validate/badge.svg)

Flux GitOps repository for a three-node Talos Linux homelab on Proxmox VE: Cilium as the CNI, Envoy Gateway at the edge behind a Cloudflare Tunnel, and self-hosted apps declared as HelmReleases (registered in `clusters/home/app-registry.yaml`). There is no application code — every object the cluster runs is declared here as YAML and reconciled by Flux, with secrets SOPS-encrypted and the VMs provisioned by Terraform.

## About this repository

This is the only source of truth for the cluster: Flux reads it, and a merge to `main` is a cutover.
It became public on 2026-12-19 as a **rebuild** of the private repository it replaced — every
commit's files *and messages* were filtered, with two things removed: the cluster's domain (it is
one SOPS value, `${cluster_domain}`, in `clusters/home/flux-system/cluster-settings.sops.yaml` —
see [ADR-0082](docs/adr/0082-the-cluster-domain-is-one-encrypted-value.md)) and a handful of
credentials that an early planning document had quoted verbatim. The private repository is archived
as `2017fighting/home-ops-archive` and is no longer read by anything ([ADR-0093](docs/adr/0093-this-repository-is-the-only-source-of-truth.md)).

One consequence worth knowing before you read the record: **the commit hashes and `#PR` numbers
cited in `docs/adr/` and in commit messages written before 2026-12-19 belong to the private
lineage.** The filtering rewrote every hash, so a hash from that era does not resolve here, and a
PR number names a pull request in the archive. The *decisions* are unchanged; only the identity of
the commits is.

## Requirements

- [mise](https://mise.jdx.dev) — pins and installs the whole toolchain (`kustomize`, `kubeconform`, `flux`, `flux-operator`, `talosctl`, `terraform`, `sops`, `uv`, the linters).
- `git`.
- For anything that talks to the live cluster: a kubeconfig and a talosconfig.
- For provisioning: the Proxmox VE API credentials and the R2 Terraform state pair, listed under [Configuration](#configuration).

## Installation

```bash
git clone git@github.com:2017fighting/home-ops.git
cd home-ops
mise trust
mise install
```

`mise install` also installs the lefthook git hooks, so a commit is formatted and linted and a push runs the same validation as CI.

## Configuration

Secrets are SOPS-encrypted to one post-quantum age recipient (`.sops.yaml`, `age1pq1…` — ADR-0054). Everything else comes from the environment.

- **Cluster Domain** — the zone every app is published under is not in this repository: it lives in `clusters/home/flux-system/cluster-settings.sops.yaml` and reaches the manifests as `${cluster_domain}` ([ADR-0082](docs/adr/0082-the-cluster-domain-is-one-encrypted-value.md)). A fork sets that one key and re-wraps the file to its own recipient (`sops updatekeys -y`), which is the whole of the parameterisation; nothing else spells the domain.
- **SOPS key** — the age identity at `~/.config/sops/age/keys.txt`, without which `sops -d <file>.sops.yaml` and `sops edit` fail. Never commit a plaintext secret.
- **Terraform** — `PROXMOX_VE_ENDPOINT`, `PROXMOX_VE_API_TOKEN` and `PROXMOX_VE_INSECURE` from the shell; the R2 state-backend pair lives in `terraform/r2-credentials.sops.yaml` (no `.envrc` and no direnv). `scripts/bin/terraform` (via `scripts/tfgate.py`) maps that pair to the `AWS_*` names the `s3` backend reads, inside the terraform process only ([ADR-0011](docs/adr/0011-terraform-state-backend.md)).
- **Node registry credential** — `terraform/registry-credentials.sops.yaml`, decrypted by `mise run tf-apply` alone ([ADR-0029](docs/adr/0029-node-level-registry-credentials.md)). Terraform deliberately has no `terraform.tfvars`, so an absent credential fails at `plan` instead of converging the nodes back to anonymous pulls.

Read a kubeconfig out of the remote state — no apply needed:

```bash
PATH="$PWD/scripts/bin:$PATH" terraform -chdir=terraform output -raw kubeconfig > ~/.kube/config
```

## Quick start

Render one build root exactly as Flux would apply it:

```bash
mise run render apps/jellyfin
```

App directories are plain roots with no `kustomization.yaml` — Flux autodetects every `*.yaml` in them — so `kustomize build apps/<app>` does not work; the task synthesises the file list Flux derives.

## Repository layout

| Path | What lives there |
| --- | --- |
| `clusters/home/` | Flux root: `flux-system/` (the `FluxInstance`), `app-registry.yaml` and `infra-pivot.yaml` (the two ResourceSets that render every Kustomization), `hardlink-substrate.yaml` |
| `infrastructure/<component>/` | Cluster infrastructure, one build root per component |
| `apps/<app>/` | One app per directory: `app-template` HelmRelease, HTTPRoute, ConfigMaps, SOPS secrets |
| `terraform/` | PVE + Talos provisioning; `terraform/cloudflare/` is a second root with its own state |
| `CONTEXT.md`, `docs/` | Domain glossary; ADRs, GPU and hypervisor runbooks |
| `scripts/` | Validation, consistency lint, and the cluster-side audits |

Adding an app is one row in the App Registry (`clusters/home/app-registry.yaml`); the shared template renders that row's Namespace and Kustomization. Apps that share the media dataset register in `clusters/home/hardlink-substrate.yaml` instead of declaring their own PV and PVC.

## Operating the cluster

Read-only, safe to run at any time:

```bash
flux get kustomizations -A      # has every Kustomization applied its current revision
flux get helmreleases -A
mise run vmq '<promql>'         # metrics; `vlogs` for logs, `pve-api` for the hypervisor
```

The audit tasks (`mise run ns-audit`, `pv-audit`, `va-audit`, `pvc-audit`, `dataset-audit`, `image-audit`, `spegel-verify`, `sizing-audit`) report objects that exist in the cluster or NAS but are declared nowhere — namespaces, volumes, claims, attachments, datasets — plus pods on a retired registry, missing peer-distribution config, and request sizing drift. Each exits 1 on a finding and 2 when it cannot look.

These change live state and are run deliberately, never as a side effect: `mise run tf-apply` and `mise run tf-cloudflare-apply` (both gated by a clean fast-forwarded tree and a plan review), and any bare `kubectl apply`, `flux reconcile` or `flux suspend`. Nothing in this repo writes to the cluster on its own any more — the GPU form switch that did was retired (ADR-0039).

Before a Talos or Kubernetes upgrade, `mise run verify-images --talos v1.14.5 --k8s v1.35.10` pulls the whole target image set on every node; a manifest probe proves nothing.

## Documentation

- [`CONTEXT.md`](CONTEXT.md) — the glossary: Node, Guest Freeze, Egress Identity, Gate Class, and the rest of the vocabulary used across the repo.
- [`docs/adr/`](docs/adr/) — architecture decision records; superseded ones stay as history.
- [`docs/gpu.md`](docs/gpu.md) — the Tesla P4 passthrough, its failure modes and the recovery runbook; [`docs/hypervisor.md`](docs/hypervisor.md) — host capacity, block layer, the guest-freeze runbook, and the host rebuild on ext4 + LVM-thin ([ADR-0038](docs/adr/0038-pve-host-rebuild-9-2-ext4-lvm-thin.md)).
- [`terraform/README.md`](terraform/README.md) and [`terraform/cloudflare/README.md`](terraform/cloudflare/README.md) — state, the apply gate, and the edge's manual switches.
- [`docs/talos-upgrades.md`](docs/talos-upgrades.md) — the Talos/k8s upgrade order, the downtime budget, and the traps the 2026-10 window hit; `mise run verify-images` is its pre-flight.

## Testing

```bash
bash scripts/validate.sh
```

Renders every build root the way Flux does, schema-validates the result with kubeconform, runs the consistency lint (`scripts/lint.py`) over the registry/namespace/gate/database seams, and runs the offline contract suites the pass spells out as stages in `.mise/config.toml` — the audits', the namespace guardrail's, the renderer's, the stage list's own, plus shellcheck, ruff (`ruff.toml`; also over the Python embedded in ConfigMaps), embedded-YAML validation, and the lancache drift check. `mise run validate:checks` is that list by hand (and `mise run domain-scan` runs the local cluster-domain check over the whole tracked tree). This is the same script the pre-push hook and the Validate workflow run, so a local pass and a green CI run mean the same thing. Formatting is checked with `oxfmt --check .` (CI only; the pre-commit hook writes it).

## Contributing

Designs and bugs are GitHub issues — see [`docs/agents/issue-tracker.md`](docs/agents/issue-tracker.md) and the [triage labels](docs/agents/triage-labels.md). A decision goes in `docs/adr/`, a domain term in `CONTEXT.md`. The checks a PR runs and the merge bar it clears are in [`docs/agents/pr-checks.md`](docs/agents/pr-checks.md).
