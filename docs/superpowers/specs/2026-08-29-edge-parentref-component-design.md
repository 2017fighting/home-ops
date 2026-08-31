---
# Edge ParentRef Component — HTTPRoute 边缘身份单点化(2026-08-29)
#
# 设计文档:把 24 处 HTTPRoute 逐字同构的 parentRefs 块(traefik/networking/
# websecure)收敛为一个 kustomize component;边缘拓扑变更从"改 24 个文件"
# 变为"改 1 个文件"。评审 candidate 4(Speculative —— 事实核查后降险:
# 重复面 24 处同构,机制已两次生产实证且本地 kustomize build 可全量验证)。
# 实施计划见 docs/superpowers/plans/2026-08-29-edge-parentref-component.md。
---

# Edge ParentRef Component:parentRefs 归 component 所有

**日期**:2026-08-29 **状态**:已实施(同日单 commit 落地;本地全量等价验证 + 集群抽验) **背景**:22 个 app route + flux-webhook + monitoring 共 24 处 HTTPRoute 的 `spec.parentRefs` 逐字同构(`{name: traefik, namespace: networking, sectionName: websecure}`),零变体零例外。gateway 改名 / ns 迁移 / listener 调整 = 24 文件粘贴改。与 candidate 1(app 注册)、candidate 2(PV 对)同类:接口≈实现处的重复。

## 机制事实(已核实)

- **component patch-by-kind 是 repo 既有实证机制**:workload-profile-\*(×24 app 落地,2026-08-22 spec)与 authelia-forward-auth 同形态 —— `patches: - target: {kind: <K>}` 不指定 name,作用于消费方 kustomization 内该 kind 的全部资源;SMP 对无 merge-key 的 list(parentRefs)整体替换。
- **本地可全量验证**:Flux 用的就是 kustomize —— 改造前后逐 app `kustomize build` 的输出做**语义等价比对**(yaml 对象级;字段序可能变,无碍 apply)。前两轮 ResourceSet 的"金丝雀猜机制"在本轮无对应物。
- **例外模型**:component 拥有 parentRefs;未来需要不同 edge 的 route = 不引用该 component(今天无例外,模型仅记录于词条)。

## 设计

`infrastructure/components/edge-parentref/kustomization.yaml`(形态镜像 workload-profile):

```yaml
apiVersion: kustomize.config.k8s.io/v1alpha1
kind: Component
patches:
  - target:
      kind: HTTPRoute
    patch: |-
      apiVersion: gateway.networking.k8s.io/v1
      kind: HTTPRoute
      metadata:
        name: edge-parentref-patch-target
      spec:
        parentRefs:
          - name: traefik
            namespace: networking
            sectionName: websecure
```

消费侧:每个 route 持有方的 kustomization 加一行 `components: - ../../infrastructure/components/edge-parentref`(infra 两条相对路径相应),httproute.yaml 删 parentRefs 块。hostnames / rules / filters 留在 app(异质)。

## 上线(单 commit)

1. **基线**:改造前逐个 `kustomize build` 存档(22 app + 2 infra)。
2. **改造**:component 文件 + 26 个文件编辑(24 route 删块 + 24 kustomization 加行;route 与 kustomization 同 app 计 24,glance 等 1:1)。
3. **等价验证**:重建 → 与基线**语义 diff**(python yaml 对象相等)全绿;任一不等 ⇒ 停查。
4. **单 commit 推送**,集群侧事后抽验(计划 Step 3)。
5. **文档同步(同 commit)**:CONTEXT.md 词条、add-app skill 的 httproute 模板、本 spec 状态。

## 风险与回滚

- **SMP 字段序变化**:parentRefs 从 spec 首键变为尾键(kustomize 对 CRD 保留文档序)—— apply 无语义差异,server 端无感。
- **target 误伤**:kind: HTTPRoute 只命中本 kustomization 内的 route;每 app 恰一条,无误伤面。
- **回滚**:`git revert` 单 commit 对称恢复(无状态对象,无 prune 面)。

## 明确不做

- 不做 Route 级 hostnames/规则收敛(异质);不引入 GRPCRoute/TCPRoute 泛化(YAGNI)。
- 不改 Gateway/listener 本身(traefik/values.yaml 的 edge 定义不动)。
- 不给无 route 的 app 加 component 行;不做 ResourceSet 渲染 route(过度)。
