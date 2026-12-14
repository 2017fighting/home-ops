# The dashboard discovers itself: HTTPRoute annotations in, dynacat pages out

Status: Superseded by [ADR-0081](0081-dynacat-retires.md) (2026-12-14) — the sidecar, its
`dynacat/*` vocabulary and the lint check that guarded it went with the dashboard. It was
Accepted 2026-12-09 and implements the follow-up
[ADR-0065](0065-dynacat-replaces-the-house-dashboard.md) deferred: the house dashboard's
entries are derived from the cluster instead of typed into its config, and **who may see
which entry is a property of the entry**. It amends nothing in `CONTEXT.md` — the vocabulary
is `dynacat/<key>` annotations plus dynacat's own per-page `allowed-users`/`allowed-groups` —
and it reads [ADR-0051](0051-public-edge-is-an-allowlist.md) (the edge already derives a
name's existence from the route that serves it; this is the same trick for the dashboard).

## The problem

ADR-0065 shipped an empty page and named the reason: "annotate an app, it appears; delete the
label, it disappears; `friends` see the `all` pages and zhao alone sees the `ops` ones" needs a
component that turns cluster objects into config. dynacat has no Kubernetes widget, and its
config is a file — so something has to WRITE that file from cluster state, and it has to write
it where the app reads it.

## The decision

**A `discovery` sidecar in the dynacat pod, rendering one `$include`d file from HTTPRoute
annotations.**

- **The route is the source, not the Service.** A route already IS the LAN-facing record of a
  name (Cluster DNS derives from it, and the `Host Class` maps a hostname to the row that owns
  it), so a dashboard built from routes cannot show a link the edge does not serve. The retired
  `glance/*` Service annotations are the precedent this replaces — they were hand-typed URLs, and
  nothing checked them against what answered.
- **Showing is the default.** An entry needs no annotation; `dynacat/audience: ops` restricts one
  to zhao's page, `dynacat/hide: "true"` removes it, and `dynacat/title` / `dynacat/icon` /
  `dynacat/description` decorate it. The alternative (opt-in, every route annotated) was
  offered and rejected: it costs 20+ edits to go live and turns a forgotten annotation into a
  missing entry, where default-show turns it into a visible one you can remove.
- **Two pages, because the split is per PAGE, not per widget.** `Home` (`allowed-users: [zhao]`,
  `allowed-groups: [friends]`) carries everything `all`; `Ops` (`allowed-users: [zhao]`) carries
  the control plane. dynacat's per-page fields are its own mechanism — the search widget already
  follows them, so a restricted entry cannot leak through search.
- **A sidecar, not a CronJob**, so the writer and the reader share `/app/config` on the pod's own
  `ReadWriteOnce` claim: no second scheduler, no RWX, and no claim name to keep in step across
  two build roots.
- **The output is JSON** (a YAML subset) with two YAML comment lines above it: `json` is the
  serializer, so the script needs no dependency and the file is still YAML to dynacat.
- **It rewrites in place and only when the bytes change.** In place because dynacat watches the
  included FILE and a renamed replacement stops being watched even if recreated (upstream's own
  note; a deleted include is a dead page until restart). Only on change because every reload
  clears dynacat's widget cache — a loop that always wrote would clear it 1440 times a day.

**The vocabulary is lint's business** (`scripts/routemodel.py`, check 12's model): an unknown
`dynacat/*` key, an audience outside `all`/`ops`, a `hide` that is not `true`/`false`, and a
placing annotation on a route with no hostname are all findings. That matters more than usual
here — the reader is a separate program in another language, so without the lint a typo renders
as "the dashboard did not change", which is indistinguishable from a bug in the generator.

## Alternatives rejected

- **A `custom-api` widget querying the Kubernetes API.** No component, but the ServiceAccount
  token in a widget's config is read at config load and dies on the first projected-token
  rotation, and a widget cannot vary by viewer — audience would mean duplicating widgets per page
  instead of grouping entries by page. It also puts a cluster-wide read grant in the app's own
  request path rather than in a sidecar's loop.
- **A CronJob writing the same file.** Decoupled, but needs `ReadWriteMany` and a claim name
  shared across two build roots, for a 60-second loop over 20 objects.
- **A generated ConfigMap the pod mounts.** Mounted read-only, so it cannot be the config the
  editor writes; and the file set changes with the cluster, which is what the claim already does.
- **Opt-in labelling.** Rejected above, by the operator's call.
- **Letting the sidecar own `dynacat.yml` too.** The config also holds hand-written settings and
  an editor; a generator that rewrites the whole file is a generator that deletes both.

## Consequences

- A route annotation is now a user-visible change with no apply of its own — the next tick (≤60s)
  picks it up, and a `dynacat/*` typo is a lint failure instead of a silent no-op.
- One more container, one more image (`library/python:*-alpine`, already pinned by two other
  scripts), ~32Mi of requests, and the pod's first non-`app` container: the pod's readiness is
  still the APP's, so a broken discovery loop degrades the dashboard's contents, never its
  reachability. The script keeps the last good file when the API refuses it.
- **The editor and the generator share `/app/config`.** Editing a discovered page in the UI
  writes a file the next tick overwrites: the visible cost of ADR-0065's "git does not describe
  the dashboard", now with a second writer. The exit stays ADR-0065's (turn the editor off, make
  the ConfigMap the config); until then a hand-built page belongs in its own file with its own
  `$include`, never inside the generated one.
- The ServiceAccount and its one-resource ClusterRole are the app's first RBAC: `httproutes`
  `get`/`list`, no `watch` (the loop polls), cluster-scoped because routes live in every
  namespace. A dashboard that could read Secrets would be a very different object; this one
  cannot.
