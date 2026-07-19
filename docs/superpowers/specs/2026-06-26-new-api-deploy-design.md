# new-api 部署设计

- **日期**: 2026-06-26
- **目标**: 把 [`QuantumNous/new-api`](https://github.com/QuantumNous/new-api)（LLM 网关 / AI 模型分发系统）部署到本 Flux GitOps k3s 集群，替代已停用的 litellm。
- **状态**: 设计已确认，待实现。

## 背景

`apps/litellm/helmrelease.yaml` 已整体注释（commit `4bcc7ca chore(litellm): stop it`），litellm 因 OOM 崩溃循环被停用。litellm 原先的角色是 BigModel (GLM) 的 3-key failover 网关。new-api 是同类 LLM 网关（one-api 的升级分支），接管该角色。

本 PR **只新增** `apps/new-api/`，不动 `apps/litellm/`（待 new-api 跑稳后另行清理）。

## 关键决策（已确认）

| 决策 | 选择 | 理由 |
| --- | --- | --- |
| 数据库 | SQLite（默认） | 单实例 homelab 足够；new-api 的 `SQL_DSN` 只认 MySQL 格式，集群现有 cnpg 是 PostgreSQL 不适用；上 MySQL 多一套有状态服务不划算 |
| 数据卷 | NFS 直接挂（`type: nfs`） | 与全仓 apps 惯例一致（bark/openlist/dls 同款）；SQLite-over-NFS 见风险章节 |
| Redis | 复用集群 `redis.kube-system.svc:6379`，db index 3 | immich/outline 已共用此 Redis；db 3 避开 outline 的 /2 |
| 镜像 | `calciumion/new-api:latest` | 与仓库滚动 tag 风格（`release`/`main-stable`）一致 |
| 域名 | `newapi.example.com` | `*.example.com` 通配证书 `wildcard-raenzo-com-tls` 覆盖 |
| 调度 | `nodeSelector: {priority: normal, proxy: "true"}` | LLM 网关需出站到 BigModel 上游，同 litellm |

## 架构

- 单实例 Deployment，bjw-s `app-template` chart（`OCIRepository app-template` v4.2.0，定义在 `infra/repo/oci-app-template.yaml`）。
- Namespace `new-api`，带 `kustomize.toolkit.fluxcd.io/prune: disabled`（防误删，同 litellm）。
- 端口 3000；健康检查走 new-api 自带 `/api/status`（官方 compose healthcheck 同端点）。
- `/data` 持久化 SQLite + 上传附件 → NFS 直接挂 `truenas.example.com:/mnt/nova/important/app/db`，subPath `new-api`（同 bark/openlist）。

## 文件清单（`apps/new-api/`）

### `namespace.yaml`

Namespace `new-api` + `prune: disabled` 标签。

### `configmap.yaml`

ConfigMap `new-api-env`，明文风格同 `apps/litellm/configmap.yaml`，字段：

- `TZ=Asia/Shanghai`
- `REDIS_CONN_STRING=redis://redis.kube-system.svc:6379/3`
- `SESSION_SECRET=<openssl rand -hex 32 生成>` — 会话签名（带 rotate 注释）
- `CRYPTO_SECRET=<openssl rand -hex 32 生成>` — 共享 Redis 时加密敏感数据（官方要求）

> GLM 的 3 把 BigModel key **不**放这里。new-api 渠道在 UI/数据库管理（非声明式），key 在 UI 建渠道时填入（见"部署后手动步骤"）。

### `helmrelease.yaml`

app-template HelmRelease `new-api`，关键 values：

- image: `calciumion/new-api:latest`，`pullPolicy: IfNotPresent`
- `envFrom: configMapRef: new-api-env`
- resources: requests `256Mi` / limits `1Gi`（Go 二进制，比 litellm 的 2Gi 省）
- probes: `startup`（httpGet `/api/status:3000`，宽松 `failureThreshold` 应对首启建库）+ `readiness`（同端点）；`liveness` 关闭避免误杀
- service.main.ports.http: 3000
- ingress.main: host `newapi.example.com` + glance annotations（`glance/name: New API` 等，同其他 app）
- persistence.data: `type: nfs`，挂载 `truenas.example.com:/mnt/nova/important/app/db`，subPath `new-api` → `/data`

## 部署后手动步骤（写进实现说明）

1. 等 Flux reconcile（`selfhost-app` Kustomization，~10m 或 `flux reconcile ... --with-source` 强制）。
2. 浏览器开 `https://newapi.example.com`，默认账号 `root` / `123456`，**立即改密**。
3. 新建渠道（等价 litellm 的 GLM 配置）：
   - 类型：OpenAI
   - Base URL：`https://open.bigmodel.cn/api/paas/v4`
   - Key：litellm 的 `GLM_API_KEY_1/2/3` 三把（值见 `apps/litellm/configmap.yaml`），new-api 单渠道多 key 轮询+failover
   - 模型：`glm-5.2, glm-5, glm-4.7, glm-4.5-air`
4. `curl -k https://newapi.example.com/api/status` 应返回 `{"success":true,...}`。

## 风险与权衡

- **SQLite over NFS**：SQLite 官方不推荐 NFS，但 new-api 库为配置+计费、写并发低，NFSv4+TrueNAS homelab 实践中通常可接受。若出现 `database is locked` 或损坏，后备路径：迁移到 MySQL（届时在 `infra/lower-apps/` 加 bitnami mysql）。备选 `local-path`（k3s 自带，SQLite 最稳，但数据绑节点、备份需单独处理）——本轮按用户决定走 NFS 直接挂。
- **共享 Redis**：故设 `CRYPTO_SECRET` 加密；db index 3 与其他租户隔离。
- **`latest` tag**：可复现性弱；如需锁版本，改具体 release tag（当前最新 `v1.0.0-rc.15`，但是 rc）。

## 验证

```bash
# YAML 解析（CLAUDE.md 命令）
python3 -c "import yaml,glob; [list(yaml.safe_load_all(open(f))) for f in glob.glob('**/*.yaml', recursive=True)]; print('yaml ok')"

# 推送后
flux reconcile kustomization selfhost-app --with-source
kubectl -n new-api get helmrelease new-api
kubectl -n new-api describe helmrelease new-api   # 排障
curl -k https://newapi.example.com/api/status
```

## 不在本轮范围

- 清理 `apps/litellm/`（含 `infra/lower-apps/cnpg/role-password-litellm.yaml`）——待 new-api 跑稳后单独 PR。
- MySQL 迁移、多副本（NODE_TYPE=slave）——YAGNI。
- SOPS/age 加密——仓库尚未接入（见 CLAUDE.md 安全章节），secret 暂按明文 configmap 惯例。
