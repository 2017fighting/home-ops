# Wave 4 — Media Pipeline Migration Design

**Status:** Approved (2026-07-11)
**Author:** migration session 2026-07-11
**Implements:** [app-migration-roadmap](../../../../homelab-ops/docs/app-migration-roadmap.md) Wave 4; [ADR-0001](../../../../homelab-ops/docs/adr/0001-hybrid-storage-model.md) (hybrid storage); [ADR-0003](../../../../homelab-ops/docs/adr/0003-big-bang-cutover.md) (big-bang cutover).

The coupled hardlink set: `qbittorrent`, `qbittorrent-private`, `moviepilot`, `mdcng`,
`iyuu`. These five share the `data/media` NFS dataset so cross-app hardlinks hold
(the whole point of ADR-0001), and `iyuu` additionally cross-mounts both qbt
instances' config dirs. They migrate together.

This spec resolves the three "decide at Wave 4" questions the roadmap left open
(§5.2 qbt P2P ports, the natmap sidecar, the iyuu cross-mount) plus the
disposable-cache question, and fixes the storage + networking layout for the set.

---

## 1. Context

Source manifests: `homelab-ops/apps/{qbittorrent,qbittorrent-private,moviepilot,mdcng,iyuu}/`.
Target: `home-ops/apps/<name>/`, following the established migration pattern
(`chart:` HelmRepository app-template v4.2.0, Harbor images, HTTPRoute on the
shared traefik Gateway, enabled probes, fenio/static PVCs, SOPS+age for secrets).

Two constraints from the new cluster shape the design:

- **cp-2 (192.168.9.12) is MAC-filtered by the router — inbound-only.**
  (`CONTEXT.md:23`, `terraform/main.tf:120`, `cnpg-iscsi-migration-design.md:94`.)
  cp-2 can make outbound connections (pull images, reach the router, hit
  trackers/peers) but cannot be reached inbound from the LAN. hostNetwork web
  UIs and hostPorts on cp-2 are therefore unreachable from the router/LAN.
- **Cilium L2 LB pool is 192.168.9.64–.79**, announced from the `proxy=true`
  nodes (cp-0/cp-1). `.64` = traefik web, `.65` = gitea SSH. `.66`/`.67` are
  free for qbt.

The natmap mechanism (from the `hath` app): the router exposes
`http://192.168.9.1/natmap/<instance>.json` giving the current public port
mapping for an instance. `hath-rust` reads this in-process. qbt's sidecar
(`272567571/sidecar:qbittorrent`, env `NATMAP_INSTANCE=qb`/`qb-private`) reads
the same API and writes the public port into `qBittorrent.conf` via the qbt
WebUI API — qbt itself is **not** natmap-aware, so it cannot adopt the
in-process pattern the way hath did.

---

## 2. Decisions (resolved 2026-07-11)

| Question | Decision | Rationale |
|---|---|---|
| qbt natmap sidecar | **Keep, Harbor-ize** | qbt isn't natmap-aware; the sidecar is the only thing syncing the router's mapped port into `qBittorrent.conf`. Dropping it means qbt announces a stale/wrong port to trackers. Image → `harbor.example.com:8443/dockerio/272567571/sidecar:qbittorrent`. |
| qbt P2P inbound | **hostNetwork restored** — bind dynamic STUN BT port on cp-2's IP | The router's natmap port is STUN-assigned and DYNAMIC; a fixed-port Cilium LB can't follow it. cp-2 IS inbound-reachable (the "cp-2 inbound-isolated" premise was wrong — verified 2026-07-11). hostNetwork binds the dynamic port directly on cp-2. Router natmap forwards `public:<port>` �� `192.168.9.12:<port>` → qbt pod. |
| iyuu cross-mount of qbt configs | **Shared static NFS PV per namespace** (qbt RW, iyuu RO) | Per-app fenio PVCs are RWO, so iyuu can't co-mount qbt's PVC. Treat qbt config like the `media` PV: one shared dataset, a static PV+PVC in each consumer namespace. Cloned from the old dataset so new qbt doesn't fight the live old writer during overlap. Deviates from §2's "per-app fenio for config" but mirrors the `media` pattern and preserves the cross-mount. |
| moviepilot `ms-playwright` + iyuu `cache` | **Start fresh** | Disposable (browser binaries / working files). No stale state carried; each app rebuilds on first boot. |

All other config/db datasets use per-app fenio PVCs (`truenas-nfs-retain`),
cloned from the old NFS subPaths per §5.4.

---

## 3. Storage substrate

| Volume | Type | Consumers (namespace) | Access | Data migration |
|---|---|---|---|---|
| `media` | static NFS PV → `/mnt/nova/data/media` | qbittorrent, qbittorrent-private, moviepilot, mdcng, iyuu | RWX | **None** — reuse the live dataset (hardlinks preserved; dual-mounted during overlap per §4). |
| `qbt-config` | static NFS PV → cloned dataset | qbittorrent (RW), iyuu (RO → `/opt/qbittorrent-config`) | RWX | rsync old `/mnt/nova/important/app/config/qbittorrent` → new dataset. |
| `qbt-private-config` | static NFS PV → cloned dataset | qbittorrent-private (RW), iyuu (RO → `/opt/qbittorrent-private-config`) | RWX | rsync old `…/qbittorrent-private` → new dataset. |
| moviepilot `config` | fenio PVC | moviepilot | RWO | clone `…/config/moviepilot`. |
| moviepilot `ms-playwright` | fenio PVC | moviepilot | RWO | fresh. |
| mdcng `config` | fenio PVC | mdcng | RWO | clone `…/config/mdcng`. |
| iyuu `data` (db) | fenio PVC | iyuu | RWO | clone `…/db/iyuu`. |
| iyuu `cache` | fenio PVC | iyuu | RWO | fresh. |

**Static PV instantiation.** `media` uses the existing
`infrastructure/storage/media-static-pv.example.yaml` template verbatim (one
PV+PVC per namespace, `storageClassName: ""`, `accessModes: [ReadWriteMany]`,
`nfsvers=4.1,hard,noatime`). The two shared config PVs use the same static
pattern but point at the cloned dataset paths; the iyuu copies declare
`accessModes: [ReadOnlyMany]` so iyuu can only read.

**Why clone the qbt configs (not reuse live).** During Wave 4 build/test the
old cluster's qbt is still running and its sidecar continuously writes the
natmap port into `qBittorrent.conf`. If new qbt mounted the same live config,
two sidecars would write the same file. Cloning gives new qbt an independent
copy; at the big-bang cutover a final rsync reconciles any manual config
changes (categories, tags) made on the old side since the clone. The natmap
port is re-synced by the new sidecar regardless.

**media during overlap.** The `data/media` dataset stays mounted by both
clusters until the GPU cutover (§4): old `emby` reads what new-qbt writes, NFS
multi-client, hardlinks stay within-dataset. Old qbt remains the active writer
through Wave 4 build/test; new qbt is verified but not trusted with production
downloads until cutover.

---

## 4. qbittorrent + qbittorrent-private

The hardest rework. `hostNetwork` dropped (§5.2). Each instance is a
multi-controller, multi-service release (main app + sidecar controller), so
app-template names services `<releaseName>-<key>` — HTTPRoute backendRefs must
use `qbittorrent-main` / `qbittorrent-private-main` etc. (same gotcha as gitea
+ drawio).

### Services (per instance)

| Service | Type | Port | Exposed via |
|---|---|---|---|
| `main` (web UI) | ClusterIP | 8081 (qbt) / 8082 (qbt-private) | HTTPRoute on traefik websecure — `qbittorrent.example.com` / `download.example.com`. No SSO (qbt has its own login; keep glance annotations on qbt only). |
| `bt` (P2P listen) | **hostNetwork** — dynamic port on cp-2 IP (`192.168.9.12`) | qbt BT listen port (read from `qBittorrent.conf` `Connection\Port` at deploy) | Pod binds cp-2's IP directly. Router natmap forwards public port → `192.168.9.12:<dynamic_port>`. |
| `sidecar` (natmap status UI) | **DROPPED** — removed 2026-07-11 | hostNetwork is global in app-template; both qbt instances' sidecars hardcode :8000, colliding on cp-2. The sidecar's `serve` container was removed; the `check` initContainer (writes natmap port to config before qbt starts) is retained. |

### Containers

- **app** — `harbor.example.com:8443/dockerio/linuxserver/qbittorrent:4.6.5-libtorrentv1`,
  env `PUID=1000 PGID=1500 WEBUI_PORT=8081|8082 LOGS_TO_STDOUT=…`. Mounts
  `qbt-config` → `/config`, `media` → `/media`. Enable liveness/readiness/startup
  probes on the web UI port (the roadmap §6 step 10 flags qbt probe/limit
  follow-ups — add them now).
- **`check` initContainer** — same sidecar image, `args: [check]`, envFrom
  `sidecar-env`. Readiness precondition (waits for qbt web UI before the
  sidecar starts syncing). Mounts `qbt-config` → `/config`.
- **sidecar** — `harbor.example.com:8443/dockerio/272567571/sidecar:qbittorrent`,
  envFrom `sidecar-env` (unchanged: `NATMAP_INSTANCE`, `QB_WEBUI_ENDPOINT`,
  `QB_CONFIG_FILE_PATH`). Mounts `qbt-config` → `/config`.

### `sidecar-env` ConfigMap (unchanged from old)

```
NATMAP_INSTANCE: qb            # qb-private for the other instance
QB_WEBUI_ENDPOINT: http://qbittorrent-main.qbittorrent.svc:8081   # …-private:8082
QB_CONFIG_FILE_PATH: /config/qBittorrent/qBittorrent.conf
```

### Manual router step (at deploy, per instance)

Repoint the router's natmap entries `qb` and `qb-private` from the old
hostNetwork node IP to the new Cilium LB IPs `.66` / `.67`. The sidecar reads
the public port from the natmap API and writes it into `qBittorrent.conf`; qbt
announces that port to trackers; peers connect → router → LB → pod.

### Deploy-time verify (gates the rest of the wave)

**Confirm the sidecar reads the router natmap API (does NOT do NAT-PMP to its
own pod IP).** If it does NAT-PMP targeting its own IP, dropping hostNetwork
breaks it (pod IP isn't routable from the router) and a workaround is needed
— e.g. a static router forward + a sidecar config that advertises the LB IP.
This is the single highest-risk unknown in Wave 4.

---

## 5. iyuu

- Image `harbor.example.com:8443/dockerio/iyuucn/iyuuplus-dev:latest`, port 8780.
- HTTPRoute `iyuu.example.com` (glance annotations, no SSO).
- Proxy node (`proxy=true, priority=normal`).
- Mounts: `media` (static, RW → `/media`), `qbt-config` (static, **RO** →
  `/opt/qbittorrent-config`), `qbt-private-config` (static, **RO** →
  `/opt/qbittorrent-private-config`), `data` (fenio, cloned → `/data`),
  `cache` (fenio, fresh → `/iyuu`).
- No SOPS (qbt connection creds live in iyuu's own db, migrated with the clone).

The two qbt-config mounts preserve the old cross-mount verbatim (read-only),
so iyuu's cross-seeding logic sees the same files it did on k3s.

---

## 6. moviepilot

- Image `harbor.example.com:8443/dockerio/jxxghp/moviepilot-v2:latest`, port 3000.
- HTTPRoute `moviepilot.example.com` (glance, no SSO).
- Proxy node. Memory limit 2Gi (carried from old).
- `moviepilot-env` ConfigMap holds the **non-secret** env only:
  `NGINX_PORT, PORT, PUID, PGID, UMASK, SUPERUSER, AUTH_SITE=iyuu,
  SUBSCRIBE_STATISTIC_SHARE, PLUGIN_STATISTIC_SHARE, DOH_ENABLE,
  AUTO_DOWNLOAD_USER, AUTO_UPDATE_RESOURCE`.
- **`moviepilot-secret.sops.yaml`** (SOPS+age) holds `API_TOKEN, IYUU_SIGN,
  GITHUB_TOKEN` — currently plaintext in the old ConfigMap; must not be
  committed in the clear. HelmRelease `envFrom` references both ConfigMap and
  Secret.
- Mounts: `config` (fenio, cloned), `ms-playwright` (fenio, fresh →
  `/moviepilot/.cache/ms-playwright`), `media` (static).

moviepilot uses iyuu as its `AUTH_SITE` (PT-site auth) — build/test iyuu before
moviepilot.

---

## 7. mdcng

- Image `harbor.example.com:8443/dockerio/mdcng/mdcng:latest`, port 9208.
- HTTPRoute `mdcng.example.com` **with authelia forward-auth** (SSO) — the only
  SSO app in this wave besides the two qbt sidecar routes.
- Proxy node. Env `PUID=1000 PGID=1000`.
- Mounts: `config` (fenio, cloned), `media` (static).
- No SOPS.

The HTTPRoute attaches the local `authelia-forward-auth` Middleware via an
`ExtensionRef` filter; the namespace's kustomization includes the
`infrastructure/components/authelia-forward-auth` component (cross-ns
ExtensionRef is unsupported — Traefik issue #11126).

---

## 8. Scheduling + SSO matrix

| App | nodeSelector | cp-2 toleration | SSO | SOPS |
|---|---|---|---|---|
| qbittorrent | `proxy=false, priority=low` | yes (`proxy=false:NoSchedule`) | none (qbt login); sidecar route has forward-auth | none |
| qbittorrent-private | `proxy=false, priority=low` | yes | none; sidecar route has forward-auth | none |
| moviepilot | `proxy=true, priority=normal` | — | none | yes (API_TOKEN, IYUU_SIGN, GITHUB_TOKEN) |
| mdcng | `proxy=true, priority=normal` | — | forward-auth | none |
| iyuu | `proxy=true, priority=normal` | — | none | none |

The three namespaces with an SSO route (qbittorrent, qbittorrent-private,
mdcng) include the `authelia-forward-auth` component in their kustomization.
moviepilot and iyuu do not.

---

## 9. Build / verify order

Dependency: iyuu cross-mounts qbt configs; moviepilot uses iyuu as AUTH_SITE.

1. **qbittorrent + qbittorrent-private** — hardest first. Clone qbt configs;
   deploy; verify: LB `.66`/`.67` allocated; sidecar reads natmap API (the
   gate check); router natmap repointed; web UI 200 via VIP; P2P port reachable
   via the LB; sidecar status UI 200 + SSO redirect.
2. **iyuu** — clone db; deploy; verify web 200 via VIP; confirm it can see both
   qbt instances through the cross-mounted configs.
3. **moviepilot** — SOPS the secret; clone config; deploy; verify web 200 via
   VIP; iyuu AUTH_SITE integration.
4. **mdcng** — clone config; deploy; verify web 200 via VIP + SSO redirect to
   authelia.

Each app's data clone runs **before** deploy so it serves real data on first
boot (same pattern as Waves 2/3). Media stays shared/dual-mounted; old qbt
remains the active writer until the big-bang cutover.

DNS is **not** flipped here — all verification is via VIP + Host header (per
ADR-0003). The subdomains flip in the single big-bang cutover once every
non-GPU app is ready.

---

## 10. Risks / gotchas

- **natmap sidecar mechanism (highest risk).** If the sidecar does NAT-PMP to
  its own pod IP rather than reading the router natmap API, dropping
  hostNetwork breaks P2P. Verify at deploy; fallback is a static router forward
  + advertising the LB IP.
- **app-template multi-SERVICE naming.** qbt declares `main` + `bt` + `sidecar`
  services → named `qbittorrent-main` / `qbittorrent-bt` / `qbittorrent-sidecar`.
  HTTPRoute backendRefs must use the suffixed names (gitea/drawio gotcha).
- **qbt uid (1000) == TrueNAS SSH user** — like gitea, rsync into the qbt-config
  clone should work directly (unlike outline's uid-1001 workaround).
- **media dual-mount during overlap** — old qbt writes while new qbt is
  verified; keep new qbt's download activity minimal until cutover.
- **router natmap repoint is manual and per-instance** — easy to forget; both
  `qb` and `qb-private` need it.
- **Cilium LB for high-connection P2P** — BT opens many peer connections
  through a single L2 leader node (conntrack load on cp-0/cp-1). Watch
  performance; if it's a bottleneck, revisit (hostPort is not an option on cp-2,
  so the alternative would be scheduling qbt on a proxy node, which defeats the
  no-proxy design).
- **iyuu read-only config mount** — NFS RO is enforced client-side, so a
  misconfigured RW mount in iyuu could corrupt qbt config. Double-check the
  iyuu PVC `accessModes` is `[ReadOnlyMany]`.
- **SOPS the moviepilot secrets** — they currently ride plaintext in the old
  ConfigMap; do not copy them into the new ConfigMap in the clear.

## 11. Out of scope

- DNS cutover (ADR-0003, after all non-GPU waves).
- GPU apps (`emby`, `immich`) — stay on the old cluster.
- Wave 5 (hath, lancache), Wave 7 (move lanraragi/neokikoeru/syncthing/hanime
  off the shared `media` PV).
- Bumping the qbt image tag (stay on `4.6.5-libtorrentv1` to minimize risk).
