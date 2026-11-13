#!/usr/bin/env bash
# Verify that every node can really pull the target image set for a Talos +
# Kubernetes upgrade (#166; read-only since the registry retired — #223, ADR-0026
# D3). A manifest that answers 200 proves nothing: the 2026-10-31 upgrade window
# kept finding images whose manifest answered 200 with blobs missing. A full,
# serial pull on every node is the only verification that counts.
#
# WHAT IT DOES, in the order the upgrade needs it:
#   1. KUBE-* + KUBELET, per k8s minor step. `talosctl upgrade-k8s` refuses a
#      2-minor jump (1.33 → 1.34.13 → 1.35.10 needed BOTH image sets), so the
#      minor chain is derived from the cluster's CURRENT version to the target and
#      every step is verified, using the latest patch of each intermediate minor
#      (dl.k8s.io/release/stable-<minor>.txt — the same source that named
#      v1.34.13 last time). The final step is the exact target version.
#   2. BOTH Image Factory installer schematics for the target Talos version.
#      Schematic ids are content-addressed on the extension set, so they survive
#      version bumps; the ids are constants below and are cross-checked against
#      terraform/ so a rebuilt schematic cannot make this script verify the wrong
#      one silently.
#   3. FULL PULL ON EVERY NODE, serially — `talosctl -n <node> image pull <ref>`,
#      all nodes, for every reference, one node at a time. Serial on purpose:
#      concurrent pulls measure the queue, not the node, and a slow pull must be
#      attributable to the node it belongs to.
#
# The script writes nothing anywhere: no registry push, no cluster write, no node
# config. A pull does populate the pulling node's own containerd store — that is
# the verification itself, not a side effect to apologize for.
#
# NOT pulled, on purpose: CoreDNS and flannel. Talos only consumes
# cluster.coreDNS.image at bootstrap (a config apply does not roll the existing
# deployment — plan doc Task 3), and flannel is unused (Cilium). Neither moves
# with `upgrade-k8s`.
#
# The etcd tag comes from the talosctl client's own constants
# (`talosctl image k8s-bundle`), which is the only version-accurate source for
# "which etcd does Talos vX.Y.Z ship" — so the client's minor MUST match the
# target Talos minor, and the script refuses to run otherwise (upgrade talosctl
# first; the upgrade plan's preflight requires exactly that).
#
# Usage:
#   bash scripts/verify-images.sh                       # verify the live versions
#   bash scripts/verify-images.sh --talos v1.14.6 --k8s v1.35.11
#   bash scripts/verify-images.sh --dry-run             # print the plan, touch nothing
#   TALOS_VERSION=v1.14.6 K8S_VERSION=v1.35.11 bash scripts/verify-images.sh
#
# Exit: 0 every reference pulled completely on every node — 1 some reference
#       failed somewhere — 2 cannot run (missing tool, unreachable cluster,
#       versions the script refuses to guess at). The split matches the audit
#       family's contract (scripts/audit_common.py): a caller must be able to
#       tell "every node holds the set" from "I could not look".
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

# ---------------------------------------------------------------------------
# Constants. Named because they are inputs, not incidental strings.
# ---------------------------------------------------------------------------
# Image Factory schematic ids: base = Talos + siderolabs/iscsi-tools (the iSCSI
# storage behind every PV), nvidia = cp-1's GPU extensions. Content-addressed on
# the extension set, so they do NOT change per Talos version — cross-checked
# against terraform/ below, and the one place to edit if a schematic is rebuilt.
SCHEMATIC_BASE="c9078f9419961640c712a8bf2bb9174933dfcf1da383fd8ea2b7dc21493f8bac"
SCHEMATIC_NVIDIA="4ba64c429e0aa252d716a668cf66b056b6ee3805f0ee0d7258a3a71e81df8e50"

# The k8s control-plane images that move with the k8s version. `upgrade-k8s`
# pulls all of these from its own defaults, so every one of them must resolve
# upstream or a node wedges mid-upgrade.
K8S_IMAGES="kube-apiserver kube-controller-manager kube-scheduler kube-proxy"

# Retries are per operation, not per reference: a cold pull crosses the proxied
# WAN and a first-fetch of an Image Factory schematic is built on demand, both
# of which fail transiently (an RST_STREAM mid-blob usually clears on the next
# attempt). Persistent failure is a real finding and lands in the report.
RETRIES="${VERIFY_RETRIES:-3}"
RETRY_DELAY="${VERIFY_RETRY_DELAY:-5}"
# A first pull through the upstream path can legitimately take minutes (Image
# Factory builds installers on demand; a cold fetch crosses the WAN). Generous
# on purpose.
PULL_TIMEOUT="${VERIFY_PULL_TIMEOUT:-1800}"
# While a pull runs, say so at this interval. A cold Image Factory build for an
# installer schematic takes minutes, and a silent terminal is indistinguishable
# from a wedge — the operator's two remedies are opposite ones, so the script
# has to show which it is.
HEARTBEAT="${VERIFY_HEARTBEAT:-30}"
case "$HEARTBEAT" in '' | *[!0-9]* | 0) HEARTBEAT=30 ;; esac
# A pull that wedges mostly hangs rather than errors, so every network step runs
# under a watchdog — otherwise the script that is supposed to report the hang
# sits in it. timeout is coreutils, absent from a stock macOS (gtimeout is not
# guaranteed either), so a host without one runs unguarded and says so rather
# than failing.
GUARD_BIN=""
if command -v timeout >/dev/null 2>&1; then
    GUARD_BIN=timeout
elif command -v gtimeout >/dev/null 2>&1; then
    GUARD_BIN=gtimeout
fi

TALOS_VERSION="${TALOS_VERSION:-}"
K8S_VERSION="${K8S_VERSION:-}"
NODES_ARG="${NODES:-}"
DRY_RUN=0

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
# fd 3 is the operator's terminal, kept separate from the capture files: a command's
# own output is redirected into $TMP by run_with_retry, but a heartbeat must still
# be visible while that command is running.
exec 3>&2

# ---------------------------------------------------------------------------
# Output + failure contract
# ---------------------------------------------------------------------------
log() { printf 'verify-images: %s\n' "$*"; }
step() { printf ':: %s\n' "$*"; }
warn() { printf 'verify-images: WARNING — %s\n' "$*" >&2; }
# 2 = cannot run: not a finding, and never conflated with one (audit_common.py).
die() {
    printf 'verify-images: %s\n' "$1" >&2
    exit 2
}

usage() {
    cat <<'EOF'
verify-images.sh — verify every node can pull the target image set for a Talos + k8s upgrade

Usage: bash scripts/verify-images.sh [options]

  --talos <vX.Y.Z>   target Talos version (default: the live cluster's)
  --k8s <vX.Y.Z>     target k8s version (default: the live cluster's)
  --nodes <a,b,c>    nodes to pull on (default: every node's InternalIP)
  --dry-run          print what would be verified, then stop
  -h, --help

Env overrides: TALOS_VERSION, K8S_VERSION, NODES,
               VERIFY_RETRIES (3), VERIFY_RETRY_DELAY (5s),
               VERIFY_PULL_TIMEOUT (1800s),
               VERIFY_HEARTBEAT (30s — how often a slow pull says it is still running)

Exit: 0 verified everywhere — 1 a reference failed — 2 cannot run.
EOF
}

# ---------------------------------------------------------------------------
# Arguments
# ---------------------------------------------------------------------------
while [ $# -gt 0 ]; do
    case "$1" in
        --talos) TALOS_VERSION="${2:?--talos needs a version}"; shift 2 ;;
        --k8s) K8S_VERSION="${2:?--k8s needs a version}"; shift 2 ;;
        --nodes) NODES_ARG="${2:?--nodes needs a list}"; shift 2 ;;
        --dry-run) DRY_RUN=1; shift ;;
        -h | --help) usage; exit 0 ;;
        *) die "unknown argument: $1 (see --help)" ;;
    esac
done

# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
normalize_version() { # $1 -> "vX.Y.Z" on stdout, 1 when it is not one
    local v="${1#v}"
    case "$v" in
        "" | *[!0-9.]* | *..* | .* | *.) return 1 ;;
        *.*.*.*) return 1 ;;
        *.*.*) printf 'v%s\n' "$v" ;;
        *) return 1 ;;
    esac
}

# major.minor as a comparable integer (1.34 -> 1034). Kubernetes majors are 1 for
# every version this repo will see, but the arithmetic stays honest anyway.
minor_key() { # $1 = vX.Y.Z
    local mm="${1#v}"
    mm="${mm%.*}"
    printf '%s\n' "$((10#${mm%%.*} * 1000 + 10#${mm#*.}))"
}

run_with_retry() { # $1 = label, $2 = capture file, rest = command
    local label="$1" out="$2" attempt=1 delay="$RETRY_DELAY" rc=0
    shift 2
    while :; do
        rc=0
        "$@" >"$out" 2>&1 || rc=$?
        [ "$rc" -eq 0 ] && return 0
        [ "$attempt" -ge "$RETRIES" ] && return "$rc"
        # The reason goes in the retry line too: "failed (exit 1)" alone cannot tell
        # a transient WAN blip from an Image Factory build that timed out
        # client-side — and those two need different things from the operator.
        printf '    %s failed (exit %s): %s\n    attempt %s/%s again in %ss\n' \
            "$label" "$rc" "$(tail_line "$out")" "$((attempt + 1))" "$RETRIES" "$delay" >&2
        sleep "$delay"
        attempt=$((attempt + 1))
        delay=$((delay * 3))
    done
}

# Last non-empty line of a capture file — both `curl` and `talosctl` print their
# answer (or error) last.
tail_line() { awk 'NF { last = $0 } END { print last }' "$1"; }

# Heartbeat wrapper: run_heartbeat <label> <command...> runs the command in the
# background and prints a "still running" line every $HEARTBEAT seconds on fd 3,
# so a slow pull reads as progress. The command's own stdout/stderr stay inherited,
# so run_with_retry still captures them.
# shellcheck disable=SC2329  # invoked indirectly through run_with_retry's "$@"
run_heartbeat() {
    local what="$1" pid ticks=0 rc=0
    shift
    "$@" &
    pid=$!
    while kill -0 "$pid" 2>/dev/null; do
        # 0.1s so a pull that finishes immediately costs ~nothing (this loop runs
        # once per reference per node) while a slow one still gets a heartbeat.
        sleep 0.1
        ticks=$((ticks + 1))
        if [ "$((ticks % (HEARTBEAT * 10)))" -eq 0 ]; then
            printf '           %s: still running (%ss) — a cold Image Factory build takes minutes; a hang does not progress\n' \
                "$what" "$((ticks / 10))" >&3
        fi
    done
    wait "$pid" || rc=$?
    return "$rc"
}

# Watchdog wrapper: guarded <seconds> <command...>. A host without timeout/gtimeout
# runs the command bare (preflight warns about it once).
# called indirectly through run_with_retry's "$@" — shellcheck cannot see that
# shellcheck disable=SC2329
guarded() {
    local secs="$1"
    shift
    if [ -n "$GUARD_BIN" ]; then
        "$GUARD_BIN" "$secs" "$@"
    else
        "$@"
    fi
}

# ---------------------------------------------------------------------------
# Reference set
# ---------------------------------------------------------------------------
REFS=() # every reference to pull on every node, by its upstream name

add_ref() { # $1 = ref
    local ref="$1" i
    for i in ${REFS[@]+"${!REFS[@]}"}; do
        [ "${REFS[$i]}" = "$ref" ] && return 0
    done
    REFS+=("$ref")
}

# ---------------------------------------------------------------------------
# Preflight — anything missing here is "cannot run" (exit 2), never a finding.
# ---------------------------------------------------------------------------
for tool in talosctl kubectl curl; do
    command -v "$tool" >/dev/null || die "$tool not found in PATH — run 'mise install' in the checkout (mise tools are project-scoped)"
done
[ -n "$GUARD_BIN" ] || warn "no timeout/gtimeout in PATH — network steps run without a watchdog"

# The minor chain starts at the cluster's current version, and the verification is
# a pull on every node: both need the cluster, so require it up front.
kubectl cluster-info >/dev/null 2>&1 || die "no reachable cluster (check kubeconfig)"

LIVE_K8S="$(kubectl version 2>/dev/null | sed -n 's/^Server Version: *//p')" || LIVE_K8S=""
LIVE_K8S="$(normalize_version "$LIVE_K8S")" || die "cannot read the cluster's k8s version (kubectl version)"

NODES=()
if [ -n "$NODES_ARG" ]; then
    IFS=', ' read -r -a raw_nodes <<<"$NODES_ARG"
    for n in ${raw_nodes[@]+"${raw_nodes[@]}"}; do
        # A trailing/double separator in --nodes gives an empty element; dropping it
        # here keeps it from becoming a talosctl target called "".
        if [ -n "$n" ]; then NODES+=("$n"); fi
    done
else
    # `if`, not `[ ... ] &&`: an explicit empty test in a loop body is the one shape
    # that can return non-zero as the loop's status and trip `set -e`.
    while IFS= read -r n; do
        if [ -n "$n" ]; then NODES+=("$n"); fi
    done < <(
        kubectl get nodes -o jsonpath='{range .items[*]}{.status.addresses[?(@.type=="InternalIP")].address}{"\n"}{end}'
    )
fi
[ "${#NODES[@]}" -gt 0 ] || die "no nodes found — pass --nodes"

# Target defaults are the live versions, which is what makes "run it now" an
# idempotency check rather than a no-op.
if [ -z "$TALOS_VERSION" ]; then
    TALOS_VERSION="$(talosctl version --client --short 2>/dev/null | awk '/Talos/ { print $2; exit }')"
    [ -n "$TALOS_VERSION" ] || die "cannot read the talosctl client version"
fi
TALOS_VERSION="$(normalize_version "$TALOS_VERSION")" || die "not a Talos version: expected vX.Y.Z"
[ -n "$K8S_VERSION" ] || K8S_VERSION="$LIVE_K8S"
K8S_VERSION="$(normalize_version "$K8S_VERSION")" || die "not a k8s version: expected vX.Y.Z"

# The etcd tag is read from the talosctl client's baked-in constants, so the
# client must be from the same minor line as the target. Refusing here is the
# point: silently verifying against the previous etcd is exactly the gap this
# prevents.
CLIENT_TALOS="$(talosctl version --client --short 2>/dev/null | awk '/Talos/ { print $2; exit }')"
CLIENT_TALOS="$(normalize_version "$CLIENT_TALOS")" || die "cannot read the talosctl client version"
if [ "${CLIENT_TALOS%.*}" != "${TALOS_VERSION%.*}" ]; then
    die "talosctl $CLIENT_TALOS cannot say which etcd/$TALOS_VERSION ships — 'mise install' the talosctl that matches the target minor (the upgrade plan's preflight requires it anyway)"
fi

# ---------------------------------------------------------------------------
# Plan: target versions, the minor chain, and the reference set
# ---------------------------------------------------------------------------
# The chain: every intermediate minor at its latest patch, then the exact target.
# `upgrade-k8s` refuses to skip a minor, so verifying only the target would leave
# the first orchestrated step pulling a tag nobody has checked.
STEPS=()
live_key="$(minor_key "$LIVE_K8S")"
target_key="$(minor_key "$K8S_VERSION")"
if [ "$target_key" -lt "$live_key" ]; then
    die "target k8s $K8S_VERSION is older than the cluster's $LIVE_K8S — downgrades are not this script's job (see the plan's Rollback section)"
fi
if [ "$target_key" -eq "$live_key" ]; then
    STEPS+=("$K8S_VERSION")
else
    m=$((live_key % 1000 + 1))
    while [ "$m" -lt "$((target_key % 1000))" ]; do
        # The intermediate patch is whatever k8s currently calls stable for that
        # minor; dl.k8s.io/release/stable-<minor>.txt is the canonical answer and
        # the same source that named v1.34.13 during the last upgrade.
        url="https://dl.k8s.io/release/stable-$((live_key / 1000)).${m}.txt"
        out="$TMP/stable-$m.txt"
        rc=0
        run_with_retry "fetch $url" "$out" curl -fsSL --max-time 60 "$url" || rc=$?
        [ "$rc" -eq 0 ] || die "cannot resolve the latest patch of $((live_key / 1000)).${m} from $url — this derivation needs outbound HTTPS; retry when dl.k8s.io answers"
        v="$(tail_line "$out")"
        v="$(normalize_version "$v")" || die "unexpected answer from $url: $v"
        STEPS+=("$v")
        m=$((m + 1))
    done
    STEPS+=("$K8S_VERSION")
fi

# Per step: the images whose tags track the k8s version, plus the two system
# images that do not (pause comes from the k8s bundle; etcd from Talos).
# `|| :` on every grep: under `set -e` a failed command substitution in an
# assignment exits the shell with the grep's status (1 = "finding", silently),
# which would make the die paths below dead code — the exact conflation of
# "cannot run" and "found something" the exit contract exists to prevent.
for v in "${STEPS[@]}"; do
    bundle="$TMP/bundle-${v#v}.txt"
    rc=0
    run_with_retry "talosctl image k8s-bundle $v" "$bundle" \
        talosctl image k8s-bundle --k8s-version "$v" || rc=$?
    [ "$rc" -eq 0 ] || die "cannot read the k8s image bundle for $v (talosctl $CLIENT_TALOS)"

    for img in $K8S_IMAGES; do
        upstream="$(grep -m1 -E "^registry\.k8s\.io/${img}:" "$bundle" || :)"
        [ -n "$upstream" ] || die "talosctl reported no $img for $v — refusing to verify a guess"
        add_ref "$upstream"
    done
    upstream="$(grep -m1 -E '^ghcr\.io/siderolabs/kubelet:' "$bundle" || :)"
    [ -n "$upstream" ] || die "talosctl reported no kubelet image for $v"
    add_ref "$upstream"

    upstream="$(grep -m1 -E '^registry\.k8s\.io/pause:' "$bundle" || :)"
    [ -n "$upstream" ] || die "talosctl reported no pause image for $v"
    add_ref "$upstream"

    # etcd tracks the TALOS release, not k8s (1.14 → 3.7.x for every k8s minor),
    # so one tag serves the whole chain (add_ref dedupes the repeats).
    upstream="$(grep -m1 -E '^registry\.k8s\.io/etcd:' "$bundle" || :)"
    [ -n "$upstream" ] || die "talosctl reported no etcd image for $v"
    add_ref "$upstream"
done

# Both installer schematics, at the target Talos tag: `talosctl upgrade` reflashes
# from these, and the Image Factory builds them on demand (first pull is slow).
add_ref "factory.talos.dev/installer/$SCHEMATIC_BASE:$TALOS_VERSION"
add_ref "factory.talos.dev/installer/$SCHEMATIC_NVIDIA:$TALOS_VERSION"

# ---------------------------------------------------------------------------
# Repository consistency — a cheap warning, because a silently mismatched check
# is worse than none: the set would look verified while the cluster asks for
# something else.
# ---------------------------------------------------------------------------
tpl="$REPO_ROOT/terraform/control-plane.yaml.tpl"
for pair in "base:$SCHEMATIC_BASE" "nvidia:$SCHEMATIC_NVIDIA"; do
    name="${pair%%:*}"
    id="${pair#*:}"
    # .tf and .tpl only: a stale tfstate in terraform/ also contains the ids and
    # would make this check pass on nothing.
    if ! grep -qsF "$id" "$REPO_ROOT"/terraform/*.tf "$tpl" 2>/dev/null; then
        warn "the $name schematic id is in no terraform/ file — it is probably stale (a rebuilt schematic changes it; update main.tf, outputs.tf, the tpl AND this script)"
    fi
done

# ---------------------------------------------------------------------------
# Report the plan
# ---------------------------------------------------------------------------
step "plan"
log "target: Talos $TALOS_VERSION, k8s $K8S_VERSION (cluster now $LIVE_K8S)"
log "nodes: ${NODES[*]} (${#NODES[@]})"
log "k8s steps: ${STEPS[*]}"
log "${#REFS[@]} reference(s), each to be pulled completely on every node"

if [ "$DRY_RUN" -eq 1 ]; then
    for i in ${REFS[@]+"${!REFS[@]}"}; do
        printf '    %s\n' "${REFS[$i]}"
    done
    log "dry run: nothing pulled, nothing verified"
    exit 0
fi

# ---------------------------------------------------------------------------
# 1. Pull every reference on every node
# ---------------------------------------------------------------------------
# A full pull, serially, node by node: the only verification that proves the
# blobs are actually there. A manifest probe says nothing (2026-10-31).
step "pull every reference on every node (serial — a queued pull proves nothing about the node)"
total=${#REFS[@]}
idx=0
FAILED=()
for ref in ${REFS[@]+"${REFS[@]}"}; do
    idx=$((idx + 1))

    ok=0
    detail=""
    for node in "${NODES[@]}"; do
        rc=0
        run_with_retry "pull $ref on $node" "$TMP/pull.out" \
            run_heartbeat "$ref on $node" \
            guarded "$PULL_TIMEOUT" talosctl -n "$node" image pull "$ref" || rc=$?
        if [ "$rc" -eq 0 ]; then
            ok=$((ok + 1))
        else
            [ -n "$detail" ] || detail="$node: $(tail_line "$TMP/pull.out")"
        fi
    done

    if [ "$ok" -eq "${#NODES[@]}" ]; then
        printf '  [%2d/%2d] %-62s ok %s/%s\n' "$idx" "$total" "$ref" "$ok" "${#NODES[@]}"
    else
        printf '  [%2d/%2d] %-62s FAILED %s/%s  %s\n' \
            "$idx" "$total" "$ref" "$ok" "${#NODES[@]}" "$detail" >&2
        FAILED+=("$ref")
    fi
done

# ---------------------------------------------------------------------------
# 2. Summary
# ---------------------------------------------------------------------------
if [ "${#FAILED[@]}" -eq 0 ]; then
    log "OK — ${#REFS[@]} reference(s) verified, each pulled completely on ${#NODES[@]}/${#NODES[@]} node(s)"
    exit 0
fi

printf 'verify-images: FAIL — %s of %s reference(s) did not pull everywhere:\n' \
    "${#FAILED[@]}" "${#REFS[@]}" >&2
for ref in "${FAILED[@]}"; do printf '    %s\n' "$ref" >&2; done

cat >&2 <<'EOM'

  Check that the reference exists upstream (the tag, not just the manifest — a
  full pull is the only proof), and for an installer image that the Image
  Factory can build that schematic at that Talos version. A pull that hangs
  rather than erroring is the WAN/proxy path, not the image.
EOM
exit 1
