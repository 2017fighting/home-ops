machine:
  install:
    disk: ${install_disk}
    # Image Factory schematic = siderolabs/iscsi-tools extension (content-
    # addressed on the EXTENSION SET — version-independent; pick the tag per
    # Talos release), so freshly-built/rebuilt nodes have iscsiadm + iscsid for
    # iSCSI storage (pg-cluster on truenas-iscsi-retain). The schematic id is
    # also the `talos_schematic_id` terraform output. Existing nodes were
    # upgraded to this image via `talosctl upgrade`.
    image: factory.talos.dev/installer/c9078f9419961640c712a8bf2bb9174933dfcf1da383fd8ea2b7dc21493f8bac:${talos_version}
  features:
    kubePrism:
      enabled: true
      port: 7445
  # Spegel precondition (ADR-0027 C1): Talos's CRI base config
  # (/etc/cri/conf.d/00-base.part) discards unpacked layers, which would leave a
  # node without the blobs its peers ask for — Spegel refuses to start against
  # that setting. .part files merge in filename order, so 20- overrides 00-
  # (only this key; 00-base's use_local_image_pull and the runtime keys
  # survive). Apply regenerates cri.toml and restarts containerd — running
  # pods keep running (the shim is a separate process); the cost is content
  # blobs staying on disk after unpack (~2x image footprint growth, 50 GB
  # disks).
  files:
    - path: /etc/cri/conf.d/20-customization.part
      op: create
      content: |
        [plugins."io.containerd.cri.v1.images"]
          discard_unpacked_layers = false
  network:
    # Native control-plane VIP: Talos networkd ARPs <vip_ip> on ens18 and floats
    # it across CP nodes via leader election (replaces kube-vip static pods).
    #
    # DHCP stays on: the node keeps the address the router leases it. The
    # `addresses` block requested by a node — all three carry one since ADR-0032
    # (its own direct-pool address, `.80`/`.81`/`.82`) — is ADDITIONAL: Talos
    # networkd configures both. That is the whole reason the pool address can live
    # in the machine config instead of being a hand-added `ip addr add` that a
    # rebuild erases (ADR-0032 D2).
    interfaces:
      - interface: ens18
        dhcp: true
%{ if length(interface_addresses) > 0 ~}
        addresses:
%{ for address in interface_addresses ~}
          - ${address}
%{ endfor ~}
%{ endif ~}
        vip:
          ip: ${vip_ip}
cluster:
  allowSchedulingOnControlPlanes: ${allow_scheduling}
  # kube-proxy OFF: Cilium runs kubeProxyReplacement=true (strict). This flag
  # was historically MISSING — cilium-cli's install-time kube-proxy DS deletion
  # masked the gap, until `talosctl upgrade-k8s` (2026-10-31) resurrected the DS
  # from Talos's bundled manifests and it raced Cilium. Explicit beats deleted.
  proxy:
    disabled: true
  apiServer:
    extraArgs:
      # ImageVolume apiserver gate removed 2026-10-31 (default-on since 1.35).
      # Without it the apiserver used to PRUNE volumes[].image on persist
      # (1.33-era behavior, ADR-0006).
      oidc-issuer-url: https://authelia.example.com
      oidc-client-id: headlamp
      oidc-username-claim: email
      oidc-groups-claim: groups
  network:
    cni:
      name: none # disable flannel. Cilium is Flux-managed since 2026-10-31
      # (infrastructure/cilium HelmRelease — upgrade plan Task 0), NOT an
      # inlineManifest here anymore. Fresh-cluster bootstrap note: with no
      # inline CNI, a terraform-from-scratch bootstrap must install Cilium
      # manually BEFORE Flux can run any non-static pod (cilium's agent DS is
      # hostNetwork, so it starts CNI-less):
      #   helm upgrade --install cilium cilium/cilium --version 1.19.10 \
      #     -n kube-system -f <values> --kubeconfig <(terraform ... kubeconfig)
      # The old cilium-bootstrap inline Job would have re-run `cilium install`
      # (v1.18.6) on every config re-apply and fought the Flux release — that
      # is why it is gone.
---
# ADR-0033 D1/D2 — retire the Talos coredns bootstrap addon: kube-dns is
# repo-owned now (infrastructure/kube-dns, official coredns chart). Flipping
# this makes the bootstrap coredns Deployment/ConfigMap/ServiceAccount/RBAC
# leave Talos's bootstrap set, and Talos's inventory-backed SSA purges them.
#
# !!! STAGE 3 OF THE #272 CUTOVER — ARMED FROM THE MOMENT THIS MERGES !!!
# The ORDER is deploy → repoint → verify → flip (ADR-0033 D2), and tf-apply
# of this document is deliberately LAST: flipping before the kube-dns
# Service selector has been repointed to the repo stack purges the only pods
# the pinned ClusterIP selects — a guaranteed all-cluster DNS outage.
# Because this rides the machine-config template, ANY tf-apply flips it —
# including a routine one (talos bump, registry-credential rotation): if the
# plan shows this document changing and stages 1-2 have not run, ABORT.
#
# Talos 1.14 spelling: the pre-1.13 nested `cluster.coreDNS` map is gone and
# the setting is its own single-instance document (verified against
# `talosctl gen config` at v1.14.5, which emits exactly this document with
# enabled: true); a strategic-merge patch document flips the one field.
# The repo stack's own objects (Deployment kube-dns, its ServiceAccount and
# ClusterRole, all chart-created) are untouched by the purge — that is the
# parallel-new-name shape D2 exists for.
apiVersion: v1alpha1
kind: KubeCoreDNSConfig
enabled: false
---
# NTP time sync. Talos v1.13 dropped `machine.time` from the v1alpha1 config,
# so time servers live in their own TimeSyncConfig document. Primary
# ntp.aliyun.com + backup time1.cloud.tencent.com (different provider → real
# redundancy); both verified reachable from this LAN via `talosctl time --check`
# (2026-07-17). ntp.tuna.tsinghua.edu.cn and ntp.ntsc.ac.cn were tried and
# removed — both time out over UDP/123 here, as do cn.pool.ntp.org and
# ntp.tencent.com (only big-cloud-provider time hosts respond from this LAN).
# Applies cluster-wide (this template renders for all 3 CP nodes).
apiVersion: v1alpha1
kind: TimeSyncConfig
ntp:
  servers:
    - ntp.aliyun.com
    - time1.cloud.tencent.com
---
# Peer distribution's containerd side (ADR-0027 D6, #239). This document is what makes the
# mirror config survive an apply: Talos's CRI config controller GENERATES
# /etc/cri/conf.d/hosts from the registries documents below and RemoveAll's every
# directory it did not generate (`files.CRIConfigController.syncHosts`). Spegel's init
# container wrote that directory instead, so Talos deleted it on every machine-config
# apply — including applies that changed nothing about the CRI config, because COSI bumps
# the resource version even for identical content. Nothing failed: mirror misses fall back
# upstream by design, so the cluster simply paid the WAN (8-15s pulls instead of 261ms)
# until someone recreated the DaemonSet pods. Declared here, the writer and the deleter are
# the same controller, and `containerdMirrorAdd: false`
# (infrastructure/spegel/helmrelease.yaml) stops Spegel clearing it back — Spegel's
# AddMirrorConfiguration deletes the whole directory before writing its own file.
#
# `*` renders as hosts/_default/hosts.toml, i.e. every registry (ADR-0027 D1: all
# registries mirrored). The endpoint is THIS node's address and not `localhost` — Spegel's
# own node-configuration doc requires the node IP — nor a peer's, which would send the pull
# off-node. Rendered per node (main.tf's cp_configs is for_each over var.nodes).
#
# skipFallback is deliberately ABSENT, i.e. false: a mirror miss must keep falling back to
# the registry itself. That is the property that made peer distribution safe to add (D1) and
# it is why a node booting before its Spegel pod is ready — including the pull of Spegel's
# own image — still works.
#
# Two accepted differences from the template this replaces: Talos hardcodes
# capabilities = ['pull', 'resolve'] and emits no `dial_timeout = '200ms'` (a closed local
# port refuses immediately, so that budget only matters if the address blackholes), and the
# "prefer the local pod" intent now rests on the Service's trafficDistribution (D4).
apiVersion: v1alpha1
kind: RegistryMirrorConfig
name: "*"
endpoints:
  - url: "http://${node_ip}:30020"
---
# Node-level registry credentials (ADR-0029). Scope is the vendor's own sentence:
# "the authentication configuration will apply to all image pulls for this
# registry endpoint, by Talos or any Kubernetes workloads" — one shared identity
# per node, no `imagePullSecrets` anywhere, every namespace, every namespace yet
# to exist. Talos folds these documents into the CRI plugin's
# `registry.configs.<host>` table in /etc/cri/conf.d/cri.toml (verify with
# `talosctl read /etc/cri/conf.d/cri.toml`), NOT into the mirror directory
# (/etc/cri/conf.d/hosts, which the RegistryMirrorConfig document above generates
# since ADR-0027 D6) — so the two mechanisms coexist unchanged: containerd asks its
# local Spegel first, and only a MIRROR MISS reaches ghcr.io, where this credential
# applies. ADR-0027 D1's "mirror
# requests carry no credentials" property survives, and stops mattering: any
# node can pull this identity's private packages anyway.
#
# A RegistryAuthConfig is a SecretDocument — `talosctl get machineconfig` prints
# the document, not the token. It is still plaintext inside the Talos machine
# config on each node and inside the R2 state (unavoidable: the node config is
# the only place a node-level credential can live), which is why the credential
# is a read-only `read:packages` token and nothing more.
#
# Rotation = `sops edit registry-credentials.sops.yaml` + `mise run tf-apply`;
# containerd re-reads its config on the next pull, no node restart. Reverting to
# anonymous pulls = delete this document from the template and apply — but that
# re-opens ADR-0029, it does not "turn off a feature".
#
# Talos 1.13+ spelling. The legacy equivalent is the v1alpha1 map form
# (`machine.registries.config.<host>.auth`); both end in the same cri.toml table,
# so if this document ever stops reaching the CRI plugin, that spelling is the
# diagnosis, not a redesign.
apiVersion: v1alpha1
kind: RegistryAuthConfig
name: ghcr.io
username: "${ghcr_username}"
password: "${ghcr_token}"
%{ if dockerhub_token != "" ~}
---
# Docker Hub (ADR-0029 D3). BOTH spellings are written on purpose, and the
# verification showed why it costs nothing: Talos folds the `docker.io` alias
# into `registry-1.docker.io`, so the pair renders as ONE `registry.configs`
# entry (checked live, 2026-11-13) — the endpoint containerd actually contacts,
# which is also the key talos#10617 needed. An unused alias in the configs map
# is inert, so keeping both spellings removes the version-dependent guess.
apiVersion: v1alpha1
kind: RegistryAuthConfig
name: docker.io
username: "${dockerhub_username}"
password: "${dockerhub_token}"
---
apiVersion: v1alpha1
kind: RegistryAuthConfig
name: registry-1.docker.io
username: "${dockerhub_username}"
password: "${dockerhub_token}"
%{ endif ~}
