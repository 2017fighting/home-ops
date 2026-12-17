---
name: add-app
description: >
  Use when deploying a NEW application to the Talos/Flux cluster — scaffolding a flat apps/<app>/ dir (app-template HelmRelease, optional HTTPRoute/ConfigMap/SOPS secret — no kustomization.yaml: the dir is a plain build root, and the namespace comes from the App Registry) and registering it in the App Registry (clusters/home/app-registry.yaml). Covers scheduling-by-resource-limits (nvidia.com/gpu is the GPU pin), CNPG + SOPS wiring, and the hardlink-substrate membership row for media apps. Triggers: "add X to the cluster", "deploy <app>", "new app", "scaffold <app>".
---

# Add a New Application

Scaffolds `apps/<app>/` (flat — one dir per app, the app IS its own namespace) with an app-template `HelmRelease`, then registers it in the App Registry (`clusters/home/app-registry.yaml`). **Every value below comes from current repo conventions — when in doubt, mirror a recent real app instead of inventing structure.**

Our model differs from upstream bjw-s in three deliberate ways: we register apps as input rows in the App Registry (`clusters/home/app-registry.yaml` — a flux-operator ResourceSet renders the per-app Kustomization from a shared template; no hand-written blocks, not per-app `ks.yaml`), we source app-template from ONE fleet-wide `OCIRepository` (`infrastructure/sources/app-template.yaml`) that every HelmRelease references via `chartRef` — the chart version is pinned in that one file, never per-app, and **`metadata.namespace` IS set** on every namespaced resource.

| Reference app | Shows |
| --- | --- |
| `apps/whoami` | Minimal stateless app: namespace + HelmRelease + HTTPRoute, no secrets/persistence |
| `apps/moviepilot` | envFrom both ConfigMap + SOPS secret, standalone PVCs (`existingClaim`), media persistence, multi-app `dependsOn` |
| `apps/jellyfin` | GPU via the `nvidia.com/gpu` resource limit (the limit IS the cp-1 pin), CNPG via Role-Password Mirror (no SOPS), multi-PVC + shared media mount |
| `apps/vaultwarden` | URL-style DB: mirror env + `$(VAR)`-composed `DATABASE_URL`, stateful PVC |
| `apps/lanraragi` | `edge: gated` — the registry row's `edge` field IS the whole auth wiring; the route carries nothing |
| `apps/outline` | `edge: sso` — the app is a VoidAuth OIDC client and logs in itself; the route still carries nothing |

## Step 1: Gather details

Ask the user (AskUserQuestion) for anything not already given:

1. **App name** — becomes the namespace, release name, service name, and `<app>.${cluster_domain}`.
2. **Image** repository + tag — pull the current tag from upstream's release page; **do not copy a tag from memory**.
3. **Port** the app listens on, and the **hostname** (→ HTTPRoute). Whether a human signs in and how far it gets — the registry row's `edge:` class (CONTEXT.md "Gate Class"): `gated` (the edge gate asks for a session, and the row owes `gateGroups:`, for an app with no SSO of its own), `sso` (the gate bypasses — the app is a VoidAuth OIDC client), `native`/`machine` (neither, and say why). One field, nothing on the route.
4. **Scheduling** — nothing to declare by default: the Workload Profile vocabulary is retired (#217). A GPU app pins itself with a `nvidia.com/gpu` resource limit (only cp-1 has the device plugin — the limit IS the pin, and `deps: gpu-operator` + the limit are all the row needs); never put nodeSelector/tolerations inline (lint rejects them).
5. **State** — does it store data? Which volumes, sizes, and tiered storageClass (`truenas-nfs-snap90d|snap30d|snap14d|snap7d|scratch`, or `truenas-iscsi-*` per ADR-0075 — `truenas-nfs-retain` is retired; declare standalone `*-pvc.yaml` files and reference them via `existingClaim`, ADR-0055; or add a hardlink-substrate row in `clusters/home/hardlink-substrate.yaml` for the shared media mount).
6. **Database** — CNPG postgres? Then FOUR pieces, none of them app-local: (a) a `Database` CR in `infrastructure/database/cnpg-cluster/` (see the moviepilot/openlist migration memories); (b) a `role-password-<app>.sops.yaml` in the same dir — type `kubernetes.io/basic-auth`, `stringData: username/password`, label `cnpg.io/reload: "true"`, plus the three reflector annotations with `reflection-auto-namespaces: "^<app>$"` (CONTEXT.md "Role-Password Mirror"); (c) registry deps `infra-database-cluster` AND `reflector`; (d) a role row in `spec.managed.roles` in `infrastructure/database/cnpg-cluster/cluster-pg.yaml` (`name: <app>`, `login: true`, `passwordSecret.name: <app>-role-password`) — the Database CR does NOT create its owner role; cnpg creates/syncs it from that row (hot-applied, no pod restart). Omitting (d) fails the Database CR with `role "<app>" does not exist` (multica first deploy). The DB password NEVER goes into `<app>-secret.sops.yaml` — the app reads the mirror via env `secretKeyRef` (name `<app>-role-password`, key `password`; URL-style apps compose `DATABASE_URL` with `$(VAR)` expansion instead).
7. **Secrets** — which env vars are secret (→ SOPS `<app>-secret.sops.yaml`) vs non-secret (→ `<app>-env` ConfigMap). DB password excluded — see step 6. Get exact env var names from upstream — never guess.
8. **Dependencies** — other apps/infra this one talks to (qBittorrent, jellyfin, VoidAuth OIDC, redis, …).
9. **Integration surface** — for every stateful dependency (db/cache/queue), enumerate the app's env schema from upstream source BEFORE recommending where state lives: the schema decides the options. (homarr's `REDIS_DATABASE_INDEX` was what made the cluster's shared valkey viable — a recommendation issued before reading it had to be reversed mid-deploy, 2026-11-13.)

## Step 2: Create the files

Layout (flat — only create the optional files you actually need):

```
apps/<app>/
├── helmrelease.yaml
├── httproute.yaml            # only if ingress
├── configmap.yaml            # only if non-secret env / config
├── <app>-secret.sops.yaml    # only if secrets (SOPS-encrypted)
```

There is deliberately **no `kustomization.yaml`**: the app dir is a PLAIN build
root, and kustomize-controller generates the file itself from every `*.yaml` in
the directory (2026-10-12). So everything here applies automatically and
nothing can be held back — a file you do not want applied must not sit in this
directory. Lint fails on a `kustomization.yaml` reappearing, on a non-manifest
`*.yaml` (autodetection would silently DROP it), and on a `# hand-applied:` marker
(meaningless here — a plain root applies every manifest regardless).

### The namespace — NOT a file here

The App Registry renders it, in its own ordered step BEFORE the app's Kustomization (`spec.steps`: `namespace` → `app`), so a first deploy needs no manual unblock and no bridge file. A row is
all the namespace needs; do NOT create `apps/<app>/namespace.yaml` — lint fails
on it as a bridge file (two owners of one namespace). The template stamps BOTH
prune markers (`kustomize.toolkit.fluxcd.io/prune` for kustomize-controller,
`fluxcd.controlplane.io/prune` for the operator's own GC) unconditionally, so no
row can render an unprotected namespace.

Privileged apps (privileged pods: hath, lancache, qbittorrent)
add `extraNsLabels` to their registry row instead — the template ranges them
into the namespace labels alongside the markers:

```yaml
    - name: <app>
      path: apps/<app>
      extraNsLabels:
        pod-security.kubernetes.io/enforce: privileged
```

Media mounts add NO file here either — they are one row in
`clusters/home/hardlink-substrate.yaml` (see "Media mount" below).

### The directory IS the kustomization

No manifest to write — the controller autodetects the directory. Two rules that
used to live in the (now deleted) `kustomization.yaml` still hold, and lint
enforces both:

- **NEVER add a `namespace:` directive.** It would have to live in a
  `kustomization.yaml` you must not create, and the kustomize namespace
  transformer rewrites SOPS metadata pre-decryption (2026-08-21 incident).
- **No `components:`.** The retired `workload-profile-*` and `edge-parentref`
  components are gone from apps: the Workload Profile vocabulary is retired
  entirely (#217 — scheduling is resource limits), and the edge identity is applied by the
  registry template's HTTPRoute patch. Lint rejects a Component file in an app dir.

Rendering one locally (there is no `kustomize build apps/<app>` any more):

```bash
mise run render apps/<app>        # synthesises the same file list Flux builds
```

### helmrelease.yaml

```yaml
---
# <one-line what the app is; note anything unusual — image variant, deps,
#  what's SOPS'd>. Mirror the comment-header style of apps/moviepilot.
apiVersion: helm.toolkit.fluxcd.io/v2
kind: HelmRelease
metadata:
  name: <app>
  namespace: <app>
spec:
  releaseName: <app> # so app-template's sole service is named <app> (HTTPRoute backendRef)
  interval: 30m
  targetNamespace: <app>
  chartRef: # the ONE fleet-wide source; version pinned in infrastructure/sources/app-template.yaml
    kind: OCIRepository
    name: app-template
    namespace: flux-system
  values:
    # NO defaultPodOptions.nodeSelector/tolerations here — scheduling is expressed
    # by resource limits alone (a GPU app adds `nvidia.com/gpu: 1` under
    # resources.limits, which pins it to the only node with the device plugin);
    # lint rejects hand-rolled scheduling. Other defaultPodOptions keys
    # (securityContext, hostNetwork, …) go here if needed.
    controllers:
      main:
        annotations:
          reloader.stakater.com/auto: "true" # rolling-restart on config/secret change
        containers:
          app:
            image:
              repository: <image-repo> # upstream name, written verbatim (ADR-0026)
              tag: "<tag>"
              pullPolicy: IfNotPresent
            probes:
              liveness:
                enabled: true
                custom: true
                spec:
                  httpGet:
                    path: /
                    port: &port <port>
                  periodSeconds: 30
                  failureThreshold: 5
              readiness:
                enabled: true
                custom: true
                spec:
                  httpGet:
                    path: /
                    port: *port
                  periodSeconds: 10
              startup:
                enabled: true
                custom: true
                spec:
                  httpGet:
                    path: /
                    port: *port
                  failureThreshold: 60
                  periodSeconds: 10
    service:
      main:
        controller: main
        ports:
          http:
            port: <port>
            protocol: TCP
```

**Chart version lives in ONE place** — `spec.ref.tag` in `infrastructure/sources/app-template.yaml` (a bump upgrades the whole fleet; no app HelmRelease carries a version). To check the pin:

```bash
grep -A1 'ref:' infrastructure/sources/app-template.yaml
```

**Optional value blocks** (siblings under `values`; `oxfmt` does not sort keys, so order by hand — convention is `controllers`, `defaultPodOptions`, `persistence`, `service`):

Non-secret env + secret env together (ConfigMap `<app>-env`, Secret `<app>-secret`):

```yaml
envFrom:
  - configMapRef:
      name: <app>-env
  - secretRef:
      name: <app>-secret
```

Resources (the cluster is small and over-subscribed — set them):

```yaml
resources:
  requests:
    memory: 1Gi
  limits:
    memory: 2Gi
```

Per-app state (standalone `<app>-<name>-pvc.yaml` with a tiered class such as `truenas-nfs-snap14d`, referenced via `existingClaim` — ADR-0055):

```yaml
persistence:
  config:
    type: persistentVolumeClaim
    existingClaim: <app>-config
    globalMounts:
      - path: /config
```

Shared media dataset (pairs with a hardlink-substrate row; the PVC `claimName: media`):

```yaml
media:
  type: custom
  volumeSpec:
    persistentVolumeClaim:
      claimName: media
  globalMounts:
    - path: /media
```

GPU (only for `gpu: "true"` apps; injected by gpu-operator CDI, no `NVIDIA_*` env):

```yaml
resources:
  limits:
    nvidia.com/gpu: 1
```

Writable `/tmp` when `readOnlyRootFilesystem: true`:

```yaml
tmpfs:
  type: emptyDir
  globalMounts:
    - path: /tmp
```

Init container that chowns NFS state to the app UID (when the image has no PUID/PGID init — copy `apps/jellyfin/helmrelease.yaml` `fix-permissions`).

### httproute.yaml (only if ingress)

```yaml
---
apiVersion: gateway.networking.k8s.io/v1
kind: HTTPRoute
metadata:
  name: <app>
  namespace: <app>
spec:
  hostnames:
    - <app>.${cluster_domain}
  rules:
    - matches:
        - path:
            type: PathPrefix
            value: /
      backendRefs:
        - name: <app> # app-template names the sole service <release> = <app>
          port: <port>
```

**No `parentRefs` here** — the edge identity (Gateway `edge` in `networking`, listener `websecure`) is applied by the App Registry template's `spec.patches` (CONTEXT.md "Edge ParentRef"), so the route file carries hostnames/rules/filters only. Do NOT add a `parentRefs` block and do NOT add a component: the template patch owns `spec.parentRefs` wholesale (no merge key) and would silently overwrite a hand-written list — lint rejects both.

For **authentication** (CONTEXT.md "Gate Class"), the row's `edge:` field and nothing else. The gate is one Gateway-scoped `SecurityPolicy` (`infrastructure/edge/securitypolicy.yaml` — ADR-0030, ADR-0091 D3): Envoy's ext_authz asks **VoidAuth's ProxyAuth** (`voidauth.voidauth.svc:3000` `/api/authz/forward-auth`), whose **ProxyAuth Domain table** — rows in VoidAuth's database, written in its admin UI, stated in `docs/agents/commands.md` — answers. A `gated` app therefore needs no per-app Middleware, no route-level SecurityPolicy and nothing on the route — what makes it gated is a ProxyAuth row naming its hostname with the groups it admits, plus the row's own `gateGroups:` declaring the same (the declaration the runbook is held to; lint cannot read the database). **A new `gated` row is dark until its ProxyAuth row exists** — create it in VoidAuth's UI (Admin → ProxyAuth) before the row merges, or in the same window. `sso` means the app is an OIDC client of VoidAuth (`https://auth.<zone>/oidc` — the issuer is the `/oidc` mount, NO trailing slash) and carries the OIDC env/secret in its own HelmRelease (mirror `apps/outline`); add the client to `scripts/voidauth-bootstrap.py`'s `CLIENTS` and run it `--apply`. The Cloudflare side is derived from the same rows by Terraform — a row that loses its `native`/`machine` marking becomes an app nobody can reach.

### configmap.yaml (only if non-secret env)

```yaml
---
apiVersion: v1
kind: ConfigMap
metadata:
  name: <app>-env
  namespace: <app>
data:
  TZ: Asia/Shanghai
  <KEY>: "<value>"
```

### <app>-secret.sops.yaml (only if secrets)

Create the plaintext first, then encrypt in place with the repo's age key:

```yaml
---
apiVersion: v1
kind: Secret
metadata:
  name: <app>-secret
  namespace: <app>
type: Opaque
stringData:
  <SECRET_KEY>: "<value>"
```

```bash
sops --encrypt --in-place apps/<app>/<app>-secret.sops.yaml
sops -d apps/<app>/<app>-secret.sops.yaml >/dev/null   # round-trip check
```

Editing an existing secret — creation rules match by repo-relative path, so
`sops --set` and encrypting a `/tmp` file both fail with "no matching creation
rules"; the working shape is decrypt OUT to a temp, then plaintext ON the target
path, encrypt in place (never leave the plaintext there unencrypted — a failed
chain once truncated the file to 0 bytes):

```bash
sops -d apps/<app>/<app>-secret.sops.yaml > /tmp/s.yaml   # edit /tmp/s.yaml
cp /tmp/s.yaml apps/<app>/<app>-secret.sops.yaml
sops --encrypt --in-place apps/<app>/<app>-secret.sops.yaml
sops -d apps/<app>/<app>-secret.sops.yaml >/dev/null      # round-trip
```

Convention: `metadata.name` is `<app>-secret`; referenced via `envFrom.secretRef.name: <app>-secret`. The `.sops.yaml` suffix is how Flux's `decryption: sops` + `sops-age` key finds it. Never put a cnpg DB password here — that lives in the role-password source + reflector mirror (step 6).

### Media mount (only for the shared hardlink media dataset)

**No file in the app dir.** Add ONE row to `spec.inputs` in `clusters/home/hardlink-substrate.yaml` (alphabetical):

```yaml
- name: <app>
```

The ResourceSet template renders the PV (`media-hardlink-substrate-<app>`) + PVC (`media`, namespace `<app>`) pair with the NFS facts written once. The operator applies the pair directly — the old storage↔namespace deadlock no longer applies, and there is no `media-pvc.yaml` to copy. (Row removal runbook: `kubectl -n <app> delete pvc media && kubectl delete pv media-hardlink-substrate-<app>` — the prune-disabled marker blocks automatic GC; TrueNAS data is never touched.)

## Step 3: Register in the App Registry

Add ONE input row to `spec.inputs` in `clusters/home/app-registry.yaml` (alphabetical order). The shared template renders the Flux `Kustomization` — constants (interval/retryInterval/timeout/prune/wait/sourceRef) and SOPS decryption are NOT your concern; decryption renders unconditionally and is a no-op for apps without a `*.sops.yaml`:

```yaml
- name: <app>
  path: apps/<app>
  edge: <gated|sso|native|machine> # Gate Class — REQUIRED when the app has an HTTPRoute, ignored otherwise
  deps:
    - name: edge
```

**deps matrix** — `deps` is conditional, not universal, and LINT ENFORCES EXACTLY ONE ROW OF THIS TABLE: the Database-CR ↔ `infra-database-cluster` ↔ `reflector` link (check 3). Every other row is a judgement the lint cannot make for you. `smtp-relay` legitimately has no deps at all. Start from what the app actually consumes and add:

| The app needs…                  | add a dep                                         |
| ------------------------------- | ------------------------------------------------- |
| an HTTPRoute (ingress)          | `edge`                                            |
| CNPG postgres (a `Database` CR) | `infra-database-cluster` **and** `reflector`      |
| the shared media PV             | `storage`                                         |
| session/auth at runtime (`sso`)      | `voidauth`                                          |
| GPU                             | `gpu-operator`                                    |
| another app's API               | that app (e.g. `jellyfin`, `qbittorrent`)         |

`deps` has NO completeness check beyond the Database-CR pair — a missing edge/media/SSO/GPU/app dep reintroduces the apply race the old blocks encoded, and only the dangling-row half is caught (`pivot()` reports a dep that resolves to no row). Its SHAPE is checked, though: the two ResourceSets' rows form one DAG (lint check 4d, #332), so a dep on an app or infra row that already depends back on this one — directly or through any chain, including the infra pivot's rows — fails with the loop named as a path (`a → b → a`). (App removal runbook: delete the row, then `yes | flux delete kustomization <app> -n flux-system` (no TTY without the pipe; there is no `--yes`), then delete the app's PVCs by their LIVE names (`kubectl -n <app> get pvc` — a claim name need not match the persistence key; glance's key was `assets`, the claim was `glance`) plus the retained PVs behind them, then `kubectl delete ns <app>` — both rendered objects carry the prune-disabled markers, so neither is auto-GC'd. The namespace surviving is exactly why removal needs its own step: skipping it leaves a namespace nothing declares, which is invisible to lint. `mise run ns-audit` reports that class — see ADR-0016.)

## Step 4: Verify

```bash
git add apps/<app> clusters/home/app-registry.yaml  # STAGE FIRST — the lint judges what git TRACKS (the index)
                                                    # (#330): an untracked app dir reads as
                                                    # "row <app> points at missing apps/<app>"
uv run scripts/lint.py                                 # the authority for every rule below:
                                                    # namespace:/components/deps/service-name
bash scripts/validate.sh                             # the whole offline surface; ALSO the one
                                                    # thing a new app changes: the golden line in
                                                    # scripts/tests/fixtures/lint/main.stdout carries
                                                    # the app count — bump it in this commit
oxfmt --check apps/<app>                             # repo formatter; --write to fix
mise run render apps/<app> >/dev/null                # must render cleanly (plain dir)
flux build kustomization <app> --path apps/<app>     # if flux CLI available
sops -d apps/<app>/<app>-secret.sops.yaml >/dev/null # if secrets
```

`scripts/validate.sh` also runs the live-API dry-run on the pre-push hook, and that is the one
check a BRAND-NEW app could not pass before #576: its namespace is rendered by the row you are
adding, so until the merge is applied the API answers `namespaces "<app>" not found` for every
object in the new root. The stage now exempts exactly that refusal when the registry row in the
SAME commit declares the namespace for that root — the OK line counts those objects apart from
the accepted ones (`2 judged against a namespace this commit declares`) and names them on stderr.
So: do NOT `kubectl create namespace <app>` to make it green (git never sees it, the removal
runbook and `mise run ns-audit` then disagree with the cluster, and it writes to judge), and never
`LEFTHOOK=0` — that disarms the whole stage, #488's admission checks included. A refusal naming a
different namespace is still a typo to fix (`namespace: fob` in `apps/<app>`), and so is any other
refusal on the same object.

After committing + push, confirm reconciliation — for EVERY namespace the commit
touched, not just the new app: a modified shared app (edge/voidauth/database)
can CrashLoop under a green Kustomization, and the app behind it then reports
something misleading (homarr's `invalid_client` was authelia's crashloop,
2026-11-13):

```bash
flux get kustomizations -A | grep <app>
kubectl -n <ns> get pods,httproute   # once per namespace the commit touched
```

Show the user the created files and the registry row, and get confirmation before committing. Commit style: `feat(<app>): deploy`.

## Common mistakes

- **Running the lint before staging the new app** — since #330 the lint judges what git is TRACKING (`git ls-files` — the index — ∩ the scope patterns), not the working tree, so an untracked `apps/<app>/` does not exist to it and the brand-new registry row reports as `row <app> points at missing apps/<app>`. `git add` the app dir and the row first (Step 4 does) — staging is enough, no commit is needed; the flip side is that an EDIT to a tracked file is judged the moment it is saved.
- **Copying a PV+PVC file for the media mount** — the pair is a row in `clusters/home/hardlink-substrate.yaml`; no media-pvc.yaml exists to copy.
- **Forgetting a `deps` entry** in the registry row (edge/DB/storage/GPU) — lint catches ONLY the Database pair and a dep that resolves to no row; a missing edge, media, SSO, GPU or app dep is invisible to it, and reintroduces the apply race. (Decryption needs no flag — the template renders it unconditionally.)
- **Depending on an app that (transitively) depends on this one** — `deps` renders into `spec.dependsOn`, so the loop never converges: both Kustomizations sit `Ready=False` forever while looking merely slow. Lint check 4d names the path (`jellyfin → moviepilot → jellyfin`) and covers loops that cross into the infra pivot's rows, since an app row may depend on infra.
- **First deploy of a brand-new app: no longer a thing** — the registry's ordered `spec.steps` renders the namespace BEFORE the app's Kustomization, so the operator applies them in dependency order and health-checks between steps. The old failure mode (a build targeting a namespace that doesn't exist yet → operator aborts the whole apply → hand-written bridge file) is gone; do NOT write a bridge file — lint fails on `apps/<app>/namespace.yaml`, and inlining a Namespace doc into app-registry.yaml also fails (that file is asserted to be exactly the one ResourceSet doc). If a first deploy still stalls, look at the row's `deps` first.
- **Removing a registry row without `flux delete kustomization <app> -n flux-system` and `kubectl delete ns <app>`** — the rendered Kustomization and Namespace both carry prune-disabled markers, so neither is auto-GC'd; they linger and the Kustomization keeps reconciling. Delete both by hand.
- **Missing `releaseName: <app>`** — the service name is derived from it, and the route's `backendRef.name` must match. app-template names the service exactly `<releaseName>` when the release declares ONE service, and `<releaseName>-<key>` when it declares more than one (verified against the live cluster; `enabled: false` keys do not count). So `releaseName: qui` gives a single service `qui`, while gitea's two are `gitea-main` + `gitea-ssh` — do not assume a `-main` suffix.
- **Leaving a manifest in the app dir that should NOT apply** — the dir is a PLAIN build root, so autodetection applies every `*.yaml` that parses as a manifest. There is no opt-out: `# hand-applied:` means "do not apply", which a plain root cannot honour, and lint now REJECTS the marker in an app dir. A one-time or hand-run manifest (a data-copy Job, a migration) belongs OUTSIDE the app dir — put it in the infrastructure tree as its own kustomization root (where the marker still works) or run it and delete it. A `*.yaml` that is not a manifest is worse than useless here: Flux silently DROPS it, so it looks applied and is not.
- **Putting pod-security labels anywhere but the row's `extraNsLabels`** — the registry template renders the namespace, so labels set elsewhere (or nowhere) drift; only `extraNsLabels` lands on it.
- **Declaring a namespace yourself** — the registry template renders one per row, so a hand-written `apps/<app>/namespace.yaml` is a second declaration and lint rejects it.
- **`kubectl create namespace <app>` to satisfy the pre-push dry-run** — a new app's namespace is rendered by its own registry row, and `server-dry-run` exempts the matching `namespaces "<app>" not found` (#576). Creating it by hand writes to the cluster to judge the cluster, is invisible to git, and makes the removal runbook and `ns-audit` disagree with reality for as long as the PR is open.
- **Setting `edge:` by copy-paste** — a class the four do not contain is one finding, from check 1b, for every row (it also spells out what Terraform does with the value). `gated` promises the app has no login of its own (the edge gate is the gate) and owes `gateGroups:`, `sso` promises it IS a VoidAuth OIDC client (mirror `apps/outline`), and `native`/`machine` remove both gates and owe a reason. The wrong class is a gate in front of an app that logs in itself, or a browser app nobody can reach.
- **Copying the image tag from this skill** — pull it from upstream's release page. (No chart version to copy: `chartRef` + the one shared OCIRepository pin it fleet-wide.)
- **Hand-rolling scheduling under defaultPodOptions** — nodeSelector/affinity/tolerations are rejected by lint; scheduling is resource limits alone (a GPU app's `nvidia.com/gpu` limit IS the pin).
- **Guessing SOPS/env field names** — a wrong key renders empty with no error. Get exact names from upstream or leave `<FIXME: field name>` placeholders and flag them.
- **Adding `readOnlyRootFilesystem: true` without a tmpfs** — apps that write `/tmp` crash.
- **Leaving the startup probe at the template's 600 s when the app does real work before it binds** — the budget is `initialDelaySeconds + periodSeconds × failureThreshold` (10 × 60 in the template above), and liveness/readiness are held off until it passes, so it is the WHOLE allowance for a cache scan, a library import or a model load. When it runs out kubelet kills the container and the app re-enters the same startup, so a slow start loops instead of surfacing — and `restartCount` resets with the new pod under `Recreate`, so `KubePodCrashLooping` never sees it. Size it from a measurement (`kubectl logs` timestamps between "starting up" and "listening"), say why beside the number (qBittorrent: 5400 s; hath: #650 moved the work off the startup path instead), and if the startup work is not required to serve, look for a background-scan flag before raising anything.
- **Forgetting `reloader.stakater.com/auto: "true"`** — config/secret changes won't restart the pod.
- **Reaching for a Workload Profile** — the vocabulary is retired (#217), and a row naming `profile` now fails lint (check 1b). Scheduling is resource limits alone: `nvidia.com/gpu` on a GPU app is the pin, and `deps: gpu-operator` is how the row says it uses it. A `no-proxy`/`proxy` distinction is the router's and the CNI's business (ADR-0024/0025), never a manifest's.
