# dynacat replaces the house dashboard, and `home.example.com` gets an owner again

Status: Accepted (2026-12-09). Closes the window
[ADR-0064](0064-retire-the-homarr-dashboard.md) opened: the replacement it left the name
waiting for is `dynacat` (a fork of glance), an app-native Authelia OIDC client at
`home.example.com`. It amends nothing — every term in `CONTEXT.md` keeps its shape — and it
reads [ADR-0051](0051-public-edge-is-an-allowlist.md) (why an `sso` name is tailnet-only and
leaves nothing behind in Cloudflare) and [ADR-0055](0055-pvc-snapshots-are-a-storageclass-tier.md)
(the `snap30d` tier the app's one claim sits on).

## The problem

ADR-0064 removed homarr and deliberately left two things behind: `home.example.com` answering
404 with no route owner, and `session.default_redirection_url` still pointing at it. It called
the missing half "the replacement dashboard" and refused to specify one, because the
specification was the operator's to make and the removal was not going to wait for it.

## The decision

**`dynacat` at `home.example.com`, as an `sso` row.** `apps/dynacat/`, one HelmRelease on
app-template, no database, one 1Gi `snap30d` claim, and the name restored to authelia's bypass
list together with the OIDC client the class requires (`client_id: dynacat`, `groups` in the
ID token through a `dynacat` claims policy so `allowed-groups` can work).

Four sub-decisions worth reading before editing the files:

- **`/app/config` is a claim, and the ConfigMap only SEEDS it.** dynacat's UI editor writes
  YAML back into that directory, which a read-only ConfigMap makes useless. The cost is stated
  rather than hidden: once the pod has booted, **git no longer describes the dashboard** —
  the ConfigMap is what a fresh volume would start from, and the claim is the truth. That is
  magpie's `/config` precedent applied to a dashboard, and it is the one decision here that is
  awkward to reverse (moving back means re-typing the config into git).
- **A page is always seeded**, because a config without `pages` sends dynacat into first-run
  setup mode — an unauthenticated page on the app's own port that writes the initial config,
  reachable by anyone who can reach the name. The seed's page carries no widgets (`widgets: []`
  is the smallest valid page: a page needs a column, and a column needs to be `full`).
- **`deps: authelia` is load-bearing, not cosmetic.** dynacat fetches the provider's discovery
  document at startup and treats failure as fatal, so a pod that starts while the issuer is
  unanswerable exits and CrashLoops. The dep makes the first deploy ordered; kubelet's backoff
  covers a later restart.
- **No `public:` and no `mtls:`.** `sso` may not be published (the Gate Class Table's `public`
  cell is `none` for it), and the name was tailnet-only under homarr too.

**Discovery and audience are deferred, deliberately** (operator's call, same session): the
label-driven dashboard the operator actually wants — annotate an app, it appears; delete the
label, it disappears; `friends` see the `all` pages and zhao alone sees the `ops` ones — needs
a component this change does not build. Its shape is already decided and recorded in the
follow-up issue: a sidecar in this pod whose loop renders `$include`d page files onto the same
claim (never unlinking them: a deleted include stops being watched even if recreated),
annotation-driven on HTTPRoutes with **showing as the default** (`dynacat/audience: ops`
restricts, `dynacat/hide: "true"` removes), and two audience buckets, `all` and `ops`, mapped to
a page's `allowed-users`/`allowed-groups`. The seed ships an empty page in the meantime.

## Alternatives rejected

- **A ConfigMap-only config with `ENABLE_EDITOR=false`** — the most reproducible shape, and it
  throws away the one feature that distinguishes dynacat from glance. Rejected by the operator
  after the trade was put to them.
- **A read-only `dynacat.yml` plus a writable claim for editor-created pages** — half the
  feature, failing in the confusing direction: editing an existing page's options writes to the
  read-only file.
- **No seed, config created through the first-run setup page** — the page is unauthenticated by
  design and blocks the main server while it is up; with a route published that is a
  first-visit-takes-the-dashboard race.
- **`custom-api` widget against the Kubernetes API instead of a future sidecar** — a static
  ServiceAccount token read from a file breaks on rotation, and a widget cannot vary by viewer,
  so per-audience pages would need duplicated widgets. It cost less to write down than to build.
- **Publish the name** — rejected by the class: `sso` has no edge gate left to put in front of
  an internet-resolvable name (ADR-0051).

## Consequences

- The 404 window ADR-0064 named closes, and `default_redirection_url` — which no check
  validates — points at a live dashboard again with no change of its own.
- Requests go up by 20m / 128Mi (limits 512Mi), plus one 1Gi claim on `snap30d`.
- `scripts/lint.py` gains one app row, so the golden count in
  `scripts/tests/fixtures/lint/main.stdout` moves 29 → 30 apps in the same commit.
- **The discovery follow-up is prerequisite-adjacent, not free**: the sidecar writes onto the
  config claim, and the same commit that adds it must decide whether the editor stays on
  (it currently does) — this ADR's `git does not describe the dashboard` cost is what the
  discovery work either accepts for good or pays to unwind.
- Removal is now the ordinary app runbook (the prune markers block row-driven GC): delete the
  row, `flux delete kustomization dynacat -n flux-system`, delete the claim's PV by its live
  name, `kubectl delete ns dynacat` — plus the two authelia halves this decision added (the
  client and the `home.example.com` bypass entry), which check 4b will report the moment the row
  is gone.
