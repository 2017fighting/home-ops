[English](README.md) | **简体中文**

# home-ops

[![MIT licensed](https://img.shields.io/badge/license-MIT-brightgreen.svg?style=flat-square)](LICENSE)
![Validate](https://github.com/2017fighting/home-ops/workflows/Validate/badge.svg)
[![Renovate enabled](https://img.shields.io/badge/Renovate-enabled-brightgreen?style=flat-square&logo=renovate)](https://www.mend.io/renovate/)

一个三节点（Node）Talos Linux 集群的 Flux GitOps 仓库，集群以 VM 形式跑在一台 Proxmox VE 主机上：Cilium 做 CNI，Envoy Gateway 守在 Cloudflare Tunnel 后面的边缘，每个自托管应用都是一个 HelmRelease，并在同一个文件里登记。这里没有应用代码——这个仓库就是集群本身：由 Flux 对账，密钥用 SOPS 加密，VM 由 Terraform 创建。欢迎当作参考来读，也可以 fork：fork 唯一必须改的，是一个加密的键。

## 概览

这是整个 homelab 的 mono 仓库：从底到顶都是 Infrastructure as Code 与 GitOps，用的是 [Talos](https://www.talos.dev)、[Kubernetes](https://kubernetes.io/)、经 Flux Operator 管理的 [Flux](https://github.com/fluxcd/flux2)、[Renovate](https://docs.renovatebot.com) 和 [GitHub Actions](https://github.com/features/actions)。三个 Talos Node 与一个提供全部持久化存储（NFS 与 iSCSI）的 TrueNAS VM 共用一台虚拟化主机；另有两个客户机（Home Assistant 和一台开发桌面）在主机上手工配置、不在 git 里。合并到 `main` 就是一次切换——由 Flux 应用，除它之外没有任何东西会写集群。

## 集群基础设施

以下每一项都是 `infrastructure/` 下的一个 build root，由 infra pivot（`clusters/home/infra-pivot.yaml`）应用。

- **网络** — [Cilium](https://github.com/cilium/cilium) 是 CNI，并取代了 kube-proxy；[Envoy Gateway](https://github.com/envoyproxy/gateway) 通过 Gateway API 路由 HTTP（只有一个 Gateway：`edge`）；`cloudflared` 经 Cloudflare Tunnel 把公网流量送进来；Cluster DNS 从 HTTPRoute 推导出局域网记录，kube-dns 也由本仓库管理。
- **安全与密钥** — 密钥用 SOPS 加密到唯一的后量子 age 接收者（[ADR-0054](docs/adr/0054-post-quantum-sops-recipient.md)），由 Flux 在应用时解密；cert-manager 通过 DNS-01 签发边缘证书；[VoidAuth](https://github.com/voidauth/voidauth) 是 User Directory（用户目录）兼 OIDC Provider，它的 ProxyAuth 是 `gated` 应用前面的 Ext Auth 门（[ADR-0091](docs/adr/0091-voidauth-holds-the-directory-and-answers-the-gate.md)）。
- **存储与数据保护** — vendored 的 `truenas-csi` 驱动按应用创建 Per-app dataset（NFS）和 Block-backed volume（iSCSI），每个 StorageClass 都是一个带自己保留窗口的 Snapshot class（[ADR-0055](docs/adr/0055-pvc-snapshots-are-a-storageclass-tier.md)、[ADR-0057](docs/adr/0057-iscsi-tiers-and-the-reaper-that-bounds-recovery-points.md)）；CloudNativePG 跑 Postgres，恢复点是 VolumeSnapshot，由 cnpg-reaper 控制数量；[spegel](https://github.com/spegel-org/spegel) 在集群内镜像镜像。
- **可观测性** — Vector 与 VictoriaMetrics 收集日志和指标；容量告警与集群容量规划读的是同一组 recording rule。
- **自动化** — Renovate 开 PR，Validate 变绿后由 GitHub 自动合并（[ADR-0093](docs/adr/0093-this-repository-is-the-only-source-of-truth.md)）；`flux-webhook` Receiver 让每次 push 立即对账；再加 reloader、reflector、k8tz、descheduler 和 NVIDIA GPU operator。

## 硬件

- **虚拟化主机** — 一台 Proxmox VE 9.2：Intel CC150（8 核 / 16 线程，3.5 GHz）、62.6 GiB 内存、一块 512 GB 致态 TiPlus7100 NVMe 承载全部 VM 镜像、2 × Intel I210 千兆网卡和 1 × Mellanox ConnectX-3 万兆网卡。一块 LSI SAS2308 HBA 直通给 NAS VM，一块 NVIDIA Tesla P4 直通给 cp-1（[docs/gpu.md](docs/gpu.md)）。
- **NAS** — 一个 TrueNAS SCALE VM：池 `nova` 为 6 × 16 TB WDC 组 raidz1（87.3 TiB），池 `backup` 为一块 4 TB 盘。它同时是 Proxmox 备份 VM 的 NFS 目标（[docs/hypervisor.md](docs/hypervisor.md)）。
- **路由器** — 一台 Celeron J4125 小主机，6 × 2.5GbE（igc）、4 GiB 内存，跑 ImmortalWrt 25.12：PPPoE 拨号上网，并接入 Tailscale。
- **交换机** — SKS7300-8GPY4XGS（兮克）：8 × 2.5GbE 电口 + 4 × 10GbE SFP+。
- **供电** — 一台 APC Back-UPS BK650M2，USB 直通给 NAS VM，由它通过 NUT 读取状态。

客户机一览（来自 `qm list`）：

| VM | 名称 | 角色 | 内存 | 磁盘 |
| --- | --- | --- | --- | --- |
| 110–112 | cp-0、cp-1、cp-2 | Talos 控制面 Node，各 4 vCPU——在 `terraform/` 里声明 | 14 GiB | 80 GiB |
| 100 | truenas | TrueNAS SCALE，4 vCPU——全部持久化存储 | 8 GiB | 32 GiB |
| 102 | haos | Home Assistant | 2 GiB | 32 GiB |
| 103 | dev-arch | 开发桌面 | 4 GiB | 64 GiB |

这些数字背后的 Committed-memory ledger（已提交内存账本）——主机为什么这样规划、Guest Freeze 是什么样子——在 [docs/hypervisor.md](docs/hypervisor.md) 和 `CONTEXT.md`。

## 网络

公网名字是一份白名单：只有 App Registry 里标了 `public: true` 的行才存在于公网 DNS（[ADR-0051](docs/adr/0051-public-edge-is-an-allowlist.md)）；其余名字只在 tailnet 内可解析。`gated` 名字要经过 Ext Auth（VoidAuth 的 ProxyAuth）；`sso` 和 `native` 应用不用。`preferred` 行经由一份社区优选边缘列表解析（[ADR-0052](docs/adr/0052-one-name-resolves-through-a-community-edge.md)）；无法加入 tailnet 的 `native` 客户端，可以要求它在 Cloudflare 边缘通过 TLS 客户端证书（[ADR-0063](docs/adr/0063-a-client-certificate-is-the-third-door.md)）。

```mermaid
flowchart LR
    INTERNET["互联网"] -->|"public: true 的名字"| CF["Cloudflare：WAF + DNS"]
    INTERNET -.->|"preferred 的名字"| CE["社区优选边缘"]
    CF --> TUN["cloudflared Tunnel Connector"]
    CE -.-> TUN
    TUN --> EDGE["Envoy Gateway：edge"]
    LAN["局域网客户端"] --> EDGE
    TS["tailnet"] --> EDGE
    EDGE -->|"gated"| XA["Ext Auth：VoidAuth ProxyAuth"]
    XA --> VA["VoidAuth"]
    XA --> APP1["应用"]
    EDGE -->|"sso · native"| APP2["应用"]
```

回答「这个名字为什么解析不到 / 为什么没响应」的边缘探测步骤在 [docs/edge-debugging.md](docs/edge-debugging.md)。

### 拓扑

<details>
<summary>拓扑图：一台 Proxmox 主机和它的 VM、路由器、交换机、UPS 与边缘</summary>

<img src="docs/img/topology.svg" alt="拓扑图。Internet 经 PPPoE 到 ImmortalWrt 路由器，经 Cloudflare Tunnel 到 Talos 集群里的 cloudflared，再到同样服务 LAN 和 tailnet 客户端的 Envoy Gateway edge。一台 2.5G/10G 交换机连接路由器、LAN 客户端和唯一的 Proxmox VE 主机；主机上的 VM 是三个 Talos Node（cp-1 带 Tesla P4）、带 SAS2308 HBA 和两个存储池的 TrueNAS VM、Home Assistant 和一台开发桌面。一台 APC UPS 给主机、路由器、交换机供电，并经 USB 向 NAS VM 发信号；VoidAuth 为 gated 名字应答 Ext Auth。" />

用 [homelab-diagram](https://github.com/Goblinmine/homelab-diagram) 从 [`docs/img/topology.homelab.json`](docs/img/topology.homelab.json) 绘制——在编辑器里打开这个文件即可修改。它只画拓扑：不含地址、不含公网边缘的逐 PoP 细节（[docs/edge-debugging.md](docs/edge-debugging.md)）、不含存储布局（见「存储」一节的图）。

</details>

## GitOps 流程

Flux 每五分钟拉一次 `main`，每次 push 也会触发（经 Receiver）。root sync 应用 `clusters/home`，里面是 FluxInstance 和三个 ResourceSet——infra pivot、App Registry 和 hardlink substrate。每一行渲染成一个 Namespace 和一个 Kustomization；行上的 `deps` 渲染成 `dependsOn`，所以数据库会先 Ready，再应用依赖它的应用。加一个应用就是在 `clusters/home/app-registry.yaml` 里加一行，其余都由共享模板渲染。

```mermaid
flowchart TD
    RN["Renovate"] -->|"开 PR"| PR["Validate workflow"]
    PR -->|"变绿：GitHub 自动合并"| MAIN["main"]
    MAIN -->|"push，或 Receiver webhook"| GR["GitRepository flux-system"]
    GR --> ROOT["Kustomization flux-system（clusters/home）"]
    ROOT --> FI["FluxInstance flux"]
    FI -.->|"打过补丁的 Flux 发行版"| ROOT
    ROOT --> RS["ResourceSet：infra-pivot · App Registry · hardlink-substrate"]
    RS -->|"一行 = Namespace + Kustomization"| KS["每行一个 Kustomization，deps 即 dependsOn"]
    KS --> APP["该行的 build root：HelmRelease、HTTPRoute、…"]
    APP --> HR["helm-controller 应用 chart"]
```

## 存储

每一个 PersistentVolume 都经 `truenas-csi` 来自 NAS。NFS 承载 Per-app dataset 和共享的 Hardlink Substrate——媒体应用共同挂载它，跨应用的硬链接才成立；iSCSI 承载 Block-backed volume——单写者的 zvol，包括共享 `pg` 集群的数据，它的备份是 VolumeSnapshot。每个 StorageClass 都带一个保留窗口（`snap90d`、`snap30d`……），在 NAS 上变成一个周期性 ZFS 快照任务；能重建的状态则留在 Node 自己的磁盘上，不过网络（[docs/storage-snapshots.md](docs/storage-snapshots.md)）。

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
    LOCAL["每个 Node 自己的磁盘"] --> CACHE["Node 本地缓存"]
```

## 仓库结构

| 路径 | 内容 |
| --- | --- |
| `clusters/home/` | Flux 根：`flux-system/`（`FluxInstance`）、`app-registry.yaml` 与 `infra-pivot.yaml`（渲染所有 Kustomization 的两个 ResourceSet）、`hardlink-substrate.yaml` |
| `infrastructure/<component>/` | 集群基础设施，每个组件一个 build root |
| `apps/<app>/` | 一个应用一个目录：`app-template` HelmRelease、HTTPRoute、ConfigMap、SOPS 密钥 |
| `terraform/` | PVE + Talos 的创建；`terraform/cloudflare/` 是第二个 root，有自己的 state |
| `CONTEXT.md`、`docs/` | 领域术语表；ADR、runbook |
| `scripts/` | 校验、一致性 lint、集群侧审计 |

共享媒体数据集的应用登记在 `clusters/home/hardlink-substrate.yaml`，而不是各自声明 PV 和 PVC。

## 云端依赖

| 服务 | 用途 |
| --- | --- |
| [Cloudflare](https://www.cloudflare.com/) | 域名的 DNS、WAF、把公网流量送进来的 Tunnel、边缘的客户端证书、一个源站（`router-ssh`）的 Access，以及存放两份 Terraform state 的 R2 桶 |
| [GitHub](https://github.com/) | 本仓库、Validate workflow、Renovate PR 的自动合并，以及每个 Node 拉镜像用的 ghcr.io |
| [Tailscale](https://tailscale.com/) | 所有非公网名字所在的 tailnet |

## 环境要求

- [mise](https://mise.jdx.dev) — 固定并安装整套工具链（`kustomize`、`kubeconform`、`flux`、`flux-operator`、`talosctl`、`terraform`、`sops`、`uv` 和各 linter）。
- `git`。
- 要操作真实集群：一份 kubeconfig 和一份 talosconfig。

## 安装

```bash
git clone https://github.com/2017fighting/home-ops.git
cd home-ops
mise trust
mise install
```

`mise install` 也会装上 lefthook 的 git hook：提交时格式化并 lint，push 时跑与 CI 相同的校验。

## 快速开始

```bash
mise run render apps/jellyfin
```

按 Flux 应用时的样子渲染一个 build root。应用目录是「plain root」，没有 `kustomization.yaml`——Flux 自动识别目录下每个 `*.yaml`——所以 `kustomize build apps/<app>` 行不通。没有 age 私钥时，渲染会把 `${cluster_domain}` 替换成 `example.com`，并在 stderr 上说明。

## 测试

```bash
bash scripts/validate.sh
```

渲染每个 build root，用 kubeconform 做 schema 校验，跑一致性 lint（`scripts/lint.py`）和离线契约测试；pre-push hook 和 Validate workflow 跑的是同一个脚本——本地通过和 CI 变绿是一回事（[docs/agents/pr-checks.md](docs/agents/pr-checks.md)）。

## Fork

在 `clusters/home/flux-system/cluster-settings.sops.yaml` 里设置唯一的那个键 `cluster_domain`；把你自己的 age 接收者写进 `.sops.yaml`，然后运行 `sops updatekeys -y`——fork 继承的是本仓库的接收者，否则什么都解不开（[ADR-0082](docs/adr/0082-the-cluster-domain-is-one-encrypted-value.md)）。两份 Terraform 凭据文件（`terraform/r2-credentials.sops.yaml`、`terraform/registry-credentials.sops.yaml`）对你同样不可读——用你自己的值重建。Proxmox API token 来自 shell，`mise run tf-apply` 是唯一带着凭据到达 Terraform 的路径；Run 一节在 [terraform/README.md](terraform/README.md)。

## 项目历史

本仓库于 2026-12-19 公开。它的历史是私有仓库的历史，经过 `git filter-repo` 过滤，从每一个提交里去掉了集群域名和一份早期规划文档里引用过的少量凭据。该日期之前的每个 commit hash 只能在已归档的 `2017fighting/home-ops-archive` 里找到，之前写下的 `#PR` 编号指向的是那里的 pull request——这条规则 `CONTEXT.md` 记在 **Lineage** 词条下（[ADR-0093](docs/adr/0093-this-repository-is-the-only-source-of-truth.md)）。

## 文档

文档（ADR、runbook）只有英文版。

- [`CONTEXT.md`](CONTEXT.md) — 术语表：Node、Guest Freeze、Gate Class、Egress Identity、Hardlink Substrate、Lineage，以及全仓库通用的其余词汇。
- [`docs/adr/`](docs/adr/) — 架构决策记录；被取代的保留作历史。
- [`docs/hypervisor.md`](docs/hypervisor.md) 与 [`docs/gpu.md`](docs/gpu.md) — 主机的 Committed-memory ledger、Guest Freeze runbook，以及 Tesla P4 直通。
- [`docs/storage-snapshots.md`](docs/storage-snapshots.md) 与 [`docs/talos-upgrades.md`](docs/talos-upgrades.md) — PVC 的迁移与恢复，以及 Talos/Kubernetes 的升级顺序。
- [`docs/edge-debugging.md`](docs/edge-debugging.md) — 公网边缘的逐 PoP 探测。
- [`docs/agents/commands.md`](docs/agents/commands.md) — 操作集群：Flux 健康、集群审计、升级前镜像验证、两个 Terraform root。
- [`terraform/README.md`](terraform/README.md) 与 [`terraform/cloudflare/README.md`](terraform/cloudflare/README.md) — state、apply gate，以及边缘的手动开关。

## 参与贡献

设计和 bug 都是 GitHub issue——见 [`docs/agents/issue-tracker.md`](docs/agents/issue-tracker.md) 和[分诊标签](docs/agents/triage-labels.md)。决策写进 `docs/adr/`，领域术语写进 `CONTEXT.md`。PR 要跑哪些检查、要达到什么合并门槛，在 [`docs/agents/pr-checks.md`](docs/agents/pr-checks.md)。

## 致谢

感谢 [Home Operations](https://discord.gg/home-operations) Discord 社区：本仓库的 git hook 结构借自 `home-operations/.github`，Renovate 预设借自 `home-operations/renovate-presets`，chart 经社区的 `charts-mirror` 拉取。想知道别人怎么部署某个应用，看 [kubesearch.dev](https://kubesearch.dev)。

## 许可证

MIT——见 [LICENSE](LICENSE)。
