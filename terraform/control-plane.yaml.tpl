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
    image: harbor.example.com:8443/k8s/coredns/coredns:v1.14.2
  apiServer:
    image: harbor.example.com:8443/k8s/kube-apiserver:v1.33.3
    extraArgs:
      oidc-issuer-url: https://authelia.example.com
      oidc-client-id: headlamp
      oidc-username-claim: email
      oidc-groups-claim: groups
  controllerManager:
    image: harbor.example.com:8443/k8s/kube-controller-manager:v1.33.3
  scheduler:
    image: harbor.example.com:8443/k8s/kube-scheduler:v1.33.3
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
