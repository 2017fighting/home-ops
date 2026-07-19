# Storage Foundation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Stand up the Talos cluster's storage foundation — official `truenas-csi` per-app ZFS datasets, a static NFS PV for the `nova/data/media` hardlink substrate, Flux SOPS+age for secrets, and the snapshot-controller prereq — proven end-to-end before app migration.

**Architecture:** Two Flux Kustomizations (`snapshot-controller` → `storage`) added before the app chain. `truenas-csi` provisions one ZFS dataset per PVC under `nova/k8s/<pvc>` over NFS. A static PV pins the media dataset. The TrueNAS API key is a SOPS-encrypted Secret decrypted by Flux via an age key held in the `sops-age` Secret.

**Tech Stack:** Talos Linux + Flux GitOps · official iX `truenas-csi` (`csi.truenas.io`, image `quay.io/truenas_solutions/truenas-csi:v0.1.0`) · kubernetes-csi external-snapshotter (release-8.2) · Flux SOPS+age · TrueNAS SCALE 25.10.4 (pool `nova`).

## Global Constraints

- Repo: `/home/zhao/clone/home-ops` (NOT the `homelab-ops` cwd). Shell cwd resets to `homelab-ops` after every command — always use `git -C /home/zhao/clone/home-ops` and absolute paths.
- Kubeconfig context: `home-ops` (current). Prefix cluster commands with `--context home-ops` or run `kubectl config use-context home-ops` first.
- Cluster: Talos, 3 nodes `192.168.9.10/11/12`, LAN `192.168.9.0/23`, kubelet path `/var/lib/kubelet` (standard).
- TrueNAS: `truenas.example.com`, SCALE **25.10.4**, WebSocket API `wss://truenas.example.com/api/current` (self-signed → `truenasInsecure: true`), ZFS pool `nova`.
- Dataset layout: per-app datasets under `nova/k8s/<pvc>`; media stays at `nova/data/media`.
- **No plaintext secrets in git.** The only manually-applied secret is `sops-age` (age private key); everything else is SOPS-encrypted.
- Every push triggers live Flux reconciliation on the cluster — treat each push as a live mutation with a verify step after.
- Validate YAML parses before every commit: `python3 -c "import yaml,glob,sys; [list(yaml.safe_load_all(open(f))) for f in sys.argv[1:]]; print('yaml ok')" <files>`
- Commits are SSH-signed via the agent (already working). Commit message trailer: `$'via [HAPI](https://hapi.run)\n\nCo-Authored-By: HAPI <noreply@hapi.run>'`
- Spec: `docs/superpowers/specs/2026-07-09-storage-foundation-design.md`. ADR: `docs/adr/0001-hybrid-storage-model.md`.

---

## Task 1: Bootstrap Flux SOPS+age

**Files:**

- Create: `.sops.yaml` (repo root)
- Apply (out-of-band, not committed): Secret `sops-age` in namespace `flux-system`

**Interfaces:**

- Consumes: nothing.
- Produces: `sops-age` Secret in cluster (key `age.agekey`); `.sops.yaml` with the age public key. Later tasks encrypt with `sops --encrypt --age <pubkey>` and the `storage` Kustomization decrypts with `decryption.secretRef.name: sops-age`.

- [ ] **Step 1: Install age + sops [OPERATOR, may need sudo]**

Run: `sudo pacman -S --noconfirm age sops` Verify: `command -v age age-keygen sops` → all three print paths.

- [ ] **Step 2: Generate the age keypair**

Run:

```bash
cd /home/zhao/clone/home-ops
age-keygen -o /tmp/age.agekey
```

Expected output: `Public key: age1…` (note this public key for Step 4).

- [ ] **Step 3: Store the private key safely, then create the Flux decryption Secret [OPERATOR]**

The `/tmp/age.agekey` file contains the private key. **Save it in 1Password first**, then apply to the cluster and remove the local file:

```bash
PUB=$(grep -o 'age1[a-z0-9]*' /tmp/age.agekey | head -1)   # captured for Step 4
kubectl --context home-ops -n flux-system create secret generic sops-age \
  --from-file=age.agekey=/tmp/age.agekey
kubectl --context home-ops -n flux-system get secret sops-age
shred -u /tmp/age.agekey
```

Expected: secret `sops-age` created with data key `age.agekey`.

- [ ] **Step 4: Write `.sops.yaml` with the public key**

Create `/home/zhao/clone/home-ops/.sops.yaml` (substitute `$PUB` from Step 3):

```yaml
creation_rules:
  - path_regex: ^.*\.sops\.ya?ml$
    age: <PASTE-PUBLIC-KEY-HERE>
```

- [ ] **Step 5: Validate + commit**

```bash
python3 -c "import yaml; list(yaml.safe_load_all(open('/home/zhao/clone/home-ops/.sops.yaml'))); print('yaml ok')"
git -C /home/zhao/clone/home-ops add .sops.yaml
git -C /home/zhao/clone/home-ops commit -m "feat(sops): add age encryption config for Flux SOPS" -m $'via [HAPI](https://hapi.run)\n\nCo-Authored-By: HAPI <noreply@hapi.run>'
```

(No push yet — nothing for Flux to reconcile here. The secret is already applied directly.)

---

## Task 2: snapshot-controller (VolumeSnapshot CRDs + controller)

**Files:**

- Create: `infrastructure/snapshot-controller/kustomization.yaml`
- Create: `infrastructure/snapshot-controller/00-crds.yaml`, `10-rbac.yaml`, `20-controller.yaml` (vendored upstream)
- Modify: `clusters/home/main.yaml` (append Kustomization entry)

**Interfaces:**

- Consumes: `infra-sources` Kustomization (exists).
- Produces: `snapshot-controller` Kustomization healthy; VolumeSnapshot CRDs registered. Task 3's VolumeSnapshotClass depends on these CRDs existing.

- [ ] **Step 1: Vendor the upstream manifests (pinned to release-8.2)**

```bash
mkdir -p /home/zhao/clone/home-ops/infrastructure/snapshot-controller
cd /home/zhao/clone/home-ops/infrastructure/snapshot-controller
base=https://raw.githubusercontent.com/kubernetes-csi/external-snapshotter/release-8.2
curl -fsSL "$base/client/config/crd/snapshot.storage.k8s.io_volumesnapshotclasses.yaml" -o 00-crds.yaml
curl -fsSL "$base/client/config/crd/snapshot.storage.k8s.io_volumesnapshotcontents.yaml" >> 00-crds.yaml
curl -fsSL "$base/client/config/crd/snapshot.storage.k8s.io_volumesnapshots.yaml" >> 00-crds.yaml
curl -fsSL "$base/deploy/kubernetes/snapshot-controller/rbac-snapshot-controller.yaml" -o 10-rbac.yaml
curl -fsSL "$base/deploy/kubernetes/snapshot-controller/setup-snapshot-controller.yaml" -o 20-controller.yaml
```

Record the pinned upstream version in a header comment at the top of each file, e.g. `# vendored from external-snapshotter release-8.2`.

- [ ] **Step 2: Write the kustomization**

Create `infrastructure/snapshot-controller/kustomization.yaml`:

```yaml
apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
resources:
  - 00-crds.yaml
  - 10-rbac.yaml
  - 20-controller.yaml
```

- [ ] **Step 3: Add the Flux Kustomization to `main.yaml`**

Append to `/home/zhao/clone/home-ops/clusters/home/main.yaml` (after the `traefik-config` entry):

```yaml
---
apiVersion: kustomize.toolkit.fluxcd.io/v1
kind: Kustomization
metadata:
  name: snapshot-controller
  namespace: flux-system
spec:
  path: ./infrastructure/snapshot-controller
  sourceRef:
    kind: GitRepository
    name: flux-system
  interval: 1h
  retryInterval: 10s
  timeout: 5m
  prune: true
  dependsOn:
    - name: infra-sources
```

- [ ] **Step 4: Validate YAML parses**

```bash
cd /home/zhao/clone/home-ops
python3 -c "import yaml,glob; [list(yaml.safe_load_all(open(f))) for f in glob.glob('infrastructure/snapshot-controller/*.yaml')+['clusters/home/main.yaml']]; print('yaml ok')"
```

- [ ] **Step 5: Commit + push (live mutation) + force reconcile**

```bash
git -C /home/zhao/clone/home-ops add infrastructure/snapshot-controller clusters/home/main.yaml
git -C /home/zhao/clone/home-ops commit -m "feat(snapshot): add VolumeSnapshot CRDs + snapshot-controller" -m $'via [HAPI](https://hapi.run)\n\nCo-Authored-By: HAPI <noreply@hapi.run>'
git -C /home/zhao/clone/home-ops push origin main
flux --context home-ops reconcile kustomization snapshot-controller --with-source
```

- [ ] **Step 6: Verify**

```bash
kubectl --context home-ops -n kube-system get pods -l app.kubernetes.io/name=snapshot-controller
kubectl --context home-ops get crd | grep snapshot.storage.k8s.io
flux --context home-ops get kustomizations | grep -E 'snapshot-controller|storage'
```

Expected: snapshot-controller pod Running; 3 `*.snapshot.storage.k8s.io` CRDs present; `snapshot-controller` Kustomization Ready=True.

---

## Task 3: Deploy the truenas-csi driver

**Files:**

- Create: `infrastructure/storage/namespace.yaml`
- Create: `infrastructure/storage/truenas-csi-driver.yaml` (vendored upstream, patched)
- Create: `infrastructure/storage/truenas-csi-secret.sops.yaml` (SOPS-encrypted API key)
- Modify: `clusters/home/main.yaml` (append `storage` Kustomization with `decryption`)

**Interfaces:**

- Consumes: `sops-age` Secret (Task 1), `snapshot-controller` Kustomization (Task 2), TrueNAS API key [OPERATOR], `nova/k8s` parent dataset [OPERATOR, pre-create].
- Produces: `truenas-csi` controller + node DaemonSet running and authenticated; `csi.truenas.io` CSIDriver registered. Task 4's StorageClass references `provisioner: csi.truenas.io`.

- [ ] **Step 1: Operator prerequisites on TrueNAS [OPERATOR]**

1. Create `nova/k8s` parent dataset (Datasets → add `k8s` under `nova`).
2. Create an API key (profile → API Keys) with dataset/share/snapshot permissions; copy it.
3. Confirm NFS service is enabled (System Settings → Services → NFS).

- [ ] **Step 2: Vendor the upstream driver manifest**

```bash
mkdir -p /home/zhao/clone/home-ops/infrastructure/storage
curl -fsSL https://raw.githubusercontent.com/truenas/truenas-csi/master/deploy/truenas-csi-driver.yaml \
  -o /home/zhao/clone/home-ops/infrastructure/storage/truenas-csi-driver.yaml
```

Pin the driver image to v0.1.0 and record the upstream blob:

```bash
sha256sum /home/zhao/clone/home-ops/infrastructure/storage/truenas-csi-driver.yaml
```

Add a header comment: `# vendored from truenas/truenas-csi master <short-sha>; image pinned quay.io/truenas_solutions/truenas-csi:v0.1.0`.

- [ ] **Step 3: Inspect the vendored manifest for exact names**

```bash
grep -nE 'kind: ConfigMap|kind: Secret|name: truenas|kubelet|DRIVER_REG_SOCK_PATH|image:|namespace:' /home/zhao/clone/home-ops/infrastructure/storage/truenas-csi-driver.yaml | head -40
```

Record from the output: (a) the ConfigMap **name** and its data keys, (b) the Secret **name** and the data key the controller reads for the API key, (c) whether kubelet paths are `/var/lib/kubelet` (Talos default — OK), (d) the namespace the manifest targets. These names are used in Steps 4–7.

- [ ] **Step 4: Patch the ConfigMap with this cluster's values**

Edit the ConfigMap inside `infrastructure/storage/truenas-csi-driver.yaml` to set (keep whatever data-key names Step 3 found):

```yaml
data:
  truenasURL: "wss://truenas.example.com/api/current"
  truenasInsecure: "true"
  defaultPool: "nova"
  nfsServer: "truenas.example.com"
```

- [ ] **Step 5: Strip the inline Secret from the vendored manifest**

Delete the `kind: Secret` block from `truenas-csi-driver.yaml` (it will be supplied as a separate SOPS-encrypted file in Step 7). Leave the controller Deployment's secret reference intact.

- [ ] **Step 6: Confirm node DaemonSet mount propagation / kubelet path**

Verify in the vendored manifest: every `hostPath` containing kubelet is `/var/lib/kubelet/...` and `mountPropagation` is set on the node plugin's kubelet mount. Talos uses the standard path, so no edit is expected — but confirm. If `DRIVER_REG_SOCK_PATH` differs, set it to `/var/lib/kubelet/plugins/csi.truenas.io/csi.sock`.

- [ ] **Step 7: Write + SOPS-encrypt the API-key Secret [OPERATOR provides key]**

Create `infrastructure/storage/truenas-csi-secret.sops.yaml` using the Secret name + data key from Step 3:

```yaml
apiVersion: v1
kind: Secret
metadata:
  name: <SECRET-NAME-FROM-STEP-3>
  namespace: truenas-csi
type: Opaque
stringData:
  <API-KEY-DATA-KEY>: "1-<PASTE-TRUENAS-API-KEY>"
```

Then encrypt in place (public key comes from `.sops.yaml`):

```bash
cd /home/zhao/clone/home-ops
sops --encrypt --in-place infrastructure/storage/truenas-csi-secret.sops.yaml
head -5 infrastructure/storage/truenas-csi-secret.sops.yaml   # confirm sops metadata + encrypted values
```

Expected: file contains a `sops:` metadata block and encrypted (`ENC[AES256_GCM,...]`) values — no plaintext key remains.

- [ ] **Step 8: Write the namespace**

Create `infrastructure/storage/namespace.yaml`:

```yaml
apiVersion: v1
kind: Namespace
metadata:
  name: truenas-csi
```

- [ ] **Step 9: Add the `storage` Flux Kustomization with decryption + storage kustomization**

Append to `clusters/home/main.yaml`:

```yaml
---
apiVersion: kustomize.toolkit.fluxcd.io/v1
kind: Kustomization
metadata:
  name: storage
  namespace: flux-system
spec:
  path: ./infrastructure/storage
  sourceRef:
    kind: GitRepository
    name: flux-system
  interval: 1h
  retryInterval: 10s
  timeout: 5m
  prune: true
  wait: true
  dependsOn:
    - name: snapshot-controller
  decryption:
    provider: sops
    secretRef:
      name: sops-age
```

Create `infrastructure/storage/kustomization.yaml`:

```yaml
apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
resources:
  - namespace.yaml
  - truenas-csi-driver.yaml
  - truenas-csi-secret.sops.yaml
```

(The StorageClass + VSC from Task 4 are appended to this `resources:` list when authored.)

- [ ] **Step 10: Validate + commit + push + reconcile**

```bash
cd /home/zhao/clone/home-ops
python3 -c "import yaml,glob; [list(yaml.safe_load_all(open(f))) for f in glob.glob('infrastructure/storage/*.yaml')+['clusters/home/main.yaml']]; print('yaml ok')"
git -C /home/zhao/clone/home-ops add infrastructure/storage clusters/home/main.yaml
git -C /home/zhao/clone/home-ops commit -m "feat(storage): deploy truenas-csi driver + SOPS-encrypted API key" -m $'via [HAPI](https://hapi.run)\n\nCo-Authored-By: HAPI <noreply@hapi.run>'
git -C /home/zhao/clone/home-ops push origin main
flux --context home-ops reconcile kustomization storage --with-source
```

- [ ] **Step 11: Verify driver running + authenticated**

```bash
kubectl --context home-ops -n truenas-csi get pods -o wide
kubectl --context home-ops get csidriver
kubectl --context home-ops -n truenas-csi logs -l app.kubernetes.io/name=truenas-csi --tail=50 | grep -iE 'error|auth|connect|fail' || echo "no error lines"
flux --context home-ops get kustomizations | grep storage
```

Expected: controller pod Running; node DaemonSet pod Running on all 3 nodes; `CSIDriver/csi.truenas.io` registered; `storage` Kustomization Ready=True; no auth/connect errors in logs.

---

## Task 4: StorageClass + VolumeSnapshotClass

**Files:**

- Create: `infrastructure/storage/storageclass-truenas-nfs.yaml`
- Create: `infrastructure/storage/volumesnapshotclass.yaml`
- Modify: `infrastructure/storage/kustomization.yaml` (add the two resources)

**Interfaces:**

- Consumes: `csi.truenas.io` CSIDriver (Task 3); node + pod CIDRs (read live).
- Produces: `truenas-nfs-retain` StorageClass and `truenas-csi` VolumeSnapshotClass. Task 5's test PVC uses the StorageClass; Task 7's snapshot uses the VSC.

- [ ] **Step 1: Read the live node + pod CIDRs**

```bash
kubectl --context home-ops get nodes -o jsonpath='NODES={.items[*].spec.podCIDR}{"\n"}'
kubectl --context home-ops get nodes -o jsonpath='{.items[*].status.addresses[?(@.type=="InternalIP")].address}{"\n"}'
```

Derive: pod CIDR supernet (or list each node's podCIDR) and node CIDR (`192.168.9.0/23`). These populate `nfs.networks`.

- [ ] **Step 2: Confirm the dataset-parent parameter name**

The driver is v0.1.0; confirm whether the accepted parameter is `datasetPath`:

```bash
grep -RniE 'datasetPath|datasetParentName|parentDataset' /home/zhao/clone/home-ops/infrastructure/storage/ 2>/dev/null
```

If the vendored manifest or driver help confirms a different key, use that. Default assumption: `datasetPath`.

- [ ] **Step 3: Write the StorageClass**

Create `infrastructure/storage/storageclass-truenas-nfs.yaml` (fill `<POD-CIDR>` from Step 1; adjust the dataset-parent key per Step 2):

```yaml
apiVersion: storage.k8s.io/v1
kind: StorageClass
metadata:
  name: truenas-nfs-retain
provisioner: csi.truenas.io
reclaimPolicy: Retain
allowVolumeExpansion: true
volumeBindingMode: Immediate
parameters:
  protocol: nfs
  pool: nova
  datasetPath: k8s
  compression: LZ4
  sync: STANDARD
  nfs.mountOptions: "hard,nfsvers=4.1,noatime"
  nfs.networks: "192.168.9.0/23,<POD-CIDR>"
mountOptions:
  - hard
  - nfsvers=4.1
  - noatime
```

(Not set as default — apps reference it explicitly.)

- [ ] **Step 4: Write the VolumeSnapshotClass**

Create `infrastructure/storage/volumesnapshotclass.yaml`:

```yaml
apiVersion: snapshot.storage.k8s.io/v1
kind: VolumeSnapshotClass
metadata:
  name: truenas-csi
  annotations:
    snapshot.storage.kubernetes.io/is-default-class: "true"
driver: csi.truenas.io
deletionPolicy: Retain
```

- [ ] **Step 5: Register both in the storage kustomization**

Edit `infrastructure/storage/kustomization.yaml` `resources:` to also include `storageclass-truenas-nfs.yaml` and `volumesnapshotclass.yaml`.

- [ ] **Step 6: Validate + commit + push + reconcile**

```bash
cd /home/zhao/clone/home-ops
python3 -c "import yaml,glob; [list(yaml.safe_load_all(open(f))) for f in glob.glob('infrastructure/storage/*.yaml')]; print('yaml ok')"
git -C /home/zhao/clone/home-ops add infrastructure/storage
git -C /home/zhao/clone/home-ops commit -m "feat(storage): add truenas-nfs-retain StorageClass + VolumeSnapshotClass" -m $'via [HAPI](https://hapi.run)\n\nCo-Authored-By: HAPI <noreply@hapi.run>'
git -C /home/zhao/clone/home-ops push origin main
flux --context home-ops reconcile kustomization storage --with-source
```

- [ ] **Step 7: Verify**

```bash
kubectl --context home-ops get storageclass truenas-nfs-retain
kubectl --context home-ops get volumesnapshotclass truenas-csi
```

Expected: both present.

---

## Task 5: Per-app dataset proof (the core mechanism)

**Files:** none committed (imperative test).

**Interfaces:**

- Consumes: `truenas-nfs-retain` StorageClass (Task 4), `nova/k8s` parent (Task 3 Step 1).

- [ ] **Step 1: Create a test PVC**

```bash
cat <<'EOF' | kubectl --context home-ops apply -f -
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: storage-test
  namespace: default
spec:
  accessModes: ["ReadWriteMany"]
  storageClassName: truenas-nfs-retain
  resources:
    requests:
      storage: 1Gi
EOF
```

- [ ] **Step 2: Verify a dataset was created on TrueNAS and the PVC bound**

```bash
kubectl --context home-ops -n default get pvc storage-test -w   # wait for Bound
kubectl --context home-ops get pv $(kubectl --context home-ops -n default get pvc storage-test -o jsonpath='{.spec.volumeName}') -o jsonpath='{.spec.csi.volumeAttributes}{"\n"}'
```

On TrueNAS: Datasets → confirm `nova/k8s/<volume>` exists (use the volume name from the PV attributes).

- [ ] **Step 3: Write through the mount from a pod**

```bash
kubectl --context home-ops -n default run storage-test --rm -i --restart=Never --image=busybox \
  --overrides='{"spec":{"containers":[{"name":"storage-test","image":"busybox","command":["sh"],"stdin":true,"tty":true,"volumeMounts":[{"name":"v","mountPath":"/data"}]}],"volumes":[{"name":"v","persistentVolumeClaim":{"claimName":"storage-test"}}]}}'
# inside the shell:  echo hello > /data/probe && ls -la /data && exit
```

Confirm `probe` is visible from the TrueNAS shell at the dataset path. **This is also the Talos mount-propagation proof** — if the file appears on TrueNAS, CSI mount propagation works on Talos.

- [ ] **Step 4: Clean up (optional — Retain leaves the dataset)**

```bash
kubectl --context home-ops -n default delete pvc storage-test
# The PV + dataset persist (Retain). Delete on TrueNAS if undesired: zfs destroy nova/k8s/<volume>
```

---

## Task 6: Media hardlink substrate template + proof

**Files:**

- Create: `infrastructure/storage/media-static-pv.example.yaml`

**Interfaces:**

- Consumes: confirmed `nova/data/media` NFS export path [OPERATOR].
- Produces: committed template for each media app; proven hardlink behavior.

- [ ] **Step 1: Confirm the media NFS export on TrueNAS [OPERATOR]**

Ensure `nova/data/media` is NFS-exported and record its path (expected `/mnt/nova/data/media`). Old cluster used `/mnt/nova/data/k8s-pv-location`; the media dataset export must exist separately. If missing, create the NFS share (Shares → NFS → add, path `/mnt/nova/data/media`, allowed networks `192.168.9.0/23`, maproot root).

- [ ] **Step 2: Write the committed template**

Create `infrastructure/storage/media-static-pv.example.yaml`:

```yaml
# Template for each media app (qbt/emby/moviepilot/mdcng/iyuu). Instantiate one PV+PVC
# per consumer namespace, all pointing at the IDENTICAL nova/data/media NFS export, so every
# pod co-mounts one filesystem and cross-app hardlinks hold. (Static PVs are 1:1 PV:PVC.)
# Copy this block per app, replacing <APP> with the app name.
apiVersion: v1
kind: PersistentVolume
metadata:
  name: media-hardlink-substrate-<APP>
spec:
  capacity:
    storage: 1Ti # cosmetic; the dataset has no fixed size
  accessModes: ["ReadWriteMany"]
  persistentVolumeReclaimPolicy: Retain
  storageClassName: "" # static; no provisioning
  mountOptions: [hard, nfsvers=4.1, noatime]
  nfs:
    server: truenas.example.com
    path: /mnt/nova/data/media
---
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: media
  namespace: <APP>
spec:
  accessModes: ["ReadWriteMany"]
  storageClassName: ""
  volumeName: media-hardlink-substrate-<APP>
  resources:
    requests:
      storage: 1Ti
```

**Do NOT add this file to `kustomization.yaml resources`** — it is a reference template only; adding it would apply a placeholder PV. Flux ignores files not listed in `resources`.

- [ ] **Step 3: Commit the template (not applied by Flux)**

```bash
cd /home/zhao/clone/home-ops
python3 -c "import yaml; list(yaml.safe_load_all(open('infrastructure/storage/media-static-pv.example.yaml'))); print('yaml ok')"
git -C /home/zhao/clone/home-ops add infrastructure/storage/media-static-pv.example.yaml
git -C /home/zhao/clone/home-ops commit -m "docs(storage): add media hardlink-substrate static-PV template" -m $'via [HAPI](https://hapi.run)\n\nCo-Authored-By: HAPI <noreply@hapi.run>'
git -C /home/zhao/clone/home-ops push origin main
```

- [ ] **Step 4: Hardlink proof — two pods, same export [validates ADR-0001 premise]**

```bash
for A in a b; do
cat <<EOF | kubectl --context home-ops apply -f -
apiVersion: v1
kind: PersistentVolume
metadata: { name: media-proof-$A }
spec:
  capacity: { storage: 1Ti }
  accessModes: ["ReadWriteMany"]
  persistentVolumeReclaimPolicy: Retain
  storageClassName: ""
  mountOptions: [hard, nfsvers=4.1, noatime]
  nfs: { server: truenas.example.com, path: /mnt/nova/data/media }
---
apiVersion: v1
kind: PersistentVolumeClaim
metadata: { name: media-proof-$A, namespace: default }
spec:
  accessModes: ["ReadWriteMany"]
  storageClassName: ""
  volumeName: media-proof-$A
  resources: { requests: { storage: 1Ti } }
EOF
done
```

Create the file in pod A, hardlink it from pod B, compare inodes:

```bash
kubectl --context home-ops -n default run proof-a --rm -i --restart=Never --image=busybox \
  --overrides='{"spec":{"containers":[{"name":"proof-a","image":"busybox","command":["sh"],"stdin":true,"tty":true,"volumeMounts":[{"name":"v","mountPath":"/m"}]}],"volumes":[{"name":"v","persistentVolumeClaim":{"claimName":"media-proof-a"}}]}}'
# inside:  echo data > /m/linktest && stat -c '%i' /m/linktest && exit
kubectl --context home-ops -n default run proof-b --rm -i --restart=Never --image=busybox \
  --overrides='{"spec":{"containers":[{"name":"proof-b","image":"busybox","command":["sh"],"stdin":true,"tty":true,"volumeMounts":[{"name":"v","mountPath":"/m"}]}],"volumes":[{"name":"v","persistentVolumeClaim":{"claimName":"media-proof-b"}}]}}'
# inside:  ln /m/linktest /m/linktest.hl && stat -c '%i' /m/linktest /m/linktest.hl && cat /m/linktest.hl && exit
```

Expected: both `stat` inode numbers are **identical**, and `cat` prints `data` — proving the two pods share one filesystem and hardlinks work across them.

- [ ] **Step 5: Clean up the proof resources**

```bash
kubectl --context home-ops -n default delete pvc media-proof-a media-proof-b
kubectl --context home-ops delete pv media-proof-a media-proof-b
```

---

## Task 7: Snapshot proof + final verification

**Files:** none (imperative).

- [ ] **Step 1: Recreate a test PVC + snapshot it**

```bash
cat <<'EOF' | kubectl --context home-ops apply -f -
apiVersion: v1
kind: PersistentVolumeClaim
metadata: { name: snap-test, namespace: default }
spec:
  accessModes: ["ReadWriteMany"]
  storageClassName: truenas-nfs-retain
  resources: { requests: { storage: 1Gi } }
EOF
kubectl --context home-ops -n default wait pvc snap-test --for=jsonpath={.status.phase}=Bound --timeout=2m
cat <<'EOF' | kubectl --context home-ops apply -f -
apiVersion: snapshot.storage.k8s.io/v1
kind: VolumeSnapshot
metadata: { name: snap-test-1, namespace: default }
spec:
  volumeSnapshotClassName: truenas-csi
  source: { persistentVolumeClaimName: snap-test }
EOF
```

- [ ] **Step 2: Verify the snapshot is ready**

```bash
kubectl --context home-ops -n default get volumesnapshot snap-test-1 -o jsonpath='{.status.readyToUse}{"\n"}'
kubectl --context home-ops get volumesnapshotcontent
```

Expected: `readyToUse=true`; a VolumeSnapshotContent exists. Confirm the snapshot appears under the dataset on TrueNAS.

- [ ] **Step 3: Run the full success checklist**

1. `kubectl --context home-ops -n kube-system get pods -l app.kubernetes.io/name=snapshot-controller` → Running.
2. `kubectl --context home-ops get crd | grep snapshot.storage.k8s.io` → 3 CRDs.
3. `kubectl --context home-ops -n truenas-csi get pods` → controller + 3 node pods Running.
4. `kubectl --context home-ops get csidriver csi.truenas.io` → exists.
5. Task 5 passed (per-app dataset created + written through).
6. Task 6 passed (cross-pod hardlink, identical inode).
7. Task 7 Step 2 passed (snapshot ready).
8. `flux --context home-ops get kustomizations` → `snapshot-controller` and `storage` both Ready=True; no errors in `flux --context home-ops logs --kind=kustomization`.

- [ ] **Step 4: Clean up test resources**

```bash
kubectl --context home-ops -n default delete volumesnapshot snap-test-1
kubectl --context home-ops -n default delete pvc snap-test
# Retain-policy PVs/datasets persist; remove on TrueNAS if undesired.
```

- [ ] **Step 5: Update memory**

Write a `home-ops-storage-foundation` memory file recording: truenas-csi deployed (pool nova, parent nova/k8s, media at nova/data/media), SOPS+age bootstrapped (sops-age secret, age private key in 1Password), the media static-PV convention, and the TrueNAS-26 note (official driver survives it). Add a one-line pointer to MEMORY.md.

---

## Self-Review (completed during authoring)

**Spec coverage:** SOPS bootstrap → Task 1 ✓. snapshot-controller → Task 2 ✓. truenas-csi driver → Task 3 ✓. StorageClass + VSC → Task 4 ✓. Per-app proof → Task 5 ✓. Media template + hardlink proof → Task 6 ✓. Snapshot proof → Task 7 ✓. Flux chain (two Kustomizations) → Tasks 2 & 3 ✓. All 5 spec success criteria mapped to verification steps. TrueNAS prereqs (API key, nova/k8s, media export) → flagged as [OPERATOR] gates.

**Placeholder scan:** Real placeholders that must be filled at implementation (`<PASTE-PUBLIC-KEY-HERE>`, `<SECRET-NAME-FROM-STEP-3>`, `<POD-CIDR>`, `<APP>`) are explicit fill-ins tied to a preceding step that produces the value — not plan gaps. No "TBD/TODO/handle edge cases."

**Type/name consistency:** `provisioner: csi.truenas.io`, `storageClassName: truenas-nfs-retain`, `VolumeSnapshotClass: truenas-csi`, Secret `sops-age` (key `age.agekey`), API-key Secret name + data key deferred to Task 3 Step 3's inspect and reused in Step 7. Dataset parent `nova/k8s` consistent throughout.

**Known implementation-time confirmations (not gaps):** exact dataset-parent param key (`datasetPath` vs alternative) verified in Task 4 Step 2; exact vendored Secret/ConfigMap names verified in Task 3 Step 3; live pod CIDR read in Task 4 Step 1; media export path confirmed in Task 6 Step 1.
