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
