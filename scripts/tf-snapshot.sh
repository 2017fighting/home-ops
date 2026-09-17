#!/usr/bin/env bash
# Push an encrypted snapshot of the current Terraform state to the R2 archive
# prefix (ADR-0011). Run after a successful apply, or by hand before anything
# risky. The archive prefix is append-only (an R2 bucket-lock rule refuses
# overwrite and delete there), so every snapshot gets its own timestamped key.
#
# This is the "belt" of the recovery chain, not the authority: the authority is
# the live object at terraform/terraform.tfstate in the same bucket. There is no
# bucket versioning on R2 to fall back on, which is why this exists.
#
# Reads the age recipient from .sops.yaml — the same key sops already uses.
# Pushes through wrangler (Cloudflare API token), NOT the S3 credentials, so a
# snapshot can be taken even when the backend credentials are the thing in doubt.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TF_DIR="$REPO_ROOT/terraform"
BUCKET="${TF_SNAPSHOT_BUCKET:-home-ops-tfstate}"

die() {
    printf 'tf-snapshot: %s\n' "$1" >&2
    exit 1
}

command -v terraform >/dev/null || die "terraform not found in PATH"
command -v sops >/dev/null || die "sops not found in PATH"
command -v wrangler >/dev/null || die "wrangler not found in PATH (mise install)"

# wrangler authenticates with the Cloudflare API token, not the R2 S3 pair.
for v in CLOUDFLARE_API_TOKEN CLOUDFLARE_ACCOUNT_ID; do
    [ -n "${!v:-}" ] || die "$v is unset — run this from an interactive shell (chezmoi env.d)"
done

recipient="$(grep -oE 'age1[0-9a-z]{20,}' "$REPO_ROOT/.sops.yaml" | head -1)"
[ -n "$recipient" ] || die "no age recipient found in .sops.yaml"

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
chmod 700 "$tmp"

# The remote state, exactly as the backend holds it — no local file involved.
(cd "$TF_DIR" && terraform state pull) > "$tmp/state.json"
[ -s "$tmp/state.json" ] || die "terraform state pull returned nothing"

# Encrypt whole-file: the state carries the cluster CA and a Talos client key.
# Run from $tmp so sops does not pick up the repo's .sops.yaml, whose rule
# matches only *.sops.yaml and would otherwise abort with "no matching creation
# rules" (passing --age is not enough to override a discovered config file).
(cd "$tmp" && sops -e --age "$recipient" --input-type binary --output-type binary \
    state.json > state.age)

# Timestamped key: the archive prefix rejects overwrites by design.
key="archive/$(date -u +%Y%m%dT%H%M%SZ).tfstate.age"
wrangler r2 object put "$BUCKET/$key" --file "$tmp/state.age" --remote >/dev/null

size="$(wc -c < "$tmp/state.age" | tr -d ' ')"
printf 'tf-snapshot: pushed %s (%s bytes encrypted)\n' "$key" "$size"
