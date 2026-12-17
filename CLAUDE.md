# home-ops

Flux GitOps repo for a bare-metal **Talos Linux** homelab (3 nodes, Cilium CNI, Envoy Gateway edge, Gateway API). No application code — everything is declarative YAML (Kustomize + Helm) and Terraform. See `CONTEXT.md` for the glossary and `docs/adr/` for decisions.

## Repo layout

- `clusters/<name>/` — Flux root sync (`flux-system/`) + infra pivot (`infra-pivot.yaml`) + App Registry (`app-registry.yaml`, a ResourceSet — app registration is one row there).
- `infrastructure/<component>/` — cluster infra, one dir per component.
- `apps/<app>/` — self-hosted apps, one dir per app (the app is its own namespace).
- `terraform/` — PVE + Talos provisioning.

## Secrets

All secrets are **SOPS**-encrypted (`.sops.yaml`). Flux decrypts in-cluster via its SOPS key. To view one locally: `sops -d <file>.sops.yaml`. Never commit plaintext secrets. Database passwords follow the **Role-Password Mirror** (CONTEXT.md): apps read the reflector-mirrored `<app>-role-password` Secret via env `secretKeyRef` — never copy the cnpg password into an app-local SOPS file. Rotation = edit the one source SOPS file; propagation (cnpg reload → mirror → reloader) is automatic.

The sops age private key is chezmoi-managed (`dot_config/sops/age/encrypted_private_keys.txt.age` → `~/.config/sops/age/keys.txt`); the recipient is post-quantum (`age1pq1…`, ADR-0054) and the cluster's `sops-age` Secret is the one hand-made object — rotation is a recorded procedure in `docs/agents/commands.md`, two identities before the first re-wrapped file, none after. Terraform has **no `terraform.tfvars`** (ADR-0011). Its R2 credential is `terraform/r2-credentials.sops.yaml` — the S3 pair only; each root's `backend.tf` supplies the bucket, key and endpoint. `scripts/bin/terraform` decrypts it and maps the pair to `AWS_*` **inside the terraform process alone**, and `mise run tf-apply` is the only path that reaches `terraform` with them (the gate is `scripts/tfgate.py`, which `mise run tf-apply` / `tf-cloudflare-apply` / `tf-snapshot` name directly — there is no shell pass-through, #546): there is no `.envrc` and no direnv, because an ambient `AWS_*` pair changes what every AWS-aware tool on the machine believes it can do (ADR-0011 records the measurement, the shim's header the reasoning). A hand-run `terraform` in the repo therefore carries no state credentials and says so — use the gate, or `PATH="$PWD/scripts/bin:$PATH"`. The PVE token still comes from `~/.config/zsh/env.d/private_*.zsh.age` (interactive shell). One credential stays out of the shell for the same reason: the Cloudflare edge root keeps its two in `terraform/cloudflare/secrets.sops.yaml`, decrypted only by `mise run tf-cloudflare-apply` — an env var would make terraform silently authenticate as the wrong identity.

The **node registry credential** (ADR-0029 — one ghcr identity per node, inherited by every pod's pull) follows that same exception, for a different reason: it is not needed by any shell tool, and it is needed by every node. It lives in `terraform/registry-credentials.sops.yaml` beside the PVE root and is decrypted only by `mise run tf-apply` into `TF_VAR_ghcr_token`/`TF_VAR_dockerhub_token`. `ghcr_token` has no default, so a checkout without the file fails at `plan` instead of converging the nodes back to anonymous pulls. Rotation = `sops edit` + one apply; never a per-app `imagePullSecrets` (ADR-0027 D1).

## Commands

There is no build/test step — this is IaC. The useful checks are:

```bash
# Bootstrap the toolchain on a fresh clone. `mise trust` comes FIRST: an untrusted
# config is refused by `mise run` / `mise current` — this repo's gate included — so
# nothing below applies until the checkout is trusted.
mise trust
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
```

> Read a registry ROW with `rg -n -A12 'name: <app>' clusters/home/app-registry.yaml`, not the whole file — it is 27 KB of comments, one row of which is yours. > And stage first: `scripts/lint.py` judges what git TRACKS, so an untracked app dir does not exist to it and its row reads as `points at missing apps/<app>`.

> The edge prose that used to sit here — the per-PoP probe, the WAF skip — is ADR-0051's
> subject now: the public surface is an allowlist derived from the registry rows (the `public: true`
> rows plus the rowless `router-ssh` origin), so `$my_vps` only decides the WAF skip, never a
> redirect. `docs/edge-debugging.md` is the probe.

Everything else — the Flux cluster checks, the GPU runbook, the cluster audits, talking to `pg` (the `exec -i … <<'SQL'` shape that works and the four that don't), image verification, the edge probes, both Terraform roots — is in `docs/agents/commands.md`, and `mise tasks` lists every task with a one-line description.

Mutating cluster operations (`kubectl apply`, `flux reconcile`, `flux suspend`, `terraform apply`) change live state — run them deliberately, not as a formatter. **A merge to `main` is one of them**: Flux applies it, so a PR that changes what a workload connects to (a DSN, a Service name, an image) is the cutover itself, and the quiesce belongs inside that PR or the change ships inside the window — the 2026-12-05 storage migration learned this when an unrelated merge rolled 13 apps at once (`docs/storage-snapshots.md` › "The cutover is a merge"). Apply Terraform through `mise run tf-apply`, not bare `terraform apply` (ADR-0011): the gate is what stops a stale checkout from silently converging the cluster, since Talos `apply-config` reconciles in place without a reboot or an error.

## Conventions

- Canonical formatter is **oxfmt** (`.oxfmtrc.json`, printWidth 120 carried over from the prettier era — ADR-0007); markdown and `.mise/` are excluded, `*.sops.yaml` is intentionally included (decrypt byte-identity verified, see ADR). Hooks are **lefthook** (`lefthook.yml`): pre-commit formats + lints (actionlint/ruff/shellcheck/zizmor/embedded-yaml) plus `secrets` (betterleaks, rules in `.betterleaks.toml`), `domain` (`scripts/domain-scan.py`), and `yaml-lint` (yamllint, profile in `.yamllint`), commit-msg runs `cog verify` (rules in `cog.toml`), pre-push runs `scripts/validate.sh` — which carries the same floors over EVERY file (`validate:ruff`, `validate:shellcheck`, `validate:embeddedyaml`, `validate:embeddedpy`); `ruff.toml` is the one rule set, and the Python that ships in ConfigMaps is real `.py` files beside their manifests whose YAML blocks are generated (ADR-0090). Run `oxfmt --write .` if a hook fails; `LEFTHOOK=0` skips hooks in a hurry. The three newer checks are **local-only on purpose** (ADR-0007's 2026-12-05 amendment): a commit made on GitHub's web editor gets no yaml or secret gate.
- The Python programs that ship in ConfigMaps (egress canary, hath proxy, qbittorrent's three, rauthy-pam-sync, cnpg-reaper) live as `<name>.py` beside their ConfigMap manifest; the `data.<name>.py` block is generated — edit the `.py`, run `uv run scripts/embeddedpy.py --write`, and `validate:embeddedpy` fails the push on drift (ADR-0090).
- Before writing or reordering a YAML manifest, read `.agents/instructions/sorting.instructions.md`: top-level and `metadata` order are enforced by `scripts/lint.py` check 20, per-kind field order is modelled by no check — mirror a neighbouring file in the same directory.
- Leading `---` document marker is a convention here — don't let tools strip it, and yamllint's `document-start` now enforces it at error level.
- New app needing the shared media mount: add a row to `clusters/home/hardlink-substrate.yaml` (the substrate ResourceSet) — never copy a PV+PVC file. Row removal needs manual `kubectl -n <app> delete pvc media && kubectl delete pv media-hardlink-substrate-<app>` (both prune markers block automatic GC — the operator's GC honors only `fluxcd.controlplane.io/prune`, so the kustomize key alone would NOT have been enough; NFS data on TrueNAS is never touched).

## Agent skills

### Issue tracker

Issues live as GitHub issues on `2017fighting/home-ops`, driven by the `gh` CLI. A design is an issue, never a file: there is no design-doc tree, and `scripts/lint.py` check 16 fails any `docs/**/plans|specs` path (ADR-0087 deleted the retired record; `docs/adr/` holds decisions, `CONTEXT.md` holds terms). See `docs/agents/issue-tracker.md`.

### PR checks and the merge bar

The checks a PR runs, the bar it clears before a human merges it, and what a reviewer looks for. See `docs/agents/pr-checks.md`.

### Triage labels

`needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix` — the label string equals the role name. See `docs/agents/triage-labels.md`.

### Domain docs

Single-context: root `CONTEXT.md` + `docs/adr/`. See `docs/agents/domain.md`.
