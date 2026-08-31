---
# CNPG Role-Password Mirror — Reflector 跨 ns 密码镜像(2026-08-29)
#
# 设计文档:把 12 个 cnpg 消费者 app-local SOPS secret 里的手工 DB 密码副本
# 换成 Reflector 从 database ns 源 secret 的注解驱动镜像,轮换从"改 N 处"
# 缩为"改 1 处"并自动传播(cnpg reload → 镜像 → reloader 滚动)。
# 本文件是 spec;实施计划见 docs/superpowers/plans/2026-08-29-cnpg-role-password-mirror.md。
# 架构评审 candidate 3(Worth exploring);候选 1/2 见 2026-08-27/28 两份 spec。
---

# CNPG Role-Password Mirror:Reflector 注解驱动镜像

**日期**:2026-08-29 **状态**:**已实施**(M0–M7 全部落地;M3 轮换演练通过 —— 轮换传播已实证;实测勘误见下) **背景**:cnpg 的 12 个 DB 角色密码源头在 `infrastructure/database/cnpg-cluster/role-password-<app>.sops.yaml`(SOPS 加密,`cnpg.io/reload=true` 热重载),但 Secret 是 ns 级对象 —— 每个消费者在自己 ns 里维护一份**手工拷贝**,轮换不传播,runbook 藏在 `authelia-forward-auth/kustomization.yaml` 头注释里。评审名单本身有误:**lanraragi 错列**(无 PG,本地文件库);**grafana / jellyfin / moviepilot 漏列** —— 实际 12 个消费者(11 个 app-local 副本 + grafana 的 `infrastructure/monitoring/grafana-db-secret.sops.yaml`)。

## 现状接口普查(12 消费者)

| app(role) | ns | 当前消费接口 | 目标接口 | 型 |
| --- | --- | --- | --- | --- |
| peerbanhelper | peerbanhelper | secretKeyRef `peerbanhelper-secret`.`database_password`(initContainer env `DB_PASSWORD`) | `peerbanhelper-role-password`.`password` | plain |
| openlist | openlist | secretKeyRef `openlist-secret`.`database_password` | `openlist-role-password`.`password` | plain |
| authelia | authelia | secretKeyRef `authelia-secret`.`AUTHELIA_STORAGE_POSTGRES_PASSWORD` | `authelia-role-password`.`password` | plain |
| grafana | monitoring | envValueFrom `grafana-db-password`.`password` | `grafana-role-password`.`password` | plain(infra 侧) |
| immich | immich | envFrom `immich-secret`(键 `DB_PASSWORD`) | 显式 env `DB_PASSWORD` ← `immich-role-password`.`password` | envFrom-plain |
| jellyfin | jellyfin | envFrom `jellyfin-secret`(键 `POSTGRES_PASSWORD`,✅ 实测) | 同上 ← `jellyfin-role-password` | envFrom-plain |
| gitea | gitea | envFrom `gitea-secret`(键 `GITEA__database__PASSWD`,✅ 实测,environment-to-ini) | 同上 ← `gitea-role-password` | envFrom-plain |
| moviepilot | moviepilot | envFrom `moviepilot-secret`(键 `DB_POSTGRESQL_PASSWORD`,✅ 实测) | 同上 ← `moviepilot-role-password` | envFrom-plain |
| hapi-hub | hapi-hub | envFrom `hapi-secret`(键 `DATABASE_URL`,URL 型,Step 2b 复核中 —— 源 role 名是 `hapi` 不是 `hapi-hub`,首轮脚本假阳性) | 显式 env + URL 组装 ← `hapi-role-password` | URL 型 |
| lldap | lldap | envFrom `lldap-secret`(键 `LLDAP_DATABASE_URL`) | env `LLDAP_DB_PASSWORD` + `LLDAP_DATABASE_URL: postgres://lldap:$(LLDAP_DB_PASSWORD)@pg-cluster-rw.database.svc:5432/lldap` | URL 型 |
| outline | outline | envFrom `outline-secret`(键 `DATABASE_URL`) | 同法:`postgres://outline:$(…)@pg-cluster-rw.database.svc:5432/outline` | URL 型 |
| vaultwarden | vaultwarden | envFrom `vaultwarden-secret`(键 `DATABASE_URL`) | 同法:`postgres://vaultwarden:$(…)@pg-cluster-rw.database.svc:5432/vaultwarden` | URL 型 |

**Pre-flight 实测(2026-08-29,结果粘在计划 Task 0)**:12 源 secret 齐(basic-auth,keys=password,username);**零漂移**(11/12 确认,hapi-hub 待 Step 2b);镜像名零冲突;grafana-db-password 含死键 `en`(repo 零引用,随文件删除);顺带发现 moviepilot 的 registry deps 漏 `infra-database-cluster`(M1 一并补)。URL 型判定:hapi-hub 若 Step 2b 命中 DATABASE_URL 内嵌,则 URL 型共 4 个(lldap/outline/vaultwarden/hapi-hub),M5 批次 accordingly。

## 机制事实(已核实)

- **Reflector(README 抓取 2026-08-29,chart 10.0.65 @ emberstack helm repo)**:注解 `reflector.v1.k8s.emberstack.com/reflection-allowed: "true"` + `reflection-auto-enabled: "true"` + `reflection-auto-namespaces: "^<ns>$"`(正则);auto 镜像**同名同键**整份复制(无键改名能力 ⇒ 消费侧统一用 `secretKeyRef key: password`);"monitor any changes done to the source objects" —— 源变即传播;**源删除 ⇒ auto 镜像删除**;注解关闭/ns 不再匹配 ⇒ 镜像删除;**目标 ns 已有同名对象则跳过并告警**(镜像名 `<app>-role-password` 与现有 app-local secret 名无一撞车,新 app 命名需避让 —— 记入 runbook)。
- **依赖变量展开(k8s API 参考,Pod v1 env.value)**:"$(VAR_NAME) are expanded using the **previously defined** environment variables" —— 同一 `env` 列表内,`DB_PASSWORD`(secretKeyRef)先于 `DATABASE_URL`(含 `$(DB_PASSWORD)`)定义即合法。URL 型三消费者的组装基础。
- **reloader 已全 fleet 接线**:25/25 个 app helmrelease 带 deployments `reloader.stakater.com/auto: "true"`;ignoreNamespaces 不含 database 与各 app ns ⇒ 镜像更新自动滚动重启,零新增配置。
- **cnpg 热重载**:`cnpg.io/reload=true` label(cluster.yaml 注释,2026-07 实证);轮换演练(M3)再证一次。
- **SOPS 元数据注解值加密是既有形态**(`cnpg.io/reload: ENC[…]` 先例):Flux 解密后 live secret 注解为明文 "true",reflector 读 live 对象 —— 加注解**不改变加密形态**。
- **ESO(文档抓取)**:kubernetes provider 的 `auth.serviceAccount` 同集群认证存在(SecretStore 侧)—— 可行但面更大(见否决记录)。

## 设计

### 源头:3 个注解,membership 在文件里

每个 `role-password-<app>.sops.yaml` 的 `metadata.annotations` 加(sops 手术,值会照常加密):

```yaml
reflector.v1.k8s.emberstack.com/reflection-allowed: "true"
reflector.v1.k8s.emberstack.com/reflection-auto-enabled: "true"
reflector.v1.k8s.emberstack.com/reflection-auto-namespaces: "^<app>$"
```

镜像目标 = 该 secret 唯一消费者 ns(锚定正则,不放大)。**membership 就地活在 secret 文件里** —— 与 substrate 的"行注册"不同但同精神:一个事实一处声明。

### 消费接口:两型模板

- **plain 型**(9 个):容器 env 里该变量改为 `secretKeyRef: {name: <app>-role-password, key: password}`(envFrom 应用加**显式 env 条目**;其余非 DB 键继续走 envFrom app-local secret)。
- **URL 型**(lldap/outline/vaultwarden):两条有序 env —— 先 `*_DB_PASSWORD`(secretKeyRef 同上),后 `<原 URL 键>: postgres://<user>:$(<前一条>)@pg-cluster-rw.database.svc:5432/<db>`(host/user/db 全部明文已知:Database CR + configmap)。**密码特殊字符约束与今天等价**(URL 整体今天也存在 sops 里,同样要 percent-encode);runbook 规定新密码用字母数字生成。

### 安装:独立 infra 组件(镜像 reloader 先例)

`infrastructure/reflector/`(namespace + kustomization + helmrelease,chart `reflector` pin `10.0.65`,源 = 新 `infrastructure/sources/emberstack.yaml` HelmRepository)+ `main.yaml` 第 20 个 infra 块 **`reflector`**(命名从 reloader 惯例,不带 infra- 前缀;dependsOn `infra-sources`;拓扑注释加一条独立分支)。app-registry 里 **11 个** PG app 行 deps 加 `- name: reflector`(grafana 不在 registry —— 它由 infra-monitoring KS 渲染,全新集群 bootstrap 时短暂等待镜像秒级自愈,不为此耦合 monitoring 的 deps)。

### 轮换 runbook(迁移后的全部操作)

1. 生成字母数字新密码;2. `sops edit infrastructure/database/cnpg-cluster/role-password-<app>.sops.yaml` 改 `password`;3. push(webhook 即时触发)。传播链自动:cnpg reload → live secret 更新 → reflector 镜像 → reloader 滚动 → app 用新密码重连。验证命令一组(见计划)。失败恢复 = revert 该 commit(旧值沿同链路传播)。

## 设计决策(grilling 两轮已定)

1. **Reflector 而非 ESO/kyverno/手动**(design-it-twice 否决记录):
   - ESO:CRD+controller 面;ExternalSecret 可做成第三个 registry(接口连续性好),同集群 SA 认证存在 —— 但为"无键改名需求"引入 Store bootstrap 对象 + operator→ESO→secret 两级渲染链,12 个目标不值得。
   - kyverno generate/clone:零新组件但 repo 零 generate 先例,clone/synchronize 跨 ns 语义未实证,失败模式隐蔽 —— 不做第一个实验场。
   - 手动+runbook:双写漂移类保留,评审目标(轮换传播)未达成。
2. **范围 12 全量**:漂移类要么全消灭要么仍在;grafana/jellyfin/moviepilot 留双写 = candidate 3 未完成。
3. **同 commit 删旧键**:每 app 一个 commit(helmrelease 改引用 + 源加注解 + 删 app-local 旧键),`git revert` 对称回滚;stale 键不滞留("好心同步旧键"不可表达)。
4. **canary = peerbanhelper + 真实轮换演练**:已是 secretKeyRef 接口(最小 diff)、reloader 已接、爆炸半径小;切换后真改一次密码,"轮换会传播"这一核心主张获得唯一实证。后续批次只做镜像值 sha256 一致性抽验。
5. **grafana 切换与删 `grafana-db-secret.sops.yaml` 分两个 commit**:monitoring KS prune 删旧 secret 时新引用已生效,无竞态。
6. **本轮无对象所有权转移**:镜像 secret 是全新对象,app-local secret 保留(只删 DB 键)⇒ **不需要** marker / adopt-then-prune;canary→batch 纪律保留(机制金丝雀先行,批次按接口型分组隔离风险)。

## 上线:M0→M7(详见计划)

- **M0 pre-flight(用户侧命令,零 commit)**:源 secret 存在性/键型;12 个 app-local secret 的键名清单;**漂移检测**(逐键 sha256 与 database 源值比对,自动发现"哪个键装着 DB 密码"+ 是否已漂移);grafana-db-password 键面(整文件删除前提);URL 型 env 展开冒烟(可选 kubectl run)。
- **M1 安装**:sources/emberstack + infrastructure/reflector + main.yaml 块 + app-registry 11 行 deps。验证:reflector Ready。
- **M2a 金丝雀上注解**:仅 `role-password-peerbanhelper.sops.yaml` 加 3 注解。验证:peerbanhelper ns 出现同名镜像,键 username/password,值 sha256 与源一致。**先立新对象再切消费**(adopt-then-prune 精神的对应物)。
- **M2b 金丝雀切换**:helmrelease 改 secretKeyRef + 删 peerbanhelper-secret 旧键(同 commit)。验证:pod 滚动一次、Ready、功能正常。
- **M3 轮换演练**:真改 peerbanhelper 密码(单 sops 文件)。验证:cnpg reload 日志 → 源更新 → 镜像更新 → reloader 滚动 → app Ready。**新密码即最终值,不回转**。
- **M4 批次 A(plain 型 8 个)**:authelia/openlist/immich/jellyfin/gitea/moviepilot/hapi-hub 各一文件对(helmrelease+源注解+删键,单 commit)。验证:8 app 全 Ready + 抽验镜像 sha256。
- **M5 批次 B(URL 型 3 个)**:lldap/outline/vaultwarden,依赖变量展开是新模式,独立成批。验证含 URL 型 pod Ready + DB 连接正常。
- **M6a/M6b grafana**:切换(infra-monitoring helmrelease envValueFrom 改名)→ 验证 → 删 `grafana-db-secret.sops.yaml` + kustomization 引用(第二个 commit)。
- **M7 文档收尾**:CONTEXT.md 新词条(Role-Password Mirror);add-app skill 的 Database/Secrets 节 + deps 表;CLAUDE.md Secrets 行;sorting.instructions.md;authelia-forward-auth 头注释的 runbook 段退役 → 指向词条;spec 状态更新。

## 实测勘误(2026-08-29 实施轮)

1. **sops 3.13.3 `delete` 参数解析 bug**:子命令后的 flag(`-i`)被当位置参数,config 加载器把 key 路径也当文件名匹配 creation rules 报 "no matching creation rules found"。删键改走 scratch-file 管线:`sops -d > .scratch.sops.yaml → yq -iy 'del(.stringData.KEY)' → sops -e 回写 → rm scratch`。yq 是 kislyuk 版(jq 语法,`-i` 必须配 `-y`);yq 报错会把目标文件截空 —— 管线必须每步校验后再回写。
2. **明文 scratch 遗留 near-miss**:调试轮的 `.scratch-authelia.sops.yaml`(含全部解密键)在工作区躺了近两小时,M7 提交前 git status 才暴露,已粉碎。教训:scratch 管线必须 `trap`/立即清理,且提交前 status 检查是最后一道闸。
3. **验证循环的 zsh 假阳性**:M5 ① 用 `set -- $pair` 拆参,zsh 不做无引号变量分词 → $1=整串 NotFound、$2=空 → diff 两侧皆空 → 假 "IN-SYNC"。逐条显式命令补验 4/4 真 IN-SYNC。判读输出时先看两侧是否都报错。
4. **env-expand 冒烟被真实负载替代**:harbor 代理无 busybox,冒烟 pod 拉不下镜像;M5 ② 直接在四个真实 workload 里验证了 `$(VAR)` 展开(4/4 输出 1)。
5. **M3 演练终值即现值**:peerbanhelper 当前密码就是演练密码,未回转(设计如此)。
6. **grafana-db-password 死键 `en`**:repo 零引用,随 M6b 文件删除消失。
7. **顺带修复**:moviepilot 的 app-registry 行缺 `infra-database-cluster` dep(pg-moviepilot 存在但行里漏标)—— M1 一并补上。

## 风险与回滚

- **cutover 窗口**:app KS 同轮 reconcile 内 secret 键删除可能先于 helm upgrade 落地 —— 若 pod 恰在窗口内重启,`CreateContainerConfigError` 秒~分钟级自愈(helm upgrade 落地即恢复)。金丝雀与批次 A 首个 app 实证;最坏 revert。
- **轮换时序**:cnpg reload 慢/失败时,app 新密码连旧库报 auth 失败直至 reload 完成。runbook 明确"轮换后盯 cnpg operator 日志";恢复 = revert sops commit。此风险今天同样存在(两文件同 push 两路 reconcile),非新增。
- **pre-flight 漂移**:若某 app 当前副本 ≠ 源,切换即"换密码"。处置:该 app 提前轮换一次(沿新机制,一步到位)或先手工对齐再切。
- **镜像名撞车**:reflector 对已存在同名对象跳过并告警 —— 新 app 不得在 app ns 已有 `<app>-role-password` 命名的 secret(记入 add-app skill)。
- **URL 型特殊字符**:与今天等价;runbook 规定密码生成规则。
- **回滚**:每 commit 独立 `git revert`;M2b/M4/M5 的 revert 恢复 envFrom 旧键 + 源注解仍在(镜像无害滞留,或同 revert 撤注解);grafana M6b revert 恢复文件即恢复 secret。

## 明确不做

- 不动 CNPG managed roles 结构、`Database` CR、`cnpg.io/reload` 机制。
- 不做"CNPG 生成密码为源"的反转(那才动加密形态;repo 持密码是全新集群 bootstrap 与带外恢复的依赖)。
- 不动 redis 密码(immich-redis-secret 等非 cnpg 源)、authelia-oidc-jwks / users-database 等非 DB secret。
- lanraragi(无 PG)不涉及;ESO/kyverno 不引入;ResourceSetInputProvider 不引入。
- 不给 13 个非 PG app 的 registry 行加 reflector deps;不耦合 infra-monitoring 的 deps(grafana bootstrap 窗口自愈)。
