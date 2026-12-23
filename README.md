**English** | [简体中文](README.zh-CN.md)

# home-ops

[![MIT Licensed](https://img.shields.io/badge/license-MIT-brightgreen.svg?style=flat-square)](LICENSE)
![Validate](https://github.com/2017fighting/home-ops/workflows/Validate/badge.svg)
[![Renovate enabled](https://img.shields.io/badge/Renovate-enabled-brightgreen?style=flat-square&logo=renovate)](https://www.mend.io/renovate/)

Flux GitOps repository for a three-Node [Talos](https://www.talos.dev) Linux [Kubernetes](https://kubernetes.io/) cluster running as VMs on one Proxmox VE host, with Cilium as the CNI, Envoy Gateway at the edge behind a Cloudflare Tunnel, and TrueNAS supplying NFS and iSCSI storage. There is no application code — [Flux](https://github.com/fluxcd/flux2) (via the Flux Operator) reconciles the cluster from `main`, secrets are SOPS-encrypted, VMs and edge resources are provisioned by Terraform, and every merge to `main` is a live cutover. Browse it for ideas or fork it: the only value a fork must supply for cluster manifests is a single encrypted key (`cluster_domain`).

## Cluster infrastructure

Each component is a build root under `infrastructure/`, reconciled through the Infra Pivot ([`clusters/home/infra-pivot.yaml`](clusters/home/infra-pivot.yaml)).

- **Networking** — [Cilium](https://github.com/cilium/cilium) acts as the CNI and replaces kube-proxy; [Envoy Gateway](https://github.com/envoyproxy/gateway) routes HTTP traffic via the Gateway API (one Gateway, `edge`); `cloudflared` carries public traffic in over a Cloudflare Tunnel; Cluster DNS derives LAN records from HTTPRoutes, and this repository manages `kube-dns` as well.
- **Security and secrets** — Secrets are SOPS-encrypted to a single post-quantum age recipient ([ADR-0054](docs/adr/0054-post-quantum-sops-recipient.md)) and decrypted by Flux at apply time. `cert-manager` issues the edge certificate via DNS-01. [VoidAuth](https://github.com/voidauth/voidauth) serves as the User Directory and OIDC Provider, and its ProxyAuth enforces Ext Auth in front of `gated` apps ([ADR-0091](docs/adr/0091-voidauth-holds-the-directory-and-answers-the-gate.md)).
- **Storage and data protection** — The vendored `truenas-csi` driver provisions Per-app datasets over NFS and Block-backed volumes over iSCSI, with each StorageClass acting as a Snapshot class carrying its own retention window ([ADR-0055](docs/adr/0055-pvc-snapshots-are-a-storageclass-tier.md), [ADR-0057](docs/adr/0057-iscsi-tiers-and-the-reaper-that-bounds-recovery-points.md)). CloudNativePG runs Postgres with VolumeSnapshot recovery points bounded by `cnpg-reaper`, and [spegel](https://github.com/spegel-org/spegel) mirrors container images across Nodes.
- **Observability** — Vector and VictoriaMetrics collect logs and metrics, with capacity alerts derived from the same recording rules used to size the cluster.
- **Automation** — [Renovate](https://docs.renovatebot.com) opens dependency PRs and [GitHub Actions](https://github.com/features/actions) validates them, auto-merging eligible rule groups once Validate passes ([ADR-0093](docs/adr/0093-this-repository-is-the-only-source-of-truth.md)). A `flux-webhook` Receiver reconciles on every push; reloader, reflector, k8tz, descheduler, and the NVIDIA GPU Operator round out cluster operations.

## Hardware

- **Hypervisor** — One Proxmox VE 9.2 host: Intel CC150 (8 cores / 16 threads, 3.5 GHz), 62.6 GiB RAM, a 512 GB ZHITAI TiPlus7100 NVMe holding every VM disk image, 2 × Intel I210 GbE, and 1 × Mellanox ConnectX-3 10 GbE. An LSI SAS2308 HBA passes through to the NAS VM, and an NVIDIA Tesla P4 passes through to `cp-1` ([`docs/gpu.md`](docs/gpu.md)).
- **NAS** — A TrueNAS SCALE VM: pool `nova` holds 6 × 16 TB WDC drives in RAIDZ1 (87.3 TiB), and pool `backup` is a single 4 TB disk. It also serves as the NFS target for Proxmox VM backups ([`docs/hypervisor.md`](docs/hypervisor.md)).
- **Router** — A Celeron J4125 box with 6 × 2.5GbE (igc) and 4 GiB RAM running ImmortalWrt 25.12 for PPPoE WAN and Tailscale.
- **Switch** — SKS7300-8GPY4XGS (兮克): 8 × 2.5GbE RJ45 + 4 × 10GbE SFP+.
- **Power** — An APC Back-UPS BK650M2 with its USB passed through to the NAS VM, which monitors status via NUT.

Guests from `qm list` (56 GiB of 62.6 GiB physical RAM committed; Home Assistant and the dev desktop are configured on the host outside git):

| VM | Name | Role | Memory | Disk |
| --- | --- | --- | --- | --- |
| 110–112 | cp-0, cp-1, cp-2 | Talos control-plane Nodes, 4 vCPU each — declared in `terraform/` | 14 GiB each | 80 GiB each |
| 100 | truenas | TrueNAS SCALE, 4 vCPU — all persistent storage | 8 GiB | 32 GiB |
| 102 | haos | Home Assistant | 2 GiB | 32 GiB |
| 103 | dev-arch | Dev desktop | 4 GiB | 64 GiB |

The committed-memory ledger behind these allocations — and the Guest Freeze runbook — lives in [`docs/hypervisor.md`](docs/hypervisor.md) and [`CONTEXT.md`](CONTEXT.md).

## Networking

Public names are an explicit allowlist: only rows marked `public: true` in the App Registry or Infra Pivot exist in public DNS ([ADR-0051](docs/adr/0051-public-edge-is-an-allowlist.md)), while every other name resolves on the tailnet only. A `gated` name passes through Ext Auth (VoidAuth's ProxyAuth); `sso`, `native`, and `machine` routes bypass it. An optional `preferred` flag can route a public name through a community edge list ([ADR-0052](docs/adr/0052-one-name-resolves-through-a-community-edge.md)), and `native` clients that cannot join a tailnet can be gated by a TLS client certificate verified at Cloudflare's edge ([ADR-0063](docs/adr/0063-a-client-certificate-is-the-third-door.md)).

```mermaid
flowchart LR
    INTERNET["Internet"] -->|"public: true names"| CF["Cloudflare: WAF + DNS"]
    INTERNET -.->|"preferred names"| CE["community edge"]
    CF --> TUN["cloudflared Tunnel Connector"]
    CE -.-> TUN
    TUN --> EDGE["Envoy Gateway: edge"]
    LAN["LAN clients"] --> EDGE
    TS["tailnet"] --> EDGE
    EDGE -->|"gated"| XA["Ext Auth: VoidAuth ProxyAuth"]
    XA --> VA["VoidAuth"]
    XA --> APP1["the app"]
    EDGE -->|"sso · native · machine"| APP2["the app"]
```

Per-PoP edge probes for diagnosing DNS resolution or connectivity failures are in [`docs/edge-debugging.md`](docs/edge-debugging.md).

### Topology

<details>
<summary>Drawn topology: Proxmox host and VMs, router, switch, UPS, and edge</summary>

<img src="docs/img/topology.svg" alt="Drawn topology. The Internet reaches the ImmortalWrt router over PPPoE, and Cloudflare over a Tunnel to cloudflared inside the Talos cluster, whose Envoy Gateway edge also serves LAN and tailnet clients. A 2.5G/10G switch joins the router, the LAN clients and the one Proxmox VE host; its VMs are the three Talos Nodes (cp-1 holds the Tesla P4), the TrueNAS VM with the SAS2308 HBA and its two pools, Home Assistant and a dev desktop. An APC UPS powers the host, the router and the switch and signals the NAS VM over USB; VoidAuth answers Ext Auth for gated names." />

Drawn with [homelab-diagram](https://github.com/Goblinmine/homelab-diagram) from [`docs/img/topology.homelab.json`](docs/img/topology.homelab.json) — open that file in the editor to revise it. It covers physical and network topology only: no addresses, no per-PoP edge detail ([`docs/edge-debugging.md`](docs/edge-debugging.md)), and no storage layout (see [Storage](#storage)).

</details>

## GitOps flow

Flux pulls `main` every five minutes and immediately on every push via the `flux-webhook` Receiver. The root sync applies `clusters/home`, which holds the `FluxInstance` and three ResourceSets: the Infra Pivot, the App Registry, and the Hardlink Substrate. Each registry row renders a Namespace and a Kustomization, turning `deps` into `dependsOn` so dependencies such as Postgres are Ready before dependent apps apply. Adding an app means adding one row to [`clusters/home/app-registry.yaml`](clusters/home/app-registry.yaml); the shared template generates the rest.

```mermaid
flowchart TD
    RN["Renovate"] -->|"opens a PR"| PR["Validate workflow"]
    PR -->|"green: GitHub auto-merge"| MAIN["main"]
    MAIN -->|"push, or Receiver webhook"| GR["GitRepository flux-system"]
    GR --> ROOT["Kustomization flux-system (clusters/home)"]
    ROOT --> FI["FluxInstance flux"]
    FI -.->|"the Flux distribution, patched"| ROOT
    ROOT --> RS["ResourceSets: infra-pivot · App Registry · hardlink-substrate"]
    RS -->|"one row = Namespace + Kustomization"| KS["Kustomization per row, deps as dependsOn"]
    KS --> APP["the row's build root: HelmRelease, HTTPRoute, …"]
    APP --> HR["helm-controller applies the chart"]
```

## Storage

Every PersistentVolume comes from the NAS through `truenas-csi`. NFS backs Per-app datasets and the shared Hardlink Substrate that media apps co-mount so cross-app hardlinks work; iSCSI backs single-writer zvols (Block-backed volumes), including the shared `pg` Postgres cluster whose backups are VolumeSnapshots. Each StorageClass encodes a retention window (`snap90d`, `snap30d`, …) that maps to a periodic ZFS snapshot task on TrueNAS, while rebuildable caches stay on each Node's local disk ([`docs/storage-snapshots.md`](docs/storage-snapshots.md)).

```mermaid
flowchart LR
    HBA["LSI SAS2308 HBA (PCIe passthrough)"] --> POOL["TrueNAS VM: pool nova"]
    POOL --> DS["ZFS datasets"]
    POOL --> ZV["zvols"]
    DS -->|"NFS"| NFS["Per-app dataset · Hardlink Substrate"]
    ZV -->|"iSCSI"| ISC["Block-backed volume · pg"]
    NFS --> SNAP["periodic ZFS snapshots (Snapshot class)"]
    ISC --> SNAP
    NFS --> CSI["truenas-csi"]
    ISC --> CSI
    CSI --> PVC["PersistentVolumeClaims"]
    LOCAL["each Node's own disk"] --> CACHE["Node-local cache"]
```

## Repository layout

| Path | Contents |
| --- | --- |
| `clusters/home/` | Flux root: `flux-system/` (`FluxInstance`), `app-registry.yaml`, `infra-pivot.yaml`, and `hardlink-substrate.yaml` |
| `infrastructure/<component>/` | Cluster infrastructure, one build root per component |
| `apps/<app>/` | Self-hosted apps, one directory per app: HelmRelease (mostly `app-template`), HTTPRoute, ConfigMaps, SOPS secrets |
| `terraform/` | Proxmox VE + Talos provisioning; `terraform/cloudflare/` is a separate root with its own state |
| `CONTEXT.md`, `docs/` | Domain glossary, ADRs, and operational runbooks |
| `scripts/` | Offline validation, consistency lint, and cluster-side audits |

Apps that share the media dataset register in [`clusters/home/hardlink-substrate.yaml`](clusters/home/hardlink-substrate.yaml) rather than declaring per-app PVs and PVCs.

## Cloud dependencies

| Service | Role |
| --- | --- |
| [Cloudflare](https://www.cloudflare.com/) | Zone DNS, WAF, Tunnel for public ingress, edge client certificates, Access for `router-ssh`, and R2 buckets storing both Terraform states |
| [GitHub](https://github.com/) | Repository hosting, the Validate workflow, auto-merge for eligible Renovate PRs, and `ghcr.io` for Node image pulls |
| [Tailscale](https://tailscale.com/) | Tailnet exposing every non-public service |

## Requirements

- [mise](https://mise.jdx.dev) — pins and installs the full toolchain (`kustomize`, `kubeconform`, `flux`, `flux-operator`, `talosctl`, `terraform`, `sops`, `uv`, `kubectl`, `kubectl-cnpg`, and linters).
- `git`.
- A `kubeconfig` and `talosconfig` if interacting with a live cluster.

## Installation

```bash
git clone https://github.com/2017fighting/home-ops.git
cd home-ops
mise trust
mise install
```

`mise install` provisions the pinned tools, syncs the `uv` Python environment, and installs the `lefthook` git hooks so commits are formatted/linted and pushes run the same validation as CI.

## Quick start

```bash
mise run render apps/jellyfin
```

Renders one build root exactly as Flux applies it. App directories are plain roots without a `kustomization.yaml` (Flux autodetects every `*.yaml`), so `kustomize build apps/<app>` does not work. Without the age key, the renderer substitutes `example.com` for `${cluster_domain}` and prints a notice on stderr.

## Testing

```bash
bash scripts/validate.sh
```

Renders every build root and ResourceSet, schema-validates the output with `kubeconform`, and runs the consistency lint (`scripts/lint.py`) alongside the offline contract suites. The pre-push hook and the Validate CI workflow execute the exact same script, so a local pass matches a green CI run ([`docs/agents/pr-checks.md`](docs/agents/pr-checks.md)).

## Forking

1. Replace the age recipient in [`.sops.yaml`](.sops.yaml) with your own key, then run `sops updatekeys -y` (a fork inherits this repository's recipient and cannot decrypt existing files).
2. Set your own `cluster_domain` in `clusters/home/flux-system/cluster-settings.sops.yaml` ([ADR-0082](docs/adr/0082-the-cluster-domain-is-one-encrypted-value.md)).
3. Recreate the encrypted Terraform credential files with your own values: `terraform/r2-credentials.sops.yaml`, `terraform/registry-credentials.sops.yaml`, and `terraform/cloudflare/secrets.sops.yaml`.
4. Provide your Proxmox API token in the shell and apply Terraform through `mise run tf-apply` (see [`terraform/README.md`](terraform/README.md) and [`terraform/cloudflare/README.md`](terraform/cloudflare/README.md)).

## Project history

This repository became public on 2026-12-19. Its history comes from the private repository filtered through `git filter-repo` to strip the cluster domain and a handful of credentials once quoted in an early planning document. Commit hashes before that date resolve only in the archived `2017fighting/home-ops-archive`, and earlier `#PR` references point to pull requests there — see **Lineage** in [`CONTEXT.md`](CONTEXT.md) and [ADR-0093](docs/adr/0093-this-repository-is-the-only-source-of-truth.md).

## Documentation

- [`CONTEXT.md`](CONTEXT.md) and [`docs/adr/`](docs/adr/) — domain glossary (Node, Guest Freeze, Gate Class, Egress Identity, Hardlink Substrate, Lineage) and architecture decision records (superseded ADRs remain as history).
- [`docs/hypervisor.md`](docs/hypervisor.md) and [`docs/gpu.md`](docs/gpu.md) — host committed-memory ledger, Guest Freeze runbook, and Tesla P4 passthrough.
- [`docs/storage-snapshots.md`](docs/storage-snapshots.md) and [`docs/talos-upgrades.md`](docs/talos-upgrades.md) — PVC migration/restore and Talos/Kubernetes upgrade order.
- [`docs/edge-debugging.md`](docs/edge-debugging.md) — per-PoP probes for the public edge.
- [`docs/agents/commands.md`](docs/agents/commands.md) — cluster operations: Flux health, audits, pre-upgrade image checks, and both Terraform roots.
- [`terraform/README.md`](terraform/README.md) and [`terraform/cloudflare/README.md`](terraform/cloudflare/README.md) — remote state, the apply gate, and Cloudflare edge switches.

## Contributing

Designs and bugs are tracked as GitHub issues — see [`docs/agents/issue-tracker.md`](docs/agents/issue-tracker.md) and [`docs/agents/triage-labels.md`](docs/agents/triage-labels.md). Architecture decisions go in `docs/adr/` and domain terms in [`CONTEXT.md`](CONTEXT.md). PR checks and merge requirements are documented in [`docs/agents/pr-checks.md`](docs/agents/pr-checks.md).

## Credits

Thanks to the [Home Operations](https://discord.gg/home-operations) Discord community: this repository adapts its git hook layout from `home-operations/.github` and Renovate patterns from `home-operations/renovate-presets`. See [kubesearch.dev](https://kubesearch.dev) for how other homelabs deploy self-hosted apps.

## License

MIT — see [LICENSE](LICENSE).
