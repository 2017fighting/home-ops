# home-ops

Flux GitOps repository for a bare-metal **Talos Linux** homelab cluster — 3 nodes (all control-plane + worker), **Cilium** CNI (IPv4, kube-proxy-replacement), **Gateway API** edge via Traefik v3. Provisioned on Proxmox VE with Terraform.

> **Status:** under construction. This cluster replaces the prior k3s cluster; it is brought up alongside the old one and migration is a big-bang cutover once stable. GPU work (NVIDIA Tesla P4) is deferred.

## Design record

- `CONTEXT.md` — glossary (Node, Workload Profile, Hardlink Substrate, ...).
- `docs/adr/` — architectural decision records.
- `docs/superpowers/` — **retired** record of the old SDD tooling, frozen 2026-11-13 (ADR-0028). Nothing new goes in it; designs are GitHub issues.

## Planned layout

- `clusters/<name>/` — Flux root (sync + flux-system).
- `infrastructure/<component>/` — cluster infra, one dir per component.
- `apps/<namespace>/` — self-hosted apps by themed namespace.
- `terraform/` — PVE + Talos provisioning.
- `.github/` — Renovate (self-hosted while the repo is private).
