machine:
  install:
    disk: ${install_disk}
    image: ghcr.io/siderolabs/installer:${talos_version}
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
  registries:
    # Pull through the local Harbor proxy-cache (harbor.example.com:8443) so the
    # no-proxy node (cp-2, router MAC-filtered WAN) doesn't need direct internet.
    # Harbor public proxy-cache projects: docker.io->dockerio, ghcr.io->ghcr,
    # registry.k8s.io->k8s, factory.talos.dev->talos. quay.io left direct
    # (no Harbor project for it; cilium pulls fine over WAN on proxy nodes).
    # tls.insecureSkipVerify: Harbor :8443 serves a self-signed cert.
    mirrors:
      docker.io:
        endpoints: ["https://harbor.example.com:8443/dockerio"]
      ghcr.io:
        endpoints: ["https://harbor.example.com:8443/ghcr"]
      registry.k8s.io:
        endpoints: ["https://harbor.example.com:8443/k8s"]
      factory.talos.dev:
        endpoints: ["https://harbor.example.com:8443/talos"]
    config:
      harbor.example.com:8443:
        tls:
          insecureSkipVerify: true
cluster:
  allowSchedulingOnControlPlanes: ${allow_scheduling}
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
