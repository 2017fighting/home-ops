# homarr retired: the dashboard goes, its hostname waits for the replacement

Status: Accepted (2026-12-09). Follows the retirement pattern of
[ADR-0023](0023-retire-hapi-hub.md), [ADR-0031](0031-retire-javdb-rss.md) and
[ADR-0036](0036-retire-eight-unused-apps-for-node-memory.md) — a live row, a route, a
derived edge surface, a PVC and a `Database` — and amends nothing: no term in `CONTEXT.md`
changes shape here. It reads [ADR-0055](0055-pvc-snapshots-are-a-storageclass-tier.md) (the claim this app's
`/appdata` sits on, and the one chart-named claim in the cluster) and
[ADR-0051](0051-public-edge-is-an-allowlist.md) (why `home.example.com` was tailnet-only and
leaves nothing behind in Cloudflare).

## The problem

`homarr` was the house dashboard: `home.example.com`, an app-native OIDC client against
Authelia, a 1Gi `/appdata` claim of SQLite state and uploaded icons, its own `pg-homarr`
database and valkey db 4. It replaced `glance` on 2026-11-13 and has been Ready since.

It is also the app the operator stopped opening. The measured cost on 2026-12-09, before
anything was removed:

| what | measured |
|---|---|
| `HelmRelease/homarr` | `Ready` 25d, `app-template 5.3.0+0e13b1456564`, `image v2.16.0` |
| the pod | 228Mi actual, requests 200m / 512Mi, limit 704Mi |
| `/appdata` | `homarr-appdata` 1Gi on `truenas-nfs-snap30d`; PV `pvc-f92707b8-3f72-452a-bb88-f4112d7d961f`, `Retain` |
| cnpg | database `homarr` 17 MB, role `homarr` (managed by `cluster-pg.yaml`) |
| valkey | db 4 of the shared instance (`authelia`=1 `outline`=2 `immich`=3) |
| authelia | OIDC client `homarr`, and a `bypass` rule for `home.example.com` |

Not one line of that is a client. A dashboard is judged by whether it gets opened, and this
one does not — which is the "cost without a client" shape ADR-0023 taught this repo to name,
in its smallest instance so far.

## The decision

**Retire it end to end rather than scale it to zero.** ADR-0023 already settled why: a
0-replica app with a live row, route, image and renovate group is indistinguishable from a
broken one, and asks every future audit what it is for.

- **The app and its registration move together.** `apps/homarr/` (HelmRelease, HTTPRoute,
  ConfigMap, the `homarr-appdata` PVC document, the SOPS Secret) and the App Registry row go
  in one commit, because lint check 1 keeps them 1:1 and check 4b keeps the row's Gate Class
  and authelia's `access_control` in step — the `bypass` entry for `home.example.com` cannot
  outlive the row that justified it.
- **The database trio goes too, as one unit.** The DB Sets Model (check 3) holds three
  declarations of "this app has a database": `pg-homarr.yaml`, `role-password-homarr.sops.yaml`
  and the `homarr` entry under `spec.managed.roles`. `databaseReclaimPolicy: delete` means
  deleting the CR is `DROP DATABASE`, which is the intent — 17 MB of dashboard settings.
- **The authelia OIDC client goes; the redirect does not.** `client_id: homarr` and its
  digest are deleted with the app. `session.default_redirection_url` stays pointed at
  `https://home.example.com`, because the operator is deploying a replacement dashboard on
  that name right after this lands, and a bare portal visit landing on the replacement beats
  landing on the login page's blank state. **The window is named rather than hidden:** between
  this retirement and that deploy the name is an HTTPRoute nobody owns (Envoy answers 404) and
  it never had a public DNS record at all (tailnet-only, ADR-0051), so the only broken path is
  "open the portal and press nothing else". ADR-0036's omniroute gap is the predecessor of
  this shape, and the same judgement applies: waiting would pin the removal to an unscheduled
  deploy.
- **No state is kept.** `/appdata` is a dashboard's own SQLite file and icons; the database is
  its settings. The class is `Retain`, so the PVC is deleted and the PV survives as `Released`
  — deleted by hand afterwards, with the TrueNAS dataset and its snapshot task **reported, not
  touched**, exactly as ADR-0036 did (`docs/storage-snapshots.md` › "Retain means ..."):
  a `Delete` never runs on a `Retain` class, so `deleteSnapshotTaskForDataset` never runs
  either, and the dataset outliving the PV is the documented consequence rather than a leak.
- **The prune markers are disarmed, so the cluster work is by hand and in order.** From the
  App Registry's own header: removing a row collects nothing, because the rendered
  Kustomization carries `kustomize.toolkit.fluxcd.io/prune: disabled` (and the operator's own
  marker). The runbook, per app, is
  `flux delete kustomization homarr -n flux-system` (the finalizer prunes the app's objects and
  helm-controller uninstalls the release) → `kubectl delete ns homarr` →
  `kubectl -n database delete database pg-homarr` → delete the `Retain` PV by hand. **The
  `Database` CR goes before the `managed.roles` row**: `DROP ROLE` fails while the role still
  owns objects, and the database is where its objects live.
- **The audit fixtures follow the capture.** `ns.json`, `pvc.json`, `pv.json` and
  `volumeattachment.json` lose `homarr`'s objects in the same commit (ADR-0031's coupling).
  `pvc.json`'s `helm.toolkit.fluxcd.io/name` sample has no live producer left — ADR-0055
  extracted every chart-created claim into a file of its own, and homarr's was the last one
  (ADR-0036 had made it the exemplar when gitea's capture was retired). The acceptance path
  survives in `pvc-audit.py` because re-inlining a `persistence:` block would resurrect the
  generator silently, so the sample is **kept and marked synthetic** (`outline-legacy-inline`)
  rather than passed off as a capture or dropped with the coverage.

## Alternatives rejected

- **Scale it to zero and keep the row** — ADR-0023's rejection, unchanged: a 0-replica app with
  a live registration, a route, a tracked image and a database is a page of lies that only
  grows.
- **Keep the `pg-homarr` database and the `/appdata` claim for the replacement** — rejected:
  the replacement is not specified, and homarr's SQLite file is homarr's schema. A "just in
  case" claim on a `snap30d` class is exactly how the next cleanup task is created, and the
  dataset chain is written down here instead.
- **Remove `default_redirection_url` until the replacement lands** — rejected by the operator:
  the name is coming back within days, and the blank portal is the worse of two states.
- **Wait for the replacement before retiring** — rejected: it pins a removal on an unscheduled
  deploy, and the gap it would avoid is one 404 on a portal the operator does not use as an
  entry point.
- **Delete the `helm.toolkit.fluxcd.io/name` fixture sample with the app** — rejected: the rule
  still exists in `pvc-audit.py`, and an untested acceptance path is worse than a synthetic
  fixture that says so in `scripts/tests/fixtures/README.md`.

## Consequences

- The cluster loses a dashboard, a 1Gi claim, a 17 MB database, a valkey db index (4 is free
  again), an authelia OIDC client and one `bypass` hostname. Requests drop by 200m / 512Mi;
  actual by ~228Mi.
- `home.example.com` answers 404 until the replacement dashboard deploys, and
  `default_redirection_url` — which no check validates — points at it meanwhile. This is the
  one sentence to read before wondering why a bare portal visit is empty.
- The `helm.toolkit.fluxcd.io/name` label family has no live producer in this cluster. If an
  app ever declares `persistence:` without `existingClaim`, `pvc-audit` will see the claim it
  creates; that is the reason the fixture outlived the app.
- `scripts/pvc-audit.py`'s provenance list says so in place, next to the generator it describes.
- The rate of departure is unchanged from ADR-0036's lesson applied to one app: the state this
  deletes was 17 MB and 1Gi, and the residue it removes was a route, a client, a database, a
  claim, an image in renovate and three lint couplings.

## Measured, after the live run

To be appended once the runbook above has run on `home` — the same table as "The problem",
re-taken, plus the two counting lines (`ns-audit`, `pv-audit`, `pvc-audit`) on that day.
