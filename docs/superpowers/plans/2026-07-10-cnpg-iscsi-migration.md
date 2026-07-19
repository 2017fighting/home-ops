# cnpg NFS→iSCSI Migration Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Spec:** [`docs/superpowers/specs/2026-07-10-cnpg-iscsi-migration-design.md`](../specs/2026-07-10-cnpg-iscsi-migration-design.md)

**Goal:** Move `pg-cluster` from NFS (mapAll + manual chown) to iSCSI raw-block so postgres owns its data natively via fsGroup — zero manual steps on future PVC recreates.

**Architecture:** Add the Talos `iscsi-tools` system extension to all 3 CP nodes (rolling `talosctl upgrade` to a pre-built Image Factory schematic image), add a `truenas-iscsi-retain` StorageClass, prove iSCSI + native fsGroup with a throwaway PVC, then delete + recreate `pg-cluster` on the new SC. The truenas-csi driver is already fully iSCSI-configured (`fsGroupPolicy: File`, host-`iscsiadm` wrapper, portal/IQN in its ConfigMap) — the extension is the only missing piece.

**Tech Stack:** Talos v1.13.5, Talos Image Factory, kubectl/kontext `home-ops`, Flux GitOps, cloudnative-pg 1.30, truenas-csi v1.1.1, terraform talos provider.

## Global Constraints

- **Talos/k8s versions:** `v1.13.5` / `v1.33.3` (do not change).
- **Image Factory schematic id:** `c9078f9419961640c712a8bf2bb9174933dfcf1da383fd8ea2b7dc21493f8bac` (already created; official extension `siderolabs/iscsi-tools`).
- **Installer image (live upgrade + fresh installs):** `factory.talos.dev/installer/c9078f9419961640c712a8bf2bb9174933dfcf1da383fd8ea2b7dc21493f8bac:v1.13.5`.
- **Nodes:** `home-cp-0` = 192.168.9.10, `home-cp-1` = 192.168.9.11, `home-cp-2` = 192.168.9.12. cnpg is pinned to `proxy=true` (cp-0/cp-1).
- **talosconfig:** built from terraform state `talos_machine_secrets.this.client_configuration` (`ca_certificate`/`client_certificate`/`client_key`); persisted to `~/.talos/config` in Task 1.
- **kube context:** `home-ops` (already in `~/.kube/config`).
- **postgres identity:** uid 26 / gid 999 (vectorchord image); fsGroup target = 999.
- **TrueNAS:** pool `nova`, iSCSI portal `truenas.example.com:3260`, IQN base `iqn.2000-01.io.truenas` (both already in the driver ConfigMap).
- **Rolling-upgrade safety:** one CP node at a time; gate each on node `Ready` + etcd member healthy before starting the next. **Never reboot cp-0 and cp-1 concurrently** (cnpg runs there).
- **Flux GitOps:** `prune: true` on every Kustomization — removing a manifest file deletes the live resource. Push to `main` reconciles within ~10m (`flux reconcile kustomization ...` to force).
- **Commits:** SSH-signed (Bitwarden agent; if signing fails, find `SSH_AUTH_SOCK` in `~/.zshrc`). `via [HAPI]` + Co-Authored-By trailer.
- **No real data loss allowed except the explicitly-approved drop of `pg-cluster`** (~45 MB bootstrap schemas; old `homelab-ops` cluster still serves prod).

---

### Task 1: Persist talosconfig + capture schematic id (prep)

The operator's machine has no talosconfig context (terraform never wrote one). Build it from state so every later `talosctl` works without flags, and record the schematic id for reproducibility.

**Files:**

- Create: `~/.talos/config` (overwrite the 25-byte stub; standard location)
- Modify: `terraform/outputs.tf` (add `talosconfig` + `talos_schematic_id` outputs)
- Read: `terraform/terraform.tfstate` (source of `client_configuration`)

**Interfaces:**

- Produces: a working `talosctl` context `home-ops` targeting all 3 nodes; the schematic id committed to IaC so Task 6 can reference it.

- [ ] **Step 1: Build the talosconfig from terraform state and write it to `~/.talos/config`**

```bash
cd /home/zhao/clone/home-ops/terraform
terraform show -json | python3 -c "
import sys, json, yaml, os
d = json.load(sys.stdin)
res = next(r for r in d['values']['root_module']['resources'] if r['address']=='talos_machine_secrets.this')
cc = res['values']['client_configuration']
cfg = {
  'apiVersion': 'v1alpha1', 'kind': 'TalosConfig', 'context': 'home-ops',
  'contexts': {'home-ops': {
    'endpoints': ['192.168.9.10','192.168.9.11','192.168.9.12'],
    'nodes': ['192.168.9.10'],
    'ca': cc['ca_certificate'], 'crt': cc['client_certificate'], 'key': cc['client_key'],
  }},
}
open(os.path.expanduser('~/.talos/config'),'w').close()
with open(os.path.expanduser('~/.talos/config'),'w') as f:
    yaml.safe_dump(cfg, f, default_flow_style=False, sort_keys=False)
os.chmod(os.path.expanduser('~/.talos/config'), 0o600)
print('talosconfig -> ~/.talos/config')
"
```

- [ ] **Step 2: Verify talosctl reaches all 3 nodes**

Run:

```bash
for n in 192.168.9.10 192.168.9.11 192.168.9.12; do
  echo "== $n =="
  talosctl --nodes $n version | head -2
  talosctl --nodes $n get extensions
done
```

Expected: each node reports `Tag: v1.13.5`; `get extensions` shows the header row only (zero extensions) — this is the pre-migration baseline.

- [ ] **Step 3: Add terraform outputs for reproducibility**

Append to `terraform/outputs.tf`:

```hcl
output "talosconfig" {
  description = "talosconfig (sensitive — write to ~/.talos/config for talosctl)"
  value       = talos_machine_secrets.this.client_configuration
  sensitive   = true
}

output "talos_schematic_id" {
  description = "Image Factory schematic id (Talos + iscsi-tools extension)"
  value       = "c9078f9419961640c712a8bf2bb9174933dfcf1da383fd8ea2b7dc21493f8bac"
}
```

- [ ] **Step 4: Commit**

```bash
cd /home/zhao/clone/home-ops
git add terraform/outputs.tf
git commit -m "feat(terraform): expose talosconfig + iscsi-tools schematic id outputs"
```

(`~/.talos/config` is outside the repo and not committed — it holds the cluster admin key.)

---

### Task 2: Rolling upgrade — install iscsi-tools on all 3 CP nodes

⚠️ **DESTRUCTIVE / LIVE:** each node reboots. Strictly one at a time; never two proxy nodes down together. cnpg will briefly reschedule off the upgrading node but stays on the other proxy node.

**Files:** none (cluster state only).

**Interfaces:**

- Consumes: the installer image from Global Constraints; the talosconfig from Task 1.
- Produces: every CP node has the `iscsi-tools` extension + `iscsid` service running — prerequisite for Task 4 and Task 5.

- [ ] **Step 1: Pre-check cp-2 image egress (the no-proxy / MAC-filtered node)**

```bash
talosctl --nodes 192.168.9.12 image ls | grep -Ei 'cilium|truenas-csi' | head
```

Expected: at least one line — cp-2 already pulls images today, confirming egress works (the MAC-filter is inbound-only).

- [ ] **Step 2: Upgrade cp-0 and gate**

```bash
IMAGE=factory.talos.dev/installer/c9078f9419961640c712a8bf2bb9174933dfcf1da383fd8ea2b7dc21493f8bac:v1.13.5
talosctl --nodes 192.168.9.10 upgrade --image $IMAGE --wait --preserve
```

Then gate (all must pass before cp-1):

```bash
talosctl --nodes 192.168.9.10 get extensions
talosctl --nodes 192.168.9.10 services | grep iscsid
kubectl --context home-ops get node home-cp-0 -o jsonpath='{.status.conditions[?(@.type=="Ready")].status}{"\n"}'
kubectl --context home-ops -n kube-system get pods -l component=etcd -o wide | grep cp-0
```

Expected: an `iscsi-tools` extension row; `iscsid ... running`; node `Ready=True`; an etcd pod for cp-0.

- [ ] **Step 3: Upgrade cp-1 and gate** (same as Step 2 with `192.168.9.11` / `home-cp-1`). Confirm cp-0 is still `Ready` afterwards.

- [ ] **Step 4: Upgrade cp-2 and gate** (same with `192.168.9.12` / `home-cp-2`).

- [ ] **Step 5: Final verification — all three nodes have the extension**

```bash
for n in 192.168.9.10 192.168.9.11 192.168.9.12; do
  echo "== $n =="; talosctl --nodes $n get extensions
done
kubectl --context home-ops get nodes
```

Expected: each node lists `iscsi-tools`; all 3 nodes `Ready`.

**Rollback (if a node fails to come back):** re-upgrade the stuck node to stock `ghcr.io/siderolabs/installer:v1.13.5` (drops the extension) or re-apply its config via terraform. etcd quorum (2/3) is preserved because only one node is down at a time.

---

### Task 3: Add `truenas-iscsi-retain` StorageClass

**Files:**

- Create: `infrastructure/database/cnpg-cluster/storageclass-iscsi.yaml`
- Modify: `infrastructure/database/cnpg-cluster/kustomization.yaml` (add to `resources`)

**Interfaces:**

- Produces: live StorageClass `truenas-iscsi-retain`, consumed by the proof PVC (Task 4) and `pg-cluster` (Task 5).

- [ ] **Step 1: Create the StorageClass file**

`infrastructure/database/cnpg-cluster/storageclass-iscsi.yaml`:

```yaml
# iSCSI StorageClass for cnpg: raw-block ZVOLs on TrueNAS. With the CSIDriver's
# fsGroupPolicy: File (already set in infrastructure/storage/truenas-csi-driver.yaml),
# kubelet applies fsGroup(999) natively — postgres owns its data with NO mapAll
# and NO manual chown. The iSCSI portal + IQN base come from the driver ConfigMap.
#
# Requires the Talos iscsi-tools system extension on every node that mounts these
# volumes (installed in Task 2 via the Image Factory schematic image).
apiVersion: storage.k8s.io/v1
kind: StorageClass
metadata:
  name: truenas-iscsi-retain
provisioner: csi.truenas.io
reclaimPolicy: Retain
allowVolumeExpansion: true
volumeBindingMode: Immediate
parameters:
  protocol: iscsi
  pool: nova
  compression: LZ4
  volblocksize: "16K"
  iscsi.blocksize: "4096"
```

- [ ] **Step 2: Wire it into the kustomization**

In `infrastructure/database/cnpg-cluster/kustomization.yaml`, add `- storageclass-iscsi.yaml` as the first resource:

```yaml
resources:
  - storageclass-iscsi.yaml
  - storageclass-pg.yaml
  - cluster.yaml
  - scheduled-backup.yaml
  # ... (per-app role-password + pg-<app> entries unchanged)
```

- [ ] **Step 3: Validate YAML parses**

```bash
cd /home/zhao/clone/home-ops
python3 -c "import yaml,glob; [list(yaml.safe_load_all(open(f))) for f in glob.glob('infrastructure/database/cnpg-cluster/*.yaml')]; print('yaml ok')"
```

Expected: `yaml ok`.

- [ ] **Step 4: Commit, push, reconcile**

```bash
git add infrastructure/database/cnpg-cluster/storageclass-iscsi.yaml infrastructure/database/cnpg-cluster/kustomization.yaml
git commit -m "feat(database): add truenas-iscsi-retain StorageClass for native fsGroup"
git push origin main
KZ=$(flux --context home-ops get kustomizations -A | awk '/database/{print $2; exit}')
flux --context home-ops reconcile kustomization $KZ --with-source
```

- [ ] **Step 5: Verify the SC is live**

```bash
kubectl --context home-ops get sc truenas-iscsi-retain
```

Expected: a row, `provisioner: csi.truenas.io`, `RECLAIMPOLICY Retain`.

---

### Task 4: Prove iSCSI + native fsGroup with a throwaway PVC

De-risks the cnpg recreate in isolation. No commit (ephemeral proof resources).

**Files:** none (ephemeral manifests applied directly, then deleted).

**Interfaces:**

- Consumes: `truenas-iscsi-retain` (Task 3), iscsi-tools on nodes (Task 2).
- Produces: confidence that a fsGroup-999 pod on iSCSI owns its mount natively.

- [ ] **Step 1: Apply a proof PVC + pod (fsGroup 999, runAsUser 26)**

```bash
cat <<'EOF' | kubectl --context home-ops apply -f -
apiVersion: v1
kind: PersistentVolumeClaim
metadata: { name: iscsi-proof, namespace: default }
spec:
  accessModes: [ReadWriteOnce]
  storageClassName: truenas-iscsi-retain
  resources: { requests: { storage: 1Gi } }
---
apiVersion: v1
kind: Pod
metadata: { name: iscsi-proof, namespace: default }
spec:
  nodeSelector: { proxy: "true" }
  securityContext:
    runAsUser: 26
    runAsGroup: 999
    fsGroup: 999
  containers:
    - name: c
      image: busybox
      command: ["/bin/sh", "-c", "echo proof > /data/test && ls -la /data && cat /data/test && sleep 300"]
      volumeMounts: [{ name: v, mountPath: /data }]
  volumes:
    - name: v
      persistentVolumeClaim: { claimName: iscsi-proof }
EOF
```

- [ ] **Step 2: Verify bind, ownership, write/read**

```bash
kubectl --context home-ops -n default wait --for=condition=Bound pvc/iscsi-proof --timeout=120s
kubectl --context home-ops -n default wait --for=condition=Ready pod/iscsi-proof --timeout=180s
kubectl --context home-ops -n default logs iscsi-proof
kubectl --context home-ops -n default exec iscsi-proof -- sh -c 'mount | grep /data || df /data'
```

Expected: PVC `Bound`; pod `Ready`; logs show `/data/test` owned `26:999` and `proof` read back; mount is a `/dev`-backed block device, **not** `truenas.example.com:/...` NFS.

- [ ] **Step 3: Delete the proof resources**

```bash
kubectl --context home-ops -n default delete pod iscsi-proof
kubectl --context home-ops -n default delete pvc iscsi-proof
```

Expected: both deleted. (The ZVOL lingers on TrueNAS under `Retain` — note its dataset name for later manual cleanup.)

---

### Task 5: Repoint + recreate `pg-cluster` on iSCSI

⚠️ **DESTRUCTIVE / APPROVAL GATE — DATA DROP:** deletes `pg-cluster` and its PVC (`pg-cluster-1`), discarding ~45 MB of empty bootstrap schemas. Approved by operator (drop+recreate). The old NFS dataset persists on TrueNAS under `Retain`.

**Files:**

- Modify: `infrastructure/database/cnpg-cluster/cluster.yaml` (`spec.storage.storageClass` + the contingency comment)

**Interfaces:**

- Consumes: `truenas-iscsi-retain` (Task 3), iscsi-tools (Task 2), proven fsGroup (Task 4).
- Produces: a healthy `pg-cluster` on iSCSI with native ownership; the 5 app DBs + roles reconciled.

- [ ] **Step 1: Repoint the storageClass and retire the stale contingency comment**

In `infrastructure/database/cnpg-cluster/cluster.yaml`, the storage + WAL-comment block becomes:

```yaml
storage:
  storageClass: truenas-iscsi-retain
  size: 20Gi
# WAL lives on the same iSCSI volume as the data. iSCSI raw-block + the
# CSIDriver fsGroupPolicy: File means kubelet applies gid 999 natively —
# postgres owns /var/lib/postgresql/data with NO mapAll and NO manual chown
# (the truenas-nfs-pg-retain workaround + its chown step are retired).
```

Leave `postgresGID: 999` in place (still the image's actual gid; accurate).

- [ ] **Step 2: Commit + push (cnpg ignores storageClass on an existing Cluster — safe before the delete)**

```bash
cd /home/zhao/clone/home-ops
python3 -c "import yaml; list(yaml.safe_load_all(open('infrastructure/database/cnpg-cluster/cluster.yaml'))); print('yaml ok')"
git add infrastructure/database/cnpg-cluster/cluster.yaml
git commit -m "feat(database): repoint pg-cluster to truenas-iscsi-retain (native fsGroup)"
git push origin main
```

- [ ] **Step 3: ⚠️ APPROVAL GATE — delete the live cluster + PVC**

**Confirm with the operator before running.** Then:

```bash
kubectl --context home-ops -n database delete cluster pg-cluster
kubectl --context home-ops -n database delete pvc pg-cluster-1
```

Expected: both deleted. (cnpg does not auto-delete the PVC, hence the explicit delete.)

- [ ] **Step 4: Reconcile + watch the fresh bootstrap**

```bash
KZ=$(flux --context home-ops get kustomizations -A | awk '/database/{print $2; exit}')
flux --context home-ops reconcile kustomization $KZ --with-source
kubectl --context home-ops -n database wait --for=condition=Ready cluster/pg-cluster --timeout=600s
kubectl --context home-ops -n database get cluster pg-cluster
```

Expected: `pg-cluster` `READY 1`, `STATUS Cluster in healthy state`; primary `pg-cluster-1` running.

- [ ] **Step 5: Verify native ownership (NO chown anywhere) + iSCSI backing**

```bash
kubectl --context home-ops -n database exec pg-cluster-1 -- ls -la /var/lib/postgresql/data
kubectl --context home-ops -n database exec pg-cluster-1 -- sh -c 'mount | grep -v tmpfs | grep -v overlay | head'
kubectl --context home-ops -n database get pvc pg-cluster-1 -o jsonpath='{.spec.storageClassName}{"\n"}'
```

Expected: data dir owned `26:999` (postgres); mount is an iSCSI block device (not `truenas.example.com:/...`); PVC `storageClassName: truenas-iscsi-retain`.

- [ ] **Step 6: Verify the 5 app DBs + roles reconciled**

```bash
kubectl --context home-ops -n database exec pg-cluster-1 -- psql -U postgres -tc "SELECT datname FROM pg_database WHERE datistemplate=false;"
kubectl --context home-ops -n authelia logs -l app.kubernetes.io/name=authelia --tail=50 | grep -iE 'error|fatal|database' || echo 'no db errors'
```

Expected: `postgres`, `app`, `authelia`, `gitea`, `immich`, `outline`, `vaultwarden`; no authelia DB errors.

---

### Task 6: Cleanup + IaC consistency

Retire the NFS workaround files and make terraform rebuildable with the extension.

**Files:**

- Delete: `infrastructure/database/cnpg-cluster/storageclass-pg.yaml`
- Modify: `infrastructure/database/cnpg-cluster/kustomization.yaml` (remove `- storageclass-pg.yaml`)
- Modify: `terraform/control-plane.yaml.tpl` (install image → factory schematic image)

**Interfaces:**

- Produces: repo with no dead NFS-pg SC; terraform that rebuilds nodes with iscsi-tools baked in.

- [ ] **Step 1: Remove the dead NFS pg SC + drop it from the kustomization**

```bash
cd /home/zhao/clone/home-ops
git rm infrastructure/database/cnpg-cluster/storageclass-pg.yaml
```

Edit `infrastructure/database/cnpg-cluster/kustomization.yaml` — remove the `- storageclass-pg.yaml` line so `resources:` starts with `- storageclass-iscsi.yaml`.

- [ ] **Step 2: Make terraform rebuild with the extension**

Edit `terraform/control-plane.yaml.tpl` line 4:

```yaml
install:
  disk: ${install_disk}
  image: factory.talos.dev/installer/c9078f9419961640c712a8bf2bb9174933dfcf1da383fd8ea2b7dc21493f8bac:${talos_version}
```

(Replaces `ghcr.io/siderolabs/installer:${talos_version}`.) The schematic id is already exposed as the `talos_schematic_id` output from Task 1; a literal here keeps the bootstrap self-documenting.

- [ ] **Step 3: Verify terraform sees no destructive node changes**

```bash
cd /home/zhao/clone/home-ops/terraform
terraform init -input=false
terraform plan
```

Expected: the rendered config's install.image now matches what live nodes already run (post-Task-2). Plan shows **no `talos_machine_configuration_apply` change that would reboot nodes** — at most an idempotent no-op. If plan shows unexpected node replacement, **stop and review** — do not apply a parallel reboot.

- [ ] **Step 4: Commit + push**

```bash
cd /home/zhao/clone/home-ops
python3 -c "import yaml,glob;[list(yaml.safe_load_all(open(f))) for f in glob.glob('infrastructure/**/*.yaml',recursive=True)];print('yaml ok')"
git add -A infrastructure/database/cnpg-cluster/kustomization.yaml terraform/control-plane.yaml.tpl
git commit -m "chore(database): retire truenas-nfs-pg-retain; terraform rebuilds nodes with iscsi-tools"
git push origin main
```

- [ ] **Step 5: Update memory + ledger**

Append to `~/.claude/projects/-home-zhao-clone-homelab-ops/memory/home-ops-app-foundation.md`: iSCSI migration DONE — `pg-cluster` on `truenas-iscsi-retain`, native fsGroup, no chown; `truenas-nfs-pg-retain` retired; nodes carry `iscsi-tools` via Image Factory schematic `c9078…8bac`. Mark the SDD ledger Task 6 complete.

---

## Verification (whole-migration gate)

After Task 6:

- [ ] `talosctl --nodes <each> get extensions` → all list `iscsi-tools`.
- [ ] `kubectl -n database get cluster pg-cluster` → healthy, 1 instance.
- [ ] `kubectl -n database exec pg-cluster-1 -- ls -la /var/lib/postgresql/data` → `26:999` ownership (native).
- [ ] `kubectl -n database get pvc pg-cluster-1` → `truenas-iscsi-retain`, Bound.
- [ ] `kubectl get sc` → `truenas-iscsi-retain` present, `truenas-nfs-pg-retain` absent.
- [ ] No manual `chown` was performed at any point in Tasks 3–6.
- [ ] `terraform plan` clean of node reboots.

## Risks & rollback

- **Node upgrade fails to return:** re-upgrade the stuck node to stock `ghcr.io/siderolabs/installer:v1.13.5` or re-apply via terraform. Quorum preserved (one node at a time).
- **iSCSI PVC won't bind (proof, Task 4):** check `talosctl get extensions` + `iscsid` on the scheduled node; check `kubectl -n truenas-csi logs deploy/truenas-csi-controller`. Do not proceed to Task 5 until proof binds.
- **`pg-cluster` bootstrap fails on iSCSI:** the old NFS dataset still exists under `Retain`; re-add the `truenas-nfs-pg-retain` SC file + revert `cluster.yaml` to restore service while debugging.
