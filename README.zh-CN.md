[English](README.md) | **简体中文**

# home-ops

[![MIT Licensed](https://img.shields.io/badge/license-MIT-brightgreen.svg?style=flat-square)](LICENSE)
![Validate](https://github.com/2017fighting/home-ops/workflows/Validate/badge.svg)
[![Renovate enabled](https://img.shields.io/badge/Renovate-enabled-brightgreen?style=flat-square&logo=renovate)](https://www.mend.io/renovate/)

三节点（Node）[Talos](https://www.talos.dev) Linux [Kubernetes](https://kubernetes.io/) 集群的 Flux GitOps 仓库。集群以虚拟机形式运行在单台 Proxmox VE 主机上：Cilium 担任 CNI，Envoy Gateway 在 Cloudflare Tunnel 后承接边缘流量，TrueNAS 提供 NFS 与 iSCSI 持久化存储。仓库中不包含任何应用源码——整个集群由 [Flux](https://github.com/fluxcd/flux2)（经 Flux Operator）从 `main` 分支持续调谐，密钥由 SOPS 加密，虚拟机与边缘资源由 Terraform 编排，每次合并到 `main` 即为一次线上变更。欢迎作为参考阅读或直接 fork：集群清单层面唯一必须替换的值，是一个加密字段（`cluster_domain`）。

## 集群基础设施

以下各项均为 `infrastructure/` 下的独立 build root，由 Infra Pivot（[`clusters/home/infra-pivot.yaml`](clusters/home/infra-pivot.yaml)）统一编排。

- **网络** — [Cilium](https://github.com/cilium/cilium) 担任 CNI 并替代 kube-proxy；[Envoy Gateway](https://github.com/envoyproxy/gateway) 基于 Gateway API 路由 HTTP 流量（全局共用一个 Gateway：`edge`）；`cloudflared` 通过 Cloudflare Tunnel 引入公网流量；Cluster DNS 根据 HTTPRoute 自动生成局域网解析记录，`kube-dns` 同样由本仓库接管。
- **安全与密钥** — 密钥通过 SOPS 加密到唯一的后量子 age 公钥（[ADR-0054](docs/adr/0054-post-quantum-sops-recipient.md)），由 Flux 在部署时解密；`cert-manager` 通过 DNS-01 签发边缘证书；[VoidAuth](https://github.com/voidauth/voidauth) 担任 User Directory（用户目录）兼 OIDC Provider，其 ProxyAuth 为 `gated` 应用提供 Ext Auth 鉴权拦截（[ADR-0091](docs/adr/0091-voidauth-holds-the-directory-and-answers-the-gate.md)）。
- **存储与数据保护** — vendored 的 `truenas-csi` 驱动按应用分配 Per-app dataset（NFS）与 Block-backed volume（iSCSI），每个 StorageClass 同时对应一个带独立保留窗口的 Snapshot class（[ADR-0055](docs/adr/0055-pvc-snapshots-are-a-storageclass-tier.md)、[ADR-0057](docs/adr/0057-iscsi-tiers-and-the-reaper-that-bounds-recovery-points.md)）；CloudNativePG 运行 Postgres，并以 VolumeSnapshot 作为恢复点（由 `cnpg-reaper` 控制保留数量）；[spegel](https://github.com/spegel-org/spegel) 在集群节点间提供容器镜像缓存分发。
- **可观测性** — Vector 与 VictoriaMetrics 负责日志和指标采集，容量告警与集群容量规划共用同一套 recording rule。
- **自动化** — [Renovate](https://docs.renovatebot.com) 自动提交依赖更新 PR，经 [GitHub Actions](https://github.com/features/actions) 的 Validate 校验通过后，由 GitHub 自动合并符合条件的规则组（[ADR-0093](docs/adr/0093-this-repository-is-the-only-source-of-truth.md)）；`flux-webhook` Receiver 在每次 push 时即时触发同步；并辅以 reloader、reflector、k8tz、descheduler 与 NVIDIA GPU Operator。

## 硬件

- **虚拟化主机** — 单台 Proxmox VE 9.2 主机：Intel CC150（8 核 / 16 线程，3.5 GHz）、62.6 GiB 内存、一块 512 GB 致态 TiPlus7100 NVMe 承载全部虚拟机镜像、2 × Intel I210 千兆网卡及 1 × Mellanox ConnectX-3 万兆网卡。LSI SAS2308 HBA 直通给 NAS 虚拟机，NVIDIA Tesla P4 直通给 `cp-1`（[`docs/gpu.md`](docs/gpu.md)）。
- **NAS** — TrueNAS SCALE 虚拟机：存储池 `nova` 由 6 × 16 TB WDC 硬盘组成 RAIDZ1（87.3 TiB），`backup` 池为单块 4 TB 硬盘；同时作为 Proxmox 虚拟机备份的 NFS 目标（[`docs/hypervisor.md`](docs/hypervisor.md)）。
- **路由器** — Celeron J4125 软路由，6 × 2.5GbE（igc）、4 GiB 内存，运行 ImmortalWrt 25.12，负责 PPPoE 拨号与 Tailscale 接入。
- **交换机** — 兮克 SKS7300-8GPY4XGS：8 × 2.5GbE 电口 + 4 × 10GbE SFP+ 光口。
- **供电** — APC Back-UPS BK650M2，USB 直通给 NAS 虚拟机，由其通过 NUT 监控电源状态。

虚拟机分配一览（来自 `qm list`，物理内存 62.6 GiB 中已提交 56 GiB；Home Assistant 与开发桌面直接在主机上配置，不纳入 git）：

| VM | 名称 | 角色 | 内存 | 磁盘 |
| --- | --- | --- | --- | --- |
| 110–112 | cp-0、cp-1、cp-2 | Talos 控制面 Node，各 4 vCPU——在 `terraform/` 中声明 | 各 14 GiB | 各 80 GiB |
| 100 | truenas | TrueNAS SCALE，4 vCPU——承载全部持久化存储 | 8 GiB | 32 GiB |
| 102 | haos | Home Assistant | 2 GiB | 32 GiB |
| 103 | dev-arch | 开发桌面 | 4 GiB | 64 GiB |

这些配额背后的 Committed-memory ledger（已提交内存账本）及 Guest Freeze 排查与恢复手册，见 [`docs/hypervisor.md`](docs/hypervisor.md) 与 [`CONTEXT.md`](CONTEXT.md)。

## 网络

公网暴露采用严格白名单：只有 App Registry 或 Infra Pivot 中标记了 `public: true` 的条目才会生成公网 DNS 记录（[ADR-0051](docs/adr/0051-public-edge-is-an-allowlist.md)），其余域名仅在 tailnet 内可解析。`gated` 类型的域名需经过 Ext Auth（VoidAuth ProxyAuth）鉴权，而 `sso`、`native` 与 `machine` 路由直接放行。可选的 `preferred` 标记支持让公网域名经由社区优选边缘列表解析（[ADR-0052](docs/adr/0052-one-name-resolves-through-a-community-edge.md)）；无法接入 tailnet 的 `native` 客户端，则可通过 Cloudflare 边缘校验 TLS 客户端证书进行访问控制（[ADR-0063](docs/adr/0063-a-client-certificate-is-the-third-door.md)）。

```mermaid
flowchart LR
    INTERNET["互联网"] -->|"public: true 域名"| CF["Cloudflare：WAF + DNS"]
    INTERNET -.->|"preferred 域名"| CE["社区优选边缘"]
    CF --> TUN["cloudflared Tunnel Connector"]
    CE -.-> TUN
    TUN --> EDGE["Envoy Gateway：edge"]
    LAN["局域网客户端"] --> EDGE
    TS["tailnet"] --> EDGE
    EDGE -->|"gated"| XA["Ext Auth：VoidAuth ProxyAuth"]
    XA --> VA["VoidAuth"]
    XA --> APP1["应用"]
    EDGE -->|"sso · native · machine"| APP2["应用"]
```

排查公网域名解析异常或边缘无响应的逐 PoP 探测方法，见 [`docs/edge-debugging.md`](docs/edge-debugging.md)。

### 拓扑

<details>
<summary>拓扑图：Proxmox 主机与虚拟机、路由器、交换机、UPS 及边缘流量</summary>

<img src="docs/img/topology.svg" alt="拓扑图。互联网经 PPPoE 接入 ImmortalWrt 路由器，公网流量经 Cloudflare Tunnel 进入 Talos 集群内的 cloudflared，汇入同时服务局域网与 tailnet 客户端的 Envoy Gateway edge。2.5G/10G 交换机连接路由器、局域网设备与单台 Proxmox VE 主机；主机运行三个 Talos 节点（cp-1 直通 Tesla P4）、直通 SAS2308 HBA 并挂载双存储池的 TrueNAS 虚拟机、Home Assistant 及开发桌面。APC UPS 为主机、路由器与交换机供电，并通过 USB 向 NAS 虚拟机上报状态；VoidAuth 为 gated 域名提供 Ext Auth 鉴权。" />

使用 [homelab-diagram](https://github.com/Goblinmine/homelab-diagram) 基于 [`docs/img/topology.homelab.json`](docs/img/topology.homelab.json) 绘制——在编辑器中打开该文件即可调整。此图仅展示物理与网络拓扑：不包含具体 IP 地址、公网边缘逐 PoP 细节（见 [`docs/edge-debugging.md`](docs/edge-debugging.md)）及存储架构（见[存储](#存储)一节）。

</details>

## GitOps 流程

Flux 每五分钟轮询一次 `main` 分支，同时由 `flux-webhook` Receiver 在每次 push 时立即触发同步。根同步应用 `clusters/home`，其中包含 `FluxInstance` 与三个 ResourceSet：Infra Pivot、App Registry 和 Hardlink Substrate。每一条登记记录都会渲染出一个 Namespace 与一个 Kustomization，并将 `deps` 转为 `dependsOn`，确保 Postgres 等前置依赖就绪后再部署上层应用。新增应用只需在 [`clusters/home/app-registry.yaml`](clusters/home/app-registry.yaml) 中添加一行，其余资源均由共享模板自动生成。

```mermaid
flowchart TD
    RN["Renovate"] -->|"创建 PR"| PR["Validate workflow"]
    PR -->|"通过：GitHub 自动合并"| MAIN["main"]
    MAIN -->|"push 或 Receiver webhook"| GR["GitRepository flux-system"]
    GR --> ROOT["Kustomization flux-system（clusters/home）"]
    ROOT --> FI["FluxInstance flux"]
    FI -.->|"经补丁定制的 Flux 发行版"| ROOT
    ROOT --> RS["ResourceSet：infra-pivot · App Registry · hardlink-substrate"]
    RS -->|"一行 = Namespace + Kustomization"| KS["每行一个 Kustomization，deps 即 dependsOn"]
    KS --> APP["该行的 build root：HelmRelease、HTTPRoute、…"]
    APP --> HR["helm-controller 部署 chart"]
```

## 存储

集群内所有 PersistentVolume 均由 NAS 通过 `truenas-csi` 提供。NFS 承载 Per-app dataset 与媒体应用共同挂载的 Hardlink Substrate，保证跨应用硬链接生效；iSCSI 承载单写者 zvol（Block-backed volume），包括共享 `pg` Postgres 集群的数据卷（备份基于 VolumeSnapshot）。每个 StorageClass 都编码了保留周期（`snap90d`、`snap30d` 等），自动对应 TrueNAS 上的周期性 ZFS 快照任务；可重建的缓存与临时状态则留在节点本地磁盘，不走网络存储（[`docs/storage-snapshots.md`](docs/storage-snapshots.md)）。

```mermaid
flowchart LR
    HBA["LSI SAS2308 HBA（PCIe 直通）"] --> POOL["TrueNAS VM：池 nova"]
    POOL --> DS["ZFS dataset"]
    POOL --> ZV["zvol"]
    DS -->|"NFS"| NFS["Per-app dataset · Hardlink Substrate"]
    ZV -->|"iSCSI"| ISC["Block-backed volume · pg"]
    NFS --> SNAP["周期性 ZFS 快照（Snapshot class）"]
    ISC --> SNAP
    NFS --> CSI["truenas-csi"]
    ISC --> CSI
    CSI --> PVC["PersistentVolumeClaim"]
    LOCAL["各节点本地磁盘"] --> CACHE["节点本地缓存"]
```

## 仓库结构

| 路径 | 说明 |
| --- | --- |
| `clusters/home/` | Flux 根目录：`flux-system/`（`FluxInstance`）、`app-registry.yaml`、`infra-pivot.yaml` 与 `hardlink-substrate.yaml` |
| `infrastructure/<component>/` | 集群基础设施，每个组件一个 build root |
| `apps/<app>/` | 自托管应用，一应用一目录：HelmRelease（多数基于 `app-template`）、HTTPRoute、ConfigMap、SOPS 密钥 |
| `terraform/` | Proxmox VE 与 Talos 编排；`terraform/cloudflare/` 为独立 root，拥有各自的 state |
| `CONTEXT.md`、`docs/` | 领域术语表、架构决策记录（ADR）与运维手册 |
| `scripts/` | 离线校验、一致性 lint 及集群侧审计脚本 |

需要共享媒体数据集的应用直接登记在 [`clusters/home/hardlink-substrate.yaml`](clusters/home/hardlink-substrate.yaml)，无需单独声明 PV 与 PVC。

## 云端依赖

| 服务 | 用途 |
| --- | --- |
| [Cloudflare](https://www.cloudflare.com/) | 域名 DNS、WAF、公网流量 Tunnel、边缘客户端证书、`router-ssh` 的 Access 访问控制，以及存放两份 Terraform state 的 R2 存储桶 |
| [GitHub](https://github.com/) | 仓库托管、Validate CI 流水线、符合条件的 Renovate PR 自动合并，以及各节点拉取镜像所用的 `ghcr.io` |
| [Tailscale](https://tailscale.com/) | 承载全部非公网服务的 tailnet |

## 环境要求

- [mise](https://mise.jdx.dev) — 锁定并安装完整工具链（`kustomize`、`kubeconform`、`flux`、`flux-operator`、`talosctl`、`terraform`、`sops`、`uv`、`kubectl`、`kubectl-cnpg` 及各 linter）。
- `git`。
- 如需操作实时集群：本地需准备 `kubeconfig` 与 `talosconfig`。

## 安装

```bash
git clone https://github.com/2017fighting/home-ops.git
cd home-ops
mise trust
mise install
```

`mise install` 会安装锁定版本的工具链、同步 `uv` Python 环境并配置 `lefthook` git hook：提交时自动格式化与 lint，推送时运行与 CI 一致的完整校验。

## 快速开始

```bash
mise run render apps/jellyfin
```

按 Flux 实际部署时的行为渲染单个 build root。应用目录均为不含 `kustomization.yaml` 的 plain root（Flux 自动发现目录下所有 `*.yaml`），因此直接运行 `kustomize build apps/<app>` 会失败。本地没有 age 私钥时，渲染器会自动将 `${cluster_domain}` 替换为 `example.com` 并在 stderr 给出提示。

## 测试

```bash
bash scripts/validate.sh
```

渲染全部 build root 与 ResourceSet，使用 `kubeconform` 做 schema 校验，并运行一致性 lint（`scripts/lint.py`）与离线契约测试套件。pre-push hook 与 Validate CI 工作流执行的是同一份脚本，本地通过即等价于 CI 通过（[`docs/agents/pr-checks.md`](docs/agents/pr-checks.md)）。

## Fork 指南

1. 将 [`.sops.yaml`](.sops.yaml) 中的 age 公钥替换为你的密钥，再执行 `sops updatekeys -y`（fork 默认沿用本仓库的公钥，无法解密已有加密文件）。
2. 在 `clusters/home/flux-system/cluster-settings.sops.yaml` 中将 `cluster_domain` 替换为你的域名（[ADR-0082](docs/adr/0082-the-cluster-domain-is-one-encrypted-value.md)）。
3. 使用自己的凭据重建三份 Terraform 加密文件：`terraform/r2-credentials.sops.yaml`、`terraform/registry-credentials.sops.yaml` 与 `terraform/cloudflare/secrets.sops.yaml`。
4. 在 shell 中提供 Proxmox API token，并通过 `mise run tf-apply` 执行 Terraform 变更（用法见 [`terraform/README.md`](terraform/README.md) 与 [`terraform/cloudflare/README.md`](terraform/cloudflare/README.md)）。

## 项目历史

本仓库于 2026-12-19 公开。提交历史源自原私有仓库，经 `git filter-repo` 清洗，从所有历史提交中移除了集群域名及一份早期规划文档中曾引用的少量凭据。该日期之前的 commit hash 仅在已归档的 `2017fighting/home-ops-archive` 中可查，之前的 `#PR` 编号亦指向该归档仓库——详见 [`CONTEXT.md`](CONTEXT.md) 中的 **Lineage** 词条与 [ADR-0093](docs/adr/0093-this-repository-is-the-only-source-of-truth.md)。

## 文档

以下文档（ADR 与 runbook）均为英文版：

- [`CONTEXT.md`](CONTEXT.md) 与 [`docs/adr/`](docs/adr/) — 领域术语表（Node、Guest Freeze、Gate Class、Egress Identity、Hardlink Substrate、Lineage）及架构决策记录（已被取代的决策保留作历史）。
- [`docs/hypervisor.md`](docs/hypervisor.md) 与 [`docs/gpu.md`](docs/gpu.md) — 主机已提交内存账本、Guest Freeze 恢复手册与 Tesla P4 直通记录。
- [`docs/storage-snapshots.md`](docs/storage-snapshots.md) 与 [`docs/talos-upgrades.md`](docs/talos-upgrades.md) — PVC 迁移与恢复流程，以及 Talos/Kubernetes 升级顺序。
- [`docs/edge-debugging.md`](docs/edge-debugging.md) — 公网边缘逐 PoP 探测排查。
- [`docs/agents/commands.md`](docs/agents/commands.md) — 集群运维命令：Flux 健康检查、集群审计、升级前镜像验证与两个 Terraform root。
- [`terraform/README.md`](terraform/README.md) 与 [`terraform/cloudflare/README.md`](terraform/cloudflare/README.md) — 远程 state、apply 闸门与 Cloudflare 边缘开关。

## 参与贡献

设计与缺陷均通过 GitHub Issues 跟踪——见 [`docs/agents/issue-tracker.md`](docs/agents/issue-tracker.md) 与 [`docs/agents/triage-labels.md`](docs/agents/triage-labels.md)。架构决策记录在 `docs/adr/`，领域术语沉淀在 [`CONTEXT.md`](CONTEXT.md)。PR 校验项与合并门槛见 [`docs/agents/pr-checks.md`](docs/agents/pr-checks.md)。

## 致谢

感谢 [Home Operations](https://discord.gg/home-operations) Discord 社区：本仓库的 git hook 结构借鉴自 `home-operations/.github`，Renovate 配置模式借鉴自 `home-operations/renovate-presets`。如需参考其他 homelab 的应用部署方式，可以查看 [kubesearch.dev](https://kubesearch.dev)。

## 许可证

MIT — 见 [LICENSE](LICENSE)。
