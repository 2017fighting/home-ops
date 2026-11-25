# YAML key-order conventions

These rules pin the field order for every YAML manifest in the repo. `prettier` (our formatter) does **not** sort keys, so without this the repo drifts — this file is the manual/AI reference that keeps files uniform and diffs clean. When in doubt, mirror a recent real file rather than inventing order.

**Default:** standard Kubernetes field ordering — `apiVersion` → `kind` → `metadata` → `spec` → `status` (status rarely hand-written). This is a _semantic_ order, **not** alphabetical. Within a section, apply the specific rules below; for any field not named below, keep the order the surrounding files already use.

## Top-level & metadata

- Top-level keys: `apiVersion`, `kind`, `metadata`, then `spec`.
- `metadata`: `name` → `namespace` → `labels` → `annotations` → `finalizers`.
- **`metadata.namespace` IS set** on every namespaced resource we own (HelmRelease, HTTPRoute, ConfigMap, Secret, PVC, Database, …). The only namespace that omits it is the Flux `Kustomization` rendered by the `clusters/home/` ResourceSets (those live in `flux-system` and set `metadata.namespace: flux-system`).

## File header comment

Every manifest starts with a `#` comment block (after the leading `---`) describing what the resource is and noting anything unusual — image variant, node profile, deps, what's SOPS'd. Mirror `apps/moviepilot/helmrelease.yaml` or `apps/jellyfin/helmrelease.yaml`. One line is fine for trivial resources.

## HelmRelease (app-template) — `apps/*/helmrelease.yaml`

```yaml
spec:
  releaseName # always set, = <app> (drives the service name — see the naming rule below)
  interval
  timeout # optional
  targetNamespace
  install # optional — retry strategy (spec.install.strategy.name: RetryOnFailure, not legacy remediation.retries)
  upgrade # optional — retry strategy (spec.upgrade.strategy.name: RetryOnFailure, not legacy remediation.retries)
  chartRef # kind OCIRepository, name app-template — the ONE fleet-wide source
  valuesFrom # if present — a ConfigMap this release reads its values from (infra charts: gpu-operator, cert-manager); after chartRef, before values
  values:
    defaultPodOptions # if present (nodeSelector, securityContext, etc.)
    controllers
    service
    persistence # if present — AFTER service
```

- `values` siblings go: `defaultPodOptions` → `controllers` → `service` → `persistence` (persistence is last, not alphabetical).
- `controllers.main`: `annotations` → `type` → controller-specific (`statefulset`/ `cronjob`) → `pod` → `initContainers` → `containers` (initContainers before containers). The controller key is `main`; `releaseName: <app>` makes the deployment `<app>-main`, and the SERVICE `<app>` only when the release declares one service — with more than one it is `<app>-<serviceKey>` (gitea: `gitea-main`, `gitea-ssh`). The route's `backendRef.name` must match that derived name.
- `containers.app`: `image` → `securityContext` → `env` → `envFrom` → `resources` → `probes`. (`image` first within the container; `env` before `envFrom` — explicit entries are ordered and win over `envFrom` keys.)
- `image`: `repository` → `tag` → `pullPolicy`.
- `resources`: `requests` → `limits`.
- `probes`: `liveness` → `readiness` → `startup`.
- `service.main`: `controller` → `annotations` → `ports`.
- `persistence.<name>`: `type` → `accessMode` → `size` → `storageClass` → `volumeName` → `globalMounts` (then `advancedMounts` if present). Sibling entries under `persistence` (e.g. `config`, `cache`, `media`) can be in any order.

Non-app-template HelmReleases (infra charts: traefik, descheduler, …) follow the same outer `spec` order; their `values` is chart-specific — keep upstream's order.

## App registration — `clusters/home/app-registry.yaml` (ResourceSet)

Apps register as ONE input row in `spec.inputs`, alphabetical; the shared template owns interval/retryInterval/timeout/prune/wait/sourceRef and renders decryption unconditionally (no-op without SOPS files). A row may carry FIVE fields — `name`, `path`, `edge`, `deps`, `extraNsLabels` — and the lint judges that set against this template, so a key the template does not read is a finding (lint check 1b, #331). Row field order is fixed:

```yaml
- name: <app>
  path: apps/<app>
  edge: <gated|sso|native|machine> # Gate Class; required on every app that has an HTTPRoute
  extraNsLabels: # only privileged apps; the pod-security admission labels
    pod-security.kubernetes.io/enforce: privileged
  deps: # objects, not bare strings; write `deps: []` when the app needs none
    - name: <dep>
```

`deps` is CONDITIONAL, not universal — it is derived from what the app consumes. The lint enforces these mechanically (re-run `uv run --script scripts/lint.py` to check rather than trusting this list, which can drift): a dep name must resolve to an infra-pivot row or a registered app; an app with an `httproute.yaml` must depend on `traefik`; an app whose HelmRelease requests `nvidia.com/gpu` must depend on `gpu-operator`; a `pg-<app>.yaml` Database CR exists if and only if the row depends on `infra-database-cluster`; and such a row must also depend on `reflector`. The dep graph must be a DAG (check 4d): since both templates render `deps` into `spec.dependsOn`, a loop — including one that closes through an infra-pivot row — fails with the path named. Left unchecked: media → `storage`, SSO → `authelia`, another app's API → that app. Two rows legitimately carry NONE: `meilisearch` and `smtp-relay` (`deps: []`) — both are cluster-internal with no HTTPRoute, no GPU, no DB, no media, each with a comment saying so.

Row removal runbook: delete the row, then `flux delete kustomization <app> -n flux-system`, then `kubectl delete ns <app>` (rendered KSs and Namespaces carry BOTH `kustomize.toolkit.fluxcd.io/prune` and `fluxcd.controlplane.io/prune` disabled — the operator's GC honors only its own key, so neither is auto-GC'd; empirically verified 2026-10-10). A `valuesFrom` ConfigMap the app owns IS garbage-collected (no marker) — drop the HelmRelease's `valuesFrom` entry in the same change or it errors on the missing source. An app with a PVC leaves one more thing: helm-controller deletes the claim, but on `truenas-nfs-retain` the PV **survives** it (`Retain`) and must be deleted by name — and while the pod was mounting it a VolumeAttachment pointed at that PV, so AFTER the claim is gone run `mise run va-audit` and see the attachment gone and not stuck (issue #84's shape) BEFORE `kubectl delete pv <name>`; `pv-audit` then reports the orphan until it is (ADR-0043).

## Infra Kustomization — `clusters/home/infra-pivot.yaml` (ResourceSet rows)

Infra components register as ONE input row; the shared template owns interval (1h) / retryInterval (10s) / timeout default (5m) / prune / wait default (true) / decryption (rendered unconditionally). Optional fields use `dig` defaults — the operator runs templates `missingkey=error`, and sprig `default` treats `false` as empty, so `dig` is the only correct fallback. A row may carry SEVEN fields — `name`, `path`, `source`, `timeout`, `wait`, `edge`, `deps` — and the same check (1b) compares that set to this template, so a key it does not read is a finding. Row field order:

```yaml
- name: <ks-name>
  path: infrastructure/<dir> # repo-root-relative, no leading ./
  edge: <gated|sso|native|machine> # Gate Class — only for a row that owns a route (monitoring, flux-webhook)
  source: <gitrepo> # ONLY when not the default flux-system (e.g. gateway-api); path is then external to this repo
  timeout: 15m # only when not 5m
  wait: false # only when deliberately not waiting
  deps: # objects like app-registry rows; omit entirely when there are none
    - name: <dep>
```

Row removal runbook: `flux delete kustomization <name> -n flux-system` FIRST (the KS deletion finalizer prunes that component's objects deliberately), then drop the row. These rendered KSs carry BOTH prune markers (`kustomize.toolkit.fluxcd.io/prune` + `fluxcd.controlplane.io/prune`), so the row drop itself GCs nothing — and that is exactly why the manual delete stays FIRST: with the operator marker absent (as it was before #70) the row drop would have performed that destructive deletion for you.

## Kustomize kustomization.yaml

```yaml
resources # first
configMapGenerator # if used
generatorOptions # if used
```

Resource list order (creation order): `configmap.yaml` → `<app>-secret.sops.yaml` → `helmrelease.yaml` → `httproute.yaml` (only the ones that exist for the app). No `namespace.yaml` — the App Registry renders the namespace; a file here is a lint failure (bridge file).

**Scope:** this section is for the kustomization ROOTS that still carry the file (`infrastructure/*`, `clusters/*`). An APP directory has none (2026-10-12) — app dirs are plain build roots that Flux autodetects, so there is no `resources:` list to order: every `*.yaml` in the directory applies. Lint fails on a `kustomization.yaml` reappearing, on a `.yml`, on a subdirectory, and on a non-manifest `*.yaml` (which autodetection would silently DROP).

## Other kinds

- **Namespace** (non-registry only — app namespaces come from the registry template): `metadata.name` → `metadata.labels` (with `kustomize.toolkit.fluxcd.io/prune: disabled`).
- **HTTPRoute**: `parentRefs` → `hostnames` → `rules` (`rules[].matches` before `rules[].backendRefs`).
- **ConfigMap / Secret**: `metadata` → `data` (Secrets use `stringData`).
- **PersistentVolume / PersistentVolumeClaim**: never hand-written — rendered by the substrate ResourceSet (`clusters/home/hardlink-substrate.yaml`).

## cnpg role-password sources — `infrastructure/database/cnpg-cluster/role-password-<app>.sops.yaml`

Not app-local (CONTEXT.md "Role-Password Mirror"): type `kubernetes.io/basic-auth`, `stringData: username/password`, label `cnpg.io/reload: "true"`, plus exactly three annotations — `reflector.v1.k8s.emberstack.com/reflection-allowed: "true"`, `…reflection-auto-enabled: "true"`, `…reflection-auto-namespaces: "^<consuming-ns>$"` (the regex IS the mirror membership; role ≠ ns is fine, see `hapi` → `^hapi-hub$`). Apps consume the mirror via explicit env `secretKeyRef` (`name: <app>-role-password`, `key: password`) — DB passwords never appear in `<app>-secret.sops.yaml`. URL-style apps use two ordered env entries (password first, then the URL referencing `$(VAR)`) instead of storing the URL.

## HelmRepository / OCIRepository (infrastructure/sources)

`metadata` → `spec`: `interval` → `type` → `url` (HelmRepository) or `url` → `ref` → `layerSelector` (OCIRepository).

## What NOT to sort

- **Values inside `configMap.data.*`** that are embedded config strings (e.g. an app's YAML/INI blob stored as a string) — leave the embedded content as-is.
- **`env`/`data` maps** where order is meaningful to the image (rare; if an app's docs say order matters, leave it).
