# oh-my-mdc retired: javdb's API moved, and the scraper goes rather than being patched

Status: Accepted (2026-12-15). Follows the retirement pattern of
[ADR-0023](0023-retire-hapi-hub.md), [ADR-0031](0031-retire-javdb-rss.md),
[ADR-0036](0036-retire-eight-unused-apps-for-node-memory.md) and
[ADR-0064](0064-retire-the-homarr-dashboard.md) — a live row, a route, a gate entry, a substrate
row and a `Database`. Amends [ADR-0001](0001-hybrid-storage-model.md)'s co-mount set (in place, as
its amendments already do). Reads [ADR-0080](0080-legacy-data-parks-in-a-non-app-database.md) for
where the scraped metadata actually lives, and [ADR-0051](0051-public-edge-is-an-allowlist.md) for
why nothing on the public edge is affected.

## The problem

`oh-my-mdc` was the JAV metadata scraper: one Go binary with an embedded frontend and Postgres,
three loops (poll / reconcile / sidefx), and a wizard for six integrations. Two surfaces by design
— a gated human page at `mdc.<zone>` and a ClusterIP name qBittorrent's autorun hook posts back to
— over the shared Hardlink Substrate mount, hardlinking completed downloads into the Jellyfin
library.

**It stopped being able to do its job.** javdb's API changed and the capture the app speaks to no
longer matches; the operator has no time to re-capture it, and may not reuse this codebase at all —
a replacement is more likely than a fix. That is a different judgement from ADR-0031's (`javdb-rss`
had lost its *use*), and the same conclusion: an app whose upstream contract is broken and whose
successor is undecided becomes either a page of lies or a rewrite in place, and a rewrite in place
begins by clearing the ground.

Measured on 2026-12-15, before anything was removed:

| what | measured |
|---|---|
| `HelmRelease/oh-my-mdc` | `Ready` 42d, `app-template 5.4.0+40269a78a91c`, release `oh-my-mdc.v23`, image `0.6.1` |
| the pod | 106Mi actual, requests 10m / 48Mi, limit 192Mi |
| `mdc.<zone>` | `edge: gated` → a Casdoor Site, one `gate` application redirectUri, one `caswaf-handler` hostname |
| substrate | PVC `media` in `oh-my-mdc` → PV `media-hardlink-substrate-oh-my-mdc` (`Retain`), 42d |
| cnpg | database `oh-my-mdc` 14 MB / 18 tables; role `oh-my-mdc` (managed by `cluster-pg.yaml`) |
| the data itself | `subscription` 3 rows, `actor` 9, `task_version` 916, `side_effect` 21 — and `javdb` **0** |
| manifests | 4 (HelmRelease, HTTPRoute, VMPodScrape, VMRule — the four-loop alert family) |

The `javdb` table being empty is the fact that decides the data question below: the scraped title
metadata this app worked from lives in the separate `javdb` database parked by ADR-0080, not here.
What is here is the want list, the integration config and the task history.

## The decision

Retire it end to end, and keep none of its state.

- **The app and its registration move together.** `apps/oh-my-mdc/` (HelmRelease, HTTPRoute,
  VMPodScrape, VMRule) and the App Registry row go in one commit — lint check 1 keeps them 1:1, and
  the row's deps (`storage`, `infra-database-cluster`, `reflector`, `qbittorrent-private`,
  `jellyfin`) exist only because this row did.
- **The database trio goes too, as one unit.** The DB Sets Model (check 3) holds three declarations
  of "this app has a database": `pg-oh-my-mdc.yaml`, `role-password-oh-my-mdc.sops.yaml` and the
  `oh-my-mdc` entry under `spec.managed.roles`. `databaseReclaimPolicy: delete` means deleting the
  CR is `DROP DATABASE`, which is the intent — 14 MB of a want list nothing will poll.
- **The substrate row goes, and the pair is deleted by hand.** ADR-0001's co-mount set is now six.
  Both rendered objects carry the prune markers, so the rendered PVC + PV survive the row
  (`clusters/home/hardlink-substrate.yaml` owns the runbook); the NFS data on TrueNAS is never
  touched by any of it.
- **The gate entry goes with the name.** `apps/casdoor/init-data-configmap.yaml` loses the
  `https://mdc.<zone>/caswaf-handler` redirectUri and the `mdc.<zone>` Site; `caswaf-handler.yaml`
  loses the hostname. Nothing lint-checks that pairing (the file says so itself), which is exactly
  why it is named here — a Site whose host has no route is the shape `lldap`'s retirement left
  behind. The **live** Site is deleted by hand: init-data merges named fields onto existing objects
  and never deletes one.
- **No state is kept.** Not the database, not a dump, not the image tag: there is no successor to
  roll back to, and the want list's value *was* the feeds the scraper no longer reads. The published
  images stay in `ghcr.io/2017fighting` (unreferenced they cost nothing, and deleting versions is
  irreversible), and the `ghcr.io/2017fighting/**` renovate rule stays because three other apps'
  images use it.
- **The audit fixtures follow the capture.** `ns.json` loses the namespace in the same commit
  (ADR-0031's coupling, ADR-0023 before it). `pvc.json`/`pv.json` need no edit: the claim this app
  held was the substrate's, and that template is asserted as a template rather than captured.

## Alternatives rejected

- **Scale it to zero and keep the row until the re-capture** — rejected, ADR-0023's argument
  unchanged: a 0-replica app with a live row, route, gate entry, image and database asks every
  future audit what it is for, and this repo already has the vocabulary to prove nobody reads it.
- **Declare the app broken and leave the row for a later fix** — rejected: the row is what renders
  the namespace and the Kustomization, so "leave it" means the pod keeps polling a dead API and
  firing its own alert family (the four loops' `l_loop_last_success_unix_seconds` budgets) at
  whoever is on call. Two of those alerts are already impossible to clear while javdb's capture is
  wrong — the "credential is being rejected" rule reads a permanent 401/403 as a dead token, and a
  capture mismatch arrives as exactly that.
- **Keep `pg-oh-my-mdc` as a legacy data park (ADR-0080's shape)** — rejected on the measurement:
  `javdb` 0 rows means nothing scraped is in here, and a 3-row want list plus task history is not
  the "four years of metadata" case that earned the park. A replacement will bring its own schema,
  and `pg-javdb` already holds the data worth keeping.
- **Keep the Casdoor Site so a replacement can reuse `mdc.<zone>`** — rejected: the replacement's
  name is not decided, and an unused Site pointing at a host with no HTTPRoute is the lldap shape
  this same commit has to get right. Re-adding it is one entry in the same two files when the
  replacement registers.
- **Delete the app before merging the row removal** — rejected on the mechanism: the App Registry
  reconciles every 5m and its rendered Kustomizations are prune-disarmed, so a hand-deleted
  Kustomization comes back within the tick while `main` still has the row. Merge first, then delete.

## Consequences

- The cluster loses a service with no replacement: releases are no longer filed into the Jellyfin
  library, and the four integration credentials the app held (M-Team key, qBittorrent, Jellyfin,
  Telegram) become unused rather than rotated.
- `mdc.<zone>` stops resolving to anything: no HTTPRoute, no Site, no `caswaf-handler` hostname.
  Nothing on the public edge changes — the row never carried `public: true`, so the Cloudflare root
  derives nothing from it and needs no apply.
- `apps/*/vmrule.yaml` drops to the app-local rules that still have a subject; two comments that
  cited `apps/oh-my-mdc` as the precedent for refusing `absent()` now say it was retired, because
  the shape outlives the app.
- Requests drop by 10m / 48Mi (actual ~106Mi), one database's 14 MB ends, one 100Ti-static PV and
  its claim go, and one gated hostname leaves the gate's Site set.
- The retired role is **not** in `cluster-pg.yaml` any more, and cnpg will not reap it (ADR-0064's
  first lesson): `DROP ROLE oh-my-mdc` by hand, after the database is gone — `DROP ROLE` fails
  while the role owns objects.

## The runbook, after the merge

Prune is disarmed on both the rendered Kustomization and the substrate's pair, so nothing is
collected by merging. Per ADR-0064's measured order (app → namespace → database):

```sh
flux delete kustomization oh-my-mdc -n flux-system   # finalizer prunes HR/HTTPRoute/Secret, helm uninstalls
kubectl delete ns oh-my-mdc                          # takes the `media` PVC (the namespace's own objects)
kubectl -n database delete database pg-oh-my-mdc      # expect NotFound: the infra Kustomization prunes (see the measured section)
kubectl -n database exec -i pg-1 -c postgres -- psql -U postgres -c 'DROP ROLE "oh-my-mdc"'
kubectl delete pv media-hardlink-substrate-oh-my-mdc  # `Released` after the PVC went; data on TrueNAS untouched
```

The `Database` CR's finalizer waits for the app's connections to drop, so it can sit with a
`deletionTimestamp` until the pod is gone — either order converges. Then delete the Casdoor Site
`mdc.<zone>` by hand (admin UI, owner `people`); the init-data edit has already removed it from the
declared set, so the next pod restart or reconcile will not bring it back.

Read back: `kubectl get ns oh-my-mdc` → `NotFound`, `kubectl -n database get database` → no
`pg-oh-my-mdc` row, `kubectl get pv | rg media-hardlink` → the six rows the substrate still renders,
`kubectl -n oh-my-mdc get all` → `No resources found`, and `bash scripts/validate.sh` green.

## Measured, after the live run (2026-12-15)

The merge landed as `486a3e9b`, the App Registry's renderer dropped the row, and then the runbook
above ran by hand — in the order written, with two corrections it earned:

| what | before | after |
|---|---|---|
| `Kustomization/oh-my-mdc` | the app's, `42d` | deleted by hand; its finalizer pruned the inventory and helm-controller uninstalled `oh-my-mdc.v23` — `kubectl -n oh-my-mdc get all,httproute,secret` → `No resources found` |
| the pod | `1/1 Running`, 24h | gone |
| the namespace | `oh-my-mdc` | deleted; cluster-wide namespaces 50 → 49 |
| cnpg database | 14 MB / 18 tables | **already dropped before the runbook's step 3** — see (1); databases 15 → 14 |
| cnpg role | `oh-my-mdc` | `DROP ROLE` by hand, `pg_shdepend` 0 before it; 0 roles matching `%mdc%` |
| substrate pair | PVC `media` `Bound`, PV `Retain` | the PVC went with the namespace, the PV stood `Released` and was deleted by hand; `media-hardlink-substrate-*` volumes 7 → 6 |
| casdoor Site | 25 rows, `mdc.<zone>` among them | **survived the merge**, deleted through the API — see (3); 24 rows |
| casdoor gate `redirectUris` | named `mdc.<zone>/caswaf-handler` | the field was overwritten by the next init-data merge, as ADR-0081 predicted — 0 `application` rows matching `%mdc%` |
| `mdc.<zone>` | answered | **NXDOMAIN** — CoreDNS's `k8s_gateway` answers from live routes (ADR-0081's correction to its own "404") |

**1. The Database CR never reached the runbook, because the infra Kustomization prunes.**
`infrastructure/database/cnpg-cluster` is applied by `infra-database-cluster` — the infra pivot, not
an App Registry row — and that Kustomization has no prune marker. Dropping the two files from its
`kustomization.yaml` therefore deleted `pg-oh-my-mdc` on the merge reconcile, and the
`cnpg.io/deleteDatabase` finalizer ran `DROP DATABASE` right there: step 3 answered `NotFound`, and
`pg_database` had no `oh-my-mdc` when the role was dropped. This is the **opposite** of ADR-0064's
ordering experience, and the difference is ownership rather than luck: the app's own objects are
prune-disarmed by the App Registry template, the infrastructure's are not. The step stays in the
runbook because a CR *can* survive (a removed finalizer, a suspended Kustomization), but a reader
following it should expect `NotFound` and not read that as "somebody already hacked at the cluster".

**2. cnpg still does not reap a role that leaves `managed.roles`.** Second measurement of ADR-0064's
first lesson: the Cluster reconciled healthy with `oh-my-mdc` still in `pg_roles`, no condition and
no event saying so. It owned nothing (`pg_shdepend` 0, because the database that owned its objects
went with the CR), so `DROP ROLE "oh-my-mdc"` was plain and succeeded. That list declares roles; it
does not delete them, which is now two retirements' worth of evidence rather than one.

**3. The Site is removable without the UI — and the shape is what costs the time.** ADR-0069 and
ADR-0081 both end this step with "delete it in the UI", which is why it kept being a manual errand.
It is a single API trick, and the four ways to get it wrong are all misleading:

```sh
kubectl -n casdoor port-forward svc/casdoor 8000:8000 &
ZONE=${ZONE:?the Cluster Domain, ADR-0082 — a substitution, never a literal in this repo}
PW=$(sops -d apps/casdoor/casdoor-secret.sops.yaml | python3 -c 'import sys,yaml;print(yaml.safe_load(sys.stdin)["stringData"]["CASDOOR_INIT_ADMIN_PASSWORD"])')

# `type=login` is REQUIRED. Without it /api/login answers HTTP 200 with
#   {"status":"error","msg":"unknown response type: "} — which reads like a bad password.
curl -s -c /tmp/cj -X POST 'http://localhost:8000/api/login?type=login' \
  -H 'Content-Type: application/json' \
  -d "$(python3 -c 'import json,sys;print(json.dumps({"application":"app-built-in","organization":"built-in","username":"admin","password":sys.argv[1],"autoSignin":True,"type":"login"}))' "$PW")"

# COOKIE auth only. The login response's `data` is a session id, not an access token: sending it
# as `Authorization: Bearer …` answers "Access token doesn't exist in database".
curl -s -b /tmp/cj "http://localhost:8000/api/get-site?id=people/mdc.$ZONE" > /tmp/site.json

# delete-site takes the Site OBJECT as its body, not the `id` query — an empty body answers
# "invalid JSON: unexpected end of JSON input".
python3 -c 'import json;print(json.dumps(json.load(open("/tmp/site.json"))["data"]))' > /tmp/site-body.json
curl -s -b /tmp/cj -H 'Content-Type: application/json' -X POST \
  http://localhost:8000/api/delete-site --data-binary @/tmp/site-body.json
# → {"status":"ok","data":"Affected"} ; read back `select count(*) from site` → 24
```

**4. There was no TrueNAS half, and that is a property of the substrate, not of this app.** ADR-0064's
third lesson was a CSI-provisioned claim, its `snap30d` dataset, its snapshot task and its NFS share.
The Hardlink Substrate pair is a **static** NFS PV (ADR-0001): no driver, no `volumeHandle`, no
dataset behind it, so deleting the PV had nothing on the appliance to clean and
`mise run dataset-audit` stays quiet.

Audits on the same day: `pvc-audit` OK (49 claims, 0 unexplained) and `va-audit` OK (42 attachments,
none dangling or stuck). `ns-audit` reports one namespace — `rauthy`, declared nowhere and not this
change — and `pv-audit` reports two `Released` `csi.truenas.io` volumes whose `claimRef`s are
`database/pg-cluster-1` and `-2`, the cluster ADR-0080 parks data from. **Nothing in either finding
names `oh-my-mdc`**, which is the point of running them: the retirement left no residue the family
can see.
