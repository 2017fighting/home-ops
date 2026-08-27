# App Registry(ResourceSet)Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 把 `clusters/home/main.yaml` 的 25 个 app Flux Kustomization 收敛为一个 `ResourceSet`(`clusters/home/app-registry.yaml`),注册接口从 ~23 行粘贴块缩为一行输入;main.yaml 缩为 infra pivot。

**Architecture:** flux-operator 直接 reconcile `ResourceSet`(无需改 FluxInstance —— components enum 无 resourceset-controller,operator 本体就是 reconciler)。模板 `<< inputs.x >>` 语法 + slim-sprig 过滤器;`dependsOn: << inputs.deps | toJson >>`;decryption 恒渲染(无 SOPS 文件的 app 为 no-op,消灭"行漏标 sops → 密文原样 apply"这一 2026-08-21 同类事故的可达性)。上线采用 **adopt-then-prune**:每阶段两 commit —— 先加行(operator 对同名 KS 做 in-place 收养),后删块(root prune 变 no-op)。spec:`docs/superpowers/specs/2026-08-27-app-registry-resourceset-design.md`。

**Tech Stack:** flux-operator ResourceSet / Flux kustomize-controller / kubectl / flux CLI。

## Global Constraints

- **顺序不可换**:Task 1-2(A)→ Task 3(B)→ Task 4(C)→ Task 5(D)。每阶段的验证不过就不进下一阶段。
- **Commit B 与 D 推送前必须完成各自的前置收养验证**(prune 竞态防护,spec「上线」节)。
- 绝不改动任何 `*.sops.yaml`、不给任何 `apps/*/kustomization.yaml` 加 `namespace:`(2026-08-21 事故记忆:`kustomize-namespace-breaks-sops`)。
- formatter 是 **prettier**(`prettier --write .`),不是 yamlfmt;保留文件头 `---` 与 `#` 头注释块。
- Commit message 尾部加 HAPI 署名:`via [HAPI](https://hapi.run)` + 空行 + `Co-Authored-By: HAPI <noreply@hapi.run>`(见既有 git log)。
- registry 行序:字母序;行 schema 恒 `{name, path, deps}`,不加字段。
- 所有 kubectl/flux 命令是**变更验证类**:按 plan 逐条执行,不额外 reconcile。

---

### Task 1: Commit A — app-registry.yaml(仅 whoami 行)

**Files:**

- Create: `clusters/home/app-registry.yaml`

**Interfaces:**

- Produces: `flux-system/app-registry` ResourceSet,渲染 whoami 的 Kustomization(与 main.yaml 中现有块同名同 namespace —— in-place 收养)。
- 行 schema:`{name, path, deps}`,模板持有 interval/retryInterval/timeout/prune/wait/sourceRef/decryption 全部常量。

- [ ] **Step 1: 写文件**(头注释按 repo 惯例;模板常量逐字对齐现有块:1h / 10s / 5m / true / true / flux-system)

```yaml
---
# App Registry (CONTEXT.md): every registered app is ONE input row; the
# shared template below owns all reconciliation constants + SOPS config.
# Adding an app = adding a row here (see add-app skill). Rows are
# alphabetical; topology lives ONLY in deps (no profile grouping).
#
# Rendered by flux-operator (ResourceSet is operator-reconciled — no
# FluxInstance change). Adoption model: rendered Kustomizations reuse the
# names/namespaces of the hand-written blocks being retired, so the
# cutover is adopt-then-prune in paired commits (spec: docs/superpowers/
# specs/2026-08-27-app-registry-resourceset-design.md).
#
# decryption renders UNCONDITIONALLY: a no-op for apps with no *.sops.yaml
# (nothing matches => nothing decrypted), and it makes the "row forgot the
# sops flag" failure mode unrepresentable. Every app requires the shared
# flux-system/sops-age Secret to exist.
apiVersion: fluxcd.controlplane.io/v1
kind: ResourceSet
metadata:
  name: app-registry
  namespace: flux-system
spec:
  inputs:
    # canary row — stateless, single dep; the fleet joins in Commit C
    - name: whoami
      path: apps/whoami
      deps:
        - name: traefik
  resources:
    - apiVersion: kustomize.toolkit.fluxcd.io/v1
      kind: Kustomization
      metadata:
        name: << inputs.name >>
        namespace: flux-system
      spec:
        path: ./<< inputs.path >>
        sourceRef:
          kind: GitRepository
          name: flux-system
        interval: 1h
        retryInterval: 10s
        timeout: 5m
        prune: true
        wait: true
        dependsOn: << inputs.deps | toJson >>
        decryption:
          provider: sops
          secretRef:
            name: sops-age
```

- [ ] **Step 2:** `prettier --check clusters/home/app-registry.yaml`(不过则 `--write`)。
- [ ] **Step 3:** Commit A:`feat(app-registry): ResourceSet canary — adopt whoami KS`(HAPI 署名)。推送(webhook 即触发 root reconcile)。

### Task 2: 验证 A — 收养语义(阻断点)

- [ ] **Step 1:** `kubectl -n flux-system get resourceset app-registry -o jsonpath='{.status.conditions}'` → Ready。
- [ ] **Step 2:** `flux get kustomizations` → whoami 仍 Ready;`kubectl -n whoami get pods` → pod 不动(不滚动)。
- [ ] **Step 3:** `kubectl -n flux-system get kustomization whoami -o jsonpath='{.metadata.labels}'` —— 记录 root 标签 `kustomize.toolkit.fluxcd.io/name: flux-system` 是否被 operator apply 抹掉。**这个观察决定 Task 3 走主路径还是 fallback。**
- [ ] **Step 4:** `kubectl -n flux-system get kustomization whoami -o jsonpath='{.spec}'` → 与 main.yaml 中 whoami 块逐字段等价(path/sourceRef/interval/retryInterval/timeout/prune/wait/dependsOn)。

### Task 3: Commit B — 删 whoami 块(GO/NO-GO)

**Files:**

- Edit: `clusters/home/main.yaml`(仅删 whoami 的 Kustomization 块及其头注释)

- [ ] **Step 1(仅当 Task 2 Step 3 显示标签已被抹掉):** 删块 → Commit B:`refactor(app-registry): retire whoami block — prune disarmed by adoption`(HAPI 署名)→ 推送。
- [ ] **Step 2:** root sync 后 `flux get kustomizations` → **whoami 仍在且 Ready**(prune no-op 证实)。`kubectl -n whoami get pods` 不动。
- [ ] **Step 3(若 Task 2 Step 3 显示标签仍在):** **不推 B**。改走 fallback:模板 `metadata.annotations` 加 `kustomize.toolkit.fluxcd.io/prune: disabled`,作为新 commit 推入,重复 Task 2;确认后注解已恒定解除 root prune,再推 B。fallback 代价(记入文件头注释):未来从 registry 删行需手动 `flux delete kustomization <app> -n flux-system`。
- [ ] **Step 4:** 若最坏情况发生(B 后 whoami KS 被 prune 又由 operator 重建,pod 重启一次):证实 fallback 必要性 → revert B → 加注解 → 重走。**在批量阶段绝不允许未验证的 prune。**

### Task 4: Commit C — inputs 扩到 25 行(批量收养)

> **实测勘误后**:模板已含 `prune: disabled` 注解(2026-08-27 whoami 金丝雀:标签重写不解陃 prune,inventory 驱动)。C 的验证必须包含注解存在性检查;D 推送前现场复核。

**Files:**

- Edit: `clusters/home/app-registry.yaml`(inputs 替换为下方全表)

- [ ] **Step 1:** 用授权表(spec「授权输入表」,已二次核对)替换 inputs;行序字母序;deps 逐字抄表,勿凭记忆。全表:

```yaml
inputs:
  - name: authelia
    path: apps/authelia
    deps:
      - name: infra-database-cluster
      - name: traefik-config
  - name: autosubs
    path: apps/autosubs
    deps:
      - name: storage
      - name: gpu-operator
      - name: jellyfin
  - name: bark
    path: apps/bark
    deps:
      - name: traefik
  - name: gitea
    path: apps/gitea
    deps:
      - name: infra-database-cluster
      - name: traefik
  - name: glance
    path: apps/glance
    deps:
      - name: traefik
  - name: hapi-hub
    path: apps/hapi-hub
    deps:
      - name: infra-database-cluster
      - name: traefik
  - name: hath
    path: apps/hath
    deps:
      - name: storage
  - name: headlamp
    path: apps/headlamp
    deps:
      - name: traefik
  - name: immich
    path: apps/immich
    deps:
      - name: gpu-operator
      - name: infra-database-cluster
      - name: traefik
  - name: iyuu
    path: apps/iyuu
    deps:
      - name: traefik
      - name: qbittorrent-private
  - name: jellyfin
    path: apps/jellyfin
    deps:
      - name: gpu-operator
      - name: infra-database-cluster
      - name: storage
      - name: traefik
  - name: lancache
    path: apps/lancache
    deps:
      - name: storage
  - name: lanraragi
    path: apps/lanraragi
    deps:
      - name: traefik
      - name: authelia
  - name: lldap
    path: apps/lldap
    deps:
      - name: infra-database-cluster
      - name: traefik
  - name: mdcng
    path: apps/mdcng
    deps:
      - name: traefik
      - name: authelia
      - name: storage
  - name: moviepilot
    path: apps/moviepilot
    deps:
      - name: traefik
      - name: qbittorrent-private
      - name: jellyfin
  - name: neokikoeru
    path: apps/neokikoeru
    deps:
      - name: traefik
  - name: openlist
    path: apps/openlist
    deps:
      - name: infra-database-cluster
      - name: traefik
  - name: outline
    path: apps/outline
    deps:
      - name: infra-database-cluster
      - name: traefik
      - name: authelia
  - name: peerbanhelper
    path: apps/peerbanhelper
    deps:
      - name: infra-database-cluster
      - name: traefik
      - name: qbittorrent-private
  - name: qbittorrent-private
    path: apps/qbittorrent-private
    deps:
      - name: traefik
      - name: storage
  - name: speedtest
    path: apps/speedtest
    deps:
      - name: traefik
  - name: syncthing
    path: apps/syncthing
    deps:
      - name: traefik
      - name: authelia
  - name: vaultwarden
    path: apps/vaultwarden
    deps:
      - name: infra-database-cluster
      - name: traefik
  - name: whoami
    path: apps/whoami
    deps:
      - name: traefik
```

- [ ] **Step 2:** `prettier --check` → Commit C:`feat(app-registry): adopt remaining 24 app Kustomizations`(HAPI 署名)→ 推送。
- [ ] **Step 3:** `flux get kustomizations` → 25 个 app KS 全 Ready。抽查 jellyfin / hath / authelia 三个的 `.spec`(GPU 依赖、单 storage 依赖、traefik-config 依赖各代表一类)与 main.yaml 块等价。
- [ ] **Step 4:** `kubectl -n flux-system logs deploy/kustomize-controller --since=15m | grep -c 'does not match sops'` = **0**(20 个 sops app 的恒渲染解密路径;沿袭 2026-08-22 检查)。
- [ ] **Step 5:** 抽查 `kubectl -n vaultwarden get pods` 等 2-3 个 —— 不滚动(spec 等价 ⇒ 无 pod template 变化)。
- [ ] **Step 6:** 抽查注解已盖到活对象:`kubectl -n flux-system get kustomization <app> -o jsonpath='{.metadata.annotations.kustomize\.toolkit\.fluxcd\.io/prune}'` = `disabled`(2-3 个)。
- [ ] **Step 7:** **立即推进 Task 5**(C..D 双写窗口保持分钟级;D 推送前重跑本检查 —— root 每小时 tick 可能瞬时抹掉注解,operator ≤5m 恢复)。

### Task 5: Commit D — 删 24 块 + 文档收口

**Files:**

- Edit: `clusters/home/main.yaml`(删 24 个 app 块;头注释改写为 infra pivot,加一行指向 app-registry)
- Edit: `.agents/skills/add-app/SKILL.md`(注册步骤:main.yaml 粘贴块 → app-registry.yaml 加一行)
- Edit: `CLAUDE.md`(repo layout 行:`clusters/<name>/` 描述改为 flux root sync + infra pivot + app registry)
- Edit: `.agents/instructions/sorting.instructions.md`(Flux Kustomization 节改为 registry 行序惯例;infra 块手写规范保留)

- [ ] **Step 1:** 删 24 个 app 块(whoami 已在 B 删)。main.yaml 头部:拓扑图保留,顶部注释加 `App registration lives in clusters/home/app-registry.yaml (ResourceSet; CONTEXT.md "App Registry") — adding an app adds a row there, not a block here.`
- [ ] **Step 2:** 四个文档按 Files 列表同步改;add-app skill 的验证步骤加一条:渲染后 `flux get kustomizations` 出现新 KS 且 Ready。
- [ ] **Step 3:** `prettier --check .` → Commit D:`refactor(app-registry): retire app blocks from main.yaml; docs point at the registry`(HAPI 署名)→ 推送。
- [ ] **Step 4:** root sync 后:`flux get kustomizations` 全 Ready、25 个 app KS 一个不少;grep sops = 0;`wc -l clusters/home/main.yaml` ≈ 480(19 infra 块 + 头注释)。
- [ ] **Step 5:** 收尾记录:`git log --oneline -4` 确认 A/B/C/D 四 commit;spec 状态改「已实施」+ 落地日期。

### 回滚(任一阶段失败)

- 单 commit `git revert`;B/D 的 revert 恢复块 → root 重新收养同名 KS,与正向对称。
- fallback 注解路径见 Task 3 Step 3/4。
