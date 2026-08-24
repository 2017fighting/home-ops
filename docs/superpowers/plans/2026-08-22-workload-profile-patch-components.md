# Workload Profile 回归(patch 直写组件)Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 以 patch 直写组件方式重新落地 Workload Profile 调度收敛(24 个 HelmRelease),并删除 glance-k8s。

**Architecture:** 三个 Kustomize Component(`infrastructure/components/workload-profile-*`)各含一个 strategic-merge patch,把 profile 的 `nodeSelector`/`tolerations` 直写进 HelmRelease 的 `spec.values.defaultPodOptions`。不生成 ConfigMap、不写 `valuesFrom`、app kustomization **不加 `namespace:`** —— 与 SOPS 解密路径零交集(2026-08-21 事故根因,spec: `docs/superpowers/specs/2026-08-22-workload-profile-patch-components-design.md`)。

**Tech Stack:** Kustomize components / Flux kustomize-controller / yq / kubectl。

## Global Constraints

- **绝不**给任何 `apps/*/kustomization.yaml` 新增 `namespace:` 字段;**绝不**改动任何 `*.sops.yaml`(2026-08-21 事故:两者组合破坏解密)。**既有** `namespace:` 的四个 app——lanraragi/mdcng/syncthing/neokikoeru(勘误:初版只列了前两个)——不动,它们均无 sops 文件。
- 本 repo 的 YAML formatter 是 **prettier**(`prettier --write .`),不是 yamlfmt;保留文件头 `---`。
- Commit message 尾部加 HAPI 署名(见既有 git log)。
- app-template HelmRelease 的 values 顺序:`defaultPodOptions` → `controllers` → …(`.agents/instructions/sorting.instructions.md`)。
- 组件 patch 只新增 `nodeSelector`(和 no-proxy 的 `tolerations`)两个 key;SM 合并必须保留 sibling(如 `hostNetwork: true`、`securityContext`、`automountServiceAccountToken`)。

---

### Task 1: 三个 Workload Profile 组件

**Files:**

- Create: `infrastructure/components/workload-profile-proxy/kustomization.yaml`
- Create: `infrastructure/components/workload-profile-no-proxy/kustomization.yaml`
- Create: `infrastructure/components/workload-profile-gpu/kustomization.yaml`

**Interfaces:**

- Produces: 三个 Component 路径,Task 3/4/5 的 app kustomization 以 `components: [- ../../infrastructure/components/workload-profile-<profile>]` 引用。
- patch 语义:target `kind: HelmRelease`(无 name 过滤),SM 合并进 `spec.values.defaultPodOptions`。

- [ ] **Step 1: 写 proxy 组件**

`infrastructure/components/workload-profile-proxy/kustomization.yaml`:

```yaml
---
# Kustomize component: Workload Profile "proxy" (CONTEXT.md).
#
# Strategic-merge patch writes the profile's scheduling constraint directly
# into every HelmRelease's spec.values.defaultPodOptions. Map keys merge
# recursively (hostNetwork / securityContext / … siblings are preserved);
# nodeSelector subtree is owned by this component — apps must not set their
# own nodeSelector/tolerations under defaultPodOptions.
#
# Deliberately NO ConfigMap / valuesFrom / kustomization `namespace:` — those
# broke SOPS decryption on 2026-08-21 (namespace transformer overwrites the
# ENC[...] metadata.namespace leaf pre-decryption). See
# docs/superpowers/specs/2026-08-22-workload-profile-patch-components-design.md
#
# Usage — in the app's kustomization.yaml:
#   components:
#     - ../../infrastructure/components/workload-profile-proxy
apiVersion: kustomize.config.k8s.io/v1alpha1
kind: Component
patches:
  - target:
      kind: HelmRelease
    patch: |-
      apiVersion: helm.toolkit.fluxcd.io/v2
      kind: HelmRelease
      metadata:
        name: workload-profile-patch-target
      spec:
        values:
          defaultPodOptions:
            nodeSelector:
              proxy: "true"
```

- [ ] **Step 2: 写 no-proxy 组件**(tolerations 值逐字照抄现有 hath/lancache/qbittorrent-private 内联)

`infrastructure/components/workload-profile-no-proxy/kustomization.yaml`:

```yaml
---
# Kustomize component: Workload Profile "no-proxy" (CONTEXT.md).
#
# Same design as workload-profile-proxy (see its header): strategic-merge
# patch into spec.values.defaultPodOptions; siblings preserved; the
# tolerations list is owned by this component (SM list semantics = replace).
#
# Usage — in the app's kustomization.yaml:
#   components:
#     - ../../infrastructure/components/workload-profile-no-proxy
apiVersion: kustomize.config.k8s.io/v1alpha1
kind: Component
patches:
  - target:
      kind: HelmRelease
    patch: |-
      apiVersion: helm.toolkit.fluxcd.io/v2
      kind: HelmRelease
      metadata:
        name: workload-profile-patch-target
      spec:
        values:
          defaultPodOptions:
            nodeSelector:
              proxy: "false"
            tolerations:
              - key: proxy
                operator: Equal
                value: "false"
                effect: NoSchedule
```

- [ ] **Step 3: 写 gpu 组件**

`infrastructure/components/workload-profile-gpu/kustomization.yaml`:

```yaml
---
# Kustomize component: Workload Profile "GPU" (CONTEXT.md) — cp-1, the only
# GPU node (Tesla P4).
#
# Same design as workload-profile-proxy (see its header).
#
# Usage — in the app's kustomization.yaml:
#   components:
#     - ../../infrastructure/components/workload-profile-gpu
apiVersion: kustomize.config.k8s.io/v1alpha1
kind: Component
patches:
  - target:
      kind: HelmRelease
    patch: |-
      apiVersion: helm.toolkit.fluxcd.io/v2
      kind: HelmRelease
      metadata:
        name: workload-profile-patch-target
      spec:
        values:
          defaultPodOptions:
            nodeSelector:
              gpu: "true"
```

- [ ] **Step 4: 用临时 overlay 验证三个组件的 patch 行为(SM 合并保留 sibling)**

`mkdir -p /tmp/wp-test` 后写两个文件(不进 git)。

`/tmp/wp-test/hr.yaml`(带 sibling 以验证保留):

```yaml
---
apiVersion: helm.toolkit.fluxcd.io/v2
kind: HelmRelease
metadata:
  name: fake-app
  namespace: fake-ns
spec:
  interval: 5m
  values:
    defaultPodOptions:
      hostNetwork: true
      securityContext:
        runAsUser: 1000
    controllers:
      main: {}
```

`/tmp/wp-test/kustomization.yaml`:

```yaml
---
apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
resources:
  - hr.yaml
components:
  - /home/zhao/clone/home-ops/infrastructure/components/workload-profile-no-proxy
```

Run:

```bash
cd /tmp/wp-test && kubectl kustomize . | yq '.spec.values.defaultPodOptions' -
```

Expected 输出四项俱全:`hostNetwork: true`、`securityContext.runAsUser: 1000` (sibling 保留)、`nodeSelector.proxy: "false"`、`tolerations` 一条 `{key: proxy, operator: Equal, value: "false", effect: NoSchedule}`(组件注入)。再把 components 行换成 `-proxy` 和 `-gpu` 各跑一次,断言分别为 `nodeSelector.proxy == "true"` / `nodeSelector.gpu == "true"` 且无 tolerations。

- [ ] **Step 5: prettier + commit(不推,随金丝雀一起推)**

```bash
cd /home/zhao/clone/home-ops && prettier --check infrastructure/components/
git add infrastructure/components/workload-profile-proxy/kustomization.yaml infrastructure/components/workload-profile-no-proxy/kustomization.yaml infrastructure/components/workload-profile-gpu/kustomization.yaml
git commit -m "feat(components): Workload Profile seam as patch-direct components

Strategic-merge patches into spec.values.defaultPodOptions — no ConfigMap,
no valuesFrom, no kustomization namespace (SOPS-safe; spec 2026-08-22)."
```

---

### Task 2: 删除 glance-k8s

**Files:**

- Delete: `apps/glance/glance-k8s-helmrelease.yaml`
- Delete: `infrastructure/sources/glance-k8s.yaml`
- Modify: `apps/glance/kustomization.yaml`(resources 去掉 glance-k8s-helmrelease.yaml 行)
- Modify: `apps/glance/configmap.yaml`(删 extension widget 块)
- Modify: `apps/glance/glance-helmrelease.yaml`(头注释去掉 Companion 段)

**Interfaces:**

- Consumes: 无。
- Produces: glance 目录只剩一个 app-template HelmRelease(Task 4 的 proxy 接线无特例); 集群侧由 Flux prune 清掉 deployment 和 OCIRepository(验证在 Task 3 的集群门禁)。

- [ ] **Step 1: 删两个文件**

```bash
cd /home/zhao/clone/home-ops
git rm apps/glance/glance-k8s-helmrelease.yaml infrastructure/sources/glance-k8s.yaml
```

- [ ] **Step 2: kustomization.yaml 去掉资源行**

`apps/glance/kustomization.yaml` resources 里删 `  - glance-k8s-helmrelease.yaml` 一行,其余不动。

- [ ] **Step 3: 删 configmap 里的 extension widget 块**

`apps/glance/configmap.yaml` 的 startpage.yml `widgets:` 列表里,删除 `type: extension` 整个条目:从 `- type: extension` 行起,到该条目的 `parameters:`(`show-if` namespace 列表)结束,共约 8 行。删除后:

```bash
grep -c 'glance-k8s' apps/glance/configmap.yaml   # Expected: 0
```

- [ ] **Step 4: 改 glance-helmrelease.yaml 头注释**

头部注释现第 3-6 行:

```
# App 1 of 2 in the `glance` namespace: the dashboard itself (bjw-s app-template,
# image glanceapp/glance). Companion: glance-k8s-helmrelease.yaml — the separate
# `glance-k8s` chart that backs the "k8s apps" extension widget called from
# startpage.yml. Two distinct apps, NOT a duplicate deployment.
```

改为:

```
# The `glance` namespace dashboard (bjw-s app-template, image glanceapp/glance).
# (glance-k8s companion removed 2026-08-23 — dashboard k8s widget retired with it.)
```

- [ ] **Step 5: 验证 + commit**

```bash
cd /home/zhao/clone/home-ops
kubectl kustomize apps/glance | grep -c 'glance-k8s'   # Expected: 0
kubectl kustomize apps/glance | yq '.[] | select(.kind == "HelmRelease") | .metadata.name' -   # Expected: glance
prettier --check apps/glance/
git add -A apps/glance infrastructure/sources
git commit -m "feat(glance): remove glance-k8s companion + dashboard k8s widget"
```

---

### Task 3: 金丝雀 autosubs 接线 + Commit 1 上线验证

**Files:**

- Modify: `apps/autosubs/helmrelease.yaml`(删 defaultPodOptions.nodeSelector)
- Modify: `apps/autosubs/kustomization.yaml`(加 components)

**Interfaces:**

- Consumes: Task 1 的 `workload-profile-proxy` 组件。
- Produces: 已验证的组件接线模式(Commit 2 批量照抄)。

- [ ] **Step 1: 删内联 nodeSelector**

`apps/autosubs/helmrelease.yaml` 当前(约 36 行):

```yaml
defaultPodOptions:
  automountServiceAccountToken: true
  nodeSelector:
    proxy: "true"
  securityContext:
```

删 `nodeSelector:` 两行,保留前后 sibling:

```yaml
defaultPodOptions:
  automountServiceAccountToken: true
  securityContext:
```

- [ ] **Step 2: kustomization 加 components**

`apps/autosubs/kustomization.yaml` 末尾(resources 之后)追加:

```yaml
components:
  # Workload Profile proxy — scheduling injected via patch component
  - ../../infrastructure/components/workload-profile-proxy
```

- [ ] **Step 3: 本地构建断言(组件注入 + 未触碰红线)**

```bash
cd /home/zhao/clone/home-ops
kubectl kustomize apps/autosubs > /tmp/autosubs-built.yaml
yq '.spec.values.defaultPodOptions' /tmp/autosubs-built.yaml
# Expected: nodeSelector.proxy=="true" 且 automountServiceAccountToken/securityContext 保留
grep -c 'nodeSelector' apps/autosubs/helmrelease.yaml   # Expected: 0
grep -c '^namespace:' apps/autosubs/kustomization.yaml  # Expected: 0
git diff --name-only -- '*.sops.yaml'                   # Expected: 无输出
```

- [ ] **Step 4: commit + push(金丝雀批次 = Task1+2+3 三个 commit 一次推)**

```bash
git add apps/autosubs/helmrelease.yaml apps/autosubs/kustomization.yaml
git commit -m "feat(autosubs): wire Workload Profile proxy component (canary)"
git push origin main
```

- [ ] **Step 5: 集群金丝雀门禁(全过才进 Commit 2)**

```bash
flux get kustomizations | grep -cv True     # Expected: 1(表头)
kubectl -n flux-system logs deploy/kustomize-controller --since=10m | grep -c 'does not match sops'   # Expected: 0
kubectl -n autosubs get pods -o wide        # Running,节点与改前相同(proxy 节点)
kubectl -n glance get deploy                # 只剩 glance
kubectl -n flux-system get ocirepository glance-k8s   # NotFound
kubectl -n autosubs get deploy -o yaml | yq '.spec.template.spec.nodeSelector' -   # proxy: "true"
```

任一失败 → 停,按 systematic-debugging 排查,不得进批量。

---

### Task 4: 批量接线 — 18 个 proxy app

**Files:**

- Modify(删 defaultPodOptions.nodeSelector):`apps/{authelia,bark,gitea,glance,hapi-hub,iyuu,lanraragi,lldap,mdcng,moviepilot,neokikoeru,openlist,peerbanhelper,speedtest,syncthing,vaultwarden,whoami}/` 下的 `glance-helmrelease.yaml`(glance)与其余 app 的 `helmrelease.yaml`,外加 `apps/outline/helmrelease.yaml` —— 共 18 个文件
- Modify(加 components):对应 18 个 `apps/<app>/kustomization.yaml`

**Interfaces:**

- Consumes: Task 1 组件;Task 3 验证的接线模式。
- Produces: 全部 19 个 proxy app(含 autosubs)由组件注入调度。

明确不动的文件(执行者勿"顺手"):

- `apps/headlamp/helmrelease.yaml` — 用 nodeAffinity(非 nodeSelector),保持原样。
- `apps/iyuu/backup-cronjob.yaml` — 裸 CronJob 保留内联 nodeSelector+tolerations。
- `apps/glance/glance-k8s-helmrelease.yaml` — Task 2 已删。

- [ ] **Step 1: 逐 app 删内联 nodeSelector**

对下列 18 个文件删 `values.defaultPodOptions` 下的 `nodeSelector:` 子块 (`nodeSelector:` + `proxy: "true"` 两行,部分带行尾注释)。**不要动** defaultPodOptions 的其他 key、controllers 层级的任何字段。某文件若无内联 nodeSelector 则跳过并记录:

`apps/authelia/helmrelease.yaml` `apps/bark/helmrelease.yaml` `apps/gitea/helmrelease.yaml` `apps/glance/glance-helmrelease.yaml` `apps/hapi-hub/helmrelease.yaml` `apps/iyuu/helmrelease.yaml` `apps/lanraragi/helmrelease.yaml` `apps/lldap/helmrelease.yaml` `apps/mdcng/helmrelease.yaml` `apps/moviepilot/helmrelease.yaml` `apps/neokikoeru/helmrelease.yaml` `apps/openlist/helmrelease.yaml` `apps/outline/helmrelease.yaml` `apps/peerbanhelper/helmrelease.yaml` `apps/speedtest/helmrelease.yaml` `apps/syncthing/helmrelease.yaml` `apps/vaultwarden/helmrelease.yaml` `apps/whoami/helmrelease.yaml`

断言:

```bash
grep -rn 'proxy: "true"' apps --include='*helmrelease.yaml'
# Expected: 无输出
```

- [ ] **Step 2: 逐 app kustomization 加 components**

18 个 `kustomization.yaml` 末尾追加:

```yaml
components:
  # Workload Profile proxy — scheduling injected via patch component
  - ../../infrastructure/components/workload-profile-proxy
```

已有 components 块的文件(lanraragi 已含 authelia-forward-auth),把本组件 **追加进现有列表**(带注释行)。断言:

```bash
for app in authelia bark gitea glance hapi-hub iyuu lanraragi lldap mdcng moviepilot neokikoeru openlist peerbanhelper speedtest syncthing vaultwarden whoami; do
  grep -q 'workload-profile-proxy' apps/$app/kustomization.yaml || echo "MISSING $app"
done
# Expected: 无 MISSING 输出(outline 已在上面 18 文件清单里,一并断言:)
grep -q 'workload-profile-proxy' apps/outline/kustomization.yaml || echo "MISSING outline"
```

- [ ] **Step 3: 全量本地构建断言**

> **勘误(执行后补记,2026-08-24)**:本 plan 的 yq 断言写法在本机的 kislyuk yq(jq wrapper)上**对所有 app 假失败**——`.[]` 会按文档迭代映射值, `select(.kind==…)` 因而对字符串元素报 `Cannot index string`。修正后的可用写法是按文档流过滤:`yq 'select(.kind == "HelmRelease") | …'`(实测 sops 与非 sops 构建均通过);或直接用 python `yaml.safe_load_all` 断言(执行时实际采用)。下文同类 yq 命令同此勘误。

```bash
cd /home/zhao/clone/home-ops
for app in authelia bark gitea glance hapi-hub iyuu lanraragi lldap mdcng moviepilot neokikoeru openlist outline peerbanhelper speedtest syncthing vaultwarden whoami; do
  out=$(kubectl kustomize "apps/$app" 2>&1) || { echo "BUILD-FAIL $app"; continue; }
  echo "$out" | yq -e '.[] | select(.kind == "HelmRelease") | .spec.values.defaultPodOptions.nodeSelector.proxy == "true"' - >/dev/null \
    && echo "OK $app" || echo "SELECTOR-MISSING $app"
done
# Expected: 全 OK
git diff --name-only -- '*.sops.yaml'   # Expected: 无输出
```

---

### Task 5: 批量接线 — no-proxy ×3 + gpu ×2 + CONTEXT.md

**Files:**

- Modify: `apps/hath/helmrelease.yaml` `apps/lancache/helmrelease.yaml` `apps/qbittorrent-private/helmrelease.yaml`(删 nodeSelector + tolerations)
- Modify: `apps/immich/helmrelease.yaml` `apps/jellyfin/helmrelease.yaml`(删 nodeSelector)
- Modify: 上述 5 个 `apps/<app>/kustomization.yaml`(加 components)
- Modify: `CONTEXT.md`(Workload Profile 词条)

**Interfaces:**

- Consumes: Task 1 的 no-proxy / gpu 组件。

- [ ] **Step 1: no-proxy 三家删内联块**

三个文件里删除 defaultPodOptions 下的:

```yaml
nodeSelector:
  proxy: "false"
tolerations:
  - key: proxy
    operator: Equal
    value: "false"
    effect: NoSchedule
```

**保留** `hostNetwork: true`(hath、qbittorrent-private 有;lancache 没有)。

```bash
grep -rn 'proxy: "false"' apps/hath apps/lancache apps/qbittorrent-private --include='*.yaml'
# Expected: 无输出(勘误:iyuu cronjob 实际用的是 proxy "false" no-proxy 内联,
# 但 grep 范围限定在三个 no-proxy 目录所以断言不受影响;iyuu CronJob 本就按设计保留内联)
```

- [ ] **Step 2: gpu 两家删内联 nodeSelector**

`apps/immich/helmrelease.yaml` 删:

```yaml
nodeSelector:
  gpu: "true" # cp-1; ML needs the P4
```

`apps/jellyfin/helmrelease.yaml` 删:

```yaml
nodeSelector:
  gpu: "true" # cp-1, the only GPU node
```

**保留** jellyfin 的 securityContext(fsGroup 块)。

```bash
grep -rn 'gpu: "true"' apps/immich apps/jellyfin
# Expected: 无输出
```

- [ ] **Step 3: 五个 kustomization 加 components**

hath/lancache/qbittorrent-private 追加:

```yaml
components:
  # Workload Profile no-proxy — scheduling injected via patch component
  - ../../infrastructure/components/workload-profile-no-proxy
```

immich/jellyfin 追加:

```yaml
components:
  # Workload Profile GPU — scheduling injected via patch component
  - ../../infrastructure/components/workload-profile-gpu
```

- [ ] **Step 4: 全量本地构建断言**

```bash
for app in hath lancache qbittorrent-private; do
  kubectl kustomize "apps/$app" | yq -e '.[] | select(.kind == "HelmRelease") | .spec.values.defaultPodOptions.nodeSelector.proxy == "false" and (.spec.values.defaultPodOptions.tolerations | length == 1)' - >/dev/null && echo "OK $app" || echo "FAIL $app"
done
kubectl kustomize apps/hath | yq '.[] | select(.kind=="HelmRelease") | .spec.values.defaultPodOptions.hostNetwork' -   # Expected: true
kubectl kustomize apps/qbittorrent-private | yq '.[] | select(.kind=="HelmRelease") | .spec.values.defaultPodOptions.hostNetwork' -   # Expected: true
for app in immich jellyfin; do
  kubectl kustomize "apps/$app" | yq -e '.[] | select(.kind == "HelmRelease") | .spec.values.defaultPodOptions.nodeSelector.gpu == "true"' - >/dev/null && echo "OK $app" || echo "FAIL $app"
done
# Expected: 全 OK,hostNetwork 均 true(SM 保留 sibling)
```

- [ ] **Step 5: CONTEXT.md 词条补实现说明**

`CONTEXT.md` 的 **Workload Profile** 词条(约 13 行处)末尾追加:

```markdown
- Implementation: three Kustomize components `infrastructure/components/workload-profile-*` patch `spec.values.defaultPodOptions` directly (no ConfigMap / kustomization `namespace:` — kept SOPS-compatible after the 2026-08-21 incident; see spec 2026-08-22).
```

- [ ] **Step 6: Commit 2 汇总提交**

```bash
cd /home/zhao/clone/home-ops
prettier --write .
git add -A
git commit -m "feat(scheduling): wire all apps to Workload Profile components (batch)

Commit 2 of 2: 18×proxy + 3×no-proxy + 2×gpu inline
nodeSelector/tolerations removed from HelmReleases. iyuu cronjob and
headlamp affinity stay inline by design. CONTEXT.md names the seam."
```

---

### Task 6: Commit 2 上线验证(终态门禁)

**Files:** 无(只读验证)。

- [ ] **Step 1: 推送**

```bash
git push origin main
```

- [ ] **Step 2: 集群门禁**

```bash
flux get kustomizations | grep -cv True          # Expected: 1(表头)
kubectl -n flux-system logs deploy/kustomize-controller --since=15m | grep -c 'does not match sops'   # Expected: 0
kubectl -n jellyfin get pods -o wide             # 滚动完成,仍在 GPU 节点 cp-1
kubectl -n hath get pods -o wide                 # 仍 no-proxy 节点
flux get helmreleases -A | grep -cv True         # Expected: 1(表头)
```

- [ ] **Step 3: 收尾**

全部通过后:

- `git log --oneline -6` 确认提交链(组件 → glance-k8s 删除 → 金丝雀 → 批量)。
- 更新记忆 `kustomize-namespace-breaks-sops.md`:追加一行"Workload Profile 已于 2026-08-23 以 patch 直写组件方式回归(不依赖 namespace:/ConfigMap)"。
- 向用户汇报验证结果摘要。
