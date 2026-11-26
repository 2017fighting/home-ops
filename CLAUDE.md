@.agents/instructions/sorting.instructions.md

# home-ops

Flux GitOps repo for a bare-metal **Talos Linux** homelab (3 nodes, Cilium CNI, Traefik v3 edge, Gateway API). No application code — everything is declarative YAML (Kustomize + Helm) and Terraform. See `CONTEXT.md` for the glossary and `docs/adr/` for decisions.

## Repo layout

- `clusters/<name>/` — Flux root sync (`flux-system/`) + infra pivot (`infra-pivot.yaml`) + App Registry (`app-registry.yaml`, a ResourceSet — app registration is one row there).
- `infrastructure/<component>/` — cluster infra, one dir per component.
- `apps/<namespace>/` — self-hosted apps by themed namespace.
- `terraform/` — PVE + Talos provisioning.

## Secrets

All secrets are **SOPS**-encrypted (`.sops.yaml`). Flux decrypts in-cluster via its SOPS key. To view one locally: `sops -d <file>.sops.yaml`. Never commit plaintext secrets. Database passwords follow the **Role-Password Mirror** (CONTEXT.md): apps read the reflector-mirrored `<app>-role-password` Secret via env `secretKeyRef` — never copy the cnpg password into an app-local SOPS file. Rotation = edit the one source SOPS file; propagation (cnpg reload → mirror → reloader) is automatic.

The sops age private key is chezmoi-managed (`dot_config/sops/age/encrypted_private_keys.txt.age` → `~/.config/sops/age/keys.txt`). Terraform has **no `terraform.tfvars`** (ADR-0011). The R2 credential lives in `terraform/r2-credentials.sops.yaml` — an R2 object token (Object Read & Write, scoped to `home-ops-tfstate`), i.e. just the S3 pair; the bucket, key and endpoint come from each root's `backend.tf`, so the account id is not stored anywhere new. The pair does everything: the state backend (through the shim) and the encrypted archive upload (`scripts/tf-snapshot.sh`, which stopped using wrangler because the Cloudflare REST API refuses this token shape — measured 2026-11-26, S3 200 / REST 403). `scripts/bin/terraform` decrypts it and maps the pair to `AWS_*` **inside the terraform process alone**; the gate (`scripts/tf-apply.sh`) is the only thing that puts that shim on PATH. There is no `.envrc` and no direnv — a credential is attached to the process that needs it, never to a shell or a working directory. That is the point: pi reads an ambient `AWS_ACCESS_KEY_ID`/`AWS_SECRET_ACCESS_KEY` pair as "this machine has AWS credentials" and then offers the whole amazon-bedrock catalogue (`claude-sonnet` included), measured 2026-11-04 at 66 → 263 available models. A hand-run `terraform` inside the repo therefore has no state credentials and fails loudly; use `PATH="$PWD/scripts/bin:$PATH" terraform …` or the gate. The PVE token still arrives from `~/.config/zsh/env.d/private_*.zsh.age` (interactive shell). One exception, on purpose: the Cloudflare edge root keeps its two credentials in `terraform/cloudflare/secrets.sops.yaml` (SOPS, decrypted only by `mise run tf-cloudflare-apply`) rather than in `env.d`, because `CLOUDFLARE_API_TOKEN` is already exported there as a `cfut_` user token for wrangler — an env var would make terraform silently authenticate as the wrong identity.

The **node registry credential** (ADR-0029 — one ghcr identity per node, inherited by every pod's pull) follows that same exception, for a different reason: it is not needed by any shell tool, and it is needed by every node. It lives in `terraform/registry-credentials.sops.yaml` beside the PVE root and is decrypted only by `mise run tf-apply` into `TF_VAR_ghcr_token`/`TF_VAR_dockerhub_token`. `ghcr_token` has no default, so a checkout without the file fails at `plan` instead of converging the nodes back to anonymous pulls. Rotation = `sops edit` + one apply; never a per-app `imagePullSecrets` (ADR-0027 D1).

## Commands

There is no build/test step — this is IaC. The useful checks are:

```bash
# Bootstrap the toolchain on a fresh clone (installs tools + lefthook git hooks)
mise install

# The whole test surface — run this before pushing. Identical to what the
# Validate workflow runs on push/PR (.github/workflows/validate.yml), and to the
# pre-push hook, so a local pass and a green CI run mean the same thing.
bash scripts/validate.sh

# Format (oxfmt is the canonical formatter — style migrated from prettier,
# see docs/adr/0007)
oxfmt --check .

# Render/validate manifests locally (kustomize builds the same way Flux does)
mise run render apps/<app>                  # app dirs are PLAIN roots (no
                                            # kustomization.yaml — Flux autodetects
                                            # every *.yaml), so `kustomize build
                                            # apps/<app>` no longer works
kustomize build infrastructure/<component> | kubectl apply --dry-run=client -f -
flux build kustomization <name>             # from the path Flux would sync

# Flux health (live cluster)
flux check
flux get kustomizations -A
flux get helmreleases -A

# The GPU: both GPU apps (jellyfin, immich-ML) pin cp-1 with an inline nvidia.com/gpu limit, so
# a cp-1 outage means those two pods are Pending until it returns — accepted (ADR-0039 retired
# the CPU-form switch: the CPU form had nowhere to run). The device runbook is docs/gpu.md.
mise run vmq 'DCGM_FI_DEV_GPU_UTIL'          # the device is alive and doing work
kubectl get node home-cp-1 -o jsonpath='{.status.allocatable.nvidia\.com/gpu}'   # 4

# Cluster audits: objects that exist in the cluster but are declared nowhere
# (ADR-0016) — namespaces, and volumes that outlive their claim. Neither is part of
# validate.sh: that pass is offline by design, and these need a cluster. Both exit 1
# on anything found and 2 when they cannot run.
mise run ns-audit
mise run pv-audit

# Pre-upgrade image verification (#166; read-only since the registry retired, #223): the
# kube-*/kubelet set for EVERY k8s minor step between the cluster's current version
# and the target, both Image Factory installer schematics — pulled for real on every
# node, serially. A manifest that answers 200 proves nothing. Not in validate.sh (it
# needs the live cluster and really pulls; that pass is offline by design). Running it
# against the current versions is the idempotency check. --dry-run prints the plan.
mise run verify-images --dry-run
mise run verify-images --talos v1.14.5 --k8s v1.35.10

# Terraform (PVE/Talos provisioning only) — state is in R2 (two roots, two keys in the
# same bucket: `terraform/terraform.tfstate` and `terraform/cloudflare/terraform.tfstate`
# — ADR-0020). PVE creds come from the global chezmoi env.d (interactive shell). Anything
# that READS STATE needs the R2 credential, which only the shim has (ADR-0011, #361):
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

Mutating cluster operations (`kubectl apply`, `flux reconcile`, `flux suspend`, `terraform apply`) change live state — run them deliberately, not as a formatter. Resetting cp-1's Tesla P4 after a hard VM reset is a PVE-host operation with its own ordering rule — `docs/gpu.md`. Apply Terraform through `mise run tf-apply`, not bare `terraform apply` (ADR-0011): the gate is what stops a stale checkout from silently converging the cluster, since Talos `apply-config` reconciles in place without a reboot or an error.

## Conventions

- Canonical formatter is **oxfmt** (`.oxfmtrc.json`, printWidth 120 carried over from the prettier era — ADR-0007); markdown and `.mise/` are excluded, `*.sops.yaml` is intentionally included (decrypt byte-identity verified, see ADR). Hooks are **lefthook** (`lefthook.yml`): pre-commit formats + lints (actionlint/shellcheck/zizmor), pre-push runs `scripts/validate.sh`. Run `oxfmt --write .` if a hook fails; `LEFTHOOK=0` skips hooks in a hurry.
- Leading `---` document marker is a convention here — don't let tools strip it.
- New app needing the shared media mount: add a row to `clusters/home/hardlink-substrate.yaml` (the substrate ResourceSet) — never copy a PV+PVC file. Row removal needs manual `kubectl -n <app> delete pvc media && kubectl delete pv media-hardlink-substrate-<app>` (both prune markers block automatic GC — the operator's GC honors only `fluxcd.controlplane.io/prune`, so the kustomize key alone would NOT have been enough; NFS data on TrueNAS is never touched).

## Agent skills

### Issue tracker

Issues live as GitHub issues on `2017fighting/home-ops`, driven by the `gh` CLI. See `docs/agents/issue-tracker.md`.

### Triage labels

The default five-role vocabulary, each label string equal to its role name. See `docs/agents/triage-labels.md`.

### Domain docs

Single-context: root `CONTEXT.md` + `docs/adr/`. See `docs/agents/domain.md`.

### Retired: superpowers

No superpowers, and nothing new under `docs/superpowers/`. That tree is a **frozen historical record** (34 plans/specs from the retired SDD tooling, ADR-0028): a design is a GitHub issue (above), a decision is `docs/adr/`, a domain term is `CONTEXT.md`. `scripts/lint.py` check 16 fails on any added or removed file there and on a missing tombstone — read `docs/superpowers/README.md` before touching the directory, and don't reopen it as a place to write.
