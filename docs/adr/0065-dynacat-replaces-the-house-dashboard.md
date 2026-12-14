# dynacat replaces the house dashboard, and `home.example.com` gets an owner again

Status: Superseded by [ADR-0081](0081-dynacat-retires.md) (2026-12-14) — the dashboard was
retired five days after this landed, and `home.example.com` with it. It was Accepted
2026-12-09 and closes the window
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

## Measured, after the live run (2026-12-09)

Shipped as #603 (the app), #604 (the auth secret), #605 (`base-url`). The two follow-ups exist
because the app did not start, then logged in forever — neither was visible in review, and both
are recorded in the file that would reintroduce them:
`apps/dynacat/dynacat-secret.sops.yaml` and `apps/dynacat/configmap.yaml`.

| what | measured once the fixes were in |
|---|---|
| the pod | `1/1 Running`, 0 restarts, `panonim/dynacat:3.0.4` |
| the claim | `Bound`, `ReadWriteOnce`, `truenas-nfs-snap30d`, 1Gi |
| the route | `home.example.com`, `Accepted=True`, `ResolvedRefs=True` |
| the OIDC client | `/api/oidc/login` → authelia `authorize` (`client_id=dynacat`, PKCE S256) → its `openid_connect` flow, 303 |
| the app's own surface | `/api/healthz` 200, `/` 303 → `/login` → 303 → `/api/oidc/login` |
| `seed-config` | `keeping the existing /app/config/dynacat.yml` on every restart after the first |

**1. `auth.secret-key` is BASE64 and must decode to exactly 64 bytes.** `dynacat.go:112`
base64-decodes the value and requires `AUTH_SECRET_KEY_LENGTH` (32 + 32). A 64-character hex
string — the first thing `openssl rand -hex 32` gives you — is itself valid base64 and decodes to
48 bytes, so the app exited at startup with `secret-key must be exactly 64 bytes`. The value has
to be what `secret:make` prints: base64 of 64 random bytes, 88 characters. Rotating it cost
nothing because no session existed yet; it is the same rotation that invalidates every session
later, which is worth knowing before the next one.

**2. `base-url` is a SUBPATH field, and an absolute URL there destroys the session cookie.**
The launch config used the form the upstream docs allow ("the full domain and path"), and the
app builds the cookie Path as `base-url + "/"` (`auth.go:460`), so every `Set-Cookie` carried
`Path=https://home.example.com/`. That is not a path: browsers ignore an invalid `Path`
(RFC 6265 §4.1.2.4) and fall back to the response's own directory — `/api/oidc` for the callback
— so the session cookie was never sent to `/`. The symptom is what makes this one expensive:
**the callback SUCCEEDS** (`OIDC user logged in username=zhao` in the app log), `auto-redirect-oidc`
then re-authorizes the already-signed-in authelia session, and the browser loops
`authorize → callback → authorize` with authelia looking broken. Fixed by removing the field:
`Path=https://home.example.com/` → `Path=/`, same URL, no browser needed to check.

**3. authelia's `consent_mode` default is `explicit`, i.e. a consent screen on EVERY
authorization.** The `dynacat` client inherited the default (`auto` → `explicit`), so every
visit asked for consent again even with authelia's own session already established — which
reads as "the dashboard keeps sending me to authelia", and was reported as exactly that.
`consent_mode: implicit` on the client fixes it; the documented caveat against `implicit` is
about public clients and exposed secrets, and this one is confidential and asks for
`openid profile email groups` only. The fleet's other clients carry the same default, so they
would show the same screen whenever their own session expires.

**4. The seed-only-if-absent guard did its job on day one, and it also fixed the repair order.**
Both fixes had to reach the RUNNING config, which lives on the claim — so each was applied to
`/app/config/dynacat.yml` first (dynacat hot-reloads: `Config file changed, reloading`) and to
the ConfigMap after, for the next fresh volume. `seed-config` reported `keeping the existing`
on both restarts, i.e. the guard never fought the repair. This is the `git does not describe the
dashboard` consequence above, exercised within the hour of the deploy: after first boot the two
copies can only be reconciled by hand, in that direction.

