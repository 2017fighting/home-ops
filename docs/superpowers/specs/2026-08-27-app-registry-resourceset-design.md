---
# App Registry — flux-operator ResourceSet 渲染 app Kustomization(2026-08-27)
#
# 设计文档:把 clusters/home/main.yaml 里 25 个 app Flux Kustomization 收敛为
# 一个 ResourceSet(app registry),注册接口从 ~23 行粘贴块缩为 1 行输入。
# 本文件是 spec;实施计划见 docs/superpowers/plans/2026-08-27-app-registry-resourceset.md。
# 架构评审结论(candidate 1,Strong):main.yaml 的接口≈实现 —— 浅模块。
---

# App Registry:ResourceSet 渲染 app Kustomization

**日期**:2026-08-27 **状态**:已实施(2026-08-28,A/B/C/D 四阶段全部落地;勘误节记录金丝雀实证) **背景**:`clusters/home/main.yaml` 1055 行、45 个 Kustomization 块(25 app + 19 infra + gateway-api-crds),每个 app 块 ~23 行,仅 `name / path / dependsOn` 实际变化(interval/retryInterval/timeout/prune/wait/sourceRef 全部一致:1h / 10s / 5m / true / true / flux-system)。唯一 timeout 离群(15m)在 infra 侧。app 注册接口≈实现,是粘贴驱动 + 靠 `.agents/instructions/sorting.instructions.md` 与 add-app skill 人工保持一致 —— 浅模块,接口应缩为一行数据。

## 目标

app 注册 = 在 `clusters/home/app-registry.yaml` 的 `inputs` 里加一行 `{name, path, deps}`。渲染、默认值、解密配置全部收进一个模板。`main.yaml` 缩为 infra pivot(19 块 + 拓扑图),app 增删不再触碰。

## 关键事实(已核实)

- **无需改 FluxInstance**:flux-operator 自己 reconcile `ResourceSet`(`fluxcd.controlplane.io/v1`;FluxInstance components enum 里根本没有 resourceset-controller 这一项)。operator 已经由 HelmRelease 管理(chart `semver: *`)。
- **模板语法是 `<< inputs.x >>` + slim-sprig 过滤器**(quote / int / toYaml / toJson / nindent / default …),**没有 if 条件** —— 可选块只能靠"无条件渲染"消除。
- **prune 竞态**:ResourceSet CR 由 root sync(`sync.path: clusters/home`)应用;同一轮 root reconcile 里,kustomize-controller 的 prune 可能先于 operator 的异步渲染执行 —— 若直接删块+加 registry 同 commit,旧 KS 被 prune → finalizer 清掉该 app 全部资源(namespace 级联,含 fenio PVC)→ operator 再重建 —— 对有状态 app 是真实数据风险。

## 设计

### App Registry 文件

`clusters/home/app-registry.yaml` — 一个 ResourceSet,落在 root sync 路径内(目录内新 yaml 自动被 root KS 应用,与 main.yaml 同机制):

```yaml
---
# App Registry (CONTEXT.md): 每个已注册 app 一行输入,共享一个 Kustomization 模板。
# 加 app = 加一行;渲染/默认值/解密配置都在模板里,行里不放。
# 行 schema: {name, path, deps} — 三件事。deps 为对象列表,无依赖写 []。
apiVersion: fluxcd.controlplane.io/v1
kind: ResourceSet
metadata:
  name: app-registry
  namespace: flux-system
spec:
  inputs:
    # —— 字母序;拓扑信息只活在 deps 里,不做分组 ——
    - name: authelia
      path: apps/authelia
      deps:
        - name: infra-database-cluster
        - name: traefik-config
    # … 25 行,见下方授权表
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

### 设计决策(评审轮已定)

1. **decryption 无条件渲染**(模板语言无条件分支,这是正路而非妥协):无 SOPS 文件的 app 解密是 no-op(Flux 只对匹配 `*.sops.yaml` 的文件解密),换来的是"行里漏标 sops → 密文被原样 apply"这一 2026-08-21 同类事故**变得不可表达**。代价:25 个 app 都要求 `sops-age` Secret 存在(本就全集群共享,非新增依赖)。
2. **行 = `{name, path, deps}`**,字母序。不做 dependency profiles(YAGNI,显式优于间接);不按 Workload Profile 分组(那会把 `components:` 行的职责复制进 registry —— locality 违例)。
3. **只迁 25 个 app 块**。19 个 infra 块各有个性(upstream sourceRef、15m timeout、拓扑图),留在 `main.yaml`。
4. **`dependsOn: << inputs.deps | toJson >>`**:行内 deps 为 `- name: X` 对象列表,toJson 输出 JSON flow style(YAML 合法);空列表输出 `[]`(CRD 允许空数组)。实测确认在金丝雀阶段完成(whoami 行覆盖 `[]`?否 —— 见授权表,whoami 有 traefik 依赖;**空 deps 路径本 fleet 不存在**,25 行都有 deps,该分支天然不被行使)。
5. **验证移到 seam**(放弃本地 `flux build kustomization <app>` 的逐 app 渲染):registry 行数极少、schema 由 yaml-language-server 校验(既有惯例),运行态靠 `flux get kustomizations` + 金丝雀。深模块的接口就是测试面。

### 授权输入表(25 行,从 main.yaml 逐块提取,已二次核对)

| app                 | deps                                                   |
| ------------------- | ------------------------------------------------------ |
| authelia            | infra-database-cluster, traefik-config                 |
| autosubs            | storage, gpu-operator, jellyfin                        |
| bark                | traefik                                                |
| gitea               | infra-database-cluster, traefik                        |
| glance              | traefik                                                |
| hapi-hub            | infra-database-cluster, traefik                        |
| hath                | storage                                                |
| headlamp            | traefik                                                |
| immich              | gpu-operator, infra-database-cluster, traefik          |
| iyuu                | traefik, qbittorrent-private                           |
| jellyfin            | gpu-operator, infra-database-cluster, storage, traefik |
| lancache            | storage                                                |
| lanraragi           | traefik, authelia                                      |
| lldap               | infra-database-cluster, traefik                        |
| mdcng               | traefik, authelia, storage                             |
| moviepilot          | traefik, qbittorrent-private, jellyfin                 |
| neokikoeru          | traefik                                                |
| openlist            | infra-database-cluster, traefik                        |
| outline             | infra-database-cluster, traefik, authelia              |
| peerbanhelper       | infra-database-cluster, traefik, qbittorrent-private   |
| qbittorrent-private | traefik, storage                                       |
| speedtest           | traefik                                                |
| syncthing           | traefik, authelia                                      |
| vaultwarden         | infra-database-cluster, traefik                        |
| whoami              | traefik                                                |

## 上线:adopt-then-prune,两 commit 一阶段

核心安全属性:**prune 永远不打在未被收养的 KS 上**。

- **Commit A(金丝雀,whoami)**:新建 `app-registry.yaml`,inputs 仅 whoami 一行。operator 渲染出同名 KS —— 对既有对象做 in-place 更新(收养)。main.yaml 不动。
- **验证 A**:ResourceSet Ready;whoami KS 仍 Ready、pod 不动;**检查收养语义**:`kubectl -n flux-system get kustomization whoami -o jsonpath='{.metadata.labels}'` —— root 的 `kustomize.toolkit.fluxcd.io/name: flux-system` 标签是否被 operator 的 apply 抹掉。
- **Commit B**:仅从 main.yaml 删 whoami 块。
- **验证 B(GO/NO-GO)**:root sync 后 whoami KS **必须仍在**(prune 未删)。若标签在 A 后仍在而 prune 触发(最坏:whoami KS 删→重建,pod 重启一次,零状态损失)→ **停**,启用 fallback:模板给渲染 KS 加 `kustomize.toolkit.fluxcd.io/prune: disabled` 注解(root pruner 对带此注解的对象跳过删除),revert B 重走。fallback 的代价:未来从 registry 删行时需手动 `flux delete kustomization <app>`(记入 runbook 注释)。
- **Commit C(批量收养)**:inputs 扩到 25 行。C 验证通过后**尽快**推 D —— C..D 窗口内 root 与 operator 双写同一批对象(churn 无害但无谓)。
- **验证 C**:25 个 KS 全 Ready;抽查 2-3 个 spec 等价(interval/timeout/decryption);`kubectl -n flux-system logs deploy/kustomize-controller --since=15m | grep -c 'does not match sops'` = **0**(20 个 sops app 的无条件解密路径,沿袭 2026-08-22 验证惯例);app pod 不应滚动(spec 等价)。
- **Commit D(收尾)**:main.yaml 删 24 个 app 块 + 头部注释改写(infra pivot,指向 registry);**同 commit 更新文档**:add-app skill(注册步骤改为"加一行")、CLAUDE.md repo layout 行、sorting.instructions.md 的 Flux Kustomization 节(改为 registry 行序惯例)。CONTEXT.md 词条已提前落(2026-08-27)。
- **验证 D**:root sync 后 `flux get kustomizations` 全 Ready;25 个 KS 一个不少;grep sops = 0;`wc -l clusters/home/main.yaml` ≈ 480。

## 实测勘误(2026-08-27,金丝雀 B 轮)

1. **主路径被证伪**:operator 收养确实抹掉了 root 的归属标签,但 root prune 是 **inventory 驱动**的 —— 不看标签,只看「旧 inventory 有、新 build 没有」。whoami KS 在 B 被删,finalizer 清掉其应用资源(namespace 幸存:它带着 `kustomize.toolkit.fluxcd.io/prune: disabled` 标签 —— 同一机制在删除路径生效的直接证据)。
2. **fallback 注解升级为主机制**:模板给每个渲染 KS 盖 `kustomize.toolkit.fluxcd.io/prune: disabled`,pruner 删前检查活对象上的 marker。代价:从 registry 删行不再自动 GC —— 手动 `flux delete kustomization <app> -n flux-system`(已记入文件头 runbook)。
3. **operator 不及时自愈**:无 spec 变更时,被外部删除的渲染对象不会立即重建(whoami KS 在事后某个时刻被重建 —— 观测窗口内无自愈,机制不明;可能是 operator 重启或长退避)。补 `fluxcd.controlplane.io/reconcileEvery: "5m"` 使重渲染确定性有界。
4. **二轮金丝雀 = speedtest**:whoami 已被移出 root inventory,无法再复现「prune 遇到带 marker 的活对象」;speedtest 仍在 inventory 中,是 D 阶段场景的真实预演。
5. **C..D 窗口的 tick 风险**:root 每小时 tick 重应用块版本可能瞬时抹掉注解,operator ≤5m 内恢复。D 推送前必须现场复核注解存在,且 C..D 窗口保持分钟级。

## 风险与回滚

- **prune/finalizer 级联**是唯一严重风险,已由 adopt-then-prune + 金丝雀 + fallback 注解三层覆盖;金丝雀选 **whoami**(无状态、无 SOPS、单依赖)—— 最坏情况是一次 pod 重启,而它实证回答"标签是否被抹掉"这个全批量依赖的问题。(评审时初选 openlist 以覆盖 sops+双依赖路径;后修正:sops 路径在批量 C 的 grep=0 检查里对全部 20 个 app 验证,金丝雀应专注唯一真正的未知数。)
- **C..D 双写窗口**:分钟级,两控制器写等价 spec;无字段冲突路径(同一最终状态)。
- **回滚**:每 commit 独立 `git revert`(repo 已验证机制:49ba22e、c47d218)。revert B/D 恢复块 → root 重新收养,对称安全。
- **ResourceSet 模板首次实渲染**:语法事实(<<>> / toJson)来自 gitops-knowledge 技能内置参考;若 operator 实际渲染行为与参考有出入,金丝雀 A 即暴露,回滚成本 = 删一个新文件。

## 明确不做

- 不迁移 19 个 infra 块,不动 gateway-api-crds。
- 不做 dependency profiles / 按 profile 分组。
- 不做条件渲染、不给行加 sops 布尔(decryption 恒渲染)。
- 不引入 ResourceSetInputProvider(preview/fleet 场景,这里用不上)。
- 不动 app 目录本身、不动任何 `*.sops.yaml`。
- 不改 root sync(`sync.path: clusters/home` 原样 —— registry 文件自动入列)。
