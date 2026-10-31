machine:
  install:
    disk: ${install_disk}
    # Image Factory schematic = siderolabs/iscsi-tools extension (content-
    # addressed on the EXTENSION SET — version-independent; pick the tag per
    # Talos release), so freshly-built/rebuilt nodes have iscsiadm + iscsid for
    # iSCSI storage (pg-cluster on truenas-iscsi-retain). The schematic id is
    # also the `talos_schematic_id` terraform output. Existing nodes were
    # upgraded to this image via `talosctl upgrade`.
    image: harbor.example.com:8443/talos/installer/c9078f9419961640c712a8bf2bb9174933dfcf1da383fd8ea2b7dc21493f8bac:${talos_version}
  features:
    kubePrism:
      enabled: true
      port: 7445
  # kubelet: mount ImageVolume volumes (K8s 1.33 alpha feature gate — needed
  # by CNPG's `spec.extensions` operand-extension mechanism, which mounts e.g.
  # vchord-scratch as a volumes[].image). Set via extraArgs: Talos v1.13 has no
  # machine.kubelet.featureGates key (unknown-key decode error) — the CLI flag
  # is the supported form (same pattern as cp-2's register-with-taints).
  # The API server accepts volumes[].image ungated (verified via server dry-run
  # on 1.33.3); only the kubelet mount side is gated. Default-on in K8s 1.35+;
  # drop this when the cluster reaches 1.35.
  kubelet:
    # Kubelet image is a SYSTEM pull (not covered by the kube-* pins below):
    # un-pinned it defaults to ghcr.io/siderolabs/kubelet, which cp-2 (no WAN)
    # cannot reach — pin it to the harbor ghcr proxy, version = k8s_version.
    # (2026-10-31: un-pinned kubelet was the third system-image wedge of the
    # 1.13→1.14 upgrade, after etcd and pause.)
    image: harbor.example.com:8443/ghcr/siderolabs/kubelet:${k8s_version}
    extraArgs:
      feature-gates: ImageVolume=true
  network:
    # Native control-plane VIP: Talos networkd ARPs <vip_ip> on ens18 and floats
    # it across CP nodes via leader election (replaces kube-vip static pods).
    interfaces:
      - interface: ens18
        dhcp: true
        vip:
          ip: ${vip_ip}
  # Registry mirror for the ONE registry whose layout allows it: harbor's
  # project-prefixed proxy repos (…/v2/k8s/<repo>) CANNOT back a mirror — v1alpha1
  # RegistryMirrorConfig has no `rewrite`, so the endpoint serves root paths.
  # Instead the root-hosted copies (pause, etcd — pushed manually during the
  # 2026-10-31 upgrade via `crane copy`) back this mirror: every registry.k8s.io
  # ref that is NOT explicitly pinned (i.e. the pause sandbox image) resolves
  # here. cp-2 (MAC-filtered, no WAN) depends on this — un-mirrored, its pods
  # wedge in ContainerCreating forever. On a Talos bump that ships a new pause
  # tag, re-push the new pause/etcd to the registry ROOT (upgrade plan preflight).
  registries:
    mirrors:
      registry.k8s.io:
        endpoints:
          - https://harbor.example.com:8443
cluster:
  allowSchedulingOnControlPlanes: ${allow_scheduling}
  # kube-proxy OFF: Cilium runs kubeProxyReplacement=true (strict). This flag
  # was historically MISSING — cilium-cli's install-time kube-proxy DS deletion
  # masked the gap, until `talosctl upgrade-k8s` (2026-10-31) resurrected the DS
  # from Talos's bundled manifests and it raced Cilium. Explicit beats deleted.
  proxy:
    disabled: true
  etcd:
    # Talos pairs an etcd minor with each release (1.14 → 3.7.x; NOT coupled to
    # k8s_version). Un-pinned, a Talos bump makes every node pull the new etcd
    # tag from registry.k8s.io directly — cp-2 (no WAN) wedged at etcd Preparing
    # for 15+ min on exactly this during the 2026-10-31 upgrade. Bump WITH
    # talos_version, and re-push the new etcd to the registry ROOT (the
    # registry.k8s.io mirror above serves root paths).
    image: harbor.example.com:8443/k8s/etcd:v3.7.3
  coreDNS:
    # coredns 版本由 Talos 打包决定（独立于 k8s_version），保持字面量、由
    # Renovate 经 registryAliases 查 registry.k8s.io 上游来追踪；kube-* 组件镜像
    # 与 k8s_version 同版，故直接插值（单一事实源，无漂移可能）。
    # NOTE: Talos only consumes cluster.coreDNS.image at bootstrap; a config
    # apply does NOT roll the live deployment — after bumping, converge with
    # `kubectl -n kube-system set image deploy/coredns coredns=<new>`.
    image: harbor.example.com:8443/k8s/coredns/coredns:v1.14.7
  apiServer:
    image: harbor.example.com:8443/k8s/kube-apiserver:${k8s_version}
    extraArgs:
      # apiserver half of the ImageVolume gate (see machine.kubelet above):
      # WITHOUT it the apiserver PRUNES volumes[].image on persist — a server
      # dry-run accepts the field but the stored Pod silently loses the volume
      # (verified empirically on 1.33.3). kind clusters enable it cluster-wide,
      # which is why upstream immich-charts' example works there.
      feature-gates: ImageVolume=true
      oidc-issuer-url: https://authelia.example.com
      oidc-client-id: headlamp
      oidc-username-claim: email
      oidc-groups-claim: groups
  controllerManager:
    image: harbor.example.com:8443/k8s/kube-controller-manager:${k8s_version}
  scheduler:
    image: harbor.example.com:8443/k8s/kube-scheduler:${k8s_version}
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
