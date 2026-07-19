# 自托管 Renovate（GitHub Actions）

**日期:** 2026-07-18 **状态:** Approved **范围:** `.github/workflows/renovate.yml`（新增）、`renovate.json5`（新增）、GitHub 仓库 Secret `RENOVATE_TOKEN`（仓库 UI 设置，不入库）

## 问题

当前 home-ops 的依赖版本大量未固定（审计于 2026-07-18）：

- **16/23 个 app 用 `tag: latest`**（bjw-s app-template 的 `image.tag`）：bark、byparr、emby、gitea、glance、iyuu、lanraragi、mdcng、moviepilot、openlist（2 个镜像）、outline、peerbanhelper、speedtest、syncthing、vaultwarden、whoami。
- **1 个 chart 版本浮动**：`infrastructure/metrics-server` 的 `version: "3.x"`。
- **1 个原生 YAML `:latest`**：`apps/iyuu/qbt-config-copy-job.yaml` 的 `library/busybox:latest`。
- 全仓无任何 `@sha256` digest 固定；terraform 的 `required_version = ">= 1.15.0"` 也是浮动。

这些浮动版本意味着每次部署拉到的镜像/chart 可能不一致，且无法被自动跟踪升级。

## 目标

部署一个自托管 Renovate，每周扫描 home-ops，把 `:latest`/浮动版本固定成**具体版本 tag**（不加 digest），并以**每周一个分组的 PR**形式提交升级，人工 review 后合并，Flux 自然拉取新清单。零集群资源。

## 架构决策（已与用户对齐）

| 维度        | 选择                                                                 |
| ----------- | -------------------------------------------------------------------- |
| 运行位置    | GitHub Actions（`renovatebot/github-action`），非集群内              |
| 扫描范围    | 仅 home-ops（`2017fighting/home-ops`），配置在本仓库内               |
| 认证        | PAT 存为仓库 Actions Secret `RENOVATE_TOKEN`                         |
| 固定策略    | `pinDigests: false` → 把 `:latest` 换成最新稳定版本 tag，不加 digest |
| PR 策略     | 每周一次；minor/patch/pin 合并成一个 PR；major 单独；不自动合并      |
| harbor 处理 | 排除 `harbor.example.com` 镜像（见下）                                |

## harbor.example.com 的处理（关键）

仓库存在一个 Kyverno `ClusterPolicy`（`infrastructure/kyverno-policies/registry-proxy-cache.yaml`）作为 **mutating admission webhook**，在 Pod 创建时把原始 registry 透明改写到 Harbor 代理：

| 原始 registry                  | → Harbor 代理                      |
| ------------------------------ | ---------------------------------- |
| `docker.io/` 或裸名            | `harbor.example.com:8443/dockerio/` |
| `ghcr.io/`（headlamp ns 除外） | `harbor.example.com:8443/ghcr/`     |
| `registry.k8s.io/`             | `harbor.example.com:8443/k8s/`      |
| `quay.io/`                     | `harbor.example.com:8443/quay/`     |
| `nvcr.io/`                     | `harbor.example.com:8443/nvcrio/`   |

preconditions 排除已带 `harbor.example.com:8443` 的镜像。**因此约定是 manifest 写原始 upstream 名**（如 `authelia/authelia`、`ghcr.io/truenas/...`、`registry.k8s.io/sig-storage/...`），webhook 运行时改写。这意味着：

- 上述 16 个 `latest` app 全部用原始 upstream 名 → Renovate 在 GHA runner 上**原生查询** docker.io/ghcr.io，**无需任何特殊配置**，webhook 照常工作。
- 仅少数 manifest 把 harbor 名硬编码进去了：`gotk-components.yaml` 的 4 个 flux 控制器、`infrastructure/snapshot-controller` 的 `snapshot-controller`、`cilium-cli`。对这些**排除**（`matchPackagePrefixes: ["harbor.example.com"]` → `enabled: false`），原因：
  1. flux 控制器属 `flux install` 生成的 bootstrap 清单，Renovate 改其 tag 会与 bootstrap 冲突；
  2. `harbor.example.com` 是 LAN 内网地址，GHA runner 不可达，即便配 `registryAliases`（已验证 Renovate 支持带路径前缀的别名）也无法查询；
  3. 这些是已固定、低频更新的基础设施镜像，非本次 `:latest` 问题的目标。

> 备忘：若将来想让 snapshot-controller 之类被管，加 `registryAliases`（如 `"harbor.example.com:8443/k8s": "registry.k8s.io"`）即可，Renovate 会查 upstream、回写时保留 harbor 前缀。

## 方案

### 文件 1：`.github/workflows/renovate.yml`（新增）

当前仓库无任何 `.github/workflows/`，此为首个工作流。

```yaml
# 自托管 Renovate：每周扫描本仓库并开依赖升级 PR。
# 配置见 renovate.json5；PAT 存于仓库 Actions Secret RENOVATE_TOKEN。
# 节奏由本 cron 控制（renovate.json5 不设 schedule，避免双时钟对齐问题）。
name: Renovate
on:
  schedule:
    # 每周一 02:17 UTC（~10:17 Asia/Shanghai），避开整点分钟分散负载
    - cron: "17 2 * * 1"
  workflow_dispatch: {} # Actions 页面手动"立即运行"

concurrency:
  group: renovate
  cancel-in-progress: false

jobs:
  renovate:
    runs-on: ubuntu-latest
    steps:
      - name: Renovate
        uses: renovatebot/github-action@v46.1.19 # 完整版本 pin（此 action 无 v46 移动 tag）
        with:
          configurationFile: renovate.json5
          token: ${{ secrets.RENOVATE_TOKEN }}
        env:
          LOG_LEVEL: info
```

> `@v46.1.19`：**完整版本 pin**。renovatebot/github-action 只发布 `vX.Y.Z` 完整版本 tag，**没有 `v46` 之类的移动 major tag**——用 `@v46` 会报 "unable to find version v46"。Renovate 的 `github-actions` 管理器会自动开 PR 把它升到更新的 `v46.1.x` / `v47.x.x`。需要 PAT 有 `workflows:write` scope（见下）。

### 文件 2：`renovate.json5`（新增，仓库根）

用 JSON5 以便加注释（与仓库重视注释的风格一致）：

```json5
{
  $schema: "https://docs.renovatebot.com/renovate-schema.json",

  // config:recommended: 合理默认（pinDigests:false、不自动合并、管理器自动识别
  // 含 helm-values / kubernetes / helm-release(Flux) / terraform / github-actions）。
  // :dependencyDashboard: 开一个 Issue 跟踪所有待处理升级。
  extends: ["config:recommended", ":dependencyDashboard"],

  timezone: "Asia/Shanghai",

  // 把 :latest 换成最新稳定版本 tag，绝不加 @sha256。
  // （config:recommended 默认即 false，此处显式声明以求清晰。）
  pinDigests: false,

  // 不设 schedule：节奏完全由 workflow cron 控制，手动 dispatch 也能立即开 PR。
  // 避免出现 "workflow 跑了但不在 schedule 窗口内导致不开 PR" 的双时钟对齐陷阱。

  packageRules: [
    {
      // harbor.example.com 是 LAN pull-through 缓存。本仓库的 app 用原始 upstream
      // 名，Kyverno webhook 在 admission 时改写到 harbor——Renovate 对它们根本不
      // 见 harbor。少数硬编码 harbor 名的是 Flux bootstrap（gotk-components.yaml，
      // 归 `flux install` 管）+ 已固定基础设施镜像，且 GHA runner 不可达 LAN harbor，
      // 故排除。
      description: "排除 harbor 代理缓存 / Flux bootstrap 镜像",
      // matchPackageNames 的 pattern 语法（{/,}** = 后跟 / 或结尾），等价于已废弃的
      // matchPackagePrefixes: ["harbor.example.com"]，但用非废弃写法。
      matchPackageNames: ["harbor.example.com{/,}**"],
      enabled: false
    },
    {
      // minor/patch/pin 合并成一个周 PR；major 仍各自单独（破坏性变更需逐一看）。
      description: "minor/patch 合并为一个周 PR",
      matchUpdateTypes: ["minor", "patch", "pin"],
      groupName: "all minor/patch"
    }
  ]
}
```

### 管理器（自动识别，无需配置）

| Manager | 管什么 | 覆盖的审计项 |
| --- | --- | --- |
| `helm-values` | bjw-s app-template 的 `image.repository`+`tag` | 16 个 `latest` app + 已固定 app |
| `helm-release`(Flux) | 35 个 HelmRelease 的 `chart.spec.version` | metrics-server `3.x`、app-template `4.2.0` 等 |
| `kubernetes` | 原生清单 `image:` | iyuu `busybox:latest` |
| `terraform` | `terraform/` 的 provider/module | `required_version`、`.terraform.lock.hcl` |
| `github-actions` | workflow 内 `uses:` | renovate 自己的 action（自我升级） |

### PAT（`RENOVATE_TOKEN`，用户在 GitHub 仓库 UI 手动设置）

Fine-grained 或 classic PAT，scope：`contents:write`、`pull-requests:write`、`workflows:write`（Renovate 升级自己 action 要改 workflow 文件）、`metadata:read`。存为仓库 Actions Secret `RENOVATE_TOKEN`。不入库。

## 落地流程

1. PR #1：新增 `renovate.json5` + `.github/workflows/renovate.yml`（本 spec 产出的两个文件）。
2. 用户在 GitHub 仓库设置 `RENOVATE_TOKEN` Secret。
3. 合并 PR #1 → workflow 首次触发（或手动 dispatch）→ Renovate 自动开 **"Configure Renovate" onboarding PR**（含依赖仪表盘 Issue）。
4. 合并 onboarding PR → Renovate 正式工作：先开一个 **"Pin dependencies"** 分组 PR（把 16 个 `:latest` + metrics-server `3.x` 等全部固定成具体版本 tag），之后每周一个 minor/patch 分组 PR + 任意 major 单独 PR。

## 验证

1. `.github/workflows/renovate.yml` 与 `renovate.json5` 存在，且 `yq`/`jq` 能解析（JSON5 用 `node -e` 或 Renovate 自身校验）。
2. 仓库 Settings → Secrets and variables → Actions 含 `RENOVATE_TOKEN`。
3. 手动触发 workflow（Actions → Renovate → Run workflow）成功完成，日志无致命错误。
4. GitHub 出现 "Configure Renovate" onboarding PR。
5. 合并 onboarding 后，出现 "Pin dependencies" 分组 PR，diff 中 16 个 `image.tag: latest` 被替换为具体版本号、metrics-server `version: "3.x"` 被替换为具体 chart 版本；`harbor.example.com` 镜像**未被改动**。

## 非目标 / 已知风险

- **PAT 为长期密钥**：存在仓库 Secret 中，需定期轮换。更安全方案是 GitHub App（installation token 自动轮换），作为未来增强，本次不采用。
- **不管理 harbor.example.com 镜像**：flux 控制器、snapshot-controller、cilium-cli 被排除，需手动升级（flux 走 `flux install` 重生成）。
- **无 CI 门禁**：仓库当前无任何 CI workflow，故不设自动合并；所有 PR 人工 review，合并即生效（Flux 拉取）。
- **首跑前无升级**：在 onboarding PR 合并前，Renovate 不创建实际升级 PR。
- 不改动现有任何 app/infrastructure 清单，不动 Kyverno webhook，不动 SOPS/harbor 配置。
