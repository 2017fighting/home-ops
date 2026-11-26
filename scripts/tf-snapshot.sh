#!/usr/bin/env bash
# Push an encrypted snapshot of ONE root's Terraform state to the R2 archive prefix
# (ADR-0011). Run after a successful apply (the gate does), or by hand before
# anything risky.
#
# IT READS THE STATE OBJECT ITSELF, NOT `terraform state pull`. The `s3` backend's
# object IS the state — ADR-0011 calls it "the authority" — so the archive copy is
# that object's bytes, fetched with the S3 pair this repo already holds. The
# previous shape went through terraform, which dragged in `init`: a provider
# registry query and a provider install, on every snapshot, including the one that
# runs straight after an apply. That failed three ways on 2026-11-26 (`EOF` from
# registry.terraform.io, `EOF` from GitHub release assets, `TLS unexpected eof`
# from R2) for a job whose only dependency should be the object store. A DR script
# that cannot run when the provider registry is down is the wrong shape.
#
# HOW IT UPLOADS, AND WHY THAT CHANGED (#361). It used to go through
# `wrangler r2 object put`, i.e. the Cloudflare REST API. That requires the
# account-scoped `Workers R2 Storage: Edit` permission group, while the credential
# this repo holds is an R2 *object* token (the "Object Read & Write" policy, scoped
# to home-ops-tfstate) — and that policy is honoured by the S3 API only. Measured
# with the same token: S3 GET 200, S3 PUT 200, REST `GET /r2/buckets` 403, REST
# object PUT 403 (`Authentication error`). So both legs are S3 now, with the same
# pair terraform uses. Nothing is lost: taking a snapshot has to READ the state
# through the backend either way, so the old "a snapshot must be possible when the
# S3 pair is in doubt" reason never bought availability.
#
# The archive is append-only by BUCKET RULE, not by credential (a lock rule on
# `archive/`, ADR-0011) — that is what keeps a snapshot from being overwritten or
# deleted, and it applies to every credential alike.
#
# Usage: bash scripts/tf-snapshot.sh [root]     (default: terraform)
#        mise run tf-snapshot [root]
set -euo pipefail

REPO_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
cd "$REPO_ROOT"

root="${1:-terraform}"
# Reads and uploads are retried: the egress path dropped arbitrary TLS requests on
# 2026-11-26 (`unexpected eof`), to registry.terraform.io and GitHub as well as R2, so
# the retry is about the path rather than any one endpoint.
ATTEMPTS=5
creds="$REPO_ROOT/terraform/r2-credentials.sops.yaml"

die() { printf 'tf-snapshot: %s\n' "$1" >&2; exit 1; }
read_key() {
    sops -d --extract "[\"$1\"]" "$creds" 2>/dev/null ||
        die "cannot decrypt $1 from $creds (age key missing? ~/.config/sops/age/keys.txt)"
}

[ -d "$root" ] || die "no such root: $root (usage: bash scripts/tf-snapshot.sh [terraform|terraform/cloudflare])"
command -v sops >/dev/null || die "sops not found in PATH (mise install)"
command -v curl >/dev/null || die "curl not found in PATH"
# --aws-sigv4 is curl >= 7.75; some older builds accept the flag and sign nothing,
# so ask it rather than discovering it as a 403.
curl --help all 2>/dev/null | grep -q -- '--aws-sigv4' ||
    die "curl has no --aws-sigv4 — it is >= 7.75 only; upgrade curl (Ubuntu 22.04+ / macOS 12+ ship it)"

[ -r "$creds" ] || die "$creds is missing — it holds the R2 credential (ADR-0011)"
access_key_id="$(read_key TF_BACKEND_ACCESS_KEY_ID)"
secret_access_key="$(read_key TF_BACKEND_SECRET_ACCESS_KEY)"
[ -n "$access_key_id" ] && [ -n "$secret_access_key" ] ||
    die "$creds decrypted empty — refusing to archive without a credential"

s3() { curl -sS -m 120 --aws-sigv4 "aws:amz:auto:s3" --user "$access_key_id:$secret_access_key" "$@"; }

# WHERE THE STATE LIVES comes from the root's own backend declaration — bucket, key
# and the S3 endpoint — not from this script. The account id used to be a fourth key
# in the SOPS file; it is not a secret and already appears in both backend.tf files
# (as the endpoint's subdomain), so a copy in SOPS was a second owner of one fact.
# Reading it here means the archive follows the backend if either ever moves, and
# `TF_SNAPSHOT_BUCKET` stays only as an explicit override (a test bucket).
backend="$root/backend.tf"
[ -r "$backend" ] || die "no backend declaration at $backend — cannot tell which object holds this root's state"
backend_attr() {
    grep -oE "$1[[:space:]]*=[[:space:]]*\"[^\"]+\"" "$backend" | head -1 | sed -E 's/.*"([^"]+)".*/\1/'
}
state_key="$(backend_attr key)"
BUCKET="${TF_SNAPSHOT_BUCKET:-$(backend_attr bucket)}"
endpoint_base="$(grep -oE 'https://[A-Za-z0-9_-]+\.r2\.cloudflarestorage\.com' "$backend" | head -1)"
[ -n "$state_key" ] && [ -n "$BUCKET" ] && [ -n "$endpoint_base" ] ||
    die "$backend does not declare bucket / key / endpoints.s3 — cannot derive where this root's state lives"
base="$endpoint_base/$BUCKET"

recipient="$(grep -oE 'age1[0-9a-z]{20,}' "$REPO_ROOT/.sops.yaml" | head -1)"
[ -n "$recipient" ] || die "no age recipient found in .sops.yaml"

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
chmod 700 "$tmp"

# The state object, exactly as the backend holds it. Reads are retried: the TLS
# path to R2 dropped an arbitrary request on 2026-11-26 (`TLS unexpected eof`), and
# a dropped read must not read as "there is no state".
fetch() {
    http="$(s3 -o "$tmp/state.json" -w '%{http_code}' "$base/$state_key")" || http=""
    [ "$http" = "200" ] && [ -s "$tmp/state.json" ]
}
fetched=""
for attempt in $(seq 1 "$ATTEMPTS"); do
    if fetch; then
        fetched=1
        break
    fi
    if [ "$http" = "404" ]; then
        die "no state object at $BUCKET/$state_key — this root has never been applied (or the key is wrong); there is nothing to archive"
    fi
    if [ "$attempt" -lt "$ATTEMPTS" ]; then
        printf 'tf-snapshot: reading %s failed (%s), retrying\n' "$state_key" "${http:-transport error}" >&2
        sleep $((attempt * 2))
    fi
done
[ -n "$fetched" ] || die "could not read $BUCKET/$state_key after $ATTEMPTS attempts (last: ${http:-transport error})"

# Encrypt whole-file: the state carries the cluster CA and a Talos client key.
# Run from $tmp so sops does not pick up the repo's .sops.yaml, whose rule matches
# only *.sops.yaml and would otherwise abort with "no matching creation rules"
# (passing --age is not enough to override a discovered config file).
(cd "$tmp" && sops -e --age "$recipient" --input-type binary --output-type binary \
    state.json >state.age)

# Timestamped key, WITH the root (#361): the archive prefix refuses overwrites, so
# two roots snapshotting in the same second would otherwise collide and the second
# upload would fail. `terraform/cloudflare` becomes `terraform-cloudflare`.
size="$(wc -c <"$tmp/state.age" | tr -d ' ')"
slug="${root//\//-}"
key="archive/${slug}-$(date -u +%Y%m%dT%H%M%SZ).tfstate.age"
endpoint="$base/$key"

put() { s3 -T "$tmp/state.age" -o /dev/null -w '%{http_code}' "$endpoint"; }
remote_bytes() { s3 -I "$endpoint" 2>/dev/null | awk 'BEGIN { IGNORECASE = 1 } /^content-length:/ { print $2 }' | tr -d '\r'; }

# Upload, with the ONE retry rule an append-only prefix allows: a transport failure
# does not prove the object is absent — the request may have landed and only the
# response been lost — and the prefix refuses overwrites, so a blind re-PUT of a
# landed object comes back 403 and would read as a credential problem. Ask first.
uploaded=""
for attempt in $(seq 1 "$ATTEMPTS"); do
    if http="$(put)"; then
        case "$http" in
            2??) uploaded=1; break ;;
            *) die "upload refused: HTTP $http for $endpoint (a 403 here is the credential: an R2 object token must name this bucket)" ;;
        esac
    fi
    if got="$(remote_bytes)" && [ "$got" = "$size" ]; then
        printf 'tf-snapshot: WARNING the upload response was lost on attempt %s; the object is there, %s bytes\n' "$attempt" "$size" >&2
        uploaded=1
        break
    fi
    if [ "$attempt" -lt "$ATTEMPTS" ]; then
        printf 'tf-snapshot: upload attempt %s failed at the transport, retrying\n' "$attempt" >&2
        sleep $((attempt * 2))
    fi
done
[ -n "$uploaded" ] || die "upload failed after $ATTEMPTS attempts — the encrypted snapshot existed only in this run and was NOT archived"

# Assert the write rather than trust a 2xx: a snapshot that reports success and
# stored nothing is worse than one that fails. The read-back is retried for the same
# reason the fetch is.
read_back=""
for attempt in $(seq 1 "$ATTEMPTS"); do
    read_back="$(remote_bytes)" && [ -n "$read_back" ] && break
    if [ "$attempt" -lt "$ATTEMPTS" ]; then
        sleep $((attempt * 2))
    fi
done
# "I could not look" and "the object is wrong" are different answers, and this is a
# disaster-recovery script: the first must never be reported as the second. A PUT
# that returned 2xx after the object was absent means the object landed; failing to
# read it back is a transport fact about this machine, not evidence about the archive.
[ -n "$read_back" ] ||
    die "could NOT VERIFY the upload: $ATTEMPTS read-backs failed at the transport while the PUT returned 2xx. The object at $key is probably there — check by hand before re-running, because the archive prefix refuses overwrites"
[ "$read_back" = "$size" ] ||
    die "the uploaded object reads back as $read_back bytes but the encrypted snapshot is $size — the archive copy is not what this run produced"

printf 'tf-snapshot: pushed %s (%s bytes encrypted)\n' "$key" "$size"
