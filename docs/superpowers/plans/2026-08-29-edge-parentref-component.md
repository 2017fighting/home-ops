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

- [x] **Step 1(基线)**:对 24 个构建目标逐个 `kustomize build` 存 `/tmp/edge-baseline/<name>.yaml`。
- [x] **Step 2(写 component)**:spec 中的 SMP patch 文件(头注释含例外模型与用法)。
- [x] **Step 3(批量改造)**:python 脚本逐文件:route 删 `spec.parentRefs` 三行块;kustomization 在 components 列表(或新建节)加 `- ../../infrastructure/components/edge-parentref`(infra 两条路径相应 `../components/...`)。
- [x] **Step 4(等价验证)**:重建 24 个构建 → python yaml 对象相等比对 → 全绿;任一 diff 打印路径差异停查。
- [x] **Step 5(文档同步)**:CONTEXT.md 增 "Edge ParentRef" 词条(归 GitOps registration 节后或独立;指向 component,记例外模型);add-app skill 的 HTTPRoute 步骤改为"不写 parentRefs,components 加 edge-parentref 行"。
- [x] **Step 6:** `prettier --check .` → Commit EP-1:`refactor(edge-parentref): one component owns the edge identity for all 24 routes`(HAPI 署名)→ 推送。

### Task 2: 集群侧验证(用户侧,事后抽验)

- [x] `flux get kustomizations | grep -v True || echo ALL-GREEN`(26 个受影响 KS 重渲染后全绿)
- [x] 抽查 live route 的 parentRefs 仍在:`kubectl -n whoami get httproute whoami -o jsonpath='{.spec.parentRefs}'`
- [x] 抽查 attachment 未断:`kubectl -n whoami get httproute whoami -o jsonpath='{.status.parents[*].conditions[?(@.type=="Accepted")].status}'` = `True`;再抽 1-2 个重度用户(gitea/authelia)
- [x] HTTPS 冒烟(①②③ 全绿 + Accepted=True 覆盖;用户侧浏览器即视):任一 `https://<app>.example.com` 可达

### 实测勘误(2026-08-29 实施轮)

1. **components 缩进假设错(返工)**:批量脚本按 4 空格缩进追加 component 行,实际既有条目是 2 空格;且插入点落在块首注释前 → yaml 语法破损,pi-lens 拦截 → 回滚全部 kustomization.yaml 重跑修正版(2 空格、插入块尾、容纳块内注释)。零 commit 污染。
2. **zsh 无分词再次咬验证命令**:③ 的 `set -- $r` 循环拆参失败(与 password-mirror M5 ① 同坑)。集群侧验证命令一律显式展开,不用循环。
3. **等价验证范式成立**:24/24 kustomize build 对象级相等(基线在改造前存档);prettier 后复验仍是 24/24。
4. **live parentRefs 含 group/kind**:component patch 写回后 API 端归一化补出 `group`/`kind` 字段,与原手写(省略)语义相同。

### 回滚

- `git revert` 单 commit;route 恢复块、kustomization 恢复原样,无状态面。
