#!/usr/bin/env bash
# One gated Terraform apply (ADR-0011) — both roots, one implementation (#361).
#
# WHAT THIS REPLACES. Until 2026-11-26 the gate was TWO ~100-line `run` strings in
# .mise/config.toml — `tf-apply` and `tf-cloudflare-apply` — and they had already
# drifted: one destroy guard read `.resource_changes` with jq and exempted
# proxmox_download_file, the other matched the JSON text with grep (so a failed
# `terraform show` read as "no deletes"); only one root archived its state
# afterwards. The gate is what stands between a stale checkout and live VMs, so two
# copies is two chances for it to be weaker in one root.
#
# WHAT IS ROOT-SPECIFIC: exactly the `case` block below — credentials, destroy
# exemptions, post-checks. Everything else (clean tree, ff-only pull, version pin,
# credential preflight, init, plan -detailed-exitcode, guard, prompt, apply) is ONE
# body, so a difference between two roots is visible in one block instead of hidden
# by distance. Adding a root = adding a branch, not a third copy.
#
# CREDENTIALS ARE NOT AMBIENT. There is no .envrc any more: this script puts
# scripts/bin first on PATH for ITS OWN PROCESS, so every `terraform` below is the
# shim. The shim decrypts terraform/r2-credentials.sops.yaml and maps the R2 state
# pair to AWS_* inside the terraform process alone (ADR-0011). A hand-run
# `terraform` outside this script therefore has no state credentials and fails
# loudly — which is the point: the alternative was a shell that silently had them.
#
# Usage: bash scripts/tf-apply.sh terraform
#        bash scripts/tf-apply.sh terraform/cloudflare
# Both are wrapped by `mise run tf-apply` / `mise run tf-cloudflare-apply`.
set -euo pipefail

REPO_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
PATH="$REPO_ROOT/scripts/bin:$PATH"
export PATH
cd "$REPO_ROOT"

root="${1:-}"
label="tf-apply"
die() { printf '%s: %s\n' "$label" "$1" >&2; exit 1; }

# ---- the ONE statement of what differs between roots -------------------------
# `exempt_types` — destroy/replace types this root expects routinely (jq array).
# `post`         — post-apply checks, in order. `snapshot` is in BOTH: R2 has no
#                  object versioning, so the archive is the only recoverable copy.
# `creds`        — the provider credentials function defined below (state-backend
#                  credentials are the shim's, for both roots, and not here).
case "$root" in
    terraform)
        label="tf-apply"
        exempt_types='["proxmox_download_file"]'
        post="snapshot spegel"
        creds="main_credentials"
        ;;
    terraform/cloudflare)
        label="tf-cloudflare-apply"
        exempt_types='[]'
        post="snapshot"
        creds="cloudflare_credentials"
        ;;
    *)
        die "usage: bash scripts/tf-apply.sh <terraform|terraform/cloudflare>"
        ;;
esac

# PVE provider trio + the node registry credential (ADR-0029). Paths are relative
# to the root, which is where this function is called from.
main_credentials() {
    # PVE trio: still global, chezmoi env.d, interactive shell only.
    for v in PROXMOX_VE_ENDPOINT PROXMOX_VE_API_TOKEN PROXMOX_VE_INSECURE; do
        [ -n "${!v:-}" ] || die "$v is unset — run this from an interactive shell (chezmoi env.d)"
    done
    # Node registry credentials live in registry-credentials.sops.yaml beside this
    # root and are decrypted into THIS process only, the Cloudflare root's pattern.
    # Never fatal to skip decrypting — fatal to proceed without it: the plan would
    # drop the RegistryAuthConfig documents, Talos would reconcile that as success,
    # and every private ghcr pull would start failing anonymously hours later.
    [ -r registry-credentials.sops.yaml ] || die "registry-credentials.sops.yaml missing — it holds the node registry credential (ADR-0029). Create it with: printf 'GHCR_USERNAME: 2017fighting\nGHCR_TOKEN: <read:packages PAT>\n' | sops --filename-override registry-credentials.sops.yaml -e /dev/stdin > registry-credentials.sops.yaml"
    sops -d registry-credentials.sops.yaml >/dev/null 2>&1 || die "cannot decrypt registry-credentials.sops.yaml (age key missing? see CLAUDE.md Secrets)"
    TF_VAR_ghcr_username=$(sops -d --extract '["GHCR_USERNAME"]' registry-credentials.sops.yaml) || die "cannot decrypt GHCR_USERNAME"
    TF_VAR_ghcr_token=$(sops -d --extract '["GHCR_TOKEN"]' registry-credentials.sops.yaml) || die "cannot decrypt GHCR_TOKEN"
    [ -n "$TF_VAR_ghcr_token" ] || die "GHCR_TOKEN decrypted empty"
    export TF_VAR_ghcr_username TF_VAR_ghcr_token
    # Docker Hub is OPTIONAL (ADR-0029 D3): present or absent, never half — a token
    # without its username would render `username: ""` and fail at the first pull.
    if sops -d --extract '["DOCKERHUB_TOKEN"]' registry-credentials.sops.yaml >/dev/null 2>&1; then
        TF_VAR_dockerhub_username=$(sops -d --extract '["DOCKERHUB_USERNAME"]' registry-credentials.sops.yaml) || die "DOCKERHUB_TOKEN present but DOCKERHUB_USERNAME cannot be decrypted — write both or neither"
        TF_VAR_dockerhub_token=$(sops -d --extract '["DOCKERHUB_TOKEN"]' registry-credentials.sops.yaml) || die "cannot decrypt DOCKERHUB_TOKEN"
        [ -n "$TF_VAR_dockerhub_username" ] && [ -n "$TF_VAR_dockerhub_token" ] || die "Docker Hub pair decrypted empty — write both or drop both (ADR-0029)"
        export TF_VAR_dockerhub_username TF_VAR_dockerhub_token
    fi
}

# The Cloudflare edge token, decrypted into THIS process only.
cloudflare_credentials() {
    # Deliberately not the shell environment: `CLOUDFLARE_API_TOKEN` is exported
    # there as a cfut_ user token for wrangler, terraform would happily use it, and
    # the failure would read as a permission error naming no cause. Rotation =
    # `sops edit secrets.sops.yaml`, then the matching pbkdf2 hash in
    # apps/authelia/configmap.yaml for the OIDC secret.
    [ -r secrets.sops.yaml ] || die "secrets.sops.yaml missing — it holds the edge token (ADR-0020)"
    CLOUDFLARE_API_TOKEN=$(sops -d --extract '["CLOUDFLARE_API_TOKEN"]' secrets.sops.yaml) || die "cannot decrypt CLOUDFLARE_API_TOKEN"
    TF_VAR_authelia_oidc_client_secret=$(sops -d --extract '["TF_VAR_authelia_oidc_client_secret"]' secrets.sops.yaml) || die "cannot decrypt the Authelia OIDC secret"
    [ -n "$CLOUDFLARE_API_TOKEN" ] || die "CLOUDFLARE_API_TOKEN decrypted empty"
    export CLOUDFLARE_API_TOKEN TF_VAR_authelia_oidc_client_secret
}

# ---- the gate, one body for both roots ---------------------------------------
# apply-config is silent, so an out-of-date template is the one failure the backend
# cannot catch. Refuse to run from anything but a current main.
if ! git -C "$REPO_ROOT" diff --quiet || ! git -C "$REPO_ROOT" diff --cached --quiet; then
    die "dirty worktree — commit or stash first"
fi
# The gate's FIRST network step, split from the fast-forward on purpose: `git pull` exits 1
# both for a diverged branch and for a line that dropped the connection, and the old single
# message called both "cannot fast-forward" — a transport failure reported as a verdict
# about the branch (the same defect class as a failed read reported as a wrong object).
# Retried for the same reason init is: on 2026-11-26 this line produced `Connection closed
# … port 22` twice while every other step was fine.
if ! git -C "$REPO_ROOT" rev-parse --abbrev-ref '@{u}' >/dev/null 2>&1; then
    die "this branch has no upstream — 'git push -u origin <branch>' once, so the gate can tell a stale checkout from a current one"
fi
fetched=""
for attempt in 1 2 3; do
    if git -C "$REPO_ROOT" fetch --quiet origin; then
        fetched=1
        break
    fi
    if [ "$attempt" -lt 3 ]; then
        printf '%s: fetching from origin failed (attempt %s) — retrying\n' "$label" "$attempt" >&2
        sleep $((attempt * 3))
    fi
done
[ -n "$fetched" ] || die "cannot reach the remote — refusing to apply a checkout this gate cannot prove is current (this is a transport failure, not a divergence; retry)"
git -C "$REPO_ROOT" merge --ff-only '@{u}' || die "cannot fast-forward — resolve divergence before applying"

# The R2 credential, for BOTH roots and for the snapshot step (#361). ONE R2 object
# token: its S3 key pair is what the shim reads state with AND what the archive
# upload signs with — the Cloudflare REST API refused this token shape (measured
# 2026-11-26: S3 GET/PUT 200, REST 403), so there is no second face to check.
# Missing or undecryptable is cannot-proceed, not a warning: the plan cannot read
# state, and the archive step would be silently absent — the one thing R2 cannot
# recover from, because it has no object versioning (ADR-0011). Checked BEFORE the
# first terraform call, so the message is this one rather than whatever the shim
# says from inside a `terraform version` substitution.
r2="$REPO_ROOT/terraform/r2-credentials.sops.yaml"
[ -r "$r2" ] || die "terraform/r2-credentials.sops.yaml is missing — it holds the R2 state-backend pair AND the snapshot token (ADR-0011); see CLAUDE.md Secrets"
r2_doc="$(sops -d "$r2" 2>/dev/null)" || die "cannot decrypt terraform/r2-credentials.sops.yaml (age key missing? ~/.config/sops/age/keys.txt)"
for k in TF_BACKEND_ACCESS_KEY_ID TF_BACKEND_SECRET_ACCESS_KEY; do
    printf '%s\n' "$r2_doc" | grep -qE "^${k}:" ||
        die "terraform/r2-credentials.sops.yaml has no $k — the gate refuses to run with half a credential (ADR-0011)"
done
unset r2_doc

# mise pins terraform in .mise/config.toml; `terraform` here is the shim (see the
# header). Both sides are stripped of a leading "v" before comparing: `terraform
# version` prints "Terraform v1.17.2" while `mise current` prints "1.17.2", so
# comparing raw strings fails on every correct setup (this gate shipped broken once).
want=$(mise current terraform | sed 's/^v//')
got=$(terraform version | head -1 | awk '{print $2}' | sed 's/^v//')
[ "$want" = "$got" ] || die "terraform $got but mise pins $want — run 'mise install'"

cd "$root"

# Providers come from a REPO-LOCAL MIRROR, so init needs no registry (#364).
#
# Measured 2026-11-26, because the obvious mechanism does not work: TF_PLUGIN_CACHE_DIR
# alone still asks registry.terraform.io for the signed checksums, and with this egress
# path flaking (`EOF` from registry.terraform.io and from GitHub release assets, twice in
# three runs) init failed on the package download. A `filesystem_mirror` does work: with
# the mirror warm, a re-init from an empty `.terraform/` finished in 9s with the registry
# unreachable, and it did not rewrite the lock.
#
# A cold mirror is the ONE remaining network step, named and retried: `terraform providers
# mirror` reads the lock and fills `.terraform-provider-mirror/` (gitignored, the shape
# `.kubeconform-cache/` already has). Init then runs with `direct` EXCLUDED, so a
# half-filled mirror fails fast instead of silently falling back to the wire — which is
# what makes the retry below cheap.
mirror="$REPO_ROOT/.terraform-provider-mirror"
mkdir -p "$mirror"
tfrc="$(mktemp -d)"
trap 'rm -rf "$tfrc"; rm -f tfplan' EXIT
cat >"$tfrc/terraformrc" <<EOF
provider_installation {
  filesystem_mirror {
    path    = "$mirror"
    include = ["registry.terraform.io/*/*"]
  }
  direct {
    exclude = ["registry.terraform.io/*/*"]
  }
}
EOF

init_from_mirror() { TF_CLI_CONFIG_FILE="$tfrc/terraformrc" terraform init -input=false >/dev/null; }
for attempt in 1 2 3; do
    if init_from_mirror; then
        break
    fi
    if [ "$attempt" -eq 3 ]; then
        die "terraform init failed after 3 attempts — the provider mirror could not be filled (registry or egress) or the R2 backend is unreachable"
    fi
    printf '%s: init from the provider mirror failed (attempt %s), filling it from the registry\n' "$label" "$attempt" >&2
    # No TF_CLI_CONFIG_FILE here ON PURPOSE: filling the mirror must reach the registry,
    # which the config above excludes.
    terraform providers mirror "$mirror" >/dev/null ||
        printf '%s: filling the provider mirror failed (attempt %s) — registry or egress\n' "$label" "$attempt" >&2
    sleep 2
done

"$creds"

# -detailed-exitcode: 0 = no changes, 2 = changes proposed, 1 = error.
set +e
terraform plan -input=false -detailed-exitcode -out=tfplan
code=$?
set -e
case $code in
    0) echo "$label: no changes."; exit 0 ;;
    2) : ;;
    *) die "plan failed ($code) — if the output above names a state lock, either another run is active or an INTERRUPTED one (timeout/SIGTERM) left it: verify nobody else is applying, then run 'terraform force-unlock <ID>'. use_lockfile keeps the lock as an object in R2 and killing terraform does NOT remove it" ;;
esac

# A replacement/destruction means someone is about to touch live objects — never a
# routine config edit. The exemption list is per root (`exempt_types` above):
# proxmox_download_file is exempt on the main root because a version bump always
# replaces the ISO artifact (old file deleted, new one downloaded) and nothing live
# depends on it — blocking there just forces the manual escape hatch on every
# talos_version bump (2026-10-31). The plan JSON is captured FIRST so a failed read
# is cannot-proceed rather than "no deletes" (the grep-shaped copy this replaces had
# exactly that hole).
plan_json="$(terraform show -json tfplan)" || die "cannot read the plan JSON — refusing to apply what this gate cannot inspect"
if printf '%s' "$plan_json" | jq -e --argjson exempt "$exempt_types" \
    '[.resource_changes[] | select(.change.actions | index("delete")) | select(([.type] - $exempt) | length > 0)] | length > 0' >/dev/null; then
    printf '%s: plan destroys or replaces something; inspect it, then apply by hand if intended\n' "$label" >&2
    exit 1
fi
unset plan_json

echo
printf 'Apply the plan above? [y/N] '
read -r answer
case "$answer" in
    y|Y) terraform apply tfplan ;;
    *) echo "$label: aborted."; exit 1 ;;
esac

# ---- post-checks, in the order the case block lists --------------------------
for check in $post; do
    case "$check" in
        snapshot)
            # Both roots (#361): the archive is the only recoverable copy of the
            # state just superseded. The key carries the root — two roots applying in
            # the same second would otherwise collide on a prefix that refuses
            # overwrites. Never fatal: the apply already succeeded, and the authority
            # is the live object, not this copy (ADR-0011).
            if ! bash "$REPO_ROOT/scripts/tf-snapshot.sh" "$root"; then
                printf '%s: WARNING snapshot failed (apply succeeded)\n' "$label" >&2
            fi
            ;;
        spegel)
            # A Talos apply regenerates cri.toml and restarts containerd — and, less
            # obviously, empties /etc/cri/conf.d/hosts of everything its CRI config
            # controller did not generate itself (#239, ADR-0027 addendum 3). That is
            # where Spegel's mirror config lives, and nothing fails when it goes:
            # mirror misses fall back to the WAN by design, so the only symptom is
            # slower pulls on a DaemonSet that still reads 3/3.
            #
            # SAY "APPLIED" FIRST when this fails (2026-11-17): the apply has already
            # succeeded and been snapshotted by the time we get here, so a bare
            # "ERROR task failed" reads as "the apply broke". The exit code stays
            # non-zero (something IS wrong) but the sentence names which half failed.
            mise run spegel-verify || die "APPLIED, post-check failed: the mirror config is missing on at least one node (#239 — the VM restart emptied /etc/cri/conf.d/hosts). Terraform and the state snapshot are DONE; recreate the spegel pods (kubectl -n spegel delete pod --all) and re-run 'mise run spegel-verify'"
            ;;
        *)
            die "unknown post-check '$check' in the per-root case — fix the case block"
            ;;
    esac
done
