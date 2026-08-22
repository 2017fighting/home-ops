---
# Workload Profile 回归 — patch 直写组件(2026-08-22)
#
# 设计文档:把被 revert 的 Workload Profile 组件方案(bb9df44,因 kustomization
# `namespace:` 破坏 SOPS 解密于 2026-08-21 revert)以 patch 直写方式重新落地,
# 并顺带删除 glance-k8s。spec 见本文件;实施计划见 docs/superpowers/plans/。
---

# Workload Profile 回归:patch 直写组件

**日期**:2026-08-22 **状态**:已批准(设计) **背景**:bb9df44(组件 + valuesFrom + kustomization `namespace:`)导致 12 个 KS SOPS 解密失败,已 revert(49ba22e)。根因:kustomize namespace transformer 在 Flux 解密前把 sops Secret 里 ENC 加密的 `metadata.namespace` 覆写成明文,而本仓库 sops 文件带 `unencrypted_suffix: _unencrypted`(严格模式),任何不带后缀的明文标量在解密加载时报 `Input string ... does not match sops' data format`。记忆:`kustomize-namespace-breaks-sops`。

## 目标

把 24 个 app HelmRelease 里复制的 nodeSelector/tolerations 收敛回三个 Workload Profile 组件,同时**完全不触碰** SOPS 文件和 kustomization 的 `namespace:` 字段。附带决策:删除 glance-k8s 及其 dashboard widget(用户确认不再需要)。

## 组件设计

`infrastructure/components/workload-profile-{proxy,no-proxy,gpu}/kustomization.yaml`, 每个是一个 Component,只含一个 strategic-merge patch:

- `target: kind: HelmRelease`(不按 name 过滤——删 glance-k8s 后 glance 目录只剩一个 app-template HR,无特例)。
- patch 内容:`spec.values.defaultPodOptions` 下写 profile 的调度约束:
  - **proxy**:`nodeSelector: {proxy: "true"}`
  - **no-proxy**:`nodeSelector: {proxy: "false"}` + `tolerations` (key=proxy,value="false",effect=NoSchedule,operator=Equal——照抄现有hath/lancache/qbittorrent-private 内联内容)
  - **gpu**:`nodeSelector: {gpu: "true"}`
- 每个 patch 附注释块,写明:profile 语义(CONTEXT.md 词条)、合并语义、"组件是 nodeSelector/tolerations 的唯一事实源,app 不得自带"。

**与 bb9df44 的关键差异**:不生成 ConfigMap、不写 `valuesFrom`、app 的 kustomization.yaml **不加 `namespace:`**。因此与 SOPS 解密路径零交集。

**合并语义**(strategic merge on `spec.values`):map 递归合并 (defaultPodOptions 下的 securityContext 等 sibling 保留),`nodeSelector` 子树以组件为准,`tolerations` 列表整体替换。

## 各 app 接线

| Profile | Apps |
| --- | --- |
| proxy ×19 | authelia autosubs bark gitea glance hapi-hub iyuu lanraragi lldap mdcng moviepilot neokikoeru openlist outline peerbanhelper speedtest syncthing vaultwarden whoami |
| no-proxy ×3 | hath lancache qbittorrent-private |
| gpu ×2 | immich jellyfin |

每个 app 两处改动:

1. `helmrelease.yaml`:删 `values.defaultPodOptions.nodeSelector`(及no-proxy 三家的 `tolerations`)。defaultPodOptions 其余内容 (securityContext 等)保留。
2. `kustomization.yaml`:追加 `components: [- ../../infrastructure/components/workload-profile-<profile>]` (带一行注释指明 profile)。

特例:

- **iyuu**:`backup-cronjob.yaml` 是裸 CronJob,无 defaultPodOptions 概念, **保留内联** nodeSelector+tolerations(与 bb9df44 同)。
- **glance**:glance-k8s 删除后只剩 app-template HR,走组件,无特例。

## glance-k8s 删除(同一 PR 内先行)

触点清单(全部删除):

1. `apps/glance/glance-k8s-helmrelease.yaml` 删除。
2. `apps/glance/kustomization.yaml` resources 去掉该行。
3. `apps/glance/configmap.yaml`(startpage.yml)删 `type: extension` / `url: http://glance-k8s/extension/apps` widget 块(含 parameters)。
4. `infrastructure/sources/glance-k8s.yaml`(专属 OCIRepository)删除。该目录没有 kustomization.yaml(Flux KS `infra-sources` 直接指向目录做 glob), 删文件即可,prune 会清掉集群里的 OCIRepository。
5. `apps/glance/glance-helmrelease.yaml` 头部注释里 "Companion: glance-k8s-helmrelease.yaml" 段落改写(不再是 two apps)。
6. Flux prune 自动清掉集群里的 deployment/OCIRepository。

删除与 Workload Profile 同 PR、先行提交(prune 先生效,避免组件 patch 打到一个将被删除的 HR 上)。

## 上线:金丝雀 → 批量

**金丝雀 = autosubs**(proxy;有 `autosubs-secret.sops.yaml`,是昨天 12 个失败 KS 之一——直接证明本方案与解密路径无交集;低风险)。

1. **Commit 1(金丝雀)**:三个组件 + glance-k8s 删除 + autosubs 接线。验证清单:
   - `kubectl kustomize apps/autosubs`:built HR 的 `spec.values.defaultPodOptions.nodeSelector` = `{proxy: "true"}`。
   - 推送后:`flux get kustomizations` 全 Ready;autosubs KS 解密无恙。
   - `kubectl -n autosubs get pods -o wide`:pod 仍落在 proxy 节点,滚动重启完成。
   - glance KS Ready,`kubectl -n glance get deploy` 只剩 glance。
2. **Commit 2(批量)**:其余 23 个 app 接线。验证:
   - 每 app `kubectl kustomize` 后 HR 含正确 selector。
   - `flux get kustomizations` 全绿;抽查 2-3 个 app 的 pod 落点不变。
   - `kubectl -n flux-system logs deploy/kustomize-controller --since=15m | grep -c 'does not match sops'` = 0。

## CONTEXT.md

Workload Profile 词条补回实现说明(昨天 revert 时被带走):三个 patch 直写组件路径,注明"不依赖 kustomization namespace / ConfigMap(SOPS 兼容)"。

## 风险与回滚

- pod template 变化触发各 app 滚动重启;selector 值不变,落点不变。
- glance-k8s 删除是行为变化(少一个 dashboard widget),用户已确认。
- 回滚:revert 对应 commit(与 49ba22e 同机制)。

## 明确不做

- 不动任何 `*.sops.yaml`、不加 `namespace:`、不引入 ConfigMap/valuesFrom。
- 不改 no-proxy/gpu 的 selector 语义(照抄现有内联值)。
- 不做 stable.txt 之类与本次无关的恢复(bb9df44 顺带加的,已随 revert 删除)。
