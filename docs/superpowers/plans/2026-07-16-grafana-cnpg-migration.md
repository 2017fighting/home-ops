# Grafana CNPG Database Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Switch Grafana from PVC-backed SQLite to the shared CNPG PostgreSQL cluster (pg-cluster).

**Architecture:** Three layers: (1) CNPG Database CR + role in the database namespace, (2) SOPS-encrypted password secrets in both database and monitoring namespaces, (3) Grafana HelmRelease values updated to use PostgreSQL via env vars.

**Tech Stack:** CloudNative PG (CNPG), VictoriaMetrics k8s-stack (Grafana subchart), SOPS, Flux

## Global Constraints

- Follow existing CNPG patterns exactly: `Database` CR + `managed.roles` entry + `role-password-<app>.sops.yaml` (type: kubernetes.io/basic-auth, label cnpg.io/reload=true).
- Use `GF_DATABASE_*` env vars to configure Grafana — these override grafana.ini at runtime.
- Password must be randomly generated and stored identically in two SOPS secrets.
- No migration step — Grafana is newly created with no data.

---

### Task 1: Add Grafana role to CNPG cluster

**Files:**
- Modify: `infrastructure/database/cnpg-cluster/cluster.yaml` (add `grafana` role to `managed.roles`)

- [ ] **Add grafana role entry**

In `cluster.yaml`, add the following entry to the `spec.managed.roles` list (after the `openlist` entry):

```yaml
      - name: grafana
        login: true
        passwordSecret:
          name: grafana-role-password
```

- [ ] **Commit**

```bash
git add infrastructure/database/cnpg-cluster/cluster.yaml
git commit -m "feat(cnpg): add grafana role to pg-cluster managed roles"
```

---

### Task 2: Create CNPG Database CR and password secret for Grafana

**Files:**
- Create: `infrastructure/database/cnpg-cluster/pg-grafana.yaml`
- Create: `infrastructure/database/cnpg-cluster/role-password-grafana.sops.yaml`
- Modify: `infrastructure/database/cnpg-cluster/kustomization.yaml`

- [ ] **Create `pg-grafana.yaml`**

```yaml
apiVersion: postgresql.cnpg.io/v1
kind: Database
metadata:
  name: pg-grafana
  namespace: database
spec:
  name: "grafana"
  owner: "grafana"
  cluster:
    name: pg-cluster
  databaseReclaimPolicy: delete
```

- [ ] **Create `role-password-grafana.sops.yaml`**

Generate a random password and create the SOPS-encrypted secret. The plaintext format should match the existing role-password secrets:

```yaml
apiVersion: v1
kind: Secret
metadata:
  name: grafana-role-password
  namespace: database
  labels:
    cnpg.io/reload: "true"
type: kubernetes.io/basic-auth
stringData:
  username: grafana
  password: "<random-password>"
```

Generate password with:
```bash
openssl rand -base64 24 | tr -d /=+ | cut -c1-32
```

Then encrypt with SOPS — but since `.sops.yaml` files are already encrypted, we need to create the plaintext temp file, encrypt it, and write to the sops file:

```bash
# Generate password
PASSWORD=$(openssl rand -base64 24 | tr -d /=+ | cut -c1-32)
echo "Password: $PASSWORD"

# Create temp plaintext file
cat > /tmp/grafana-role-password.yaml <<EOF
apiVersion: v1
kind: Secret
metadata:
  name: grafana-role-password
  namespace: database
  labels:
    cnpg.io/reload: "true"
type: kubernetes.io/basic-auth
stringData:
  username: grafana
  password: $PASSWORD
EOF

# Encrypt with SOPS
sops --encrypt --age $(cat ~/.config/sops/age/keys.txt | grep -oP 'age1\w+') \
  /tmp/grafana-role-password.yaml > infrastructure/database/cnpg-cluster/role-password-grafana.sops.yaml
```

- [ ] **Update `kustomization.yaml`** in `infrastructure/database/cnpg-cluster/`

Add entries to the resources list (after `role-password-openlist.sops.yaml`):
```yaml
  - role-password-grafana.sops.yaml
  - pg-grafana.yaml
```

- [ ] **Commit**

```bash
git add infrastructure/database/cnpg-cluster/pg-grafana.yaml \
       infrastructure/database/cnpg-cluster/role-password-grafana.sops.yaml \
       infrastructure/database/cnpg-cluster/kustomization.yaml
git commit -m "feat(cnpg): add grafana database and role password"
```

---

### Task 3: Create Grafana database password secret in monitoring namespace

**Files:**
- Create: `infrastructure/monitoring/grafana-db-secret.sops.yaml`
- Modify: `infrastructure/monitoring/kustomization.yaml`

- [ ] **Create `grafana-db-secret.sops.yaml`**

Same password as Task 2. This is a SOPS-encrypted Secret in the `monitoring` namespace that Grafana's HelmRelease can reference:

```yaml
apiVersion: v1
kind: Secret
metadata:
  name: grafana-db-password
  namespace: monitoring
type: Opaque
stringData:
  password: "<same-password-as-task-2>"
```

Encrypt it the same way:
```bash
# Use same PASSWORD from Task 2
cat > /tmp/grafana-db-password.yaml <<EOF
apiVersion: v1
kind: Secret
metadata:
  name: grafana-db-password
  namespace: monitoring
type: Opaque
stringData:
  password: $PASSWORD
EOF

sops --encrypt --age $(cat ~/.config/sops/age/keys.txt | grep -oP 'age1\w+') \
  /tmp/grafana-db-password.yaml > infrastructure/monitoring/grafana-db-secret.sops.yaml
```

- [ ] **Update `kustomization.yaml`** in `infrastructure/monitoring/`

Add `grafana-db-secret.sops.yaml` to the resources list (after `grafana-admin-secret.sops.yaml`):
```yaml
  - grafana-db-secret.sops.yaml
```

- [ ] **Commit**

```bash
git add infrastructure/monitoring/grafana-db-secret.sops.yaml \
       infrastructure/monitoring/kustomization.yaml
git commit -m "feat(monitoring): add grafana database password secret"
```

---

### Task 4: Update Grafana HelmRelease to use PostgreSQL

**Files:**
- Modify: `infrastructure/monitoring/helmrelease.yaml`

- [ ] **Update Grafana values block**

Replace the current `grafana:` section in `helmrelease.yaml`. Current block (lines 102-116):
```yaml
    grafana:
      enabled: true
      admin:
        existingSecret: grafana-admin
      plugins:
        - victoriametrics-metrics-datasource
        - victoriametrics-logs-datasource
      persistence:
        enabled: true
        size: 5Gi
        storageClassName: truenas-iscsi-retain
      nodeSelector:
        proxy: "true"
        priority: "normal"
```

Replace with:
```yaml
    grafana:
      enabled: true
      admin:
        existingSecret: grafana-admin
      plugins:
        - victoriametrics-metrics-datasource
        - victoriametrics-logs-datasource
      persistence:
        enabled: false
      env:
        GF_DATABASE_TYPE: postgres
        GF_DATABASE_HOST: pg-cluster-rw.database.svc:5432
        GF_DATABASE_NAME: grafana
        GF_DATABASE_USER: grafana
        GF_DATABASE_SSL_MODE: disable
      envValueFrom:
        GF_DATABASE_PASSWORD:
          secretKeyRef:
            name: grafana-db-password
            key: password
      nodeSelector:
        proxy: "true"
        priority: "normal"
```

- [ ] **Commit**

```bash
git add infrastructure/monitoring/helmrelease.yaml
git commit -m "feat(monitoring): configure grafana to use cnpg postgresql"
```

---

### Task 5: Push to origin

- [ ] **Push the main branch**

```bash
git push origin main
```
