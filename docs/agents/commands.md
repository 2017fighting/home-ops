# Commands

One branch per heading — run only the one you need. `mise tasks` lists every task with a one-line description; `CLAUDE.md` keeps the two commands every session needs (`mise trust` → `mise install`, then `bash scripts/validate.sh`) and the rules that make them non-optional. The invariants behind these commands — credentials, gates, why a pass is offline by design — live in `CLAUDE.md` (`## Secrets`) and `docs/adr/`.

## Manifests

Render and validate locally the way Flux does.

```bash
kustomize build infrastructure/<component> | kubectl apply --dry-run=client -f -
flux build kustomization <name>             # from the path Flux would sync
```

## Flux health (live cluster)

```bash
flux check
flux get kustomizations -A
flux get helmreleases -A
```

## The GPU

Both GPU apps (jellyfin, immich-ML) pin cp-1 with an inline `nvidia.com/gpu` limit, so a cp-1 outage means those two pods are Pending until it returns — accepted (ADR-0039 retired the CPU-form switch: the CPU form had nowhere to run). The device runbook is `docs/gpu.md`, including the ordering rule for resetting cp-1's Tesla P4 after a hard VM reset — that one is a PVE-host operation.

```bash
mise run vmq 'DCGM_FI_DEV_GPU_UTIL'          # the device is alive and doing work
kubectl get node home-cp-1 -o jsonpath='{.status.allocatable.nvidia\.com/gpu}'   # 4
```

## Cluster audits (ADR-0016)

Objects that exist in the cluster but are declared nowhere — namespaces, and volumes that outlive their claim. Neither is part of `scripts/validate.sh`: that pass is offline by design, and these need a cluster. Both exit 1 on anything found and 2 when they cannot run.

```bash
mise run ns-audit
mise run pv-audit
```

## Pre-upgrade image verification (#166)

Read-only since the registry retired (#223). The `kube-*`/`kubelet` set for EVERY k8s minor step between the cluster's current version and the target, both Image Factory installer schematics — pulled for real on every node, serially. A manifest that answers 200 proves nothing. Not in `scripts/validate.sh` (it needs the live cluster and really pulls). Running it against the current versions is the idempotency check; `--dry-run` prints the plan.

```bash
mise run verify-images --dry-run
mise run verify-images --talos v1.14.5 --k8s v1.35.10
```

## The Cloudflare edge

The edge answers differently per PoP, and "differs per PoP" is the easiest wrong conclusion here — it cost two reverts of a working gate on 2026-11-29. Pin the measurement before believing it (the general rule is in the global instructions: confounded probes invent bugs). `docs/edge-debugging.md` is the probes. There is no task to run: `mise run enroll-canary` retired with the Egress Gate (ADR-0051) — with three public names, no redirect rule reads `$my_vps` any more, so the list only decides the WAF skip and a PoP disagreeing about it is a challenge nobody solves, not a 302.

## Terraform (PVE/Talos provisioning only)

State is in R2 — two roots, two keys in the same bucket: `terraform/terraform.tfstate` and `terraform/cloudflare/terraform.tfstate` (ADR-0020). PVE credentials come from the global chezmoi `env.d` (interactive shell). Anything that READS STATE needs the R2 credential, which only `scripts/bin/terraform` has (ADR-0011, #361); `## Secrets` in `CLAUDE.md` records why it is not in the environment.

```bash
terraform -chdir=terraform fmt -check      # no state access, so no credential
PATH="$PWD/scripts/bin:$PATH" terraform -chdir=terraform validate
PATH="$PWD/scripts/bin:$PATH" terraform -chdir=terraform plan
mise run tf-apply                          # gated apply: clean tree + ff-only pull + plan review

# Cloudflare edge (Access + tunnel) — its OWN root and state (ADR-0020), same gate:
PATH="$PWD/scripts/bin:$PATH" terraform -chdir=terraform/cloudflare validate
mise run tf-cloudflare-apply               # read terraform/cloudflare/README.md BEFORE the first run

# Archive either root's state by hand (the gate does both after a successful apply):
mise run tf-snapshot                       # main root
mise run tf-snapshot terraform/cloudflare  # edge state
```
