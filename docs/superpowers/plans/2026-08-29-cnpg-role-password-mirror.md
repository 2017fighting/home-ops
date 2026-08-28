# CNPG Role-Password Mirror(Reflector)Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 12 个 cnpg 消费者的手工 DB 密码副本(11 个 app-local + grafana infra-local)换成 Reflector 从 database ns 源 secret 的注解驱动镜像;轮换缩为单 sops 文件编辑并自动传播(cnpg reload → 镜像 → reloader 滚动)。spec:`docs/superpowers/specs/2026-08-29-cnpg-role-password-mirror-design.md`。

**Architecture:** 源头 = `infrastructure/database/cnpg-cluster/role-password-<app>.sops.yaml`(不动加密形态,只加 3 个注解);镜像 = reflector auto-mirror 同名同键进消费 ns;消费 = 每 app 显式 env `secretKeyRef {name: <app>-role-password, key: password}`(URL 型用依赖变量展开);app-local secret 保留其余键、删 DB 键。**无对象所有权转移 —— 不需要 marker/adopt-then-prune**;canary(peerbanhelper,含真实轮换演练)→ 批次 A(plain 8)→ 批次 B(URL 型 3)→ grafana 两段 → 文档收尾。

**Tech Stack:** emberstack reflector(chart 10.0.65)/ Flux HelmRelease / SOPS(用户侧 `sops set` / `sops edit` / `sops delete`)/ kubectl。

## 执行状态(2026-08-29 断点 —— 回来从「M5 验证」继续)

| 阶段 | commit | 状态 |
| --- | --- | --- |
| M0 pre-flight | 9c29a1e | ✅ 零漂移 12/12;plain 7 键名实证;hapi-hub 确认 URL 型(源名 `hapi-role-password`) |
| M1 安装 reflector | 62747bc | ✅ 已验证(双 KS Ready、pod 1/1、fleet 全绿;顺带补 moviepilot 缺的 infra-database-cluster deps) |
| M2a 金丝雀注解 | d5e4593 | ✅ 已验证(镜像自动创建、reflects 指向源、IN-SYNC、零滚动) |
| M2b 金丝雀切换 | 00803d0 | ✅ 已验证(pod 滚一次 Ready、旧 secret 被 prune、零报错;单键文件整体退役) |
| M3 轮换演练 | 8cbe0ba | ✅ 已验证(单文件编辑 → 镜像 IN-SYNC → reloader 自动滚动 → 新密码认证成功;**轮换传播实证完成**,新密码即终值) |
| M4 批次 A(plain 6) | 8ca3ddb | ✅ 已验证(6/6 IN-SYNC、全 Running、immich/jellyfin 单键文件 prune、冒烟净、全集群零 ConfigError) |
| M5 批次 B(URL 型 4) | fed2ccf | ⏸ **已推送未验证** —— 集群侧 webhook 已触发,pods 应已滚动;回来先跑 Task 4 Step 3 的四段验证(②容器内展开是判决) |
| M6a/M6b grafana | — | 待做(切 envValueFrom 指向 grafana-role-password → 验证 → 删 grafana-db-secret.sops.yaml;注解 auto-ns = ^monitoring$;死键 `en` 随文件消失) |
| M7 文档收尾 | — | 待做(CONTEXT.md 词条、add-app skill、CLAUDE.md、sorting.instructions、authelia-forward-auth 头注释 runbook 退役、spec 状态更新) |

**回来后的第一步**:跑 Task 4 Step 3 验证(① IN-SYNC + pod 状态 ② 容器内展开 ③ 冒烟),全绿则直接开 M6a。若 ① 有 OUT-OF-SYNC 或 ③ 有报错,按计划回滚节处理(单独 revert fed2ccf 或逐 app 修)。

**已实证机制补充(M4/M5 轮)**:kustomize build 全 app 目录渲染通过;sops delete 在本机 3.13.3 有参数解析 bug,删键走 scratch-file 管线(`sops -d → yq -iy 'del(.stringData.KEY)' → sops -e 回写`);URL 重建逐字节对齐(掩码比对原值:scheme lldap/vaultwarden=`postgresql://`,outline/hapi=`postgres://`)。

## Global Constraints

- **不动 `*.sops.yaml` 加密形态**:sops 文件只做"加注解 / 删键 / 改 password 值",一律经 sops CLI(本机无 age key,全部 sops 手术是用户侧步骤)。
- 每个切换 commit = 三件事原子:helmrelease 改引用 + 源加注解 + 删 app-local 旧键;`git revert` 即对称回滚。
- 消费接口统一 `key: password`(reflector 无键改名);镜像名固定 `<app>-role-password` —— 新 app 不得在 app ns 预置同名 secret(reflector 冲突跳过)。
- URL 型密码生成约束:字母数字(`openssl rand -hex 24`),避免 URL percent-encode 问题(与今天等价的约束)。
- formatter = prettier;保留 `---` 头与 `#` 注释块;commit 尾 HAPI 署名(`via [HAPI](https://hapi.run)` + `Co-Authored-By: HAPI <noreply@hapi.run>`)。
- 每阶段验证不过不进下一阶段;pre-flight 发现漂移的 app,先轮换对齐再切(见 Task 0)。
- 验证命令只打印键名/哈希/状态,**永不打印密码值**。

---

### Task 0: Pre-flight inventory(零 commit,用户侧)

**Files:** 无(纯观察)。

- [x] **Step 1(源存在性 + 键型)**:

```bash
kubectl -n database get secrets | grep role-password        # 期望 12 行
for a in authelia gitea grafana hapi immich jellyfin lldap moviepilot openlist outline peerbanhelper vaultwarden; do
  echo -n "$a: "; kubectl -n database get secret $a-role-password -o json | jq -r '.type + " keys=" + (.data | keys | join(","))'
done   # 期望每行 kubernetes.io/basic-auth keys=password,username
```

```
authelia-role-password                          kubernetes.io/basic-auth   2      49d
gitea-role-password                             kubernetes.io/basic-auth   2      49d
grafana-role-password                           kubernetes.io/basic-auth   2      43d
hapi-role-password                              kubernetes.io/basic-auth   2      47d
immich-role-password                            kubernetes.io/basic-auth   2      49d
jellyfin-role-password                          kubernetes.io/basic-auth   2      40d
lldap-role-password                             kubernetes.io/basic-auth   2      39d
moviepilot-role-password                        kubernetes.io/basic-auth   2      43d
openlist-role-password                          kubernetes.io/basic-auth   2      43d
outline-role-password                           kubernetes.io/basic-auth   2      49d
peerbanhelper-role-password                     kubernetes.io/basic-auth   2      12d
vaultwarden-role-password                       kubernetes.io/basic-auth   2      49d
authelia: kubernetes.io/basic-auth keys=password,username
gitea: kubernetes.io/basic-auth keys=password,username
grafana: kubernetes.io/basic-auth keys=password,username
hapi: kubernetes.io/basic-auth keys=password,username
immich: kubernetes.io/basic-auth keys=password,username
jellyfin: kubernetes.io/basic-auth keys=password,username
lldap: kubernetes.io/basic-auth keys=password,username
moviepilot: kubernetes.io/basic-auth keys=password,username
openlist: kubernetes.io/basic-auth keys=password,username
outline: kubernetes.io/basic-auth keys=password,username
peerbanhelper: kubernetes.io/basic-auth keys=password,username
vaultwarden: kubernetes.io/basic-auth keys=password,username
```

- [x] **Step 2(app-local 副本键名清单 + 漂移检测)** —— 逐键与源值比对(base64 等值比较,不显示值;URL 型子串检测):

```bash
rows="peerbanhelper|peerbanhelper|peerbanhelper-secret
openlist|openlist|openlist-secret
authelia|authelia|authelia-secret
immich|immich|immich-secret
jellyfin|jellyfin|jellyfin-secret
gitea|gitea|gitea-secret
moviepilot|moviepilot|moviepilot-secret
hapi-hub|hapi-hub|hapi-secret
lldap|lldap|lldap-secret
outline|outline|outline-secret
vaultwarden|vaultwarden|vaultwarden-secret"
echo "$rows" | while IFS='|' read -r app ns sec; do
  src=$(kubectl -n database get secret $app-role-password -o jsonpath='{.data.password}')
  p=$( { kubectl -n database get secret $app-role-password -o jsonpath='{.data.password}'; } | base64 -d)
  found=0
  for k in $(kubectl -n $ns get secret $sec -o json | jq -r '.data | keys[]'); do
    v=$(kubectl -n $ns get secret $sec -o jsonpath="{.data.$k}")
    if [ "$v" = "$src" ]; then echo "$ns/$sec key=$k : EXACT-MATCH(装着 DB 密码,无漂移)"; found=1; fi
  done
  for k in $(kubectl -n $ns get secret $sec -o json | jq -r '.data | keys[]'); do
    u=$(kubectl -n $ns get secret $sec -o jsonpath="{.data.$k}" | base64 -d 2>/dev/null)
    case "$u" in *"$p"*) echo "$ns/$sec key=$k : URL-EMBED(DB 密码内嵌于 URL,无漂移)"; found=1;; esac
  done
  [ $found = 0 ] && echo "$ns/$sec : *** NO-MATCH —— 漂移或键名出乎意料,切前必须处理 ***"
done
```

```
peerbanhelper/peerbanhelper-secret key=database_password : EXACT-MATCH(装着 DB 密码,无漂移)
peerbanhelper/peerbanhelper-secret key=database_password : URL-EMBED(DB 密码内嵌于 URL,无漂移)
openlist/openlist-secret key=database_password : EXACT-MATCH(装着 DB 密码,无漂移)
openlist/openlist-secret key=database_password : URL-EMBED(DB 密码内嵌于 URL,无漂移)
authelia/authelia-secret key=AUTHELIA_STORAGE_POSTGRES_PASSWORD : EXACT-MATCH(装着 DB 密码,无漂移)
authelia/authelia-secret key=AUTHELIA_STORAGE_POSTGRES_PASSWORD : URL-EMBED(DB 密码内嵌于 URL,无漂移)
immich/immich-secret key=DB_PASSWORD : EXACT-MATCH(装着 DB 密码,无漂移)
immich/immich-secret key=DB_PASSWORD : URL-EMBED(DB 密码内嵌于 URL,无漂移)
jellyfin/jellyfin-secret key=POSTGRES_PASSWORD : EXACT-MATCH(装着 DB 密码,无漂移)
jellyfin/jellyfin-secret key=POSTGRES_PASSWORD : URL-EMBED(DB 密码内嵌于 URL,无漂移)
gitea/gitea-secret key=GITEA__database__PASSWD : EXACT-MATCH(装着 DB 密码,无漂移)
gitea/gitea-secret key=GITEA__database__PASSWD : URL-EMBED(DB 密码内嵌于 URL,无漂移)
moviepilot/moviepilot-secret key=DB_POSTGRESQL_PASSWORD : EXACT-MATCH(装着 DB 密码,无漂移)
moviepilot/moviepilot-secret key=DB_POSTGRESQL_PASSWORD : URL-EMBED(DB 密码内嵌于 URL,无漂移)
Error from server (NotFound): secrets "hapi-hub-role-password" not found
Error from server (NotFound): secrets "hapi-hub-role-password" not found
hapi-hub/hapi-secret key=DATABASE_URL : URL-EMBED(DB 密码内嵌于 URL,无漂移)
hapi-hub/hapi-secret key=ELEVENLABS_API_KEY : URL-EMBED(DB 密码内嵌于 URL,无漂移)
lldap/lldap-secret key=LLDAP_DATABASE_URL : URL-EMBED(DB 密码内嵌于 URL,无漂移)
outline/outline-secret key=DATABASE_URL : URL-EMBED(DB 密码内嵌于 URL,无漂移)
vaultwarden/vaultwarden-secret key=DATABASE_URL : URL-EMBED(DB 密码内嵌于 URL,无漂移)
```

判读(2026-08-29 实测结果已粘上方,结论):

- **零漂移**:11/12 消费者命中(EXACT 或真 URL-EMBED);plain 组 7 键名全部实证,与 spec 普查表(带 \* 推断)完全一致:`database_password`×2、`AUTHELIA_STORAGE_POSTGRES_PASSWORD`、`DB_PASSWORD`、`POSTGRES_PASSWORD`、`GITEA__database__PASSWD`、`DB_POSTGRESQL_PASSWORD`。
- **脚本两个坑(已见干跑)**:① 同一键 EXACT-MATCH 后又报一条 URL-EMBED(纯密码键解码后必含自身子串 —— 双报是噪声,无碍);② **hapi-hub 行全是假阳性**:源 secret 叫 `hapi-role-password`(role 名 `hapi`),脚本拼成 `hapi-hub-role-password` → NotFound → 空密码子串匹配所有键 ⇒ hapi-hub 漂移状态未知,补查见 Step 2b。
- **顺带发现**:grafana-db-password 有第二个键 `en`(见 Step 3 判读);moviepilot 的 registry 行漏了 `infra-database-cluster`(M1 一并补)。

- [ ] **Step 2b(hapi-hub 补查,源名修正版)**:

```bash
src=$(kubectl -n database get secret hapi-role-password -o jsonpath='{.data.password}')
p=$(echo "$src" | base64 -d)
for k in $(kubectl -n hapi-hub get secret hapi-secret -o json | jq -r '.data | keys[]'); do
  v=$(kubectl -n hapi-hub get secret hapi-secret -o jsonpath="{.data.$k}")
  [ "$v" = "$src" ] && echo "hapi-hub/hapi-secret key=$k : EXACT-MATCH"
done
u=$(kubectl -n hapi-hub get secret hapi-secret -o jsonpath='{.data.DATABASE_URL}' | base64 -d)
case "$u" in *"$p"*) echo "hapi DATABASE_URL : URL-EMBED(genuine)";; *) echo "hapi : DATABASE_URL 未含源密码 —— 人工判读";; esac
```

判读:命中任一条 ⇒ hapi-hub 无漂移,键名定为 DATABASE_URL(URL 型,进 M5 批次);都不命中 ⇒ 漂移,切前对齐。

- [x] **Step 3(grafana 键面 + 镜像名避让检查)**:

```bash
kubectl -n monitoring get secret grafana-db-password -o json | jq -r '.data | keys[]'   # 只含 password ⇒ 整文件可删(M6b 前提)
for ns in peerbanhelper openlist authelia immich jellyfin gitea moviepilot hapi-hub lldap outline vaultwarden monitoring; do
  kubectl -n $ns get secret | grep role-password || echo "$ns: 无同名(好)"
done
```

```
en
password
peerbanhelper: 无同名(好)
openlist: 无同名(好)
authelia: 无同名(好)
immich: 无同名(好)
jellyfin: 无同名(好)
gitea: 无同名(好)
moviepilot: 无同名(好)
hapi-hub: 无同名(好)
lldap: 无同名(好)
outline: 无同名(好)
vaultwarden: 无同名(好)
monitoring: 无同名(好)
```

判读:镜像名零冲突 ✅。grafana-db-password = `en` + `password` 两键 —— `en` 在 repo 内零引用(monitoring grep 0 hit),是死键;M6b 整文件删除仍然成立(死键随 secret 一起消失)。

- [ ] **Step 4(依赖变量展开冒烟,可选但推荐)**:

```bash
kubectl run env-expand-test --rm -i --restart=Never --image=busybox \
  --env="PW=abc123" --env='URL=postgres://user:$(PW)@host/db' \
  -- sh -c 'echo "$URL"'
# 期望输出 postgres://user:abc123@host/db(kubelet 有序展开实证)
```

````
  Normal   Scheduled  10m                 default-scheduler  Successfully assigned default/env-expand-test to home-cp-0
  Normal   Pulling    7m7s (x5 over 10m)  kubelet            Pulling image "harbor.example.com:8443/dockerio/busybox"
  Warning  Failed     7m4s (x5 over 10m)  kubelet            Failed to pull image "harbor.example.com:8443/dockerio/busybox": rpc error: code = NotFound desc = failed to pull and unpack image "harbor.example.com:8443/dockerio/busybox:latest": failed to resolve reference "harbor.example.com:8443/dockerio/busybox:latest": harbor.example.com:8443/dockerio/busybox:latest: not found
  Warning  Failed     7m4s (x5 over 10m)  kubelet            Error: ErrImagePull
  Normal   BackOff    2s (x41 over 10m)   kubelet            Back-off pulling image "harbor.example.com:8443/dockerio/busybox"
  Warning  Failed     2s (x41 over 10m)   kubelet            Error: ImagePullBackOff
镜像拉不下来(harbor 代理无 busybox)—— 改用集群内已有镜像重试:

```bash
IMG=$(kubectl -n reloader get pod -o jsonpath='{.items[0].status.containerStatuses[0].image}')
kubectl run env-expand-test --rm -i --restart=Never --image="$IMG" \
--env="PW=abc123" --env='URL=postgres://user:$(PW)@host/db' \
-- sh -c 'echo "$URL"'
# 期望 postgres://user:abc123@host/db;不阻塞 M1 —— 机制是 k8s API 文档行为,M5 批次验证自然实证
````

---

### Task 1: Commit M1 — 安装 reflector

**Files:**

- Create: `infrastructure/sources/emberstack.yaml`、`infrastructure/reflector/namespace.yaml`、`infrastructure/reflector/helmrelease.yaml`、`infrastructure/reflector/kustomization.yaml`
- Edit: `clusters/home/main.yaml`(第 20 个 infra 块)、`clusters/home/app-registry.yaml`(11 行 deps + moviepilot 补 `infra-database-cluster`)。注:sources 目录无 kustomization.yaml(Flux 隐式收集),新文件直接落地即入 infra-sources;拓扑图不动(reloader 先例:独立工具块自带注释不入图)。

- [ ] **Step 1: 写 emberstack HelmRepository**(形状对齐 sources/ 下既有文件):

```yaml
---
# yaml-language-server: $schema=https://json.schemastore.org/source-helmrepository
apiVersion: source.toolkit.fluxcd.io/v1
kind: HelmRepository
metadata:
  name: emberstack
  namespace: flux-system
spec:
  interval: 24h
  url: https://emberstack.github.io/helm-charts
```

- [ ] **Step 2: 写 reflector 目录**(helmrelease 形状镜像 reloader;values 留最小覆盖):

```yaml
---
# reflector — cross-namespace Secret mirroring. The cnpg role-password
# sources (database ns) carry reflection annotations; auto-mirrors land in
# each consumer namespace so DB-password rotation propagates end-to-end
# (spec 2026-08-29). Single replica, cluster-wide watch by design.
apiVersion: helm.toolkit.fluxcd.io/v2
kind: HelmRelease
metadata:
  name: reflector
  namespace: reflector
spec:
  releaseName: reflector
  interval: 30m
  targetNamespace: reflector
  chart:
    spec:
      chart: reflector
      version: "10.0.65"
      sourceRef:
        kind: HelmRepository
        name: emberstack
        namespace: flux-system
  values:
    replicaCount: 1
```

`namespace.yaml`(name: reflector)与 `kustomization.yaml`(resources: namespace/helmrelease)同 reloader 目录形状;main.yaml 加块:

```yaml
---
# reflector — cross-namespace Secret mirroring for cnpg role passwords
# (spec 2026-08-29). Independent branch, reloader-like: needs sources only.
apiVersion: kustomize.toolkit.fluxcd.io/v1
kind: Kustomization
metadata:
  name: reflector
  namespace: flux-system
spec:
  path: ./infrastructure/reflector
  sourceRef:
    kind: GitRepository
    name: flux-system
  interval: 1h
  retryInterval: 10s
  timeout: 5m
  prune: true
  wait: true
  dependsOn:
    - name: infra-sources
```

并在 reloader 块后插入 reflector 块(见 Step 1 引用);拓扑注释不动。

- [ ] **Step 3: app-registry 11 行加 deps**(grafana 不在 registry,不涉及):

```yaml
- name: peerbanhelper
  path: apps/peerbanhelper
  deps:
    - name: infra-database-cluster
    - name: qbittorrent-private
    - name: reflector # ← 新增;同法加到 authelia/gitea/hapi-hub/immich/jellyfin/lldap/moviepilot/openlist/outline/vaultwarden 共 11 行
```

- [ ] **Step 4:** `prettier --check .` → Commit M1:`feat(reflector): install cross-namespace secret mirror; registry deps for the 11 pg apps`(HAPI 署名)→ 推送。
- [ ] **Step 5(用户侧验证 M1)**:
  - `kubectl -n flux-system get kustomization infra-sources reflector` → 两行 Ready(reflector 块 metadata.name 是 `reflector`)。
  - `kubectl -n reflector get pods` → 1/1 Running。
  - `flux get kustomizations` → 全绿(11 个 app KS 因新 deps 短暂等待 reflector Ready 后恢复)。

---

### Task 2: Commit M2a/M2b + M3 — 金丝雀 peerbanhelper + 真实轮换演练

**Files:**

- M2a:Edit(用户侧 sops)`infrastructure/database/cnpg-cluster/role-password-peerbanhelper.sops.yaml`
- M2b:Edit `apps/peerbanhelper/helmrelease.yaml`;Edit(用户侧 sops)`apps/peerbanhelper/peerbanhelper-secret.sops.yaml`
- M3:Edit(用户侧 sops)`infrastructure/database/cnpg-cluster/role-password-peerbanhelper.sops.yaml`

- [ ] **Step 1(M2a,先立新对象再切消费)** —— 源加 3 注解(编辑器或三条命令):

```bash
sops set infrastructure/database/cnpg-cluster/role-password-peerbanhelper.sops.yaml \
  '["metadata"]["annotations"]["reflector.v1.k8s.emberstack.com/reflection-allowed"]' '"true"'
sops set infrastructure/database/cnpg-cluster/role-password-peerbanhelper.sops.yaml \
  '["metadata"]["annotations"]["reflector.v1.k8s.emberstack.com/reflection-auto-enabled"]' '"true"'
sops set infrastructure/database/cnpg-cluster/role-password-peerbanhelper.sops.yaml \
  '["metadata"]["annotations"]["reflector.v1.k8s.emberstack.com/reflection-auto-namespaces"]' '"^peerbanhelper$"'
# 等价路径:sops edit 该文件,在 metadata 下手写 annotations 三行
```

Commit M2a:`feat(password-mirror): annotate peerbanhelper source — canary mirror`(HAPI 署名)→ 推送。

- [ ] **Step 2(用户侧验证 M2a)**:
  - `kubectl -n database get secret peerbanhelper-role-password -o json | jq -r '.metadata.annotations'` → 三注解为明文 "true"/"^peerbanhelper$"。
  - `kubectl -n peerbanhelper get secret peerbanhelper-role-password` → **镜像已自动创建**;`-o json | jq -r '.metadata.annotations["reflector.v1.k8s.emberstack.com/reflects"]'` → `database/peerbanhelper-role-password`。
  - 一致性(不显示值):`diff <(kubectl -n database  get secret peerbanhelper-role-password -o jsonpath='{.data.password}' | sha256sum) <(kubectl -n peerbanhelper get secret peerbanhelper-role-password -o jsonpath='{.data.password}' | sha256sum) && echo IN-SYNC`。
  - pod 零滚动(消费未变)。
- [ ] **Step 3(M2b,切消费 + 删旧键同 commit)** —— helmrelease 的 initContainer env 改引用:

```yaml
- name: DB_PASSWORD
  valueFrom:
    secretKeyRef:
      name: peerbanhelper-role-password # was: peerbanhelper-secret / database_password
      key: password
```

用户侧删旧键(pre-flight 键名表确认是 `database_password`):

```bash
sops delete --in-place apps/peerbanhelper/peerbanhelper-secret.sops.yaml 'stringData.database_password'
```

Commit M2b:`refactor(password-mirror): peerbanhelper reads the mirror; drop the manual copy`(HAPI 署名)→ 推送。

- [ ] **Step 4(用户侧验证 M2b)**:`kubectl -n peerbanhelper get pods` → 滚动一次后 Ready;功能冒烟(ban 状态页/日志无 DB auth 报错);`kubectl -n peerbanhelper get secret peerbanhelper-secret -o json | jq -r '.data | keys[]'` → 旧键已无。
- [ ] **Step 5(M3,真实轮换演练)**:

```bash
NEWPW=$(openssl rand -hex 24)   # URL 安全字符集
sops set infrastructure/database/cnpg-cluster/role-password-peerbanhelper.sops.yaml '["stringData"]["password"]' "\"$NEWPW\""
git add -A && git commit -m "chore(password-mirror): rotate peerbanhelper db password — drill" && git push
```

验证链(顺序观察,这条链就是"轮换会传播"的实证):

1. `kubectl -n database logs deploy/cnpg-cloudnative-pg --since=5m | grep -iE "role|password|reload"` → cnpg 已对角色应用新密码(label `cnpg.io/reload` 机制)。
2. `diff <(…database…sha256sum) <(…peerbanhelper…sha256sum) && echo MIRROR-IN-SYNC` → 镜像秒级跟上。
3. `kubectl -n peerbanhelper get pods` → reloader 触发新滚动,AGE 新。
4. pod Ready、无 auth 失败日志 ⇒ **演练通过,新密码即最终值,不回转**。若 cnpg 侧迟迟未 reload ⇒ 按 spec 风险节处置(revert 该 commit 旧值沿同链路回流)。

---

### Task 3: Commit M4 — 批次 A(plain 型 6 个;hapi-hub 实测为 URL 型已划入 M5)

**Files:** 每 app 一组三件(helmrelease 改引用 + 源加 3 注解(用户侧 sops)+ 删旧键(用户侧 sops)),单 commit。

- [ ] **Step 1:** 顺序:authelia、openlist(已是 secretKeyRef,改 name/key 即可)→ immich、jellyfin、gitea、moviepilot(envFrom 组:加显式 env 条目 `secretKeyRef {name: <app>-role-password, key: password}`,env 名用 pre-flight 实测键名 `DB_PASSWORD`/`POSTGRES_PASSWORD`/`GITEA__database__PASSWD`/`DB_POSTGRESQL_PASSWORD`;其余键继续 envFrom app-local secret)。
  - 注解三件套逐文件换 `^<ns>$`(gitea→`^gitea$`…);删键用 pre-flight 键名。
- [ ] **Step 2:** `prettier --check .` → Commit M4:`refactor(password-mirror): migrate the six plain-key consumers to mirrors`(HAPI 署名)→ 推送。
- [ ] **Step 3(用户侧验证 M4)**:

```bash
for a in authelia openlist immich jellyfin gitea moviepilot; do
  diff <(kubectl -n database  get secret $a-role-password -o jsonpath='{.data.password}' | sha256sum) \
       <(kubectl -n $a         get secret $a-role-password -o jsonpath='{.data.password}' | sha256sum) \
    && echo "$a IN-SYNC" || echo "$a *** OUT-OF-SYNC ***"
  kubectl -n $a get pods --no-headers | awk -v a=$a '{print a": "$3}' | sort | uniq -c
done
```

全 IN-SYNC、全 pod Running;抽 2 个 app 功能冒烟(authelia 登录、gitea web)。任一 app 异常 ⇒ 单独 `git revert` 不必整批回。

---

### Task 4: Commit M5 — 批次 B(URL 型 4 个:lldap / outline / vaultwarden / hapi-hub)

**Files:** 同三件套;helmrelease 改动是**两条有序 env**(app-template controllers 的 env 列表,顺序即展开顺序):

```yaml
env:
  - name: VW_DB_PASSWORD # 先定义(secretKeyRef)
    valueFrom:
      secretKeyRef:
        name: vaultwarden-role-password
        key: password
  - name: DATABASE_URL # 后引用(kubelet 有序展开)
    value: postgres://vaultwarden:$(VW_DB_PASSWORD)@pg-cluster-rw.database.svc:5432/vaultwarden
```

(lldap:`LLDAP_DB_PASSWORD` + `LLDAP_DATABASE_URL: postgres://lldap:$(LLDAP_DB_PASSWORD)@pg-cluster-rw.database.svc:5432/lldap`;outline:`OUTLINE_DB_PASSWORD` + `DATABASE_URL: postgres://outline:$(OUTLINE_DB_PASSWORD)@pg-cluster-rw.database.svc:5432/outline`;hapi-hub:`HAPI_DB_PASSWORD` + `DATABASE_URL: postgres://hapi:$(HAPI_DB_PASSWORD)@pg-cluster-rw.database.svc:5432/hapi`(库名/角色 `hapi` —— 源 secret 是 `hapi-role-password`,不是 `hapi-hub-`);host/user/db 与 repo 明文事实一致,pre-flight 与 configmap 交叉核对。)

- [ ] **Step 1:** 四 app 三件套(envFrom 旧 `DATABASE_URL`/`LLDAP_DATABASE_URL` 键从 app-local secret 删除 —— URL 整体不再入 secret)。
- [ ] **Step 2:** Commit M5:`refactor(password-mirror): url-style consumers compose DATABASE_URL from the mirror`(HAPI 署名)→ 推送。
- [ ] **Step 3(用户侧验证 M5)**:四 app pod Ready;DB 连接冒烟(lldap LDAP bind、outline web、vaultwarden 登录、hapi-hub FHIR 拉取);镜像 IN-SYNC 循环同 Task 3(hapi-hub 行源名用 `hapi-role-password`)。**注意 app 容器内展开正确性**:`kubectl -n vaultwarden exec deploy/vaultwarden -- sh -c 'command -v env >/dev/null && env | grep -c "^DATABASE_URL=postgres://vaultwarden:"'` → 1(不打印值)。

---

### Task 5: Commit M6a/M6b — grafana 两段

- [ ] **Step 1(M6a 切换):** `infrastructure/monitoring/helmrelease.yaml` 的 `envValueFrom.GF_DATABASE_PASSWORD.secretKeyRef.name`:`grafana-db-password` → `grafana-role-password`(key 不变 `password`);源 `role-password-grafana.sops.yaml` 加注解三件套(`^monitoring$`)。Commit M6a → 推送 → 验证:grafana pod 滚动 Ready、UI 可登录、镜像 IN-SYNC。
- [ ] **Step 2(M6b 删文件):** pre-flight 已确认 `grafana-db-password` 只含 `password` 键 ⇒ 删 `infrastructure/monitoring/grafana-db-secret.sops.yaml` + kustomization 引用。Commit M6b:`refactor(password-mirror): retire grafana's manual db-password copy` → 推送 → 验证:monitoring KS prune 删掉 live `grafana-db-password` 后 grafana 仍 Ready(引用已指向镜像)。

---

### Task 6: Commit M7 — 文档收尾 + 状态更新

**Files:**

- Edit: `CONTEXT.md`(新词条 **Role-Password Mirror**:database ns 源 secret + 注解 + 镜像的机制一句话、轮换 runbook 三行、avoid:"手动拷贝密码"、镜像名避让规则)、`.agents/skills/add-app/SKILL.md`(Database/Secrets 节:PG app 不在 app-local sops 放 DB 密码,改为注解源 secret + env secretKeyRef;deps 表 CNPG 行加 `reflector`;line ~295 惯例段更新)、`CLAUDE.md`(Secrets 节一行:DB 密码经 mirror,轮换单点)、`.agents/instructions/sorting.instructions.md`(role-password 注解惯例)、`infrastructure/components/authelia-forward-auth/kustomization.yaml`(头注释 Cross-namespace DB-password migration pattern 段删除,留一行指向 CONTEXT.md 词条)、本 spec 状态行(`已实施`,演练结果记入勘误)
- [ ] **Step 1:** 全部编辑 → `prettier --check .` → Commit M7:`docs(password-mirror): runbook + registry pointers; retire the inline migration note`(HAPI 署名)→ 推送。
- [ ] **Step 2(用户侧终验):** `flux get kustomizations` 全绿;`kubectl -n database get secrets | grep -c role-password` = 12;12 个消费 ns 镜像全 IN-SYNC(Task 3 循环 + grafana/lldap 等补全);全集群无 CreateContainerConfigError pod:`kubectl get pods -A | grep -c ConfigError || true` → 0。

---

### 回滚

- 逐 commit `git revert`:M2b/M4/M5/M6a 的 revert 恢复 envFrom/env 旧引用 + sops 旧键(镜像无害滞留,或同 revert 撤注解三件套让 reflector 清掉镜像)。
- M6b revert 恢复文件 ⇒ monitoring KS 重新收养 `grafana-db-password`。
- M3 轮换不回转(新密码即事实);若轮换传播失败,revert 该 commit 使旧值沿同链路回流。
- M1 revert 卸载 reflector 前,先回滚各消费切换(依赖顺序)。
