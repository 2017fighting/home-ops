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

## Commands

There is no build/test step — this is IaC. The useful checks are:

```bash
# Format (pre-commit hook runs this too; prettier is the canonical formatter,
# NOT yamlfmt — yamlfmt strips the leading `---` convention)
prettier --check .

# Render/validate manifests locally (kustomize builds the same way Flux does)
kustomize build infrastructure/<component> | kubectl apply --dry-run=client -f -
flux build kustomization <name>             # from the path Flux would sync

# Flux health (live cluster)
flux check
flux get kustomizations -A
flux get helmreleases -A

# Terraform (PVE/Talos provisioning only)
terraform -chdir=terraform validate
terraform -chdir=terraform fmt -check
terraform -chdir=terraform plan
```

Mutating cluster operations (`kubectl apply`, `flux reconcile`, `flux suspend`, `terraform apply`) change live state — run them deliberately, not as a formatter.

## Conventions

- YAML formatter is **prettier** (`.prettierrc.yaml`), enforced by `.githooks/pre-commit`. Run `prettier --write .` if the hook fails.
- Leading `---` document marker is a convention here — don't let tools strip it.
- New app needing the shared media mount: add a row to `clusters/home/hardlink-substrate.yaml` (the substrate ResourceSet) — never copy a PV+PVC file. Row removal needs manual `kubectl -n <app> delete pvc media && kubectl delete pv media-hardlink-substrate-<app>` (the prune-disabled marker blocks automatic GC; NFS data on TrueNAS is never touched).
