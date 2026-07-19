# Gitea 明文 Secret 迁入 SOPS

**日期:** 2026-07-16 **状态:** Approved **范围:** `apps/gitea/`

## 问题

`apps/gitea/configmap-app-ini.yaml` 把多个敏感值以明文写在 ConfigMap 里，最显眼的是 `[mailer] PASSWD = <mailer PASSWD 明文值>`（第 98 行）。仓库里 authelia / vaultwarden 都用 SOPS（age）加密同类密钥，唯独 Gitea 没有。该文件头注释（第 2–3 行）本就声明"sensitive overrides (db password, etc.) come from env vars via `gitea-secret.sops.yaml`"，但从未贯彻——明文密钥远不止 SMTP 一处：

| 行 | section | key | 性质 |
| --- | --- | --- | --- |
| 35 | `[server]` | `LFS_JWT_SECRET` | 明文 |
| 44 | `[database]` | `PASSWD` | 明文（但 secret 里已有 `GITEA__database__PASSWD` 覆盖，configmap 这行是冗余泄露） |
| 73 | `[security]` | `INTERNAL_TOKEN` | 明文 |
| 98 | `[mailer]` | `PASSWD` | 明文（用户最初指出） |
| 117 | `[oauth2]` | `JWT_SECRET` | 明文 |

## 目标

把上述 5 处明文全部迁入已有的 `gitea-secret.sops.yaml`（SOPS/age 加密），ConfigMap 不再含任何密钥。沿用现有机制，不引入新模式。

## 方案

复用 Gitea 官方镜像的 **INI-with-ENV** 机制：形如 `GITEA__<section>__<key>` 的环境变量在启动时覆盖 `app.ini` 对应字段。`helmrelease.yaml` 已经用 `envFrom: secretRef/gitea-secret` 把 secret 注入容器（见第 50–54 行），现有 `GITEA__database__PASSWD` 就是这么生效的。section/key 名大小写不敏感，沿用现有小写 section 风格。

### Secret 字段映射

`gitea-secret.sops.yaml` 的 `stringData` 最终包含（值**原样照搬、不重新生成**，避免现有 token/session/OAuth 失效）：

| env var key                       | 来源                                        |
| --------------------------------- | ------------------------------------------- |
| `GITEA__database__PASSWD`         | 已有（解密后与 configmap 第 44 行核对一致） |
| `GITEA__server__LFS_JWT_SECRET`   | configmap 第 35 行原值                      |
| `GITEA__security__INTERNAL_TOKEN` | configmap 第 73 行原值                      |
| `GITEA__oauth2__JWT_SECRET`       | configmap 第 117 行原值                     |
| `GITEA__mailer__PASSWD`           | configmap 第 98 行原值                      |

### ConfigMap 改动

`configmap-app-ini.yaml` 中上述 5 行：保留键名、清空值、加注释指明经 env 注入。例如：

```ini
[mailer]
ENABLED = true
SMTP_ADDR = smtp.qiye.aliyun.com
SMTP_PORT = 25
FROM = Gitea <noreply@example.com>
USER = noreply@example.com
PASSWD =  ***REDACTED***
```

非密钥配置（`SMTP_ADDR`、`USER`、`FROM`、`DB_TYPE`、`HOST` 等）保持原样。文件头注释更新为反映"所有 secret 都在 secret 里"。

### 加密流程

```
sops -d apps/gitea/gitea-secret.sops.yaml > /tmp/gitea-secret.plain.yaml
# 合并 4 个新 key（database 解密核对一致）
sops -e --in-place /tmp/gitea-secret.plain.yaml
mv /tmp/gitea-secret.plain.yaml apps/gitea/gitea-secret.sops.yaml
rm -f /tmp/...   # 临时明文不进 git
```

`.sops.yaml` 的 `creation_rules` 已指向仓库 age 公钥（`age1q038p8...`），`~/.config/sops/age/keys.txt` 私钥存在，可端到端执行。

### 无需改动

- `helmrelease.yaml` — `envFrom: gitea-secret` 已就绪。
- `kustomization.yaml` — 已引用 `gitea-secret.sops.yaml`。
- `reloader.stakater.com/auto: "true"` 已配置，secret 变更会自动滚动重启 Pod。

## 验证

1. `sops -d apps/gitea/gitea-secret.sops.yaml` 成功解密，5 个 key 齐全。
2. `grep -nE 'PASSWD|JWT_SECRET|INTERNAL_TOKEN' apps/gitea/configmap-app-ini.yaml` 只剩空值/注释。
3. Flux 同步后 `kubectl -n gitea get secret gitea-secret -o json | jq '.data | keys'` 含 5 个 key。
4. Gitea Pod 滚动重启后健康，邮件发送正常（触发一次测试邮件或观察 `/api/health`），DB 连接正常。

## 非目标 / 已知风险

- **历史泄露不撤销**：这些明文值已存在于 git 历史中，迁入 SOPS 仅保护未来。彻底消除需轮换密钥（SMTP 在阿里云企业邮箱改；JWT/internal token 轮换会让当前 session/OAuth 失效）。本次按既定范围不轮换。
- **git 历史清理**（filter-repo / BFG）是独立的破坏性操作，不在本次范围，另行决定。
- 不改动 Gitea 的 app.ini 挂载方式、不改 DB 连接信息、不动 authelia/vaultwarden。
