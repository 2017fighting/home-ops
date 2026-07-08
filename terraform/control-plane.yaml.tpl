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
