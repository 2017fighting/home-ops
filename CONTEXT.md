# k3s → Talos Cluster Rebuild

The design language for rebuilding the homelab Kubernetes cluster from bare-metal k3s onto a new Talos Linux + Cilium + Gateway API stack. This glossary pins canonical terms so "node," "profile," and the storage model each mean one thing across the design record (ADRs in `docs/adr/`). Implementation lives in the ADRs, not here.

## Meta

**Rebuild (重构)**: The project of replacing the current bare-metal k3s cluster with the new Talos cluster. _Avoid_: "k3s refactoring" — the new cluster is upstream k8s on Talos, not k3s; nothing is being refactored, it's a rebuild.

## Cluster topology

**Node**: A single Talos VM in the new cluster (three total: 192.168.9.10/11/12). The unit of scheduling and failure. _Avoid_: server / agent (k3s terms that no longer apply), "machine" (Talos's own word for its config object — keep distinct).

**Workload Profile**: A scheduling role assigned to a Node, expressed as labels + taints controlling which pods land there. Three values:

- **proxy** — egress via the router's transparent tunnel (192.168.9.1); runs the general app catalog. (squid was planned, then dropped 2026-07-09 — never deployed.)
- **no-proxy** — MAC-filtered by the router for direct internet; runs hath / qbittorrent / qbittorrent-private / lancache.
- **GPU** — (deferred) carries the NVIDIA Tesla P4; emby + immich require it. _Avoid_: "node type," "role" (overloaded with Kubernetes Role).

Implementation: three Kustomize components `infrastructure/components/workload-profile-*` patch `spec.values.defaultPodOptions` directly (no ConfigMap / kustomization `namespace:` — kept SOPS-compatible after the 2026-08-21 incident; see spec 2026-08-22).

## GitOps registration

**App Registry**: The single list of registered apps — one row of facts per app (name, path, deps) — from which every app Kustomization is rendered through one shared reconciliation template. The registration interface for `apps/*`: adding an app means adding a row. _Avoid_: "app list," "kustomization index"; and calling `main.yaml` the app registry — after the split it is the infra pivot only (infra Kustomizations + topology diagram), untouched by app adds.

Implementation: `clusters/home/app-registry.yaml` — a flux-operator ResourceSet whose `inputs` are the rows; decryption is configured unconditionally in the template (a no-op for apps with no SOPS files).

## Storage

**Hardlink Substrate**: The single shared `data/media` ZFS dataset that qbt + emby + moviepilot + mdcng + iyuu must co-mount so cross-app hardlinks work. Hardlinks cannot cross ZFS datasets, so this dataset is deliberately _not_ split per app. (See ADR-0001.) _Avoid_: "media volume," "media share."

Implementation: `clusters/home/hardlink-substrate.yaml` — a flux-operator ResourceSet whose `inputs` are the membership rows (one per media app); the NFS facts and the PV+PVC pair template live once in the shared template. Membership ≠ registration: an app can exist without mounting media.

**Per-app dataset**: A ZFS dataset provisioned by fenio/k8s-truenas for one app's isolated state (config / db / cache); individually snapshotted and quota'd. _Avoid_: shared subdir.

**Shared dataset**: A ZFS dataset mounted by multiple apps via a static NFS PersistentVolume — used only where a data relationship (hardlinks, a common library) requires a single filesystem. The Hardlink Substrate is the case in point. _Avoid_: "common volume" (vague).

## Migration

**Cutover**: The manual DNS flip that repoints non-GPU app subdomains from the old cluster's Traefik to the new cluster's Traefik VIP. Performed once, for all non-GPU apps at once. (See ADR-0003.) _Avoid_: "migration" (broader — also covers data replication and the whole rebuild), "switchover."

## Observability

**Status monitoring**: Gatus actively pinging services on a schedule and surfacing a status page + outage alerts — answers _whether_ a service is up. (The original plan called this "healthy.") _Avoid_: "healthchecks" (reserved for Kubernetes liveness/readiness probes and Flux HelmRelease healthChecks, which are a different, in-cluster concern).

**Metrics**: VictoriaMetrics scraping and storing time-series — answers _why_ a service is slow or loaded. Complements Status monitoring.
