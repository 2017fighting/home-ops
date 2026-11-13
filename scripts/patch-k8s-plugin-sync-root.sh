#!/usr/bin/env bash
# Patch / check / revert the local fixes for the paperclip ⇄ @paperclipai/plugin-kubernetes
# pair, inside the running paperclip app pod.
#
# WHY THIS IS A SCRIPT AND NOT A MANIFEST: the plugin is not declared in git at all
# (ADR-0021 §1 — the standard image bundles no sandbox provider, so the provider is a
# post-boot `paperclipai plugin install` and its bytes live on the /paperclip PVC).
# A defect in that pair makes the plugin unusable and cannot be fixed by a ConfigMap,
# so the smallest honest unit is "one command that knows how to put the fix there, say
# whether it is there, and take it away again".
#
# THE TWO DEFECTS (measured on this cluster 2026-11-12, both recorded upstream):
#
#   1. No native-sync root. The plugin's resolveSyncRemoteDir() requires
#      `lease.metadata.remoteCwd`; the server never sets it (it only records
#      `workspaceRealization.remote.path`), while the same lease reports
#      `nativeFileSyncUnsupported: false`. Native file sync is therefore selected and
#      can never run:
#          Error: Kubernetes file sync requires a workspace remote dir on the lease metadata.
#      For the harness TEST — which uploads the managed Claude config before any
#      realization — that surfaces as `claude_managed_config_dir_failed`, the lifecycle
#      stays in `verifying`, and because verification gates every run NO agent ever runs.
#      Upstream: issue #13864; server fix #13733 (runs) and plugin fix #14769 (probes),
#      both OPEN as of 2026-11-12.
#
#   2. Unrestricted egress that is not unrestricted. `egressAllowCidrs: ["0.0.0.0/0"]`
#      renders as `toCIDRSet`, which Cilium matches against WORLD traffic only: every
#      destination that ends at a cluster endpoint — the model gateway's ClusterIP, the
#      edge VIP in front of it — is dropped from a sandbox pod, while github.com and a
#      LAN host answer. The probe then fails as `harness_probe_timed_out`. Narrower
#      CIDRs do not help (10.244.0.0/16 + 10.105.0.0/16 measured: still denied); only
#      `toEntities: ["cluster"]` works.
#
# WHAT IT DOES: replaces dist/worker.js with scripts/plugin-patches/
# kubernetes-lease-sync-root/worker.js — a wrapper around the upstream worker entrypoint
# that (1) puts the sync root on every lease it hands back and (2) adds an extra
# CiliumNetworkPolicy granting agent pods cluster egress, but only when the operator's
# declared intent really is "no restriction". The upstream entrypoint is kept as
# dist/worker.js.upstream, and `--revert` restores it byte for byte. Nothing else on the
# PVC is touched, so the plugin's own code stays what the installed package published.
#
# The plugin's dev-watcher reloads the worker when dist/worker.js changes, so the swap
# normally takes effect within seconds. `--restart` restarts the app pod instead, which
# under the Recreate strategy means a short outage — and a cold image pull now rides the
# upstream path, since the registry is retired (ADR-0026).
#
# Usage:  mise run patch-k8s-plugin [-- --check | --revert | --restart]
# Exit:   0 patched and current / reverted / `--check` says patched and current
#         1 `--check` says NOT patched or OUTDATED (nothing was changed)
#         2 cannot run (missing tool, unreachable cluster, no running pod, missing
#           upstream worker.js) — the same split as scripts/ns-audit.sh
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SHIM="$REPO_ROOT/scripts/plugin-patches/kubernetes-lease-sync-root/worker.js"
MARKER="paperclip-homelab-patch:lease-sync-root"
CLUSTER_EGRESS_POLICY="paperclip-egress-cluster"
NAMESPACE="${PAPERCLIP_NAMESPACE:-paperclip}"
DEPLOYMENT="${PAPERCLIP_DEPLOYMENT:-paperclip}"
PLUGIN_DIR="${PAPERCLIP_K8S_PLUGIN_DIR:-/paperclip/adapter-plugins/node_modules/@paperclipai/plugin-kubernetes}"
CONTAINER="${PAPERCLIP_APP_CONTAINER:-app}"

MODE=apply
RESTART=0
for arg in "$@"; do
  case "$arg" in
    --check) MODE=check ;;
    --revert) MODE=revert ;;
    --restart) RESTART=1 ;;
    -h | --help)
      sed -n '2,60p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *)
      printf 'patch-k8s-plugin: unknown argument: %s\n' "$arg" >&2
      exit 2
      ;;
  esac
done

die() {
  printf 'patch-k8s-plugin: %s\n' "$1" >&2
  exit 2
}

[[ -f "$SHIM" ]] || die "shim not found: $SHIM"
command -v kubectl >/dev/null || die "kubectl not found in PATH"

pod="$(kubectl -n "$NAMESPACE" get pods -l app.kubernetes.io/name=paperclip \
  --field-selector=status.phase=Running --sort-by=.metadata.creationTimestamp \
  -o jsonpath='{.items[-1:].metadata.name}' 2>/dev/null)" ||
  die "cannot list pods in namespace $NAMESPACE (cluster unreachable?)"
[[ -n "$pod" ]] || die "no Running $DEPLOYMENT pod in namespace $NAMESPACE"

# One place for every in-pod operation, so the container and the plugin root are
# named once.
in_pod() { kubectl -n "$NAMESPACE" exec "$pod" -c "$CONTAINER" -- "$@"; }

WORKER="$PLUGIN_DIR/dist/worker.js"
BACKUP="$WORKER.upstream"

[[ "$(in_pod sh -c 'echo ok' 2>/dev/null || true)" == ok ]] ||
  die "cannot exec into $NAMESPACE/$pod (container $CONTAINER)"

patched() { in_pod grep -q "$MARKER" "$WORKER" 2>/dev/null; }
has_backup() { in_pod test -f "$BACKUP" 2>/dev/null; }

# Content identity, not just the marker: an edited shim has to reach the cluster too,
# otherwise "already patched" would freeze whichever version landed first.
local_sum="$(sha256sum "$SHIM" | cut -d' ' -f1)"
installed_sum() { in_pod sha256sum "$WORKER" 2>/dev/null | cut -d' ' -f1; }

# Tenant namespaces are created by the plugin on first dispatch (ADR-0021 §4), so the
# extra policy cannot be declared in git; `--check` reports which ones lack it.
tenant_namespaces() {
  kubectl get namespaces -o jsonpath='{.items[*].metadata.name}' 2>/dev/null |
    tr ' ' '\n' | grep -E '^paperclip-.+' || true
}
missing_egress_policies() {
  local ns
  for ns in $(tenant_namespaces); do
    kubectl -n "$ns" get ciliumnetworkpolicies "$CLUSTER_EGRESS_POLICY" >/dev/null 2>&1 || printf '%s\n' "$ns"
  done
}

case "$MODE" in
  check)
    status=0
    if ! patched; then
      printf 'patch-k8s-plugin: NOT patched (%s)\n' "$NAMESPACE/$pod:$WORKER"
      status=1
    elif [[ "$(installed_sum)" != "$local_sum" ]]; then
      printf 'patch-k8s-plugin: PATCHED but OUTDATED — installed wrapper differs from the shim in git\n'
      status=1
    else
      printf 'patch-k8s-plugin: PATCHED and current (%s)\n' "$NAMESPACE/$pod:$WORKER"
    fi
    # The policy is created per lease, so a namespace that has never run one is not a
    # finding — only one that HAS a policy missing is worth printing.
    lint_missing="$(missing_egress_policies)"
    if [[ -n "$lint_missing" ]]; then
      printf 'patch-k8s-plugin: cluster-egress policy missing in: %s (created on the next lease)\n' \
        "$(printf '%s' "$lint_missing" | tr '\n' ' ')"
    fi
    exit "$status"
    ;;

  revert)
    if ! has_backup; then
      if patched; then
        die "worker.js carries the patch but $BACKUP is missing — restore dist/worker.js by reinstalling the plugin"
      fi
      printf 'patch-k8s-plugin: nothing to revert (no %s)\n' "$BACKUP"
      exit 0
    fi
    in_pod mv "$BACKUP" "$WORKER"
    printf 'patch-k8s-plugin: reverted %s from %s\n' "$WORKER" "$BACKUP"
    printf 'patch-k8s-plugin: the extra %s policies in tenant namespaces are NOT removed:\n' "$CLUSTER_EGRESS_POLICY"
    printf '  kubectl -n <tenant-ns> delete ciliumnetworkpolicy %s\n' "$CLUSTER_EGRESS_POLICY"
    # Even a reverted worker needs the restart to be believed.
    RESTART=1
    ;;

  apply)
    # Fail before touching anything when the installed package does not look like the
    # one this shim wraps (no dist/worker.js, or the upstream entrypoint is already a
    # foreign file — e.g. a newer package layout).
    in_pod test -f "$WORKER" ||
      die "$WORKER not found — is @paperclipai/plugin-kubernetes installed at $PLUGIN_DIR?"
    if patched && [[ "$(installed_sum)" == "$local_sum" ]]; then
      printf 'patch-k8s-plugin: already patched and current (%s), nothing to do\n' "$NAMESPACE/$pod:$WORKER"
      if [[ "$RESTART" == 1 ]]; then
        kubectl -n "$NAMESPACE" rollout restart "deploy/$DEPLOYMENT" >/dev/null || die "rollout restart failed"
        printf 'patch-k8s-plugin: restarting deploy/%s\n' "$DEPLOYMENT"
      fi
      exit 0
    fi
    if patched; then
      # An older wrapper is installed because the shim changed. Overwrite it and keep
      # the upstream backup that is already there.
      kubectl -n "$NAMESPACE" cp "$SHIM" "$pod:$WORKER" -c "$CONTAINER" >/dev/null ||
        die "copying the shim into $pod failed (installed wrapper left in place)"
      printf 'patch-k8s-plugin: updated %s to the current shim\n' "$WORKER"
    else
      if has_backup; then
        # A backup without the marker in worker.js: a previous run was interrupted, or
        # someone restored the patched file over the upstream one. Refuse rather than
        # overwrite a backup that may be the only copy of the original.
        die "$BACKUP already exists but worker.js is not patched — inspect, then --revert"
      fi
      in_pod cp "$WORKER" "$BACKUP"
      kubectl -n "$NAMESPACE" cp "$SHIM" "$pod:$WORKER" -c "$CONTAINER" >/dev/null ||
        die "copying the shim into $pod failed (backup left at $BACKUP — run --revert)"
      printf 'patch-k8s-plugin: patched %s (upstream kept at %s)\n' "$WORKER" "$BACKUP"
    fi
    patched || die "shim copied but the marker is not readable in $WORKER"
    ;;
esac

if [[ "$RESTART" == 1 ]]; then
  kubectl -n "$NAMESPACE" rollout restart "deploy/$DEPLOYMENT" >/dev/null || die "rollout restart failed"
  printf 'patch-k8s-plugin: restarted deploy/%s\n' "$DEPLOYMENT"
else
  printf 'patch-k8s-plugin: the plugin dev-watcher reloads dist/worker.js on change; if the\n'
  printf '  "[paperclip-homelab-patch]" line does not appear in the logs, use --restart\n'
fi
