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
repo owns this instead of Flux is spec #183.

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

## Known flakiness (pending #168)

Under **concurrent large-blob pulls** (e.g. 3 nodes pulling the same image
during `talosctl upgrade-k8s` pre-pull), zot wedges per-upstream routes:
manifest requests return `INTERNAL_ERROR`, hang, or corrupt TLS
(`bad record MAC`). A zot app restart unwedges it every time. **Serial**
per-node pulls (`talosctl -n <node> image pull <ref>`) never corrupted. Do not
trust crane's `existing manifest` shortcut either — it skips blob upload when
the manifest alone is cached; force a full copy via pull-to-OCI-layout → push,
or verify with a real pull. `scripts/warm-registry.sh` does both: the root copies
are pull→push, and every warmed reference is then pulled completely on every
node.

## Triage chain

Cluster-wide DNS failures showing `operation not permitted` (EPERM on UDP/TCP
dials to service IPs) are almost never Cilium policy — check in this order:

1. `kubectl -n kube-system get pods -l k8s-app=kube-dns` — CoreDNS down? A
   registry outage manifests as CoreDNS `ImagePullBackOff` → zero kube-dns
   endpoints → EPERM everywhere (apps, CSI controllers, everything that dials
   by name).
2. `curl -k https://harbor.example.com:8443/v2/` — the registry answering? If
   not: TrueNAS up? zot app running (`app.query`)? A zot wedge needs an app
   restart (see above).

## Pointers

- Prefix taxonomy + admission rewrite: CONTEXT.md "Registry Mirror".
- Upgrade warm-up (root pause/etcd copies, every k8s minor step's image set, both
  installer schematics, then a full pull on every node): `bash
  scripts/warm-registry.sh` / `mise run warm-registry` — one command, #166.
- Autostart + concurrent-wedge root cause: ticket #168.
- The 2026-10-31 incident narrative (all three system-image wedges):
  `docs/superpowers/plans/2026-09-09-k8s-1-35-talos-1-14-upgrade.md`
  "Execution record".
