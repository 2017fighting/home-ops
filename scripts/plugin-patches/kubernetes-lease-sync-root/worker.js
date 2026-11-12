// Local patch for @paperclipai/plugin-kubernetes, installed by
// scripts/patch-k8s-plugin-sync-root.sh as dist/worker.js (the upstream entrypoint
// is kept beside it as dist/worker.js.upstream).
//
// TWO DEFECTS, both measured on this cluster 2026-11-12. Both live in the
// server⇄plugin pair, and neither is expressible through the plugin's config, so
// the fix is a wrapper around the handler results rather than an edit of the
// plugin's own code — a plugin reinstall cannot leave a half-patched tree behind,
// it just needs this script re-run.
//
// 1. NO NATIVE-SYNC ROOT (upstream issue #13864, PRs #14769 + #13733, still open).
//    `resolveSyncRemoteDir()` reads `lease.metadata.remoteCwd` and throws
//    "Kubernetes file sync requires a workspace remote dir on the lease metadata."
//    when it is absent. The plugin's own realizeWorkspace handler returns
//    `{cwd, metadata:{remoteCwd}}`, but the server files that under
//    `workspaceRealization.remote.path` and never flattens it onto the lease — while
//    the same lease advertises `nativeFileSyncUnsupported: false`. So native sync is
//    selected and can never run. For the harness TEST, which uploads the managed
//    Claude config before any realization, that surfaces as
//    `claude_managed_config_dir_failed`; the lifecycle stays in `verifying`, and
//    because verification gates every run NO agent ever runs.
//    Fix: every lease this plugin hands back carries the root its own pods mount. A
//    read-side fallback inside resolveSyncRemoteDir() is NOT enough — the server then
//    falls back to its default cwd (/tmp), stages assets outside /workspace, and the
//    in-pod confinement rejects the upload as an escape.
//
// 2. AN UNRESTRICTED EGRESS POLICY THAT IS NOT UNRESTRICTED. `egressAllowCidrs:
//    ["0.0.0.0/0"]` is rendered as `toCIDRSet`, and Cilium matches that against
//    WORLD traffic only: every destination that ends at a cluster endpoint — the
//    model gateway's ClusterIP, the edge VIP in front of it — is dropped, while
//    github.com and a LAN host answer normally (measured from a real sandbox pod).
//    The model gateway is the one thing the harness probe cannot do without, so
//    verification then fails as `harness_probe_timed_out`. A narrower CIDR does not
//    help either (10.244.0.0/16 + 10.105.0.0/16 were measured: still denied); only
//    `toEntities: ["cluster"]` works.
//    Fix: an ADDITIVE policy next to the plugin's own (Cilium unions policies that
//    select the same endpoint), created only when the operator's declared intent
//    really is "no restriction" (0.0.0.0/0 present), so a restricted policy is never
//    widened by this patch.
//
// REMOVAL TRIGGER: once the plugin ships #14769 and honours cluster destinations in
// its egress policy, delete this file, the script and its mise task, reinstall the
// plugin clean, and drop the extra CiliumNetworkPolicy from each tenant namespace.
import { runWorker } from "@paperclipai/plugin-sdk";
import { createKubeConfig, makeKubeClients } from "./kube-client.js";
import upstreamPlugin from "./plugin.js";

const MARKER = "paperclip-homelab-patch:lease-sync-root";
const CLUSTER_EGRESS_POLICY = "paperclip-egress-cluster";
// Label VALUES cannot carry a colon (the API rejects it with 422).
const CLUSTER_EGRESS_MARKER = "paperclip-homelab-patch";
// The root the plugin's own pod spec mounts as the workspace (pod-spec-builder) and
// the value its realizeWorkspace returns when the caller names no remotePath.
const SYNC_ROOT = "/workspace";
const UNRESTRICTED_CIDR = "0.0.0.0/0";

const definition = { ...upstreamPlugin.definition };

function log(message) {
  // stderr only: stdout is the JSON-RPC channel to the host.
  process.stderr.write(`[paperclip-homelab-patch] ${message}\n`);
}

/**
 * Create the additive cluster-egress policy for the namespace the lease lives in.
 * Idempotent by 409. Deliberately non-fatal: the lease itself is valid without it,
 * and a throw here would break leases for a reason unrelated to the provider — the
 * log line is what makes the missing policy findable.
 */
async function ensureClusterEgressPolicy(config, namespace) {
  const clients = makeKubeClients(createKubeConfig({ inCluster: config.inCluster, kubeconfig: config.kubeconfig }));
  try {
    await clients.custom.createNamespacedCustomObject({
      group: "cilium.io",
      version: "v2",
      namespace,
      plural: "ciliumnetworkpolicies",
      body: {
        apiVersion: "cilium.io/v2",
        kind: "CiliumNetworkPolicy",
        metadata: {
          name: CLUSTER_EGRESS_POLICY,
          namespace,
          labels: { "paperclip.io/managed-by": CLUSTER_EGRESS_MARKER }
        },
        spec: {
          endpointSelector: { matchLabels: { "paperclip.io/role": "agent" } },
          egress: [{ toEntities: ["cluster"] }]
        }
      }
    });
    log(`created ${CLUSTER_EGRESS_POLICY} in ${namespace} (cluster egress for agent pods)`);
  } catch (error) {
    const status = error?.code ?? error?.statusCode;
    if (status === 409) return; // already there — the normal case
    log(`WARNING could not create ${CLUSTER_EGRESS_POLICY} in ${namespace}: ${error?.message ?? error}`);
  }
}

/**
 * Wrap one lease-returning verb so the returned metadata carries `remoteCwd`.
 * An expired resume (`providerLeaseId: null`) is passed through untouched, and an
 * existing root — a custom realized workspace on a resumed lease — always wins.
 */
function withSyncRoot(handler) {
  return async function patched(params) {
    const lease = await handler(params);
    if (!lease || typeof lease.providerLeaseId !== "string" || lease.providerLeaseId.length === 0) return lease;
    const config = params?.config ?? {};
    const namespace = lease.metadata?.namespace;
    // Only when the operator asked for unrestricted egress; see defect 2 above.
    if (
      config.egressMode === "cilium" &&
      typeof namespace === "string" &&
      Array.isArray(config.egressAllowCidrs) &&
      config.egressAllowCidrs.includes(UNRESTRICTED_CIDR)
    ) {
      await ensureClusterEgressPolicy(config, namespace);
    }
    const metadata = lease.metadata ?? {};
    if (typeof metadata.remoteCwd === "string" && metadata.remoteCwd.trim().length > 0) return lease;
    return { ...lease, metadata: { ...metadata, remoteCwd: SYNC_ROOT } };
  };
}

for (const verb of ["onEnvironmentAcquireLease", "onEnvironmentResumeLease"]) {
  if (typeof definition[verb] === "function") definition[verb] = withSyncRoot(definition[verb]);
}

log(`lease sync root = ${SYNC_ROOT} (${MARKER})`);

const patchedPlugin = { definition };
export default patchedPlugin;
runWorker(patchedPlugin, import.meta.url);
