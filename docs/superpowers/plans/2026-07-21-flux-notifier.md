# Flux → Bark convergence notifier — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Ship a permanent, GitOps-managed watcher that pushes Bark when the cluster converges on a new git revision (all git-sourced Kustomizations applied to the new sha + all Kustomizations/HelmReleases Ready), with a 15-min stuck-alert.

**Architecture:** A single-replica Deployment in a dedicated `flux-notifier` namespace runs a bash loop from a ConfigMap-mounted script. It polls `GitRepository/flux-system` + all Kustomizations/HelmReleases via a read-only ServiceAccount, holds the last-notified sha in memory, and POSTs to the in-cluster Bark service (`bark.bark.svc`). The Bark device key is the only secret, SOPS-encrypted.

**Tech Stack:** Kubernetes YAML (no Helm), Kustomize, SOPS/age, Flux CD, `alpine/k8s:1.33.3` (kubectl + jq + curl + bash). Formatter: prettier.

## Global Constraints

- Branch: work on `feat/flux-notifier` (already created); merge to `main` only at the deploy task.
- Formatter is **prettier** (`prettier --write`), never yamlfmt. Run it on every new/changed YAML before commit (the pre-commit hook enforces it).
- Leading `---` document marker on plain manifests; **no** `---` on `*.sops.yaml` files (match `apps/gitea/gitea-secret.sops.yaml`).
- `metadata.namespace` IS set on every namespaced resource we own.
- YAML key order follows `.agents/instructions/sorting.instructions.md` (apiVersion→kind→metadata→spec; RBAC `rules` after metadata; Deployment `spec: replicas → selector → template`).
- **Never write the Bark device key to any committed file in plaintext.** Encrypt via a `/tmp` temp; only the SOPS ciphertext is committed.
- Mutating live cluster operations (`kubectl apply`, `git push`) happen only in the deploy task and only after user confirmation.
- Image `alpine/k8s:1.33.3` must resolve through the Harbor `dockerio` proxy (Kyverno rewrite). If it 404s, add `flux-notifier` to the Kyverno image-rewrite exclusion (pull `docker.io` directly) — this is a build-time verification, see Task 8.

---

### Task 1: Namespace + RBAC + kustomization scaffold

**Files:**

- Create: `infrastructure/flux-notifier/namespace.yaml`
- Create: `infrastructure/flux-notifier/rbac.yaml`
- Create: `infrastructure/flux-notifier/kustomization.yaml`

**Interfaces:**

- Produces: namespace `flux-notifier`; ServiceAccount `flux-notifier` (used by Task 4's Deployment); ClusterRoleBinding granting read on `kustomizations`/`helmreleases`/`gitrepositories`.

- [ ] **Step 1: Create `namespace.yaml`**

```yaml
---
# Dedicated namespace for the Flux→Bark convergence notifier, so Flux's own
# flux-system namespace stays pristine. prune disabled per repo convention.
apiVersion: v1
kind: Namespace
metadata:
  name: flux-notifier
  labels:
    kustomize.toolkit.fluxcd.io/prune: disabled
```

- [ ] **Step 2: Create `rbac.yaml`**

```yaml
---
# Read-only RBAC over exactly the Flux CRs the watcher polls.
# No write, no secret read, no namespace-scoped Role needed (CRs read cluster-wide).
apiVersion: v1
kind: ServiceAccount
metadata:
  name: flux-notifier
  namespace: flux-notifier
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata:
  name: flux-notifier
rules:
  - apiGroups:
      - kustomize.toolkit.fluxcd.io
    resources:
      - kustomizations
    verbs:
      - get
      - list
  - apiGroups:
      - helm.toolkit.fluxcd.io
    resources:
      - helmreleases
    verbs:
      - get
      - list
  - apiGroups:
      - source.toolkit.fluxcd.io
    resources:
      - gitrepositories
    verbs:
      - get
      - list
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRoleBinding
metadata:
  name: flux-notifier
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: ClusterRole
  name: flux-notifier
subjects:
  - kind: ServiceAccount
    name: flux-notifier
    namespace: flux-notifier
```

- [ ] **Step 3: Create `kustomization.yaml`**

```yaml
---
resources:
  - namespace.yaml
  - rbac.yaml
  - configmap.yaml
  - secret.sops.yaml
  - deployment.yaml
```

- [ ] **Step 4: Format**

Run: `prettier --write infrastructure/flux-notifier/namespace.yaml infrastructure/flux-notifier/rbac.yaml infrastructure/flux-notifier/kustomization.yaml`

- [ ] **Step 5: Commit**

```bash
git add infrastructure/flux-notifier/namespace.yaml infrastructure/flux-notifier/rbac.yaml infrastructure/flux-notifier/kustomization.yaml
git commit -m "feat(flux-notifier): add namespace, RBAC, kustomization scaffold"
```

---

### Task 2: Watcher script ConfigMap

**Files:**

- Create: `infrastructure/flux-notifier/configmap.yaml`

**Interfaces:**

- Produces: ConfigMap `flux-notifier-script` with key `flux-watch.sh` (the bash loop). Consumes env (Task 4): `BARK_KEY`, `BARK_HOST`, `BARK_GROUP`, `POLL_SECONDS`, `STUCK_WARN_SECONDS`.

- [ ] **Step 1: Create `configmap.yaml`**

The script is the in-cluster port of the session watcher. Embedded config string — leave its internals as-is (do not let a formatter reorder it).

```yaml
---
# The convergence watcher. Mounted at /script/flux-watch.sh (defaultMode 0755).
# Embedded bash — leave the script body as-is; prettier must not reorder it.
apiVersion: v1
kind: ConfigMap
metadata:
  name: flux-notifier-script
  namespace: flux-notifier
data:
  flux-watch.sh: |
    #!/usr/bin/env bash
    # flux-notifier: push Bark when the cluster converges on a new git revision.
    # Runs in-cluster; kubectl uses the mounted ServiceAccount token automatically.
    # Env: BARK_KEY (secret), BARK_HOST, BARK_GROUP, POLL_SECONDS, STUCK_WARN_SECONDS.
    set -u

    BARK_HOST="${BARK_HOST:-http://bark.bark.svc.cluster.local:8080}"
    BARK_KEY="${BARK_KEY:?BARK_KEY is required}"
    BARK_GROUP="${BARK_GROUP:-Flux}"
    POLL="${POLL_SECONDS:-45}"
    STUCK_WARN="${STUCK_WARN_SECONDS:-900}"
    KS_NS="flux-system"
    KS_NAME="flux-system"

    log() { printf '[%s] %s\n' "$(date '+%F %T')" "$*"; }

    bark() { # title body
      curl -sS -m 15 -X POST "${BARK_HOST}/${BARK_KEY}" \
        -H 'Content-Type: application/json; charset=utf-8' \
        -d "$(jq -cn --arg t "$1" --arg b "$2" --arg g "$BARK_GROUP" '{title:$t,body:$b,group:$g}')" \
        >/dev/null 2>&1 || log "warn: bark push failed (curl)"
    }

    # capture expected counts once (guards against partial API reads looking "converged")
    for _ in 1 2 3 4 5; do
      exp_ks=$(kubectl get kustomization -A -o json 2>/dev/null \
        | jq '[.items[]? | select(.spec.sourceRef.kind=="GitRepository" and .spec.sourceRef.name=="flux-system")] | length' 2>/dev/null)
      exp_hr=$(kubectl get helmrelease -A -o json 2>/dev/null | jq '.items | length' 2>/dev/null)
      case "${exp_ks}${exp_hr}" in *[!0-9]*|"") exp_ks=""; exp_hr="";; esac
      [ -n "$exp_ks" ] && [ -n "$exp_hr" ] && break
      sleep 3
    done
    if [ -z "$exp_ks" ] || [ -z "$exp_hr" ]; then
      log "FATAL: cannot read Flux resource counts; exiting (pod will restart)"
      exit 1
    fi

    # baseline = current fully-applied sha so a restart never false-fires
    baseline=$(kubectl get gitrepository -n "$KS_NS" "$KS_NAME" -o jsonpath='{.status.artifact.revision}' 2>/dev/null | sed -n 's/.*sha1://p')
    [ -z "$baseline" ] && baseline="none"
    prev_latest="$baseline"
    seen_since=""
    fail_alerted=""

    log "started: baseline=${baseline:0:7} expected ${exp_ks} Ks + ${exp_hr} HR poll=${POLL}s stuck=${STUCK_WARN}s"

    while true; do
      latest=$(kubectl get gitrepository -n "$KS_NS" "$KS_NAME" -o jsonpath='{.status.artifact.revision}' 2>/dev/null | sed -n 's/.*sha1://p')
      if [ -z "$latest" ]; then
        log "no latest revision (transient?), skip"
        sleep "$POLL"; continue
      fi
      if [ "$latest" != "$prev_latest" ]; then
        log "target sha -> ${latest:0:7}"
        prev_latest="$latest"; seen_since=""; fail_alerted=""
      fi
      if [ "$latest" != "$baseline" ]; then
        ks_json=$(kubectl get kustomization -A -o json 2>/dev/null)
        hr_json=$(kubectl get helmrelease  -A -o json 2>/dev/null)

        read -r ks_total ks_at <<< "$(printf '%s' "$ks_json" | jq -r --arg L "$latest" '
            [(.items[]? | select(.spec.sourceRef.kind=="GitRepository" and .spec.sourceRef.name=="flux-system")
                        | ((.status.lastAppliedRevision // "") | split("@sha1:")[1]))]
            | [ length, ([.[] | select(. == $L)] | length) ] | @tsv' 2>/dev/null)"
        ks_ready=$(printf '%s' "$ks_json" | jq '[.items[]? | ([.status.conditions[]? | select(.type=="Ready") | .status] | any(. == "True"))] | all' 2>/dev/null)
        hr_ready=$(printf '%s' "$hr_json" | jq '[.items[]? | ([.status.conditions[]? | select(.type=="Ready") | .status] | any(. == "True"))] | all' 2>/dev/null)
        hr_total=$(printf '%s' "$hr_json" | jq '.items | length' 2>/dev/null)

        case "${ks_total}${ks_at}${hr_total}" in *[!0-9]*|"") ks_total=0;; esac
        if [ "${ks_total:-0}" -eq 0 ] || [ "${hr_total:-0}" -eq 0 ]; then
          log "transient read, skip"
          sleep "$POLL"; continue
        fi

        log "latest=${latest:0:7} ks_at=${ks_at}/${ks_total}(exp ${exp_ks}) hr=${hr_total}(exp ${exp_hr}) ready=${ks_ready}/${hr_ready}"

        if [ "${ks_at}" = "${exp_ks}" ] && [ "${ks_total}" = "${exp_ks}" ] \
           && [ "${hr_total}" = "${exp_hr}" ] \
           && [ "$ks_ready" = "true" ] && [ "$hr_ready" = "true" ]; then
          bark "✅ Flux 已收敛到新版本" \
               "main@${latest:0:7} · ${ks_total} Kustomization + ${hr_total} HelmRelease 全部 Ready"
          log "pushed success for ${latest:0:7}"
          baseline="$latest"; seen_since=""; fail_alerted=""
          sleep "$POLL"; continue
        fi

        [ -z "$seen_since" ] && seen_since=$(date +%s)
        now=$(date +%s)
        if [ $(( now - ${seen_since} )) -gt "$STUCK_WARN" ] && [ "$fail_alerted" != "$latest" ]; then
          lag=$(printf '%s' "$ks_json" | jq -r --arg L "$latest" '
              .items[]? | select(.spec.sourceRef.kind=="GitRepository" and .spec.sourceRef.name=="flux-system")
                        | (.status.lastAppliedRevision // "") as $r
                        | select(($r | split("@sha1:")[1]) != $L)
                        | "  · \(.metadata.namespace)/\(.metadata.name)"' 2>/dev/null | head -15)
          nr_ks=$(printf '%s' "$ks_json" | jq -r '
              .items[]? | select(([.status.conditions[]? | select(.type=="Ready") | .status] | any(. == "True")) | not)
                        | "  · KS \(.metadata.namespace)/\(.metadata.name)"' 2>/dev/null | head -15)
          nr_hr=$(printf '%s' "$hr_json" | jq -r '
              .items[]? | select(([.status.conditions[]? | select(.type=="Ready") | .status] | any(. == "True")) | not)
                        | "  · HR \(.metadata.namespace)/\(.metadata.name)"' 2>/dev/null | head -15)
          body=$(printf 'main@%s 已超过 %ss 未收敛' "${latest:0:7}" "$STUCK_WARN")
          [ -n "$lag" ]   && body=$(printf '%s\n待应用新版本:\n%s' "$body" "$lag")
          [ -n "$nr_ks" ] && body=$(printf '%s\nKustomization 未就绪:\n%s' "$body" "$nr_ks")
          [ -n "$nr_hr" ] && body=$(printf '%s\nHelmRelease 未就绪:\n%s' "$body" "$nr_hr")
          bark "⚠️ Flux 未收敛" "$body"
          log "pushed stuck-alert for ${latest:0:7}"
          fail_alerted="$latest"
        fi
      fi
      sleep "$POLL"
    done
```

- [ ] **Step 2: Verify the embedded script parses**

Extract and syntax-check the script (proves the YAML block scalar + bash are both sound):

```bash
awk '/^  flux-watch.sh: \|/{f=1;next} f && /^  [^ ]/{exit} f{sub(/^    /,"");print}' \
  infrastructure/flux-notifier/configmap.yaml > /tmp/flux-watch-check.sh
bash -n /tmp/flux-watch-check.sh && echo "script syntax OK"
```

Expected: `script syntax OK`

- [ ] **Step 3: Format**

Run: `prettier --write infrastructure/flux-notifier/configmap.yaml`

- [ ] **Step 4: Commit**

```bash
git add infrastructure/flux-notifier/configmap.yaml
git commit -m "feat(flux-notifier): add convergence watcher script ConfigMap"
```

---

### Task 3: SOPS-encrypted Bark key

**Files:**

- Create: `infrastructure/flux-notifier/secret.sops.yaml` (encrypted; committed)
- Temp (NOT committed): `/tmp/flux-notifier-secret.yaml`

**Interfaces:**

- Produces: Secret `flux-notifier` with `stringData.BARK_KEY`. Consumed by Task 4's Deployment via `secretKeyRef`.

- [ ] **Step 1: Write the plaintext secret to a `/tmp` temp (never inside the repo)**

```bash
cat > /tmp/flux-notifier-secret.yaml <<'EOF'
apiVersion: v1
kind: Secret
metadata:
  name: flux-notifier
  namespace: flux-notifier
stringData:
  BARK_KEY: <BARK_KEY>
EOF
```

Replace `<BARK_KEY>` with the real Bark device key (the operator has it from the Bark URL). **Do not commit `/tmp/flux-notifier-secret.yaml` or paste the key into any repo file.**

- [ ] **Step 2: Encrypt into the repo path**

```bash
sops -e --input-type yaml --output-type yaml \
  /tmp/flux-notifier-secret.yaml > infrastructure/flux-notifier/secret.sops.yaml
```

Expected: `infrastructure/flux-notifier/secret.sops.yaml` exists and its values are `ENC[AES256_GCM,...]` blobs (mirrors `apps/gitea/gitea-secret.sops.yaml`).

- [ ] **Step 3: Verify it round-trips**

```bash
sops -d infrastructure/flux-notifier/secret.sops.yaml | grep BARK_KEY
```

Expected: `  BARK_KEY: <the real key>` (proves encryption + decryption work).

- [ ] **Step 4: Format + clean up the temp**

```bash
prettier --write infrastructure/flux-notifier/secret.sops.yaml
rm -f /tmp/flux-notifier-secret.yaml
```

- [ ] **Step 5: Commit**

```bash
git add infrastructure/flux-notifier/secret.sops.yaml
git commit -m "feat(flux-notifier): add SOPS-encrypted Bark key secret"
```

---

### Task 4: Deployment

**Files:**

- Create: `infrastructure/flux-notifier/deployment.yaml`

**Interfaces:**

- Consumes: ServiceAccount `flux-notifier` (Task 1), ConfigMap `flux-notifier-script` (Task 2), Secret `flux-notifier` (Task 3).
- Produces: Deployment `flux-notifier` (1 replica) running the watcher.

- [ ] **Step 1: Create `deployment.yaml`**

```yaml
---
# Single-replica convergence watcher. Holds last-notified sha in memory; a pod
# restart re-baselines to the current sha (no false push). No probes — restartPolicy
# Always handles crashes. No nodeSelector — only needs API server + in-cluster DNS.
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
          command:
            - bash
            - /script/flux-watch.sh
          env:
            - name: BARK_KEY
              valueFrom:
                secretKeyRef:
                  name: flux-notifier
                  key: BARK_KEY
            - name: BARK_HOST
              value: http://bark.bark.svc.cluster.local:8080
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

- [ ] **Step 2: Format**

Run: `prettier --write infrastructure/flux-notifier/deployment.yaml`

- [ ] **Step 3: Commit**

```bash
git add infrastructure/flux-notifier/deployment.yaml
git commit -m "feat(flux-notifier): add watcher Deployment"
```

---

### Task 5: Wire the Flux Kustomization

**Files:**

- Modify: `clusters/home/main.yaml` (append one document at end of file)

**Interfaces:**

- Produces: Flux `Kustomization` `flux-notifier` (namespace `flux-system`) that syncs `./infrastructure/flux-notifier` with SOPS decryption.

- [ ] **Step 1: Append the Flux Kustomization to `clusters/home/main.yaml`**

Add at the very end of the file (after the last `---` document):

```yaml
---
# flux-notifier — pushes Bark when the cluster converges on a new git revision.
# Always-on Deployment in a dedicated ns; SOPS-decrypted for the Bark key.
# dependsOn flux-system so the Flux CRs it polls exist; bark is NOT a hard dep
# (if the Bark pod is down, pushes fail soft and retry next poll).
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

- [ ] **Step 2: Format**

Run: `prettier --write clusters/home/main.yaml`

- [ ] **Step 3: Commit**

```bash
git add clusters/home/main.yaml
git commit -m "feat(flux-notifier): register Flux Kustomization in main.yaml"
```

---

### Task 6: Local verification (before touching the cluster)

**Files:** none (verification only).

- [ ] **Step 1: Faithful build + dry-run (decrypt the secret first, exactly as Flux does)**

`kustomize` is not installed on the dev machine, so use `kubectl kustomize`. kustomize cannot build a SOPS-encrypted file unencrypted, so decrypt the secret into a temp build dir first.

```bash
sops -d infrastructure/flux-notifier/secret.sops.yaml > /tmp/fn-secret.yaml
mkdir -p /tmp/fn-build
cp infrastructure/flux-notifier/{namespace,rbac,configmap,deployment}.yaml /tmp/fn-build/
cp /tmp/fn-secret.yaml /tmp/fn-build/secret.sops.yaml
printf -- '---\nresources:\n  - namespace.yaml\n  - rbac.yaml\n  - configmap.yaml\n  - secret.sops.yaml\n  - deployment.yaml\n' > /tmp/fn-build/kustomization.yaml
kubectl kustomize /tmp/fn-build | kubectl apply --dry-run=client -f -
rm -rf /tmp/fn-build /tmp/fn-secret.yaml
```

Expected: all six resources (Namespace, ServiceAccount, ClusterRole, ClusterRoleBinding, ConfigMap, Secret, Deployment) report `created (dry run)` with no errors.

- [ ] **Step 2: Confirm no plaintext secret leaked into tracked files**

Run: `git grep -n "<BARK_KEY plaintext>" -- . || echo "clean"` (substitute the real device key you encrypted in Task 3).

Expected: `clean` — the plaintext Bark key appears in NO tracked file (these docs use the `<BARK_KEY>` placeholder; only the SOPS ciphertext is committed).

---

### Task 7: Deploy (merge to main + push) — OUTWARD, confirm with user first

**Files:** none (git + live cluster).

- [ ] **Step 1: Confirm with the user before any push.**

Pushing publishes to GitHub and Flux will apply it to the live cluster. State this explicitly and wait for the go-ahead.

- [ ] **Step 2: Merge the feature branch into main**

```bash
git checkout main
git merge --ff-only feat/flux-notifier
```

Expected: fast-forward merge; `main` now contains all flux-notifier commits.

- [ ] **Step 3: Push main to GitHub (DPI workaround)**

This repo's global git config forces SSH (DPI-blocked). Push over HTTPS+token with the global config nulled out:

```bash
GIT_CONFIG_GLOBAL=/dev/null git push https://github.com/<owner>/home-ops.git main
```

(Use the repo's actual owner; the operator provides the HTTPS token via the credential helper / `GH_TOKEN`.) Expected: push succeeds; GitHub fires the `flux-webhook` receiver → Flux reconciles `flux-notifier` immediately.

- [ ] **Step 4: Confirm Flux picked it up**

```bash
flux get kustomizations -n flux-system | grep flux-notifier
```

Expected: `flux-notifier  ...  True  Applied revision: refs/heads/main@sha1:<new>` within ~30s.

---

### Task 8: Live verification + retire the session watcher

**Files:** none (verification + stop the session monitor).

- [ ] **Step 1: Pod is Running, not CrashLoop**

```bash
kubectl get pods -n flux-notifier -w
```

Expected: `flux-notifier-<id>` reaches `Running 1/1` and stays. If `CrashLoopBackOff` with an image error → the Harbor proxy 404'd; add `flux-notifier` to the Kyverno image-rewrite exclusion and re-push. If `CrashLoopBackOff` with a permission/UID error → adjust `securityContext.runAsUser` and re-push.

- [ ] **Step 2: Logs show healthy startup**

```bash
kubectl logs -n flux-notifier -l app.kubernetes.io/name=flux-notifier --tail=20
```

Expected line: `started: baseline=<short-sha> expected 43 Ks + 36 HR poll=45s stuck=900s`. If instead `FATAL: cannot read Flux resource counts` → RBAC mis-scoped; fix the ClusterRole verbs/groups and re-push.

- [ ] **Step 3: (Optional) end-to-end push test**

Make a trivial commit to `main` (e.g. a comment) + push → new sha → within 1–5 min a Bark notification "✅ Flux 已收敛到新版本" arrives. This proves the whole loop including the push. Revert the trivial commit afterward if desired.

- [ ] **Step 4: Retire the session watcher**

Once the permanent Deployment is live and (ideally) its first real push is observed, stop the session monitor so the two don't double-push:

```bash
# via the agent: TaskStop bpxyb36eo
```

Expected: the Monitor task ends; only the in-cluster notifier remains.

---

## Self-review notes

- **Spec coverage:** every spec section maps to a task — namespace/RBAC/script/secret/deployment (Tasks 1–4), Flux wiring (Task 5), the three open implementation notes (image proxy / non-root UID / startup RBAC → Task 8 verification), transition (Task 8 Step 4). Convergence rule and edge cases are encoded verbatim in the script (Task 2).
- **Placeholder scan:** `<BARK_KEY>` and `<owner>` and `<new>`/`<id>` are intentional external inputs (secret + repo owner + runtime values), not plan gaps — each is annotated with where to get it.
- **Type consistency:** SA name `flux-notifier`, ConfigMap `flux-notifier-script` key `flux-watch.sh`, Secret `flux-notifier` key `BARK_KEY`, Deployment command `bash /script/flux-watch.sh` — all match across tasks.
