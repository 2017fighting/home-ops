# Registry ops (harbor.example.com = zot on TrueNAS)

The "Harbor" domain is a naming artifact: the registry is a **zot** app on the
TrueNAS VM (`truenas.example.com` = `harbor.example.com` = 192.168.9.163), port
8443, TLS cert publicly trusted. It is a pull-through cache for the prefixes in
CONTEXT.md "Registry Mirror", plus hand-pushed content. Anonymous **pull AND
push** are allowed — warming it needs no credentials.

Everything an operator needs lives here; the prefix taxonomy lives in CONTEXT.md
("Registry Mirror") and is not repeated.

## Layout rules that are not visible from outside

- **Project prefixes proxy on demand**: `harbor...:8443/<project>/<repo>` fetches
  from the mapped upstream on first request — slowly (the upstream path crosses
  the proxied WAN; first-fetch of a big image can take minutes and may time out
  client-side). Cached content answers fast.
- **Root-hosted copies**: a handful of images live at the registry ROOT (no
  project prefix — today `pause`, `etcd`). They exist because the Talos
  `registry.k8s.io` **mirror endpoint** on every node can only serve root paths:
  v1alpha1 `RegistryMirrorConfig` has no path rewrite, so the project-prefixed
  proxies can never back a mirror. A Talos bump that ships a new pause/etcd tag
  requires re-pushing that tag to the ROOT or every node wedges pulling it —
  `scripts/warm-registry.sh` does it: pull-to-OCI-layout from the `k8s/` proxy,
  then push to the root (`crane copy` is deliberately not used; see below).
- **Nodes cannot pull upstreams directly.** registry.k8s.io and friends are
  DNS-poisoned or blocked from every node (yes, including the "proxy" nodes
  cp-0/cp-1; cp-2 has no WAN at all). This is why every system image is pinned
  in the Talos machine-config template (`terraform/control-plane.yaml.tpl`):
  etcd, kubelet, kube-*, coredns, and the two Image Factory installer
  schematics. An un-pinned system image = a node wedged at boot or mid-upgrade
  (three separate instances of this during the 2026-10-31 upgrade).

## Operating zot (TrueNAS middleware API)

The declaration lives in the repo — `truenas/zot/` (compose, zot configuration, SOPS-encrypted
upstream credentials) — and `mise run tn-apply` is the one way it lands. Edit there, not in the
appliance UI. `scripts/tn-api.py` also takes `query`, `audit`, `start` and `stop` by app id, which
is the hand-operated half of the incident recipe below. `mise run tn-audit` answers "does the
appliance still agree?": compose, certificate binding (including that the key beside the cert is
*its* key) and the whole declared `config.json`, exit 0 clean / 1 drift / 2 cannot look. Why the
repo owns this instead of Flux is ADR-0022.

The API is WebSocket JSON-RPC at `wss://truenas.example.com/api/current` (plain REST endpoints
answer 404; file upload/download are the exception — they ride the HTTP side of the same
server). Protocol gotchas, each of which cost a debugging round once, and each now handled in
`scripts/tn-api.py` rather than rediscovered:

- requests need a `"jsonrpc": "2.0"` member or the server rejects them;
- the `Authorization: Bearer` header is IGNORED on the websocket (RPC) side — authenticate
  with an `auth.login_with_api_key` call (key: the `api-key` in the SOPS-encrypted
  `infrastructure/storage/truenas-csi-secret.sops.yaml`). It IS honoured on the HTTP side;
- mutating calls (`app.start` / `app.stop` / `app.update` / `app.create`) return a job id
  immediately — poll `core.get_jobs`, then read the app's state; the reply is not the result;
- `filesystem.put` / `filesystem.get` are pipe methods and fail with `Pipe … is not open` over
  the websocket: write via a multipart `POST /_upload` (a `data` part naming the method, then
  a `file` part), read via `core.download` + `GET /_download/<job>?auth_token=…`.

The one allowed exception to "the UI is a read-only view": an incident that needs the app
stopped or started. Do that through `tn-api.py`, then reconcile the declaration afterwards.

## What used to go wrong, and why it does not any more

Both failure modes were the old *arrangement's* fault, not zot's, and both are now addressed by
the declaration rather than by an operator remembering a ritual (ADR-0022).

- **A restart used to queue every cold pull.** With GC on and no schedule, every restart ran a
  full-tree sweep, one repo at a time, and on-demand syncs waited behind it — cold manifests took
  4m45s–7m57s and kubelet eventually gave up (#175). The declaration puts GC behind
  `gcTimeWindow` (UTC — see below), so a restart outside that window starts no sweep. Verified at
  the cutover: restart → `/v2/` 200 in ~1s → cold pull of an uncached image in 15s → **zero** GC
  lines in the log.
- **Concurrent large-blob pulls could corrupt a route** (`INTERNAL_ERROR`, hangs, `bad record MAC`)
  and only a restart cleared it (#168). zot ≥2.1.15 rewrote the on-demand engine — singleflight,
  a deadline per attempt, deduplicated background retries, streamed blobs — and at the cutover
  three nodes pulling the same uncached ~250 MB image at once finished in 14–16s with no errors.
  The serial-pull habit in `scripts/warm-registry.sh` is kept anyway: it costs nothing and it is
  still the calmer way to warm a mirror.

Still true, and worth knowing before trusting a 200:

- **A manifest answering does not mean the blobs arrived.** `crane copy`'s "existing manifest"
  shortcut is why `scripts/warm-registry.sh` does pull-to-OCI-layout → push and then a **full pull**
  on every node. Keep that.
- **The first fetch of an uncached image crosses the proxied WAN** and can take minutes, or outlast
  the client that asked. Nothing is wrong when that happens; retry, or warm it deliberately.
- **Upstreams wobble, and zot's error text can mislead.** A failed auth call to an upstream is
  reported as `unauthorized access. check credentials` — check the upstream's reachability from
  the NAS before touching the credentials file. Retries are capped at 2 attempts / 60s precisely so
  this surfaces as an error instead of a hang.

## Certificates

Unattended, and deliberately not copied (ADR-0022):

- zot serves `/etc/certificates/<name>.crt` straight off the appliance, through a **read-only bind
  mount** of TrueNAS' own directory. There is no second copy anywhere.
- TrueNAS' ACME renewal is **in place**: same certificate object, same name, same path, only the
  file contents are rewritten. That is what makes a date-stamped file name stable — the date is
  cosmetic and never changes on renewal.
- zot re-reads the file (hot reload since v2.1.15, fsnotify with a debounce), so a renewal needs no
  restart. **A re-pointed symlink would NOT be picked up** — the watch binds to the resolved inode —
  which is exactly why this is a bind mount of the real directory and never a link.
- The success line (`TLS certificate reloaded`) is logged at **`debug` only**. Verify a rotation by
  fingerprint (`openssl s_client … | openssl x509 -noout -fingerprint -sha256`), not by grepping an
  `info`-level log. A safe way to exercise the path: rewrite the file with its own bytes
  (`cp -p f /tmp/c && cat /tmp/c > f`) — content unchanged, so a failed reload cannot serve anything
  wrong — then confirm `RestartCount` did not move.
- `mise run tn-audit` checks the pair the *live* config names: both files present, the certificate
  more than 7 days from expiry (the file's `notAfter`, not the certificate object's), and the key
  beside it being *its* key.

## Garbage collection, retention and growth

`config.json` in the declaration — read `truenas/zot/README.md` beside it, JSON cannot comment
itself — carries:

- `gc: true` with `gcDelay`/`gcInterval` and a **`gcTimeWindow` in UTC**. `18:00-22:00` UTC is
  **02:00–06:00 Asia/Shanghai**; the window is evaluated with `now.UTC()`, so the container's `TZ`
  is a red herring. Convert before changing it (`local − 8h`).
- `retention` with `dryRun: false` (since 2026-11-05). The one dry-run night proved the sweep
  stays in its window (02:00:01 start, 120 repos, 31 min), blocks nothing (zero elevated status
  codes in the window) and had **no** manifest candidates — a pull-through cache keeps everything
  tagged and the policy never deletes tags. Orphaned-blob reclaim is real from the first night
  after that; `gcDelay` (24h) and `retention.delay` (14d) are the guard-rails. History and the
  numbers: #179 and #168.
- `retention.delay` is **blob age**, not "last pulled": untagged content younger than the delay is
  never considered.
- No capacity cap, on purpose (ADR-0022): zot's caps are store-wide, push-path only, and `maxRepos`
  refuses new repositories. And be precise about what the retention policy bounds: **nothing, at
  the store level**. Tags are never deleted (`keepTags` unset), the first real night collected
  zero orphaned blobs across 120 repositories — so old image versions accumulate and growth is
  bounded by pool headroom alone (43G of 15T free at 2026-11-06). The day that matters, the lever
  is a `keepTags` rule; deliberately not set, because a cache's value is that the tag you ask for
  is already there.

## The image pin, and why it is `tag@digest`

The compose pins `repo:v2.1.23@sha256:…`. The digest is what lets docker resolve the image
**without a pull** — the appliance's daemon has no proxy, so a tag-only pin sends it to the network
and fails, which cost 8 minutes of downtime at the cutover. The tag is kept because the config
schema that `tn-api.py` validates against is looked up by it.

Consequence for upgrades: `tn-apply` can re-create the registry, but it cannot fetch a new zot
version. Bumping the pin means getting the image onto the box first — pull it through the registry
it serves, or copy it from a host with egress.

## Triage chain

Cluster-wide DNS failures showing `operation not permitted` (EPERM on UDP/TCP
dials to service IPs) are almost never Cilium policy — check in this order:

1. `kubectl -n kube-system get pods -l k8s-app=kube-dns` — CoreDNS down? A
   registry outage manifests as CoreDNS `ImagePullBackOff` → zero kube-dns
   endpoints → EPERM everywhere (apps, CSI controllers, everything that dials
   by name).
2. `curl -k https://harbor.example.com:8443/v2/` — the registry answering? If not: TrueNAS up?
   `uv run --script scripts/tn-api.py query` says whether the app is running and whether the
   declaration still matches. If it is wedged, `tn-api.py stop` + `start` (never a UI click: that
   is drift) — but check the *upstream* first, since a dead upstream also answers nothing (§ above).

## Pointers

- Prefix taxonomy + admission rewrite: CONTEXT.md "Registry Mirror".
- Upgrade warm-up (root pause/etcd copies, every k8s minor step's image set, both
  installer schematics, then a full pull on every node): `bash
  scripts/warm-registry.sh` / `mise run warm-registry` — one command, #166.
- Why the repo owns this app, and what it cost to learn: ADR-0022. The concurrent-pull and
  restart-sweep history: #168 and #175.
- The declaration itself, and the three settings JSON cannot explain: `truenas/zot/README.md`.
- The 2026-10-31 incident narrative (all three system-image wedges):
  `docs/superpowers/plans/2026-09-09-k8s-1-35-talos-1-14-upgrade.md`
  "Execution record".
