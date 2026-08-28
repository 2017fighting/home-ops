# Hardlink Substrate(ResourceSet)Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 8 处 PV+PVC 副本收敛为一个 substrate ResourceSet(7 个 media app 各一行),删除公共 qbittorrent 遗迹对,NFS 事实只写一次。spec:`docs/superpowers/specs/2026-08-28-hardlink-substrate-resourceset-design.md`。

**Architecture:** `clusters/home/hardlink-substrate.yaml`(ResourceSet)用 `media-hardlink-substrate-<< inputs.name >>` 字面量拼接渲染 PV+PVC 对,marker + reconcileEvery 沿用 app-registry 当日实证。adopt-then-prune:A 金丝雀(autosubs)→ B 删 app-local 文件 → C 扩 7 → D 清 storage 与遗迹。

**Tech Stack:** flux-operator ResourceSet / Flux kustomize-controller / kubectl。

## Global Constraints

- 模板 PV/PVC spec 与 live 对象**逐字段一致**(Bound PVC spec 近乎不可变,收养即原地 no-op patch):PV 100Ti/RWX/Retain/""/[hard, nfsvers=4.1, noatime]/server truenas.example.com/path /mnt/nova/data/media;PVC RWX/""/volumeName/1Ti。无 claimRef。
- 两对象必带 `kustomize.toolkit.fluxcd.io/prune: disabled` annotation;ResourceSet 必带 `fluxcd.controlplane.io/reconcileEvery: "5m"`。
- 绝不动 NFS 语义、不动 `*.sops.yaml`、不给 app kustomization 加 `namespace:`。
- formatter = prettier;保留 `---` 头与 `#` 注释块;commit 尾 HAPI 署名。
- 每阶段验证不过不进下一阶段;D 推送前复核 marker(防 hourly tick 瞬时抹除窗口)。

---

### Task 1: Commit HS-A — substrate 文件(仅 autosubs)

**Files:**

- Create: `clusters/home/hardlink-substrate.yaml`

- [ ] **Step 1: 写文件**(头注释含 RBAC 已知未知与 runbook):

```yaml
---
# Hardlink Substrate (CONTEXT.md): the shared data/media NFS export every
# media app co-mounts so cross-app hardlinks hold (ADR-0001). ONE template
# owns the NFS facts; membership is ONE input row per media app.
# Adding a media app = adding a row here (NOT copying a PV+PVC file — the
# old app-local/centralized copies are retired; see spec 2026-08-28).
#
# Rendered by flux-operator. Objects are name-identical with the pairs they
# replace, so adoption is an in-place no-op patch — Bound state is never
# disturbed. Both objects carry the prune-disabled marker: storage/app KS
# prune is inventory-driven (empirical 2026-08-27) and only the live-object
# marker disarms it. reconcileEvery bounds self-heal (operator does not
# watch rendered objects).
#
# Known-unknown covered by canary: operator RBAC for PV/PVC. If Forbidden,
# patch the operator ClusterRole in clusters/home/flux-system/.
apiVersion: fluxcd.controlplane.io/v1
kind: ResourceSet
metadata:
  name: hardlink-substrate
  namespace: flux-system
  annotations:
    fluxcd.controlplane.io/reconcileEvery: "5m"
spec:
  inputs:
    # canary — app-local pair today; cleanest operator-adoption path
    - name: autosubs
  resources:
    - apiVersion: v1
      kind: PersistentVolume
      metadata:
        name: media-hardlink-substrate-<< inputs.name >>
        annotations:
          kustomize.toolkit.fluxcd.io/prune: disabled
      spec:
        capacity:
          storage: 100Ti # cosmetic — real dataset ~60Ti on TrueNAS; static PV enforces no quota
        accessModes: ["ReadWriteMany"]
        persistentVolumeReclaimPolicy: Retain
        storageClassName: "" # static; no provisioning
        mountOptions: [hard, nfsvers=4.1, noatime]
        nfs:
          server: truenas.example.com
          path: /mnt/nova/data/media
    - apiVersion: v1
      kind: PersistentVolumeClaim
      metadata:
        name: media
        namespace: << inputs.name >>
        annotations:
          kustomize.toolkit.fluxcd.io/prune: disabled
      spec:
        accessModes: ["ReadWriteMany"]
        storageClassName: ""
        volumeName: media-hardlink-substrate-<< inputs.name >>
        resources:
          requests:
            storage: 1Ti
```

- [ ] **Step 2:** `prettier --check` → Commit HS-A:`feat(hardlink-substrate): ResourceSet canary — adopt autosubs pair`(HAPI 署名)→ 推送。
- [ ] **Step 3(用户侧验证 HS-A)**:
  - `kubectl -n flux-system get resourceset hardlink-substrate -o jsonpath='{.metadata.generation} {.status.conditions[?(@.type=="Ready")].status}'` → `1 True`。若 conditions 显示 Forbidden/RBAC ⇒ 停,补 operator ClusterRole 后重新触发。
  - `kubectl -n autosubs get pvc media` → 仍 **Bound**(AGE 不变,证明原地收养)。
  - `kubectl get pv media-hardlink-substrate-autosubs` → 仍 Bound。
  - marker 复核:`kubectl -n autosubs get pvc media -o jsonpath='{.metadata.annotations.kustomize\.toolkit\.fluxcd\.io/prune}'` = `disabled`;PV 同。
  - `kubectl -n autosubs get pods` → 零重启。

### Task 2: Commit HS-B — 删 autosubs 的 media-pvc.yaml

**Files:**

- Delete: `apps/autosubs/media-pvc.yaml`;Edit: `apps/autosubs/kustomization.yaml`(去 resources 引用)

- [ ] **Step 1:** 删文件 + 引用 → Commit HS-B:`refactor(hardlink-substrate): retire autosubs app-local pair — prune disarmed`(HAPI 署名)→ 推送。
- [ ] **Step 2(用户侧判决)**:autosubs KS reconcile 后 `kubectl -n autosubs get pvc media` **仍存在且 Bound**、pod 零重启 ⇒ 机制通过,进 HS-C。若被删 ⇒ revert B,升级排查(marker 未盖到或 operator apply 未生效)。

### Task 3: Commit HS-C — inputs 扩到 7

- [ ] **Step 1:** inputs 替换为(字母序):autosubs、iyuu、jellyfin、mdcng、moviepilot、neokikoeru、qbittorrent-private。
- [ ] **Step 2:** Commit HS-C:`feat(hardlink-substrate): adopt the remaining six pairs`(HAPI 署名)→ 推送。
- [ ] **Step 3(用户侧验证)**:7 对 PVC 全 Bound、全 marker(抽查 iyuu/moviepilot/qbittorrent-private);抽查 PV spec 等价(moviepilot:`kubectl get pv media-hardlink-substrate-moviepilot -o jsonpath='{.spec}'` 与模板一致);零 pod 重启。**立即进 HS-D**(双写窗口分钟级)。

### Task 4: Commit HS-D — 清 storage、遗迹、文档

**Files:**

- Delete: `infrastructure/storage/media-static-pv.yaml`、`infrastructure/storage/media-static-pv.example.yaml`;Edit: `infrastructure/storage/kustomization.yaml`(去引用)
- Delete: `apps/jellyfin/media-pvc.yaml`;Edit: `apps/jellyfin/kustomization.yaml`(去引用)
- Edit: `CONTEXT.md`(Hardlink Substrate 词条实现行 → ResourceSet 路径)、`.agents/skills/add-app/SKILL.md`(media-PVC 步骤 → 加一行)、`CLAUDE.md`(media PV 惯例行 → substrate registry)、`.agents/instructions/sorting.instructions.md`(PV/PVC 相关惯例)

- [ ] **Step 1(推送前):** 用户复核 marker 仍在抽查对象上(防 hourly tick 抹除窗口)。
- [ ] **Step 2:** 全部删除/编辑 → `prettier --check .` → Commit HS-D:`refactor(hardlink-substrate): retire storage pairs + qbittorrent vestige; docs point at the registry`(HAPI 署名)→ 推送。
- [ ] **Step 3(用户侧验证 + 遗迹收尾)**:
  - 5 对 storage 集中对仍 Bound 且 marker 在;**qbittorrent 对如预期消失**(PVC 被删、PV→Released)。
  - jellyfin PVC/PV 仍 Bound(其 KS prune 读 marker 跳过)。
  - `kubectl -n flux-system get kustomization storage` Ready。
  - 遗迹手工收尾(数据安全 —— PV 是静态 NFS+Retain,不碰 TrueNAS 数据集): `kubectl get pods -n qbittorrent`(确认无在跑 pod;若有,先与用户确认)→ `kubectl delete ns qbittorrent` → `kubectl delete pv media-hardlink-substrate-qbittorrent`。
  - `flux get kustomizations` 全绿;全集群 PVC/PV 盘点与成员表一致(7 对)。

### 回滚

- 逐 commit `git revert`。B/D 的 revert 恢复文件 ⇒ 原 KS 重新收养(marker 对称保护反向路径,当日 app-registry 已实证对称性)。
