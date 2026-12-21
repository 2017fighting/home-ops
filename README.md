**English** | [简体中文](README.zh-CN.md)

# home-ops

[![MIT licensed](https://img.shields.io/badge/license-MIT-brightgreen.svg?style=flat-square)](LICENSE)
![Validate](https://github.com/2017fighting/home-ops/workflows/Validate/badge.svg)
[![Renovate enabled](https://img.shields.io/badge/Renovate-enabled-brightgreen?style=flat-square&logo=renovate)](https://www.mend.io/renovate/)

Flux GitOps repository for a three-Node Talos Linux cluster that runs as VMs on one Proxmox VE host: Cilium as the CNI, Envoy Gateway at the edge behind a Cloudflare Tunnel, and every self-hosted app declared as a HelmRelease and registered in one file. There is no application code — the cluster is this repository, reconciled by Flux, with secrets SOPS-encrypted and the VMs provisioned by Terraform. Read it for ideas, or fork it: the one value a fork must set is a single encrypted key.

## Overview

This is a mono repository for the homelab: Infrastructure as Code and GitOps end to end, with [Talos](https://www.talos.dev), [Kubernetes](https://kubernetes.io/), [Flux](https://github.com/fluxcd/flux2) through the Flux Operator, [Renovate](https://docs.renovatebot.com) and [GitHub Actions](https://github.com/features/actions). Three Talos Nodes share one hypervisor with a TrueNAS VM that provides all persistent storage over NFS and iSCSI; two more guests (Home Assistant and a dev desktop) are configured on the host outside git. A merge to `main` is a cutover — Flux applies it, and nothing else writes to the cluster.

## Cluster infrastructure

Every item is a build root under `infrastructure/`, applied by the infra pivot (`clusters/home/infra-pivot.yaml`).

- **Networking** — [Cilium](https://github.com/cilium/cilium) is the CNI and replaces kube-proxy; [Envoy Gateway](https://github.com/envoyproxy/gateway) routes HTTP through the Gateway API (one Gateway, `edge`); `cloudflared` carries public traffic in over a Cloudflare Tunnel; Cluster DNS derives LAN records from HTTPRoutes, and this repo owns kube-dns too.
- **Security and secrets** — secrets are SOPS-encrypted to one post-quantum age recipient ([ADR-0054](docs/adr/0054-post-quantum-sops-recipient.md)) and decrypted by Flux at apply time; cert-manager issues the edge certificate over DNS-01; [VoidAuth](https://github.com/voidauth/voidauth) is the User Directory and OIDC Provider, and its ProxyAuth is the Ext Auth gate in front of `gated` apps ([ADR-0091](docs/adr/0091-voidauth-holds-the-directory-and-answers-the-gate.md)).
- **Storage and data protection** — the vendored `truenas-csi` driver provisions Per-app datasets over NFS and Block-backed volumes over iSCSI, each StorageClass a Snapshot class with its own retention window ([ADR-0055](docs/adr/0055-pvc-snapshots-are-a-storageclass-tier.md), [ADR-0057](docs/adr/0057-iscsi-tiers-and-the-reaper-that-bounds-recovery-points.md)); CloudNativePG runs Postgres with VolumeSnapshot recovery points bounded by cnpg-reaper; [spegel](https://github.com/spegel-org/spegel) mirrors images inside the cluster.
- **Observability** — Vector and VictoriaMetrics collect logs and metrics, and the alerts over capacity are derived from the same recording rules the cluster is sized against.
- **Automation** — Renovate opens PRs and GitHub auto-merges them once Validate is green ([ADR-0093](docs/adr/0093-this-repository-is-the-only-source-of-truth.md)); a `flux-webhook` Receiver reconciles on every push; reloader, reflector, k8tz, descheduler and the NVIDIA GPU operator round it out.

## Hardware

- **Hypervisor** — one Proxmox VE 9.2 host: Intel CC150 (8 cores / 16 threads, 3.5 GHz), 62.6 GiB RAM, a 512 GB ZHITAI TiPlus7100 NVMe holding every VM image, 2 × Intel I210 GbE and 1 × Mellanox ConnectX-3 10 GbE. An LSI SAS2308 HBA is passed through to the NAS VM and an NVIDIA Tesla P4 to cp-1 ([docs/gpu.md](docs/gpu.md)).
- **NAS** — a TrueNAS SCALE VM: pool `nova` is 6 × 16 TB WDC in raidz1 (87.3 TiB), pool `backup` is one 4 TB disk. It is also the NFS target Proxmox backs the VMs up to ([docs/hypervisor.md](docs/hypervisor.md)).
- **Router** — a Celeron J4125 box with 6 × 2.5GbE (igc) and 4 GiB RAM, running ImmortalWrt 25.12: PPPoE WAN and Tailscale.
- **Switch** — SKS7300-8GPY4XGS (兮克): 8 × 2.5GbE RJ45 + 4 × 10GbE SFP+.
- **Power** — an APC Back-UPS BK650M2, its USB passed through to the NAS VM, which reads its status over NUT.

The guests, from `qm list`:

| VM | Name | Role | Memory | Disk |
| --- | --- | --- | --- | --- |
| 110–112 | cp-0, cp-1, cp-2 | Talos control-plane Nodes, 4 vCPU each — declared in `terraform/` | 14 GiB | 80 GiB |
| 100 | truenas | TrueNAS SCALE, 4 vCPU — all persistent storage | 8 GiB | 32 GiB |
| 102 | haos | Home Assistant | 2 GiB | 32 GiB |
| 103 | dev-arch | dev desktop | 4 GiB | 64 GiB |

The committed-memory ledger behind these numbers — why the host is sized the way it is, and what a Guest Freeze looks like — is in [docs/hypervisor.md](docs/hypervisor.md) and `CONTEXT.md`.

## Networking

Public names are an allowlist: only rows marked `public: true` in the App Registry exist in public DNS ([ADR-0051](docs/adr/0051-public-edge-is-an-allowlist.md)); every other name resolves on the tailnet only. A `gated` name passes through Ext Auth (VoidAuth's ProxyAuth); `sso` and `native` apps do not. A `preferred` row resolves through a community edge list ([ADR-0052](docs/adr/0052-one-name-resolves-through-a-community-edge.md)), and a `native` client that cannot join a tailnet may be held behind a TLS client certificate verified at Cloudflare's edge ([ADR-0063](docs/adr/0063-a-client-certificate-is-the-third-door.md)).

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
    EDGE -->|"sso · native"| APP2["the app"]
```

The edge probes that answer "why does this name not resolve / not answer" are in [docs/edge-debugging.md](docs/edge-debugging.md).

### Topology

<details>
<summary>The drawn topology: the Proxmox host and its VMs, the router, the switch, the UPS and the edge</summary>

<img src="docs/img/topology.svg" alt="Drawn topology. The Internet reaches the ImmortalWrt router over PPPoE, and Cloudflare over a Tunnel to cloudflared inside the Talos cluster, whose Envoy Gateway edge also serves LAN and tailnet clients. A 2.5G/10G switch joins the router, the LAN clients and the one Proxmox VE host; its VMs are the three Talos Nodes (cp-1 holds the Tesla P4), the TrueNAS VM with the SAS2308 HBA and its two pools, Home Assistant and a dev desktop. An APC UPS powers the host, the router and the switch and signals the NAS VM over USB; VoidAuth answers Ext Auth for gated names." />

Drawn with [homelab-diagram](https://github.com/Goblinmine/homelab-diagram) from [`docs/img/topology.homelab.json`](docs/img/topology.homelab.json) — open that file in the editor to revise it. It shows the topology only: no addresses, no per-PoP detail of the public edge ([docs/edge-debugging.md](docs/edge-debugging.md)) and no storage layout (the diagram under Storage).

</details>

## GitOps flow

Flux pulls `main` every five minutes and on every push (the Receiver). The root sync applies `clusters/home`, which holds the FluxInstance and three ResourceSets — the infra pivot, the App Registry and the hardlink substrate. Each row becomes a Namespace and a Kustomization; a row's `deps` renders into `dependsOn`, so a database is Ready before the app that needs it is applied. Adding an app is one row in `clusters/home/app-registry.yaml`; the shared template renders everything else.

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

Every PersistentVolume comes from the NAS through `truenas-csi`. NFS carries Per-app datasets and the shared Hardlink Substrate that the media apps co-mount so cross-app hardlinks work; iSCSI carries Block-backed volumes — single-writer zvols, including the shared `pg` cluster's data, whose backups are VolumeSnapshots. Each StorageClass names a retention window (`snap90d`, `snap30d`, …) that becomes a periodic ZFS snapshot task on the NAS, and rebuildable state stays on the Node's own disk instead of crossing the network ([docs/storage-snapshots.md](docs/storage-snapshots.md)).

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

| Path | What lives there |
| --- | --- |
| `clusters/home/` | Flux root: `flux-system/` (the `FluxInstance`), `app-registry.yaml` and `infra-pivot.yaml` (the two ResourceSets that render every Kustomization), `hardlink-substrate.yaml` |
| `infrastructure/<component>/` | Cluster infrastructure, one build root per component |
| `apps/<app>/` | One app per directory: `app-template` HelmRelease, HTTPRoute, ConfigMaps, SOPS secrets |
| `terraform/` | PVE + Talos provisioning; `terraform/cloudflare/` is a second root with its own state |
| `CONTEXT.md`, `docs/` | Domain glossary; ADRs, runbooks |
| `scripts/` | Validation, consistency lint, and the cluster-side audits |

Apps that share the media dataset register in `clusters/home/hardlink-substrate.yaml` instead of declaring their own PV and PVC.

## Cloud dependencies

| Service | Used for |
| --- | --- |
| [Cloudflare](https://www.cloudflare.com/) | DNS for the zone, WAF, the Tunnel that carries public traffic in, client certificates at the edge, Access for one origin (`router-ssh`), and the R2 buckets holding both Terraform states |
| [GitHub](https://github.com/) | this repository, the Validate workflow, auto-merge for Renovate's PRs, and ghcr.io as the registry every Node pulls through |
| [Tailscale](https://tailscale.com/) | the tailnet every non-public name is reachable from |

## Requirements

- [mise](https://mise.jdx.dev) — pins and installs the whole toolchain (`kustomize`, `kubeconform`, `flux`, `flux-operator`, `talosctl`, `terraform`, `sops`, `uv`, the linters).
- `git`.
- To talk to the live cluster: a kubeconfig and a talosconfig.

## Installation

```bash
git clone https://github.com/2017fighting/home-ops.git
cd home-ops
mise trust
mise install
```

`mise install` also installs the lefthook git hooks, so a commit is formatted and linted and a push runs the same validation as CI.

## Quick start

```bash
mise run render apps/jellyfin
```

Renders one build root exactly as Flux would apply it. App directories are plain roots with no `kustomization.yaml` — Flux autodetects every `*.yaml` in them — so `kustomize build apps/<app>` does not work. Without the age key the render substitutes `example.com` for `${cluster_domain}` and says so on stderr.

## Testing

```bash
bash scripts/validate.sh
```

Renders every build root, schema-validates the result with kubeconform, runs the consistency lint (`scripts/lint.py`) and the offline contract suites, and is the same script the pre-push hook and the Validate workflow run — a local pass and a green CI run mean the same thing ([docs/agents/pr-checks.md](docs/agents/pr-checks.md)).

## Forking

Set one key, `cluster_domain`, in `clusters/home/flux-system/cluster-settings.sops.yaml`; put your own age recipient in `.sops.yaml` and run `sops updatekeys -y`, since a fork inherits this repository's recipient and cannot decrypt anything ([ADR-0082](docs/adr/0082-the-cluster-domain-is-one-encrypted-value.md)). The two Terraform credential files (`terraform/r2-credentials.sops.yaml`, `terraform/registry-credentials.sops.yaml`) hold no readable values for you either — recreate them with your own. The Proxmox API token comes from the shell, and `mise run tf-apply` is the only path that reaches Terraform with credentials; [terraform/README.md](terraform/README.md) has the Run section.

## Project history

This repository became public on 2026-12-19. Its history is the private repository's, passed through `git filter-repo` so that the cluster's domain and a handful of credentials an early planning document had quoted were removed from every commit. Every commit hash before that date resolves only in the archived `2017fighting/home-ops-archive`, and a `#PR` number written before it names a pull request there — the rule `CONTEXT.md` records under **Lineage** ([ADR-0093](docs/adr/0093-this-repository-is-the-only-source-of-truth.md)).

## Documentation

- [`CONTEXT.md`](CONTEXT.md) — the glossary: Node, Guest Freeze, Gate Class, Egress Identity, Hardlink Substrate, Lineage, and the rest of the vocabulary used across the repo.
- [`docs/adr/`](docs/adr/) — architecture decision records; superseded ones stay as history.
- [`docs/hypervisor.md`](docs/hypervisor.md) and [`docs/gpu.md`](docs/gpu.md) — the host's committed-memory ledger, the Guest Freeze runbook, and the Tesla P4 passthrough.
- [`docs/storage-snapshots.md`](docs/storage-snapshots.md) and [`docs/talos-upgrades.md`](docs/talos-upgrades.md) — migrating and restoring a PVC, and the Talos/Kubernetes upgrade order.
- [`docs/edge-debugging.md`](docs/edge-debugging.md) — the per-PoP probes for the public edge.
- [`docs/agents/commands.md`](docs/agents/commands.md) — operating the cluster: Flux health, the cluster audits, pre-upgrade image verification, both Terraform roots.
- [`terraform/README.md`](terraform/README.md) and [`terraform/cloudflare/README.md`](terraform/cloudflare/README.md) — state, the apply gate, and the edge's manual switches.

## Contributing

Designs and bugs are GitHub issues — see [`docs/agents/issue-tracker.md`](docs/agents/issue-tracker.md) and the [triage labels](docs/agents/triage-labels.md). A decision goes in `docs/adr/`, a domain term in `CONTEXT.md`. The checks a PR runs and the merge bar it clears are in [`docs/agents/pr-checks.md`](docs/agents/pr-checks.md).

## Thanks

Thanks to the [Home Operations](https://discord.gg/home-operations) Discord community: this repository borrows the shape of its git hooks from `home-operations/.github`, Renovate presets from `home-operations/renovate-presets`, and pulls charts through the community's `charts-mirror`. [kubesearch.dev](https://kubesearch.dev) is the place to look for how others deploy an app.

## License

MIT — see [LICENSE](LICENSE).
