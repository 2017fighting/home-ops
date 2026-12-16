# The punch becomes a declared object: a router agent, a `Punch` CRD, and a deadline instead of a connection

Status: Accepted (2026-11-25). Relates to **ADR-0025** (Egress Identity — the mechanism this decision
proves *insufficient* for a punch, and why), **ADR-0032** (the per-node pool addresses that made the
measurement possible), **ADR-0010** (the Edge VIP `.64` the router talks to), **ADR-0024** (the router's
source-based `direct` rule), **ADR-0016** (the audits; nothing here adds a namespace the registry does
not know).

## The problem

Two apps need inbound connections and the line has no public address (CGNAT). Both depend on a **punch**
— an outbound flow the carrier turns into an addressable mapping, discovered with STUN and kept alive:
qBittorrent's BT port (Egress VIP `.70`, listen 6881) and hath's client port (`.71`, listen 44388).

The punch lived on the router as two `natmap` UCI sections of the OpenWrt package `natmapt`, and the
port contract was spread across three places that could not see each other: the router's UCI (device
local, backed up nightly to R2 but not declarative), the package's `/www/natmap/<name>.json` endpoint,
and each app's own poller. Both halves failed silently:

- qBittorrent's `announce` sidecar logged `HTTP 404 ... /natmap/qb-private.json was not found` every
  30s for hours and recovered by itself at 2026-11-25 02:11:46. Nothing alerted.
- The router's *second* push path (`clt_script .../qBittorrent-announce_port`, POSTing to
  `download.example.com`) set neither `clt_username` nor `clt_password`, so it could never
  authenticate. A dead duplicate is indistinguishable from a working one from outside.

And the package carries a decade of features this deployment never uses (notify, DDNS, client scripts,
fwmark, per-section STUN/HTTP servers, three protocol modes), while the two things actually needed —
"keep the mapping alive" and "tell me the public port" — are a small program.

## The facts that decide the shape

Everything below was measured on this line, not reasoned from documentation.

1. **The DNAT keys on the LAN-side port, never on the public port.** A peer connects to
   `120.244.157.23:38698` and the packet arrives at the router as
   `src=14.127.22.248 sport=9324 dst=10.12.15.206 dport=27257`. So the number a redirect must match is
   the port *our* side chose, and the carrier's public port is only ever an announcement.
2. **The carrier does not preserve ports** (27257 → 38698, 44388 → 38697, allocated independently),
   while **the router's fullcone NAT does preserve the LAN port** as its WAN-side port. That asymmetry
   is the entire reason a static redirect can exist.
3. **Cilium's egress-gateway SNAT rewrites the source port**, so a pod cannot own a statically routed
   port. Measured in a throwaway pod on `home-cp-1`: a socket bound to 27280 left the node as
   `192.168.9.81:51674`, one bound to 27281 left as `192.168.9.81:60916`. The WAN-side port — the only
   number a redirect can match — becomes a value no pod can learn. A `hostNetwork` pod bound to the
   node's pool address (`-i 192.168.9.81`) does work end to end (`src=192.168.9.81 sport=27280`,
   return `dport=27280`), which is exactly why the punch could be moved into the cluster at the price
   of a privileged namespace and a per-node port table — a price this ADR declines to pay, because the
   punch is a single flow that does not belong to any app pod.
4. **`natmap -e` is edge-triggered**: it runs only when `cmp_addr` reports a *change* (`hev_stun.c`).
   There is no heartbeat to consume — process liveness is the agent's business, and the mapping's
   death is invisible until the next reported change.
5. **qBittorrent's `announce_port` change does not re-announce, but a restart is not required.**
   `SessionImpl::setAnnouncePort()` only calls `configureDeferred()` (applying
   `lt::settings_pack::announce_port`); `reannounceToAllTrackers()` fires only on a listen-interface
   change or a system wake. The WebUI's `POST /api/v2/torrents/reannounce` with `hashes=all` *does*
   force `forceReannounce()` + `forceDHTAnnounce()` on every torrent (`applyToTorrents`, the
   `idList[0] == "all"` branch). So the port is applied at runtime, with no stop/edit/restart and no
   recheck window.
6. **The `natmapt` package's "random port" is random-within-a-range plus a redirect over the whole
   range** (`port_pointer=1` rewrites `a-b` to `-b a~b`; `src_dport` carries the range). `port 0` is
   rejected by its validation. The mechanism is sound but it exists to solve a problem this deployment
   does not have: on the router the source tuple never changes, so a fixed port keeps the public port
   stable for months.

## The decision

**The punch becomes a Kubernetes object, and the router becomes a dumb, self-healing actuator.**

- **`Punch` CRD** (new repo, one Go module, two binaries — see Consequences). Spec: `target`
  (`host:port`), `protocol` (TCP only), `bindPort`. Status: `state`, `publicIP`, `publicPort`,
  `innerPort`, `lastSeenAt`, `reason`. One CR per app, **in the app's own namespace**:
  `apps/qbittorrent-private/punch.yaml`, `apps/hath/punch.yaml` — the app dir is already a build root,
  and the ConfigMap the controller writes lands beside it, so no cross-namespace ownership and the
  app's registry row gains `deps:` on the punch infra row for ordering.
- **The cluster is the server.** A controller serves `GET /punches/desired` and accepts
  `POST /punches/status`, behind an Edge Gate HTTPRoute at `punch.example.com` with the App Registry's
  `machine` class (no browser auth; the credential is a bearer token). A `hosts.router.txt` line
  resolving that name to the Edge VIP `.64` keeps the whole exchange on the LAN: the router's own
  honk rule `domain(geosite: self-homelab) -> direct` precedes both `dip(geoip: private)` and the
  fallback, so no proxy and no Cloudflare are involved.
- **The router pulls, the cluster never dials it.** `punchd` every 15s: fetch desired → reconcile
  natmap child processes (start/stop, fixed `bindPort`, render the redirect) → POST status. Desired
  state lives in the cluster, so a router reboot self-heals on the next tick and the router needs no
  Kubernetes credentials. **An unreachable cluster is not an empty list**: on a failed fetch `punchd`
  keeps the current natmaps and reports "cannot reach the cluster"; only an explicit absence stops one.
- **Liveness is a deadline, not a connection.** The controller stamps `lastSeenAt` itself on every
  received status (the cluster's clock, not the router's), and marks the punch `down` when
  `now - lastSeenAt > 60s`. Two `reason`s are distinguished: the agent reporting its own natmap
  death (seconds) and the agent having vanished (up to 60s). Both alerts fire on the same condition.
- **The ConfigMap is the app-facing surface and the gate.** The controller writes `<name>-punch` in
  the Punch's namespace with the natmap schema (`{ip, port, inner_port, protocol}`) and an
  `ownerReference` to the CR, so deleting the CR garbage-collects it. Name and key are part of the
  contract, not an implementation detail: `<name>` is the CR's `metadata.name` and the content sits
  under the single key `punch.json`, which is what consumers open by name — a controller writing
  another key leaves the app blind, and the sidecar's only word on it is a WARN naming the key it
  expected (that gap is named in `infrastructure/punch/00-crds.yaml`, next to the one alert that
  covers the inverse shape). When the punch is `down` the ConfigMap is **deleted**, which means
  "the next start is blocked": a mount is sticky, so nothing in a RUNNING pod is stopped — but the
  file is re-read every tick, so the deletion IS visible to it, and that is why the sidecar's legacy
  HTTP fallback had to become an explicit mode (`PUNCH_FALLBACK_MODE`, default `prefer`) rather than
  an accident of the file being absent. A `down` punch must never resolve to the other hole's port.
- **Apps read a file, not an endpoint.** qBittorrent's `announce` sidecar reads the mounted
  ConfigMap (optional mount) and applies the port at runtime — `setPreferences(announce_port)`, then
  `torrents/reannounce?hashes=all` (fact 5). The applied port is a CACHE, never the source of truth:
  `announce_port` is read back from qBittorrent every tick, so a `qbittorrent-nox` that restarted
  inside the pod is re-applied and fully re-announced instead of looking applied. hath gains one
  source in its fork, `HATH_PUNCH_FILE`, and keeps the required mount (its client already refuses
  to start until the port is known), with the HTTP source kept for compatibility. No restarts
  anywhere on a port change.
- **TCP only, and the port lives in exactly one place.** The carrier maps TCP and UDP independently,
  so a UDP punch would produce a second public port the announce cannot express; both existing
  instances were already `udp_mode '0'`. `bindPort` is declared in the CR and rendered into the
  redirect by the agent — one number, no second copy in the router's config.

## Considered and rejected

- **Moving the punch into the cluster** (the shape this started as, and the reason the measurement in
  fact 3 exists). Refuted: the egress-gateway SNAT rewrites the port the redirect must match. The
  host-network escape hatch works, but it buys a privileged namespace and a per-node port table to
  relocate a single flow that has no reason to live with an app.
- **Pinning a punch pod to one node** to keep its tuple — the same conclusion, one node pin instead of
  one measurement. It also zeroes inbound on a drain.
- **Patching STUN discovery into qBittorrent** (the `qzgeek` fork: `cgnatmanager.cpp` +
  `cgnat_proxy.cpp`). The UDP half is elegant, but its TCP half is a 64-slot userspace relay whose
  port discovery reads the *source port* from an HTTP echo — valid only on a port-preserving CGNAT,
  which this line is not (fact 2). It is also qBittorrent-only, and replaces a maintained upstream
  binary with a fork of a ~500k-line application for one setting.
- **Sharing qBittorrent's socket** (`shareProcessNamespace` + `SO_REUSEPORT` theft via `pidfd_getfd`,
  plus `CAP_SYS_PTRACE` and root): unnecessary — the redirect remaps the port (fact 1).
- **Restarting qBittorrent on every port change**: fact 5 makes it unnecessary, and it would cost a
  fastresume recheck of ~6900 torrents (the 90-minute startup-probe budget exists for that).
- **Keeping the `natmapt` package** and only adding an API in front of it. It already does the DNAT
  correctly, but its declaration surface is UCI-on-the-device and its dead features (notify, DDNS,
  client scripts) are exactly what made the current contract opaque. The redirect **shape** it renders
  is worth copying; the `procd`-plus-`data.firewall` **mechanism** is not — its data is writable only at
  instance start, so one punch change makes fw4 rebuild the whole `inet fw4` table (measured ≈330 ms,
  plus ≈1 s of procd async delay), while an own table applies in 60–150 ms and touches nothing of
  production.
- **A central `Punch` list** (all CRs in one namespace, controller writing ConfigMaps across
  namespaces) — rejected in favour of per-app namespaces; the controller's RBAC is the price and is
  stated below.
- **HTTP delivery to the apps** (config stays a cluster endpoint): it keeps hath's fork untouched, but
  it preserves the polling-failure surface that produced the 404 incident. A mounted file cannot 404.

## Consequences

- **One new repository, two binaries.** A single Go module holds the CRD types and both entry points:
  `punchd` (router; the `net/punchd` package in `openwrt-feeds`, compiled into the firmware by the
  pin that `immortalwrt-image`'s `feeds.extra` holds) and
  `punch-controller` (cluster; image by ghcr, deployed from this repo). This repo still writes no
  application code — it vendors the CRD and deploys the controller. One PRE-EXISTING exception,
  named so the claim stays honest rather than absolute: qBittorrent's announce sidecar
  (`apps/qbittorrent-private/configmap.yaml`) is application code that predates this ADR and grew
  in this repo — a poller the repo already ran, which #355 turned from a fetch into a file read. It
  is the existing exception, not a precedent: new application code belongs in the new repository.
- **The repo lands the contract before the controller exists.** `infrastructure/punch/` carries the
  `Punch` CRD **hand-written** (`00-crds.yaml`), because there is no release to vendor from yet: it is
  the API contract in the direction the dependency runs, and `controller-gen` over that repository's
  types must reproduce it. The rest of that root is what does not need the image — the narrow
  `ClusterRole` below, the ClusterIP Service, the `punch.example.com` route, its scrape, and the
  three alerts (`PunchNoHeartbeat` — "the agent went quiet", `PunchAgentReportsDown` — "the agent
  reports its own mapping dead", `PunchNeverMapped` — "desired and never mapped"), guarded so they
  stay silent while no controller publishes metrics. The Deployment and its bearer-token Secret
  followed, while the image still did not exist: that is why the pivot row is `wait: true` and why the
  image must be published **before** the merge — a Deployment whose image does not exist is not inert,
  it crashloops in front of a route that is meant to be exercised with an empty desired list (migration
  order step 2). The `absent()`-shaped rule that was owed then has landed as
  `PunchControllerUnscraped`, written against the scrape's own `up` rather than against a punch
  metric: with zero `Punch` CRs the controller publishes no punch series at all (contractually), so a
  metric-absence rule would fire on a cluster that is working as intended.
- **RBAC that must stay narrow.** The controller writes ConfigMaps in namespaces it does not own, so it
  needs a `ClusterRole` limited to `configmaps` (get/list/watch/create/update/patch/delete) plus
  `punches`/`punches/status`. It must only ever write `<name>-punch` (`<name>` = the CR's
  `metadata.name`); the ADR is the contract, and the code should refuse anything else.
- **`bindPort` must be unique cluster-wide.** There is no admission webhook, so the controller validates
  it and reports `Down(reason=bindPortConflict)` rather than silently choosing another port.
- **Rendering the redirect: proven, by a self-owned table.** The agent renders one `table ip punch`
  into `/usr/share/nftables.d/ruleset-post/punch.nft` — fw4's auto-include, so no UCI — at
  `priority dstnat - 5`, applies it with `nft -f`, and verifies by reading the chain back. Three traps
  come with it: a re-included `chain` is `add chain` plus a duplicated rule, so the file opens with
  `destroy table ip punch`; `fw4 reload` only flushes `inet fw4`, so deleting the include never deletes
  the table and `punchd` must drop it explicitly; and a broken include aborts the whole nft batch
  atomically yet still leaves `fw4 reload` at exit 0 — hence the read-back. Two requirements follow for
  `punchd`: assert `firewall.@defaults[0].auto_includes` is not `0` (silently unrenders the include),
  and re-render on the first tick after a firmware upgrade, which overwrites `/usr/share`. A router
  reboot was **not** tested — what is known is that fw4 renders at `START=19`, so the include's rules
  precede every punch process, plus the measured ≈1 s async reload. Both mechanisms forwarded end to
  end from the VPS; `docs/research/punch/01-dnat-rendering.md` (#350) has the numbers.
- **The token has two homes.** A bearer token on the router (device-local secret, like
  `router-backup`'s) and in the cluster (SOPS, read by the controller). The route is reachable from the
  whole LAN, so the controller must validate the token on every call and treat the desired list as
  semi-public (it is port numbers and LAN targets, not secrets).
- **`natmapt` retires only at the end.** Its remaining instance (`27258 → 192.168.9.239:5201`, speed
  test) is not a cluster app; it migrates to a `Punch` too, and only then does the package go. The
  DDNS/notify features it carried are unused (nothing consumes the Cloudflare `ip4p` records or the
  ntfy/Telegram messages).
- **What stays unwatched**: nothing in the cluster can prove an outside host can connect, and the
  router does no hairpin. The status says "natmap reports a mapping and the agent is alive"; an
  external probe (the `vps-hk-langlang` half of a punch canary) remains a follow-up.
- **Proven live, 2026-11-26**: a `Punch` (`target 192.168.9.64:443`, `bindPort 27500`) came up as
  `up` with public port `38597`, and from `vps-hk-langlang` the punched port completed a TLS 1.3
  handshake with `CN=example.com` (verify 0) and answered `401` — carrier mapping → router fullcone →
  `table ip punch` → Edge VIP → the controller. Deleting the CR stopped the `natmap`, removed the
  table and closed the port again (three attempts, all refused). Two facts only a live run produces:
  the nft include's **directory does not exist** on a device that never had a punch (fw4 only reads
  it, so the agent must create it — fixed in `punchd`), and **a name whose public answer already
  exists stays cached in the router's resolver** after its route appears: a brand-new sibling name
  resolved to the Edge VIP within seconds while the pre-existing one still answered Cloudflare — it
  expired on its own ~25 minutes later (measured: the same query answered `192.168.9.64` without any
  router change). So a first rollout must allow for that window; restarting honk shortens it, and
  nothing else can.

## Migration order

1. The DNAT-rendering spike on the router (a spare port, its own table, no touch to the live
   instances).
2. `punch-controller` + CRD + the HTTPRoute + the router DNS line, serving **no punches yet** — the
   route and the token are exercised with an empty desired list.
3. `punchd` deployed with the *old* instances still running; its desired list starts empty, then gains
   one punch on a spare bind port, verified from the VPS end to end.
4. qBittorrent's punch moves onto the new path (ConfigMap optional, sidecar switched to the file);
   hath's fork ships `HATH_PUNCH_FILE` and its CR is added.
5. The `natmapt` sections are disabled one at a time, `qb-private`/`hath` last, with their
   `/www/natmap/` endpoint, their `/etc/config/natmap`, their LuCI app and their service: what retires
   is the *service*, not the package. **`natmapt` itself stays installed, because `/usr/bin/natmap` is
   the binary `punchd` execs once per punch** — removing the package would take both punches down. The
   dependency is stated where it is enforced (`openwrt-feeds`' `net/punchd` has `DEPENDS:=+natmapt`)
   and the image seed selects `natmapt` for that one reason, nothing else from it (no LuCI app, no
   notify/client subpackages). The speed-test section never had `enable`, so it needed no cutover.
   In the same change both apps' fallbacks are DELETED: the announce sidecar's `NATMAP_URL` and
   `PUNCH_FALLBACK_MODE`, and hath's `HATH_NATMAP_API_ENDPOINT`/`_INSTANCE`. `prefer` was exactly the
   mode in which a `down` punch's deleted ConfigMap silently became the other hole's port, and with no
   URL left both modes are the same — so the configuration simply stops choosing one.

## Amendment (2026-11-26): `down` writes a document, it does not delete the ConfigMap

The decision above says the controller DELETES `<name>-punch` when a punch is `down`, and that the
deletion "IS visible" to a running app because the file is re-read every tick. **The second half is
false, and it was measured rather than reasoned.** kubelet never removes a deleted ConfigMap's files
from a mounted volume.

On 2026-11-26 this cluster was watched through a deliberate punch outage (`punchd` stopped on the
router, the natmap children left running so the mapping itself stayed alive). Timeline, all UTC:

| 09:41:16 | `punchd` stopped |
| 09:42:24 | controller marks the punch `down` ("no status from the punch agent for 80s") and the ConfigMap is gone |
| 09:44:57 | **2.5 minutes later**, `/punch/punch.json` inside the `hath` pod is byte-identical to the file written at pod start |

The only trace of the deletion was a repeating pod event, `MountVolume.SetUp failed for volume
"punch" : configmap "hath-punch" not found`. The app could not see absence at all — so an app that
keyed on it kept announcing a dead port (both consumers did; hath has since grown a halt that reads the
content, and qBittorrent's sidecar was corrected in the same pass).

So `down` (and `pending`) now **write the same object with a down document** —
`{"ip":"","port":0,"inner_port":<bindPort>,"protocol":"tcp"}` — which is an UPDATE, and an update is
projected to the mount in ~60–90s. Consumers read the content of `punch.json` and never test for the
file. Nothing deletes the object except the CR's own deletion, through the `ownerReference`; the write
is skipped when the object already carries that document, so a steady state costs no writes.

What this costs, stated because the original text leaned on it: the gate — "a missing ConfigMap is
`CreateContainerConfigError`, the honest shape of *there is no punch to report*" — is gone. The object
exists from the controller's first reconcile, so a pod that starts while its punch is down now starts
and halts instead of never starting. That is why ADR-0045's bounded startup exit was replaced by the
same halt it applies at runtime: a pod that exits on "no mapping" is a CrashLoop, and the H@H tracker
treats a startup loop as an offence (`FAIL_STARTUP_LOOP`).

## Amendment (2026-12-17): the announce port is PERSISTED, so a boot does not re-announce

Fact 5 above is still true — setting `announce_port` does not re-announce — but its consumer had a
boot-shaped hole. `init_conf.py` deleted `Session\AnnouncePort` from `qBittorrent.conf` before every
start, "so a previous public port cannot be announced at boot". That made the sidecar's read-back
`none` on **every** start, so it applied the punch port and then issued
`torrents/reannounce?hashes=all` over **7,882** torrents. Measured on a plain pod restart — not a
cold NAS boot — 2026-12-16 19:00:50Z:

```
[announce] qBittorrent reports announce_port=none, the punch wants 38698 (last confirmed: none); applying
[announce] announce_port=38698 in effect after 0.1s; re-announcing all torrents
[announce] Re-announced every torrent with hashes=all (announce_port=38698)
```

Two facts in qBittorrent 5.2.0 (the image is `5.2.0_v2.0.12-ls458`) make that drain unnecessary:

- `announce_port` is a `SettingValue` under `Session\AnnouncePort`, and qBittorrent writes it
  whenever it is set — the live file carried `Session\AnnouncePort=38698` — then
  `initializeNativeSession()` → `loadLTSettings()` packs it into
  `lt::settings_pack::announce_port` at session load. A boot that finds the key gives libtorrent
  the public port, and the torrents' own startup announces already carry it.
- `SessionImpl::setAnnouncePort()` calls `configureDeferred()` only when the value **differs**, so
  applying an identical port does nothing — `hashes=all` was the whole effect of that boot path.

So `init_conf.py` now KEEPS the key, and `announce.py` treats its first successful tick with
`live == punch` as confirmation (`announce_port=N already in effect at the first tick; not
re-announcing`), exporting it as `qbt_punch_applied_port`. `hashes=all` survives only where fact 5
needs it: the port actually changed — a re-punch mid-run, or one that moved while the pod was down,
in which case qbt boots announcing the OLD port and the sidecar corrects at its first successful
tick. That count is exported as `qbt_punch_reannounce_total`, so a rollout proves "0 re-announces"
instead of offering no evidence either way.

The cost, stated because it is the trade: when the punch moved while the pod was down, the stale
public port is announced for the length of the boot — the sidecar cannot reach the WebUI until the
session load ends (4 m 34 s on 2026-12-16), so this is boot-length, not one 30 s tick. Closing it
would mean giving `check` the punch volume and reconciling the key at its own start; this ADR takes
the smaller change, because the punch port has been stable for months and the window ends at the
first successful tick. What this does not fix is #742's second stall: the drain is removed as an
amplifier, not identified as its cause.
