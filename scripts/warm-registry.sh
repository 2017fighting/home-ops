#!/usr/bin/env bash
# Warm the registry for a Talos + Kubernetes upgrade, then verify every artifact on
# every node (#166). One command replaces the chain of manual steps that the
# 2026-10-31 upgrade (v1.13.5/v1.33.3 → v1.14.5/v1.35.10) had to improvise — the
# archaeology that issue exists to end. See docs/registry.md for the registry
# itself; this script assumes its layout rules rather than restating them.
#
# WHAT IT DOES, in the order the upgrade needs it:
#   1. ROOT COPIES. The `registry.k8s.io` mirror endpoint on every node serves root
#      paths (v1alpha1 RegistryMirrorConfig has no path rewrite), so the default
#      pause/etcd a Talos bump pulls must exist at the registry ROOT. They are not
#      proxied there — root is local storage — so each is copied from the
#      project-prefixed proxy (`k8s/pause:<tag>`) with a real pull-to-OCI-layout +
#      push. `crane copy` is deliberately NOT used: its "existing manifest"
#      shortcut leaves a manifest whose blobs never arrived, which is how the
#      2026-10-31 window kept finding images that "existed" and would not pull.
#      A matching platform digest means the tag is already warm and nothing is
#      pushed (idempotent); `--force` re-pushes regardless.
#   2. KUBE-* + KUBELET, per k8s minor step. `talosctl upgrade-k8s` refuses a
#      2-minor jump (1.33 → 1.34.13 → 1.35.10 needed BOTH image sets), so the
#      minor chain is derived from the cluster's CURRENT version to the target and
#      every step is warmed, using the latest patch of each intermediate minor
#      (dl.k8s.io/release/stable-<minor>.txt — the same source that named
#      v1.34.13 last time). The final step is the exact target version.
#   3. BOTH Image Factory installer schematics for the target Talos version.
#      Schematic ids are content-addressed on the extension set, so they survive
#      version bumps; the ids are constants below and are cross-checked against
#      terraform/ so a rebuilt schematic cannot make this script warm the wrong
#      one silently.
#   4. FULL PULL ON EVERY NODE, serially — `talosctl -n <node> image pull <ref>`,
#      all nodes, for every reference. This is both the warm step (a proxy path
#      caches on first request) and the verification: a manifest that answers 200
#      proves nothing (2026-10-31: manifests present, blobs missing). Serial pulls
#      never corrupted zot; concurrent 3-node blob pulls did — hence no parallelism
#      anywhere in this script, on purpose.
#
# NOT warmed, on purpose: CoreDNS and flannel. Talos only consumes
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
#   bash scripts/warm-registry.sh                      # warm the live versions
#   bash scripts/warm-registry.sh --talos v1.14.6 --k8s v1.35.11
#   bash scripts/warm-registry.sh --dry-run            # print the plan, touch nothing
#   TALOS_VERSION=v1.14.6 K8S_VERSION=v1.35.11 bash scripts/warm-registry.sh
#
# Exit: 0 everything warm and pulled on every node — 1 some reference failed
#       (details + the zot wedge remedy on stderr) — 2 cannot run (missing tool,
#       unreachable cluster/registry, versions the script refuses to guess at).
#       The split matches the audit family's contract (scripts/audit_common.py):
#       a caller must be able to tell "everything is warm" from "I could not look".
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

# ---------------------------------------------------------------------------
# Constants. Named because they are inputs, not incidental strings.
# ---------------------------------------------------------------------------
# The registry host. Not a project prefix: root-hosted copies live directly here,
# which is why REGISTRY is concatenated with "/pause" and not "/k8s/pause".
REGISTRY="${REGISTRY:-harbor.example.com:8443}"
# Only one platform exists on this cluster and the nodes are amd64. Pinning the
# platform also keeps a copy from dragging pause's three Windows layers (~108MB
# each) across the LAN for nobody's benefit.
PLATFORM="linux/amd64"

# Image Factory schematic ids: base = Talos + siderolabs/iscsi-tools (the iSCSI
# storage behind every PV), nvidia = cp-1's GPU extensions. Content-addressed on
# the extension set, so they do NOT change per Talos version — cross-checked
# against terraform/ below, and the one place to edit if a schematic is rebuilt.
SCHEMATIC_BASE="c9078f9419961640c712a8bf2bb9174933dfcf1da383fd8ea2b7dc21493f8bac"
SCHEMATIC_NVIDIA="4ba64c429e0aa252d716a668cf66b056b6ee3805f0ee0d7258a3a71e81df8e50"

# The k8s control-plane images that move with the k8s version. `upgrade-k8s`
# pre-pulls all of these from its own defaults, so every one of them must resolve
# through the mirror or a node wedges mid-upgrade.
K8S_IMAGES="kube-apiserver kube-controller-manager kube-scheduler kube-proxy"

# Retries are per registry operation, not per reference: zot's transient
# INTERNAL_ERROR (and an RST_STREAM mid-blob) usually clears on the next attempt.
# Persistent failure is the wedge, and that needs a restart, not another retry.
RETRIES="${WARM_RETRIES:-3}"
RETRY_DELAY="${WARM_RETRY_DELAY:-5}"
# A first pull through the mirror can legitimately take minutes (Image Factory
# builds on demand; a cold proxy fetch crosses the WAN). Generous on purpose.
PULL_TIMEOUT="${WARM_PULL_TIMEOUT:-1800}"
COPY_TIMEOUT="${WARM_COPY_TIMEOUT:-1800}"
# While a pull runs, say so at this interval. A cold Image Factory build for an
# installer schematic takes minutes (docs/registry.md), and a silent terminal is
# indistinguishable from a wedge — the operator's two remedies are opposite ones, so
# the script has to show which it is. Silence past this interval is the wedge signal.
HEARTBEAT="${WARM_HEARTBEAT:-30}"
case "$HEARTBEAT" in '' | *[!0-9]* | 0) HEARTBEAT=30 ;; esac
# A wedged zot mostly hangs rather than errors, so every network step runs under a
# watchdog — otherwise the script that is supposed to report the wedge sits in it.
# timeout is coreutils, absent from a stock macOS (gtimeout is not guaranteed
# either), so a host without one runs unguarded and says so rather than failing.
GUARD_BIN=""
if command -v timeout >/dev/null 2>&1; then
    GUARD_BIN=timeout
elif command -v gtimeout >/dev/null 2>&1; then
    GUARD_BIN=gtimeout
fi

TALOS_VERSION="${TALOS_VERSION:-}"
K8S_VERSION="${K8S_VERSION:-}"
NODES_ARG="${NODES:-}"
FORCE=0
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
log() { printf 'warm-registry: %s\n' "$*"; }
step() { printf ':: %s\n' "$*"; }
warn() { printf 'warm-registry: WARNING — %s\n' "$*" >&2; }
# 2 = cannot run: not a finding, and never conflated with one (audit_common.py).
die() {
    printf 'warm-registry: %s\n' "$1" >&2
    exit 2
}

usage() {
    cat <<'EOF'
warm-registry.sh — warm the registry for a Talos + k8s upgrade, then verify it

Usage: bash scripts/warm-registry.sh [options]

  --talos <vX.Y.Z>   target Talos version (default: the live cluster's)
  --k8s <vX.Y.Z>     target k8s version (default: the live cluster's)
  --nodes <a,b,c>    nodes to pull on (default: every node's InternalIP)
  --force            re-push root pause/etcd even when the digest already matches
  --dry-run          print what would be warmed, then stop
  -h, --help

Env overrides: TALOS_VERSION, K8S_VERSION, NODES, REGISTRY,
               WARM_RETRIES (3), WARM_RETRY_DELAY (5s),
               WARM_PULL_TIMEOUT (1800s), WARM_COPY_TIMEOUT (1800s),
               WARM_HEARTBEAT (30s — how often a slow pull says it is still running)

Exit: 0 warm everywhere — 1 a reference failed — 2 cannot run.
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
        --force) FORCE=1; shift ;;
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
        # a registry wedge (INTERNAL_ERROR) from an Image Factory build that timed out
        # client-side — and those two need different things from the operator.
        printf '    %s failed (exit %s): %s\n    attempt %s/%s again in %ss\n' \
            "$label" "$rc" "$(tail_line "$out")" "$((attempt + 1))" "$RETRIES" "$delay" >&2
        sleep "$delay"
        attempt=$((attempt + 1))
        delay=$((delay * 3))
    done
}

# Last non-empty line of a capture file — crane logs noise on stderr, and both
# `crane digest` and `talosctl` print their answer (or error) last.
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
            printf '           %s: still running (%ss) — a cold Image Factory build takes minutes; a wedge does not progress\n' \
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

# Registry wedge symptoms, from the 2026-10-31 window: per-upstream proxy routes
# go INTERNAL_ERROR/hang/bad-record-MAC under concurrent large-blob pulls and only
# an app restart clears them. The script does NOT restart zot (that is #168's
# TrueNAS client); it names the symptom so the operator is not left guessing.
is_wedge_symptom() { # $1 = captured output
    case "$1" in
        *INTERNAL_ERROR* | *"bad record MAC"* | *RST_STREAM* | *"unexpected EOF"* | \
            *"i/o timeout"* | *"TLS handshake timeout"* | *"connection reset"*) return 0 ;;
        *) return 1 ;;
    esac
}

# upstream -> mirrored reference, by the ONE prefix taxonomy (CONTEXT.md
# "Registry Mirror"). An unmapped upstream is a bug in this script, not a case to
# guess at: every reference here must go through the mirror or it cannot be warmed.
mirror_of() { # $1 = upstream ref -> mirrored ref on stdout
    case "$1" in
        registry.k8s.io/*) printf '%s/k8s/%s\n' "$REGISTRY" "${1#registry.k8s.io/}" ;;
        ghcr.io/*) printf '%s/ghcr/%s\n' "$REGISTRY" "${1#ghcr.io/}" ;;
        factory.talos.dev/*) printf '%s/talos/%s\n' "$REGISTRY" "${1#factory.talos.dev/}" ;;
        *) return 1 ;;
    esac
}

# ---------------------------------------------------------------------------
# Reference set
# ---------------------------------------------------------------------------
REFS=()      # every reference to pull on every node
KINDS=()     # parallel: "root" (needs a root copy) | "mirror" (proxy path)
COPY_FROM=() # parallel: for root refs, the project-prefixed source to copy from

add_ref() { # $1 = ref, $2 = kind, $3 = copy source (root only)
    local ref="$1" kind="$2" src="${3:-}" i
    for i in ${REFS[@]+"${!REFS[@]}"}; do
        [ "${REFS[$i]}" = "$ref" ] && return 0
    done
    REFS+=("$ref")
    KINDS+=("$kind")
    COPY_FROM+=("$src")
}

# ---------------------------------------------------------------------------
# Registry primitives
# ---------------------------------------------------------------------------
# registry_digest REF -> 0 with LAST_DIGEST set; 1 when the registry says the ref
# does not exist; 2 on anything else. The distinction matters: "absent" is a
# normal state (a tag nobody warmed yet), a transport error is not.
LAST_DIGEST=""
LAST_ERROR=""
registry_digest() {
    local ref="$1" out="$TMP/digest.out" attempt=1 delay="$RETRY_DELAY" rc=0
    while :; do
        rc=0
        crane digest --platform "$PLATFORM" "$ref" >"$out" 2>&1 || rc=$?
        LAST_ERROR="$(cat "$out")"
        [ "$rc" -eq 0 ] && break
        case "$LAST_ERROR" in
            *MANIFEST_UNKNOWN* | *NAME_UNKNOWN* | *"not found"*) return 1 ;;
        esac
        [ "$attempt" -ge "$RETRIES" ] && return 2
        sleep "$delay"
        attempt=$((attempt + 1))
        delay=$((delay * 3))
    done
    LAST_DIGEST="$(tail_line "$out")"
    # A digest is the only thing that should be there; anything else means the
    # registry answered something this script cannot interpret.
    case "$LAST_DIGEST" in
        sha256:*) return 0 ;;
        *) return 2 ;;
    esac
}

# ---------------------------------------------------------------------------
# Preflight — anything missing here is "cannot run" (exit 2), never a finding.
# ---------------------------------------------------------------------------
for tool in crane talosctl kubectl curl; do
    command -v "$tool" >/dev/null || die "$tool not found in PATH — run 'mise install' in the checkout (mise tools are project-scoped)"
done
[ -n "$GUARD_BIN" ] || warn "no timeout/gtimeout in PATH — network steps run without a watchdog"

curl -fsS -o /dev/null --max-time 20 "https://$REGISTRY/v2/" ||
    die "registry https://$REGISTRY/v2/ does not answer — see docs/registry.md (zot app, TrueNAS)"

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
# point: silently warming the previous etcd is exactly the wedge this prevents.
CLIENT_TALOS="$(talosctl version --client --short 2>/dev/null | awk '/Talos/ { print $2; exit }')"
CLIENT_TALOS="$(normalize_version "$CLIENT_TALOS")" || die "cannot read the talosctl client version"
if [ "${CLIENT_TALOS%.*}" != "${TALOS_VERSION%.*}" ]; then
    die "talosctl $CLIENT_TALOS cannot say which etcd/$TALOS_VERSION ships — 'mise install' the talosctl that matches the target minor (the upgrade plan's preflight requires it anyway)"
fi

# ---------------------------------------------------------------------------
# Plan: target versions, the minor chain, and the reference set
# ---------------------------------------------------------------------------
# The chain: every intermediate minor at its latest patch, then the exact target.
# `upgrade-k8s` refuses to skip a minor, so warming only the target would leave
# the first orchestrated step pulling from a DNS-poisoned upstream and wedging.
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
        [ "$rc" -eq 0 ] || die "cannot resolve the latest patch of $((live_key / 1000)).${m} from $url — this derivation needs outbound HTTPS; pass the chain by hand or warm the target only"
        v="$(tail_line "$out")"
        v="$(normalize_version "$v")" || die "unexpected answer from $url: $v"
        STEPS+=("$v")
        m=$((m + 1))
    done
    STEPS+=("$K8S_VERSION")
fi

# Per step: the images whose tags track the k8s version, plus the two system
# images that do not (pause comes from the k8s bundle; etcd from Talos).
etcd_tag=""
for v in "${STEPS[@]}"; do
    bundle="$TMP/bundle-${v#v}.txt"
    rc=0
    run_with_retry "talosctl image k8s-bundle $v" "$bundle" \
        talosctl image k8s-bundle --k8s-version "$v" || rc=$?
    [ "$rc" -eq 0 ] || die "cannot read the k8s image bundle for $v (talosctl $CLIENT_TALOS)"

    for img in $K8S_IMAGES; do
        upstream="$(grep -m1 -E "^registry\.k8s\.io/${img}:" "$bundle")"
        [ -n "$upstream" ] || die "talosctl reported no $img for $v — refusing to warm a guess"
        add_ref "$(mirror_of "$upstream")" mirror
    done
    upstream="$(grep -m1 -E '^ghcr\.io/siderolabs/kubelet:' "$bundle")"
    [ -n "$upstream" ] || die "talosctl reported no kubelet image for $v"
    add_ref "$(mirror_of "$upstream")" mirror

    # pause backs the registry.k8s.io mirror endpoint: root path, no proxy prefix.
    upstream="$(grep -m1 -E '^registry\.k8s\.io/pause:' "$bundle")"
    [ -n "$upstream" ] || die "talosctl reported no pause image for $v"
    add_ref "$REGISTRY/${upstream#registry.k8s.io/}" root "$(mirror_of "$upstream")"

    # etcd tracks the TALOS release, not k8s (1.14 → 3.7.x for every k8s minor),
    # so one tag serves the whole chain. It is warmed BOTH ways: at the root (the
    # unpinned default a fresh config would pull) and on the proxy path the tpl
    # actually pins (cluster.etcd.image).
    upstream="$(grep -m1 -E '^registry\.k8s\.io/etcd:' "$bundle")"
    [ -n "$upstream" ] || die "talosctl reported no etcd image for $v"
    etcd_tag="${upstream##*:}"
    add_ref "$(mirror_of "$upstream")" mirror
    add_ref "$REGISTRY/${upstream#registry.k8s.io/}" root "$(mirror_of "$upstream")"
done

# Both installer schematics, at the target Talos tag: `talosctl upgrade` reflashes
# from these, and the Image Factory builds them on demand (first pull is slow).
add_ref "$(mirror_of "factory.talos.dev/installer/$SCHEMATIC_BASE:$TALOS_VERSION")" mirror
add_ref "$(mirror_of "factory.talos.dev/installer/$SCHEMATIC_NVIDIA:$TALOS_VERSION")" mirror

# ---------------------------------------------------------------------------
# Repository consistency — cheap warnings, because a silently mismatched warm-up is
# worse than none: the images look warm while the cluster asks for something else.
# ---------------------------------------------------------------------------
tpl="$REPO_ROOT/terraform/control-plane.yaml.tpl"
if [ -r "$tpl" ]; then
    tpl_etcd="$(grep -m1 -E '^ *image: *harbor[^ ]*/k8s/etcd:' "$tpl" | sed 's/^ *image: *//')"
    case "$tpl_etcd" in
        *":$etcd_tag") : ;;
        "") warn "no cluster.etcd.image pin found in terraform/control-plane.yaml.tpl — cannot check it against etcd $etcd_tag" ;;
        *) warn "terraform/control-plane.yaml.tpl pins ${tpl_etcd##*/} but Talos $TALOS_VERSION ships etcd $etcd_tag — update cluster.etcd.image as part of the bump (both tags are warmed here)" ;;
    esac
fi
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
log "registry: $REGISTRY   nodes: ${NODES[*]} (${#NODES[@]})   platform: $PLATFORM"
log "k8s steps: ${STEPS[*]}"
root_count=0
for i in ${REFS[@]+"${!REFS[@]}"}; do
    if [ "${KINDS[$i]}" = root ]; then root_count=$((root_count + 1)); fi
done
log "${#REFS[@]} reference(s), $root_count of them root copies; then pulled on every node"

if [ "$DRY_RUN" -eq 1 ]; then
    for i in ${REFS[@]+"${!REFS[@]}"}; do
        if [ "${KINDS[$i]}" = root ]; then
            printf '    [root]   %s  <- %s\n' "${REFS[$i]}" "${COPY_FROM[$i]}"
        else
            printf '    [mirror] %s\n' "${REFS[$i]}"
        fi
    done
    log "dry run: nothing pushed, nothing pulled"
    exit 0
fi

# ---------------------------------------------------------------------------
# 1. Root copies
# ---------------------------------------------------------------------------
step "root copies (the registry.k8s.io mirror endpoint serves root paths only)"
FAILED=()
# Everything the failed steps said, concatenated: the remedy at the end is chosen
# from the actual symptoms rather than from whichever capture file happened to be
# written last (a root-copy failure and a node-pull failure say different things).
FAIL_TEXT=""
declare_failed() { # $1 = ref, $2 = what the failure said
    FAILED+=("$1")
    FAIL_TEXT="$FAIL_TEXT $2"
}

for i in ${REFS[@]+"${!REFS[@]}"}; do
    [ "${KINDS[$i]}" = root ] || continue
    dst="${REFS[$i]}"
    src="${COPY_FROM[$i]}"
    label="${dst#"$REGISTRY"/}"

    rc=0
    registry_digest "$src" || rc=$?
    if [ "$rc" -ne 0 ]; then
        printf '  %-28s FAILED — cannot read the source %s: %s\n' \
            "$label" "$src" "$(printf '%s' "$LAST_ERROR" | tail -1)" >&2
        declare_failed "$dst" "$LAST_ERROR"
        continue
    fi
    src_digest="$LAST_DIGEST"

    dst_digest=""
    rc=0
    registry_digest "$dst" || rc=$?
    case "$rc" in
        0) dst_digest="$LAST_DIGEST" ;;
        1) : ;; # absent: the normal "not warm yet" state
        *) printf '  %-28s FAILED — cannot read %s: %s\n' \
            "$label" "$dst" "$(printf '%s' "$LAST_ERROR" | tail -1)" >&2
            declare_failed "$dst" "$LAST_ERROR"
            continue ;;
    esac

    if [ "$FORCE" -eq 0 ] && [ -n "$dst_digest" ] && [ "$dst_digest" = "$src_digest" ]; then
        printf '  %-28s already at the root (%s)\n' "$label" "$src_digest"
        continue
    fi

    # Pull to an OCI layout and push it, never `crane copy`: the copy path trusts
    # an existing target manifest and skips the blobs behind it, which is exactly
    # how a "present" image ends up unpullable.
    layout="$TMP/layout-${dst##*/}"
    rm -rf "$layout"
    rc=0
    run_with_retry "crane pull $src" "$TMP/copy.out" \
        run_heartbeat "root copy of $label" \
        guarded "$COPY_TIMEOUT" crane pull --platform "$PLATFORM" --format=oci "$src" "$layout" || rc=$?
    if [ "$rc" -ne 0 ]; then
        printf '  %-28s FAILED — pull failed: %s\n' "$label" "$(tail_line "$TMP/copy.out")" >&2
        declare_failed "$dst" "$(tail_line "$TMP/copy.out")"
        rm -rf "$layout"
        continue
    fi
    rc=0
    run_with_retry "crane push $dst" "$TMP/copy.out" \
        guarded "$COPY_TIMEOUT" crane push "$layout" "$dst" || rc=$?
    rm -rf "$layout"
    if [ "$rc" -ne 0 ]; then
        printf '  %-28s FAILED — push failed: %s\n' "$label" "$(tail_line "$TMP/copy.out")" >&2
        declare_failed "$dst" "$(tail_line "$TMP/copy.out")"
        continue
    fi

    # The push is only trusted once the registry reports the digest we pushed.
    rc=0
    registry_digest "$dst" || rc=$?
    if [ "$rc" -ne 0 ] || [ "$LAST_DIGEST" != "$src_digest" ]; then
        printf '  %-28s FAILED — pushed %s but the registry reads back %s\n' \
            "$label" "$src_digest" "${LAST_DIGEST:-nothing}" >&2
        declare_failed "$dst" "$LAST_ERROR"
        continue
    fi
    printf '  %-28s copied (%s)\n' "$label" "$src_digest"
done

# ---------------------------------------------------------------------------
# 2. Pull every reference on every node
# ---------------------------------------------------------------------------
# A full pull, serially, node by node: this is the warm step for the proxy paths
# and the only verification that proves the blobs are actually there. A manifest
# probe says nothing (2026-10-31).
step "pull every reference on every node (serial — concurrent blob pulls wedge zot)"
total=${#REFS[@]}
idx=0
for i in ${REFS[@]+"${!REFS[@]}"}; do
    idx=$((idx + 1))
    ref="${REFS[$i]}"
    label="${ref#"$REGISTRY"/}"

    # A reference whose root copy failed has nothing to pull: report it once,
    # under the cause, rather than 3 identical pull failures.
    case " ${FAILED[*]-} " in
        *" $ref "*) continue ;;
    esac

    ok=0
    detail=""
    for node in "${NODES[@]}"; do
        rc=0
        run_with_retry "pull $label on $node" "$TMP/pull.out" \
            run_heartbeat "$label on $node" \
            guarded "$PULL_TIMEOUT" talosctl -n "$node" image pull "$ref" || rc=$?
        if [ "$rc" -eq 0 ]; then
            ok=$((ok + 1))
        else
            [ -n "$detail" ] || detail="$node: $(tail_line "$TMP/pull.out")"
        fi
    done

    if [ "$ok" -eq "${#NODES[@]}" ]; then
        printf '  [%2d/%2d] %-62s ok %s/%s\n' "$idx" "$total" "$label" "$ok" "${#NODES[@]}"
    else
        printf '  [%2d/%2d] %-62s FAILED %s/%s  %s\n' \
            "$idx" "$total" "$label" "$ok" "${#NODES[@]}" "$detail" >&2
        declare_failed "$ref" "$detail"
    fi
done

# ---------------------------------------------------------------------------
# 3. Summary
# ---------------------------------------------------------------------------
if [ "${#FAILED[@]}" -eq 0 ]; then
    log "OK — ${#REFS[@]} reference(s) warm, each pulled completely on ${#NODES[@]}/${#NODES[@]} node(s)"
    exit 0
fi

printf 'warm-registry: FAIL — %s of %s reference(s) did not warm or did not pull everywhere:\n' \
    "${#FAILED[@]}" "${#REFS[@]}" >&2
for ref in "${FAILED[@]}"; do printf '    %s\n' "$ref" >&2; done

# The remedy differs by cause, and the wrong one wastes a window: a wedge needs a
# zot restart, a genuinely absent artifact needs the mirror (or the Factory) fixed.
if is_wedge_symptom "$FAIL_TEXT"; then
    cat >&2 <<'EOM'

  That looks like the known zot wedge (INTERNAL_ERROR / bad record MAC / hangs
  under large-blob transfers). Restart the registry app, then re-run — this script
  is idempotent, so a second run only does what is missing. The recipe is in
  docs/registry.md ("Known flakiness"); the API client for it is ticket #168.
EOM
else
    cat >&2 <<'EOM'

  Not a wedge symptom: check that the reference exists upstream and that the
  mirror proxy for its prefix is mapped (CONTEXT.md "Registry Mirror"), and for
  an installer image that the Image Factory can build that schematic at that
  Talos version. docs/registry.md has the triage chain.
EOM
fi
exit 1
