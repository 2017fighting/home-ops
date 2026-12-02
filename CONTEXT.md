# k3s → Talos Cluster Rebuild

The design language for rebuilding the homelab Kubernetes cluster from bare-metal k3s onto a new Talos Linux + Cilium + Gateway API stack. This glossary pins canonical terms so "node" and the storage model each mean one thing across the design record (ADRs in `docs/adr/`). Implementation lives in the ADRs, not here.

## Meta

**Rebuild (重构)**: The project of replacing the current bare-metal k3s cluster with the new Talos cluster. _Avoid_: "k3s refactoring" — the new cluster is upstream k8s on Talos, not k3s; nothing is being refactored, it's a rebuild.

## Cluster topology

**Node**: A single Talos VM in the new cluster (three total: 192.168.9.10/11/12). The unit of scheduling and failure. _Avoid_: server / agent (k3s terms that no longer apply), "machine" (Talos's own word for its config object — keep distinct).

**Guest Freeze**: A guest-kernel-level hang that presents from the cluster side as the Node going `NotReady` — every API surface of the Node dead (`:6443`, `:10250`, `:2379`, `:50000`) while the hypervisor still reports the VM "running": QEMU is executing; the guest inside it is not. It is not a Kubernetes or Talos fault and no in-cluster lever reaches it — kubelet, apid and etcd are all inside the frozen guest — so a hypervisor-level reset (`qm stop` + `start`) is the only recovery (~40 s to Ready, drilled 2026-11-17). The #175 instance read, from the host, as disk reads pinned exactly at the read cap with writes, network and all but one vCPU at zero: the host swapping guest pages onto the single NVMe every VM image shares, while `iothread=0` coupled the stalled queue to vCPU execution. Its preconditions are host-level — the committed-memory ledger and the block-layer choices — which is why they are documented beside the runbook, not here. _Avoid_: reading it as a Talos/k8s problem and restarting services inside a guest that cannot execute them (`talosctl restart kubelet` wedges the service in `Failed`, ADR-0033); treating the `Terminating`/`Unknown` pods it leaves behind as damage to repair by hand (they clear on rejoin); diagnosing it from the cluster alone — the telling signals (read pinned at the cap, net 0) are hypervisor-side.

Implementation: [`docs/hypervisor.md`](docs/hypervisor.md) — host-capacity invariants, block-layer rationale, the #175 evidence table, recovery runbook; the declarations live in `terraform/main.tf` (#275). Nothing watches for the shape any more: the hypervisor-side watchdog that pushed `pve_guest_*` into VMSingle was retired on 2026-11-30 (ADR-0049), so a Guest Freeze is noticed by its symptoms — a Node `NotReady` with pods `Terminating`/`Unknown` and nothing in-cluster explaining it — and confirmed from the host by the signals above.

**Retired: Workload Profile** (2026-11-12, #217 — the term, all three values, the node labels, the whole pipeline). A scheduling vocabulary assigned to Nodes via labels, dismantled in three steps: `no-proxy` went first (#199) — it was never a scheduling idea but the *egress* mechanism wearing a profile's clothes (`nodeSelector proxy=false` plus a `proxy=false:NoSchedule` taint pinned the media apps to the one machine the router MAC-filtered for direct internet; ADR-0024 moved that judgement into the router, ADR-0025 into the CNI **Egress Identity**, and inbound stopped depending on the machine too — **Egress VIP**; deleting it made a reschedule stop being data loss, which is why qbt's config moved off cp-2's disk onto a **Per-app dataset**). Then `proxy` (after #199 every node carried `proxy: "true"`, so its selector matched everything — a no-op spelling of "any node"), and finally `gpu` (a duplicate of the `nvidia.com/gpu` resource limit that already hard-pins GPU apps to the only node with the device plugin). The delivery pipeline went with it: the registry `profile` field, the `<app>-workload-profile` ConfigMap, 35 `valuesFrom` refs, the selectors in redis/monitoring/descheduler, the L2 policy's label selector, and the Terraform `proxy` node label. Scheduling is now expressed where it is felt — **resource limits** — and nothing else; `deps: gpu-operator` is how a row says it uses the GPU. (The `gpu: "true"` node label from the nvidia schematic stays as node documentation, nothing more; cp-1's Tesla P4 still has its runbook: [`docs/gpu.md`](docs/gpu.md).) _Avoid_: resurrecting a profile/label vocabulary to express "must run on machine X" — the resource request is the pin; "no-proxy app", "proxy node" (the retired pins); "node type," "role" (overloaded with Kubernetes Role).

Implementation history: delivered first by three kustomize components (retired 2026-08-31 — components take no inputs, so membership lived scattered across 25 kustomization files; two apps had already drifted), then by the registry `profile` field rendering a `<app>-workload-profile` ConfigMap consumed via `valuesFrom` (retired 2026-11-12, #217). A registry row naming `profile` now fails lint.

**Retired: GPU Form / CPU Form / Availability Verdict / Runtime Mode Object** (2026-11-22, ADR-0039 — the terms and the whole mechanism, landed 2026-11-17 and withdrawn five days later). The **GPU Form** was the half of a GPU app's two mutually exclusive value bodies that requested `nvidia.com/gpu` (so it ran only on the one node that could satisfy it), its sibling the **CPU Form** was the same app with the request absent, the **Availability Verdict** was the one sentence — `Ready` ∧ `allocatable[nvidia.com/gpu] > 0` ∧ not cordoned ∧ no blocking taint ∧ the latest CUDA canary succeeded — answering whether a GPU pod could run *and* do work, and the **Runtime Mode Object** (the singular `<app>-gpu-mode` ConfigMap) was the one object a running program wrote. `infrastructure/gpu-mode/` selected a form from the verdict through a debounce, published five gauges and three alertnames, and force-deleted app pods wedged on a `NotReady` node.

It was retired for the premise it was built on, not a defect in it: a CPU form needs room the cluster does not have. With cp-1 gone, cp-0 and cp-2 sat at 97 % of their memory *requests*, so the form the writer picked had nowhere to run — the switch could only trade one failure (both apps `Pending` on a dead GPU node) for another (both apps `Pending` on memory). The GPU request is inline `spec.values` again in `apps/jellyfin/helmrelease.yaml` and `apps/immich/helmrelease.yaml`; a GPU outage means those two pods are `Pending` until cp-1 returns. What survives elsewhere: `strategy: Recreate` on both controllers (the RWO PVCs, a scheduling fact that outlived the seam) and gpu-operator's DCGM exporter. What went with it: the only device liveness proof (the CUDA canary), so `allocatable` is again the sole signal — the number that lies during a **Guest Freeze** — and `docs/gpu.md` "Healthy state" is how a human checks it now. _Avoid_: re-adding any of the four terms while the premise holds (one GPU, one machine, no spare memory); reading the deletion as "GPU apps are no longer GPU apps" (the `nvidia.com/gpu` request is still the pin, inline, and `deps: gpu-operator` is still how a row says so); citing ADR-0035 as live — it stays as history under `Status: Superseded`.

## Egress

**Proxied Egress**: Traffic that leaves the home line through the router's proxy stack (on the port
whitelist), so whatever receives it sees the VPS address rather than the home WAN address. It is a property
of the *path*, not of a machine: since #198 removed the router's MAC row and ADR-0025 moved the judgement
into the CNI, every node's own traffic — kubelet and containerd image pulls included — is proxied unless a
pod carries an **Egress Identity**. _Avoid_: "has WAN" / "no WAN" (every node has a way out; the question
is only whether it is proxied — the misreading that built a registry, ADR-0026), "proxy node" (a retired
Workload Profile value, and never a per-node fact after #198).

**Direct Egress**: Traffic that leaves from the home WAN address itself — what a PT tracker announce or
hath's RPC channel has to be seen as. Since ADR-0025 it is acquired by a pod's **Egress Identity** and by
nothing else — not by a schedule pin, not by the router; since ADR-0032 which pool address it leaves from
follows from placement, and that address dies with its node. The one *operator-side* trap is that
its absence is silent — see **Egress Gateway**'s failure mode. _Avoid_: "the no-proxy node" (that was
cp-2 under ADR-0024's MAC row, deleted), "direct internet" as a property of a machine, "unproxied" as a
synonym for "working" (a proxied pull that works is the normal case; see ADR-0026).

Implementation: `infrastructure/egress-gateway/egress-gateway-policy.yaml` (the label and one policy per
node), the canary in `apps/egress-canary/` (`egress_canary_exit_is_direct`), and the one router rule that
makes directness real (`sip(<pool>) -> direct`, over the pool declared as `egress_pool` in
`terraform/variables.tf`), which lives outside this repo. That declaration is the one statement of the
pool's bounds: `scripts/lint.py` check 17 asserts every `egress_ip` is inside it, that no two nodes
declare one address, that the table has not outgrown it, and that it stays clear of the Cilium LB pool.

**Egress Identity**: The label a workload carries to say "my outbound traffic must leave from the home
line": `home-ops.example.com/egress: direct` on the pod. It is the whole interface — Cilium's
`CiliumEgressGatewayPolicy` selects it cluster-wide, so adding a direct-egress workload is a value in
its own HelmRelease, not a row in any list. This replaced ADR-0024's derived
`(source ∈ set) ∧ (destination ∈ derived list)` judgement; the trap that made the old shape necessary
(identity does not survive the hop — a `hostNetwork` pod is its node IP, a normal pod is the node IP
after masquerade) is also why **`hostNetwork` pods can never be direct**: the policy selects Cilium
endpoints, and a `hostNetwork` pod has none. _Avoid_: "no-proxy app" (that was the node pin),
"whitelist" (nothing is enumerated).

Implementation: `infrastructure/egress-gateway/egress-gateway-policy.yaml` (its own build root — the
CRD is installed by the `cilium` HelmRelease, and kustomize-controller dry-runs a whole Kustomization
before applying any of it), `egressGateway.enabled` + `bpf.masquerade` in
`infrastructure/cilium/helmrelease.yaml`, and the label itself in each app's `defaultPodOptions.labels`.

**Egress Gateway**: The node whose pool address a gated flow is SNATed to — and since ADR-0032 that is
**always the node the pod is on**: `.80`/`.81`/`.82` on `home-cp-0`/`home-cp-1`/`home-cp-2`, each a static
address in the Talos machine config (`terraform/variables.tf`), deliberately outside the router's DHCP pool
and outside the Cilium LB pool. The router therefore sees one source address per node and needs one rule for
the whole pool. There is no gateway *role* to elect, re-point or fail over, and a rebuilt node cannot come
back with the wrong one. The failure mode is unchanged in kind and now confined to one node: gated pods whose
address is missing (a rebuilt node without its `egress_ip`, a policy typo) are **dropped**, not proxied —
and pods on the other nodes do not notice at all. _Avoid_: "the gateway node" (singular, the ADR-0025 shape),
"the no-proxy node" (that is cp-2, a different thing), "the VIP" (these are node addresses, not pool
addresses — a floating pool address would need the option ADR-0032 rejected, not a VIP ownership row).

Implementation: per-node `egress_ip` in the Terraform node table rendered into `ens18`; one
`CiliumEgressGatewayPolicy` per node selected by `kubernetes.io/hostname`; the canary + alerts in
`apps/egress-canary/` (`egress_canary_exit_is_direct`, `EgressCanaryNotDirect` / `EgressCanaryBlind` /
the no-egress probe rule).

**Egress Model**: The named reading of direct egress across `terraform/variables.tf` (`cluster_name`,
`egress_pool`, `nodes`) and `infrastructure/egress-gateway/`'s `CiliumEgressGatewayPolicy` documents —
checking pool CIDR validity, Cilium LB pool disjointness, per-node address bounds, single-node policy
selectors, and bidirectional node-table↔policy agreement without coupling to check 13's `/24` prefix.
Pure inputs in (`diagnose(tf_text, policy_files, lb_ranges, *, paths=...)`) and self-formatted
diagnostic messages out, with no `Snapshot` and no `Finding` — check 17 in `scripts/checks/storage_vip.py`
supplies repo path labels via `EgressPaths` and wraps the messages into findings. _Avoid_: calling it
"check 17" (check 17 owns the `Snapshot` read; the model has no opinion about `Snapshot` or disk).

Implementation: `scripts/egressmodel.py`; its contract suite is `scripts/tests/test_egressmodel.py`
(stage `validate:test-egressmodel`), its only caller check 17 (`egress`) in `scripts/checks/storage_vip.py`, and
its HCL reader `scripts/tfread.py`.

**Egress VIP**: A Cilium LB address that makes an app's *inbound* independent of the node it runs on —
`.70` for qBittorrent's fixed BT port, `.71` for hath's client port. A redirect on the router forwards a
**constant Bind Port** to the VIP, and the STUN-discovered **Public Port** is only what the app
announces: the two numbers are unrelated (measured 27257 → 38698), and only the first is ever matched
on. Declared once in `infrastructure/cilium/ippool.yaml` (ADR-0010's ownership table). _Avoid_: pointing
a redirect at a node address — that is exactly the coupling this removed; and "the router forwards the
public port" (ADR-0044 corrects that reading: the public port never appears in any rule).

**Punch**: The carrier mapping that makes one app's fixed port reachable from the internet through the
CGNAT — held open by a `natmap` process on the router, discovered with STUN, and declared as a `Punch`
object (ADR-0044). It is state on three parties that never share a transaction: the carrier's mapping,
the router's fullcone NAT plus its redirect, and the app's announcement. The router agent reconciles the
middle one from the declared object; the carrier is the part nothing can command. _Avoid_: "port
forward" (that names only the router's half), "the natmap instance" (natmap is the tool that holds the
Punch), treating the Public Port as part of the declaration (it is discovered, not chosen).

Implementation: `Punch` CR in the app's own dir (`apps/<app>/punch.yaml`) reconciled by
`punch-controller` (`infrastructure/punch/`), executed by `punchd` on the router, delivered to the app as
a `<name>-punch` ConfigMap read from a mounted file — the **Punch File** is the contract, and its
absence is what a **Halted** app reacts to (ADR-0045).

**Punch Origin**: The LAN-side tuple — `(the router's WAN identity, Bind Port)` — that the router's
fullcone NAT uses as its mapping key, and therefore the tuple that must not change under a live Punch.
On the router it is stable by construction, which is why the Punch lives there: a pod **cannot** own a
Punch Origin, because Cilium's egress-gateway SNAT rewrites the source port (measured 27280 → 51674,
27281 → 60916) and the rewritten port — the one a redirect would have to match — is unknowable inside
the cluster. _Avoid_: treating the Public Port as the punch's identity (it is the carrier's choice and it
moves), calling the sweep of a reschedule "a port change" (with a router-side Punch there is no sweep).

**Bind Port**: The local port a `natmap` process holds for one app — declared in the `Punch` object,
preserved by the router's fullcone NAT as its WAN-side port, and matched on by the redirect. It is NOT
the app's listen port: the redirect remaps it onto 6881 (qBittorrent) / 44388 (hath). One per Punch, and
the only port number that is ever chosen. _Avoid_: "listen port" (the app's own), "internal port"
(ambiguous — natmap's JSON field `inner_port` is this Bind Port while `port` is the **Public Port**).

**Public Port**: The port the carrier's CGNAT assigned to a Punch — the one number an app must announce
(qBittorrent's `announce_port`, hath's settings page) and the one number nothing can predict or choose:
measured 27257 → 38698 and 44388 → 38697 on the same link, allocated independently of the Bind Port.
_Avoid_: using it in a redirect (no rule ever sees it), calling it the app's listen port, assuming a
port-preserving carrier (this link is not one).

**Punch File**: The one document a Punch publishes to its app — the `punch.json` key of the mounted
`<name>-punch` ConfigMap, carrying `{ip, port, inner_port, protocol}`. Its presence is the punch's
declaration and its absence means the punch is `down`; it is not a heartbeat, so an old file says
nothing. _Avoid_: reading it as liveness (only absence speaks), calling it an endpoint, treating the
ConfigMap (what the controller writes) and the file (what the app reads) as the same thing.

**Halted**: An app that a `down` Punch leaves deliberately out of service while it keeps watching for
one — hath suspends its client with the tracker rather than leave a port registered that nothing
forwards to, and re-registers when the Punch returns (ADR-0045). Not a crash, not a restart, and not
an empty state: the process keeps running and keeps reading the Punch File. _Avoid_: "down" (that is
the Punch's state; the client is its consequence), "stopped"/"crashed", "paused" (the RPC is
`client_suspend`; the state is **Halted**).

**Port Whitelist**: The router's `proxy_dport` set (tcp 21,22,80,110,143,194,443,465,853,993,995,8080,8443
+ udp 123,443,8443): only those destination ports are ever routed through the proxy core, which is *why* BT peers were
never at risk even while the egress judgement was wrong. Untouched by ADR-0025; widening it re-creates
that risk for every LAN client. Since the honk migration (2026-11-14) the set is expressed natively as the router's
first honk routing rules (`/etc/honk/config.dae`, `!dport(…) -> direct` — out-of-band router config, mirrored in the
`honk-router-eval` repo, not in this one). _Avoid_: confusing it with the egress judgement (it was never the mechanism).

**Exemption List (豁免名单)**: The account-level Cloudflare IP list `my_vps`, referenced by name from the zone's WAF (`ip.src in $my_vps`) and now from the **Enroll Gate** — the sources that skip the challenge. Since ADR-0047 it holds **two declared partitions with different owners**: the *own-IP* partition (comment = a registry node name or an `extras` inline comment), reconciled whole by `rules-dat` + `mihomo-headless-worker`'s `sync-ips`, which keeps the set equal to `self-vps`; and the *enrolled* partition (comment = `enroll:<user>|<expiry>`), written by the enrollment app and pruned by it. Ownership is the comment prefix and it is the only thing that says who may delete an item — `sync-ips` skips `enroll:` items, the prune job touches nothing else, and an address present in both loses its enrolled item. Deliberately **one** list: the Free plan has one custom list, and both consumers want the same answer about the same address. Unowned by Terraform on purpose — the list is another repo's projection. _Avoid_: "the whitelist" / "IP 白名单" (a WAF allowlist is this list's *effect*, not its name; `rules-dat`'s GLOSSARY already retires the word), reading it as the router's **Port Whitelist** (unrelated: that one judges destination ports), and calling it `$my_vps` when the *enrolled* partition is meant.

Implementation: the list itself is dashboard-side and referenced by name (`terraform/cloudflare/waf.tf`), which is why a rename there fails the next apply loudly instead of quietly dropping the exemption; the enrolled partition's writer and reader are ADR-0047's.

**Retired: Registry** (2026-11-12, ADR-0026 — the three terms `Registry Mirror`, `Registry Host (zot)` and `Registry Host Config` went with it): the LAN pull-through cache — a zot app on the NAS, its hostname and prefix taxonomy recorded in ADR-0026 — that every pod image was rewritten onto at admission while seven system images were pinned to it in the Talos machine config. It is gone, and images are written with their upstream names in git and pulled from upstream — no rewrite at admission, no mirror endpoint in the machine config, no app on the NAS. The claim it rested on ("nodes cannot pull upstreams") was never measured, and the two properties it conflated are the two terms above — **Proxied Egress** and **Direct Egress**; speed, the day it is wanted, comes from peer distribution (**Peer Distribution**, ADR-0027), not from a second image source. _Avoid_: "the registry" as a bare noun (the Flux **App Registry** keeps that name — this was the image registry), "harbor proxy" as a noun for the retired prefix layout, reintroducing a LAN mirror "for speed" (ADR-0026's first trap).

Implementation: nothing links to it any more — not one declaration in git, not one app on the NAS; the pre-upgrade check that survived the retirement is `mise run verify-images` (read-only since #223, ADR-0026 D3), and the decision, the measurement that killed the registry and the tombstone gate's own retirement live in ADR-0026.

**Peer Distribution**: nodes serving each other the container images they already hold, so the second and third node to pull the same tag fetch it over the LAN instead of the WAN. A cache of convenience, not an image source: a mirror miss falls back to upstream, which is what makes it safe where the retired **Registry** was a SPOF. Pod images only — the system/boot set (etcd, kubelet, installers) lives outside the namespace it watches and stays WAN-only. _Avoid_: "the mirror" as a noun for this (the retired vocabulary used it for a whole registry; here the word belongs to containerd's per-host config — rendered by Talos from machine config since ADR-0027 D6, because the controller that owns that directory deletes anything it did not generate (Spegel wrote it until 2026-11-13; see the addendum)), calling it a registry or a cache server (it serves what nodes already hold; it stores nothing of its own).

Implementation: `infrastructure/spegel/` (DaemonSet, ADR-0027) + the machine-config precondition (`discard_unpacked_layers = false`, without which it refuses to start).

**Node Registry Credential**: the containerd identity a NODE presents to one registry endpoint (Talos `RegistryAuthConfig`, ADR-0029) — one credential per registry per node, applied by the runtime to every pull for that endpoint, whether the puller is the kubelet or a pod. It is not a per-workload secret and must not be spelled as one: `imagePullSecrets` authenticates one pod's pull and is blind to the path that usually serves the image, since **Peer Distribution** answers mirror requests without credentials. What it buys is reachability (a private package becomes pullable with no manifest change anywhere) and what it costs is that "private" is then a fact about the cluster's outside, not its inside. _Avoid_: calling it a pull secret (that is the per-pod mechanism ADR-0027 D1 forbids), "registry auth" as a bare noun, and reaching for it to put a private image on the boot path (ADR-0026's single WAN dependency is deliberate).

Implementation: the `RegistryAuthConfig` documents in `terraform/control-plane.yaml.tpl` (applied per node via `mise run tf-apply`), with the token in `terraform/registry-credentials.sops.yaml` decrypted into that process only.

## GitOps registration

**App Registry**: The single list of registered apps — one row of facts per app (name, path, edge, deps, optional `extraNsLabels` for privileged namespaces; the field set is the **Row Schema**) — from which every app's Namespace and Kustomization are rendered through one shared reconciliation template, in that order (`spec.steps`: namespace → app — the namespace must exist before the app's build applies into it, which is why a first deploy needs no manual unblock). The registration interface for `apps/*`: adding an app means adding a row. _Avoid_: "app list," "kustomization index"; and calling `main.yaml` the app registry — the infra pivot lives in `clusters/home/infra-pivot.yaml` (CONTEXT.md "Infra Pivot"), untouched by app adds.

Implementation: `clusters/home/app-registry.yaml` — a flux-operator ResourceSet whose `inputs` are the rows; decryption is configured unconditionally in the template (a no-op for apps with no SOPS files). A row's `deps` is the only thing that orders a deploy (it renders into `spec.dependsOn`), so the registrations of BOTH ResourceSets must form one DAG — `scripts/lint.py` check 4d walks the merge, because a loop can run app → infra → app while neither list is cyclic alone, and names it as a path (`a → b → a`).

**Infra Pivot**: The infrastructure reconciliation chain — the App Registry's infra-side twin. One input row per infra Kustomization (name, path, deps, plus only the true variance: source / timeout / wait / edge — `edge` only on a row that owns a route, the same field the App Registry rows carry), rendered through one shared template that owns the constants — interval, retryInterval, timeout default, prune, wait default, and SOPS decryption rendered unconditionally. _Avoid_: "main.yaml" (the retired hand-written block list); mixing apps into the pivot (apps register in the App Registry, never here).

Implementation: `clusters/home/infra-pivot.yaml` — a flux-operator ResourceSet (registry twin). Rendered Kustomizations carry BOTH prune-disabled markers (`kustomize.toolkit.fluxcd.io/prune` for kustomize-controller, `fluxcd.controlplane.io/prune` for the operator's own GC); row removal = `flux delete kustomization <name> -n flux-system` FIRST (the KS deletion finalizer prunes that component's objects deliberately — too destructive for row-driven GC), then drop the row.

**Row Schema**: The typed registration interface of ONE ResourceSet — the keys a row may
carry, their types, and their defaults — stated as data and compared against the template
that renders the row, so the two cannot drift. The two registration ResourceSets share one
field vocabulary (`name`, `path`, `edge`, `deps`, `extraNsLabels`, `source`, `timeout`,
`wait`) and differ only in which fields their own template reads: a field the template
ignores is a finding, not a silent no-op, and a bad value fails wherever the row lives.
Requiredness is derived rather than declared — a field the template reads with no `dig`
default is one the operator's `missingkey=error` render cannot do without. _Avoid_: "row
type" / "config schema" (a row is a registration, not a config entry — the template, not
the row, owns the constants), and validating rows per ResourceSet in separate code (the
one place a field WAS validated for App Registry rows only is how the pivot's `edge`
could be misspelled with the gate green, #331).

Implementation: `ROW_FIELDS` + `SCHEMAS` in `scripts/checks/registration.py` (lint check 1b), compared
against each ResourceSet's own `spec.steps` / `spec.resources`.

**Version Signal**: The thing that tells a reader — or a bot — that a pinned version has fallen behind upstream. Every pin in this repo is one of two shapes, and neither carries its signal by nature: a **chart pin** (`ref.tag` on an `OCIRepository`, or `chart.spec.version` on a `HelmRelease`) or an **image pin** (a tag or digest in a HelmRelease's values, a vendored manifest, a Kustomization `images:` override). A pin is **watched** only if some updater reads the file it lives in; unwatched, it does not merely age — it ages *silently*, because nothing fails and the dashboard has no empty row to notice. _Avoid_: "auto-update" (an updater proposes a PR; a human merges), and "Renovate-covered" as a synonym for "pinned" — coverage is per manager and per file pattern, and is checked against the dashboard's *Detected Dependencies*, never inferred from the manifest being declared.

Implementation: each shape has its own manager and file patterns — `flux` for chart pins and the `infrastructure/sources/` repositories (its default pattern is `gotk-components.y(a)ml` alone, so a Flux manifest outside that name is invisible until listed), `helm-values` / `kustomize` / `docker`-datasource regex managers for image pins. The outage this word exists to prevent is ADR-0017's; the chart-pin instance is #232.

## Storage

**Hardlink Substrate**: The single shared `data/media` ZFS dataset that the media pipeline's apps (qbittorrent-private + jellyfin + moviepilot + autosubs + neokikoeru + oh-my-mdc + qui) must co-mount so cross-app hardlinks work. Hardlinks cannot cross ZFS datasets, so this dataset is deliberately _not_ split per app. (See ADR-0001.) _Avoid_: "media volume," "media share."

Implementation: `clusters/home/hardlink-substrate.yaml` — a flux-operator ResourceSet whose `inputs` are the membership rows (one per media app); the NFS facts and the PV+PVC pair template live once in the shared template, each rendered object carrying BOTH prune-disabled markers (the operator's GC honors only its own key). Membership ≠ registration: an app can exist without mounting media.

**Per-app dataset**: A ZFS dataset provisioned by fenio/k8s-truenas for one app's isolated state (config / db / cache); individually snapshotted and quota'd. _Avoid_: shared subdir.

**Shared dataset**: A ZFS dataset mounted by multiple apps via a static NFS PersistentVolume — used only where a data relationship (hardlinks, a common library) requires a single filesystem. The Hardlink Substrate is the case in point. _Avoid_: "common volume" (vague).

**Recovery point**: A stored artifact from which the shared `pg-cluster` can be reconstructed — today exactly one kind, a `truenas-csi` VolumeSnapshot of the cluster's iSCSI volume, pointed at by the `Backup` CR that produced it. It is a _k8s-state_ asset, not a ZFS asset: the TrueNAS snapshot alone is not addressable, because `VolumeSnapshotContent` cannot be a recovery source (`bootstrap.recovery` accepts only `VolumeSnapshot` and `PersistentVolumeClaim`). A recovery point recovers **to its own instant** — there is no rewind to an arbitrary earlier moment, because the `volumeSnapshot` path has no WAL archive to replay. _Avoid_: "backup" unqualified (a recovery point is one possible backup artifact, and the `Backup` CR is the object that owns it); "snapshot" alone (TrueNAS-side ZFS snapshots exist independently and are a different, host-level thing — see **Host snapshot task**).

Implementation: `infrastructure/database/cnpg-cluster/cluster.yaml` (`spec.backup.volumeSnapshot`, `snapshotOwnerReference: backup`) + `scheduled-backup.yaml`. **Ownership is the load-bearing field**: `cluster` makes every recovery point a descendant of the `Cluster`, so deleting or replacing that CR destroys them (it did, on 2026-07-11 — 22 of them), and the `VolumeSnapshotClass`'s `Retain` does not prevent it. Freshness is asserted by `VMRule/cnpg-backup` against `cnpg_collector_last_available_backup_timestamp`, scraped by `VMPodScrape/database/cnpg-pg-cluster`. (See ADR-0013; ADR-0012 is superseded.)

**Host snapshot task**: A TrueNAS `pool.snapshottask` entry — a periodic ZFS snapshot taken by the NAS itself, independent of k8s and invisible to it (`nova/data` daily/8-day retention; `nova/important/app` is configured daily/14-day but was **disabled** as of 2026-11-04, so nothing under it is snapshotted today). Distinct from a **Recovery point**: a Host snapshot task is storage-layer durability that no manifest declares and no alert watches, whereas a Recovery point is a cluster object with an owner and a freshness metric. The `nova/data` task silently covers the cnpg iSCSI volume as a side effect of the pool layout. _Avoid_: conflating the two, or assuming a Host snapshot task can be restored from through the API — recovering one needs a hand-built `VolumeSnapshotContent` with an explicit `snapshotHandle` to adopt the ZFS snapshot back into k8s (verified possible; `VolumeSnapshotContent` adheres to the "static" convention and bypasses the 60s CSI `CreateSnapshot` deadline entirely).

**Vendored Component**: An upstream component this repo installs by _copying_ upstream's install manifest into a build root and pinning its image by release tag, rather than consuming a chart. The copy carries a list of local deviations re-applied on every re-vendor, and that list is the contract — a deviation upstream adopts gets deleted, not carried forward. Its tag is the only version signal, so it ages silently wherever Renovate cannot see the file it lives in. _Avoid_: "vendored" as a synonym for "pinned" (the deviation list is the distinguishing part); "fork" (nothing is forked upstream — the deviations are re-applied locally).

Implementation: today exactly one — `truenas-csi`, the CSI driver behind every PersistentVolume in the cluster, vendored under `infrastructure/storage/` (provenance and the seven deviations live in that dir's `kustomization.yaml`). The decision, and the outage that missing version signal produced, are ADR-0017.

## Edge ingress

**Edge Gate**: The Cloudflare Access layer on the cluster's public names — the cluster's *authentication* boundary, answering exactly one question: "is this a person whose account exists in lldap?" It answers it by federating to Authelia over generic OIDC (Authelia is its only IdP, lldap its only account store), with ONE application per `gated`/`sso` tunnel hostname, derived from the App Registry — never a hand-written list. Names published on Cloudflare itself (workers/Pages/R2 custom domains, the apex) are **open by construction**: they have no row, no application, and need none (ADR-0020's status note — the retired wildcard gate also caught them, and nothing in this repo could bypass them). Authentication only: which app a person may enter is **Ext Auth**'s call. The LAN path never touches it (Cluster DNS → Edge VIP → the edge). _Avoid_: reading it as authorization; "Cloudflare Access" when the in-cluster Authelia portal is meant; describing it as a second user store (there is one — lldap); assuming a non-tunnel name inherits the Edge Gate (it cannot — there is no row to derive an application from).

Implementation: `terraform/cloudflare/` (ADR-0020) — `cloudflare_zero_trust_access_identity_provider` (type `oidc` → authelia), one `cloudflare_zero_trust_access_application` per `gated`/`sso` route hostname (`local.gated_hosts`), each with a single `login_method` policy, `auto_redirect_to_identity`, 24h session. No wildcard and no bypass applications (retired 2026-10-30 — a wildcard gate also gated Cloudflare-edge names the repo cannot classify; see ADR-0020's status note). The IdP's own host (`authelia.example.com`, `native`) has no application, keeping it reachable before any session exists. Deliberately OUTSIDE Flux: the edge is not self-healed, and drift shows up only in `terraform plan`.

**Gate Class**: The row field (`edge:`, either ResourceSet) deciding which of the two gates a name passes through — `gated` (Edge Gate + Ext Auth; the app has no SSO of its own), `sso` (Edge Gate only; the app either *is* an Authelia OIDC client and logs in on its own, or is a no-auth utility surface — speedtest, whoami — whose public path still authenticates at the Edge Gate while the LAN path arrives direct, nothing left to gate inside), `native` (neither; a human-facing app whose own clients cannot speak browser auth — a TV Jellyfin client, a mobile Bitwarden app — so its own login is the only real gate), `machine` (neither; no human at all — flux-webhook — a token in the URL is the credential). `native` and `machine` are mechanically identical on purpose: they differ only in whether somebody signs in, which is what decides if the app needs lldap-backed credentials (jellyfin: the Jellyfin LDAP plugin against `lldap.lldap.svc:3890`). The field belongs to a row that owns an HTTPRoute — an App Registry row, or an infra-pivot row like `monitoring`/`flux-webhook` (check 18 files a route-bearing pivot row with no class, because Terraform reads both registries' rows into one `gate_class` map); a **non-HTTP tunnel origin** — an SSH port published through the tunnel (`router-ssh`, the router's dropbear) — has no row and no route, so it joins both surfaces explicitly (`extra_gated_hosts` / `extra_bypass_hosts` in `terraform/cloudflare/locals.tf`): the one legitimate case of a name that is Edge-Gated _and_ WAF-exempt, because its client (`cloudflared access`) has no browser to solve the geo challenge yet still logs in through the Edge Gate. _Avoid_: "public/private" (that is publication — the tunnel ingresses every name), "auth type" (vague), and assuming a new app needs both gates (most need one, and the ones that need none need a reason).

The field's four consequences, stated once (the **Gate Class Table**, `scripts/gateclass.py`):

| class | ext-auth | access app | waf skip | egress |
| --- | --- | --- | --- | --- |
| `gated` | none | yes | no | none |
| `sso` | bypass | yes | no | none |
| `native` | bypass | no | yes | enroll? |
| `machine` | bypass | no | yes | none |

`egress` is the one column that is not a gate in front of the class but a permission ON the row: it says whether `enroll: true` may appear there at all (ADR-0047 D9 — see **Egress Enrollment**). `native` and `machine` agree on the three gate columns and disagree here, which is where "a human differs" finally became a cell instead of a sentence.

Every column is someone's file: `ext-auth` is the bypass rule in `apps/authelia/configmap.yaml`, `access app` and `waf skip` are what `terraform/cloudflare/locals.tf` derives, and `egress` is the row field the same file derives the enrollment set from (`local.enrolled_hosts`) — enforced by check 1b's row-field rule, which rejects `enroll: true` on any class whose cell says `none`. `gated` and `sso` differ in ONE cell — that is the distinction neither file could state before the table existed, and it is the reason `gated`'s name has no bypass rule while `sso`'s does.

Implementation: `edge:` on the row that owns the route — an App Registry row (`clusters/home/app-registry.yaml`) or an infra-pivot one (`clusters/home/infra-pivot.yaml`); check 1b's row schema validates the value in both. Check 1b validates against `gateclass.NAMES`; every check that consumes the field reads the same table's row (`gateclass.row`). Terraform derives the gated Access applications by filtering those rows (`edge ∈ {gated, sso}`) into one application per route hostname, and `scripts/lint.py` asserts BOTH sides agree with the rows — one column of the table each: the ext-auth column against the Authelia bypass rule (check 4b, through the **Authelia Model** since #412) and, since #333, the three Cloudflare sets Terraform derives — the Access applications, the WAF skip, and the **Enroll Gate** (`enrolled_hosts`) — read out of `terraform/cloudflare/` without executing Terraform (check 18; a `terraform plan` needs credentials and a network, and this must fail in a pre-push hook on a laptop). Each is the assertion the retired per-name allowlist could never have. The `native`/`machine` filter generates the zone WAF's `skip` rule (`terraform/cloudflare/waf.tf`, ADR-0020 §9) — the set's only Cloudflare surface since the bypass applications were retired: the zone challenges every request from outside China/HK/Japan, and a `native`/`machine` client cannot answer that challenge any more than it can answer Access — so the class is exempt from the WAF by hostname, not by GitHub's or anyone's IP ranges.

**Cloudflare Model**: The named reading of `terraform/cloudflare/` (`locals.tf`, `variables.tf`, and `enroll.tf`) — what the Gate Class and Egress Enrollment derivations enforce on each of the three Cloudflare surfaces (`bypass_host_list` → the zone WAF skip; `gated_hosts` → the Access applications; `enrolled_host_list` → the **Enroll Gate**), answered per hostname as **placed**, **not placed**, or **unknowable**, and compared against the **App Registry** / **Infra Pivot** rows and `HTTPRoute` hostnames via `diagnose(...)`. The three are not three copies of one thing: the first two are a partition of the four classes with a hand-written exception set beside each, while the enrollment one is derived from a single ROW FIELD (`enroll:`, legal on `native` only and never on `authelia`) and has no exception set at all — so its filter keeps a row field rather than a class, and asking it about a host means passing that row's `enroll:` value too (`placement(…, enroll=False)`). Pure text and plain row/route data in (`read(...)` for placement queries, `diagnose(...)` for full cross-checking) and self-formatted `Diagnostic` items / messages out — no `Snapshot`, no `Finding`, no `gateclass` import, and no disk reads — while check 18 in `scripts/checks/gate.py` is the thin `Snapshot` + **Gate Class Table** adapter that supplies inputs and wraps messages into findings. Its safety property is that the dangerous comparison cannot be written: a set whose composition the model does not read is *unknowable*, never empty, and an unmodelled composition dominates a hand-written exception (the operator that was refused can subtract it — `setunion` → `setsubtract` is the #333 reproduction). _Avoid_: calling it "the Cloudflare check" (check 18 owns the `Snapshot` read and **Gate Class Table** projection; the model has no opinion about disk or `Snapshot`); reading it as a prediction of `terraform plan` (it reads the derivation, not the `access.tf`/`waf.tf` that render it); teaching it a new surface by editing the caller instead of the model; inventing a fifth Gate Class for enrollment so the class partition covers it (the surface is per row, and the partition is about what a client can do).

Implementation: `scripts/cfmodel.py`; its contract suite is `scripts/tests/test_cfmodel.py` (stage `validate:test-cfmodel`), its callers check 18 (`cloudflare_sets`) in `scripts/checks/gate.py` and `scripts/tests/test_gateclass.py`, and its text reader `scripts/tfread.py`.

**Authelia Model**: The named reading of `apps/authelia/configmap.yaml`'s `configuration.yml` — what the cluster's ONE policy table says about a hostname, answered as **bypass**, **not bypass** or **unknowable**, plus the `networks:` rules it can read (as written), the OIDC clients (`client_id`, the digest, the claims they ask for) and self-formatted `Diagnostic` / `Cause` entries for every piece it could not read. Sibling of the **Cloudflare Model**: that one reads Terraform's derivation of the Gate Class, this one reads the policy that answers for it, and both take text plus caller-supplied file labels in and answer a queryable model out — no `Snapshot` and no `Finding`. Its own safety property is the dimension this file has that `locals.tf` has not: ORDER. `access_control` is first-match-wins, so the model walks the rules in order and stops at the first match — a bypass rule below a matching rule answers *not bypassed* and names the rule that shadows it, where a set of every `policy: bypass` domain (the retired reading) called it an exemption. _Avoid_: "the Authelia check" (check 4b owns the comparison with the rows, and the model has no opinion about them); reading a `networks:` rule as an app-level bypass (it answers for a slice of clients — that is Ext Auth's semantics, so the model exposes a READABLE one as written in `scoped_rules` and refuses an unreadable one: `networks: 7` is not `networks: []`, so the names that rule guards come back UNKNOWABLE rather than exempt for every client); treating a rule it cannot evaluate as "no bypass" (a `domain_regex`, a `subject`, a wildcard domain or an unreadable `networks:` makes the host UNKNOWABLE, one finding per `Cause`, each saying "cannot judge").

Implementation: `scripts/autheliamodel.py`; its contract suite is `scripts/tests/test_gateclass.py` (stage `validate:test-gateclass`, shared with the **Gate Class Table**), its consumers are `authelia_oidc`, check 4b (`gate_bypass`), and check 4c (`ext_auth_source`) in `scripts/checks/gate.py`.

**Gate Class Table**: The four rows above stated as data — `scripts/gateclass.py`: `NAMES` (the four values `edge:` may take) and one row per class carrying its four verdicts (ext-auth, Access application, zone WAF skip, egress), with `row()`/`is_class()` the membership test check 1b validates a row's `edge:` with. The `egress` cell is what the row-field rule reads: a class whose cell is `none` may not carry `enroll: true`. It is the vocabulary, not a reader: no repository read, no `Finding`, no sentence, so a fifth class is one row plus whatever each file needs. Its three Cloudflare columns are a CLAIM about two real files, and the claim is asserted in `scripts/tests/test_gateclass.py` against the real `terraform/cloudflare/locals.tf` (through `cfmodel.read`) and the real configmap (through `autheliamodel.read`) — a row that disagrees with a derivation fails as a test, not as a finding about a repository that is internally consistent. _Avoid_: "the class enum" / "the class list" (a list of names states no consequence, and the consequences were what drifted — two literal sets in `scripts/checks/gate.py` and a derivation in `terraform/`, each independently maintained); reading the Cloudflare columns as a second derivation (check 18 still compares the rows with `locals.tf`; the table only says which surface a class belongs on, and `hostclass.surfaces` is where that per-class answer is projected into the model's vocabulary — and `egress` is a permission, not a surface: check 1b enforces it against the row and check 18 compares `enrolled_hosts` and `terraform/cloudflare/enroll.tf` with the opted-in rows); teaching the table a file (it reads none, which is what keeps it assertable as data).

**Host Class**: A hostname's assignment to the row that owns its route and, through that row's `edge:` field, to a **Gate Class** — the one derivation behind every question of the form "which gate holds this name?". It exists as a term because that question is asked from two directions that must agree and are compared against each other for a living: Authelia's answer (check 4b, *is this name bypassed?*) and Terraform's derivation (check 18, *does `locals.tf` place it?*). The name is the answer, the owning row is the evidence, and a hostname answers three DIFFERENT absences rather than one: no route serves it (nothing to classify), its owner names no row in either ResourceSet (check 1's subject), or its row declares no class or a value no table row matches (check 4b's `route_class` for an app row, check 18's for a pivot row, check 1b's for a typo). None of the three is a fifth Gate Class and none of them is silence. _Avoid_: reading it as a **Cloudflare Model** *placement* — a placement is where one surface holds the name per `locals.tf` (present / not present / unknowable), computed AFTER the Host Class is known; calling it a "host mapping" or "host index" (it is a classification, and the row each name carries is what makes the absences actionable); treating a row-with-no-class as "not gated" (it is ungated, which is exactly what the finding says).

Implementation: `scripts/checks/hostclass.py` — `HostClasses`, built from the App Registry rows, the Infra Pivot rows and the route hostnames (plain data in, with `of(snap)` as the one Snapshot adapter), answering `class_of(host)`, `owner_of(host)`, `hosts()`, `hosts_of(owner)`, `ask_of(host)` (the `cfmodel.Ask` port check 18 compares through) and, as a module-level function over the table, `surfaces(klass)`. Its contract suite is `scripts/tests/test_gateclass.py` (stage `validate:test-gateclass`, the third seam in that file); its consumers are check 4b's bypass diff, check 4c's servable names, check 18's Cloudflare comparison and the App Registry row's enrol rule.

**Egress Enrollment (出口登记)**: The one-time action that lets a **native** app's client in from a new egress address — an Authelia login on `enroll.<zone>` from *any* browser behind the same NAT, after which that egress address is written into the **Exemption List**'s enrolled partition with a 7-day expiry. Three objects, three owners: the **Enroll Gate** is a Single Redirect rule that answers an un-enrolled request with a `302` to the enrollment page (the WAF phase cannot redirect, and a second WAF rule does not fit on the Free plan); the enrollment app is a `gated` row whose identity is Ext Auth's `Remote-User`/`Remote-Groups` headers, so it implements no OIDC flow of its own; and the address written is the *network*, a `/32` or a `/64`, because a rotating IPv6 `/128` is stale before its TTL. It exists because a native client cannot answer a browser gate and does not need to — the egress is shared, so the browser on the same LAN knocks on the client's behalf. The class is not moved: what a client *can* do has not changed, only whether an address has been let in. _Avoid_: "IP whitelist" / "allowlist" (see **Exemption List**), "port knocking" (there is no port dance here — one login writes a list entry; the router's **Port Whitelist** and the **Punch** are unrelated mechanisms), "bypass" (an enrolled address is *admitted to* the gate, not exempted from it: Jellyfin's own login still stands behind), and reading `enroll` as a fifth Gate Class (it is a row field, legal on `edge: native` only, and the table's fourth column).

Implementation: ADR-0047 — `enroll: true` on the row, `local.enrolled_hosts` in `terraform/cloudflare/locals.tf`, the redirect rule in that root, `apps/enroll` (handler + hourly prune), and the Authelia `access_control` rule placed above the `domain_regex` fallback and carrying no `subject` (the group check is the handler's, which is what keeps the name readable to `autheliamodel`).

Implementation: `scripts/gateclass.py`; its contract suite is `scripts/tests/test_gateclass.py` (stage `validate:test-gateclass`); its consumers are check 1b's `edge:` validator, check 4b's ext-auth column, `hostclass.surfaces` (which reads BOTH Cloudflare columns, one cell each), and the two column controls in the suite.

**Edge ParentRef**: The shared edge identity every HTTPRoute attaches to — Gateway `edge` in `networking`, listener `websecure` — applied by the App Registry TEMPLATE's `spec.patches` (a target-kind HTTPRoute strategic-merge). Route files carry hostnames/rules only and must never hand-write `parentRefs`: the template patch owns `spec.parentRefs` wholesale (the field has no merge key), so a hand-written list would be silently overwritten. There is no per-app edge override. _Avoid_: hand-copying the parentRef block per app (the retired-original pattern), and re-introducing a per-app component (retired 2026-10-12, #69 — it was 26 identical one-line references).

Implementation: the `app` step's `spec.patches` in `clusters/home/app-registry.yaml`. The `infrastructure/components/edge-parentref` component still exists for the TWO infrastructure consumers that build their own routes (`infrastructure/flux-webhook`, `infrastructure/monitoring`) — app dirs must not reference it (lint rejects it).

**Ext Auth**: Authelia's answer to every request on the gated listener, asked by the edge's `SecurityPolicy` (`extAuth.http` → Authelia's `/api/authz/ext-authz/`) rather than by per-route filters: one policy object on the Gateway puts every route behind it, and the exceptions live where the policy lives — `access_control` in `apps/authelia/configmap.yaml`, the cluster's ONE policy table (subject / network / domain → policy). The policy only *asks*; Authelia decides, and `failOpen: false` means an unreachable Authelia closes the edge instead of opening it. _Avoid_: per-route gates (retired — 5 hand-mounted routes out of 28, the other 23 gated by nothing but each app's own login page); reading the policy as the policy *table*; forgetting that a bypass rule is what exempts an app (a `gated` app has none, which is the whole point).

Implementation: `infrastructure/edge/securitypolicy.yaml` + `apps/authelia/configmap.yaml` — `access_control` plus `session.cookies` at 12h/30min inactivity. The client IP those `networks:` rules see is the edge's to give: Authelia has no trusted-proxy list (it takes the first `X-Forwarded-For` entry unvalidated), so the `ClientTrafficPolicy`'s `trustedCIDRs` (the pod CIDR, `10.244.0.0/16`) is the entire boundary — no longer "overwritten for untrusted peers" the way Traefik's `insecure: false` did, which is ADR-0030 D4's recorded gap, and asserted offline by `scripts/lint.py` check 4c together with "every rule names a hostname a route actually serves". Retired 2026-11-15: **Forward Auth** — the term, Authelia's forward-auth middleware object, and the `--entryPoints.websecure.http.middlewares=…@kubernetescrd` line that WAS the gate (ADR-0020; superseded by ADR-0030, not by a change of policy). Retired before it: `clusters/home/edge-sso.yaml` (the per-namespace Middleware ResourceSet, 2026-10-29) and the kustomize-component distribution (2026-08-31).

**Edge VIP**: The shared edge's own LoadBalancer address — the only address an HTTPRoute hostname ever resolves to inside the LAN, and therefore pinned in git. One per cluster; no app owns it. _Avoid_: "traefik's IP", treating it as an app's address.

Implementation: `infrastructure/edge/envoyproxy.yaml` (the proxy Service's `loadBalancerIP`, applied as an `envoyService` patch); the address itself is listed once, in the ownership table in `infrastructure/cilium/ippool.yaml` (ADR-0010).

**Service VIP**: The LoadBalancer address a non-HTTP Service holds for itself, resolved by its L4 Name; exactly one Service per address, never shared. _Avoid_: **"the app's IP"** — no HTTP name resolves to a Service VIP, so "one app, one address" is not a shape this model has (the instance that made this worth writing down: syncthing's web name answers with the Edge VIP while its P2P endpoint is a Service VIP, and that is the design, not a mismatch).

**L4 Name**: A name that resolves to a Service VIP, declared on the Service with `coredns.io/hostname` (syncthing-p2p); the `<service>.<namespace>.<zone>` form answers for every LoadBalancer Service for free. _Avoid_: putting a bare VIP into a client's config.

**Published Address**: The answer a name gets from *outside* the LAN — the public zone record pointing at the Cloudflare Tunnel entry, as opposed to the Edge VIP or Service VIP the same name gets inside. Since ADR-0019 that is one proxied `*.example.com` CNAME plus explicit exceptions (`headscale`), so since ADR-0020 the address carries no policy at all: every name resolves to the tunnel and the **Edge Gate** decides who gets through. A name can also resolve publicly and answer 404, which is the designed state, not a fault. _Avoid_: "public IP", "external IP"; reading the wildcard as a publication policy.

**Tunnel Connector**: The in-cluster `cloudflared` deployment that carries every public HTTP request from Cloudflare's edge to the edge's ClusterIP alias Service (ADR-0019; the alias, not the controller's generated proxy Service, is the contract — ADR-0030 D6). Remotely managed since ADR-0020 (`TUNNEL_TOKEN`, no mounted credentials): its routing is not in the pod at all, so a routing change no longer restarts it. _Avoid_: "cloudflared proxy" (it dials out, it serves nothing); "the tunnel" when the Cloudflare-side object is meant.

**Tunnel Ingress**: The tunnel's routing — since ADR-0020, ONE `*.example.com` rule (plus an `http_status:404` fallback) into the edge's alias Service, owned by Terraform (`cloudflare_zero_trust_tunnel_cloudflared_config`). It expresses no policy: every name in the zone is routed, an undeclared one is answered by the edge's own 404, and who gets through is **Edge Gate** then **Ext Auth**. The retirement of the per-name list (the **Tunnel Allowlist**, `apps/cloudflared/configmap.yaml`) is the point: publication is no longer a thing this repo has to say twice. _Avoid_: "allowlist" (retired word — it implied a per-name list that no longer exists), conflating it with DNS (the wildcard record answers every name), and "ingress rules" unqualified (that is also the Gateway API object).

**Cluster DNS**: The in-cluster authority for LAN-facing names — the router's resolver routes `example.com` + the lancache zone to the Cluster DNS LB (192.168.9.68) (originally mihomo `nameserver-policy`; since the honk migration, `qname` routing — still not a dnsmasq conditional forward: the router's `:53` is intercepted, so dnsmasq never sees the query), and answers are derived live from cluster state (HTTPRoute hostnames → parent Gateway LB; LoadBalancer Services carrying `coredns.io/hostname` → their own VIP), never stored as records. L4 hostnames are opt-in per Service via the annotation (syncthing-p2p); HTTP names need nothing — the HTTPRoute already IS the record. The LAN-facing views answer **A only** (2026-11-15): AAAA/HTTPS/SVCB are NODATA, every other type still flows. _Avoid_: "internal DNS" (suggests intra-cluster resolution — this has no `kubernetes` plugin and must never gain one), "cluster DNS" for **kube-dns** (lowercase collision — in-cluster service discovery is the other term), keeping per-name hosts lines on the router (the retired pattern — manual, drift-prone, wildcard-dependent); reading "A only" as "TXT/MX too" (the SPF/DKIM remainder survives on purpose).

Implementation: `infrastructure/dns/` — k8s_gateway CoreDNS (fork `k8s-gateway/k8s_gateway`; `ori-edge` is unmaintained) on a Cilium LB .68, two replicas, Corefile in `configmap-corefile.yaml` (the **k8s_gateway Corefile**): example.com live lookups with public-resolver fallthrough (asked directly, this server has no wildcard: a name with no cluster resource falls through to public DNS rather than answering a catch-all), the templated lancache zone (**Steam only**: `lancache.steamcontent.com` → lancache VIP .67; scope is `ENABLED_SERVICES` in `scripts/lancache-zones.py`, which regenerates the list and doubles as the drift check), catch-all forward. Loop rule: upstreams are public DoT resolvers (`tls://` AliDNS/DNSPod — DoH unavailable until the fork's coredns base rebases past v1.14.4), NEVER the router (192.168.9.1) — that resolver routes these zones back here, so router-as-upstream is a guaranteed loop. The Corefile also carries a second, **public-only** view on `:5353` (same DoT upstreams, NO zone template, ClusterIP-only Service for in-cluster consumers) so a container that both serves the cache VIP and resolves CDN names cannot resolve its upstream to itself — the lancache container is exactly that consumer. The two LAN views (`example.com:53`, `.:53`) answer A only — `template` rules return NODATA for AAAA/HTTPS/SVCB (example.com keeps k8s_gateway's SOA shape; the catch-all, a forwarder, carries none), matching the honk resolver's zone-wide posture which otherwise never fires for `*.example.com` because the router short-circuits those names here; `:5353` is deliberately unrestricted. (See ADR-0005.)

**kube-dns**: In-cluster service discovery — the `kubernetes`-plugin CoreDNS behind the `kube-dns` Service, the resolver every pod's `resolv.conf` points at. Since ADR-0033 it is owned by this repo (official coredns chart, Flux-converged, ClusterIP pinned); before that it was a Talos bootstrap manifest with no git owner — the shape that let a registry-era `kubectl set image` drift live to the retired `harbor.example.com` and take all pod DNS down on the first reschedule (2026-11-17, #264's drill). Deliberately separate from **Cluster DNS** (that one answers LAN-facing names and must never gain the `kubernetes` plugin). _Avoid_: "cluster DNS" lowercase (that is the other term), "CoreDNS" unqualified (two CoreDNS servers exist), "internal DNS" (same collision, other direction).

## Secrets

**Role-Password Mirror**: How an app consumes its cnpg database password: the SOPS-encrypted `<app>-role-password` Secret in the `database` ns is the single source of truth (cnpg hot-reloads it via the `cnpg.io/reload` label); emberstack reflector auto-mirrors it — same name, same keys — into the one consuming namespace, and the app reads it via an explicit env `secretKeyRef` (key `password`). Rotation is a single-file edit that propagates automatically: `sops edit` → cnpg reload → mirror update → reloader rollout. _Avoid_: copying the password into an app-local SOPS secret (the retired manual pattern — the copy drifts on rotation); "db secret sync" (vague — this is a one-way mirror of one source).

Implementation: `infrastructure/database/cnpg-cluster/role-password-<app>.sops.yaml` (three reflection annotations; the namespace regex IS the membership) + `infrastructure/reflector` (the mirror controller). URL-style consumers (lldap / outline / vaultwarden) store no URL: the HelmRelease composes `DATABASE_URL` via kubelet ordered `$(VAR)` expansion from a preceding password env entry. Naming guard: the consuming namespace must not already hold a secret named `<app>-role-password` — reflector skips conflicts (the one historical divergence, role `hapi` mirroring into `^hapi-hub$`, retired with ADR-0023).

## Mail

**Mail Relay**: The single in-cluster SMTP exit that every app's outbound mail submits to — plaintext, unauthenticated, port 25. The relay holds the only upstream credential and rewrites every envelope sender to the auth account; header From stays per-app. _Avoid_: per-app smarthost config; per-app copies of the mail credential; calling the upstream provider "the relay".

Implementation: `apps/smtp-relay` (maddy, 2 replicas, ClusterIP-only). Consumers submit to `smtp-relay.smtp-relay.svc:25` with any `@example.com` header From and carry the `smtp-relay` registry dep. (See ADR-0009.)

**Upstream Smarthost**: The external provider the Mail Relay relays to with the single credential (qiye enterprise mail, authenticated as `noreply@example.com`). Its sender policy is load-bearing: envelope sender must equal the auth account; header From may be any `@example.com` address (probed live, ADR-0009). _Avoid_: "the relay" (that's the in-cluster Mail Relay); per-app direct connections to it.

## Model gateway

**Model Gateway**: magpie — the cluster's one OpenAI-compatible front door that every agent points at (`/v1/chat/completions`, `/v1/responses`, `/v1/messages`, `/v1beta/models/…`). Its provider catalog, gateway keys, routing groups, usage and subscription sign-ins live in the app's own page and its `/config` volume, not in git: rotating a provider key is an edit in that page, not a commit. _Avoid_: "the gateway" (unqualified — that is the Gateway API object `edge`), "AI gateway"/"LLM proxy" (bifrost's words, retired with it), "the router" (a magpie *routing group* is one thing inside it), and reading it as a second account store — it holds no human identities.

Implementation: `apps/magpie` (ADR-0040, standing where ADR-0037's bifrost did). One published port (3430) serves the page and the gateway's client routes; `native` Gate Class, so it has an Authelia bypass entry and no ext-auth in front of it.

**Page Key**: the bearer credential that is the ONLY gate in front of the **Model Gateway**'s page — `MAGPIE_WEB_KEY`, handed in the link once (`/?k=<key>`) and then kept as a 400-day cookie. Anyone holding it can change the gateway and read every provider key it stores, so it is a credential with the app's whole authority, not a share link; it lives in SOPS so it can be rotated rather than typed again per boot. Distinct from a **Gateway Key** (`sk-magpie-key-…`), which is what a *caller* presents to `/v1`. _Avoid_: "the magpie password" (there is no username), "admin token" (an admin credential belongs to an app that names a person), and treating it as covering `/v1` — it does not; a page key used as an inference credential is refused.

Implementation: `apps/magpie/magpie-secret.sops.yaml`, read as `sops -d … | yq -r .stringData.MAGPIE_WEB_KEY`. Rotation = `sops edit` + the controller's reloader restart, and it signs every browser out.

## Challenge solving

**Solver**: cfsolve — the cluster's one service that answers Cloudflare challenges without a browser: a Turnstile widget becomes a turnstile token, a challenge page becomes a `cf_clearance` cookie. It is CLUSTER-ONLY (ClusterIP, no route, no **Gate Class**) and STATELESS: every request carries its own proxy and browser profile, and the service keeps nothing between requests — no session, no cookie jar, no cached clearance. _Avoid_: "FlareSolverr" as a synonym (a headless browser per solve is the thing it replaces), "captcha service" (it answers Cloudflare's two challenge kinds and nothing else), and reading `proxy: "direct"` in a request body as **Direct Egress** — in the Solver's contract it means "no per-request proxy"; the pod's exit is whatever the cluster and the router make it.

Implementation: `apps/cfsolve` (ADR-0050), reachable as `http://cfsolve.cfsolve.svc:8080`; the bearer `CFSOLVE_SERVER_TOKEN` is its only gate.

**Solve Pair**: the caller and the **Solver**, whose two pods must leave the cluster from the SAME exit — a clearance is bound to the exit address and User-Agent that obtained it, so a caller that later sends from another address is challenged again. Today the pair is moviepilot + cfsolve, and the relation is a property of what NEITHER declares: both pods carry **Proxied Egress** by default and neither carries an **Egress Identity** label. _Avoid_: "the proxy setting" (there is none — the router's transparent proxy is the exit), and adding `home-ops.example.com/egress: direct` to one pod of the pair (it silently invalidates every clearance the other obtains; both or neither).

Implementation: no manifest and no lint check — the relation is two absences. It is stated in the two HelmReleases' headers and ordered by the `cfsolve` dep on moviepilot's registry row.

## Notifications

**Push Notification Server**: ntfy — the cluster's one place where a machine posts a notification and a phone receives it, reachable from outside only through the tunnel. Its state is a database (message cache, users, access control, tokens) plus one attachments volume, and it is the only place a topic is subscribed or a message is read. _Avoid_: treating it as a mail path (that is the SMTP relay), reading it as universally reachable — the LAN path and the public path arrive at the same hostname, but only one of them crosses the Edge Gate and the WAF skip — and assuming it can alert on Grafana by itself: a **Publisher User** and its token have to be wired first, per sender.

**Upstream Relay**: the hop through ntfy.sh that makes iOS delivery instant — this server publishes a *poll request* to the upstream, the platform push service (APNs) wakes the phone, and the phone fetches the real message back from this cluster. It is a permanent part of the design, not a fallback: iOS gives an app no background connection, and without the hop delivery degrades to "whenever the phone next wakes up". The relay learns only a topic hash and a message id, never the message. _Avoid_: "proxy"/"mirror" (nothing is copied to it), and "we can drop it later" — the identity the phone subscribes to is derived from this server's own base URL, so the two strings are a matched pair and changing one silently produces "New message" without content.

**Publisher User**: a non-admin account whose entire permission is *write-only* on exactly one topic, credentialed by a fixed declarative access token so a machine's config never has to read a secret out of a running pod. Distinct from the human subscriber, who is a *read-only* account on every topic. The shape exists because an *admin* bypasses the access-control list and would be able to write anywhere — so there is no admin account at all. _Avoid_: "API key" (the credential is the token, the account is the identity), "service account" (that is Kubernetes'), and making a publisher an admin for convenience.

Implementation: `apps/ntfy` + its App Registry row (`edge: native`), ADR-0042. Tokens and the subscriber's password live in `apps/ntfy/ntfy-secret.sops.yaml`; rotating one is `sops edit` plus the reloader's restart.

## Provisioning

**Terraform State**: The authoritative record of what the PVE VMs and the Talos machine configs are — one S3 object on Cloudflare R2, locked per run, never in git and never a per-machine file. Distinct from a backup: a copy of it is a recovery artifact, the object itself is the truth. _Avoid_: "the tfstate file" (there is no local one — the default workspace maps straight to the remote key), treating a `.backup` sibling as a version, and "state" as a synonym for "the cluster's real state" (LIVE is the cluster; the State is what Terraform *believes*, and Talos reconciles live toward it silently).

Implementation: `terraform/backend.tf` (R2 `s3` backend, `use_lockfile`); PVE credentials come from `~/.config/zsh/env.d/private_*.zsh.age`, the R2 backend pair from `~/.config/tfbackend/env` via the repo `.envrc` (direnv) (ADR-0011).

## Migration

**Cutover**: The manual DNS flip that repointed non-GPU app subdomains from the old k3s cluster's Traefik to the new cluster's Edge VIP. Performed once, for all non-GPU apps at once. (See ADR-0003.) _Avoid_: "migration" (broader — also covers data replication and the whole rebuild), "switchover."

## Observability

**Status monitoring**: Gatus actively pinging services on a schedule and surfacing a status page + outage alerts — answers _whether_ a service is up. (The original plan called this "healthy.") _Avoid_: "healthchecks" (reserved for Kubernetes liveness/readiness probes and Flux HelmRelease healthChecks, which are a different, in-cluster concern).

**Metrics**: VictoriaMetrics scraping and storing time-series — answers _why_ a service is slow or loaded. Complements Status monitoring.

**Logs**: The cluster's log output captured and stored so a failure can be read back after the pod that produced it is gone — answers _what was actually said at the time_. The third observability leg, alongside **Status monitoring** (_whether_ something is up) and **Metrics** (_why_ it is slow). _Avoid_: "logging" or "log pipeline" as a name for the whole thing (capture, store and query are three separate decisions, and the word hides which one is meant); treating it as a system of record — it is a debugging asset with bounded retention, and losing it is not a data-loss incident.

**Log Intake**: The write-only, LAN-facing address that off-cluster sources send logs to (the router's syslog, the Talos machines) — as distinct from the store those logs land in and from the Grafana surface they are read through. _Avoid_: "the log endpoint" (which of the three?); expecting it to answer a query — nothing reads logs from the intake.

**Convergence**: Every Kustomization having successfully applied the revision its Git source currently holds — successfully meaning apply _and_ health checks passed, because that is when Flux records the revision as applied. A property of a revision, not a lasting health state: a Kustomization that breaks later, at a revision it already converged on, is not "un-converged". _Avoid_: "synced" (the source controller storing an artifact — the precondition, not the concept); "up to date" (suggests content diff, where Convergence is only about revision); "healthy" (a different, in-cluster concern). (See ADR-0014.)
