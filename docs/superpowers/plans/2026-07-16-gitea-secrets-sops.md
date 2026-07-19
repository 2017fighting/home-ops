# Gitea 明文 Secret 迁入 SOPS — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 把 `apps/gitea/configmap-app-ini.yaml` 里的 5 处明文 secret 迁入已有的 `gitea-secret.sops.yaml`（SOPS/age 加密），ConfigMap 不再含任何密钥。

**Architecture:** 复用 Gitea 官方镜像的 INI-with-ENV 机制（`GITEA__<section>__<key>` 环境变量在启动时覆盖 `app.ini`）。`helmrelease.yaml` 已用 `envFrom: secretRef/gitea-secret` 注入，现有 `GITEA__database__PASSWD` 已是此模式。本次只是把另外 4 个密钥按同一模式补进 secret，并清空 ConfigMap 里的明文。

**Tech Stack:** SOPS 3.13.2 + age, Flux CD (HelmRelease, bjw-s app-template 4.2.0), Kubernetes Secret, Kustomize.

## Global Constraints

- **age recipient（公钥）：** `age1q038p8v8wd6tn46d5v0fhmjl02r36h0qh00wzv7d0yyvnd9095q6357h0`（`.sops.yaml` 已配置）。
- **age 私钥：** `~/.config/sops/age/keys.txt`（sops 默认读取，无需设 `SOPS_AGE_KEY_FILE`）。
- **值原样照搬、不重新生成**（避免现有 token/session/OAuth 失效）。
- **明文 secret 值不得进入任何 git 跟踪文件**（含本 plan）。下文用 `<placeholder>` 表示值；执行 agent 在 spec 阶段已从 configmap 读到实际值，写入 `/tmp` 临时文件，加密后立即删除。
- **secret + configmap 必须同一 commit**（见上"关键约束"），避免 Flux 中间态导致 Gitea 启动缺密钥。
- **非 GitOps 单测项目**：用验证命令（`sops -d` / `grep` / `kubectl`）替代单测，遵循"先写期望输出 → 执行 → 核对"。

## 文件结构

- Modify `apps/gitea/gitea-secret.sops.yaml` — `stringData` 由 1 个 key 扩到 5 个。
- Modify `apps/gitea/configmap-app-ini.yaml` — L2-3 文件头注释、L35/L44/L73/L98/L117 五处清空值+行内注释。
- 不新建文件。`helmrelease.yaml`、`kustomization.yaml` 不改。

---

### Task 1: 核对 database PASSWD 解密值与 configmap 明文一致

**Files:**

- Read: `apps/gitea/gitea-secret.sops.yaml`
- Read: `apps/gitea/configmap-app-ini.yaml:44`

**Interfaces:**

- Produces: 确认 `GITEA__database__PASSWD` 解密值 == configmap L44 明文值。若不一致，**停止并报告**（说明 configmap 的明文是过期副本，需用户决定保留哪个值），不得进入 Task 2。

这是纯核对，不改任何文件、不 commit。

- [ ] **Step 1: 解密现有 secret，提取 database PASSWD**

Run:

```bash
sops -d apps/gitea/gitea-secret.sops.yaml | awk -F': ' '/GITEA__database__PASSWD/{print $2}'
```

Expected: 打印出一串十六进制字符串（即 database 密码的明文）。

- [ ] **Step 2: 提取 configmap L44 的明文 database PASSWD**

Run:

```bash
awk -F'= ' '/^    PASSWD = .*[0-9a-f]/ && NR>40 && NR<48 {print $2}' apps/gitea/configmap-app-ini.yaml
```

Expected: 打印 `<database PASSWD 明文>`（configmap L44 的值）。

- [ ] **Step 3: 比对两个值**

核对 Step 1 输出 == Step 2 输出。

- 若**相等**：database 密钥已在 secret 中且与 configmap 一致，Task 2 无需为 database 重新填值（解密→追加其他 4 个→重加密时它会保留）。继续 Task 2。
- 若**不等**：**停止**，向用户报告差异，等待裁决（用 secret 里的值还是 configmap 里的值）。不得继续。

---

### Task 2: 重建加密的 gitea-secret.sops.yaml（5 个 key）

**Files:**

- Modify: `apps/gitea/gitea-secret.sops.yaml`

**Interfaces:**

- Consumes: Task 1 确认的 database 一致性。
- Produces: 一个合法的 sops 加密 Secret，解密后 `stringData` 含 5 个 key（见下），`helmrelease.yaml` 的 `envFrom` 无需改动即可注入。

- [ ] **Step 1: 解密现有 secret 到 /tmp 明文文件**

Run:

```bash
sops -d apps/gitea/gitea-secret.sops.yaml > /tmp/gitea-secret.plain.yaml
```

Expected: `/tmp/gitea-secret.plain.yaml` 存在，内容为明文 Secret，`stringData` 含 `GITEA__database__PASSWD`。

- [ ] **Step 2: 核对临时文件结构**

Run:

```bash
cat /tmp/gitea-secret.plain.yaml
```

Expected: 明文 Secret，metadata.name=gitea-secret，namespace=gitea，type=Opaque，stringData 含 GITEA**database**PASSWD。结构形如：

```yaml
apiVersion: v1
kind: Secret
metadata:
  name: gitea-secret
  namespace: gitea
type: Opaque
stringData:
  GITEA__database__PASSWD: <database password>
```

- [ ] **Step 3: 追加 4 个新 key 到 /tmp 明文文件**

用 Edit 工具编辑 `/tmp/gitea-secret.plain.yaml`，在 `stringData:` 下、现有 `GITEA__database__PASSWD` 之后追加 4 行。值取自 `apps/gitea/configmap-app-ini.yaml` 对应行（执行 agent 已在 spec 阶段读取）：

```yaml
GITEA__server__LFS_JWT_SECRET: <LFS_JWT_SECRET 值，来自 configmap L35>
GITEA__security__INTERNAL_TOKEN: <INTERNAL_TOKEN 值，来自 configmap L73>
GITEA__oauth2__JWT_SECRET: <JWT_SECRET 值，来自 configmap L117（oauth2 section）>
GITEA__mailer__PASSWD: <mailer PASSWD 值，来自 configmap L98>
```

最终 `stringData` 应为 5 个 key：`GITEA__database__PASSWD`、`GITEA__server__LFS_JWT_SECRET`、`GITEA__security__INTERNAL_TOKEN`、`GITEA__oauth2__JWT_SECRET`、`GITEA__mailer__PASSWD`。

- [ ] **Step 4: 重新加密 /tmp 文件（in-place）**

Run:

```bash
sops -e --in-place /tmp/gitea-secret.plain.yaml
```

Expected: 命令成功退出（exit 0）。文件变为 sops 加密格式（值是 `ENC[AES256_GCM,...]`，末尾有 `sops:` 块含 age recipient 与 mac）。

- [ ] **Step 5: 覆盖回 repo（明文 /tmp 文件被加密版取代后移走）**

Run:

```bash
mv /tmp/gitea-secret.plain.yaml apps/gitea/gitea-secret.sops.yaml
```

Expected: `apps/gitea/gitea-secret.sops.yaml` 被加密版覆盖；`/tmp` 下无残留明文。

- [ ] **Step 6: 验证 — 解密后应含 5 个 key**

Run:

```bash
sops -d apps/gitea/gitea-secret.sops.yaml | grep -E 'GITEA__'
```

Expected: 恰好 5 行输出：

```
    GITEA__database__PASSWD: ...
    GITEA__server__LFS_JWT_SECRET: ...
    GITEA__security__INTERNAL_TOKEN: ...
    GITEA__oauth2__JWT_SECRET: ...
    GITEA__mailer__PASSWD: ...
```

- [ ] **Step 7: 验证 — sops mac/完整性有效**

Run:

```bash
sops -d apps/gitea/gitea-secret.sops.yaml > /dev/null && echo OK
```

Expected: 输出 `OK`（解密无 mac 错误）。

不 commit（与 Task 3 合并提交）。

---

### Task 3: 清空 configmap-app-ini.yaml 的 5 处明文 + 更新文件头

**Files:**

- Modify `apps/gitea/configmap-app-ini.yaml`（L2-3、L35、L44、L73、L98、L117）

**Interfaces:**

- Consumes: Task 2 已把值写入 secret。
- Produces: ConfigMap 中不再含任何 secret 明文；`app.ini` 结构完整（键名保留、值空 + 行内注释指明经 env 注入）。

- [ ] **Step 1: 更新文件头注释（L2-3）**

把现有：

```
# Gitea app.ini — mounted at /data/gitea/conf/app.ini. Sensitive overrides
# (db password, etc.) come from env vars via gitea-secret.sops.yaml.
```

改为：

```
# Gitea app.ini — mounted at /data/gitea/conf/app.ini. ALL secrets (DB,
# LFS, oauth2, mailer, internal token) are injected at runtime as
# GITEA__<section>__<key> env vars from gitea-secret.sops.yaml (envFrom);
# this file holds only non-secret static config.
```

- [ ] **Step 2: 清空 L35 — [server] LFS_JWT_SECRET**

`old_string`:

```
    LFS_JWT_SECRET = <LFS_JWT_SECRET 明文值>
```

`new_string`:

```
    LFS_JWT_SECRET =  ***REDACTED***
```

- [ ] **Step 3: 清空 L44 — [database] PASSWD**

`old_string`:

```
    PASSWD = <database PASSWD 明文值>
```

`new_string`:

```
    PASSWD =  ***REDACTED***
```

- [ ] **Step 4: 清空 L73 — [security] INTERNAL_TOKEN**

`old_string`:

```
    INTERNAL_TOKEN = <INTERNAL_TOKEN 明文值>
```

`new_string`:

```
    INTERNAL_TOKEN =  ***REDACTED***
```

- [ ] **Step 5: 清空 L98 — [mailer] PASSWD（用户最初指出的那行）**

`old_string`:

```
    PASSWD = <mailer PASSWD 明文值>
```

`new_string`:

```
    PASSWD =  ***REDACTED***
```

- [ ] **Step 6: 清空 L117 — [oauth2] JWT_SECRET**

`old_string`:

```
    JWT_SECRET = <oauth2 JWT_SECRET 明文值>
```

`new_string`:

```
    JWT_SECRET =  ***REDACTED***
```

- [ ] **Step 7: 验证 — configmap 不再含明文 secret**

Run:

```bash
grep -nE '(PASSWD|JWT_SECRET|INTERNAL_TOKEN) = [^ #]' apps/gitea/configmap-app-ini.yaml
```

Expected: **无输出**（所有匹配行都已是 `KEY =  # ...` 形式，`=` 后直接空格+`#`，正则 `= [^ #]` 不匹配）。

- [ ] **Step 8: 验证 — 非密钥配置未被误伤**

Run:

```bash
grep -nE 'SMTP_ADDR|SMTP_PORT|DB_TYPE|HOST = pg-cluster|ROOT_URL|DOMAIN' apps/gitea/configmap-app-ini.yaml
```

Expected: 各行原样存在（如 `SMTP_ADDR = smtp.qiye.aliyun.com`、`DB_TYPE = postgres`、`HOST = pg-cluster-rw.database.svc:5432` 等）。

不 commit（与 Task 2 合并）。

---

### Task 4: 单个 commit + push + 集群验证

**Files:**

- Commit: `apps/gitea/gitea-secret.sops.yaml`, `apps/gitea/configmap-app-ini.yaml`

**Interfaces:**

- Consumes: Task 2 + Task 3 的 working-tree 改动。
- Produces: 一个 commit 同时含 secret 与 configmap；Flux 一次同步应用两者，Gitea Pod 滚动重启后密钥来自 env。

- [ ] **Step 1: 复核 diff — secret 应只有加密块、configmap 应只见清空**

Run:

```bash
git --no-pager diff -- apps/gitea/configmap-app-ini.yaml
git --no-pager diff --stat -- apps/gitea/gitea-secret.sops.yaml
```

Expected:

- configmap diff：5 处值被清空、文件头注释更新，无其他改动。
- secret diff：sops 文件整体重写（因 mac/iv 全变），但 `--stat` 显示行数变化合理（stringData 从 1 key 到 5 key）。
- **重点确认 configmap diff 里没有任何明文 secret 仍以"值"形式存在；secret diff 里不出现明文（sops 已加密）。**

- [ ] **Step 2: 提交（两文件同一 commit）**

Run:

```bash
git add apps/gitea/gitea-secret.sops.yaml apps/gitea/configmap-app-ini.yaml
git commit -F - <<'EOF'
fix(gitea): move plaintext secrets from app.ini ConfigMap into SOPS secret

DB / LFS / oauth2 / mailer / internal-token values now injected at runtime
as GITEA__<section>__<key> env vars from gitea-secret.sops.yaml (envFrom),
matching the existing database password pattern. ConfigMap holds only
non-secret static config.

via [HAPI](https://hapi.run)

Co-Authored-By: HAPI <noreply@hapi.run>
EOF
```

Expected: 一个 commit 生成，`git show --stat HEAD` 两文件都在。

- [ ] **Step 3: push（注意 DPI 封锁 SSH）**

本机全局 git config 把 HTTPS `insteadOf` 强制走 SSH，而 SSH 被 DPI 封锁。push 需绕过该 rewrite 并走 HTTPS+token：

Run（token 由用户提供/已配置）：

```bash
GIT_CONFIG_GLOBAL=/dev/null git push https://github.com/<owner>/home-ops.git main
```

Expected: push 成功。若提示认证，使用用户的 GitHub PAT（memory `github-push-from-dev-machine` 记录了该流程）。

> 若用户更倾向自己 push，把 commit 留给用户推送，跳到 Step 4 由用户触发 Flux 同步后继续验证。

- [ ] **Step 4: 等 Flux 同步并核对集群 secret**

Run（轮询，约 1–2 分钟内生效）：

```bash
kubectl -n gitea get secret gitea-secret -o json | jq -r '.data | keys[]'
```

Expected: 5 个 key（base64 编码的 data 视图）：`GITEA__database__PASSWD`、`GITEA__server__LFS_JWT_SECRET`、`GITEA__security__INTERNAL_TOKEN`、`GITEA__oauth2__JWT_SECRET`、`GITEA__mailer__PASSWD`。

> 注：sops `stringData` 在 apply 后会被 Kubernetes 转为 `data`（base64），所以这里查 `.data`。

- [ ] **Step 5: 核对 Pod 因 reloader 滚动重启且健康**

Run:

```bash
kubectl -n gitea rollout status deploy/gitea --timeout=5m
kubectl -n gitea get pods -l app.kubernetes.io/name=gitea
```

Expected: rollout 成功；Pod Running 且 READY；无 CrashLoopBackOff。

- [ ] **Step 6: 健康核对（DB 连接 + HTTP）**

Run:

```bash
kubectl -n gitea exec deploy/gitea -- curl -sf http://localhost:3000/api/healthz >/dev/null && echo HEALTH_OK
```

Expected: `HEALTH_OK`（说明 DB 连接正常——database PASSWD 经 env 正确注入；若失败排查 env 是否覆盖生效）。

- [ ] **Step 7（可选）: 邮件发送核对**

触发一次 Gitea 邮件（如管理后台发测试邮件，或观察一次需邮件的事件），确认 SMTP PASSWD 经 env 注入后邮件能发出。若不方便触发，至少确认 Pod 日志无 SMTP 认证失败：

```bash
kubectl -n gitea logs deploy/gitea --tail=100 | grep -iE 'smtp|mailer|auth' || echo "no smtp errors"
```

Expected: 无 SMTP 认证失败类错误。

---

## Self-Review

**1. Spec coverage:**

- 5 处明文迁入 secret → Task 2（4 新增）+ Task 1（database 已有、核对一致） ✓
- ConfigMap 清空+注释+文件头 → Task 3 ✓
- 单 commit 避免中间态 → Task 4 Step 2 ✓
- 加密流程（解密→合并→加密）→ Task 2 Step 1/3/4/5 ✓
- 验证（sops -d / grep / kubectl / Pod 健康）→ Task 2 Step 6/7、Task 3 Step 7/8、Task 4 Step 4–7 ✓
- 非目标（不轮换、不清历史）→ 见 Global Constraints + spec ✓

**2. Placeholder scan:** secret 明文值用 `<placeholder>` 是**有意为之**（安全约束，明文不得进 git 跟踪的 plan 文件）；执行 agent 在 spec 阶段已读取 configmap 实际值。其余步骤命令、diff、期望输出均具体。无 TODO/TBD。

**3. Type consistency:** env var key 名在 Task 2（stringData）、Task 3（注释）、Task 4（kubectl keys）中一致：`GITEA__database__PASSWD`、`GITEA__server__LFS_JWT_SECRET`、`GITEA__security__INTERNAL_TOKEN`、`GITEA__oauth2__JWT_SECRET`、`GITEA__mailer__PASSWD`。section 用小写，与现有 `database` 风格一致。
