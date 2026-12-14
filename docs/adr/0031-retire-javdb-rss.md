---
# javdb-rss retired: the subscription builder goes, and nothing of it is kept

Status: Accepted (2026-11-17). Supersedes nothing; ADR-0020 (which uses `javdb-rss` as a
`gated` example) stays as history.

## The problem

`javdb-rss` turned javdb's private app API into qBittorrent RSS feeds, with M-Team as a second
verdict source for titles javdb leaves undecided: `apps/javdb-rss` (5 manifests plus a SOPS secret),
image `ghcr.io/2017fighting/javdb-rss`, and two surfaces by design — a gated human page at
`javdb-rss.example.com` for the subscription builder, and an in-cluster ClusterIP name that
qBittorrent polled (`/rss/want.xml` plus three `/rss/actress/…` feeds).

The workflow it existed for stopped being used. What remained was cost without a client, in the
shapes this repo has learned to name:

- one consumer, and it lived on a PVC rather than in git: qBittorrent's `JAV` download rule
  (`enabled: true`, four `affectedFeeds` pointing at `javdb-rss.javdb-rss.svc.cluster.local:8080`);
- three alert rules that existed only because the upstream can break in ways no probe sees — the
  `jdsignature` constants, the M-Team token — i.e. pages for a service nobody reads;
- one derived name on the edge: the row's `edge: gated` puts `javdb-rss.example.com` behind a
  Cloudflare Access application (`terraform/cloudflare/`, derived, never hand-written), a trust
  surface for a dead host;
- an image from `2017fighting/javdb_rss` tracked by the `ghcr.io/2017fighting/**` renovate rule, and a
  SOPS secret holding an exported phone session (`JAVDB_TOKEN`) plus an M-Team API key.

## The decision

Retire it end to end, and keep none of its state on any surface:

- **Cluster**: the App Registry row and `apps/javdb-rss/` are deleted together (lint check 1 keeps
  them 1:1), then the registry's prune-disarm runbook: `flux delete kustomization javdb-rss -n
  flux-system` (the finalizer prunes the app's objects and helm-controller uninstalls the release)
  → `kubectl delete ns javdb-rss` (the Namespace carries both markers too, and ADR-0016's
  `ns-audit` would otherwise keep reporting an undeclared namespace).
- **Consumer**: qBittorrent's `JAV` download rule removed through the WebUI API from inside the pod
  (`WebUI\LocalHostAuth=false`, so no credential hop). It was never declared in git — it lived only
  on the PVC — which is exactly why the audit family cannot see it and why the removal is named
  here. Torrents already filed under its category stay: removing a rule stops the polling, not the
  seeding.
- **Data, deliberately not kept**: no archive, no tarball, no grace copy — ADR-0023's stance for the
  same reason, there is no successor to roll back to. Two facts make it cheap here: there is no
  PVC (the want list and `mteam.json` live in the container's own filesystem, so deleting the
  namespace deletes them), and the one secret of value is a session token the phone can export
  again.
- **Test surface**: `scripts/tests/fixtures/ns.json` loses the namespace in the same commit, so the
  ns-audit contract keeps pairing its capture with the repo's declarations as they are now (the
  ADR-0023 coupling, documented in that fixture's README).
- **Edge**: nothing to declare. The Access application for `javdb-rss.example.com` derives from the
  row and the HTTPRoute, both gone, so one `terraform -chdir=terraform/cloudflare apply` removes
  exactly one object — and the gate that guards that root refuses to run a plan containing a delete,
  so the plan is inspected and applied by hand. A plan showing any other drift is a stop-and-look.
- **Outside this repo**: the `ghcr.io/2017fighting/javdb-rss` images stay published (unreferenced
  they cost nothing, and deleting published versions is irreversible); the source repository
  `2017fighting/javdb_rss` is archived, not deleted.

## Alternatives rejected

- **Keep the app declared and use it later** — rejected: a live row, route, Access application,
  secret and renovate group serving nobody is the "nobody can tell whether it is alive" state
  `ns-audit`/`pv-audit` exist to make visible.
- **Keep the qBittorrent rule pointed at a deleted Service** — rejected: it fails silently every
  poll, and the failure is invisible from the repo. The rule was the app's only consumer; the two
  retire together.
- **Archive `JAVDB_TOKEN` into the dotfiles repo before deleting** — rejected: it is a session an
  export regenerates, and a stashed credential outlives the workflow that justified it, which is
  how secrets acquire readers.
- **Tar the want list / `mteam.json` first** — rejected: they describe subscriptions that stopped
  being used; the value of the stored rows *was* the feeds, and the feeds are what is being retired.
- **Delete the fork and its images** — rejected: irreversible, and nothing is reclaimed that
  archiving does not already get.

## Consequences

- The cluster loses a self-hosted service with no replacement: the four actress want lists stop
  being refreshed, and M-Team's favourites are no longer cross-checked against javdb. Nothing in
  the repo consumes them any more.
- `apps/*/vmrule.yaml` drops from four files to three; the `JavdbRss*` alert family (signature
  broken, M-Team credential broken, judging loop stalled) ends with the subject it described.
- `terraform/cloudflare` shows the one-line delete until it is applied; until then the name stays
  Edge-Gated, and afterwards it is an unmatched host on the wildcard tunnel — Traefik's 404, the
  state `hapi.example.com` is in (ADR-0023), not a hole.
- `renovate.json5`'s fork-image rule loses javdb-rss from the enumeration it explains (the rule is a
  glob over `ghcr.io/2017fighting/**`, so nothing about matching changes).
- Live files that cited javdb-rss as a precedent now cite the live ones instead — `smtp-relay`
  (named-port scrape), `oh-my-mdc` (the `absent()`-free VMRule, the two-surface split),
  `omniroute` (the uid/gid + fsGroup pair with truenas-csi). ADR-0019/0020/0029 and
  `docs/research/egress-split/` keep their references: they are the record, not the config.

## Amendment (2026-12-14) — there was a PVC, and it outlived the retire by four weeks

The decision above says *"there is no PVC (the want list and `mteam.json` live in the container's own
filesystem, so deleting the namespace deletes them)"*. **That was wrong.** The app did have a volume —
`pvc-03fd36c6-9881-430e-b005-e09049018baa` on `truenas-nfs-retain` — and `Retain` is why deleting the
namespace did not delete it. `apps/javdb-rss/` never carried a PVC document, which is how the claim
escaped both the retire's inventory and this ADR's reading; the dataset it left holds exactly the
state the rejected alternative above names:

| path | size |
|---|---|
| `pin.json` | 38 KB |
| `mteam/mteam.json` | 8 KB |
| `mteam/torrents/*.torrent` (16 files) | 10–177 KB each, ~1.1 MB together |

`scripts/pv-audit.py` carried it as a `KEEP` entry — "javdb-rss's state, retained by ADR-0031's
retirement (recovery point)" — which attributed to this ADR a decision it had not made: the ADR
rejected keeping exactly that data, and the torrents were left seeding in qBittorrent rather than
archived, so the 16 `.torrent` copies are not the last of anything.

**Destroyed 2026-12-14**, dataset then PV then `KEEP` entry. The "nothing is kept" decision is
unchanged — this was its recorded state, not an exception to it. What is worth keeping is the
inventory lesson: a claim no manifest declares is a volume no retire list contains, so `pv-audit`
noticing it was the only thing between it and being forgotten. The same shape recurred the same day in
ADR-0036's paperclip zvol, which sat on the *flat* tree where no audit walks at all — that blind spot
is now a Known gap in `docs/storage-snapshots.md`.
