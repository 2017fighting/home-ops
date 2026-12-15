# home-ops: lldap → Casdoor 迁移（定稿）

**范围：本轮只换目录。** Authelia 继续做 ext-authz 门 + OIDC 提供方，11 个 OIDC 客户端、Edge 的 SecurityPolicy、ACL 语义全部不动。Casdoor 只承担"用户目录"和"自助注册/审批"。

**动机（真实的一条，也是唯一值得做的一条）：** Authelia 不支持注册，加人只能由 operator 手动往 lldap 里建号；Casdoor 有注册流程、注册审批、以及 QQ/微信登录的接口，能把"朋友家人自己注册"这件事从 operator 手上拿走。**不是功能平替**：切过去会失去 Authelia 界面内的改密/忘记密码、失去 Jellyfin 内的改密、且 MFA 永远不能开（见 §11）。

---

## 1. 已拍板（本轮不再讨论）

| # | 决策 | 取值 |
| --- | --- | --- |
| D1 | 密码路线 | **方案 A**：全员重设，不保留 lldap 的 OPAQUE 记录，不做密码代理 |
| D2 | 绑定账号权限 | **接受** Casdoor 没有只读绑定账号，两个绑定账号必须是组织管理员 |
| D3 | Jellyfin 映射键 | `LdapUidAttribute=cn`、`LdapUsernameAttribute=cn`（现有 `<LdapUid>test</LdapUid>` 映射继续命中，零回捞） |
| D4 | Jellyfin 准入 | **保住 friends-only**：`(memberof=cn=friends,ou=people,dc=homelab,dc=com)` |
| D5 | Jellyfin 管理员 | 保持 memberOf，只把 DN 后缀从 `ou=groups` 改成 `ou=people`；`EnableLdapAdminFilterMemberUid` 保持 false |
| D6 | 对外可达性 | 本轮 **tailnet-only**（`edge: sso`、无 `public:`），公网朋友打不开是已知限制 |
| D7 | 注册 | **本轮就开** `EnableSignUp` + `SignupApproval`，`DefaultGroup` 留空（注册不带来任何权限）；入 `friends` 靠人工 |
| D8 | 注册审批 | 开审批；新用户必须先设口令（`NeedUpdatePassword` 机制，见 §11.2） |
| D9 | 目录内容 | zhao + test 两个真人；绑定账号 authelia、jellyfin-lldap-admin；组 friends / GrafanaAdmin / admins / JellyfinAdmin；**不迁** lldap 的 `admin` 与三个 `lldap_*` 组 |
| D10 | Authelia 身份 | `attributes.username: cn`，`cn` 与 `mail` 都能登录，`display_name: displayName`（zhao 的 displayName 保留 `raincore`） |
| D11 | Authelia 改密入口 | `password_reset.custom_url` 指向 Casdoor；`password_change.disable: true`（该键没有 custom_url） |
| D12 | 切流窗口 | 一个窗口一次性完成（2 人） |
| D13 | lldap 下线 | 浸泡 **两周** 后一次性下线，PVC 先快照 |
| D14 | MFA | **永不开**（Casdoor 开 MFA = 该用户 LDAP bind 直接被拒） |
| D15 | 替换 Authelia | **本轮不做**。作为后续独立项目，第一步是一次 spike（见 §12） |
| D16 | 文档 | ADR `0069`（0068 已被占用）+ CONTEXT.md 术语，写进阶段 1 的 PR |

---

## 2. 对上一版方案的事实修正

上一版有十处与仓库/线上/上游源码不符，全部已核实并改正文：

| # | 上一版说法 | 事实 |
| --- | --- | --- |
| F1 | Jellyfin 绑定账号是 `jellyfin` | 线上是 **`jellyfin-lldap-admin`**（`LDAP-Auth.xml` 里已有口令 `mD4k…`） |
| F2 | `AllowPassChange` 必须保持 false | 现状是 **true**（lldap 支持 PasswordModify）；**改 false 的结论对，现状描述错** |
| F3 | `LdapSearchFilter` 改成 `(objectClass=posixAccount)` | 现状是 **`(memberof=cn=friends,ou=groups,…)`**——只有 friends 能登。改成 objectClass 会悄悄放开给全部目录账号（含绑定账号） |
| F4 | Casdoor 没有 `member`/`uniqueMember`/`groupOfUniqueNames`（对），暗示组关系无法下发 | Casdoor **会发 `memberOf`**（v4.34.0 的 `ldap/util.go`，每个组一条，DN 形式），且过滤器里的 `memberOf` 等值查询被**特判**成"该组成员"。friends 准入与 JellyfinAdmin 判定都能原样平移 |
| F5 | Authelia 的 RootDSE 发现失败只打 warning | 默认 **致命**（`permit_feature_detection_failure: false`）。必须显式置 `true` |
| F6 | 只建 `friends` 一个组 | 漏了 **`GrafanaAdmin` / `admins`**：`infrastructure/monitoring/helmrelease.yaml` 的 `role_attribute_path` 在读它们，只建 friends 会让 zhao 掉 Grafana 管理员 |
| F7 | 新 ADR 是 `0068` | 0068 已被 `0068-requests-are-measurements-in-a-pooldefaults-map.md` 占用 → **0069** |
| F8 | `select username from jellyfin_users` | 表名是 **`"Users"`**；且只有 `zhao`、`test` 两行 → 真人 2 个，不是 3~5 个 |
| F9 | `LdapAdminFilter` 留默认值会降权，所以设 `_disabled_` | 现状既不是默认值也不是 `_disabled_`；而且 Casdoor 侧有更好的解（D5）。另外 `_disabled_` 的语义是"完全跳过管理权同步"（我读了插件源码），确实是冻结而非降权 |
| F10 | Jellyfin 绑定账号/搜索结果/权限"没问题" | 有两格没写：`LdapSearchAttributes` 才是**输入匹配**用的（不是 `LdapUidAttribute`），而 Casdoor 把 `uid` 过滤翻译成 `name` 列 → `uid, mail` 可原样保留 |

已核实**成立**的部分（不再重复论证）：Casdoor 只注册 Bind + Search（无 Modify/PasswordModify）；绑定 DN 必须有 `cn=`、`ou=` 是组织名；绑定账号必须是 org admin；`uid` 属性值 = `user.Id`（UUID）；`objectClass=posixAccount` 被认、`person` 会让整个 filter 变 `1 != 1`。

---

## 3. 目标架构

```
浏览器/电视 ──▶ Edge (Envoy) ──ext_authz──▶ Authelia ──LDAP──▶ Casdoor :3890
                                              └─OIDC─▶ 11 个应用（不动）
Jellyfin 客户端 ──LDAP──▶ Casdoor :3890
朋友/家人 ──(tailnet)──▶ casdoor.example.com：注册 → 审批 → 设口令 → friends 组
```

命名与 DN（组织名就叫 `people`，DN 形状与今天一致）：

```
Casdoor 组织: people            ← 就是 DN 里的 ou
用户 DN:      uid=<uuid>,cn=zhao,ou=people,dc=homelab,dc=com
绑定 DN:      cn=authelia,ou=people,dc=homelab,dc=com
组 DN:        cn=friends,ou=people,dc=homelab,dc=com
地址:         ldap://casdoor.casdoor.svc:3890   （ClusterIP-only，不挂 HTTPRoute）
```

绑定用 `cn=` 形状；但 Authelia 拿到的用户条目 DN 是 `uid=<uuid>,cn=zhao,…`，Casdoor 的 `getNameAndOrgFromDN` 取的是 `cn` 与 `ou`、忽略 `uid`，所以**用户条目 DN 本身也能绑定**（已读源码确认）。

---

## 4. 阶段 0：预检（已完成，留作记录）

已经跑过的读数（2026-12-10，`home-ops` context）：

- lldap 用户 5 行：`admin`、`authelia`(bind)、`jellyfin-lldap-admin`(bind)、`test`、`zhao`(display_name `raincore`)
- 组：`friends`=5、`GrafanaAdmin`=4、`admins`=6、`JellyfinAdmin`=7（另有 lldap 自用 1/2/3）
- memberships：zhao→4,5,6,7；test→5；两个绑定账号→2
- Jellyfin `"Users"`：`zhao`、`test`；插件 XML 只有 `test` 一条 LdapUsers 映射
- 用户名/display_name 里**没有逗号**（DN 拆分安全）

仍要在阶段 1 之前补的两件事：

1. 备份 `LDAP-Auth.xml`：`kubectl -n jellyfin exec deploy/jellyfin -- cat /config/plugins/configurations/LDAP-Auth.xml > /tmp/LDAP-Auth.xml.bak`
2. 记录 Jellyfin 用户名集合（`select "Username" from "Users"`），阶段 4 之后 diff，必须仍然只有这两行 → 不许出现新用户。

---

## 5. 阶段 1：部署 Casdoor（不动任何消费者）

### 5.1 数据库（照 `pg-lldap`）

- `infrastructure/database/cnpg-cluster/pg-casdoor.yaml`（`name: casdoor` / `owner: casdoor` / `cluster.name: pg` / `databaseReclaimPolicy: delete`）
- `role-password-casdoor.sops.yaml`（照 role-lldap：`type: kubernetes.io/basic-auth`、`stringData.username/password`、`cnpg.io/reload: "true"`、三条 reflector 注解、`reflection-auto-namespaces: "^casdoor$"`）
- `kustomization.yaml` 加这两行（role 在 pg 之前，和现有顺序一致）
- `cluster-pg.yaml` 的 `spec.managed.roles` 加 `casdoor` 行（`login: true`，`passwordSecret.name: casdoor-role-password`）

Casdoor 的 `-createDatabase` 默认 false，库必须由 Database CR 建；表由 Casdoor 启动时的 xorm Sync 自建，所以 `casdoor` 角色必须是库 owner。

### 5.2 应用 `apps/casdoor/`

镜像 `casbin/casdoor:v4.34.0`（tag 固定，与仓库其它 app 一致；本轮的事实核查也是照这个 tag 做的）。

- 端口：`http: 8000`（给 HTTPRoute）、`ldap: 3890`（ClusterIP-only，**绝不挂 HTTPRoute**）
- 全 env 配置（`conf.GetConfigString` 先读环境变量，不需要挂 `app.conf`）：
  - `driverName: postgres`、`dbName: casdoor`、`dataSourceName: host=pg-rw.database.svc port=5432 user=casdoor password=$(CASDOOR_DB_PASSWORD) dbname=casdoor sslmode=disable`（`$(VAR)` 顺序展开，`CASDOOR_DB_PASSWORD` 必须写在它前面，取自 `casdoor-role-password` 的镜像 Secret）
  - `ldapServerPort: "3890"`，`httpport: "8000"`，`runmode: "prod"`，`origin: https://casdoor.example.com`
  - `initAdminPassword` 来自 `casdoor-secret`
- 探针 `/api/health`（8000），`startupProbe.failureThreshold: 60`；`strategy: Recreate`，单副本
- `runAsUser/runAsGroup: 1000`、`fsGroup: 1000`、`/files` 挂 `emptyDir`；**不设** `readOnlyRootFilesystem`
- `apps/casdoor/casdoor-secret.sops.yaml`：`CASDOOR_INIT_ADMIN_PASSWORD`、`CASDOOR_LDAP_BIND_PASSWORD_AUTHELIA`、`CASDOOR_LDAP_BIND_PASSWORD_JELLYFIN`（后两个只为本仓库留存灾后重建用；Casdoor 自己存 bcrypt）
- `apps/casdoor/httproute.yaml`：`casdoor.example.com`，`dynacat/audience: ops`，`dynacat/icon: mdi:shield-account`
- App Registry 加行（字母序，`b` 段）：`name: casdoor` / `path: apps/casdoor` / `edge: sso` / `deps: infra-database-cluster, reflector, edge`
- `apps/authelia/configmap.yaml` 的 bypass 列表加 `'casdoor.example.com'`（IdP 被门挡就是循环）——lint 4b/4c 要求它与注册表一致，**必须同一个 PR**

### 5.3 目录实体（Casdoor 里手工建，阶段 1 PR 之后）

1. 组织 `people`；`passwordType: bcrypt`；`ldapAttributes` 留空（= 全部允许）；`enableLdapPassword: false`
2. 应用 `people-app`（属于 `people`）：`enableSignUp: true`、`signupApproval: true`、`defaultGroup` 空、redirect URIs 至少含 `https://casdoor.example.com/caswaf-handler`（本轮用不到，但注册后落地页要用）
3. **组织的 `defaultApplication` 与每个用户的 `signupApplication` 都必须指向一个真实存在的应用** —— 否则每次 bind 都会因为 `the application for user … is not found` 被当成密码错误（读源码确认的硬前提）
4. 用户：`zhao`(hello@, displayName `raincore`)、`test`(test@)、`authelia`(authelia@, `isAdmin: true`)、`jellyfin-lldap-admin`(no-reply@, `isAdmin: true`)。两个绑定账号**不设 MFA**
5. 组：`friends`(gidNumber 5)、`GrafanaAdmin`(4)、`admins`(6)、`JellyfinAdmin`(7)，成员按现 `memberships` 补齐。gidNumber 显式写，别让它落到 FNV 哈希
6. 口令：见 §7（方案 A）

---

## 6. 阶段 2：验收（不可跳过）

`ldapsearch` 只能从集群内跑（3890 是 ClusterIP）：`kubectl run -it --rm ldapdbg --image=alpine:3 --restart=Never -- sh`，进去 `apk add openldap-clients`。

```sh
# 1) 绑定（cn=，不是 uid=）+ 用户条目：必须命中 zhao，且 cn=zhao / uid=<uuid> / mail 都在
ldapsearch -x -H ldap://casdoor.casdoor.svc:3890 \
  -D 'cn=authelia,ou=people,dc=homelab,dc=com' -w "$PW_AUTHELIA" \
  -b 'ou=people,dc=homelab,dc=com' '(&(objectClass=posixAccount)(cn=zhao))' cn uid mail displayName memberOf

# 2) friends 组：必须命中，cn=friends，memberUid 里有 zhao 和 test
ldapsearch -x -H ldap://casdoor.casdoor.svc:3890 \
  -D 'cn=authelia,ou=people,dc=homelab,dc=com' -w "$PW_AUTHELIA" \
  -b 'ou=people,dc=homelab,dc=com' '(&(objectClass=posixGroup)(cn=friends))' cn gidNumber memberUid

# 3) friends 准入 filter（Jellyfin 会发的那个形状）：必须只返回 friends 成员
ldapsearch -x -H ldap://casdoor.casdoor.svc:3890 \
  -D 'cn=authelia,ou=people,dc=homelab,dc=com' -w "$PW_AUTHELIA" \
  -b 'ou=people,dc=homelab,dc=com' \
  '(&(memberof=cn=friends,ou=people,dc=homelab,dc=com)(|(uid=zhao)(mail=zhao)))' cn uid

# 4) 一个非 friends 用户（例如 authelia 自己）用 3) 的 filter 必须 0 条
# 5) 用户口令路径：用第 1 步返回的条目 DN 绑定（uid=<uuid>,cn=zhao,…），再查自己
ldapsearch -x -H ldap://casdoor.casdoor.svc:3890 \
  -D 'uid=<第1步的 uid>,cn=zhao,ou=people,dc=homelab,dc=com' -w "$PW_ZHAO" \
  -b 'ou=people,dc=homelab,dc=com' '(cn=zhao)' cn mail
```

用 `ldapsearch` 而不是 `ldapwhoami`：Casdoor 只注册了 Bind + Search，WhoAmI 扩展操作会让"bind 成功也报错"。

任一条 0 结果 → 是 filter 里用了 Casdoor 不认的属性（`person`、`member`）或绑定账号不是 org admin。

**注册链路也要在阶段 2 验**（这是本轮唯一的真实收益）：注册一个测试账号 → 确认签收 `RequiredUpdatePassword`／无法拿到会话 → 能自己设口令 → bind 成功 → 不在 friends 时 Jellyfin 登不进、Authelia 门户能进但 default deny。`signupApproval` 是否自动置 `NeedUpdatePassword` **未验证**（`ApplySignupApproval` 的函数体没找到）；不成立就用管理员接口给新用户打标记。

---

## 7. 阶段 3：切 Authelia（唯一改两个文件）

`apps/authelia/configmap.yaml` 的 `authentication_backend`：

```yaml
    authentication_backend:
      password_reset:
        # Casdoor 的 LDAP 只读；入口保留，跳到唯一能改密码的地方
        custom_url: 'https://casdoor.example.com/login'
      password_change:
        disable: true          # 该键没有 custom_url，只能关
      ldap:
        implementation: 'custom'   # 不能用 lldap：它注入 (objectClass=person)，Casdoor 会翻成 1 != 1
        address: 'ldap://casdoor.casdoor.svc:3890'
        base_dn: 'dc=homelab,dc=com'
        additional_users_dn: 'ou=people'
        additional_groups_dn: 'ou=people'
        user: 'cn=authelia,ou=people,dc=homelab,dc=com'
        # 口令仍走 AUTHELIA_AUTHENTICATION_BACKEND_LDAP_PASSWORD；换 SOPS 里的值，key 名不变
        users_filter: '(&(|({username_attribute}={input})({mail_attribute}={input}))(objectClass=posixAccount))'
        groups_filter: '(&(objectClass=posixGroup)(memberUid={username}))'
        group_search_mode: 'filter'
        # Casdoor 的 RootDSE 发现不完整；不置 true 时启动即失败
        permit_feature_detection_failure: true
        # pooling 保持关闭：池化健康检查打 RootDSE，Casdoor 那边永远 false
        pooling:
          enable: false
        attributes:
          username: 'cn'        # uid 是 UUID；写成 uid 会让 Remote-User 变 UUID，user:zhao 静默失效
          display_name: 'displayName'
          mail: 'mail'
          group_name: 'cn'
```

`apps/authelia/authelia-secret.sops.yaml` 里把 `AUTHELIA_AUTHENTICATION_BACKEND_LDAP_PASSWORD` 换成 Casdoor 中 `authelia` 的口令（key 不变，HelmRelease 不动）。

验收：`authelia.example.com` 能登（2FA 在 Authelia 自己的库里，用户名不变就不受影响）→ 一个 gated 应用过门且 `Remote-User: zhao` → 一个 OIDC 应用（immich 或 outline）能登 → dynacat 的 groups 里有 `friends` → Grafana 里 zhao 仍是 Admin（验证 `GrafanaAdmin`/`admins` 组真的搬过来了）→ 日志里只剩可预期的发现类 warning。

回滚：`git revert` 这一个 commit；SOPS 里的旧口令不要删。

---

## 8. 阶段 4：切 Jellyfin

插件配置在 `/config/plugins/configurations/LDAP-Auth.xml`（PVC，**不在 git**）。改前先备份。

| 字段 | 新值 |
| --- | --- |
| `LdapServer` | `casdoor.casdoor.svc` |
| `LdapPort` | `3890` |
| `UseSsl` / `UseStartTls` | `false` / `false` |
| `LdapBaseDn` | `ou=people,dc=homelab,dc=com` |
| `LdapBindUser` | `cn=jellyfin-lldap-admin,ou=people,dc=homelab,dc=com` |
| `LdapBindPassword` | Casdoor 里该账号的口令 |
| `LdapSearchFilter` | `(memberof=cn=friends,ou=people,dc=homelab,dc=com)` |
| `LdapSearchAttributes` | `uid, mail`（**不用改**：Casdoor 把 `uid` 过滤翻成 `name` 列，仍是登录名匹配） |
| `LdapUidAttribute` | `cn` |
| `LdapUsernameAttribute` | `cn` |
| `LdapAdminBaseDn` | `ou=people,dc=homelab,dc=com` |
| `LdapAdminFilter` | `(memberof=cn=JellyfinAdmin,ou=people,dc=homelab,dc=com)` |
| `EnableLdapAdminFilterMemberUid` | `false`（保持） |
| `AllowPassChange` | **`false`**（LdapUidAttribute 变了，这条也变了：Casdoor 无 PasswordModify） |
| `CreateUsersFromLdap` | `true`（保持） |
| `EnableLdapProfileImageSync` | `true`（Casdoor 不发布 `jpegphoto` → 没有新图；`RemoveImagesNotInLdap: false` 保证旧图不被删） |

`LdapUidAttribute=cn` 意味着映射键就是用户名：`test` 的既有映射直接命中；`zhao` 本来就没有映射，走 `GetUserByName("zhao")` 回捞（要求该 Jellyfin 用户的 `AuthenticationProviderId` 是本插件，线上满足）。

验收：`zhao` 能登且**仍是管理员**；`test` 能登且**还是原来那个 Jellyfin 用户**（播放记录/收藏/启用文件夹都在）；`"Users"` 表仍然只有两行；非 friends 账号（例如 authelia）登不进。

回滚：改回 `LdapServer`/`LdapBindUser`/`LdapBindPassword`/`LdapSearchFilter`/`LdapAdminFilter`/`LdapUidAttribute`/`LdapUsernameAttribute`/`AllowPassChange`，或直接还原备份的 XML。

---

## 9. 方案 A 的执行（一个窗口，2 个人）

顺序：这一步在阶段 3 之前完成（Casdoor 里口令是什么，Authelia 就绑什么，所以临时口令也能先切；但让本人先把口令改成自己知道的，回滚时少一层解释）。

1. 阶段 1/2 完成后，Casdoor 里四个用户已建、口令都是临时值（在 `casdoor-secret` 里）
2. Telegram 私发：一人一条临时口令 + `https://casdoor.example.com`
3. 本人登录 → 自己改口令（`SetPassword` 对已登录用户要求旧口令，这正好验证了他知道临时口令）
4. 当场验：Authelia 登录 + Jellyfin 登录，一个人验完再换下一个
5. 两人都验完 → 观察 30 分钟 → Authelia 的 30 天会话会慢慢过期，不需要强制踢人

两个绑定账号的口令由 operator 直接用 API 设，不发给人。

---

## 10. 阶段 5/6：浸泡与下线

> **执行记录（2026-12-14）：下线已做，浸泡缩短到 10 天。** 门禁写的是「不早于 2026-12-24，
> 且期间安静」，实际在 2026-12-14 下线：lldap 在最后 24 小时里零请求（日志只有每小时
> `cleanup_db`），两个消费者自 2026-12-10 起都从 Casdoor 应答。两处与计划不同：
> (1) `CASDOOR_TEMP_PASSWORD_*` 两个 key **没有删** —— `select last_change_password_time
> from "user" where owner='people'` 对 `zhao` 仍为空，临时口令还是唯一有效的记录，那一半是
> 独立的后续改动；(2) Casdoor 里的 `lldap.example.com` Site 是**手工删的**，因为
> `initDataMerge` 从不删除（ADR-0077），从 `init-data-configmap.yaml` 里删掉条目只删掉了声明。
> 回滚从此不再是 `git revert`，而是「从 `lldap-directory` 的 snap30d 快照重建」——记录在
> ADR-0069 的 2026-12-14 修正段里。

- 浸泡两周：lldap 原样活着（没人读它），Authelia 的旧口令留在 SOPS 里当回滚材料
- 两周无事故后，一个 PR 下线：`apps/lldap/`、App Registry 行、Authelia bypass 里的 `lldap.example.com`、`pg-lldap` Database CR、`role-password-lldap.sops.yaml`、kustomization 两行、`cluster-pg.yaml` 的 `lldap` 角色、`lldap-secret.sops.yaml`；PVC `lldap-directory` 先快照（snap30d 档）再删
- 同 PR 更新：`CONTEXT.md`（"there is one user store — lldap"、Gate Class 里 "jellyfin: the Jellyfin LDAP plugin against `lldap.lldap.svc:3890`"、Role-Password Mirror 的 lldap 举例）、`docs/adr/0020-edge-gate-classes.md` 的 lldap 段落
- `bash scripts/validate.sh` 全绿（4b/4c 盯 bypass ↔ 注册表、每个 bypass 域名必须有真实 HTTPRoute）

---

## 11. 能力边界（源码核查的硬约束，写下来免得下次重新踩）

1. **LDAP 只读**：Casdoor 只注册 Bind + Search。没有 Modify/Delete/PasswordModify → Authelia 的改密、Jellyfin 的改密必须关。
2. **绑定账号必须是组织管理员**：通配搜索要 global admin 或该 org 的 org admin。代价 = 两个绑定账号泄露即能读全目录（但无写操作）。
3. **MFA 与 LDAP 互斥**：`handleBind` 里 `if bindUser.IsMfaEnabled() { InvalidCredentials }`。所以 Casdoor 的 MFA 一开，该用户 Authelia + Jellyfin 全部绑不上 → **永不开**。
4. **第三方登录不产生口令**：微信/QQ 注册的用户 `Password` 为空，LDAP bind 走 `CheckUserPassword`，绑不上。可以补，但必须补：
   - `SetPassword` 在 `targetUser.Password == ""` 时**跳过旧口令校验**（非管理员分支），所以空口令账号能自己设口令；
   - `NeedUpdatePassword` 时登录接口**不发放任何凭据**，只返回 `RequiredUpdatePassword` → 前端可以强制停在设口令页。
   代价：口令仍是硬前提，第三方登录只是叠加在它上面的便利层。
5. **微信登录的现实前提**：微信开放平台网站应用需要企业主体 + 认证 + 域名备案；QQ 互联需要审核。本轮 tailnet-only，第三方 provider 先不接，等资质确认。
6. **没有 RootDSE**：Authelia 必须 `permit_feature_detection_failure: true`，并且不能开 pooling。
7. **不支持的属性不报错**：`buildSafeFilter` → `1 != 1`。所以"能连上但一个用户都搜不到"是最常见的失败形态。
8. **DN 里不能有逗号**：`getNameAndOrgFromDN` 按逗号拆。zhao/test/绑定账号都没有，新增用户要防。

---

## 12. 明确不做 / 后续独立议题

> **2026-12-13 更新**：第一条"不做"已推翻 —— 用户决定整体废弃 Authelia（OIDC + 门）。立项见 [ADR-0077](docs/adr/0077-casdoor-issues-the-tokens.md)（OIDC）与 [ADR-0078](docs/adr/0078-the-gate-answers-from-casdoor.md)（门），执行计划是本文 §17–§19。§12.1 的两个 spike 问题都在源码里有了答案（§17.1），不再需要单独 spike。

**不做**：

- ~~用 Casdoor 替换 Authelia（本轮）。~~ → 已立项，见 §17。
- 方案 B（密码代理回 lldap）。理由：lldap 要活到最后、退出代理是两步且中间用户没有可用口令、Casdoor 的 LDAP 同步是社区路径。人只有 2 个，A 的成本远低于 B 的长期成本。
- 把 lldap 的 `password_hash` 往 Casdoor 里塞（OPAQUE 注册记录，不是任何 Casdoor 支持的哈希格式）。
- 给 Casdoor 开 MFA（见 §11.3）。

**12.1 换门的前置 spike（后续议题的第一步）**

已读源码确认的差异，必须先验两个开关：

1. Envoy Gateway 的 ext_authz 子请求**是否带 `X-Forwarded-Host`**（或 `X-Original-URL`）。Casdoor 的 `HandleForwardAuth` 没有这两个头就直接 400。做法：debug pod 手工发一个带该头的请求看响应，再用一次性 SecurityPolicy 抓 Envoy 实际发的头。
2. Casdoor 的会话 cookie（`casdoor_access_token`）**能否跨 `*.example.com` 共享**。Authelia 是一个 `example.com` cookie 覆盖全部名字；Casdoor 的 Site 是逐域名的、回调是 `<app>/caswaf-handler`。要读 `handleSiteCallback` 的 `SetCookie` 是否带 `Domain`。
3. 即使两项都通过，还有两个结构性代价要先接受：~22 个名字要从 git 里的 `access_control` 搬到 Casdoor 数据库的 Site/Permission（决策 D15/§12.2 已选 `init_data.json` + dump 校验），以及 `scripts/gatemodel.py` / lint 4b/4c/`ext_auth_source` 要改读新来源。

**12.2 换门时的声明式方案（已拍板，待实施）**

Casdoor 的 `init_data.json`（`object/init_data.go`，另有 `init_data_dump.go` 可导出）承载组织/应用/权限/Site；仓库里放这份 JSON + 一个 dump 比对脚本；lint 改成比对 git 与集群内实际对象。

**12.3 其他**

- 公网可达（`public: true`）会让朋友真能从互联网注册，但只有 Casdoor 公开是不够的 —— Authelia 与 Jellyfin 也都不公开。这是一个独立项目（ADR-0051 的公开面策略要重开）。
- Jellyfin 改 OIDC 插件（`jellyfin-plugin-sso`）可以彻底弃掉 LDAP 并解锁 MFA，但 Jellyfin 用户映射要重做。留作选项。

---

## 13. 工作量

- 阶段 1（DB + app + route + registry + bypass + ADR/CONTEXT）：3~4 小时，主要在 SOPS 与 `validate.sh`
- 阶段 2（目录 + 三条 ldapsearch + 注册链路实测）：1~2 小时（注册审批是否自动置位那一格可能多花时间）
- 阶段 3（Authelia）：30 分钟 + 观察
- 阶段 4（Jellyfin）：20 分钟 + 真人验证
- 阶段 5/6：两周浸泡 + 1 小时下线

---

## 14. 阶段 1/2 执行记录（2026-12-10，已合并 PR #632 + 目录已建）

### 14.1 阶段 1 观察到的两件事

- **首次启动会 CrashLoop 到 `pg-casdoor` 建好为止**：`panic: pq: database "casdoor" does not exist`，三次重启后自愈。原因不是配置错，是 `deps: infra-database-cluster` 只保证 Database CR 被 apply，不保证 cnpg 已把库建出来。`startupProbe`（60×10s）兜住了它，**不要缩短这个窗口**。
- 内置 admin 种子数据带 `phone: 12345678910 / countryCode: US`。这**只影响 code-signin（无口令）分支**（`GetVerifyType("admin")` 把它当电话号校验 → `phone-invalid`），用真实口令登录不受影响。DB 里已把该电话清空（一次性 bootstrap 动作，不是必须步骤）。

### 14.2 目录实体（已建，可复核）

| 实体 | 值 |
| --- | --- |
| 组织 | `people` — `passwordType: bcrypt`、`ldapAttributes: []`、`enableLdapPassword: false`、`defaultApplication: people-app` |
| 应用 | `people-app`（属于 `people`）— `enableSignUp: true`、`signupApproval: true`、`defaultGroup: ""`、signupItems 里 Phone 隐藏且非必填、Email 规则 `No verification` |
| 用户 | `zhao`(display `raincore`, hello@)、`test`(test@) — 均 bcrypt；`authelia`(authelia@, org admin)、`jellyfin-lldap-admin`(no-reply@, org admin) |
| 组 | `friends`(gid 5: zhao,test)、`GrafanaAdmin`(4: zhao)、`admins`(6: zhao)、`JellyfinAdmin`(7: zhao) |
| 口令 | zhao/test 的临时口令已进 `apps/casdoor/casdoor-secret.sops.yaml`（`CASDOOR_TEMP_PASSWORD_{ZHAO,TEST}`）；两个绑定账号用该文件的另外两个 key |

成员关系落在 `casbin_user_rule`（`user_enforcer`），不是 group 行——改成员要 `POST /api/update-user?id=…&columns=groups`，**不带 `columns=groups` 就不会同步 enforcer**。

### 14.3 验收结果（8 条，全过）

| # | 探针 | 结果 |
| --- | --- | --- |
| 1 | `-D cn=authelia,…` + `(&(objectClass=posixAccount)(cn=zhao))` | 命中，`cn=zhao` / `uid=<uuid>` / `mail` / `displayName=raincore` / 4 条 `memberOf` |
| 2 | `(&(objectClass=posixGroup)(cn=friends))` | `gidNumber: 5`、`memberUid: test, zhao` |
| 3 | Jellyfin 准入 `(&(memberof=cn=friends,…)(|(uid=zhao)(mail=zhao)))` | 只返回 zhao |
| 4 | 同一 filter，非成员 `authelia` | **0 条**（friends-only 保住） |
| 5 | `(memberof=cn=JellyfinAdmin,…)` | 只返回 zhao |
| 6 | 以条目 DN `uid=<uuid>,cn=zhao,…` + 本人口令绑定 | 成功 |
| 7 | 错口令 | `Invalid credentials (49)` + 计数（见 14.4） |
| 8 | 短形式 `cn=zhao,…` 绑定 | 也成功（`getNameAndOrgFromDN` 取 cn/ou、忽略 uid） |

`userPassword` / `sambaNTPassword` 没有被发布（`enableLdapPassword: false` 生效），`samba*` 其余属性照发——无害，但如果哪天要求收紧，用组织的 `ldapAttributes` 白名单。

### 14.4 两条原来"未验证"的事实，现在有答案了

1. **`ApplySignupApproval` 不置 `NeedUpdatePassword`。** 注册出来的一行是 `is_forbidden = t` + `pending_approval = t`，登录被拒（`Your account is waiting for the administrator's approval`）；`need_update_password = f`。审批 = `POST /api/update-user?id=people/<u>&columns=is_forbidden` 把 `is_forbidden` 设 false（`UpdateUser` 里有专门的 `PendingApproval` 分支）。所以"第三方登录后强制设口令"**不是注册自动带来的**：那条路要显式给用户打 `need_update_password`，否则空口令账号能进 Casdoor 但永远绑不上 LDAP。
2. **电话不是障碍**：`phone-invalid` 只出现在 code-signin 分支。

### 14.5 新发现的一条风险

**失败的 LDAP 绑定计入 Casdoor 的登录失败计数**（探针 7 的响应里就有 `you have 4 remaining chances`）。Jellyfin/Authelia 的重试会消耗同一个计数器，撞到阈值后该用户在全网都被锁一段时间——这是 lldap 时代没有的形态。真出现"突然全线登录失败"，先去 Casdoor 看 `signin_wrong_times` 而不是查口令。

### 14.6 剩下的

阶段 3（Authelia 切 custom 实现 + reset/change 处置）和阶段 4（Jellyfin 插件）还没动；两者都改仓库文件，各自一个 PR，且必须先安排口令交付窗口（§9）。

---

## 15. 阶段 3 预检（merge 前做完，2026-12-10）

方案里阶段 3 的验收是"merge 后看 Authelia 起不起来"。因为门是 `failOpen: false`，配置坏了会直接关掉整个边缘，所以这次在 merge **之前**先做了一次真启动 + 真登录：

| 检查 | 结果 |
| --- | --- |
| `authelia config validate`（4.39.28，逐行 diff 生产配置） | 发现问题**与生产完全一致**，没有新增 |
| 用新配置启动（同镜像、同 Secret、同挂载） | `Startup complete`，只有两条预期 warning（RootDSE 不支持发现；Casdoor 的哈希方法未知） |
| 1FA 登录 `zhao` + Casdoor 口令（经 Casdoor LDAP） | `{"status":"OK"}` |
| 1FA 登录 `hello@example.com` + 同一口令 | `{"status":"OK"}`（邮箱登录保住） |
| 错口令 / 不存在的用户 | `401 Authentication failed` |

三条实测修正，已写进配置注释：

1. **`permit_feature_detection_failure` 在 4.39.16 已被移除**（校验器明确报 deprecated+removed）。删掉该键后行为不变，且不再每次启动刷一条 warning。RootDSE 缺失仍然只是 warning —— 方案原来那句话对这个版本是对的。
2. **Authelia 启动时会做一次 LDAP bind 自检**（`Error occurred running a startup check … provider=user`）。所以绑定口令错不是"登录时才失败"，而是启动即报错。这条让回滚信号非常早。
3. **两个探针环境的坑**（与配置无关，但下次别再踩）：
   - 不要在生产命名空间里用裸 pod 起 Authelia：K8s 的 service links 会注入 `AUTHELIA_PORT=tcp://…`，Authelia 把它当成已废弃的 `port` 键，与 `server.address` 冲突 → 启动失败。加 `enableServiceLinks: false`（app-template 默认就是关的）。
   - 会话 cookie 域是 `example.com`，用 `127.0.0.1` 打 `/api/firstfactor` 会先死在 session provider 上（日志是 `no configured session cookie domain matches`，不是口令错）。请求要带 `Host: authelia.example.com`。

### 15.1 合入顺序（这一条比配置本身重要）

阶段 3 的 PR 一 merge，reloader 就重启 Authelia，绑定立刻切到 Casdoor。所以：

1. 先发临时口令（§9），两人各自在 Casdoor 改掉；
2. 再 merge 阶段 3；
3. 阶段 4（Jellyfin）是 PVC 上的 XML，不在 git —— merge 之后按 §8 的表手工改 + 重启 Pod，**先备份 XML**；
4. 回滚 = `git revert` 这个 merge（同时还原 configmap 与旧绑定口令密文）。

---

## 16. 阶段 4 执行记录（2026-12-10，Jellyfin）

### 16.1 改了什么（PVC 上，不在 git）

先备份到同目录 `LDAP-Auth.xml.pre-casdoor`（重启后仍在，回滚就是 `cp` 回来 + 重启），再改 8 格：

| 字段 | 旧 | 新 |
| --- | --- | --- |
| `LdapServer` | `lldap.lldap.svc.cluster.local` | `casdoor.casdoor.svc` |
| `LdapBindUser` | `uid=jellyfin-lldap-admin,…` | `cn=jellyfin-lldap-admin,…` |
| `LdapBindPassword` | lldap 那份 | Casdoor 里该账号的口令 |
| `LdapSearchFilter` | `(memberof=cn=friends,ou=groups,…)` | `(memberof=cn=friends,ou=people,…)` |
| `LdapAdminFilter` | `(memberof=cn=JellyfinAdmin,ou=groups,…)` | `(memberof=cn=JellyfinAdmin,ou=people,…)` |
| `LdapUidAttribute` | `uid` | `cn` |
| `LdapUsernameAttribute` | `uid` | `cn` |
| `AllowPassChange` | `true` | `false` |

`LdapSearchAttributes` 保持 `uid, mail`（Casdoor 把 `uid` 过滤翻成 `name` 列，仍是登录名匹配），`CreateUsersFromLdap` 保持 `true`，`EnableLdapAdminFilterMemberUid` 保持 `false`。

### 16.2 验收（`POST /Users/AuthenticateByName`，即客户端真实走的那个接口）

| 请求 | 结果 |
| --- | --- |
| `zhao` + Casdoor 口令 | 通过，`id=5d04a92a…`（**原用户**）、`IsAdministrator=true`（来自 `JellyfinAdmin` 组） |
| `test` + Casdoor 口令 | 通过，`id=c40535ba…`（原用户）、`IsAdministrator=false`（它不在该组） |
| `authelia`（org admin，但不在 friends） | 拒绝（`Found no users matching … in LDAP search`）—— friends-only 保住 |

插件映射文件现在两条：`LdapUid=test`、`LdapUid=zhao`，`LinkedJellyfinUserId` 分别指向那两个原用户。`"Users"` 表仍然只有 2 行 —— 没有新建账号、没有孤儿。

### 16.3 一个方案没预见到的既有状态

**zhao 在 Jellyfin 里原本是本地账号**（`AuthenticationProviderId = DefaultAuthenticationProvider`），不是 LDAP 账号 —— 这是 LDAP 插件上线前就存在的状态。插件的逻辑是"只认领自己创建的用户"，于是：按名字找到了 LDAP 记录、**绑定也成功了**（所以 Casdoor 侧没有 `Bind failed`），但比较 `AuthenticationProviderId` 不一致 → 视为无此人 → 尝试新建同名用户 → 冲突 → 401。

处置（已确认后执行）：把该用户的两列 provider 改成 LDAP 插件（一行 SQL），用户 Id 不变、播放记录/收藏/启用文件夹不动；下次登录插件自己补上映射并按组给管理员。代价是每台设备重登一次 —— 这也是 `AllowPassChange` 变 false 之后唯一的口令来源。

`EnableAllFolders` / `EnabledFolders` **没有被动过**：插件那两行 `SetPermission` 只在 `user == null`（新建）分支里执行，对已存在用户只同步 `IsAdministrator`。zhao 的 8 个文件夹偏好（`Preferences` Kind 11）原样保留。

### 16.4 回滚

1. `cp /config/plugins/configurations/LDAP-Auth.xml.pre-casdoor /config/plugins/configurations/LDAP-Auth.xml`
2. 重启 Jellyfin（`kubectl -n jellyfin rollout restart deploy/jellyfin`，Recreate）
3. zhao 的两列 provider 若要一并退回，改成 `Jellyfin.Server.Implementations.Users.DefaultAuthenticationProvider` / `…DefaultPasswordResetProvider`

lldap 仍在跑、凭据仍在 SOPS，所以在浸泡期内整条链路可退。

---

## 17. 阶段 7–9：Casdoor 接管 OIDC 与门，Authelia 退役（2026-12-13 定稿）

**决策记录**：ADR-0077（OIDC Provider）、ADR-0078（Ext Auth 换实现）。术语：CONTEXT.md `OIDC Provider`、`User Directory`。本节是执行计划，理由在两份 ADR 里。

### 17.1 §12.1 两个 spike 的答案（源码核实，v4.37.0 tag 与 clone 一致）

| spike 问题 | 答案 | 出处 |
| --- | --- | --- |
| Envoy 子请求是否带 `X-Forwarded-Host` | **默认不带**。Envoy Gateway 的 `headersToExtAuth` 未列出的头只转 Host/Method/Path/Content-Length/Authorization；今天的列表没有 `x-forwarded-host`。要显式加。 | `infrastructure/edge/securitypolicy.yaml`；Casdoor `service/forward_auth.go:40` 读 `X-Forwarded-Host`，缺失直接 400 |
| cookie 能否跨 `*.example.com` | **不能，也不需要**。`casdoor_access_token` 是 host-only（`service/oauth.go:118` 无 Domain），**每个受保护域名各自一次 OAuth 跳转 + 各自一份 cookie**；浏览器已有 `casdoor_session_id`（Casdoor 自身会话，滑动 30 天）时 authorize 静默通过，UX 仍是 SSO。代价：每个域名第一次访问多一跳；**没有 idle 超时**（Authelia 的 24h 不活动登出在 Casdoor 上无等价物）。 | `service/oauth.go`、`service/identity.go` |

另外三条定稿前核实的事实：

- **没有 Site 的域名是 403，不是放行**（`HandleForwardAuth` → `responseForbidden`）。15 个 bypass 域名必须各建一个 Site。
- **bypass 的形态是 `Permission{users:["*"], effect:Allow, resources:["gate-bypass"]}`**，不是 `PublicPaths`：`CheckLoginPermission` 是 deny-override → allow → "只有 Allow 权限时默认拒"；`IsUserHit` 对 `*` 返回 true。`PublicPaths` 留给 Machine Hop（path 语义）。
- **`init_data.json` 的 merge 对 User 保留密码**（`initDefinedUser` 显式 `existed.Password`），**对 Application/Cert 不保留任何字段**（裸 `json.Unmarshal(raw, existed)`）：漏写 `clientSecret`/`privateKey` 会把它们清空。所以文件必须完整，完整的唯一来源是 dump。

### 17.2 Casdoor 侧的对象形状（`apps/casdoor/init-data.sops.yaml`，整文件 SOPS）

- `certs[]`：一条，`owner: admin`、`name: authelia-oidc`、`type: x509`、`scope: JWT`、`cryptoAlgorithm: RS256`、`bitSize: 4096`、`expireInYears: 20`，`certificate` = 用 Authelia 的 RSA 私钥自签的一张证书（JWKS 从证书解析公钥），`privateKey` = `apps/authelia/authelia-oidc-jwks.sops.yaml` 的 `oidc.pem` 原字节。`kid` = `cert.Name`（`KeyId` 空时回退），两个 issuer 并行期 JWKS 里 `kid` 不变。
- `applications[]`：8 个 OIDC client 一对一（outline、immich、openlist、headlamp、movipilot、grafana、qui、dynacat），`owner: admin`、`organization: people`、`cert: authelia-oidc`、**`tokenFormat: JWT-Custom` + `tokenFields`（userinfo 白名单）+ 6 个 `tokenAttributes`**（`Name/DisplayName/Avatar/Email/EmailVerified/Groups` → `preferred_username/name/picture/email/email_verified/groups`）。**不是 JWT-Standard**：2026-12-13 第一枚真 token 量出来 Standard 没有 `groups`（`UserStandard` 无该字段）、`email_verified` 为 false 时被 omitempty 省掉、`id`/`owner` 漏出；默认 JWT 格式有 groups 但用户名 claim 叫 `name`。Custom 的 `tokenAttributes` 是唯一能把任意 User 字段映射到任意 claim 名的机制，且在最后合并。`tokenGroupFormat: Name` 仍要（它让 `Groups` 字段是裸名）。`gate`/`gate-bypass` 保持 JWT-Standard（forward-auth 读 DB 不读 claims）。`tokenSigningMethod: RS256`、`expireInHours: 168`、`refreshExpireInHours: 168`（有 refresh 的）、`grantTypes: [authorization_code, refresh_token]`、`redirectUris`/`clientId`/`clientSecret`/`scopes` 从 Authelia 的 client 块逐条搬（`clientSecret` 是**明文**，Casdoor 只做常量时间比较，沿用各 app SOPS 里的现有值，app 的 secret 文件不动；immich/openlist/moviepilot 的明文从来不在 git 里，生成了新的，在各 app UI 里和 issuer 一起填）。**Casdoor 只接受 PKCE S256、但 PKCE 可省略**（`controllers/auth.go:290` 拒 `plain`；无 `code_challenge` 时 token 端点回退到 client_secret）。outline（1.9.2 `plugins/oidc/server/auth/oidc.ts:55`）和 qui 从 discovery 自动发 S256；openlist（`server/handles/ssologin.go` 裸 `AuthCodeURL`）无 PKCE、靠 secret 登。
- `applications[]` 另一条 `gate`（owner admin、org people、cert authelia-oidc、`expireInHours: 720`、`refreshExpireInHours: 0`、无 redirectUri）：门的 cookie 寿命 = 它的 access token 寿命，30 天绝对、无 idle。
- `sites[]`：20 条，5 个 `gated` 域名（lanraragi/neokikoeru/oh-my-mdc/qbittorrent-private/syncthing）`casdoorApplication: gate`，15 个 bypass 域名 `casdoorApplication: gate-bypass`（一个占位 Application）。
- `permissions[]`：`gate-bypass`（`users: ["*"]`、`resourceType: Application`、`resources: ["gate-bypass"]`、`actions: [Read]`、`effect: Allow`、`state: Approved`）；`gate` 的 permission：`users: [people/zhao]`（operator fallback，对应 Authelia 的 `subject: user:zhao policy: one_factor`）。
- HelmRelease 加 `initDataFile=/init_data.json`、`initDataMerge=true`、`initDataWatchInterval=30`；挂载点 `/init_data.json`（readOnly，SOPS Secret）。

### 17.3 落地顺序（每个 PR 一个回滚单位）

| PR | 内容 | 验收 | 回滚 |
| --- | --- | --- | --- |
| **PR-1** | ADR-0077 + `init-data.sops.yaml` 挂载 + Cert + 8 Application + `gate`/`gate-bypass` Application；**sites/permissions 暂不加**（门还没切） | ① 挂载前 `casdoor -export` dump A（一次性 pod，同 DSN）；② 挂载后 pod Ready、日志无 panic；③ dump B；④ `diff A B` 只允许 `createdTime`/`updatedTime`；⑤ `/.well-known/openid-configuration` → `jwks_uri` 的 `kid` == Authelia 当前 JWKS 的 `kid`；⑥ 解码一个真 ID token：`preferred_username`/`email`/`email_verified`/`groups`（裸名）四个 claim 在，`properties`/`ldap`/`isAdmin` 不在；⑦ Authelia 登录、一个 gated app、一个 OIDC app 不受影响 | 去掉挂载 + revert；merge 没删任何对象，DB 原样 |
| **PR-client × 5** | outline / qui / dynacat（ConfigMap）/ grafana（infra monitoring）/ headlamp（SOPS）；K8s apiserver 那条（`terraform/control-plane.yaml.tpl`）走 `mise run tf-apply` | 每个：登录 → 四个 claim 与 Authelia 时代逐个对比（`sub` 变、其余不变）→ 老用户还是老用户（Grafana org/偏好、Outline 文档归属）→ refresh 活过 access token 寿命 | 改回 Authelia issuer + 旧 secret（**浸泡期 SOPS 里的旧值不删**） |
| **手工 × 3** | immich / openlist / moviepilot 的 OIDC 配置在各自 UI/DB/PVC（不在 git，ADR-0077 记为有意不修） | 同上 | 同上 |
| **PR-gate** | ADR-0078 + sites/permissions 进 init_data + `securitypolicy.yaml`（backend→`casdoor:8000`、path→`/api/forward-auth`、`headersToExtAuth` +`x-forwarded-host`、`headersToBackend`→`X-Forwarded-User/Email/Groups`）+ `apps/casdoor/referencegrant.yaml` + Authelia bypass 表**清空**（否则 lint 4b 两边不一致） | 合并前：`--dry-run=server` 过、20 个 Site 的 dump 比对通过、ReferenceGrant 就位。合并后：① 5 个 gated 名未登录 302 到 `casdoor.example.com/login`，登录后回跳且 `X-Forwarded-User` 到 backend；② 15 个 bypass 名**无 cookie 直接 200**；③ OIDC client 登录不经门；④ 杀 Casdoor pod → 全部门 **503 而非放行**（`failOpen: false`；已签发的 OIDC token 自包含，不受影响）；⑤ `casdoor.example.com` 自身可达 | `git revert` SecurityPolicy 一个文件，Authelia 还在跑 |
| **soak 14 天** | 同 lldap 的节奏（D13） | — | — |
| **PR-retire** | 见 17.5 | `bash scripts/validate.sh` 全绿 | revert |

### 17.4 明确放弃的 client

- **headscale**（vps-hk）、**Proxmox**（pve.example.com）、**Home Assistant**（homeassistant.lan）—— 用户 2026-12-13 决定不要。需要时在 Casdoor 里加一条 `applications[]` 即可，与本仓库的迁移无关。
- Authelia 的 `cloudflare-access`、`homarr`、`newapi`、`gitea` 早已退役，不在此列。

### 17.4b apiserver 的 OIDC 认证：一条从来没通过的路（2026-12-13 实测）

headlamp 那半（§17.3 的 PR-client）包含 `terraform/control-plane.yaml.tpl` 的 `KubeAuthenticationConfig`，issuer 从 authelia 换成 casdoor，已 `mise run tf-apply`（3 control plane 就地更新、0 销毁）。切换后第一次用真 token 打 apiserver，结果是 **401**，日志：

```
E kube-apiserver authentication.go:75] "Unable to authenticate the request"
  err="[invalid bearer token, oidc: email not verified]"
```

三件事因此被量了出来：

1. **apiserver 的 OIDC 认证在此之前从未成功过一次**。审计日志里 `hello@example.com` 出现 **0 次**（用户只有 anonymous / system:node / system:serviceaccount）。Authelia 时代同样是 401，原因相同——`people` 组织的邮箱规则是 “No verification”，zhao/test 的 `emailVerified` 一直是 false，而 **Kubernetes 在 `claimMappings.username.claim: email` 时要求 `email_verified: true`**（否则任何人都能用一个未验证的邮箱冒充）。`apps/headlamp/oidc-rbac.yaml` 的 `User hello@example.com` 因此从来没有匹配过；headlamp 能用只是因为它的后端用 `-in-cluster` 的 ServiceAccount（cluster-admin）。
2. **修复在数据侧，不在 git**：把 zhao、test 的 `emailVerified` 置 true（`POST /api/update-user?id=people/<name>`，body 是 `get-user` 拿回来的整对象 + `emailVerified: true`）。两人的邮箱是真实信箱，这个值本来就该是 true。
3. **修好之后**：`aud=headlamp` 的 token → `Username: hello@example.com`、`Groups: [friends admins GrafanaAdmin JellyfinAdmin system:authenticated]`，`admins` 经 ClusterRoleBinding 拿到 cluster-admin，`kubectl get nodes` 通过；`aud=outline` 的 token 被拒（audience 门有效）。

**这是一个已被修好的旧缺陷，不是迁移引入的新问题**，但它说明两件事要记住：apiserver 的 OIDC 路径是“配了但没验过”的那类配置；以及 `email_verified` 是 k8s 那条路上唯一一个必须为 true 的 claim。

### 17.4d 门的 fail-closed 形状（2026-12-13 实测，合并后）

`kubectl -n casdoor scale deploy/casdoor --replicas=0` 之后：

| 名字 | Casdoor 挂 | 恢复后 |
| --- | --- | --- |
| gated（syncthing） | **500** | 302 → Casdoor 登录 |
| bypass（whoami） | **500** | 200 |
| bypass（grafana /login） | **500** | 它自己的 302 |

**bypass 名也一起关门**，这一点在方案里写反过：网关门是 Gateway 级的，bypass 的 Site 同样由 Casdoor 回答，所以认证服务不可达 = 整个边缘不可达——和 Authelia 时代完全同一个形状（`failOpen: false` 是同一个开关）。活下来的是**不经过门的东西**：已签发的 OIDC token 是自包含的，自己登录的应用对已登录的人照常工作。ADR-0078 的 Verification 段已按实测改正（原写的 "twenty Sites / fifteen bypass" 也改为 26/21）。

### 17.4c 三个“不在 git”的 client：实测结果（2026-12-13）

| client | 配置在哪 | 做了什么 | 验证 |
| --- | --- | --- | --- |
| **immich** | postgres `immich`.`system_metadata` 的 `system-config`（`oauth` 块） | `issuerUrl` → `https://casdoor.example.com/.well-known/openid-configuration`（它存的是 **discovery URL**，不是裸 issuer）、`clientSecret` → 新生成的 72 字符、`buttonText` → “Login with Casdoor”。`clientId` 是那串 72 字符随机 id，**不变**；`signingAlgorithm: RS256`、`profileSigningAlgorithm: none`、`tokenEndpointAuthMethod: client_secret_post` 在 Casdoor 上都成立，不动 | `POST /api/oauth/authorize` 返回 Casdoor 的 authorize URL，含 `code_challenge_method=S256` 与正确的 `client_id`/`redirect_uri`（immich 的这两个端点是 **POST**，GET 会 404） |
| **openlist** | postgres `openlist`.`x_setting_items` | `sso_endpoint_name` → `https://casdoor.example.com`、`sso_client_secret` → 新的 72 字符。`sso_login_platform: OIDC`（`oidc.NewProvider(endpoint)` 做 discovery，不需要改）、`sso_client_id` 不变、`sso_oidc_username_key: name` 不变（Casdoor 的 `name` 也来自 displayName，行为与 Authelia 一致） | 行值已核；重启后 pod 正常。浏览器登录是人工验收（`/api/auth/sso_callback?method=get_sso_id` 直接 GET 会因缺 state 返回 400，这是正常的） |
| **moviepilot** | 插件配置在 PVC | **没有可迁移的登录**：`OidcAuth` 插件不在 `/config/plugins/`（也没有在 `plugins_backup/`），`/config/logs/plugins/oidcauth.log` 只有 6 行、全部是 2026-07-15 的 `401 Unauthorized .../api/oidc/token`——它当年配过但**从未成功**（secret 与 Authelia 的哈希对不上，和 immich/openlist 同因）。将来若重装插件，对着 Casdoor 配 `moviepilot` 这条 Application（新 secret 在 `init-data.sops.yaml`）。**2026-12-14 更正：插件其实一直在跑，它装在镜像的 `/app/app/plugins/oidcauth/`，所以卷上 `ls /config/plugins` 看不到；按这条 Application 重填 client 后登录通过，见下方执行记录。** | 日志与插件目录 |

这三处改动都是**数据库/卷上的写操作**，不是 git；`backup` 在 pod 的 `/tmp`（随 pod 消失），所以“回滚”的实际内容是：把 issuer 改回 Authelia 的 URL（secret 无法回滚成旧值——它们已被轮换，Authelia 的旧 secret 也不在 git 里）。

> **执行记录（2026-12-14）：三个 client 登录验收通过，但“issuer 指对了”不等于“能登录”—— 五个里三个在验收时才暴露问题。**
>
> - **immich 的 token 格式**：交换已经 200，卡在 ID token——`unexpected ID Token "nonce" claim value`
>   （`OAUTH_JWT_CLAIM_COMPARISON_FAILED`）。链条：immich 的 `authorize()` 只发 `state` + PKCE
>   （`oauth.repository.js:22-45`），所以 oauth4webapi 期望 `undefined`；而它是字面比较
>   （`claims.nonce !== expected`），**空串不等于缺失**；Casdoor 的 JWT-Custom 构建把 `nonce`
>   序列化成空串（上游 `master` 是 `json:"nonce,omitempty"`，是我们这个 fork 的基座旧了）。改的不是
>   immich，而是把它的 Application 换成 `JWT-Standard`：实测 `token` 表里 8 个 JWT-Custom 的 ID
>   token 的 `nonce` 长度全为 0，`gate`（Standard）干脆没有该 claim。immich 只读 `email`（Standard 有），
>   Custom 有而 Standard 缺的只有 `groups`，它不用。例外写在 `apps/casdoor/init-data-configmap.yaml`
>   头部，基座升到带 `omitempty` 的版本后可以换回去。
> - **“新 issuer 就是新身份”的落地形状有三种**（ADR-0077 自己写的约束）：grafana 存在
>   `user_auth.auth_id`、immich 存在 `"user"."oauthId"`，两者都还指着 Authelia 的 `9b1e7f2c-…`，
>   于是 grafana 报 `Failed to create user: user not found`（email 已被占用、又不许自动建号），
>   immich 报 `OAuth authentication failed`（`auth.service.js:230` 的 email-conflict 分支，且是
>   **debug 级日志，容器日志里一条都没有**）。两行都改成 Casdoor 的 `sub`（`e9380afc-…`，即
>   Casdoor 的 `user.Id`）后通过。**outline 是反例**：`user_authentications` 允许一个 provider 下多行，
> casdoor 那行它自己加了；**qui / dynacat 不存 subject**；headlamp/apiserver 无状态——这三个无需动作。
> - **moviepilot 是插件里的旧值**：`oidcauth` 插件在 `/app/app/plugins/`（不在 `/config/plugins/`，
>   所以早先在卷上 ls 看不到）一直在跑，token 交换 401；按 Casdoor 的 `moviepilot` Application
>   （client_id `movipilot`）重填后通过，redirect 是
>   `https://moviepilot.example.com/api/v1/plugin/OidcAuth/callback`，与登记值一致。
>
> 验收口径：immich 看 `session` 表新增行 + 新 ID token 的 claim 集合；grafana 看 `user.sync` 不再报错；
> moviepilot 看插件日志不再 401。**openlist 仍停在“行值已核 + pod 正常”，浏览器登录还没跑。**

### 17.5 PR-retire 清单（浸泡后一个 PR）

- `apps/authelia/` 整目录；App Registry `authelia` 行；6 行 `deps: authelia`（dynacat、lanraragi、oh-my-mdc、outline、qui、syncthing）改为 `deps: casdoor`（gated 行与 OIDC client 行都依赖 Casdoor 了）
- `infrastructure/database/cnpg-cluster/`：`pg-authelia.yaml`、`role-password-authelia.sops.yaml`、kustomization 两行、`cluster-pg.yaml` 的 `authelia` managed role
- `apps/casdoor/casdoor-secret.sops.yaml`：删 `CASDOOR_LDAP_BIND_PASSWORD_AUTHELIA`；Casdoor 里删 `authelia` 用户（它是 org admin，退役后没有理由存在）
- `infrastructure/database/redis`：db 1 的分配注释
- `scripts/`：`gatemodel.py` 的 `AutheliaModel`/`read_authelia`/`diagnose_authelia_oidc` → 读 `init-data.sops.yaml` 的 `sites`/`permissions`（Gate Model，编号 4b/4c 不换）；`gateclass.py` 的四行表不变、`test_gateclass.py` 改断言对象；`rowschemamodel.py` 的 `PROTECTED_PUBLIC_NAMES = ("authelia",)` 改 `casdoor`；`test_gatemodel`/`test_lint`/`test_reporead`/`test_rendereddocs`/`test_image_audit`/`test_rowschemamodel`/`test_embeddedyaml` 跟改
- `infrastructure/edge/clienttrafficpolicy.yaml`、`securitypolicy.yaml` 的 Authelia 注释
- 文档：CONTEXT.md 16 处（`Ext Auth`/`Authelia Model`/`Machine Hop`/`Retired: Edge Gate`）、`docs/agents/commands.md` 9 处、`docs/edge-debugging.md`、`docs/hypervisor.md`、`terraform/cloudflare/{README,access,variables}.tf` 的 Authelia 提法；ADR-0020/0030/0047/0051/0060/0061/0064/0065/0069 **只加一行 "superseded by ADR-0078 in part" 注记，不改正文**
- `.agents/skills/add-app/SKILL.md` 的 Authelia 提法
- `casdoor-migration-plan.md`：§1 D15 改为"已做"，§12.2 标"已实施"

### 17.5b 执行记录（2026-12-14）：reader 已落，删除与 2026-12-23 的浸泡

**浸泡长度**：门在 2026-12-13 切，计划要求 14 天（→ 2026-12-27），实际按 lldap 那次的先例**缩短到 10 天**（→ 2026-12-23），operator 拍板。缩短的理由要在合并前用同样的口径写进 ADR-0078 的 amendment：这段时间 gated 名未登录 302 到 Casdoor、bypass 名 200、8 个 client 登录与 fail-closed 实测都过，且回滚（`git revert` 一个 SecurityPolicy 文件 + Authelia 仍在跑）在整个浸泡期都可执行。

**17.5 已拆成两个 PR**（§17.3 "每个 PR 一个回滚单位"）：

1. **PR-lint（2026-12-14，已开）**：4b/4c 改读 `init-data.json` 的 `sites[]`/`permissions[]`，`authelia_oidc` 那条 pbkdf2 digest 检查退役（Casdoor 明文常量时间比较，没有 digest 可判），`gateclass.py` 的四行表不动；`AutheliaModel` → `GateModel`，`test_gateclass.py` 的 `RealFilesTest` 改断言 `init-data-configmap.yaml`。**这条能先合**，因为生效的门就是 Casdoor——4b 读的 25 个 Site 与 Gate Class 今天逐条一致，零 finding。
2. **PR-retire（等 2026-12-23）**：上面的删除清单原样执行。

**17.2 第 4 条的前置决策已解**：不新增 `init-data-public.yaml` —— `apps/casdoor/init-data-configmap.yaml` 本身就是那个非密镜像（`secretKeyRef` 只有 3 个 `@@SECRET@@` 占位），check 25 已在保证它与 `init-data.sops.yaml` 的 `stringData` key 集合一致；4b/4c 直接读它嵌入的 JSON，不需要 age key。再落一个 public.yaml 会是同一份策略表的第三份副本。

**§17.5 里仍归 PR-retire 的三项**：`rowschemamodel.py` 的 `PROTECTED_PUBLIC_NAMES`（该改成 `casdoor`——它现在才是登录前就得可达的那个名字，但它不是 reader）、`apps/casdoor/casdoor-secret.sops.yaml` 的 bind 口令 key，以及两处**只有注释**的 YAML 修正：`apps/casdoor/init-data-configmap.yaml` 头部那段 "NOTHING LINT-CHECKS sites[]" （PR-lint 已使它为假）与 `apps/authelia/configmap.yaml` 里的 "scripts/lint.py asserts this list" 同行注。它们没跟 PR-lint 一起来，因为两个 ConfigMap 的 controller 都挂了 `reloader.stakater.com/auto` —— 改一行注释 = Casdoor Recreate 一次 = 整个边缘 `failOpen: false` 的 500 十几秒（§17.4d 实测的形状），为一句注释不值得。PR-retire 本就要改这两个文件，随手改。

### 17.6 能力回退（写进 ADR-0078 的后果段，和 §11 的 LDAP 约束并列）

1. **2FA → 1FA**：Authelia 的 `authorization_policy: two_factor`（outline/immich/openlist/grafana/qui/headscale/proxmox）在 Casdoor 上无等价物——MFA 是 org 级 `mfaItems` 或 user 级，对所有登录生效，且开了 MFA 的用户 Jellyfin LDAP bind 失效（§11.3）。本轮全集群 1FA；紧随其后的独立步骤：给 zhao 开 user 级 TOTP + Jellyfin 换 OIDC 插件。
2. **24h idle 超时消失**：Casdoor 的 access token 是绝对寿命（gate 应用 30 天），没有不活动登出。
3. **每个域名一跳**：首次访问多一次 302 到 `casdoor.example.com`（之后靠 `casdoor_session_id` 静默）。
4. **策略表从 ConfigMap 搬进 DB**：`init_data.json` 是声明式入口，但 lint 4b/4c 从"读 YAML"变成"读 SOPS 解密后的 JSON"——本地跑 lint 需要 age key，CI 没有。**这是 PR-gate 的一个前置决策**：要么 4b/4c 改读 SOPS 文件的**密文无关部分**（`sops` 的 `mac`/`lastModified` 之外没有明文），要么 Gate Model 读 `init-data.sops.yaml` 的一份**非密镜像**（`apps/casdoor/init-data-public.yaml`：sites/permissions 无密钥，applications 只留 `name`/`clientId`/`redirectUris`）。推荐后者：sites/permissions/applications 的非密字段进 git 明文，`init-data.sops.yaml` 只装 8 个 `clientSecret` + cert 私钥，两者由一个 lint 检查保证 key 集合一致。
