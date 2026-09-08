machine:
  install:
    disk: ${install_disk}
    # Image Factory schematic = Talos v1.13.5 + siderolabs/iscsi-tools extension,
    # so freshly-built/rebuilt nodes have iscsiadm + iscsid for iSCSI storage
    # (pg-cluster on truenas-iscsi-retain). The schematic id is also the
    # `talos_schematic_id` terraform output. Existing nodes were upgraded to
    # this image via `talosctl upgrade`.
    image: harbor.example.com:8443/talos/installer/c9078f9419961640c712a8bf2bb9174933dfcf1da383fd8ea2b7dc21493f8bac:${talos_version}
  features:
    kubePrism:
      enabled: true
      port: 7445
  # kubelet: mount ImageVolume volumes (K8s 1.33 alpha feature gate — needed
  # by CNPG's `spec.extensions` operand-extension mechanism, which mounts e.g.
  # vchord-scratch as a volume[].image). Default-on in K8s 1.35+; drop both
  # this and the apiServer gate below when the cluster reaches 1.35.
  kubelet:
    featureGates:
      ImageVolume: true
  network:
    # Native control-plane VIP: Talos networkd ARPs <vip_ip> on ens18 and floats
    # it across CP nodes via leader election (replaces kube-vip static pods).
    interfaces:
      - interface: ens18
        dhcp: true
        vip:
          ip: ${vip_ip}
  # No registry mirrors: Talos v1alpha1 RegistryMirrorConfig exposes only
  # `endpoints` + `config` (no `rewrite`), so Harbor's project-prefixed
  # proxy-cache layout (harbor.../v2/<project>/repo) can't be mapped from a
  # mirror endpoint — the path becomes harbor.../<project>/v2/... (404/text-html).
  # Nodes pull upstream directly. cp-0/cp-1 are proxy nodes (full WAN); cp-2
  # reaches quay/ghcr/registry.k8s.io directly and the factory.talos.dev
  # iscsi-tools installer is already cached on all nodes.
cluster:
  allowSchedulingOnControlPlanes: ${allow_scheduling}
  coreDNS:
    # coredns 版本由 Talos 打包决定（独立于 k8s_version），保持字面量、由
    # Renovate 经 registryAliases 查 registry.k8s.io 上游来追踪；kube-* 组件镜像
    # 与 k8s_version 同版，故直接插值（单一事实源，无漂移可能）。
    image: harbor.example.com:8443/k8s/coredns/coredns:v1.14.2
  apiServer:
    image: harbor.example.com:8443/k8s/kube-apiserver:${k8s_version}
    # API-server half of the ImageVolume gate (see machine.kubelet above):
    # without it the API server rejects pods carrying volumes[].image.
    featureGates:
      ImageVolume: true
    extraArgs:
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
      name: none # disable flannel; Cilium installed via inlineManifests below
  # Cilium is installed at bootstrap by Talos: a values ConfigMap + a one-shot
  # `cilium install` Job. kubeProxyReplacement=true; the API is reached via
  # kubePrism (localhost:7445) so Cilium doesn't depend on the VIP coming up.
  inlineManifests:
    - name: cilium-values
      contents: |
        ${indent(8, cilium_values)}
    - name: cilium-bootstrap
      contents: |
        ${indent(8, cilium_install)}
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
