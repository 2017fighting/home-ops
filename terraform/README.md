# terraform/

Provisions the 3 Talos VMs on Proxmox VE and bootstraps the cluster. Runs from
**either** workstation — state lives in Cloudflare R2, not in this directory
(ADR-0011).

## Layout

- `versions.tf` — provider pins (bpg/proxmox, siderolabs/talos, hashicorp/random).
- `backend.tf` — the R2 `s3` backend + `use_lockfile`; the only authoritative state.
- `variables.tf` — inputs, all with defaults **except the registry credential** (`ghcr_token`, ADR-0029:
  a missing credential must fail at `plan`, not converge the nodes back to anonymous pulls).
- `main.tf` — the resources: cluster secrets → machine config → 3 VMs → apply config → bootstrap → kubeconfig.
- `outputs.tf` — kubeconfig / talosconfig.
- `control-plane.yaml.tpl` — the per-node machine config template.

There is deliberately **no `terraform.tfvars`** (ADR-0011): the three credential
inputs that used to have no default are gone as variables, and bpg/proxmox reads
`PROXMOX_VE_ENDPOINT` / `PROXMOX_VE_API_TOKEN` / `PROXMOX_VE_INSECURE` from the
environment instead. Everything else already has a working default in
`variables.tf`.

## Run

From an **interactive shell inside the repo** (PVE creds come from the global
chezmoi env.d; the R2 state-backend pair lives in `terraform/r2-credentials.sops.yaml`
and is injected per-process by `scripts/bin/terraform` — no `.envrc` and no direnv):

```bash
mise run tf-apply        # git pull --ff-only → clean tree → plan gate → confirm → apply (+ snapshot)
mise run tf-snapshot     # encrypt the current state into the R2 archive prefix (after an apply, or before anything risky)
PATH="$PWD/scripts/bin:$PATH" terraform -chdir=terraform plan    # read-only; needs the SOPS env vars below
PATH="$PWD/scripts/bin:$PATH" terraform -chdir=terraform output -raw kubeconfig > ~/.kube/config   # no apply needed
```

A bare `terraform plan` needs the node registry credential and Cluster Domain decrypted by hand — `tf-apply` does this
itself, and nothing else does (ADR-0029, ADR-0082):

```bash
export TF_VAR_cluster_domain=$(sops -d --extract '["data"]["cluster_domain"]' clusters/home/flux-system/cluster-settings.sops.yaml)
cd terraform
export TF_VAR_ghcr_username=$(sops -d --extract '["GHCR_USERNAME"]' registry-credentials.sops.yaml)
export TF_VAR_ghcr_token=$(sops -d --extract '["GHCR_TOKEN"]' registry-credentials.sops.yaml)
# plus DOCKERHUB_USERNAME/DOCKERHUB_TOKEN → TF_VAR_dockerhub_* if that pair is in the file
```

`registry-credentials.sops.yaml` holds `GHCR_USERNAME` + `GHCR_TOKEN` (a `read:packages` token) and
optionally the Docker Hub pair. It is committed encrypted; create or rotate it with `sops edit`.

`mise run tf-apply` refuses to run when: the worktree is dirty, the tree is not
`--ff-only` up to date, `terraform version` is not the mise-pinned one, the
credential environment is missing, or the plan wants to replace/destroy anything.

## Notes

- **State is the authority, not a backup.** Losing it loses the record of the VMs
  and the cluster CA; it is not regenerable from git (ADR-0011).
- **R2 has no object versioning**, so the recoverable copy is
  `mise run tf-snapshot` (`scripts/tfgate.py snapshot`): it `terraform state pull`s,
  SOPS-encrypts the whole file, and pushes a timestamped key under the `archive/` prefix. That prefix
  carries an R2 bucket-lock rule (indefinite) which **refuses overwrite and
  delete** — verified: R2 answers `Delete complete` and keeps the object. So
  snapshots must always get fresh keys; never re-upload to one.
- **Never put a bucket-lock rule on a prefix covering a key Terraform writes**
  (the state key or any `.tflock`). Lock rules match by plain string prefix, so a
  rule on `…/terraform.tfstate` also covers `…/terraform.tfstate.tflock`, blocks
  the delete that releases the lock, and wedges every later run with a 409 that
  never mentions the lock rule (ADR-0011).
- Both machines may apply. The remote backend locks (R2 conditional writes) so two
  concurrent applies cannot interleave, and it hands out the newest state on every
  command — there is no "pull the state first" step to forget.
- The remaining way to get this wrong is a **stale checkout**: Talos
  `apply-config` reconciles in place with no reboot and no error, so an old
  template converges the cluster silently. Hence the `tf-apply` gate.
- VMs boot from the Talos metal ISO (`local` storage), then
  `talos_machine_configuration_apply` installs Talos to `local` (dir-backed, fast
  for etcd). GPU/nvidia arrives later via `talosctl upgrade` to an Image Factory
  schematic (see the cnpg-iscsi migration plan + ADR-0001 area).
- The state file carries cluster-admin material (CA + Talos client key). It is
  never committed; git history has never contained one.
