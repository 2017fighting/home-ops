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
    # `addresses` block requested by a node (only the egress gateway has one)
    # is ADDITIONAL — Talos networkd configures both. That is the whole reason
    # the egress IP can live in the machine config instead of being a hand-added
    # `ip addr add` that a rebuild erases (spec #206, ADR-0025).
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
# Node-level registry credentials (ADR-0029). Scope is the vendor's own sentence:
# "the authentication configuration will apply to all image pulls for this
# registry endpoint, by Talos or any Kubernetes workloads" — one shared identity
# per node, no `imagePullSecrets` anywhere, every namespace, every namespace yet
# to exist. Talos folds these documents into the CRI plugin's
# `registry.configs.<host>` table in /etc/cri/conf.d/cri.toml (verify with
# `talosctl read /etc/cri/conf.d/cri.toml`), NOT into the mirror directory
# Spegel's init container owns (/etc/cri/conf.d/hosts) — so the two mechanisms
# coexist unchanged: containerd asks its local Spegel first, and only a MIRROR
# MISS reaches ghcr.io, where this credential applies. ADR-0027 D1's "mirror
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
