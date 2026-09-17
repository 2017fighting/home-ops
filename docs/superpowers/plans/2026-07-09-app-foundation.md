# App Foundation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Stand up the home-ops cluster's app foundation — per-node workload-profile scheduling (cp-2 as no-proxy), shared Valkey + shared cnpg/Postgres (consolidated, SOPS-encrypted), and authelia forward-auth SSO reusing the existing `authelia-forward-auth` Middleware — proven end-to-end before catalog-app migration.

**Architecture:** A terraform config patch per node sets `machine.nodeLabels` (cp-2 = `proxy=false`/`priority=low`, cp-0/1 = `proxy=true`/`priority=normal`); a one-shot `kubectl taint` keeps general workloads off cp-2. Two Flux Kustomizations (`infra-database` → `authelia`) added after `storage`. Valkey + cnpg run in a new `database` namespace; authelia in `authelia`. All credentials are SOPS-encrypted; authelia's forward-auth Middleware already lives in `traefik-config/middlewares.yaml`, so this plan only enables Traefik's `allowCrossNamespace` and reuses it.

**Tech Stack:** Talos v1.13.5 + Flux GitOps · bitnami/valkey chart · cloudnative-pg operator + Cluster CR (Postgres 17, vectorchord image) · bjw-s `app-template` v4.2.0 (authelia) · Traefik v3.7 Gateway API (ExtensionRef → Middleware) · Flux SOPS+age.

## Global Constraints

- Repo: `/home/zhao/clone/home-ops` (NOT the `homelab-ops` cwd). Shell cwd resets to `homelab-ops` after every command — always use `git -C /home/zhao/clone/home-ops` and absolute paths.
- Kubeconfig context: `home-ops`. Prefix cluster commands with `--context home-ops`.
- Cluster: Talos, 3 nodes `home-cp-0/1/2` = `192.168.9.10/11/12`; cp-2 is the no-proxy node (router MAC-filter DONE 2026-07-09). VMs 4 vCPU / 8 GiB each.
- `var.nodes` keys are `cp-0`, `cp-1`, `cp-2` (terraform/variables.tf).
- Existing infra already reconciled: `truenas-nfs-retain` StorageClass, `truenas-csi` VolumeSnapshotClass, SOPS+age (`sops-age` Secret in `flux-system`, `.sops.yaml` at repo root), Traefik Gateway `traefik` in `networking` (wildcard `wildcard-raenzo-com-tls`), the `authelia-forward-auth` + `authelia-basic` Middlewares in `infrastructure/traefik-config/middlewares.yaml` (ns `networking`, pointing at `authelia.authelia.svc:9091`).
- **No plaintext secrets in git.** SOPS-encrypt every Secret. SOPS needs the age private key locally — it is chezmoi-managed now (`dot_config/sops/age/encrypted_private_keys.txt.age` → `~/.config/sops/age/keys.txt`, mode 600), so a new machine gets it from `chezmoi init --apply`. RETIRED 2026-09-17: a plaintext copy used to live on TrueNAS at `~/.secrets/home-ops-sops-age.agekey` (ADR-0011); it has been deleted — do not go looking for it there.
- Every push triggers live Flux reconciliation — treat each push as a live mutation with a verify step after.
- Validate YAML parses before every commit: `python3 -c "import yaml,glob,sys; [list(yaml.safe_load_all(open(f))) for f in sys.argv[1:]]; print('yaml ok')" <files>`
- Commits are SSH-signed via the agent (already working). Commit message trailer: `$'via [HAPI](https://hapi.run)\n\nCo-Authored-By: HAPI <noreply@hapi.run>'`
- Spec: `docs/superpowers/specs/2026-07-09-app-foundation-design.md`.

---

## Task 1: Per-node workload-profile labels + cp-2 taint

**Files:**

- Modify: `terraform/main.tf` (add `node_label_patches` local; include in `config_patches`)
- Out-of-band (not committed): `kubectl taint` on home-cp-2

**Interfaces:**

- Consumes: `var.nodes` (terraform/variables.tf).
- Produces: nodes labeled `proxy`/`priority`; cp-2 tainted `proxy=false:NoSchedule`. Later app tasks use `nodeSelector: {proxy: "true"|"false"}` and (no-proxy apps) a toleration for `proxy=false:NoSchedule`.

- [ ] **Step 1: Add the per-node nodeLabels patch to terraform**

Edit `/home/zhao/clone/home-ops/terraform/main.tf`. Inside the existing `locals { … }` block (after the `cp_configs = { … }` map, before the closing `}`), add:

```hcl
  # Per-node workload-profile labels (CONTEXT.md). cp-2 is the no-proxy node
  # (router MAC-filters 192.168.9.12 for direct internet); cp-0/cp-1 are general
  # proxy nodes. Applied as a strategic-merge config patch — Talos reconciles
  # machine.nodeLabels on the live node (no reboot).
  node_label_patches = {
    for k, v in var.nodes : k => k == "cp-2" ? (
<<-EOT
machine:
  nodeLabels:
    proxy: "false"
    priority: "low"
EOT
    ) : (
<<-EOT
machine:
  nodeLabels:
    proxy: "true"
    priority: "normal"
EOT
    )
  }
```

Then in the `talos_machine_configuration_apply.controlplane` resource, change the `config_patches` line from:

```hcl
  config_patches              = [local.cp_configs[each.key]]
```

to:

```hcl
  config_patches              = [local.cp_configs[each.key], local.node_label_patches[each.key]]
```

- [ ] **Step 2: terraform plan (review, no apply yet)**

```bash
cd /home/zhao/clone/home-ops/terraform
terraform plan
```

Expected: plan shows 3 `talos_machine_configuration_apply.controlplane` resources updated (config_patches changed) — cp-0/1/2 each get the nodeLabels patch. No VM recreation. If plan errors on the heredoc indentation, fix HCL indentation (the `<<-EOT` dedent must leave `machine:` at column 0 inside the string).

- [ ] **Step 3: terraform apply (live mutation — Talos sets nodeLabels on running nodes)**

```bash
cd /home/zhao/clone/home-ops/terraform
terraform apply -auto-approve
```

Expected: apply completes; 3 config applies succeed. Nodes do NOT reboot (nodeLabels reconcile live).

- [ ] **Step 4: Verify labels applied**

```bash
kubectl --context home-ops get nodes --show-labels | grep -oE 'home-cp-[0-2][^ ]*proxy=[a-z]+,priority=[a-z]+'
```

Expected: cp-0/cp-1 show `proxy=true,priority=normal`; cp-2 shows `proxy=false,priority=low`.

- [ ] **Step 5: Apply the cp-2 taint (one-shot, not in git)**

```bash
kubectl --context home-ops taint nodes home-cp-2 proxy=false:NoSchedule --overwrite
```

Expected: `node/home-cp-2 tainted`. (Taints aren't managed by Talos machineconfig; this is the one imperative step. For rebuild-persistence, optionally add `machine.kubelet.extraArgs: {"--register-with-taints": "proxy=false:NoSchedule"}` to cp-2's patch later — not required for this plan.)

- [ ] **Step 6: Verify taint + that DaemonSets still run on cp-2**

```bash
kubectl --context home-ops get nodes -o custom-columns=NAME:.metadata.name,TAINTS:.spec.taints
kubectl --context home-ops -n kube-system get pods -o wide --no-headers | awk '{print $1, $8}' | grep home-cp-2 | head
```

Expected: cp-2 has `proxy=false:NoSchedule`; cp-0/cp-1 have `<none>`. Cilium + truenas-csi DaemonSet pods still run on cp-2 (DaemonSets tolerate taints by default).

- [ ] **Step 7: Commit**

```bash
git -C /home/zhao/clone/home-ops add terraform/main.tf
git -C /home/zhao/clone/home-ops commit -m "feat(terraform): per-node workload-profile labels (cp-2 no-proxy)" -m $'via [HAPI](https://hapi.run)\n\nCo-Authored-By: HAPI <noreply@hapi.run>'
git -C /home/zhao/clone/home-ops push origin main
```

---

## Task 2: database namespace + bitnami/cnpg sources + infra-database Kustomization

**Files:**

- Create: `infrastructure/sources/bitnami.yaml`
- Create: `infrastructure/sources/cnpg.yaml`
- Create: `infrastructure/database/namespace.yaml`
- Create: `infrastructure/database/kustomization.yaml`
- Modify: `clusters/home/main.yaml` (append `infra-database` Kustomization)

**Interfaces:**

- Consumes: `infra-sources` Kustomization (exists; no `kustomization.yaml` in `sources/` — Flux auto-applies all YAML there, so new source files are picked up automatically).
- Produces: `bitnami` + `cnpg` HelmRepositories; `database` namespace; `infra-database` Kustomization Ready (with SOPS decryption). Tasks 3–5 add resources under `infrastructure/database/`.

- [ ] **Step 1: Add the bitnami + cnpg HelmRepositories**

Create `/home/zhao/clone/home-ops/infrastructure/sources/bitnami.yaml`:

```yaml
apiVersion: source.toolkit.fluxcd.io/v1
kind: HelmRepository
metadata:
  name: bitnami
  namespace: flux-system
spec:
  interval: 5m
  url: https://charts.bitnami.com/bitnami
```

Create `/home/zhao/clone/home-ops/infrastructure/sources/cnpg.yaml`:

```yaml
apiVersion: source.toolkit.fluxcd.io/v1
kind: HelmRepository
metadata:
  name: cnpg
  namespace: flux-system
spec:
  interval: 5m
  url: https://cloudnative-pg.github.io/charts
```

- [ ] **Step 2: Write the database namespace + kustomization**

Create `/home/zhao/clone/home-ops/infrastructure/database/namespace.yaml`:

```yaml
apiVersion: v1
kind: Namespace
metadata:
  name: database
```

Create `/home/zhao/clone/home-ops/infrastructure/database/kustomization.yaml`:

```yaml
apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
resources:
  - namespace.yaml
  # redis/* and cnpg/* resources appended in Tasks 3–5
```

- [ ] **Step 3: Add the infra-database Flux Kustomization**

Append to `/home/zhao/clone/home-ops/clusters/home/main.yaml` (after the `storage` entry):

```yaml
---
apiVersion: kustomize.toolkit.fluxcd.io/v1
kind: Kustomization
metadata:
  name: infra-database
  namespace: flux-system
spec:
  path: ./infrastructure/database
  sourceRef:
    kind: GitRepository
    name: flux-system
  interval: 1h
  retryInterval: 10s
  timeout: 5m
  prune: true
  wait: true
  dependsOn:
    - name: storage
  decryption:
    provider: sops
    secretRef:
      name: sops-age
```

- [ ] **Step 4: Validate + commit + push + reconcile**

```bash
cd /home/zhao/clone/home-ops
python3 -c "import yaml,glob; [list(yaml.safe_load_all(open(f))) for f in glob.glob('infrastructure/sources/*.yaml')+glob.glob('infrastructure/database/*.yaml')+['clusters/home/main.yaml']]; print('yaml ok')"
git -C /home/zhao/clone/home-ops add infrastructure/sources infrastructure/database clusters/home/main.yaml
git -C /home/zhao/clone/home-ops commit -m "feat(database): add bitnami/cnpg sources + database namespace + infra-database Kustomization" -m $'via [HAPI](https://hapi.run)\n\nCo-Authored-By: HAPI <noreply@hapi.run>'
git -C /home/zhao/clone/home-ops push origin main
flux --context home-ops reconcile kustomization infra-sources --with-source
flux --context home-ops reconcile kustomization infra-database --with-source
```

- [ ] **Step 5: Verify**

```bash
kubectl --context home-ops -n flux-system get helmrepositories
kubectl --context home-ops get ns database
flux --context home-ops get kustomizations | grep -E 'infra-sources|infra-database'
```

Expected: `bitnami` + `cnpg` HelmRepositories Ready=True; `database` namespace exists; `infra-database` Kustomization Ready=True.

---

## Task 3: Shared redis (Valkey)

**Files:**

- Create: `infrastructure/database/redis/redis-secret.sops.yaml`
- Create: `infrastructure/database/redis/helmrelease.yaml`
- Modify: `infrastructure/database/kustomization.yaml` (add redis resources)

**Interfaces:**

- Consumes: `bitnami` HelmRepository (Task 2), `truenas-nfs-retain` StorageClass, `sops-age` (Task 2 Kustomization decryption).
- Produces: `redis.database.svc:6379` with auth. authelia (Task 6) connects with db index 1; later apps use 2/3.

- [ ] **Step 1: Pin the valkey chart version**

```bash
curl -s https://charts.bitnami.com/bitnami/index.yaml | grep -A2 '^  valkey:' | grep version | head -1
```

Record the version (e.g. `2.x.x`). Use it in Step 4 as `<VALKEY-CHART-VERSION>`.

- [ ] **Step 2: Generate the redis password [OPERATOR]**

```bash
openssl rand -hex 32   # record this value as <REDIS-PASSWORD>
```

- [ ] **Step 3: Write + SOPS-encrypt the redis Secret**

Create `/home/zhao/clone/home-ops/infrastructure/database/redis/redis-secret.sops.yaml` (substitute `<REDIS-PASSWORD>`):

```yaml
apiVersion: v1
kind: Secret
metadata:
  name: redis-secret
  namespace: database
type: Opaque
stringData:
  redis-password: "<REDIS-PASSWORD>"
```

Encrypt in place:

```bash
cd /home/zhao/clone/home-ops
sops --encrypt --in-place infrastructure/database/redis/redis-secret.sops.yaml
head -5 infrastructure/database/redis/redis-secret.sops.yaml
```

Expected: file has a `sops:` metadata block and `ENC[AES256_GCM,...]` values — no plaintext.

- [ ] **Step 4: Write the valkey HelmRelease**

Create `/home/zhao/clone/home-ops/infrastructure/database/redis/helmrelease.yaml` (substitute `<VALKEY-CHART-VERSION>`):

```yaml
apiVersion: helm.toolkit.fluxcd.io/v2
kind: HelmRelease
metadata:
  name: redis
  namespace: database
spec:
  interval: 30m
  targetNamespace: database
  chart:
    spec:
      chart: valkey
      version: "<VALKEY-CHART-VERSION>"
      sourceRef:
        kind: HelmRepository
        name: bitnami
        namespace: flux-system
  values:
    architecture: standalone
    auth:
      enabled: true
      existingSecret: redis-secret
      existingSecretPasswordKey: redis-password
    master:
      persistence:
        enabled: true
        storageClass: truenas-nfs-retain
        size: 8Gi
      resources:
        requests: { cpu: 100m, memory: 256Mi }
        limits: { memory: 512Mi }
```

- [ ] **Step 5: Register redis in the kustomization**

Edit `/home/zhao/clone/home-ops/infrastructure/database/kustomization.yaml` `resources:` to:

```yaml
resources:
  - namespace.yaml
  - redis/helmrelease.yaml
  - redis/redis-secret.sops.yaml
```

- [ ] **Step 6: Validate + commit + push + reconcile**

```bash
cd /home/zhao/clone/home-ops
python3 -c "import yaml,glob; [list(yaml.safe_load_all(open(f))) for f in glob.glob('infrastructure/database/**/*.yaml', recursive=True)]; print('yaml ok')"
git -C /home/zhao/clone/home-ops add infrastructure/database
git -C /home/zhao/clone/home-ops commit -m "feat(database): deploy shared Valkey redis with auth" -m $'via [HAPI](https://hapi.run)\n\nCo-Authored-By: HAPI <noreply@hapi.run>'
git -C /home/zhao/clone/home-ops push origin main
flux --context home-ops reconcile kustomization infra-database --with-source
```

- [ ] **Step 7: Verify redis running + authenticated**

```bash
kubectl --context home-ops -n database get pods -l app.kubernetes.io/name=valkey
kubectl --context home-ops -n database exec deploy/redis-master -- valkey-cli -a "$(kubectl --context home-ops -n database get secret redis-secret -o jsonpath='{.data.redis-password}' | base64 -d)" ping 2>/dev/null
```

Expected: valkey pod Running; `PONG`. (If the deploy name differs, find it: `kubectl -n database get deploy`.)

---

## Task 4: cnpg operator + Postgres Cluster

**Files:**

- Create: `infrastructure/database/cnpg/helmrelease.yaml`
- Create: `infrastructure/database/cnpg/cluster.yaml`
- Create: `infrastructure/database/cnpg/scheduled-backup.yaml`
- Modify: `infrastructure/database/kustomization.yaml` (add cnpg resources)

**Interfaces:**

- Consumes: `cnpg` HelmRepository (Task 2), `truenas-nfs-retain` + `truenas-csi` VolumeSnapshotClass, `sops-age`.
- Produces: `pg-cluster-rw.database.svc:5432` (Postgres 17, single instance, vectorchord image, scheduled snapshots). Task 5 adds per-app Database CRs + role passwords.

- [ ] **Step 1: Pin chart version + verify the vectorchord image**

```bash
curl -s https://cloudnative-pg.github.io/charts/index.yaml | grep -A2 '^  cloudnative-pg:' | grep version | head -1
docker pull 272567571/cnpg-postgres-vectorchord:17-minimal-bookworm-vc0.4.3 && echo "image pullable"
```

Record the chart version as `<CNPG-CHART-VERSION>`. If the image is NOT pullable (stale/removed), STOP and use immich's bundled postgres instead — note the deviation: the Cluster image becomes the standard `ghcr.io/cloudnative-pg/postgresql:17` and immich's migration spec will use its bundled pg (no vectorchord on the shared cluster).

- [ ] **Step 2: Write the cnpg operator HelmRelease**

Create `/home/zhao/clone/home-ops/infrastructure/database/cnpg/helmrelease.yaml` (substitute `<CNPG-CHART-VERSION>`):

```yaml
apiVersion: helm.toolkit.fluxcd.io/v2
kind: HelmRelease
metadata:
  name: cloudnative-pg
  namespace: database
spec:
  interval: 30m
  targetNamespace: database
  chart:
    spec:
      chart: cloudnative-pg
      version: "<CNPG-CHART-VERSION>"
      sourceRef:
        kind: HelmRepository
        name: cnpg
        namespace: flux-system
  install:
    crds: CreateReplace
  upgrade:
    crds: CreateReplace
```

- [ ] **Step 3: Write the Cluster CR**

Create `/home/zhao/clone/home-ops/infrastructure/database/cnpg/cluster.yaml`:

```yaml
apiVersion: postgresql.cnpg.io/v1
kind: Cluster
metadata:
  name: pg-cluster
  namespace: database
spec:
  instances: 1
  imageName: "272567571/cnpg-postgres-vectorchord:17-minimal-bookworm-vc0.4.3"
  postgresql:
    parameters:
      shared_preload_libraries: "vchord"
  storage:
    storageClass: truenas-nfs-retain
    size: 20Gi
  # WAL on the same NFS volume (matches old cluster). Contingency: if WAL/data
  # corruption appears, add a truenas-iscsi-retain StorageClass and repoint
  # storage + enable walStorage (node DaemonSet iscsi mounts already present).
  walStorage:
    enabled: false
  backup:
    volumeSnapshot:
      className: truenas-csi
      snapshotOwnerReference: cluster
      online: true
```

- [ ] **Step 4: Write the scheduled VolumeSnapshot backup**

Create `/home/zhao/clone/home-ops/infrastructure/database/cnpg/scheduled-backup.yaml`:

```yaml
apiVersion: postgresql.cnpg.io/v1
kind: ScheduledBackup
metadata:
  name: pg-cluster-daily
  namespace: database
spec:
  schedule: "17 3 * * *" # daily 03:17 (off the :00 mark)
  backupOwnerReference: self
  method: volumeSnapshot
  cluster:
    name: pg-cluster
```

- [ ] **Step 5: Register in the kustomization**

Edit `/home/zhao/clone/home-ops/infrastructure/database/kustomization.yaml` `resources:` to also include:

```yaml
- cnpg/helmrelease.yaml
- cnpg/cluster.yaml
- cnpg/scheduled-backup.yaml
```

- [ ] **Step 6: Validate + commit + push + reconcile**

```bash
cd /home/zhao/clone/home-ops
python3 -c "import yaml,glob; [list(yaml.safe_load_all(open(f))) for f in glob.glob('infrastructure/database/**/*.yaml', recursive=True)]; print('yaml ok')"
git -C /home/zhao/clone/home-ops add infrastructure/database
git -C /home/zhao/clone/home-ops commit -m "feat(database): deploy cnpg operator + pg-cluster (pg17, vectorchord, snapshots)" -m $'via [HAPI](https://hapi.run)\n\nCo-Authored-By: HAPI <noreply@hapi.run>'
git -C /home/zhao/clone/home-ops push origin main
flux --context home-ops reconcile kustomization infra-database --with-source
```

- [ ] **Step 7: Verify the Cluster reaches Ready**

```bash
kubectl --context home-ops -n database get pods -l cnpg.io/cluster=pg-cluster
kubectl --context home-ops -n database get cluster pg-cluster -o jsonpath='{.status.phase}{"\n"}'
kubectl --context home-ops -n database get svc pg-cluster-rw
```

Expected: one postgres pod Running; `status.phase` is `Cluster in healthy state` (or `Ready`); `pg-cluster-rw` ClusterIP exists. If the pod CrashLoops on `shared_preload_libraries=vchord`, the image lacks vchord — fall back to the immich-bundled-pg path (Step 1 note).

---

## Task 5: cnpg per-app Databases + SOPS role passwords

**Files:**

- Create: `infrastructure/database/cnpg/role-password-<app>.sops.yaml` for each of: `authelia`, `gitea`, `outline`, `immich`, `vaultwarden`
- Create: `infrastructure/database/cnpg/pg-<app>.yaml` for each of the same
- Modify: `infrastructure/database/kustomization.yaml` (add all role + Database files)

**Interfaces:**

- Consumes: `pg-cluster` (Task 4).
- Produces: one `Database` + role per app, password in SOPS. authelia (Task 6) uses the `authelia` role/db; later app-migration specs use gitea/outline/immich/vaultwarden.

- [ ] **Step 1: Generate a password per app [OPERATOR]**

```bash
for app in authelia gitea outline immich vaultwarden; do
  echo "$app: $(openssl rand -hex 32)"
done
```

Record each `<app>` → password.

- [ ] **Step 2: Write + SOPS-encrypt each role-password Secret**

For each app, create `/home/zhao/clone/home-ops/infrastructure/database/cnpg/role-password-<app>.sops.yaml` (substitute `<PASSWORD>`):

```yaml
apiVersion: v1
kind: Secret
metadata:
  name: <app>-role-password
  namespace: database
  labels:
    cnpg.io/reload: "true"
type: kubernetes.io/basic-auth
stringData:
  username: "<app>"
  password: "<PASSWORD>"
```

Then encrypt all in place:

```bash
cd /home/zhao/clone/home-ops
for f in infrastructure/database/cnpg/role-password-*.sops.yaml; do
  sops --encrypt --in-place "$f"
done
```

Expected: each file has `sops:` metadata + encrypted values.

- [ ] **Step 3: Write each Database CR**

For `authelia`, `gitea`, `outline`, `vaultwarden` — create `/home/zhao/clone/home-ops/infrastructure/database/cnpg/pg-<app>.yaml`:

```yaml
apiVersion: postgresql.cnpg.io/v1
kind: Database
metadata:
  name: pg-<app>
  namespace: database
spec:
  name: "<app>"
  owner: "<app>"
  cluster:
    name: pg-cluster
  databaseReclaimPolicy: delete
```

For `immich` (needs vector extensions) — create `/home/zhao/clone/home-ops/infrastructure/database/cnpg/pg-immich.yaml`:

```yaml
apiVersion: postgresql.cnpg.io/v1
kind: Database
metadata:
  name: pg-immich
  namespace: database
spec:
  name: "immich"
  owner: "immich"
  cluster:
    name: pg-cluster
  databaseReclaimPolicy: delete
  extensions:
    - vector
    - vchord
```

- [ ] **Step 4: Register all in the kustomization**

Edit `/home/zhao/clone/home-ops/infrastructure/database/kustomization.yaml` `resources:` to also include, for each app in `authelia gitea outline immich vaultwarden`:

```yaml
- cnpg/role-password-<app>.sops.yaml
- cnpg/pg-<app>.yaml
```

- [ ] **Step 5: Validate + commit + push + reconcile**

```bash
cd /home/zhao/clone/home-ops
python3 -c "import yaml,glob; [list(yaml.safe_load_all(open(f))) for f in glob.glob('infrastructure/database/**/*.yaml', recursive=True)]; print('yaml ok')"
git -C /home/zhao/clone/home-ops add infrastructure/database
git -C /home/zhao/clone/home-ops commit -m "feat(database): add per-app cnpg Databases + SOPS role passwords" -m $'via [HAPI](https://hapi.run)\n\nCo-Authored-By: HAPI <noreply@hapi.run>'
git -C /home/zhao/clone/home-ops push origin main
flux --context home-ops reconcile kustomization infra-database --with-source
```

- [ ] **Step 6: Verify each Database is ready + a role connects**

```bash
kubectl --context home-ops -n database get database
kubectl --context home-ops -n database exec deploy/pg-cluster-rw -- psql -U authelia -d authelia -c 'select 1;' 2>&1 | tail -2
```

Expected: 5 `Database` resources all `Ready: true`; the `psql` query returns `1`. (If `psql -U authelia` needs a password, the role is wired — apps pass the password from the SOPS secret at runtime.)

---

## Task 6: Traefik allowCrossNamespace + authelia SSO

**Files:**

- Modify: `infrastructure/traefik/values.yaml` (add `allowCrossNamespace: true`)
- Create: `apps/authelia/namespace.yaml`
- Create: `apps/authelia/configmap.yaml`
- Create: `apps/authelia/authelia-secret.sops.yaml`
- Create: `apps/authelia/helmrelease.yaml`
- Create: `apps/authelia/httproute.yaml`
- Modify: `clusters/home/main.yaml` (append `authelia` Kustomization)

**Interfaces:**

- Consumes: `redis.database.svc:6379` (Task 3), `pg-cluster-rw.database.svc:5432` + `authelia` role/db (Tasks 4–5), the existing `authelia-forward-auth` Middleware in `networking` (already present), bjw-s `app-template` OCIRepository (exists), `traefik-config` Kustomization (exists).
- Produces: authelia reachable at `https://authelia.example.com/` (forward-auth SSO). App HTTPRoutes (later specs) reference `Middleware/authelia-forward-auth` cross-namespace via `ExtensionRef`.

- [ ] **Step 1: Enable allowCrossNamespace on the Traefik Gateway provider**

Edit `/home/zhao/clone/home-ops/infrastructure/traefik/values.yaml`. Under `providers.kubernetesGateway`, add `allowCrossNamespace: true`:

```yaml
providers:
  kubernetesGateway:
    enabled: true
    experimentalChannel: false
    allowCrossNamespace: true # lets app HTTPRoutes (other namespaces) reference networking/authelia-forward-auth via ExtensionRef
```

- [ ] **Step 2: Reconcile traefik + verify**

```bash
cd /home/zhao/clone/home-ops
python3 -c "import yaml; list(yaml.safe_load_all(open('infrastructure/traefik/values.yaml'))); print('yaml ok')"
git -C /home/zhao/clone/home-ops add infrastructure/traefik/values.yaml
git -C /home/zhao/clone/home-ops commit -m "feat(traefik): allowCrossNamespace on Gateway provider for cross-ns Middleware" -m $'via [HAPI](https://hapi.run)\n\nCo-Authored-By: HAPI <noreply@hapi.run>'
git -C /home/zhao/clone/home-ops push origin main
flux --context home-ops reconcile kustomization traefik --with-source
kubectl --context home-ops -n networking rollout status ds/traefik
```

Expected: traefik DaemonSet rolls out; no errors in `kubectl -n networking logs ds/traefik`.

- [ ] **Step 3: Write the authelia namespace**

Create `/home/zhao/clone/home-ops/apps/authelia/namespace.yaml`:

```yaml
apiVersion: v1
kind: Namespace
metadata:
  name: authelia
  labels:
    kustomize.toolkit.fluxcd.io/prune: disabled
```

- [ ] **Step 4: Generate authelia secrets [OPERATOR]**

```bash
echo "JWT_SECRET=$(openssl rand -hex 32)"
echo "SESSION_SECRET=$(openssl rand -hex 32)"
echo "STORAGE_ENCRYPTION_KEY=$(openssl rand -hex 32)"
# STORAGE_POSTGRES_PASSWORD = the authelia role password from Task 5 (read it back):
kubectl --context home-ops -n database get secret authelia-role-password -o jsonpath='{.data.password}' | base64 -d; echo
# NOTIFIER_SMTP_PASSWORD = migrated from the old cluster (homelab-ops/apps/authelia/configmap.yaml, key notifier.smtp.password) — retrieve it.
```

Record each value.

- [ ] **Step 5: Write + SOPS-encrypt the authelia Secret**

Create `/home/zhao/clone/home-ops/apps/authelia/authelia-secret.sops.yaml` (substitute the six values — note `REDIS_PASSWORD` is the same value as `redis-password` from Task 3, so authelia can connect to the authenticated redis):

```yaml
apiVersion: v1
kind: Secret
metadata:
  name: authelia-secret
  namespace: authelia
type: Opaque
stringData:
  JWT_SECRET: "<JWT_SECRET>"
  SESSION_SECRET: "<SESSION_SECRET>"
  STORAGE_ENCRYPTION_KEY: "<STORAGE_ENCRYPTION_KEY>"
  STORAGE_POSTGRES_PASSWORD: "<authelia-role-password-from-Task-5>"
  NOTIFIER_SMTP_PASSWORD: "<smtp-password-from-old-cluster>"
  REDIS_PASSWORD: "<REDIS-PASSWORD-from-Task-3>"
```

Encrypt in place:

```bash
cd /home/zhao/clone/home-ops
sops --encrypt --in-place apps/authelia/authelia-secret.sops.yaml
head -5 apps/authelia/authelia-secret.sops.yaml
```

Expected: `sops:` metadata + encrypted values.

- [ ] **Step 6: Write the authelia ConfigMap (configuration.yml + users_database.yml)**

Create `/home/zhao/clone/home-ops/apps/authelia/configmap.yaml`:

```yaml
apiVersion: v1
kind: ConfigMap
metadata:
  name: authelia-config
  namespace: authelia
data:
  configuration.yml: |
    ---
    server:
      address: 'tcp4://0.0.0.0:9091'
    log:
      level: info
    telemetry:
      metrics:
        enabled: true
    identity_validation:
      reset_password:
        jwt_secret: '{{ env "JWT_SECRET" }}'
    authentication_backend:
      file:
        path: /config/users_database.yml
        password:
          algorithm: argon2
    session:
      secret: '{{ env "SESSION_SECRET" }}'
      redis:
        host: redis.database.svc
        port: 6379
        database_index: 1
        password: '{{ env "REDIS_PASSWORD" }}'
    storage:
      encryption_key: '{{ env "STORAGE_ENCRYPTION_KEY" }}'
      postgres:
        address: 'tcp://pg-cluster-rw.database.svc:5432'
        database: authelia
        username: authelia
        password: '{{ env "STORAGE_POSTGRES_PASSWORD" }}'
    notifier:
      smtp:
        address: 'submission://smtp.qiye.aliyun.com:465'
        username: '<SMTP-USERNAME-FROM-OLD-CLUSTER>'
        password: '{{ env "NOTIFIER_SMTP_PASSWORD" }}'
    access_control:
      default_policy: deny
      rules:
        # Adapt the full rule set from homelab-ops/apps/authelia/configmap.yaml
        # (access_control section) — two_factor for sensitive, bypass for LAN sidecars.
        - domain: '*.example.com'
          policy: one_factor
  users_database.yml: |
    ---
    users:
      zhao:
        displayname: zhao
        password: '<PASTE-ARGON2ID-HASH-FROM-homelab-ops/apps/authelia/users-database.yaml>'
        email: zhao@example.com
        groups:
          - admins
```

Notes:

- `<SMTP-USERNAME-FROM-OLD-CLUSTER>` and the argon2id hash: copy verbatim from `/home/zhao/clone/homelab-ops/apps/authelia/configmap.yaml` (notifier.smtp.username) and `users-database.yaml` (users.zhao.password). The hash is not a plaintext password; it stays in the ConfigMap (matches old pattern).
- The full `access_control` rules: copy from `homelab-ops/apps/authelia/configmap.yaml` (the `access_control:` block) and adapt domains.

- [ ] **Step 7: Write the authelia HelmRelease (app-template)**

Create `/home/zhao/clone/home-ops/apps/authelia/helmrelease.yaml`:

```yaml
apiVersion: helm.toolkit.fluxcd.io/v2
kind: HelmRelease
metadata:
  name: authelia
  namespace: authelia
spec:
  interval: 30m
  targetNamespace: authelia
  chart:
    spec:
      chart: app-template
      version: "4.2.0"
      sourceRef:
        kind: OCIRepository
        name: app-template
        namespace: flux-system
  values:
    defaultPodOptions:
      nodeSelector:
        proxy: "true"
        priority: "normal"
    controllers:
      authelia:
        containers:
          main:
            image:
              repository: authelia/authelia
              tag: v4.39.1
              pullPolicy: IfNotPresent
            envFrom:
              - secretRef:
                  name: authelia-secret
            probes:
              startup:
                enabled: true
                spec:
                  httpGet: { path: /api/health, port: 9091 }
                  failureThreshold: 30
                  periodSeconds: 10
              readiness:
                enabled: true
                spec:
                  httpGet: { path: /api/health, port: 9091 }
              liveness:
                enabled: false
            resources:
              requests: { cpu: 100m, memory: 256Mi }
              limits: { memory: 1Gi }
    service:
      main:
        ports:
          http:
            port: 9091
    persistence:
      config:
        type: configMap
        name: authelia-config
        globalMounts:
          - subPath: configuration.yml
            path: /config/configuration.yml
            readOnly: true
          - subPath: users_database.yml
            path: /config/users_database.yml
            readOnly: true
```

- [ ] **Step 8: Write the authelia HTTPRoute (Gateway API)**

Create `/home/zhao/clone/home-ops/apps/authelia/httproute.yaml`:

```yaml
apiVersion: gateway.networking.k8s.io/v1
kind: HTTPRoute
metadata:
  name: authelia
  namespace: authelia
spec:
  parentRefs:
    - name: traefik
      namespace: networking
      sectionName: websecure
  hostnames:
    - authelia.example.com
  rules:
    - matches:
        - path:
            type: PathPrefix
            value: /
      backendRefs:
        - name: authelia
          port: 9091
```

- [ ] **Step 9: Add the authelia Flux Kustomization**

Append to `/home/zhao/clone/home-ops/clusters/home/main.yaml` (after `infra-database`):

```yaml
---
apiVersion: kustomize.toolkit.fluxcd.io/v1
kind: Kustomization
metadata:
  name: authelia
  namespace: flux-system
spec:
  path: ./apps/authelia
  sourceRef:
    kind: GitRepository
    name: flux-system
  interval: 1h
  retryInterval: 10s
  timeout: 5m
  prune: true
  wait: true
  dependsOn:
    - name: infra-database
    - name: traefik-config
  decryption:
    provider: sops
    secretRef:
      name: sops-age
```

- [ ] **Step 10: Validate + commit + push + reconcile**

```bash
cd /home/zhao/clone/home-ops
python3 -c "import yaml,glob; [list(yaml.safe_load_all(open(f))) for f in glob.glob('apps/authelia/*.yaml')+['clusters/home/main.yaml']]; print('yaml ok')"
git -C /home/zhao/clone/home-ops add apps/authelia clusters/home/main.yaml
git -C /home/zhao/clone/home-ops commit -m "feat(authelia): deploy forward-auth SSO (app-template, Gateway API, SOPS secrets)" -m $'via [HAPI](https://hapi.run)\n\nCo-Authored-By: HAPI <noreply@hapi.run>'
git -C /home/zhao/clone/home-ops push origin main
flux --context home-ops reconcile kustomization authelia --with-source
```

- [ ] **Step 11: Verify authelia healthy + reachable**

```bash
kubectl --context home-ops -n authelia get pods
kubectl --context home-ops -n authelia get httproute
curl -sk https://authelia.example.com/api/health && echo
```

Expected: authelia pod Running; HTTPRoute attached; `/api/health` returns `{"status":"OK"}`. Login at `https://authelia.example.com` as `zhao` succeeds.

---

## Task 7: End-to-end SSO proof + memory

**Files:** none committed (imperative test) + a memory file.

- [ ] **Step 1: Deploy a test app behind authelia forward-auth**

```bash
cat <<'EOF' | kubectl --context home-ops apply -f -
apiVersion: v1
kind: Namespace
metadata: { name: sso-test }
---
apiVersion: helm.toolkit.fluxcd.io/v2
kind: HelmRelease
metadata: { name: whoami, namespace: sso-test }
spec:
  interval: 5m
  chart:
    spec:
      chart: app-template
      version: "4.2.0"
      sourceRef: { kind: OCIRepository, name: app-template, namespace: flux-system }
  values:
    service:
      main: { ports: { http: { port: 80 } } }
    controllers:
      main: { containers: { main: { image: { repository: traefik/whoami, tag: latest } } } }
---
apiVersion: gateway.networking.k8s.io/v1
kind: HTTPRoute
metadata: { name: whoami, namespace: sso-test }
spec:
  parentRefs: [{ name: traefik, namespace: networking, sectionName: websecure }]
  hostnames: [sso-test.example.com]
  rules:
    - matches: [{ path: { type: PathPrefix, value: / } }]
      filters:
        - type: ExtensionRef
          extensionRef:
            group: traefik.io
            kind: Middleware
            name: authelia-forward-auth
      backendRefs: [{ name: whoami, port: 80 }]
EOF
```

(This is a one-shot `kubectl apply` test — do NOT commit it to git; Flux would prune it.)

- [ ] **Step 2: Verify the forward-auth redirect**

```bash
curl -skI https://sso-test.example.com/ | head -5
```

Expected: `302 Found` redirecting to `https://authelia.example.com/…` (forward-auth fired). Then authenticate in a browser as `zhao` → the whoami page loads. This proves cross-namespace `ExtensionRef` → `authelia-forward-auth` works.

- [ ] **Step 3: Clean up the test resources**

```bash
kubectl --context home-ops delete ns sso-test
```

- [ ] **Step 4: Run the full success checklist**

1. `kubectl --context home-ops get nodes --show-labels` → cp-0/1 `proxy=true`, cp-2 `proxy=false`.
2. `kubectl --context home-ops get nodes -o custom-columns=NAME:.metadata.name,TAINTS:.spec.taints` → cp-2 tainted `proxy=false:NoSchedule`.
3. `kubectl --context home-ops -n database get pods` → valkey + cnpg operator + pg-cluster Running.
4. `kubectl --context home-ops -n database get database` → 5 Databases Ready.
5. `kubectl --context home-ops -n authelia get pods` → authelia Running; `curl https://authelia.example.com/api/health` OK.
6. Task 7 Step 2 passed (forward-auth redirect + authenticated passthrough).
7. `flux --context home-ops get kustomizations` → `infra-database` and `authelia` both Ready=True; no errors in `flux --context home-ops logs --kind=kustomization`.
8. No plaintext secrets in git: `grep -rnE 'password|secret' /home/zhao/clone/home-ops/infrastructure/database /home/zhao/clone/home-ops/apps/authelia --include='*.yaml' | grep -v '.sops.yaml' | grep -vi 'name:\|secretRef\|existingSecret\|secretName\|passwordKey\|password:'` → no secret values (only key names/refs).

- [ ] **Step 5: Update memory**

Write a `home-ops-app-foundation` memory file recording: cp-2 = no-proxy node (labels + taint, router MAC-filter done), shared Valkey (`redis.database.svc:6379`, auth, db plan authelia=1/outline=2/immich=3), shared cnpg (`pg-cluster-rw.database.svc:5432`, pg17, vectorchord image, NFS+iSCSI contingency, scheduled snapshots), authelia forward-auth SSO (reuses existing `networking/authelia-forward-auth` Middleware, Traefik `allowCrossNamespace` enabled, app HTTPRoutes reference it via ExtensionRef), `database` namespace, SOPS for all secrets. Add a one-line pointer to MEMORY.md. Note open follow-ups: vectorchord image currency, iSCSI contingency, qbt/hath resource limits + CiliumBandwidthPolicy when they migrate.

---

## Self-Review (completed during authoring)

**Spec coverage:** Scheduling (node labels + taint) → Task 1 ✓. redis (Valkey+auth, db-index plan) → Task 3 ✓. cnpg (operator, Cluster, vectorchord, NFS+iSCSI contingency, snapshots, single instance) → Task 4 ✓. Per-app Database CRs + SOPS role passwords → Task 5 ✓. authelia (pinned, forward-auth, file provider, redis+postgres+SMTP, SOPS, HTTPRoute, probes) → Task 6 ✓. Forward-auth reuse (no new Middleware) + allowCrossNamespace → Task 6 Steps 1–2 ✓. Flux chain (`infra-database`, `authelia`) → Tasks 2 & 6 ✓. SOPS everywhere → Tasks 3/5/6 ✓. E2E SSO proof → Task 7 ✓. All 6 spec verification criteria mapped to Task 7 Step 4.

**Placeholder scan:** Real fill-ins tied to a preceding step (`<VALKEY-CHART-VERSION>`, `<CNPG-CHART-VERSION>`, `<REDIS-PASSWORD>`, `<PASSWORD>`, `<JWT_SECRET>` etc., `<SMTP-USERNAME-FROM-OLD-CLUSTER>`, `<PASTE-ARGON2ID-HASH-…>`) are explicit, each produced by a preceding command or referenced to an exact old-repo path. No "TBD/TODO/handle edge cases." (The terraform `main.tf` header comment has a pre-existing TODO — not introduced by this plan.)

**Type/name consistency:** `redis.database.svc:6379`, `pg-cluster-rw.database.svc:5432`, Secret `redis-secret` (key `redis-password`), Secret `<app>-role-password` (basic-auth, keys `username`/`password`, label `cnpg.io/reload`), Secret `authelia-secret` (keys `JWT_SECRET`/`SESSION_SECRET`/`STORAGE_ENCRYPTION_KEY`/`STORAGE_POSTGRES_PASSWORD`/`NOTIFIER_SMTP_PASSWORD`/`REDIS_PASSWORD`), Middleware `authelia-forward-auth` (ns `networking`), Gateway `traefik` (ns `networking`, listener `websecure`), authelia service port 9091 (matches the existing Middleware's `authelia.authelia.svc:9091`). Kustomization names `infra-database`, `authelia` consistent across main.yaml + reconcile commands.

**Known implementation-time confirmations (not gaps):** valkey + cnpg chart versions (Task 3 Step 1, Task 4 Step 1); vectorchord image pullability (Task 4 Step 1, with documented fallback); exact authelia `access_control` rules + SMTP username + argon2id hash copied from the old repo (Task 6 Step 6, with exact source paths); the `authelia-secret` `REDIS_PASSWORD` carries the redis password so authelia connects to the authenticated shared redis (Task 6 Step 5).

**Deviations from spec (noted inline):** forward-auth Middleware lives in `traefik-config/middlewares.yaml` (already present), NOT created in `apps/authelia/` as the spec said — reused, with Traefik `allowCrossNamespace` enabled (Task 6 Steps 1–2). This matches the repo's existing Middleware placement and the existing comment in that file.
