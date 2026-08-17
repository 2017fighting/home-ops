# Flux → Bark notifier v2: notification-controller + canary + forwarder

**Date:** 2026-08-16 **Status:** Approved (design) — pending implementation plan
**Scope:** rework `infrastructure/flux-notifier/` (delete polling script + RBAC; add Provider/Alerts + Go forwarder Deployment), new `infrastructure/flux-notifier/canary/` Kustomization dir, edits in `clusters/home/main.yaml`. Supersedes `2026-07-21-flux-bark-notifier-design.md`.

## Goal

Same user-facing behavior as v1, on an event-driven architecture:

- **One** Bark push when the cluster has fully converged on a new git revision (aggregation preserved — the v1 semantics the operator explicitly chose).
- Failure notifications that are **faster and more precise** than v1's 15-minute stuck alert: immediate, per-resource, with the failing object's name and reason.
- Zero custom polling, zero custom state machine, minimal custom code. Delete the 110-line bash watcher, its RBAC, and its API-server polling load.

## What changes vs v1 (summary)

|                     | v1 (current)                          | v2 (this design)                                            |
| ------------------- | ------------------------------------- | ----------------------------------------------------------- |
| Trigger             | 45s poll loop in bash                 | Flux events via notification-controller (already running)   |
| Aggregation         | in-memory count of Ks+HR Ready        | `dependsOn` graph → canary Kustomization                    |
| Success push        | after all Ready at new sha            | canary `Applied revision` event                             |
| Failure push        | 15-min stuck warning (single summary) | immediate error events (per failing object)                 |
| Custom code         | 110-line bash + Deployment + RBAC     | ~40-line stateless Go forwarder + Deployment (no RBAC)      |
| API server load     | 2–3 list calls per 45s                | none (event push)                                           |

## Verified facts (measured, not assumed)

1. notification-controller v1beta3 is deployed by the Flux Operator, `--watch-all-namespaces`, healthy. No Alert/Provider exists yet; only a `github-receiver`.
2. Bark (v2 API, `route_push.go`) parses only `device_key`, `title`, `subtitle`, `body`, `sound`, … from JSON. Flux's event JSON carries the text in `message` → falls into ExtParams → **blank notification** (empirically confirmed on-device). Therefore a format-converting forwarder is mandatory; a direct `generic` Provider → Bark is not viable.
3. `Alert.spec` supports `eventSeverity` (info/error), `inclusionList`/`exclusionList` (regex on event message), per-object `eventSources`.
4. `wait: true` on our app Kustomizations makes kustomize-controller wait for the **entire inventory** — including HelmReleases (confirmed: peerbanhelper Ks inventory contains its HR; Healthy=True after HR Ready).
5. `dependsOn` is a hard gate: a dependent Ks does not reconcile until all dependencies are Ready at the target revision (Flux docs + prior in-repo experience).
6. GHCR path is proven: `ghcr.io/2017fighting/autosubs` is public, pulled via the Harbor `ghcr` proxy (Kyverno rewrite), no imagePullSecrets needed.

## Architecture

```
Flux controllers (kustomize / helm / source)
  │ Kubernetes events
  ▼
notification-controller (existing, watch-all-namespaces)
  │ Alert-error:  eventSeverity=error, all Flux CRs      → immediate push
  │ Alert-info:   eventSeverity=info, Ks/flux-canary only,
  │               inclusionList "^Applied revision"      → one push per revision
  ▼
Provider (generic) → http://bark-forwarder.flux-notifier.svc.cluster.local:8080/hook
  │ POST Flux event JSON (message, severity, reason, involvedObject, …)
  ▼
bark-forwarder (new Go Deployment, stateless)
  │ rewrite to Bark shape: {title, body, group}
  ▼
Bark svc (bark.bark:8080) → phone
```

### Aggregation: the canary Kustomization

New `flux-canary` Kustomization — an empty-dir Kustomization (kustomization.yaml with empty `resources: []`) whose `spec.dependsOn` lists **all other 45 Kustomizations** in `clusters/home/main.yaml`.

- All deps Ready at revision X → canary reconciles → emits `Applied revision: refs/heads/main@sha1:X`. That single event **is** "cluster converged on X". No counting, no state.
- The forwarder stays a pure stateless formatter.
- Failure path is covered by the error Alert regardless of the canary (a stuck dependency leaves the canary `DependencyNotReady`; the *failing* dependency emits its own error event immediately).
- Maintenance rule: every new Kustomization registered in `main.yaml` gets one line in the canary's `dependsOn`. Forgetting a line degrades gracefully — the push may arrive before that one straggler finishes; failures still alert immediately. The list is declarative and diff-reviewable.

### Alert 1 — error (immediate failure alerts)

- `eventSeverity: error`
- `eventSources`: `GitRepository`, `Kustomization`, `HelmRelease` across the cluster (each kind with its own eventSources entry; exact namespace scoping finalized in the implementation plan — our Ks live in `flux-system`, HRs in app namespaces).
- No aggregation: one push per failing object (a broken push typically yields 1–3 pushes: the HR, its Ks, maybe the canary's DependencyNotReady — accepted; the operator confirmed per-object granularity for errors).

### Alert 2 — info (converged push)

- `eventSeverity: info`
- `eventSources`: exactly one object — `Kustomization/flux-canary` in `flux-system`.
- `inclusionList: ["^Applied revision"]` — the canary's periodic no-change reconciles emit `Reconciliation finished in …` (filtered out); only an actual new-revision apply passes.
- Net effect: exactly one ✅ push per merged revision, carrying `main@<sha>` — same payload as v1.

### bark-forwarder (Go)

- ~40 lines: `net/http` server on `:8080`, path `/hook`; parse Flux event JSON; build Bark JSON `{title, body, group}`; POST to `${BARK_HOST}/${BARK_KEY}` (defaults `http://bark.bark.svc.cluster.local:8080`).
  - `title`: severity emoji (✅/⚠️/❌) + `reason`
  - `body`: `message` + `involvedObject.kind/namespace/name`
  - `group`: `Flux` (env-configurable)
- Stateless; no ServiceAccount token needed (`automountServiceAccountToken: false`); restricted PodSecurity like autosubs; requests ~10m/15Mi.
- Image: built locally (docker 29.x), pushed to `ghcr.io/2017fighting/bark-forwarder:v1.0.0` (public, same path pattern as autosubs). Source lives in this repo under `infrastructure/flux-notifier/forwarder/` (Go module; not rendered by Flux — the deployed artifact is the image only).

### Secrets

Existing SOPS secret `flux-notifier` (BARK_KEY) is reused as-is; it moves from watcher-env to forwarder-env. No new secret material.

## Repo changes

**Delete:** `configmap.yaml` (bash script), `rbac.yaml` (SA + ClusterRole + Binding), old `deployment.yaml` shape.
**Rewrite:** `deployment.yaml` (forwarder + Service), `kustomization.yaml` (new resource list).
**Add:** `provider.yaml`, `alert-error.yaml`, `alert-info.yaml`, `forwarder/` (Go source + Dockerfile), `canary/` (kustomization.yaml with empty resources), main.yaml entry for the `flux-canary` Kustomization (with the full dependsOn list).

Namespace `flux-notifier` is kept (no namespace churn).

## Error handling & edge cases

- **Bark down:** notification-controller retries failed webhook deliveries; the forwarder returns non-2xx on upstream failure so the retry engages. v1 failed soft and silently; v2 retries.
- **Forwarder crash-looping:** it is the sink for its own error events — accepted blind spot, same as v1's watcher being a single point. `restartPolicy: Always`; recovery is automatic.
- **Restart mid-convergence:** delivery state lives in notification-controller, not the forwarder; a failed POST is retried. Unlike v1, a forwarder restart during convergence does not drop the push.
- **Renamed/deleted Ks:** a stale canary dependsOn entry referencing a missing Ks makes the canary block forever on `DependencyNotReady`. Flux emits that as an event on the canary — severity `error` → error Alert → phone. Visible, not silent.
- **Cluster idle (periodic reconciles):** canary no-change reconciles are filtered by `^Applied revision`; quiet.

## Testing / verification plan

1. Forwarder offline: run locally against a curl-echo fake Bark; feed sample Flux event JSONs (Applied / error / DependencyNotReady); assert title/body/group mapping.
2. Cluster verification after rollout:
   - `kubectl -n flux-notifier get provider,alert` → Ready.
   - Merge a no-op revision → expect exactly one ✅ push with the new sha.
   - Break a HelmRelease on a branch, reconcile → expect error push(es) naming the failing object.
3. Watch notification-controller logs for webhook delivery retries during any Bark downtime.

## Alternatives considered (this round)

1. **Direct `generic` Provider → Bark** — rejected: field-shape mismatch proven empirically (blank pushes).
2. **Stateful forwarder (startup count + in-memory aggregation)** — rejected: keeps RBAC + state machine + re-baseline logic; ≈ rewriting the bash script in Go; the canary expresses the same aggregation declaratively.
3. **VMAlertmanager as the grouping layer** — rejected: couples Flux events into the monitoring stack, alertmanager webhook shape still needs a Bark formatter, sops-managed alertmanager config is already delicate.
4. **Keep v1 polling script, patch it** — rejected: keeps API-server polling, 45s latency ceiling, and a bespoke state machine.

## Post-review corrections (2026-08-17)

Final whole-branch review (verified against kustomize-controller v1.9.4 and
notification-controller v1.9.3 source + live events) corrected two premises:

1. **No "Applied revision" event exists.** That string is the Ready
   *condition* message. The success *event* is `Reconciliation finished in
   <dur>, next run in <interval>` (reason `ReconciliationSucceeded`,
   severity info); the revision rides in event metadata
   (`kustomize.toolkit.fluxcd.io/revision`). Fixes: Alert inclusionList
   matches `^Reconciliation finished` + `^Dependencies do not meet` (the
   latter restores v1's stuck-warning semantics); canary interval 8760h so
   periodic no-change reconciles don't spam; forwarder parses the metadata
   revision (image v1.0.1).
2. **`namespace: "*"` in eventSources matches nothing** — namespace matching
   is a literal compare; the wildcard is name-only. Fix: the error Alert
   enumerates all 36 HelmRelease namespaces explicitly; also added
   HelmRepository/OCIRepository sources in flux-system (Harbor-cert-expiry
   class failures).
