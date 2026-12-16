---
# Control-plane machine config patches — Talos 1.14 DOCUMENT format.
#
# WHY THIS FILE LOOKS LIKE THIS (ADR-0034, #274). Talos 1.13 split the monolithic
# v1alpha1 `machine:`/`cluster:` config into one DOCUMENT per subsystem, and
# talos provider 0.12 (the first with the v1.14 SDK, and the first that can
# decode `KubeCoreDNSConfig`) generates the base in that format. A patch that
# still uses the legacy paths therefore collides: the base already carries a
# `UnattendedInstallConfig`, a `KubeProxyConfig`, a `KubeFlannelCNIConfig`, and
# Talos refuses a config that sets both ("…is incompatible with v1alpha1 config
# (.machine.install)"). So every setting below is its own document, merged
# field-by-field into the matching base document; the two settings that must
# DISAPPEAR from the base (`KubeFlannelCNIConfig`, the control-plane taint) use
# `$patch: delete` — a strategic-merge `null` does not remove them.
#
# Field-for-field equivalence with the pre-migration live config was verified
# per node before the apply (install disk+image, kernel modules, node labels,
# addresses/VIP/DHCP, CRI fragment, kubePrism, kube-proxy, flannel, scheduling
# taint, OIDC authentication, time sync, registry mirror+auth); see #274.
#
# The base config still carries a legacy `MachineConfig` document for the parts
# Talos did not split (machine type, tokens, CAs, secrets, `features`), which is
# why nothing below repeats those.
apiVersion: v1alpha1
kind: UnattendedInstallConfig
installer:
  # Image Factory schematic = siderolabs/iscsi-tools extension (content-addressed
  # on the EXTENSION SET — version-independent; pick the tag per Talos release),
  # so freshly-built/rebuilt nodes have iscsiadm + iscsid for iSCSI storage
  # (pg-cluster on truenas-iscsi-retain). The schematic id is also the
  # `talos_schematic_id` terraform output. Existing nodes were upgraded to this
  # image via `talosctl upgrade`. cp-1 overrides this document with the nvidia
  # schematic (main.tf's nvidia_patch, applied later, so it wins).
  image: factory.talos.dev/installer/c9078f9419961640c712a8bf2bb9174933dfcf1da383fd8ea2b7dc21493f8bac:${talos_version}
provisioning:
  # Was `machine.install.disk`. The document expresses the target as a CEL
  # selector; `disk.dev_path` is the device path, which is what a PVE virtio
  # disk always is (/dev/sda here). `wipe: false` keeps the pre-split semantics:
  # a node whose disk already holds an install is NOT wiped by an apply.
  diskSelector:
    match: disk.dev_path == "${install_disk}"
  wipe: false
---
# Machine network, split three ways by 1.13: the link, its DHCP client, and the
# VIP. Order inside the file is irrelevant; the merge is per document.
apiVersion: v1alpha1
kind: LinkConfig
name: ens18
up: true
%{ if length(interface_addresses) > 0 ~}
# DHCP stays on (next document): the node keeps the address the router leases
# it. The address(es) below are ADDITIONAL — all three nodes carry one since
# ADR-0032 (its own direct-pool address, `.80`/`.81`/`.82`), and networkd
# configures both. That is the whole reason the pool address can live in the
# machine config instead of being a hand-added `ip addr add` that a rebuild
# erases (ADR-0032 D2).
addresses:
%{ for address in interface_addresses ~}
  - address: ${address}
%{ endfor ~}
%{ endif ~}
---
apiVersion: v1alpha1
kind: DHCPv4Config
name: ens18
---
# Upstream DNS. DECLARED HERE BECAUSE THE DHCP LEASE IS NOT TRUSTWORTHY: measured
# 2026-11-21 (the #319 window), the router handed the replaced CP nodes
# `1.1.1.1 8.8.8.8`, which this LAN cannot reach — the node's own dns-resolve-cache
# logged `dial udp 8.8.8.8:53: connect: network is unreachable`, `time.SyncController`
# could not resolve `ntp.aliyun.com`, kubelet sat in `Waiting for time sync`
# forever, and the API server never came up. Pure DHCP had worked since 2024
# because the router used to hand out `192.168.9.1`; the lease is not an invariant
# of this cluster, so the resolver is not either.
#
# One address, the LAN router, which is also the default gateway and the NTP
# ingress — deliberately NOT a public resolver, so a node can never prefer a DNS
# hop that the egress policy (ADR-0032) does not carry.
apiVersion: v1alpha1
kind: ResolverConfig
nameservers:
%{ for server in dns_servers ~}
  - address: ${server}
%{ endfor ~}
---
# Native control-plane VIP: Talos networkd ARPs <vip_ip> on ens18 and floats it
# across CP nodes via leader election (replaces kube-vip static pods).
apiVersion: v1alpha1
kind: Layer2VIPConfig
name: ${vip_ip}
link: ens18
---
# Spegel precondition (ADR-0027 C1): Talos's CRI base config discards unpacked
# layers, which would leave a node without the blobs its peers ask for — Spegel
# refuses to start against that setting. In 1.13 this stopped being a file under
# /etc (which Talos now refuses to let a user file manage: "user etc file
# cri/conf.d/20-customization.part is managed by Talos") and became this
# document, rendered into the same CRI fragment. Apply regenerates cri.toml and
# restarts containerd — running pods keep running (the shim is a separate
# process); the cost is content blobs staying on disk after unpack (~2x image
# footprint growth, 50 GB disks). Verified live after migration: cri.toml keeps
# `discard_unpacked_layers = false` and spegel-verify passes (the tf-apply gate
# runs it).
apiVersion: v1alpha1
kind: CRICustomizationConfig
name: spegel-unpacked-layers
content: |
  [plugins."io.containerd.cri.v1.images"]
    discard_unpacked_layers = false
---
# ── Audit log: silence the lease pollers (2026-12-09, #618) ───────────────────
#
# THE MEASUREMENT. `/var/log/audit/kube` on cp-1 holds 100 MiB files
# (`--audit-log-maxsize=100`, `--audit-log-maxbackup=10`), one rolling over every
# ~70 min, so the window saturates near 1 GiB. Parsing the last 40,000 events
# (46.3 MiB) by BYTES rather than by count:
#
#     lease polling (coordination.k8s.io/leases)   37.55 MiB   81.0%
#     health probes (/readyz,/healthz,/livez)       2.68 MiB    5.8%
#     watches                                       2.48 MiB    5.4%
#     everything else                               3.64 MiB    7.9%
#
# The top single offenders are all Cilium's per-Service L2 announcement leases —
# `cilium-l2announce-qbittorrent-private` 2,916 `get`, `l2announce-syncthing`
# 2,896, `l2announce-dns` 2,894, `l2announce-envoy-edge` 2,850, and
# `cilium-operator-resource-lock` 1,448 — each a `Metadata` event recording
# nothing anybody can act on. `system:serviceaccount:kube-system:cilium` alone is
# 23,609 of those 40,000 events.
#
# WHY THIS MATTERS ON THIS CLUSTER: `/var` is the 50 GB EPHEMERAL partition
# (`vm_disk_size`), and on 2026-12-09 cp-1 crossed `imagefs.available < 15%` and
# evicted pods (autosubs + three agent-swarm workers, #618). Image GC could not
# recover it — the space is containerd's content+overlay layers (26.2 of 42.8
# GiB), because `discard_unpacked_layers = false` above keeps BOTH the compressed
# blob and the unpacked layer, for Spegel. So this audit window is pure overhead
# on the same full disk, and it is the cheapest thing to stop writing: the rule
# below removes ~80% of the bytes with no semantic loss — a lease carries
# leader-election bookkeeping, never workload data.
#
# SCOPE IS DELIBERATELY NARROW: `level: None` on leases and NOTHING else. No
# `RequestResponse` anywhere (that would log request bodies), no `omitStages`
# (the stages are not the cost — the volume is). Health probes and watches stay:
# 11% combined, and they are the part a person actually reads when the API server
# misbehaves. Talos's default policy is a single `{level: Metadata}` and this
# document replaces it wholesale — the trailing `level: Metadata` is what keeps
# every other request logged exactly as before.
#
# ONLY ONE VARIABLE MOVES IN THIS COMMIT. `--audit-log-maxbackup` stays at
# Talos's 10, so the window ceiling does not change — what changes is how fast it
# fills. The next lever, if a week shows the window still saturating, is
# `audit-log-maxbackup: "5"` (a 500 MiB ceiling) via KubeAPIServerConfig.extraArgs
# as its own commit: shrinking both at once would leave no way to attribute the
# drop to either.
apiVersion: v1alpha1
kind: KubeAuditPolicyConfig
configuration:
  apiVersion: audit.k8s.io/v1
  kind: Policy
  rules:
    - level: None
      resources:
        - group: coordination.k8s.io
          resources: [leases]
    - level: Metadata
---
# KubePrism = node-local API load balancer. Was `machine.features.kubePrism`.
# 7445 is what the cilium HelmRelease's `k8sServicePort` and every kubelet point
# at, so this port is load-bearing.
apiVersion: v1alpha1
kind: KubePrismConfig
port: 7445
---
# kube-proxy OFF: Cilium runs kubeProxyReplacement=true (strict). This flag was
# historically MISSING — cilium-cli's install-time kube-proxy DS deletion masked
# the gap, until `talosctl upgrade-k8s` (2026-10-31) resurrected the DS from
# Talos's bundled manifests and it raced Cilium. Explicit beats deleted. Was
# `cluster.proxy.disabled`.
apiVersion: v1alpha1
kind: KubeProxyConfig
enabled: false
---
# Flannel OFF: Cilium is Flux-managed since 2026-10-31 (infrastructure/cilium
# HelmRelease — upgrade plan Task 0), NOT an inlineManifest here. Was
# `cluster.network.cni.name: none`. The 1.13 base always emits a
# KubeFlannelCNIConfig, so "no flannel" is expressed by DELETING that document —
# a strategic-merge null leaves it in place. This is the migration the Talos
# patch docs use as their own example.
#
# Fresh-cluster bootstrap note: with no CNI deployed by Talos, a
# terraform-from-scratch bootstrap must install Cilium manually BEFORE Flux can
# run any non-static pod (cilium's agent DS is hostNetwork, so it starts
# CNI-less):
#   helm upgrade --install cilium cilium/cilium --version 1.19.10 \
#     -n kube-system -f <values> --kubeconfig <(terraform ... kubeconfig)
# The old cilium-bootstrap inline Job would have re-run `cilium install`
# (v1.18.6) on every config re-apply and fought the Flux release — that is why
# it is gone.
apiVersion: v1alpha1
kind: KubeFlannelCNIConfig
$patch: delete
---
# The apiserver's OIDC wiring. Was `cluster.apiServer.extraArgs.oidc-*`: 1.13
# refuses those four flags and points here ("kube-apiserver extra argument
# \"oidc-issuer-url\" is not allowed: use KubeAuthenticationConfig"). This is
# Kubernetes' structured AuthenticationConfiguration with ONE jwt issuer:
#   url       = oidc-issuer-url
#   audiences = [oidc-client-id]        (the OIDC client "headlamp")
#   username.groups.claim = the old oidc-username-claim / oidc-groups-claim
# `prefix: ""` keeps the raw claim values, as the flags did (the flag form never
# prefixed either). The base document's `anonymous` block is preserved by the
# merge.
#
# THE ISSUER IS RAUTHY SINCE ADR-0084 (Casdoor under ADR-0077, Authelia before). `kubectl`
# users and headlamp learn identity from THIS document, so the switch is a
# Terraform change, not a merge: `mise run tf-apply` rolls the three apiservers
# and every token whose `iss` is still Authelia's is refused from then on —
# kubectl users re-login (headlamp's plugin on its own), and a session that was
# live during the roll gets one 401. `audiences: [headlamp]` is the client id,
# which did not change, so no other field moves. Reverting is one `tf-apply` of
# the previous value (git history of this file is the exact bytes).
apiVersion: v1alpha1
kind: KubeAuthenticationConfig
configuration:
  jwt:
    - issuer:
        # The Cluster Domain (CONTEXT.md, ADR-0082) — Terraform's templatefile interpolates it
        # from `var.cluster_domain`, which the gate reads out of the same SOPS ConfigMap Flux
        # does. The URL was a literal before; a literal here is what a fork forgot to change,
        # and the failure is silent until every kubectl user's token is refused (ADR-0077).
        url: https://idm.${cluster_domain}/auth/v1/
        audiences:
          - headlamp
      claimMappings:
        username:
          claim: email
          prefix: ""
        groups:
          claim: groups
          prefix: ""
%{ if allow_scheduling ~}
---
# Scheduling on the control planes. Was `cluster.allowSchedulingOnControlPlanes:
# true`; 1.13 turns it into the absence of the control-plane taint, and the
# taint must be DELETED from the base document rather than set to null — a
# strategic merge with `null` leaves the key in place (verified while migrating
# with `talosctl validate` + the rendered output, #274).
apiVersion: v1alpha1
kind: KubeNodeConfig
taints:
  node-role.kubernetes.io/control-plane:
    $patch: delete
%{ endif ~}
---
# Retire the Talos bootstrap coredns addon (ADR-0033 D1/D2, #272 stage 3, now that
# #274 made this template document-format and talos provider 0.12 can decode the
# kind). kube-dns is repo-owned since stage 2: the official coredns chart's
# deployment serves it and the repo-owned Service (pinned ClusterIP 10.96.0.10)
# selects those pods. Flipping this makes the bootstrap coredns
# Deployment/ConfigMap/ServiceAccount/RBAC leave Talos's bootstrap set, and
# Talos's inventory-backed SSA purges them.
#
# ORDER IS THE CONTRACT (ADR-0033 D2): deploy → repoint → VERIFY (done 2026-11-17)
# → flip. Because this rides the machine-config template, ANY tf-apply carries
# it — if the plan shows this document changing and stage 2 has not been verified,
# ABORT.
apiVersion: v1alpha1
kind: KubeCoreDNSConfig
enabled: false
---
# NTP time sync. Talos v1.13 dropped `machine.time`, so time servers live in
# their own TimeSyncConfig document. Primary ntp.aliyun.com + backup
# time1.cloud.tencent.com (different provider → real redundancy); both verified
# reachable from this LAN via `talosctl time --check` (2026-07-17).
# ntp.tuna.tsinghua.edu.cn and ntp.ntsc.ac.cn were tried and removed — both time
# out over UDP/123 here, as do cn.pool.ntp.org and ntp.tencent.com (only
# big-cloud-provider time hosts respond from this LAN).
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
