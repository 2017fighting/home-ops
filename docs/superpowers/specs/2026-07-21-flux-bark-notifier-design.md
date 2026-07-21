# Flux → Bark convergence notifier

**Date:** 2026-07-21 **Status:** Approved (design) — pending implementation plan **Scope:** new `infrastructure/flux-notifier/` (namespace, RBAC, ConfigMap script, SOPS secret, Deployment, kustomization) + one Flux Kustomization entry in `clusters/home/main.yaml`. Replaces the session-only `/tmp/flux-watch.sh` monitor.

## Goal

A permanent, cluster-resident watcher that pushes a Bark notification when the cluster has fully converged on a new git revision — i.e. when every git-sourced Flux Kustomization has applied the latest `GitRepository/flux-system` revision **and** every Kustomization + HelmRelease is `Ready=True`. It also pushes one stuck-alert if a new revision stays unconverged for more than 15 minutes, so a broken push is never silent.

This is the permanent (GitOps-managed) equivalent of the session watcher running today, so the semantics are intentionally identical.

## Non-goals

- Per-resource/per-cycle notifications (rejected as too noisy — see Alternatives).
- Alerting on individual `Ready` flips outside the new-revision window.
- Notifying on non-git sources (`gateway-api-crds`, sourced from `GitRepository/gateway-api`) — it is required to be `Ready` but is excluded from the applied-sha comparison.
- A Flux-native `Provider`/`Alert` setup (wrong trigger granularity + needs a Bark relay anyway; see Alternatives).
- Egress to the public `bark.example.com` URL — pushes go to the in-cluster Bark service instead.

## Decisions (from brainstorming)

| Decision         | Choice                                                                                |
| ---------------- | ------------------------------------------------------------------------------------- |
| Trigger          | **New git revision applied cluster-wide** (not per-resource, not periodic)            |
| Failure handling | **Success + 15-min stuck alert** (one alert per stuck revision)                       |
| Namespace        | **dedicated `flux-notifier`** (keeps Flux's own ns pristine; matches repo convention) |
| Topology         | **Always-on Deployment** (not CronJob; not Flux Provider+Alert)                       |
| Push target      | **In-cluster `http://bark.bark.svc.cluster.local:8080`** (no external egress)         |
| Secret material  | **Bark device key in a SOPS Secret** (`BARK_KEY`) — only sensitive value              |
| Image            | **`alpine/k8s:1.33.3`** (kubectl + jq + curl + bash; tag pinned to cluster k8s)       |

## Alternatives considered

1. **CronJob + state ConfigMap** — rejected. Needs RBAC to mutate a ConfigMap, has schedule-granularity latency, and overlap races; more moving parts for no gain over an always-on loop.
2. **Flux native `Provider` + `Alert`** — rejected. Flux alerts fire on _per-resource_ reconciliation events (the noisy interpretation the operator turned down) and cannot express "cluster converged on new revision"; plus the `generic-webhook` JSON body does not match Bark's `/{key}` JSON shape, so a relay Deployment would still be required.

## Convergence rule (the core semantics)

Inputs polled each cycle (read-only, cluster-wide):

- `LATEST` = sha parsed from `GitRepository/flux-system` `.status.artifact.revision` (`refs/heads/main@sha1:<sha>` → take after `sha1:`).
- For each **git-sourced** Kustomization (`spec.sourceRef.kind=GitRepository`, `spec.sourceRef.name=flux-system`): the sha parsed from `.status.lastAppliedRevision`.
- Ready condition of every Kustomization and every HelmRelease.

Captured once at startup (guards against partial API reads looking "converged"):

- `EXPECTED_KS` = count of git-sourced Kustomizations (currently 43).
- `EXPECTED_HR` = count of HelmReleases (currently 36).

State held in process memory:

- `BASELINE` = the sha most recently notified (initialized to the current `LATEST` at startup, so a restart never produces a false push).
- `seen_since`, `fail_alerted` = per-target-sha timers for the stuck alert.

Logic each poll (45s):

1. If `LATEST` is empty (transient API miss) → skip poll.
2. If `LATEST` changed, reset stuck timers.
3. If `LATEST == BASELINE` → steady, nothing to do.
4. If `LATEST != BASELINE`:
   - Skip poll unless reads are complete (`ks_total == EXPECTED_KS`, `hr_total == EXPECTED_HR`) — partial reads are treated as transient.
   - **Converged** when `ks_at == EXPECTED_KS` **and** every Kustomization `Ready` **and** every HelmRelease `Ready` → push success, set `BASELINE = LATEST`, clear timers.
   - Otherwise advance the stuck timer; if elapsed > 900s and not already alerted for this `LATEST` → push one stuck-alert enumerating the lagging and not-ready resources, mark `fail_alerted = LATEST`. (If it later converges, the success push still fires.)

## Components — `infrastructure/flux-notifier/`

### `namespace.yaml`

Namespace `flux-notifier` with `kustomize.toolkit.fluxcd.io/prune: disabled`.

### `rbac.yaml`

- `ServiceAccount` `flux-notifier`.
- `ClusterRole` `flux-notifier` — `apiGroups`/`resources`/`verbs`:
  - `kustomize.toolkit.fluxcd.io` / `kustomizations` / `get, list`
  - `helm.toolkit.fluxcd.io` / `helmreleases` / `get, list`
  - `source.toolkit.fluxcd.io` / `gitrepositories` / `get, list`
- `ClusterRoleBinding` binding the ClusterRole to the ServiceAccount.

(No namespace-scoped Role needed — all three CRs are read cluster-wide. No write/secret permissions.)

### `configmap.yaml`

ConfigMap `flux-notifier-script`, `data.flux-watch.sh` = the watcher script (adapted from the session monitor): in-cluster `kubectl` uses the mounted ServiceAccount token automatically (no kubeconfig), pushes to `${BARK_HOST}/${BARK_KEY}` via JSON POST, logs to stdout (`kubectl logs`), and never exits. Mounted read-only at `/script` with `defaultMode: 0755`.

### `secret.sops.yaml`

SOPS-encrypted Secret `flux-notifier`, `stringData.BARK_KEY` = the Bark device token. Decrypted in-cluster by Flux via the `sops-age` key. (No other secrets; `BARK_HOST` is an internal service DNS name, not sensitive.)

### `deployment.yaml`

```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: flux-notifier
  namespace: flux-notifier
spec:
  replicas: 1
  selector:
    matchLabels:
      app.kubernetes.io/name: flux-notifier
  template:
    metadata:
      labels:
        app.kubernetes.io/name: flux-notifier
    spec:
      serviceAccountName: flux-notifier
      securityContext:
        runAsNonRoot: true
        runAsUser: 65532
        seccompProfile:
          type: RuntimeDefault
      containers:
        - name: watcher
          image: alpine/k8s:1.33.3
          imagePullPolicy: IfNotPresent
          command: ["bash", "/script/flux-watch.sh"]
          env:
            - name: BARK_KEY
              valueFrom:
                secretKeyRef:
                  name: flux-notifier
                  key: BARK_KEY
            - name: BARK_HOST
              value: "http://bark.bark.svc.cluster.local:8080"
            - name: BARK_GROUP
              value: Flux
            - name: POLL_SECONDS
              value: "45"
            - name: STUCK_WARN_SECONDS
              value: "900"
          resources:
            requests:
              cpu: 25m
              memory: 32Mi
            limits:
              memory: 96Mi
          volumeMounts:
            - name: script
              mountPath: /script
              readOnly: true
      volumes:
        - name: script
          configMap:
            name: flux-notifier-script
            defaultMode: 0755
```

No `nodeSelector` — the pod needs only API-server + in-cluster DNS reachability, which every node has. No probes (it is a best-effort loop; a wedged pod is restarted by `restartPolicy: Always` on crash).

### `kustomization.yaml`

`resources` in creation order: `namespace.yaml` → `rbac.yaml` → `configmap.yaml` → `secret.sops.yaml` → `deployment.yaml`.

## Flux wiring — `clusters/home/main.yaml`

Add a Flux Kustomization:

```yaml
apiVersion: kustomize.toolkit.fluxcd.io/v1
kind: Kustomization
metadata:
  name: flux-notifier
  namespace: flux-system
spec:
  path: ./infrastructure/flux-notifier
  sourceRef:
    kind: GitRepository
    name: flux-system
  interval: 1h
  retryInterval: 10s
  timeout: 5m
  prune: true
  dependsOn:
    - name: flux-system
  decryption:
    provider: sops
    secretRef:
      name: sops-age
```

`bark` is **not** a `dependsOn`: if the Bark pod is down at push time, the curl fails soft (logged, retried next poll) — there is no deploy-time dependency.

## Configuration knobs (env, no code change to tune)

| Env                  | Default                                   | Meaning                                |
| -------------------- | ----------------------------------------- | -------------------------------------- |
| `BARK_KEY`           | (secret)                                  | Bark device token                      |
| `BARK_HOST`          | `http://bark.bark.svc.cluster.local:8080` | Push target                            |
| `BARK_GROUP`         | `Flux`                                    | Bark notification group                |
| `POLL_SECONDS`       | `45`                                      | Seconds between convergence checks     |
| `STUCK_WARN_SECONDS` | `900`                                     | Seconds before a stuck revision alerts |

## Error handling / edge cases

- **Transient API miss** (empty `LATEST`, or partial reads not matching `EXPECTED_*`): poll skipped, never falsely reports converged.
- **Pod restart**: `BASELINE` re-initializes current `LATEST`; no duplicate or false push.
- **New revision supersedes an unconverged one**: `LATEST` advances, timers reset; the notifier targets the newest sha and pushes once it converges (the skipped intermediate sha is never pushed, by design).
- **Bark unreachable**: curl failure logged, retried next poll; does not affect convergence state.
- **Script crash**: `restartPolicy: Always` restarts the pod; state is rebuilt.

## Open implementation notes (to verify during the build, not design changes)

- Confirm `docker.io/alpine/k8s:1.33.3` resolves through the Harbor `dockerio` proxy (Kyverno rewrite). If it 404s like the known ghcr proxy gaps, add the namespace to the Kyverno exclusion list (pull `docker.io` directly).
- Confirm `runAsUser: 65532` works with the `alpine/k8s` image and the `0755`-mounted script; adjust the security context if the image refuses non-root.
- Bark JSON push shape: `POST ${BARK_HOST}/${BARK_KEY}` with body `{"title":..., "body":..., "group":...}` and `Content-Type: application/json; charset=utf-8` (matches the self-hosted `finab/bark-server` v2 API already in use by the session watcher).

## Transition from the session watcher

1. Build and merge the permanent component.
2. Once the Deployment is live and its first real push is observed (on the next real git push), stop the session monitor (`TaskStop bpxyb36eo`).
3. No gap: the session watcher remains armed between merge and first permanent push.
