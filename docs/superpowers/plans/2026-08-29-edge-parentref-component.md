# Edge ParentRef Component Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 24 处 HTTPRoute 的同构 parentRefs 块收敛为 `infrastructure/components/edge-parentref`(每处一行 components 引用换 4 行重复);本地全量语义等价验证后单 commit 上线。spec:`docs/superpowers/specs/2026-08-29-edge-parentref-component-design.md`。

**Architecture:** SMP patch target `kind: HTTPRoute`(workload-profile 同形态)写入 `{name: traefik, namespace: networking, sectionName: websecure}`;route 文件删块、kustomization 加行;基线 build → 改造 build → yaml 对象级等价比对。

**Tech Stack:** kustomize component / python yaml 比对 / Flux。

## Global Constraints

- 等价比对是判决:26 个构建产物全部语义等价才允许 commit;不等 ⇒ 停查原因。
- hostnames / rules / filters / 头注释不动;只删 parentRefs 块、只加 component 行。
- formatter = prettier;保留 `---` 头;HAPI 署名。

---

### Task 1: 基线 + component + 批量改造 + 等价验证(单 commit 前的全部工作)

**Files:**

- Create: `infrastructure/components/edge-parentref/kustomization.yaml`
- Edit: 22 个 `apps/*/httproute.yaml`(删 parentRefs 块)+ 22 个 `apps/*/kustomization.yaml`(加 component 行)+ `infrastructure/flux-webhook/{httproute,kustomization}.yaml` + `infrastructure/monitoring/{httproute,kustomization}.yaml` + `CONTEXT.md` + `.agents/skills/add-app/SKILL.md`

- [ ] **Step 1(基线)**:对 24 个构建目标逐个 `kustomize build` 存 `/tmp/edge-baseline/<name>.yaml`。
- [ ] **Step 2(写 component)**:spec 中的 SMP patch 文件(头注释含例外模型与用法)。
- [ ] **Step 3(批量改造)**:python 脚本逐文件:route 删 `spec.parentRefs` 三行块;kustomization 在 components 列表(或新建节)加 `- ../../infrastructure/components/edge-parentref`(infra 两条路径相应 `../components/...`)。
- [ ] **Step 4(等价验证)**:重建 24 个构建 → python yaml 对象相等比对 → 全绿;任一 diff 打印路径差异停查。
- [ ] **Step 5(文档同步)**:CONTEXT.md 增 "Edge ParentRef" 词条(归 GitOps registration 节后或独立;指向 component,记例外模型);add-app skill 的 HTTPRoute 步骤改为"不写 parentRefs,components 加 edge-parentref 行"。
- [ ] **Step 6:** `prettier --check .` → Commit EP-1:`refactor(edge-parentref): one component owns the edge identity for all 24 routes`(HAPI 署名)→ 推送。

### Task 2: 集群侧验证(用户侧,事后抽验)

- [ ] `flux get kustomizations | grep -v True || echo ALL-GREEN`(26 个受影响 KS 重渲染后全绿)
- [ ] 抽查 live route 的 parentRefs 仍在:`kubectl -n whoami get httproute whoami -o jsonpath='{.spec.parentRefs}'`
- [ ] 抽查 attachment 未断:`kubectl -n whoami get httproute whoami -o jsonpath='{.status.parents[*].conditions[?(@.type=="Accepted")].status}'` = `True`;再抽 1-2 个重度用户(gitea/authelia)
- [ ] HTTPS 冒烟:任一 `https://<app>.example.com` 可达

### 回滚

- `git revert` 单 commit;route 恢复块、kustomization 恢复原样,无状态面。
