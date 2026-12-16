# dynacat retires: the dashboard, its hostname and the discovery vocabulary go

Status: Accepted (2026-12-14). **Amended 2026-12-14**: the `Retain` dataset and its snapshot task
were destroyed the same day rather than left standing — see the amendment at the end. Supersedes
[ADR-0065](0065-dynacat-replaces-the-house-dashboard.md) and
[ADR-0066](0066-the-dashboard-discovers-itself.md) in whole. It amends one sentence of
`CONTEXT.md`'s **User Directory** term — the group-contract list loses `dynacat`'s
`allowed-groups` — and it reads [ADR-0051](0051-public-edge-is-an-allowlist.md) (why
`home.example.com` never had a public DNS record),
[ADR-0055](0055-pvc-snapshots-are-a-storageclass-tier.md) (the claim's `snap30d` tier and
`Retain` policy), and
[ADR-0069](0069-casdoor-holds-the-directory.md)/[ADR-0077](0077-casdoor-issues-the-tokens.md)/[ADR-0078](0078-the-gate-answers-from-casdoor.md)
(the three decisions that moved identity to Casdoor and made this dashboard superfluous). It
does **not** retire Authelia: ADR-0078's fourteen-day soak stands and `casdoor-migration-plan.md`
§17.5 remains its own change (both plan and soak were closed on 2026-12-16 by ADR-0085: the soak was
cancelled and Authelia retired together with Casdoor).

## The problem

ADR-0064 left `home.example.com` waiting for a replacement dashboard; ADR-0065 shipped `dynacat`
there on 2026-12-09 — an app-native OIDC client, a 1Gi config claim — and ADR-0066 added a
`discovery` sidecar that rendered its pages from HTTPRoute annotations. It has been Ready since.

It is also the app the operator replaced with Casdoor's own UI. Between 2026-12-09 and
2026-12-14 the identity work put the directory (ADR-0069), the OIDC clients (ADR-0077) and the
gate (ADR-0078) into Casdoor, and the thing the operator opens to get from "me" to "my apps" is
`casdoor.example.com`'s application list — which needs no second login, no per-page audience
model and no group vocabulary of its own. A dashboard is judged by whether it gets opened, and
this one does not: ADR-0023's "cost without a client", in the instance with the most moving
parts so far.

Measured on 2026-12-14, before anything was removed:

| what | measured |
|---|---|
| `HelmRelease/dynacat` | `Ready`/`True`, release `dynacat.v12`, `app-template 5.4.0` |
| the pod | `2/2 Running`, 0 restarts, 23h old; 1m CPU / 29Mi actual |
| its requests / limits | app 20m / 128Mi, sidecar 5m / 32Mi; limits 512Mi and 128Mi |
| `dynacat-config` | 1Gi `ReadWriteOnce`, `truenas-nfs-snap30d`, PV `pvc-e3f26587-…`, `Retain` |
| authelia | OIDC client `dynacat`, claims policy `dynacat`, `bypass` for `home.example.com`, and `session.default_redirection_url` pointing at it |
| casdoor | Application `dynacat`, a Site for `home.example.com`, and its entry in the `gate` application's `redirectUris` |
| the discovery loop | 24 route files carrying `dynacat/*` annotations, a ServiceAccount + ClusterRole/Binding, one python sidecar |
| the tree | 7 files in `apps/dynacat/` |

## The decision

**Retire it end to end, and retire `home.example.com` with it.** The name is not left waiting for
a third dashboard: here the replacement for a dashboard is the identity provider, and it is
already deployed.

- **The app and its row move together.** `apps/dynacat/` (HelmRelease, HTTPRoute, two
  ConfigMaps, the PVC document, the SOPS Secret) and the App Registry row are one commit,
  because check 1 keeps the directory and the row 1:1.
- **The name retires whole**: no route (the app is gone), no Authelia `bypass` entry, no Casdoor
  Site, no `home.example.com/caswaf-handler` in the gate application's `redirectUris`, and no
  `session.default_redirection_url` — a bare portal visit lands on the login page's blank state
  again. This deliberately does NOT repeat ADR-0064's "keep the redirect through the 404 window":
  that decision assumed an imminent producer. There is no future producer of this name, and a
  redirect to Casdoor would be a bookmark with a session cookie's lifetime.
- **The Casdoor side moves as one unit**: the `dynacat` Application, the `home.example.com` Site,
  the gate's redirect URI, and `apps.dynacat.clientSecret` in `init-data.sops.yaml`. The merge
  script is why: a SOPS key with no matching `@@SECRET …@@` placeholder stops the pod at Init
  (`merge.py`'s "secrets never referenced by the skeleton") and check 25 stops the commit — so
  leaving the key behind would be a broken merge, not a harmless leftover.
- **The discovery vocabulary goes with its only consumer.** `scripts/routemodel.py` loses
  `_dynacat_problems`, the `dynacat/*` constants and `RouteDoc.annotations`;
  `scripts/tests/test_dynacat_discovery.py` goes; `.mise` loses the
  `validate:test-dynacat-discovery` row; 24 HTTPRoute files lose their `annotations:` blocks. A
  check kept "for a future dashboard" would be a gate over annotations nothing reads — which is
  the silent no-op it was written to catch.
- **Authelia is NOT retired here.** Only the three things dynacat's presence required leave it:
  the client, the claims policy and the `home.example.com` bypass. ADR-0078's soak is still
  running, and its §17.5 checklist (the app directory, the row, six `deps`, the bind account,
  the `gatemodel` reader) stays the separate change it already says it is.
- **The cluster work is by hand, because the prune markers say so.** From the App Registry's
  header: removing a row collects nothing (`kustomize.toolkit.fluxcd.io/prune: disabled` plus
  the operator's own marker). ADR-0065 already wrote the runbook —
  `flux delete kustomization dynacat -n flux-system` → `kubectl delete ns dynacat` → delete the
  `Retain` PV by its live name (`pvc-e3f26587-1526-4f7a-9d77-49ff1a774a6b`) — and this ADR adds
  the one Casdoor step `init_data` merge does not perform: **check that Application `dynacat`
  and Site `home.example.com` are gone, and delete them in the UI if they survive a reconcile.**
  Merge mode overwrites the fields a file names; it is not documented as deleting a list element
  a file stops naming, and a Site with no route is a row nobody will notice.
- **`casdoor-migration-plan.md` was left as the historical execution record** (operator's call,
  2026-12-14) — **deleted 2026-12-16** with the retirement, so it lives in git history only. Its §17
  counts eight OIDC clients and names `dynacat` among them; that plan
  describes the migration as it was executed, and this ADR is the correction that supersedes
  those lines.

## Alternatives rejected

- **Scale it to zero and keep the row** — ADR-0023's rejection, unchanged: a 0-replica app with a
  live registration, a route, a tracked image and a cluster role is a page of lies that only
  grows.
- **Keep `home.example.com` as a redirect to Casdoor** — a second name for a page one bookmark
  away, carrying its own bypass entry, Site and gate redirect URI. The operator's call: the name
  goes with the app.
- **Keep the `dynacat/*` vocabulary and lint check for the next dashboard** — rejected: the
  check's value is that a typo is loud, and with no reader an annotation is exactly the silent
  no-op it exists to prevent. The design is readable in git and in superseded ADR-0066.
- **Do it inside ADR-0078's §17.5** — rejected: it would pin a removal to another change's date
  and mix two subjects (a dashboard going, an identity component staying).
- **Keep `apps.dynacat.clientSecret` in the SOPS overlay** — impossible without breaking the
  merge (above); the overlay's key set is also asserted against the skeleton by check 25.
- **Point `default_redirection_url` at `casdoor.example.com`** — available, and rejected with the
  name: a bare portal visit lands on Authelia's login page, which is what is left of Authelia's
  portal while it retires, and a redirect would outlive the component it belongs to.

## Consequences

- The cluster loses 1 pod (2 containers), 1 Service, 1 1Gi claim, 1 ServiceAccount with its
  ClusterRole/Binding, and 24 route annotation blocks. Requests drop by 25m / 160Mi; actual by
  ~29Mi — inside node-level noise, which is the point.
- `home.example.com` does not resolve at all: the `example.com` zone is answered by CoreDNS's
  `k8s_gateway` (`infrastructure/dns/configmap-corefile.yaml`), which derives a name from the
  route that serves it, so removing the route removed the NAME — `getent hosts` says NXDOMAIN,
  sharper than the 404 this ADR's first draft predicted. It never had a public DNS record either
  (ADR-0051). The bypass table and the Site set are each one shorter; check 4b/4c see one fewer
  name.
- File-side totals: 28 apps in the registry (was 29 — the lint golden line in
  `scripts/tests/fixtures/lint/main.stdout` moves in the same commit), 7 OIDC applications in
  `init_data.json` (was 8), and 24 Sites / 24 gate redirect URIs (was 25 each). The namespace
  audit's recorded clean line moves too (`44 declared` → `43`, in
  `scripts/tests/fixtures/audit/ns-audit/clean.json`): the capture has 44 live namespaces and
  `dynacat` was declared-but-not-live in it, which is the direction that audit does not report.
- `CONTEXT.md`'s group-contract sentence loses `dynacat`'s `allowed-groups`; the remaining
  readers are Authelia's ACLs, the OIDC `groups` claim, Grafana's `role_attribute_path` and
  Jellyfin's LDAP admin filter.
- Check 12 keeps its route-shape and backendRef half and loses the annotation half. The loss,
  stated rather than glossed: an `annotations:` map with a non-string value is no longer reported
  by this repo. Nothing reads annotations now, and Kubernetes rejects the shape at admission.
- `scripts/embeddedyaml.py`'s header no longer names dynacat's config among the documents it
  walks; its top-level-list test keeps a synthetic case, because the shape is still legal YAML.
- The claim's PV is `Retain`, so the PVC delete leaves it `Released` and it is deleted by hand;
  the TrueNAS dataset and its snapshot task are **reported, not touched** (ADR-0055's own rule).
- Two tombstones point here so the next reader does not re-add what this removed: the App
  Registry's retired-row comment and the retired-client comment in
  `apps/authelia/configmap.yaml`.

## Verification

Before merge: `bash scripts/validate.sh` green; `sops -d apps/casdoor/init-data.sops.yaml`
carries no `apps.dynacat.*` key and the skeleton names no such placeholder; `rg 'dynacat/' apps
infrastructure clusters` finds nothing; `scripts/checks/casdoor.py` (check 25) sees the same key
set on both sides.

After the runbook: `flux get kustomizations -n flux-system` has no `dynacat`; `kubectl -n dynacat
get all,pvc` answers "not found" (the namespace is gone) and no `pvc-e3f26587-…` PV remains;
`casdoor.example.com` still signs in, lists the seven remaining applications and no `home.example.com`
Site; `home.example.com` no longer resolves (NXDOMAIN, not the 404 predicted above);
`authelia.example.com` still signs in and a bare visit shows the login page's blank state.

## Measured, after the live run (2026-12-14)

The runbook ran in this order, on `main` at `3df6deb` (the merge commit):

```bash
flux delete kustomization dynacat -n flux-system             # gone in ~5s; the finalizer pruned the inventory
kubectl delete ns dynacat                                    # the namespace was the registry template's object, not the app KS's
kubectl delete pv pvc-e3f26587-1526-4f7a-9d77-49ff1a774a6b   # Released by then; Retain
```

| what | before | after |
|---|---|---|
| `HelmRelease/dynacat` | `Ready`, release `dynacat.v12` | gone — pruned, and helm-controller uninstalled `dynacat.v12` |
| the pod | `2/2 Running`, 23h, 0 restarts | gone ~20s after the Kustomization delete |
| `dynacat-config` | `Bound`, 1Gi, `snap30d` | pruned with the app; PV `Released` → deleted by hand |
| the Kustomization | `Healthy` at the old revision | deleted by hand (prune is disarmed); the namespace after it |
| casdoor `Application` / `Site` | `dynacat`, `home.example.com` | **survived the merge** and were deleted by hand, plus the one `session` row (`zhao`) naming `dynacat` |
| casdoor gate `redirectUris` | included `home.example.com/caswaf-handler` | 24 entries, home gone — a FIELD the file names is overwritten, unlike the list ELEMENTS above |
| `home.example.com` | answered (dynacat) | **NXDOMAIN**, which corrects this ADR's own "404" prediction |

Two things the prediction got wrong, kept rather than smoothed over:

- **The name did not answer 404.** `example.com` is served by CoreDNS's `k8s_gateway`
  (`infrastructure/dns/configmap-corefile.yaml`, "answers derived LIVE from cluster state"), so a
  name exists only while a route serves it. `getent hosts jellyfin.example.com` still answers
  `192.168.9.64`; `getent hosts home.example.com` is NXDOMAIN. A dead name is the better answer:
  nothing has to answer and nothing can point at the removed app by mistake.
- **The two `init_data` layers do not delete.** The merge rewrote the `gate` application's
  `redirectUris` (a field the file names) but left Application `dynacat` and Site
  `home.example.com` in their tables, exactly as the runbook said to expect. Deleted here with
  `DELETE FROM application WHERE name='dynacat'` and `DELETE FROM site WHERE
  domain='home.example.com'` on `pg-1` in the `casdoor` database — the same rows the UI deletes —
  after checking that no `permission` row referenced the app (none did).

After the deletes: 24 sites, 24 gate redirect URIs, and 11 application rows — the 7 OIDC clients
plus `gate` and `gate-bypass` from `init_data.json`, plus Casdoor's own `people-app` and
`app-built-in`. Probes from the workstation: `casdoor.example.com` 200, `authelia.example.com` 200
(blank login page — no `default_redirection_url`), `outline.example.com` 200,
`headlamp.example.com` 200, `qui.example.com` 200, and the gated `lanraragi.example.com` /
`syncthing.example.com` still `302` to `casdoor.example.com/login/oauth/authorize` with the gate
application's client id. The gate is unaffected.

The `Retain` volume's dataset and snapshot task are **reported, not touched**: the class's
`pool: nova` + `datasetPath: home-ops/nfs/snap30d` and the PV's own name
(`pvc-e3f26587-1526-4f7a-9d77-49ff1a774a6b`) name the dataset, and a `Delete` never runs on a
`Retain` class (`docs/storage-snapshots.md`), so the appliance still holds it.

## Amendment (2026-12-14) — the dataset and its snapshot task were destroyed, hours later

The paragraph above is the choice as made at merge; this reverses it, and the reversal is the part
to read first.

**What was wrong with "reported, not touched".** Reporting is not ownership. `pool.snapshottask` 45
stayed `enabled=true`, `keep_last=30`, and kept snapshotting a dataset whose only reader had been
deleted — five `auto-…` snapshots, the newest from 2026-12-14 03:20. That is exactly the
shape `docs/storage-snapshots.md` › "Finding what was missed: `mise run dataset-audit`" warns about:
on a `Retain` class `DeleteVolume` never runs, and `DeleteVolume` is what deletes the task, so a
retire that stops at the PV leaves a task firing forever against nobody. `mise run dataset-audit`
reported it as its one orphan-with-a-live-task from the moment the ADR was written.

**What was done**, in the runbook's order (task → dataset → PV):

| step | call | result |
|---|---|---|
| 1 | `DELETE /api/v2.0/pool/snapshottask/id/45` | `200 true` |
| 2 | `DELETE /api/v2.0/pool/dataset/id/nova%2Fhome-ops%2Fnfs%2Fsnap30d%2Fpvc-e3f26587…` with body `{"recursive": true}` | `200 true` |
| 3 | PV `pvc-e3f26587…` | already deleted at the retire — nothing to do |

**One API correction, worth the line.** #502 recorded that `pool.dataset.delete` needs the websocket
API because the REST query string `?recursive=true` is not honoured on 25.10. That is true of the
query string, but the REST endpoint **does** honour a JSON body — `{"recursive": true}` deleted a
dataset holding five snapshots on the first try. Whether that also covers a dataset with children is
untested (step 2 had none); the websocket path remains the recorded one for that case.

**After:** the dataset is gone, task 45 is gone, `mise run dataset-audit` reports **0** orphan
datasets (its remaining 21 rows are ADR-0013's deliberate `VolumeSnapshotContent` residue), and the
22 NFS shares pointing into the datasets deleted that day went with them (59 → 37; the 6 still
dangling were already pointing at paths deleted before this pass). The decision this amends is only
the "not touched" half: dynacat still retires whole, and nothing about the app, the hostname or the
identity rows changes.
