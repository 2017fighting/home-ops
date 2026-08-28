---
# Hardlink Substrate — 第二个 ResourceSet(2026-08-28)
#
# 设计文档:把 8 处 PV+PVC 对副本(6 集中 + 2 app-local + 1 example)收敛为一个
# substrate ResourceSet,并删除公共 qbittorrent 遗迹。机制沿用 app-registry
# 当日实证的全部结论(<< >> 字面量拼接、prune-disabled marker、reconcileEvery)。
# 实施计划见 docs/superpowers/plans/2026-08-28-hardlink-substrate-resourceset.md。
---

# Hardlink Substrate:ResourceSet 渲染 PV+PVC 对

**日期**:2026-08-28 **状态**:已实施(2026-08-28,A/B/C/D 四阶段全部落地;qbittorrent 遗迹对随 D 被 storage KS prune(PVC+PV 双清),ns 手工删除) **背景**:CONTEXT.md 定义了唯一的 Hardlink Substrate 概念,repo 却物化了 9 份(6 对集中 + jellyfin/autosubs app-local + example 模板),NFS 事实(server/path/mountOptions)重复 9 次,新 media app 要抄 35 行 + 死锁注释。公共 qbittorrent 的 ns/PVC/PV 在集群活跃但 repo 无任何对应 app(遗迹,moviepilot 已依赖 qbittorrent-private)。

## 机制事实(本地 kustomize 实测,2026-08-27)

- component replacements **能**看 overlay 资源、kind-only source 可用 ✅
- source 读 `annotations[key]`/`labels[key]`:**不行**(map 型字段做不了 source)❌
- replacements **无字符串拼接**(`stringTransforms` 不存在)❌

⇒ 纯 kustomize component 无法保持 `media-hardlink-substrate-<app>` 命名(唯一可行变体是 PV 名=app 名,需逐 app 停机改名 Bound 对,拒绝)。**ResourceSet 的 `<< >>` 模板天然支持字面量+占位符拼接**,且 marker/reconcileEvery 机制当日已在生产实证 —— 选 ResourceSet。

## 设计

`clusters/home/hardlink-substrate.yaml`:

- **inputs** = media app 成员表,每 app 一行 `{name: <app>}`(字母序)。
- **resources** = PV + PVC 模板:`media-hardlink-substrate-<< inputs.name >>` / PVC `media` ns `<< inputs.name >>`,NFS 事实只写一次。
- 两个对象都盖 `kustomize.toolkit.fluxcd.io/prune: disabled`(storage KS 与 app KS 的 prune 解除武装 —— 沿用 app-registry 实证:prune 按 inventory 驱动,marker 是唯一可靠解除方式)。
- ResourceSet 盖 `fluxcd.controlplane.io/reconcileEvery: "5m"`(operator 不自愈被删对象,当日实证)。

**spec 等价性(收养不破坏 Bound 的前提)**:模板 PV/PVC spec 必须与 live 对象逐字段一致(PV: 100Ti/RWX/Retain/""/[hard, nfsvers=4.1, noatime]/NFS server+path;PVC: RWX/""/volumeName/1Ti)。**已知未知**:flux-operator 的 RBAC 是否覆盖 PersistentVolume/PersistentVolumeClaim(canonical 示例渲染过 Namespace/Secret/RBAC,PV/PVC 未证实)—— 金丝雀第一步即暴露;若 Forbidden,在 `clusters/home/flux-system/flux-operator.yaml` 给 operator 补 ClusterRole。

## 成员表(7,公共 qbt 除外)

autosubs(app-local)、iyuu、jellyfin(app-local)、mdcng、moviepilot、neokikoeru、qbittorrent-private(以上 5 对现居 storage 集中文件)。

## 上线:adopt-then-prune + marker(同日纪律)

- **A(金丝雀 autosubs)**:substrate 文件落地,inputs 仅 autosubs。operator 对 app-local 对做原地收养(名字不变,marker 盖上)。验证:ResourceSet Ready、PV/PVC 仍 Bound、marker 在、autosubs pod 零重启、(若报 Forbidden ⇒ RBAC 补丁后重来)。
- **B**:删 `apps/autosubs/media-pvc.yaml`。autosubs KS prune 读 marker 跳过。验证:对象仍在且 Bound —— 判决时刻。
- **C**:inputs 扩到 7。operator 收养 5 对 storage 集中对 + jellyfin。验证:7 对全 marker、Bound、零重启、抽查 spec 等价。
- **D**:删 `infrastructure/storage/media-static-pv.yaml` + `.example.yaml` + storage kustomization 引用;删 `apps/jellyfin/media-pvc.yaml` + 引用。storage KS prune:5 对带 marker 跳过;**qbittorrent 遗迹对无 marker ⇒ 被 prune(PVC 删,PV→Released)** —— 正是预期清理。随后用户侧收尾:`kubectl delete ns qbittorrent`(先确认 ns 内无在跑 pod)+ `kubectl delete pv media-hardlink-substrate-qbittorrent`。文档同步:CONTEXT.md 词条实现行、add-app skill 的 media-PVC 步骤(改为"加一行")、CLAUDE.md 存储惯例行、sorting.instructions.md。

## 风险与回滚

- **operator RBAC 不足** ⇒ 金丝雀第一步暴露,补 ClusterRole 后继续(小改)。
- **PVC/PV spec 漂移导致收养 apply 被拒**(Bound PVC spec 几乎不可变)⇒ 模板逐字对齐现有文件;金丝雀验证含 jsonpath 比对。
- **C..D 窗口** storage KS 每小时 tick 可能重应用旧对(双写等价 spec,无害);D 推送前复核 marker 仍在。
- **回滚**:逐 commit `git revert`;B/D 的 revert 恢复文件 ⇒ 原 KS 重新收养(marker 对称保护反向路径)。

## 明确不做

- 不改 PV/PVC 命名(拒绝停机改名方案)。
- 不把 substrate 并进 app-registry(membership ≠ registration,两个深模块)。
- 不动 NFS server/path/mountOptions 语义;不动任何 `*.sops.yaml`。
- 不给无状态 app 引入 substrate;ResourceSetInputProvider 不引入。
