# home-ops: Casdoor → Rauthy + OPA 迁移（定稿）

**决策记录**：[ADR-0084](docs/adr/0084-rauthy-holds-the-directory.md)（目录 + OIDC 由 Rauthy 承担）
与 [ADR-0085](docs/adr/0085-envoy-answers-the-gate.md)（认证是 Envoy 原生 OIDC，授权是 OPA）。
本文是执行计划；冲突时以 ADR 为准，ADR 与实测冲突时以本文 §2 的实测为准并修正 ADR。

**范围**：换掉两件东西 —— 用户目录/OIDC 发行方（Casdoor → Rauthy）、门的实现
（Casdoor `/api/forward-auth` → Envoy `oidc` + OPA `ext_authz`）。**不换**：Envoy Gateway、HTTPRoute、
Gate Class、Machine Hop、`failOpen: false` 的形状、8 个 OIDC client 的应用侧身份（用户名仍是
`zhao`/`test`，见 D7）。

**动机（真实的两条）**：

1. Casdoor 的 MFA 与 LDAP 结构性互斥（`handleBind` 里 `IsMfaEnabled` → `InvalidCredentials`），
   所以 Jellyfin 和"目录上能开 MFA"只能二选一。Rauthy 的 LDAP bind 只认本地口令、**永远不做
   MFA**，所以两个需求同时成立 —— 而且不需要第二套口令。
2. 门的策略表在 Casdoor 的数据库里，仓库里那份 `init-data-configmap.yaml` 只是给 lint 读的镜像，
   而真正被门消费的是**打过补丁的 fork 镜像**（ADR-0079）。新的门把策略放回 git（Rego 表），
   认证交给边缘自己的 OIDC 过滤器。

---

## 1. 已拍板（本轮不再讨论）

| # | 决策 | 取值 | 出处 |
| --- | --- | --- | --- |
| D1 | 终局 | Rauthy（目录 + OIDC）+ Envoy 原生 OIDC（认证）+ OPA（授权）；Casdoor、Authelia 最终退役 | ADR-0084/0085 |
| D2 | 回滚 | Authelia 留到第二个浸泡期结束；Casdoor 先退、Authelia 后退，两次 PR | §10 |
| D3 | 门的实现 | Envoy `SecurityPolicy.oidc`（对 Rauthy）+ `extAuth.grpc` → OPA；`EnvoyProxy.filterOrder` 把 oauth2 提到 ext_authz 前 | ADR-0085 D1–D3 |
| D4 | 目录域名 | `idm.example.com`，`pub_url: https://idm.example.com` | ADR-0084 D1 |
| D5 | 目录对外 | `idm.example.com` → `edge: sso`（bypass 类）；LDAPS 6360 ClusterIP-only | ADR-0084 D2 |
| D6 | LDAP | Rauthy 自带只读 LDAPS；Jellyfin 一个 confidential client（`password` flow），子树 `cn=jellyfin,ou=clients,dc=rauthy,dc=internal`；bind 用 client secret | ADR-0084 D2 |
| D7 | 用户名 | 保持 `zhao`/`test`（`preferred_username` 是自由字段）；Jellyfin 的 `uid` = **PAM username**（每人的不可变小写名，admin 建） | ADR-0084 D3/D7 |
| D8 | MFA | 每用户自选（passkey/OTP）；`admin_force_mfa = true` 只管管理 UI；**LDAP bind 不走 MFA** | ADR-0084 D4 |
| D9 | 自助注册 | `user_registration.enable = true`，邮件激活 + PoW，无审批队列；`friends` 是唯一准入 | ADR-0084 D5 |
| D10 | 口令迁移 | 邮件自助重置（reset / magic link）；`test` 不迁移 | ADR-0084 D6/D10 |
| D11 | Jellyfin | 继续 LDAP 指向 Rauthy（0.38.4 起机密 client 的用户 bind 不要求同连接）；`LdapUidAttribute=uid`（保住已有映射） | §9 |
| D12 | 门的会话 | `cookieDomain: .<zone>` + 固定 `cookieNames.suffix` → **一次登录覆盖全部 gated 名**；不需要 authenticate 域名 | ADR-0085 D1 |
| D13 | 门的策略 | `apps/opa/configmap-policy.yaml`（Rego + hosts 表）是策略表；`edge:` 字段仍决定一行落到哪半边 | ADR-0085 D5/D6 |
| D14 | 4b/4c | 保留两个检查与编号：4b 读 OPA 的 hosts 表，4c 断言 Envoy 那半边（含 `filterOrder`） | ADR-0085 D5 |
| D15 | 目录状态 | **静态部分声明式**：`bootstrap_dir` 的 `clients.json`/`groups.json`/`roles.json`/`scopes.json` + `reconcile = true`（每次启动重放）；用户与 PAM username 走 admin API（runbook） | ADR-0084 D9 + §2.1 |
| D16 | 客户端验证 | 每个 client 显式设 **RS256**（Rauthy 默认是 EdDSA），矩阵缩成 3 格（redirect URI / secret 方式 / `groups` scope） | §4.3 |
| D17 | 分步 | 分阶段，每个 PR 一个回滚单位 | §4–§10 |
| D18 | 目录存储 | **Postgres on cnpg**（`hiqlite=false`，新库 `rauthy` + Role-Password Mirror）；单副本 | ADR-0084 D1 |
| D19 | 浸泡 | 门切换后两周 → 退 Casdoor → 再两周 → 退 Authelia | §10 |
| D20 | 公开面 | 本轮不动（tailnet-only）；`idm` 是 bypass 名字，不 `public: true` | ADR-0051 不变 |

---

## 2. 事实（源码 + 集群实测）

### 2.1 Rauthy v0.38.3（`/root/clone/rauthy` 实读）

- **LDAP**（`book/src/work/ldap.md`）：只读 LDAPS（隐式 TLS，无 StartTLS），`[ldap] enable/port/
  base_dn/cert_path/key_path`。**按 client 分子树**：`cn=<client_id>,ou=clients,<base>` 既是绑定 DN
  也是搜索基，下面 `ou=people`（`uid`/`mail`/`cn`/`displayName`/`givenName`/`sn`/`memberOf`/
  `entryUUID`）与 `ou=groups`（`cn`/`member`/`uniqueMember`）。service bind = client secret；
  用户 bind 必须建在已完成 service bind 的同一连接上（Jellyfin 插件就是这么做的）。搜索支持
  and/or/not/相等/存在/子串。**"LDAP binds cannot do MFA. A user with MFA or passkeys who also has a
  local password can log in with the password alone."** 只有**有本地口令且有 PAM username** 的用户
  才出现在目录里。
- **PAM**：PAM username 是 admin 建的、不可改的小写 Linux 名；没有它的用户不在目录里。
- **OIDC**：默认签名 **RS256**（另有 Ed25519 / ML-DSA）；PKCE 每 client 可选；`groups` claim 只在
  client 请求了 `groups` scope 时出现（`src/service/src/token_set.rs`）；`email_verified` 会发；
  `preferred_username` 是用户字段。
- **MFA**：`[mfa] admin_force_mfa`（默认 true）只管管理 UI；普通用户自己在仪表盘开 passkey/OTP
  —— **没有"全员强制"策略**，正好是我们要的"想设才设"。
- **注册**：`[user_registration] enable` + 邮件激活 + PoW（隐式 captcha）；有
  `domain_restriction` / `domain_blacklist` / `reserved_names`；**没有审批队列**。
- **存储**：默认 Hiqlite（内嵌单节点）；`hiqlite = false` 走 Postgres（`pg_host/pg_port/pg_user/
  pg_password/pg_db_name/pg_tls`）。注意：**`[cluster]` 段即使 `hiqlite=false` 也会被解析**
  （`rauthy_config.rs:3419` 无条件调用 `parse_hiqlite_config`），所以 `node_id`/`nodes`/
  `secret_raft`/`secret_api` 仍必须写，否则启动 panic。
- **必须配的**（`config_minimal.md`）：`server.pub_url`、`server.proxy_mode = true` +
  `server.trusted_proxies`（边缘 pod 网段）、`encryption.keys`/`key_active`、`email.*`（Mail Relay）、
  `webauthn.rp_id`/`rp_origin`、`bootstrap.admin_email`（+ 口令或 `bootstrap_dir` 的 `api_keys.json`）。
### 2.1b 实测部署事实（2026-12-15，集群里第一台 Rauthy，v0.38.3）

- **`serve` 是子命令**：`rauthy -c …` 报 `unexpected argument '--config'`；长选项是
  `--config-file` / `--secrets-file`，短选项 `-c` / `-s`。
- **`$SECRETS` 哨兵**：`[encryption] key_active = "$SECRETS"`、`keys = ["$SECRETS"]` 才会从
  secrets.toml 取值；不写哨兵 → 配置里的空值胜出，启动 panic
  `Missing 'encryption.keys' / 'encryption.key_active'`。
- **`[cluster]` 的 raft/api 密钥走 env**（`HQL_SECRET_RAFT` / `HQL_SECRET_API`）：它们在
  secrets.toml 里对 hiqlite 的解析器**不可见**（报 `cluster.secret_raft is a mandatory value`）。
- **`[bootstrap]` 不在 secrets 结构里**：secrets.toml 里的 `[bootstrap]` 被**静默忽略**；只能走
  config/env（`BOOTSTRAP_ADMIN_PASSWORD_PLAIN` / `BOOTSTRAP_API_KEY` / `BOOTSTRAP_API_KEY_SECRET`）。
- **`BOOTSTRAP_API_KEY` 是 base64 的单个 `ApiKeyRequest` 对象**（不是数组；数组会反序列化失败且
  **静默跳过**）。`api_key_secret` 单独给，≥64 字符。
- **`server.pub_url` 不含 scheme**（`idm.<zone>`）；**`webauthn.rp_origin` 必须带端口**
  （`https://idm.<zone>:443`，逐字节比对浏览器 origin）。
- **`email`**：`smtp_url` 设了就必须有 `smtp_username`；Mail Relay 是明文 → 必须
  `smtp_tls_mode = "danger-insecure"`，否则重试三次后进程被打死（"SMTP connection retries exceeded"）。
- **client 默认 EdDSA**（`access_token_alg` / `id_token_alg`）：全部显式设 **RS256**；默认 scopes
  已含 `groups`，默认 challenge `S256`。
- **`app.immich:///oauth-callback` 被 URI 校验拒**（要求非空 host）→ immich 少一条移动端重定向。
- **admin 创建的用户 `email_verified = false`**；`PUT /users/{id}` 可同时设口令、`email_verified`、
  `groups`、`user_values.preferred_username`。
- **失败请求会触发 IP 封禁**：`400 Invalid IP Address`（从 port-forward 直连、不在
  `trusted_proxies` 里）累计后返回 `429` + `x-retry-not-before`（~33h）；封禁在内存里，重启 pod 即清。
- **`[bootstrap] admin_email`** 必须是收得到信的地址；zhao 的邮箱不能与 admin 相同（admin 占
  `hello@<zone>`）。

- **forward-auth 不用**：它要求把 `/callback` 注入到**每个应用自己的 host** 上，文档自己写着
  "a native OIDC client should ALWAYS be preferred"。门走 Envoy OIDC + OPA，不需要它。
- **`bootstrap_dir` 是半个声明式入口**（`book/src/config/bootstrap.md`）：`clients.json` /
  `groups.json` / `roles.json` / `scopes.json` / `api_keys.json`；`[bootstrap] reconcile = true` 时
  前四个**每次启动重放**（缺的建、变的改、从不删除），`api_keys.json` 只在空库首启时读。用户与
  PAM username 不在其中 —— 那两样仍是 admin API 的运行时状态。这比计划原先写的"纯 runbook"好：
  client 与组可以进 git（JSON 里含 client secret，所以 SOPS）。

### 2.2 为什么不是 Kanidm（曾经测过，记下来免得回头重走）

本地起过 Kanidm（v1.13.0-dev）实测：主口令 fallback 让无 posix 口令的人用主口令 bind，**加了
TOTP 之后仍然能 bind**；用户自己开 posix 会 403（只有 operator 能开）；但**一旦 posix 口令存在，
LDAP 就只认它、主口令失效**。另外账号名是 SPN（`zhao@idm.<zone>`），OIDC 默认 ES256 + 强制
PKCE，8 个 client 要逐个验/降级。这三条（posix 陷阱、SPN、ES256 矩阵）是换 Rauthy 的原因。

### 2.3 门：实测（2026-12-15，本集群，临时命名空间，跑完即删）

- **Pomerium 被排除**：`authorize.Check` 被 `extAuthzTokenGate` 包着（metadata
  `x-pomerium-ext-authz-token` = HKDF(shared_secret)），Envoy Gateway v1.10.1 的 `extAuth.grpc`
  没有 metadata 入口 → 实测 `rpc error: Unauthenticated desc = invalid ext_authz token`。
- **Envoy Gateway + OPA 这条已通过**：

| 探针 | 结果 |
| --- | --- |
| bypass 名、无身份 | **200**（OPA 放行） |
| 需要身份的名、无身份 | **403**（默认拒绝） |
| 同一名 + fixture `x-id-token`（`groups: [friends]`） | **200**（header 到 OPA、签名验过、组规则命中） |
| gated 名、无 cookie | **302** 到 issuer 的 authorize，`code_challenge_method=S256`，cookie 在 `domain=<zone>` |
| 同一 gated 请求**去掉 `filterOrder`** | **403**（ext_authz 先跑，跳转没机会发生） |

三个连带结论：**route 级 `SecurityPolicy` 整体覆盖 Gateway 级**（所以 gated 路由的策略要重复
`extAuth` 块）；OIDC discovery 由**控制器**去取（issuer 必须在集群内可解析）；`filterOrder` 是
必需的（`EnvoyProxy.spec.filterOrder`：`oauth2` 在 `ext_authz` 之前）。运行中的数据面是 envoy
1.40.2（`forward_id_token` 自 1.39 起）。

---

## 3. 目标架构

```
浏览器/电视 ──▶ Edge (Envoy Gateway)
                  │ ① oauth2 过滤器（SecurityPolicy.oidc → Rauthy）：登录、cookie、把 ID token 放进 x-id-token
                  │ ② ext_authz（SecurityPolicy.extAuth.grpc → OPA）：Rego 表判 host/path/组
                  └──▶ 26 个 hostname 的 HTTPRoute（gated 5 个 / 其余直达）

Jellyfin ──LDAPS──▶ rauthy.rauthy.svc:6360 ──▶ cn=jellyfin,ou=clients,dc=rauthy,dc=internal
朋友/家人 ──(tailnet)──▶ idm.example.com：注册 → 邮件激活 → operator 加 friends
```

| 项 | 值 |
| --- | --- |
| Rauthy origin / pub_url | `https://idm.example.com`；**issuer = `https://idm.example.com/auth/v1/`**（带路径与尾斜杠，实测），discovery 在 `/.well-known/openid-configuration` 与 `/auth/v1/.well-known/openid-configuration` 都 200 |
| Rauthy 服务 | `rauthy.rauthy.svc:8080`（HTTP，边缘终结 TLS）、`:6360`（LDAPS，ClusterIP-only） |
| Rauthy DB | cnpg `rauthy` 库，用户 `rauthy`（Role-Password Mirror） |
| LDAP base | `dc=rauthy,dc=internal` |
| Jellyfin 的子树 | `cn=jellyfin,ou=clients,dc=rauthy,dc=internal` |
| OPA ext_authz | `opa.opa.svc:9191`（gRPC，ClusterIP-only，不挂 HTTPRoute） |
| 门的 OIDC client | `edge`（redirect URI = 5 个 gated host 的 `/oauth2/callback`，`groups` scope） |
| 门的会话 | cookie 域 `.<zone>`、后缀 `edge`；`logoutPath: /logout` |
| 组 | `friends`、`GrafanaAdmin`、`admins`、`JellyfinAdmin` |
| OIDC client | `outline` `immich` `openlist` `headlamp` `moviepilot` `grafana` `qui`（`dynacat` 已随 ADR-0081 退役）+ `edge` + `jellyfin` |
| claims | `preferred_username` = 用户名字段；`groups` 需 client 请求 `groups` scope；`email_verified` 会发 |

**为什么一个 client 挂 5 个 redirect URI 是可以的**：Rauthy 的 client 允许配多个 redirect URI；
这 5 个 host 是同一个边缘的 5 个门牌，是同一个客户端应用，不是 5 个应用。

**已知的身份断裂**（照 ADR-0077 的教训）：换 issuer = 换身份。grafana（`user_auth.auth_id`）、
immich（`user.oauthId`）、outline（`user_authentications`）要把 subject 改指 Rauthy 的 user id；
用户名这次**不变**（仍是 `zhao`），所以"按用户名找旧用户"的客户端（openlist 等）不受影响。

---

## 4. 阶段 0：spike（不碰 edge、不碰生产应用）

### 4.1 OPA + 过滤器顺序 —— **已做（2026-12-15），通过**

见 §2.3 的五条实测。临时命名空间已删。

### 4.2 OIDC 对 Rauthy（阶段 1/2 之后做，真登录）

- 未登录访问 gated 名 → 302 到 `https://idm.example.com/auth/v1/oidc/authorize?...`，带
  `code_challenge_method=S256`（若该 client 开 PKCE）与正确 `client_id`/`redirect_uri`；
- 登录（含开了 MFA 的账号）→ 回 `<gated-host>/oauth2/callback` → cookie 落在 `.<zone>`；
- 立刻访问**另一个** gated 名 → 不再跳（`cookieDomain` 生效）；
- `x-id-token` 出现在 OPA 输入里，`io.jwt.decode_verify` 用 Rauthy 的 JWKS（`/auth/v1/oidc/certs`）验过（`iss` = `.../auth/v1/`），
  `groups` 里有组（前提：client 有 `groups` scope）；
- `/logout` 清 cookie。

### 4.3 3 格客户端矩阵（8 个应用 client）

| client | redirect URI | secret 方式 | `groups` scope | 换 issuer 后的身份 |
| --- | --- | --- | --- | --- |
| outline | ? | ? | ? | `user_authentications` |
| immich | ? | ? | ? | `user.oauthId` → 新 `sub` |
| openlist | ? | ? | ? | 按用户名匹配（不变） |
| headlamp | ? | ? | ? | 无状态 |
| moviepilot | ? | ? | ? | 插件配置 |
| grafana | ? | **要** | **要** | `user_auth.auth_id` + role 映射 |
| qui | ? | ? | ? | 不存 subject |
| dynacat | ? | ? | ? | ConfigMap / 不存 subject |

**产出**：填完进本文（替换 `?`），否则不许开阶段 4。

---

## 5. 阶段 1：Rauthy 上集群（不动任何消费者）

### 5.1 文件

- `infrastructure/database/cnpg-cluster/pg-rauthy.yaml` + `role-password-rauthy.sops.yaml`
  （照 `pg-casdoor` 的形状，Role-Password Mirror，`reflection-auto-namespaces: "^rauthy$"`），
  `kustomization.yaml` 两行、`cluster-pg.yaml` 的 managed role 加 `rauthy`。
- `apps/rauthy/helmrelease.yaml`：
  - 镜像 `ghcr.io/sebadob/rauthy:<pin>`；单副本 Deployment（DB 在 pg，不需要 PVC，除 `bootstrap_dir`
    外无状态；如 Rauthy 需要写入目录，给一个小的 emptyDir 或 PVC，以首次启动日志为准）；
  - `config.toml` 走 ConfigMap：
    - `[server] scheme="http"`、`pub_url="https://idm.example.com"`、`proxy_mode=true`、
      `trusted_proxies`=边缘 pod 网段（`10.244.0.0/16`，与 ClientTrafficPolicy 同一个 KNOWN_NETWORK）；
    - `[database] hiqlite=false` + `pg_host="pg-rw.database.svc"`、`pg_user/pg_password/pg_db_name`
      （密码来自 `rauthy-role-password` 的镜像 Secret）；
    - `[cluster]` 单节点（`node_id=1`、`nodes=["1 localhost:8100 localhost:8200"]`）+
      `secret_raft`/`secret_api`（SOPS Secret）—— **即使 `hiqlite=false` 也必须写**（§2.1）；
    - `[encryption] keys`/`key_active`（SOPS）；
    - `[email]` → Mail Relay（`smtp_url="smtp-relay.smtp-relay.svc:25"`、`smtp_from="Rauthy <rauthy@<zone>>"`）；
    - `[webauthn] rp_id="idm.example.com"`、`rp_origin="https://idm.example.com"`；
    - `[ldap] enable=true`、`port=6360`、`base_dn="dc=idm,dc=example,dc=com"`、
      `cert_path`/`key_path` = 挂载的 `idm.example.com` 证书；
    - `[mfa] admin_force_mfa=true`；`[user_registration] enable=true`；
    - `[bootstrap] admin_email=…`（初始口令走 SOPS 或让它随机打到日志 —— 选前者）。
  - 探针 `GET /health`（或 `/ping`，以镜像为准）；`workers` 按 CPU；
  - **不要** `readOnlyRootFilesystem`，除非确认它只读（Rauthy 可能要写 `bootstrap_dir`/临时目录）。
- `apps/rauthy/httproute.yaml`：`idm.example.com`，`dynacat/audience: ops`。
- `apps/rauthy/certificate.yaml`：给 `idm.example.com` 的证书（集群既有 cert-manager 流程；
  HTTPRoute 用它，LDAPS 挂同一个 Secret）。
- `apps/rauthy/service.yaml`：8080（HTTPRoute 用）+ 6360（ClusterIP，**不挂 HTTPRoute**）。
- 注册表行（字母序 `r` 段）：`name: rauthy` / `path: apps/rauthy` / `edge: sso` /
  `deps: infra-database-cluster, reflector, edge`。

### 5.2 验收

首次启动日志：迁移已应用、admin 已 bootstrap、LDAPS 已监听；`curl -I https://idm.example.com/`
200；`kubectl -n rauthy exec deploy/rauthy -- …` 或集群内临时 pod 里
`ldapwhoami -H ldaps://rauthy.rauthy.svc:6360` 能通（认证要等 §6 建好 client 之后）；
`/oidc/.well-known/openid-configuration` 与 `/oidc/certs` 200。

**回滚**：删 `apps/rauthy/`、DB CR、注册表行。

---

## 6. 阶段 2：目录实体 + client + 注册/重置链路

### 6.1 实体（operator 手工，命令进 bootstrap 脚本；用 admin API + API key）

1. 首次启动的 admin 账号：在管理 UI 里按 `admin_force_mfa` 注册 passkey/OTP。
2. 组：`friends`、`GrafanaAdmin`、`admins`、`JellyfinAdmin`（Rauthy 的 groups）。
3. 人：`zhao`（email `hello@…`，`preferred_username=zhao`）+ **PAM username `zhao`**；`test` 不建。
4. 应用 client：8 个（§4.3 的矩阵）+ 门自己的 `edge`（5 个 redirect URI，`groups` scope）+ Jellyfin
   的 `jellyfin`（confidential，`password` flow，记下 client secret → SOPS）。
5. 每个用户开 MFA（可选，自选 passkey/OTP）；`admins` 成员的 `admin_force_mfa` 已在。
6. 用户组归属：`zhao` 进 `friends`/`admins`/`GrafanaAdmin`/`JellyfinAdmin`。

### 6.2 验收（不可跳过）

```sh
# 1) service bind：cn=jellyfin,ou=clients,dc=rauthy,dc=internal + client secret
ldapwhoami -H ldaps://rauthy.rauthy.svc:6360 -D 'cn=jellyfin,ou=clients,dc=rauthy,dc=internal' -w "$JELLYFIN_SECRET"
# 2) 搜索：(&(objectClass=inetOrgPerson)(uid=zhao)) 命中；memberOf 是组的 DN
ldapsearch -H ldaps://rauthy.rauthy.svc:6360 -D 'cn=jellyfin,ou=clients,...' -w "$SECRET" \
  -b 'cn=jellyfin,ou=clients,dc=rauthy,dc=internal' '(&(objectClass=inetOrgPerson)(uid=zhao))' uid mail memberOf
# 3) friends 过滤器（Jellyfin 会发的形状）：只返回 friends 成员
# 4) 非 friends 账号用同一过滤器：0 条
# 5) 用户 bind：同一连接先 service bind 再用户 bind（Jellyfin 插件行为）；错口令失败
# 6) 开了 TOTP/passkey 的 zhao 用口令 bind Jellyfin —— 仍然成功（本轮立身之本）
# 7) 注册：注册一个测试账号 → 激活邮件 → 设口令/passkey → 账号存在但不在任何组 →
#    进不去 OIDC client（无 scope/组）、进不去 Jellyfin（不在 friends）→ 删号
# 8) 重置：忘记密码邮件走 Mail Relay 到达
```

**回滚**：删实体（没有消费者）；DB 是 pg，cnpg 的备份/快照照旧。

---


### 6.3 阶段 2 执行记录（2026-12-15，集群里第一台 Rauthy）

Rauthy 已上集群并完成实体创建（**还没进 git 的对象是本地直连 apply 的**，见下）：

- 部署：`rauthy` ns、`pg-rauthy`（cnpg，`rauthy` role 经 targeted patch 进 live Cluster）、
  ConfigMap/Secret/Certificate/HTTPRoute/HelmRelease。实测启动踩的七个坑见 §2.1b。
- 证书：`idm.<zone>` 的 LE 证书由 DNS-01（Cloudflare）签发成功（CN=idm.<zone>）。
- 实体：组 `friends` / `GrafanaAdmin` / `admins` / `JellyfinAdmin`；用户 `zhao`
  （`zhao@<zone>`，`preferred_username=zhao`，四组，`email_verified=true`，有本地口令）+
  PAM username `zhao`（uid 100000）；admin 是 bootstrap 的 `hello@<zone>`。
- 9 个 client 建好并显式改 **RS256**：`edge`（5 个 gated 的 `/oauth2/callback`）、`jellyfin`（`password`
  flow）、7 个应用（`dynacat` 已退役）。`immich` 的 `app.immich:///oauth-callback` 被拒，已去掉。
- LDAP 探针（经 `ldap3` 打到 ClusterIP 6360，同一连接）：service bind ✓；`(objectClass=inetOrgPerson)`
  命中 `uid=zhao,...` 且 `memberOf` 四条组 DN ✓；`friends` 过滤器只返回 zhao ✓；用户 bind（正确口令
  ✓ / 错口令 ✗）✓。
- OIDC：discovery 200（issuer `https://idm.<zone>/auth/v1/`，scopes 含 `groups`，PKCE `S256`）；
  JWKS 200（RS256/RS384/RS512/EdDSA 四把 key，kid 各自不同）。

**还没做**：4.2 的真浏览器登录（要浏览器走完 authorize → 回调 → cookieDomain）、4.3 的 3 格矩阵
逐格填、MFA+TOTP 后再测 LDAP（Rauthy 文档说 LDAP 永不 MFA，但要在 `zhao` 开 TOTP 之后实测一次）、
`test` 用户不迁的确认。

**本地直连 apply 造成的、commit 后要收敛的两处**：① live 的 `Cluster/pg` `managed.roles` 是
JSON-patch 加的，commit 后由 Flux 的 `cluster-pg.yaml` 接回；② live 的 `apps/rauthy/*` 是
Dec 15 的初始版本加手工 patch，commit 后以 git 为准（差一个 `rauthy-tls` 的临时 wildcard 副本，
已被 LE 证书覆盖）。

### 6.4 OIDC client 的 live 设置（2026-12-16 登录排查后补）

Client 的 PKCE 与 grant 是 Rauthy 数据库里的 live 设置，**不在 git 里**——但没有它，重建后登录会以两条
很难读的报错失败。Rauthy 的 `challenge` 字段没有"可选"态：非空 = 必须带 `code_challenge`（且只接受列表
里的方法），空 = 不允许 PKCE。所以每个 client 必须按 app 的实际能力二选一：

| client | `challenges` | 依据 |
| --- | --- | --- |
| `edge`（Envoy oauth2 filter） | `S256` | 过滤器发 PKCE（实测 302 带 `code_challenge`）|
| `grafana` | `S256` | `use_pkce: true` |
| `outline` | `S256` | 实测 `/auth/oidc` 的 302 带 PKCE |
| `immich` | `S256` | `POST /api/oauth/authorize` 返回 `codeVerifier` |
| `qui` | `S256` | 读 discovery 的 `code_challenge_methods_supported` 后自动开 |
| `headlamp` | **无** | 后端 Go `x/oauth2` 不发 PKCE（实测 302 无 `code_challenge`）|
| `moviepilot` | **无** | OidcAuth 插件不发 |
| `openlist` | **无** | AList SSO 不发 |
| `jellyfin` | 无 | `password` flow，不走 authorize |

`flows_enabled`：7 个应用 client 都是 `["authorization_code", "refresh_token"]`（Rauthy 的 refresh grant
会在 `validate_flow` 里查这一项——只有 `authorization_code` 时刷新报 `'refresh_token' flow is not allowed`）；
`edge` 保持 `authorization_code`（过滤器不刷新）；`jellyfin` 只有 `password`。

**Jellyfin 的 `uid` 来自 PAM username，不是 `preferred_username`**：`directory::load` 的 uid 表是 `PamUser`
（`POST /pam/users {username, email}`）。删号/换邮箱后必须重建 PAM 用户，否则 LDAP 服务端 bind 照常成功、搜索
却返回 0 条（`Found no users matching <name>`），而 OIDC 一侧完全正常——`hello@` 换成新账号时就是这样踩的。

## 7. 阶段 3：OPA 上集群 + 边缘的两个改动（门还没切）

- `apps/opa/helmrelease.yaml`：`openpolicyagent/opa:<pin>-envoy`；`plugins.envoy_ext_authz_grpc.addr=:9191`、
  `path=envoy/authz/allow`；Service 只开 9191（ClusterIP）。
- `apps/opa/configmap-policy.yaml`：`policy.rego` + `hosts.json`（表）：bypass → allow；gated →
  `x-id-token` + `io.jwt.decode_verify`（JWKS 来自 Rauthy `/auth/v1/oidc/certs`，`iss` = `.../auth/v1/`，`http.send` + `cache`）+
  `groups` 要求；Machine Hop = path 级规则；默认拒绝。
- `infrastructure/edge/envoyproxy.yaml`：`filterOrder` 把 `envoy.filters.http.oauth2` 放在
  `envoy.filters.http.ext_authz` 之前（唯一一个非默认顺序，注释写清为什么）。
- `infrastructure/edge/securitypolicy.yaml`（**两个对象**，route 级会覆盖 Gateway 级）：
  - Gateway 级 `ext-auth`：`extAuth.grpc.backendRefs: opa:9191`、`failOpen: false`、
    `headersToExtAuth: [cookie, authorization, x-forwarded-for, x-forwarded-proto, x-id-token]`；
  - gated 级 `ext-auth-oidc`：`targetRefs` 列 5 个 gated HTTPRoute，内容 = 上面 `extAuth` 原样重复 +
    `oidc`（provider=Rauthy `https://idm.example.com`、`clientID=edge`、`clientSecret` Secret、
    `scopes: [openid, profile, email, groups]`、`cookieDomain: .<zone>`、`cookieNames.suffix: edge`、
    `forwardIDToken.header: x-id-token`、`logoutPath: /logout`）。
- 注册表行：`opa`（无 HTTPRoute，`deps: []`）。
- 阶段 2 的 client/组声明落在这里：`apps/rauthy/bootstrap/`（`clients.json` 等，含 secret 的那份进
  SOPS）+ `[bootstrap] bootstrap_dir = "/bootstrap"`、`reconcile = true`，挂载与 ConfigMap 同形。
- **Gate Model 改写（4b）**：`scripts/gatemodel.py` 的 reader 从 `init_data.json` 换成
  `apps/opa/configmap-policy.yaml` 里的 `hosts.json`；`gateclass.py` 四行表不动；4c 增加 `filterOrder`
  断言与两份 `extAuth` 块一致的断言。

**验收**：OPA Ready；`grpcurl` 打 9191 的 `Check` 用 fixture token 得到 `allowed: true`；validate 绿。

**回滚**：删 `apps/opa/`、删两条策略、`filterOrder` 回默认（门还是 Casdoor）。

---

### 7.1 阶段 3 执行记录（2026-12-15，OPA 与 Rego 表的交付；边缘改动留到门切换 PR）

- 镜像 `openpolicyagent/opa:1.23.2-envoy`；Rego 与 `hosts.json` 在 `apps/opa/configmap.yaml`（24 个 host：
  4 个 gated = `download`/`lanraragi`/`neokikoeru`/`syncthing`，其余 20 个 bypass —— `mdc` 随
  oh-my-mdc 退役，gate 的 redirectUri 里那条也要在门切换 PR 一并删）。
- 决策对象在 `envoy/authz/decision`（`allowed`/`http_status`/`body`）；未声明的 host 同样拒绝。
- **`io.jwt.decode_verify` 在本版 OPA 不接受 `jwks` 约束**（返回 undefined）：改成 `io.jwt.decode` 取
  header 的 `kid` → 选 JWK → `io.jwt.verify_rs256(tok, json.marshal(jwk))`（JWK 必须是 JSON **字符串**，
  对象形式也返回 undefined）→ 手动比 `iss`/`exp`。JWKS 走 `http.send` + `cache: true`（要
  `caching.inter_query_builtin_cache.max_size_bytes` 非 0，否则每次决策都重取），`iss` =
  `https://idm.<zone>/auth/v1/`。
- 本地 `opa eval` 五条：bypass allow ✓；gated 无 token 403 ✓；未声明 host 403 ✓；有效 RS256 token
  allow ✓；错 `iss` 403 ✓。
- **本 PR 不碰边缘**：`EnvoyProxy.filterOrder`、`SecurityPolicy` 的 `oidc` + `extAuth.grpc`、4b 的
  reader 换到这张表 —— 都在门切换那个 PR（否则 Casdoor 与 OPA 会同时是表）。

### 7.2 门切换 PR 的 lint 取舍（2026-12-16）

4b 在浸泡期**继续读 Casdoor 的 sites[]**（它是回滚表：`git revert` 后又是它回答门，所以必须继续和
注册表的 `edge:` 一致）；**live 表的断言放进 4c**：`hosts.json` ↔ 注册表（gated/bypass、Machine Hop
的 paths 两边一致、没有无路由的 host 行）、`extAuth.grpc` → `opa/opa:9191`、`headersToExtAuth` 含
`x-id-token`、`EnvoyProxy.filterOrder` 把 oauth2 放到 ext_authz 前、每个 gated 应用的 route 级
`SecurityPolicy`（`oidc` 带 issuer + `forwardIDToken: x-id-token`，且 `extAuth` 块与 Gateway 级
逐字节相同）。Authelia 退役时 4b 的 Casdoor reader 随它一起退，`hosts.json` 那条成为唯一的 bypass
断言。

## 8. 阶段 4：门切换（PR-gate）

一个 PR 合并 §7 的三处边缘改动（`filterOrder` + 新 SecurityPolicy + OPA 就位），并：

1. `apps/casdoor/` 的 forward-auth 不再被调用；**不删**（浸泡期回滚）。
2. `apps/casdoor/init-data-configmap.yaml` 的 Sites/Permissions 不再被 lint 读。

**验收**：5 个 gated 名未登录 302 到 Rauthy 的 authorize（PKCE）；登录后回跳、cookie 在 `.<zone>`；
登一个后访问另一个不再跳；21 个 bypass 名无 cookie 200；8 个 OIDC client 不经门；杀 OPA → 全部
503；停 Rauthy → 登录 302 无法完成；组策略不符 → 403 且 body 可读；validate 全绿。

**回滚**：`git revert` 这一个 PR；Casdoor 与 Authelia 都还在。

---

## 9. 阶段 5：Jellyfin —— 连接模型先撞了墙，0.38.4 修好了

**2026-12-16 实测到的阻塞（留档）**：插件的 `Authenticate()`（`jellyfin/jellyfin-plugin-ldapauth` 的
`LDAP-Auth/LDAPAuthenticationProviderPlugin.cs`，v23.0.0.0）在 `LocateLdapUser()` 里用一条连接做
service bind + 搜索（方法返回即 dispose），用户 bind 由 `ConnectToLdap(ldapUser.Dn, password)` **另开
一条新连接**。Rauthy 0.38.3 的 `user_bind_allowed`（`src/ldap/src/lib.rs:339`）= `!client.confidential ||
service_client == Some(client.id)`，于是机密 client 的用户 bind 被拒
（`user bind without a service bind for a confidential client`，插件侧 `Invalid Credentials (49)`）；
换成 public client 则 service bind 被拒、搜不到人。当时 Rauthy 没有开关，我开成
sebadob/rauthy#2111。

**修复**：它其实是 #2106 的重复 —— PR [sebadob/rauthy#2109](https://github.com/sebadob/rauthy/pull/2109)
（2026-12-15 合并）改掉了这条规则，并在同日发布 **v0.38.4**。CHANGELOG 原话：

> An LDAP user bind of a confidential client was only accepted on a connection that already did a
> service bind with the client secret, which broke apps like the Jellyfin LDAP plugin that bind the
> user on a fresh connection. **User binds now work on any connection**: the client secret still gates the
> service bind and with it the directory search, while a user bind only proves the user's own password and
> can only ever read that user's own entry.

所以 §9 的结论改为**可切**：镜像从 0.38.3 升到 **0.38.4**，Flux 滚动完成后按下面这组字段切插件
（PVC 上的 XML，不在 git 里；备份 `LDAP-Auth.xml.pre-rauthy` 保留）：

| 字段 | 值 |
|---|---|
| `LdapServer` / `LdapPort` / `UseSsl` | `rauthy.rauthy.svc` / `6360` / `true` |
| `SkipSslVerify` | `true`（证书是 `idm.<zone>`，连的是 svc 名） |
| `LdapBindUser` / `LdapBaseDn` / `LdapAdminBaseDn` | `cn=jellyfin,ou=clients,dc=rauthy,dc=internal` |
| `LdapBindPassword` | `jellyfin` client secret |
| `LdapSearchFilter` | `(&(objectClass=inetOrgPerson)(memberOf=cn=friends,ou=groups,cn=jellyfin,ou=clients,dc=rauthy,dc=internal))` |
| `LdapAdminFilter` | `(memberOf=cn=JellyfinAdmin,ou=groups,cn=jellyfin,ou=clients,dc=rauthy,dc=internal)` |
| `LdapUidAttribute` / `LdapUsernameAttribute` | `uid`（保住 `test`/`zhao` 两条既有映射） |
| `AllowPassChange` | `false` |

**验收（2026-12-16，0.38.4 滚动完成后实测）**：

- 两条连接形状直接验证：连接 #1 服务 bind + 搜索（`friends` 过滤器 → `uid=zhao,…` 唯一；`JellyfinAdmin`
  过滤器 → `uid=zhao,…`）；连接 #2 **新连接**用户 bind：zhao 正确口令 `True`、错口令 `False`。
- Jellyfin 插件（`LDAP-Auth.xml` 已写到 `rauthy.rauthy.svc:6360`，重启后文件保留）：
  `POST /Users/AuthenticateByName` `zhao` → **200**，用户 id 仍原值 `5d04a92a`（`name=zhao`、
  `IsAdministrator=true`），日志 `Authentication request for zhao has succeeded.`（插件配的
  `LdapUid=zhao` 映射因此保住）。
- `test` 搜不到（`Found no users matching test`）是 `friends` 过滤器在起作用 —— 它不在该组；同时记下
  一个 Rauthy 侧的坑：`uid=test` 的用户 bind 报 `invalid bind DN`（`resolve_email` 解析不了），
  因为该用户没有 `preferred_username` user_value。**以后建 Rauthy 用户必须给 `preferred_username`**
  （`update_zhao.py` 里就是这么写的），否则 LDAP 能搜到但 bind 不了。
- 开了 MFA 的 zhao 口令 bind：代码路径是 `bind()` 的 `password_login`（只校验口令，不要求第二因素），
  未另外用 TOTP 账户实测。

**这也让 §10 的 Casdoor 退役不再被 Jellyfin 卡住**：Casdoor 的 `idm` Site 与 `pg-casdoor` 按浸泡计划退。

## 10. 阶段 6：退役 —— Casdoor 与 Authelia 一起退（2026-12-16，浸泡取消）

**决定**：不再等 2 周浸泡，Casdoor 与 Authelia 同一个 PR 删（operator 2026-12-16）。OIDC 七个
client 已全部指向 Rauthy 并验证（#781/#784），门是 Envoy oidc + OPA（#776），Jellyfin 走 Rauthy
LDAPS（0.38.4，#778/#780）—— 两个旧组件没有消费者了。

PR 内容：`apps/casdoor/`、`apps/authelia/` 整个删；`pg-casdoor`/`pg-authelia` CR + 它们的
`role-password` SOPS + `cluster-pg.yaml` 的 managed role 两行；注册表两行、lanraragi/syncthing 的
`deps: authelia`；OPA `hosts.json` 的 `authelia.` / `casdoor.` 两行；lint check 25（`checks/casdoor.py`）
与 check 4b（`gate_bypass`）退役，`gatemodel.py` 的 Casdoor Site/Application/Permission reader 删掉
（`read_opa_hosts`/`diagnose_hosts_table`/`diagnose_filter_order`/`diagnose_gated_policies` 保留）；
`rowschemamodel.PROTECTED_PUBLIC_NAMES` 从 `authelia` 改 `rauthy`；测试与 golden 同步；CONTEXT.md
（Gate Model / Ext Auth / User Directory / OIDC Provider / Machine Hop / Gate Class / Host Class）与
ADR-0069/0077/0078 加 "superseded" 状态行。

**合并后的集群侧收尾（不在 git，因为 prune 标记挡住了自动删）**：

1. `kubectl delete ns casdoor authelia`（两个 Namespace 带 `prune: disabled`，Flux 不会删）；
2. `DROP DATABASE casdoor; DROP DATABASE authelia; DROP ROLE casdoor; DROP ROLE authelia;`
   （`cluster-pg.yaml` 的注释：managed role 行删除不会 reap，Database CR 先删再 DROP ROLE）；
3. 清掉 `pg` 里遗留的 Casdoor/Authelia 对象（上面两条 SQL 就是全部）。

**回滚**：`git revert` 该 PR 即恢复 apps/DB 声明；因为上面的手工删除不可逆，回滚后要重建
Casdoor/Authelia 的数据库与 secret（两边的 SOPS 值在 git 历史里）。

**实测（2026-12-16，合并 `a3f21e91` 之后）**：

```bash
flux delete kustomization casdoor  -n flux-system --silent   # 数秒；finalizer 按 inventory prune 干净
flux delete kustomization authelia -n flux-system --silent
kubectl delete ns casdoor authelia                            # Namespace 是模板对象，prune: disabled
# cnpg Database CR 随 infra-database-cluster 的 reconcile 自动消失；pg 里的库/角色不会
kubectl -n database exec pg-1 -- psql -U postgres -c \
  'DROP DATABASE IF EXISTS casdoor WITH (FORCE); DROP DATABASE IF EXISTS authelia WITH (FORCE);
   DROP ROLE IF EXISTS casdoor; DROP ROLE IF EXISTS authelia;'
```

| 项 | 结果 |
| --- | --- |
| Kustomizations `casdoor` / `authelia` | 合并后先变成 `path not found`（行删了，KS 不自动退）→ 手工 `flux delete` 后 inventory 全清 |
| Namespace | 两个都带 `prune: disabled`，Flux 不删 → 手工 `kubectl delete ns` |
| cnpg `Database` CR | 随 `infra-database-cluster` 的 reconcile 自动删（Terminating 数秒） |
| pg 里的库/角色 | **finalizer 只删了 CR，没有都 DROP**：`casdoor` 库与两个 role 都还在（可连会话挡住了），`authelia` 库已删 → 手工 `DROP DATABASE … WITH (FORCE)` + `DROP ROLE`，之后 `pg_database`/`pg_roles` 均无残留 |
| 其它残留 | 无 PVC/PV、无 Certificate、无 HelmRelease/Secret |
| OPA `hosts.json` | 24 → 22 行（`authelia.`/`casdoor.` 去掉） |
| 门 | 4 个 gated → 302 `https://idm.<zone>/auth/v1/oidc/authorize?client_id=edge&code_challenge=…`；`whoami`/`immich` 200；`idm` 301 |

## 11. 能力边界（写下来免得下次重踩）

1. **Rauthy 的 LDAP 只读**：Simple bind / search / unbind / RootDSE / WhoAmI；其余 `unwillingToPerform`。
   没有 PasswordModify → 改密入口不能有。
2. **只有"有本地口令 + 有 PAM username"的用户**在目录里；passkey-only 或上游 IdP-only 的账号不在。
3. **用户 bind 必须建在已 service bind 的同一连接上**（Jellyfin 插件就是这么做的）；public client
   才能"裸"绑。
4. **LDAP 不走 MFA**（这正是我们要的）——所以 `zhao` 开 TOTP 之后 Jellyfin 照登。
5. **`[cluster]` 段即使 Postgres 也必填**，否则启动 panic。
6. **`groups` claim 要 client 请求 `groups` scope**；`email_verified` 会发（apiserver 要求）。
7. **forward-auth 不用**：它要往每个应用 host 注入 `/callback`，文档也劝退。
8. **过滤器顺序**：Envoy Gateway 默认 ext_authz 先于 oauth2；不移 oauth2，OPA 永远看不到身份。
9. **route 级 SecurityPolicy 覆盖 Gateway 级**：gated 那份必须重复 `extAuth` 块。
10. **Pomerium 的 token 闸**：它的 authorize 只服务它自己的 Envoy（`initial_metadata`）。

---

## 12. 明确不做

- 不在本轮重开公开面（ADR-0051 的 `public: true`）。
- 不把 Jellyfin 换 OIDC 插件（LDAP 这条路 Rauthy 已按它设计）。
- 不使用 Rauthy 的 forward-auth（理由见 §11.7）。
- 不用 Hiqlite（用 cnpg 的 Postgres，理由是备份/快照走集群既有路径）。
- 不用 Pomerium（实测被 token 闸挡死；反代形状否掉）。
- 不用 Kanidm（posix 陷阱 + SPN + ES256 矩阵，见 §2.2）。
- 不迁移 Casdoor 的口令哈希（bcrypt）。
- 不保留 `lldap_*` 组与 `admin` 历史账号。

---

## 13. 工作量（估）

- 阶段 0：OPA/顺序 spike 已做；OIDC 实测 2 小时；3 格矩阵 1~2 小时
- 阶段 1：2~3 小时（pg 库 + SOPS + Deployment + 证书 + 注册表 + validate）
- 阶段 2：2~3 小时（实体、API key bootstrap 脚本、验收探针、注册/重置链路）
- 阶段 3：半天（OPA + Rego 表 + filterOrder + 两条策略 + Gate Model 改写 + 测试）
- 阶段 4：2 小时（边缘改动一起合并 + 逐条验收）
- 阶段 5：1 小时 + 真人验证
- 阶段 6：两周 + 两周浸泡 + 两个退役 PR

---

## 14. 落地时的 CONTEXT.md 改动（跟着 PR 走，不提前写）

- 阶段 1 的 PR：`User Directory` 段改成 Rauthy（`idm.example.com`、只读 LDAPS 6360、按 client 的
  子树 `cn=<client>,ou=clients,<base>`、**LDAP 不走 MFA**、PAM username 是 LDAP 的 `uid`）。
- 阶段 3/4 的 PR：`Ext Auth` 段改成 OPA；`Gate Model` 改读 `apps/opa/configmap-policy.yaml`；新增
  **Policy Row**（Rego 表的一行）、**Gate Session**（`cookieDomain` 覆盖整个 zone）、
  **Gate Filter Order**（oauth2 必须在 ext_authz 之前）、**PAM Username**（Rauthy 的用户在 LDAP 里的
  唯一名，admin 建、不可改）。
- 阶段 6 的 PR：`OIDC Provider` 段改成 Rauthy；删掉/改写所有 "Casdoor" 与 "Authelia" 的现在时。

---

## 15. 回滚总表

| 阶段 | 回滚 | 代价 |
| --- | --- | --- |
| 0 spike | 删命名空间 | 无 |
| 1 Rauthy | 删 `apps/rauthy/`、DB CR、行 | 无（没人读它） |
| 2 实体 | 删实体（DB 是 pg，快照在） | 无 |
| 3 OPA + 边缘改动 | 删 `apps/opa/`、删两条策略、`filterOrder` 回默认 | 无（门还是 Casdoor） |
| 4 门 | `git revert` 一个 PR | 回到 Casdoor forward-auth（fork 镜像还得在） |
| 5 Jellyfin | `cp` 回 XML + 重启 | 回到 Casdoor 目录（Casdoor 还在） |
| 6 退 Casdoor | 重建（`init_data` 在 git，用户/口令要重设） | 高，所以浸泡两周 |
| 6 退 Authelia | 重建（同理） | 高，所以第二个浸泡期 |
