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

The sops age private key is chezmoi-managed (`dot_config/sops/age/encrypted_private_keys.txt.age` → `~/.config/sops/age/keys.txt`). Terraform has **no `terraform.tfvars`** (ADR-0011): the PVE token and the R2 state-backend credentials arrive as environment variables from `~/.config/zsh/env.d/private_*.zsh.age`, so `terraform` runs from an interactive shell.

## Commands

There is no build/test step — this is IaC. The useful checks are:

```bash
# Bootstrap the toolchain on a fresh clone (installs tools + lefthook git hooks)
mise install
python3 -m pip install --user pyyaml   # one-time, for scripts/lint.py

# Format (oxfmt is the canonical formatter — style migrated from prettier,
# see docs/adr/0007)
oxfmt --check .

# Render/validate manifests locally (kustomize builds the same way Flux does)
kustomize build infrastructure/<component> | kubectl apply --dry-run=client -f -
flux build kustomization <name>             # from the path Flux would sync

# Flux health (live cluster)
flux check
flux get kustomizations -A
flux get helmreleases -A

# Terraform (PVE/Talos provisioning only) — state is in R2, credentials come from
# the shell env, so run these from an interactive shell (ADR-0011)
terraform -chdir=terraform validate
terraform -chdir=terraform fmt -check
terraform -chdir=terraform plan
mise run tf-apply                          # gated apply: clean tree + ff-only pull + plan review
```

Mutating cluster operations (`kubectl apply`, `flux reconcile`, `flux suspend`, `terraform apply`) change live state — run them deliberately, not as a formatter. Apply Terraform through `mise run tf-apply`, not bare `terraform apply` (ADR-0011): the gate is what stops a stale checkout from silently converging the cluster, since Talos `apply-config` reconciles in place without a reboot or an error.

## Conventions

- Canonical formatter is **oxfmt** (`.oxfmtrc.json`, printWidth 120 carried over from the prettier era — ADR-0007); markdown and `.mise/` are excluded, `*.sops.yaml` is intentionally included (decrypt byte-identity verified, see ADR). Hooks are **lefthook** (`lefthook.yml`): pre-commit formats + lints (actionlint/shellcheck/zizmor), pre-push runs `scripts/validate.sh`. Run `oxfmt --write .` if a hook fails; `LEFTHOOK=0` skips hooks in a hurry.
- Leading `---` document marker is a convention here — don't let tools strip it.
- New app needing the shared media mount: add a row to `clusters/home/hardlink-substrate.yaml` (the substrate ResourceSet) — never copy a PV+PVC file. Row removal needs manual `kubectl -n <app> delete pvc media && kubectl delete pv media-hardlink-substrate-<app>` (the prune-disabled marker blocks automatic GC; NFS data on TrueNAS is never touched).
