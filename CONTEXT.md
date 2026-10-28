# k3s → Talos Cluster Rebuild

The design language for rebuilding the homelab Kubernetes cluster from bare-metal k3s onto a new Talos Linux + Cilium + Gateway API stack. This glossary pins canonical terms so "node," "profile," and the storage model each mean one thing across the design record (ADRs in `docs/adr/`). Implementation lives in the ADRs, not here.

## Meta

**Rebuild (重构)**: The project of replacing the current bare-metal k3s cluster with the new Talos cluster. _Avoid_: "k3s refactoring" — the new cluster is upstream k8s on Talos, not k3s; nothing is being refactored, it's a rebuild.

## Cluster topology

**Node**: A single Talos VM in the new cluster (three total: 192.168.9.10/11/12). The unit of scheduling and failure. _Avoid_: server / agent (k3s terms that no longer apply), "machine" (Talos's own word for its config object — keep distinct).

**Workload Profile**: A scheduling role assigned to a Node, expressed as labels + taints controlling which pods land there. Three values:

- **proxy** — egress via the router's transparent tunnel (192.168.9.1); runs the general app catalog. (squid was planned, then dropped 2026-07-09 — never deployed.)
- **no-proxy** — MAC-filtered by the router for direct internet; runs hath / qbittorrent / qbittorrent-private / lancache.
- **GPU** — (deferred) carries the NVIDIA Tesla P4; jellyfin + immich require it. _Avoid_: "node type," "role" (overloaded with Kubernetes Role).

Implementation: the `profile` field on the App Registry row (a universal per-app attribute, unlike subset memberships — media/SSO — which keep their own ResourceSets). The registry template renders a `<app>-workload-profile` ConfigMap into the app namespace carrying the profile's scheduling values; the app HelmRelease consumes it via `valuesFrom` (helm-controller deep-merges it with the app's own `defaultPodOptions` siblings). Retired 2026-08-31: the three `infrastructure/components/workload-profile-*` kustomize components (components take no inputs, so membership lived scattered across 25 kustomization files; two apps had already drifted).

## GitOps registration

**App Registry**: The single list of registered apps — one row of facts per app (name, path, profile, deps, optional `extraNsLabels` for privileged namespaces) — from which every app's Namespace, workload-profile ConfigMap, and Kustomization are rendered through one shared reconciliation template, in that order (`spec.steps`: namespace → workload-profile → app — the namespace must exist before the ConfigMap that targets it, which is why a first deploy needs no manual unblock). The per-app `<app>-workload-profile` ConfigMap carries the profile's scheduling values (consumed by the HelmRelease via `valuesFrom`). The registration interface for `apps/*`: adding an app means adding a row. _Avoid_: "app list," "kustomization index"; and calling `main.yaml` the app registry — the infra pivot lives in `clusters/home/infra-pivot.yaml` (CONTEXT.md "Infra Pivot"), untouched by app adds.

Implementation: `clusters/home/app-registry.yaml` — a flux-operator ResourceSet whose `inputs` are the rows; decryption is configured unconditionally in the template (a no-op for apps with no SOPS files).

**Infra Pivot**: The infrastructure reconciliation chain — the App Registry's infra-side twin. One input row per infra Kustomization (name, path, deps, plus only the true variance: source / timeout / wait), rendered through one shared template that owns the constants — interval, retryInterval, timeout default, prune, wait default, and SOPS decryption rendered unconditionally. _Avoid_: "main.yaml" (the retired hand-written block list); mixing apps into the pivot (apps register in the App Registry, never here).

Implementation: `clusters/home/infra-pivot.yaml` — a flux-operator ResourceSet (registry twin). Rendered Kustomizations carry BOTH prune-disabled markers (`kustomize.toolkit.fluxcd.io/prune` for kustomize-controller, `fluxcd.controlplane.io/prune` for the operator's own GC); row removal = `flux delete kustomization <name> -n flux-system` FIRST (the KS deletion finalizer prunes that component's objects deliberately — too destructive for row-driven GC), then drop the row.

## Storage

**Hardlink Substrate**: The single shared `data/media` ZFS dataset that qbittorrent-private + jellyfin + moviepilot + mdcng + iyuu + autosubs + neokikoeru must co-mount so cross-app hardlinks work. Hardlinks cannot cross ZFS datasets, so this dataset is deliberately _not_ split per app. (See ADR-0001.) _Avoid_: "media volume," "media share."

Implementation: `clusters/home/hardlink-substrate.yaml` — a flux-operator ResourceSet whose `inputs` are the membership rows (one per media app); the NFS facts and the PV+PVC pair template live once in the shared template, each rendered object carrying BOTH prune-disabled markers (the operator's GC honors only its own key). Membership ≠ registration: an app can exist without mounting media.

**Per-app dataset**: A ZFS dataset provisioned by fenio/k8s-truenas for one app's isolated state (config / db / cache); individually snapshotted and quota'd. _Avoid_: shared subdir.

**Shared dataset**: A ZFS dataset mounted by multiple apps via a static NFS PersistentVolume — used only where a data relationship (hardlinks, a common library) requires a single filesystem. The Hardlink Substrate is the case in point. _Avoid_: "common volume" (vague).

**Recovery point**: A stored artifact from which the shared `pg-cluster` can be reconstructed — today exactly one kind, a `truenas-csi` VolumeSnapshot of the cluster's iSCSI volume, pointed at by the `Backup` CR that produced it. It is a _k8s-state_ asset, not a ZFS asset: the TrueNAS snapshot alone is not addressable, because `VolumeSnapshotContent` cannot be a recovery source (`bootstrap.recovery` accepts only `VolumeSnapshot` and `PersistentVolumeClaim`). A recovery point recovers **to its own instant** — there is no rewind to an arbitrary earlier moment, because the `volumeSnapshot` path has no WAL archive to replay. _Avoid_: "backup" unqualified (a recovery point is one possible backup artifact, and the `Backup` CR is the object that owns it); "snapshot" alone (TrueNAS-side ZFS snapshots exist independently and are a different, host-level thing — see **Host snapshot task**).

Implementation: `infrastructure/database/cnpg-cluster/cluster.yaml` (`spec.backup.volumeSnapshot`, `snapshotOwnerReference: backup`) + `scheduled-backup.yaml`. **Ownership is the load-bearing field**: `cluster` makes every recovery point a descendant of the `Cluster`, so deleting or replacing that CR destroys them (it did, on 2026-07-11 — 22 of them), and the `VolumeSnapshotClass`'s `Retain` does not prevent it. Freshness is asserted by `VMRule/cnpg-backup` against `cnpg_collector_last_available_backup_timestamp`, scraped by `VMPodScrape/database/cnpg-pg-cluster`. (See ADR-0013; ADR-0012 is superseded.)

**Host snapshot task**: A TrueNAS `pool.snapshottask` entry — a periodic ZFS snapshot taken by the NAS itself, independent of k8s and invisible to it (`nova/data` daily/8-day retention, `nova/important/app` daily/14-day). Distinct from a **Recovery point**: a Host snapshot task is storage-layer durability that no manifest declares and no alert watches, whereas a Recovery point is a cluster object with an owner and a freshness metric. The `nova/data` task silently covers the cnpg iSCSI volume as a side effect of the pool layout. _Avoid_: conflating the two, or assuming a Host snapshot task can be restored from through the API — recovering one needs a hand-built `VolumeSnapshotContent` with an explicit `snapshotHandle` to adopt the ZFS snapshot back into k8s (verified possible; `VolumeSnapshotContent` adheres to the "static" convention and bypasses the 60s CSI `CreateSnapshot` deadline entirely).

**Vendored Component**: An upstream component this repo installs by _copying_ upstream's install manifest into a build root and pinning its image by release tag, rather than consuming a chart. The copy carries a list of local deviations re-applied on every re-vendor, and that list is the contract — a deviation upstream adopts gets deleted, not carried forward. Its tag is the only version signal, so it ages silently wherever Renovate cannot see the file it lives in. _Avoid_: "vendored" as a synonym for "pinned" (the deviation list is the distinguishing part); "fork" (nothing is forked upstream — the deviations are re-applied locally).

Implementation: today exactly one — `truenas-csi`, the CSI driver behind every PersistentVolume in the cluster, vendored under `infrastructure/storage/` (provenance and the seven deviations live in that dir's `kustomization.yaml`). The decision, and the outage that missing version signal produced, are ADR-0017.

## Registry

**Registry Mirror**: How any manifest references an upstream image through the LAN pull-through cache — the image keeps its mirrored name in git (`harbor.example.com:8443/<project>/<repo>:<tag>`), and exactly one project prefix exists per upstream registry: `dockerio/`→docker.io, `ghcr/`→ghcr.io, `k8s/`→registry.k8s.io, `quay/`→quay.io, `nvcrio/`→nvcr.io, `talos/`→factory.talos.dev. Workload images are written with their upstream names and rewritten to the mirror at admission; infrastructure manifests hardcode the mirrored name. _Avoid_: inventing new project prefixes per app (one taxonomy, not per-app choices); "harbor proxy" as a noun for the layout (the Mirror is the prefix taxonomy + the rewrite, not just the host).

Implementation: the taxonomy is load-bearing in two places — `infrastructure/kyverno-policies/registry-proxy-cache.yaml` (admission rewrite for workload namespaces) and the `registryAliases` block in `renovate.json5` (upstream lookup for hardcoded mirrored names; Renovate keeps the mirrored name when writing back). A new upstream registry needs BOTH a Kyverno rule and an alias, or it silently stays unmapped.

## Edge ingress

**Edge ParentRef**: The shared edge identity every HTTPRoute attaches to — Gateway `traefik` in `networking`, listener `websecure` — applied by the App Registry TEMPLATE's `spec.patches` (a target-kind HTTPRoute strategic-merge). Route files carry hostnames/rules only and must never hand-write `parentRefs`: the template patch owns `spec.parentRefs` wholesale (the field has no merge key), so a hand-written list would be silently overwritten. There is no per-app edge override. _Avoid_: hand-copying the parentRef block per app (the retired-original pattern), and re-introducing a per-app component (retired 2026-10-12, #69 — it was 26 identical one-line references).

Implementation: the `app` step's `spec.patches` in `clusters/home/app-registry.yaml`. The `infrastructure/components/edge-parentref` component still exists for the TWO infrastructure consumers that build their own routes (`infrastructure/flux-webhook`, `infrastructure/monitoring`) — app dirs must not reference it (lint rejects it).

**Edge SSO**: How an app behind the edge requires an Authelia login: a namespace-local copy of the `authelia-forward-auth` Middleware, attached by the route's `extensionRef` filter. Local because HTTPRoute cannot reference a Middleware in another namespace. _Avoid_: cross-namespace Middleware references (the retired pattern — never worked); "auth middleware" (vague — and distinct from app-native OIDC, which outline and grafana use instead of Edge SSO).

Implementation: `clusters/home/edge-sso.yaml` — a flux-operator ResourceSet (substrate twin): one input row per SSO namespace renders the namespace-local `authelia-forward-auth` Middleware, carrying BOTH prune-disabled markers (row removal needs a manual `kubectl -n <app> delete middleware authelia-forward-auth` — then drop the route's filter). Consumers: mdcng, syncthing, lanraragi, javdb-rss. Retired 2026-08-31: the kustomize-component distribution (forced `namespace:` onto app kustomizations — the namespace-transformer mechanism of the 2026-08-21 SOPS incident) and the idle Middleware copies in traefik-config / monitoring.

**Edge VIP**: The shared edge's own LoadBalancer address — the only address an HTTPRoute hostname ever resolves to inside the LAN, and therefore pinned in git. One per cluster; no app owns it. _Avoid_: "traefik's IP", treating it as an app's address.

Implementation: `infrastructure/traefik/values.yaml` (`service.spec.loadBalancerIP`); the address itself is listed once, in the ownership table in `infrastructure/cilium/ippool.yaml` (ADR-0010).

**Service VIP**: The LoadBalancer address a non-HTTP Service holds for itself, resolved by its L4 Name; exactly one Service per address, never shared. _Avoid_: **"the app's IP"** — no HTTP name resolves to a Service VIP, so "one app, one address" is not a shape this model has (the instance that made this worth writing down: syncthing's web name answers with the Edge VIP while its P2P endpoint is a Service VIP, and that is the design, not a mismatch).

**L4 Name**: A name that resolves to a Service VIP, declared on the Service with `coredns.io/hostname` (gitea-ssh, syncthing-p2p); the `<service>.<namespace>.<zone>` form answers for every LoadBalancer Service for free. _Avoid_: putting a bare VIP into a client's config.

**Published Address**: The answer a name gets from *outside* the LAN — the public zone record pointing at the Cloudflare Tunnel entry, as opposed to the Edge VIP or Service VIP the same name gets inside. Since ADR-0019 that is one proxied `*.example.com` CNAME plus explicit exceptions (`headscale`), so the address says nothing about whether a name is *served*: the **Tunnel Allowlist** decides that. A name can also resolve publicly and answer 404, which is the designed state, not a fault. _Avoid_: "public IP", "external IP"; reading the wildcard as a publication policy.

**Tunnel Connector**: The in-cluster `cloudflared` deployment that carries every public HTTP request from Cloudflare's edge to the Traefik Service (ADR-0019). Locally-managed on purpose — its routing lives in this repo, not in the Cloudflare dashboard. _Avoid_: "cloudflared proxy" (it dials out, it serves nothing); "the tunnel" when the Cloudflare-side object is meant.

**Tunnel Allowlist**: The explicit hostname list in `apps/cloudflared/configmap.yaml`, closed by an `http_status:404` rule, that decides which names Cloudflare's edge may route into the cluster — the git-owned successor to cloud Caddy's hostname filter, and the reason a missing app is one line away rather than a dashboard session. The connector uploads the list to Cloudflare, so an unlisted name is refused at the edge (TLS aborted, nothing reaches the cluster); the in-cluster 404 only catches requests that arrive unowned. _Avoid_: conflating it with DNS (the wildcard answers every name; the allowlist decides what answers back), and "ingress rules" unqualified (that is also the Gateway API object).

**Cluster DNS**: The in-cluster authority for LAN-facing names — the router's **mihomo** resolver routes `example.com` + the lancache zone to the Cluster DNS LB (192.168.9.68) via `nameserver-policy` (not a dnsmasq conditional forward: mihomo intercepts the router's `:53`, so dnsmasq never sees the query), and answers are derived live from cluster state (HTTPRoute hostnames → parent Gateway LB; LoadBalancer Services carrying `coredns.io/hostname` → their own VIP), never stored as records. L4 hostnames are opt-in per Service via the annotation (gitea-ssh, syncthing-p2p); HTTP names need nothing — the HTTPRoute already IS the record. _Avoid_: "internal DNS" (suggests intra-cluster resolution — this has no `kubernetes` plugin and must never gain one); keeping per-name hosts lines on the router (the retired pattern — manual, drift-prone, wildcard-dependent).

Implementation: `infrastructure/dns/` — k8s_gateway CoreDNS (fork `k8s-gateway/k8s_gateway`; `ori-edge` is unmaintained) on a Cilium LB .68, two replicas, Corefile in `configmap-corefile.yaml`: example.com live lookups with public-resolver fallthrough (asked directly, this server has no wildcard: a name with no cluster resource falls through to public DNS rather than answering a catch-all), the templated lancache zone (**Steam only**: `lancache.steamcontent.com` → lancache VIP .67; scope is `ENABLED_SERVICES` in `scripts/lancache-zones.py`, which regenerates the list and doubles as the drift check), catch-all forward. Loop rule: upstreams are public DoT resolvers (`tls://` AliDNS/DNSPod — DoH unavailable until the fork's coredns base rebases past v1.14.4), NEVER the router (192.168.9.1) — that resolver routes these zones back here, so router-as-upstream is a guaranteed loop. The Corefile also carries a second, **public-only** view on `:5353` (same DoT upstreams, NO zone template, ClusterIP-only Service for in-cluster consumers) so a container that both serves the cache VIP and resolves CDN names cannot resolve its upstream to itself — the lancache container is exactly that consumer. (See ADR-0005.)

## Secrets

**Role-Password Mirror**: How an app consumes its cnpg database password: the SOPS-encrypted `<app>-role-password` Secret in the `database` ns is the single source of truth (cnpg hot-reloads it via the `cnpg.io/reload` label); emberstack reflector auto-mirrors it — same name, same keys — into the one consuming namespace, and the app reads it via an explicit env `secretKeyRef` (key `password`). Rotation is a single-file edit that propagates automatically: `sops edit` → cnpg reload → mirror update → reloader rollout. _Avoid_: copying the password into an app-local SOPS secret (the retired manual pattern — the copy drifts on rotation); "db secret sync" (vague — this is a one-way mirror of one source).

Implementation: `infrastructure/database/cnpg-cluster/role-password-<app>.sops.yaml` (three reflection annotations; the namespace regex IS the membership) + `infrastructure/reflector` (the mirror controller). URL-style consumers (lldap / outline / vaultwarden) store no URL: the HelmRelease composes `DATABASE_URL` via kubelet ordered `$(VAR)` expansion from a preceding password env entry. Naming guard: the consuming namespace must not already hold a secret named `<app>-role-password` — reflector skips conflicts (only hapi-hub ever diverged — role `hapi` mirroring into `^hapi-hub$` — and it is no longer a mirror consumer, ADR-0008).

## Mail

**Mail Relay**: The single in-cluster SMTP exit that every app's outbound mail submits to — plaintext, unauthenticated, port 25. The relay holds the only upstream credential and rewrites every envelope sender to the auth account; header From stays per-app. _Avoid_: per-app smarthost config; per-app copies of the mail credential; calling the upstream provider "the relay".

Implementation: `apps/smtp-relay` (maddy, 2 replicas, ClusterIP-only). Consumers submit to `smtp-relay.smtp-relay.svc:25` with any `@example.com` header From and carry the `smtp-relay` registry dep. (See ADR-0009.)

**Upstream Smarthost**: The external provider the Mail Relay relays to with the single credential (qiye enterprise mail, authenticated as `noreply@example.com`). Its sender policy is load-bearing: envelope sender must equal the auth account; header From may be any `@example.com` address (probed live, ADR-0009). _Avoid_: "the relay" (that's the in-cluster Mail Relay); per-app direct connections to it.

## Provisioning

**Terraform State**: The authoritative record of what the PVE VMs and the Talos machine configs are — one S3 object on Cloudflare R2, locked per run, never in git and never a per-machine file. Distinct from a backup: a copy of it is a recovery artifact, the object itself is the truth. _Avoid_: "the tfstate file" (there is no local one — the default workspace maps straight to the remote key), treating a `.backup` sibling as a version, and "state" as a synonym for "the cluster's real state" (LIVE is the cluster; the State is what Terraform *believes*, and Talos reconciles live toward it silently).

Implementation: `terraform/backend.tf` (R2 `s3` backend, `use_lockfile`); PVE credentials come from `~/.config/zsh/env.d/private_*.zsh.age`, the R2 backend pair from `~/.config/tfbackend/env` via the repo `.envrc` (direnv) (ADR-0011).

## Migration

**Cutover**: The manual DNS flip that repoints non-GPU app subdomains from the old cluster's Traefik to the new cluster's Traefik VIP. Performed once, for all non-GPU apps at once. (See ADR-0003.) _Avoid_: "migration" (broader — also covers data replication and the whole rebuild), "switchover."

## Observability

**Status monitoring**: Gatus actively pinging services on a schedule and surfacing a status page + outage alerts — answers _whether_ a service is up. (The original plan called this "healthy.") _Avoid_: "healthchecks" (reserved for Kubernetes liveness/readiness probes and Flux HelmRelease healthChecks, which are a different, in-cluster concern).

**Metrics**: VictoriaMetrics scraping and storing time-series — answers _why_ a service is slow or loaded. Complements Status monitoring.

**Logs**: The cluster's log output captured and stored so a failure can be read back after the pod that produced it is gone — answers _what was actually said at the time_. The third observability leg, alongside **Status monitoring** (_whether_ something is up) and **Metrics** (_why_ it is slow). _Avoid_: "logging" or "log pipeline" as a name for the whole thing (capture, store and query are three separate decisions, and the word hides which one is meant); treating it as a system of record — it is a debugging asset with bounded retention, and losing it is not a data-loss incident.

**Log Intake**: The write-only, LAN-facing address that off-cluster sources send logs to (the router's syslog, the Talos machines) — as distinct from the store those logs land in and from the Grafana surface they are read through. _Avoid_: "the log endpoint" (which of the three?); expecting it to answer a query — nothing reads logs from the intake.

**Convergence**: Every Kustomization having successfully applied the revision its Git source currently holds — successfully meaning apply _and_ health checks passed, because that is when Flux records the revision as applied. A property of a revision, not a lasting health state: a Kustomization that breaks later, at a revision it already converged on, is not "un-converged". _Avoid_: "synced" (the source controller storing an artifact — the precondition, not the concept); "up to date" (suggests content diff, where Convergence is only about revision); "healthy" (a different, in-cluster concern). (See ADR-0014.)
