# VoidAuth holds the directory and answers the gate

Status: Accepted (2026-12-18; proposed the same day). Supersedes [ADR-0084](0084-rauthy-holds-the-directory.md) and
[ADR-0085](0085-envoy-answers-the-gate.md) in full — the directory, the issuer and the gate move
together, because the reason to move is one property: VoidAuth's ProxyAuth does the gate's access
control itself. Landed in three PRs — #826 VoidAuth deployed empty, #828 every OIDC client
re-pointed, and the gate PR that moved the gate and retired OPA — with Rauthy retiring behind a
soak in a fourth.

> **Measured on the live data plane before the gate PR (2026-12-18), and it shaped D4.** Envoy
> Gateway renders every `SecurityPolicy`'s ext_authz as its own HTTP filter under the listener's
> connection manager, NAMED `<filter>/securitypolicy/<ns>/<name>`, in name order. The chain was
> `[oauth2, ext_authz/…/lanraragi/gate-oidc, …/neokikoeru/gate-oidc, …/networking/edge-ext-auth,
> …/qbittorrent/gate-oidc, …/syncthing/gate-oidc, router]`. A JSON Patch can only address a
> filter by INDEX, so the patch below is stable only because the gate PR deletes the four
> `gate-oidc` policies and the oauth2 filter they carried — leaving exactly one filter before
> `router`, at index 0. Lint check 4c asserts that shape (one policy with `extAuth`, no
> `filterOrder`); a second one would move the index under the patch and the gate would go dark
> with nothing red anywhere. (The index arithmetic is history: the third amendment below deletes
> the EnvoyPatchPolicy with the fork image.)

## The problem

Rauthy has been the directory and the issuer for two days, and in that time two pieces of this
repo exist only to patch its model:

1. **LDAP needs a PAM account per user.** Rauthy's LDAPS directory lists a user only after an
   admin creates an immutable, lowercase PAM username (`PamUser::insert`, no auto-provision), so
   `apps/rauthy-pam-sync` runs every ten minutes to create one for every user without it. The
   directory's own signup cannot produce a user Jellyfin can bind as — a CronJob is what makes
   the two halves agree.
2. **The gate is three components.** Envoy's `oidc` filter authenticates against a dedicated
   `edge` OIDC client, OPA verifies the forwarded ID token against Rauthy's JWKS and answers
   from a Rego table, and a `filterOrder` knob keeps the authorizer after the authenticator.
   Each piece is asserted by lint 4c because each can fail silently.

VoidAuth (v1.19.4, read in source) removes both. Its LDAP directory has no PAM layer — every
user is `uid=<username>,ou=people,<base>` and binds with the VoidAuth password — and its
ProxyAuth endpoint (`/api/authz/forward-auth`) does what Authelia's `access_control` did:
identify the session, match the hostname against a table, check the row's groups, answer 200 or
redirect to the login. One component replaces `edge` + OPA + four per-route SecurityPolicies.

What VoidAuth does NOT fix, and what this ADR therefore has to carry, is the one thing
ADR-0079 measured: **Envoy Gateway's ext_authz subrequest carries no `X-Forwarded-Host` or
`X-Forwarded-Uri`**, and VoidAuth's endpoint reads exactly those two (`server/routes/api.ts`,
`/authz/forward-auth`: `proto && host ? … : null`, then **400**). Authelia worked on this edge
because its handler falls back to `Host` and the start-line path on its own
(`handler_authz.go`, `GetXForwardedHost` / `GetXForwardedURI`); Casdoor needed a fork for the
same two lines; VoidAuth needs them too.

## Decision

### D1 — One directory, on the cluster's Postgres

VoidAuth at `auth.<zone>`, issuer **`https://auth.<zone>/oidc`** — VoidAuth mounts
node-oidc-provider at `basePath()/oidc` and the issuer IS that mount: a path, and **no** trailing
slash (measured from the live pod's discovery document on 2026-12-18; Rauthy's was
`https://idm.<zone>/auth/v1/` with one, and the difference is the exact `iss` every token
carries). Its endpoints follow the mount: `/oidc/auth`, `/oidc/token`, `/oidc/me` (userinfo),
`/oidc/jwks`, `/oidc/session/end`. RS256 and S256 PKCE are what it advertises — what all nine
clients already consume.

Its data goes to Postgres on the cnpg cluster (`pg-voidauth`, password under the Role-Password
Mirror) rather than upstream's SQLite option, for the reason every directory here has had: the
cluster already backs up, snapshots and restores Postgres. One replica.

The database holds more than the directory: VoidAuth's ProxyAuth Domain table — the gate's
policy table — is rows in it (D3). That is the second piece of state a restore has to get
right, and the runbook says so.

### D2 — Plain LDAP on 3890, ClusterIP-only, one service bind

`LDAP_ENABLED=true`, port 3890, `base_dn = dc=voidauth`. No TLS and no certificate: the one
consumer is Jellyfin inside the cluster, and Rauthy needed a certificate only because it had
no plain listener (its LDAPS listener presented TLS from files). A password crosses the pod
network here the same way every other in-cluster login does.

A **search requires the service bind** (`canSearch` accepts only `LDAP_BIND_DN`;
anonymous searches are refused except a root-DSE lookup), so the Jellyfin plugin binds as
`cn=ldap_bind,dc=voidauth` with the SOPS'd `LDAP_BIND_PASSWORD`, then searches
`ou=people,dc=voidauth`. There is no per-client subtree and no PAM account: **a user is in the
directory the moment the account exists**, and `rauthy-pam-sync` retires with Rauthy.

VoidAuth's LDAP has the same edge Casdoor had and Rauthy did not: **a user whose account
requires MFA cannot bind** (`handleBind` → `userCanLogin(user, ['pwd'])`; the docs say it
plainly). That was the reason ADR-0084 left Casdoor, and it is accepted here on the same terms
D4 of that ADR set: MFA is opt-in per user, nothing forces it on a Jellyfin user, and a user
who turns it on has chosen browser SSO over LDAP for that account. The difference from Casdoor
is that it is a choice — Casdoor's mutex was organization-wide.

### D3 — The gate is VoidAuth's ProxyAuth, and its table is database state

`SecurityPolicy/edge-ext-auth` (Gateway-scoped, `networking`) points `extAuth.http` at
`voidauth.voidauth.svc:3000` path `/api/authz/forward-auth`, `failOpen: false` (an IdP outage
still closes the edge), `headersToBackend: [Remote-User, Remote-Email, Remote-Name,
Remote-Groups]`. Every route on the edge is asked; VoidAuth's table decides — a hostname with
no row is a redirect to the forbidden page, not a pass-through, which is the same fail-closed
direction `hosts.json` had. The `edge` OIDC client, OPA, the four `gate-oidc` route policies
and `EnvoyProxy.spec.filterOrder` all retire with this.

**The table is not in git.** ProxyAuth Domains are rows VoidAuth's admin UI writes (there is
no `OIDC_<id>_*`-style environment declaration for them), so "which host admits which group"
leaves the lint's reach for the first time since ADR-0078. That is the same trade ADR-0084 D9
made for clients and it is accepted deliberately: the alternative is the three-component gate
this ADR retires. What replaces the assertion is a **runbook** (`docs/agents/commands.md`)
that states the four rows — one gated hostname each, groups `[auth_admins]` — and a lint check
(4c, rewritten) that still holds the policy's shape: `extAuth.http` reaches VoidAuth,
fail-closed, and no gated row's `gateGroups` names a group other than `auth_admins`. The
patch assertions it once carried were deleted with the EnvoyPatchPolicy (third amendment).

### D4 — One EnvoyPatchPolicy supplies the two headers (superseded 2026-12-18)

**Superseded by the third amendment below.** The fork image carrying `voidauth/voidauth#708`
made the patch unnecessary and both the patch and the switch were deleted; the text below
records why the patch existed and what the switch cost.

`extensionApis.enableEnvoyPatchPolicy: true` on the EnvoyGateway config (the chart's
`config.envoyGateway`), and one `EnvoyPatchPolicy` targeting Gateway `edge` adds, to the
ext_authz filter's `http_service.authorization_request.headers_to_add`:

```
x-forwarded-host: %REQ(HOST)%
x-forwarded-uri:  %REQ(:PATH)%   (was %REQ(X-ENVOY-ORIGINAL-PATH?)% — see the amendment)
```

written by `op: add` at `/filter_chains/0/filters/0/typed_config/http_filters/0/typed_config/
http_service/authorization_request/headers_to_add` of listener `networking/edge/websecure`.

`x-forwarded-proto` needs no patch — Envoy's HCM sets it and `headersToExtAuth` copies it.
These are Envoy's native command operators, so no Lua and no second filter; the patch is two
lines on a filter Envoy Gateway already rendered from the SecurityPolicy.

**Why this and not the alternatives**, each of which was measured or priced:

- `ClientTrafficPolicy.earlyRequestHeaders` — measured (ADR-0079): visible to backends, **not**
  to the ext_authz subrequest.
- `SecurityPolicy.extAuth.http.headersToBackend` — the response direction only; the request-side
  `headers_to_add` is not exposed (EG issue #7703 asks for it; v1.10.1 does not have it).
- A fork of VoidAuth — ADR-0079's shape (Renovate loses the image, a digest pin, a private
  package, an exit condition), on a TypeScript build whose whole `dist/` must be rebuilt rather
  than one Go binary overlaid. Offered upstream instead as a PR from `2017fighting/voidauth`,
  on the Authelia-precedent argument; when a release carries it, the patch is deleted and this
  section becomes history.
- A shim proxy rewriting four header lines — ADR-0079 rejected it: a component whose whole job
  is four headers, on the one path `failOpen: false` makes fatal.

**What the switch costs, stated as EG states it:** `enableEnvoyPatchPolicy` is a cluster-wide
permission — anyone who can write that CRD can inject arbitrary proxy configuration, and
Envoy Gateway's own docs call the API unstable and cite CVE-2026-22771. On a single-tenant
homelab the writer is Flux and the people who own Flux, who can already write every object in
the cluster; the real cost is **fragility, not exposure**. The patch path names a filter index
(`/default_filter_chain/filters/N/…`), and an Envoy Gateway upgrade that reorders the chain
breaks it — and because the gate is fail-closed, "breaks" is every route on the edge answering
503. Two things hold that: the patch targets the ext_authz filter **by name in its value**, so
a reorder that moves it still leaves the add applying to the right filter as long as the index
is re-measured at each upgrade (`egctl config dump` — the runbook step), and lint asserts
`filterOrder` is absent so nothing in this repo silently changes the order.

### D5 — Self-registration is on, there is no approval queue, and a group is still the only admission

`SIGNUP=true`, `SIGNUP_REQUIRES_APPROVAL=false`, mail through the Mail Relay. The tailnet is
the boundary (ADR-0051 — `auth.<zone>` is not `public:`), so the queue Rauthy never had and
VoidAuth defaults to is switched off: a signup is a login. What a new account can reach is
decided by groups alone.

**The group vocabulary shrinks to what consumes it.** `friends` and `admins` retire:

| group | why it exists | who gets it |
| --- | --- | --- |
| `auth_admins` | VoidAuth's built-in admin group — the UI's own boundary, and the **gate's only admission**: the four gated rows say `gateGroups: [auth_admins]` | `zhao` |
| `JellyfinUser` | the Jellyfin LDAP plugin's search filter (`memberOf=cn=JellyfinUser,…`) | **`autoAssign`** — every signup, removable per user to revoke one person's Jellyfin |
| `JellyfinAdmin` | the plugin's admin filter | by hand |
| `GrafanaSuperAdmin` / `GrafanaAdmin` / `GrafanaEditor` / `GrafanaViewer` | Grafana's `role_attribute_path`, one role per group | by hand |

`JellyfinUser` on `autoAssign` is what "everyone may use Jellyfin" means in VoidAuth's
vocabulary, and it keeps the one lever `friends` never had: remove the group from a user and
that account keeps signing into everything else and stops at Jellyfin. `auth_admins` replaces
`admins` everywhere a consumer named it — the gated rows' `gateGroups`, Grafana's path, the
headlamp RBAC — and **it is not `autoAssign`**: a stranger who signs up is a Jellyfin user and
nothing else.

### D6 — Passwords are reset, not migrated; the first admin is a log line

Rauthy's hashes and VoidAuth's argon2id share nothing. `zhao` is re-created through VoidAuth's
invitation flow and sets a password; `test` is not carried over (ADR-0084 D10's reason stands).
There is no bootstrap password in SOPS this time: VoidAuth creates `auth_admin` on first start
and logs a password-reset link **valid for one day**. The runbook step is to read it off the
pod log within that day, or mint a fresh one with the CLI (`user password-reset auth_admin`)
— not to park a password in git.

### D7 — The username is the username; RS256 stays

VoidAuth's `preferred_username` is the account's `username` (`db/user.ts`), so `zhao` keeps
being `zhao` to every OIDC client, the LDAP `uid`, and the username-keyed apps (openlist,
headlamp). Its provider signs **RS256** (jose, `db/key.ts`), which is what all nine clients
already consume, and `groups` is in the default scope, so the `groups` claim arrives without a
per-client matrix. `sub` changes — it is VoidAuth's user id — and that is the cutover's one
irreversible step: the apps that key on `sub` (grafana `auth_id`, immich `oauthId`, outline
`providerId`) re-link on first login, exactly as they did when Rauthy replaced Casdoor.

### D8 — The directory's contents are declared by a script, not by the UI alone

Groups and OIDC clients are rows VoidAuth's UI writes, and the UI is where they drift. The
answer is `scripts/voidauth-bootstrap.py`: the six groups and eight clients the cluster
depends on, declared in code and applied idempotently through the admin API — a dry run
reports drift, `--apply` closes it, and both log in once through VoidAuth's own OIDC
interaction (it mints no API key). It is the minimum that makes "what should be in the
directory" reviewable, and it is what the next migration runs instead of thirty clicks.

**Client secrets are not re-issued on an issuer swap.** The script reads each client's secret
from the SOPS file that already declares it and hands VoidAuth the same value, so PR2 changed
no app's secret and the revert is one file; the three clients whose OIDC settings live in their
own databases (immich, moviepilot, openlist) keep the one copy in
`apps/voidauth/ui-client-secrets.sops.yaml`. What the script does NOT declare: users (a
password never enters git — `zhao` is invited by hand) and the ProxyAuth Domains (D3's
runbook).

**`edge` is transitional.** The Envoy OIDC filter's client for the four gated names exists in
VoidAuth only so the issuer swap (PR2) can land before the gate swap (PR3) without a window in
which the gated names can neither log in nor be verified; PR3 deletes it with OPA.

### Amendment (2026-12-18) — VoidAuth's ProxyAuth has no bypass, so the gate is per gated route

D3 shipped a Gateway-scoped `SecurityPolicy` (`edge-ext-auth`) with `extAuth.http` → VoidAuth,
on the reading that every route is asked and the table decides. It is not what VoidAuth does:
`proxyAuth.ts` answers **forbidden?reason=proxyauth_domain_no_match** for a hostname with no
ProxyAuth Domain row and **redirects to login** for a row, signed in or not — there is no row
type that lets a request through without a session. Measured on the live edge the day D3
landed: **19 of 23 hostnames answered 302 to /forbidden** — every `sso`, `native` and
`machine` name, including the ones whose clients cannot answer a browser at all (a TV's
Jellyfin, Bitwarden's phone apps, a GitHub webhook).

So the gate is **opt-in per gated row again** — the inverse of ADR-0020's inversion, and the
shape `gate-oidc` had under ADR-0085 minus the oidc block:

- `infrastructure/edge/securitypolicy.yaml` (the Gateway-scoped policy) is **deleted**; a
  Gateway-scoped `extAuth` is now a lint finding.
- Each of the four `gated` rows carries its own `apps/<app>/securitypolicy.yaml`
  (`gate-ext-auth`, `extAuth.http` → `voidauth/voidauth:3000` `/api/authz/forward-auth`,
  fail-closed, Trusted Header SSO). No other app carries an `extAuth` block; the ReferenceGrant
  in `apps/voidauth` lists the four app namespaces.
- The EnvoyPatchPolicy carries **four** patches, one per ext_authz filter at
  `http_filters/{0..3}` (name order: lanraragi, neokikoeru, qbittorrent, syncthing), same
  value. Check 4c asserts the count (exactly the gated rows carry `extAuth`) and the four
  indices — a fifth policy or an app renamed into the middle shifts them and the gate goes
  dark with nothing red. The patch was deleted by the third amendment below.
- The Gate Class vocabulary is unchanged: `gated` is the row that carries the policy; `sso`,
  `native` and `machine` carry none.

**Amendment (2026-12-18, second) — the auth path and the original path.** Two more things the
first cut of D4 got wrong, both measured the same day. Envoy's HTTP ext_authz **appends** the
request path to `path_prefix`, so a request to `/rest/noop` arrived at VoidAuth as
`/api/authz/forward-auth/rest/noop` and Express answered **404 for every path but `/`**; the
EnvoyPatchPolicy now also removes `path_prefix` and sets `path_override: /api/authz/forward-auth`
on each of the four filters, so the auth request always lands on the one route. And the
original path travels in `x-forwarded-uri` as **`%REQ(:PATH)%`**, not
`%REQ(X-ENVOY-ORIGINAL-PATH?)%` — that header is set only when something rewrites the path,
and nothing does; it came back empty, and VoidAuth built `proxyauth_url` as the bare origin,
losing the destination path across the login. Check 4c asserts both. (The patch was deleted by
the third amendment below; check 4c no longer asserts it.)

Two things recorded because the code cannot: the proxy_auth table is the gate's only record of
which names are asked (a `synthhing.<zone>/*` typo made syncthing answer forbidden with
nothing red — the runbook's list-all query is how it was found), and a user account with
`mfaRequired` set cannot log in by password alone, which also stops a password-only admin API
session (the bootstrap script) from calling `/api/admin/*`.

**Amendment (2026-12-18, third) — the patch is deleted; the fallback is in the fork image.**
Upstream `voidauth/voidauth#708` (branch `2017fighting/voidauth:support-x-forwarded-host`,
`bc9c820`) adds both fixes D4 needed: `forwardAuthUrl` falls back to `Host`, `req.protocol` and
`req.originalUrl` with the `/api/authz/forward-auth` mount prefix stripped, and the route is
`router.all(/^\/authz\/forward-auth(?:\/|$)/i)` so POST/PUT/DELETE no longer 404 at the gate (the
live defect measured 2026-12-18). The upstream release is not out yet, so `apps/voidauth` pins
`ghcr.io/2017fighting/voidauth:v1.19.4-r1@sha256:b1293eaa8a3ce4d717d20538c31fb0f90b37d6f00b07c9968501d81c68c2583e`, a fork build of that commit, and
`infrastructure/edge/envoypatchpolicy.yaml` and
`config.envoyGateway.extensionApis.enableEnvoyPatchPolicy` are deleted. The four
`apps/<app>/securitypolicy.yaml` keep `extAuth.http.path: /api/authz/forward-auth` and
`headersToExtAuth` unchanged; Envoy still appends the request path to the prefix, and the fork
handler strips it. Check 4c drops the patch and switch assertions and keeps only that each
gated row carries a policy, no non-gated app carries `extAuth`, no Gateway-scoped `extAuth`
exists, and the `ClientTrafficPolicy` CIDR is the pod network. The exit condition remains: move
back to `ghcr.io/voidauth/voidauth` when a release carries #708 and delete the fork pin.

**Amendment (2026-12-21, fourth) — the fork image is rebuilt on upstream v1.19.5.**
Upstream released `v1.19.5` on 2026-12-20 with `voidauth/voidauth#713` (`router.all` on both
authz endpoints) but still without #708, so the exit condition above holds and the pin moves to
`ghcr.io/2017fighting/voidauth:v1.19.5-r1@sha256:bd1419bba38d150a810c1613ec7ca7ec1e18363b20fd516b2bf5afb4a60132dc`:
the `fork-image` branch rebased onto `v1.19.5` (`a1c3599`) with #708 (`bc9c820`) cherry-picked on
top, its `/authz/forward-auth` hunk resolved in favour of #708 (the regex route plus
`forwardAuthUrl`; #713's `router.all` stays on `/authz/auth-request`). v1.19.4-r1 was cut from
`main@9f83d1ebd`, so #703 and #699 were already in it; the rebuild adds #713, #714 (`light-dark`
theming), #716 (wider ProxyAuth encoded-path set) and #698 (0777 `config/` and `db/`, for
non-root runs). Verified on the published layer: `/app/dist/index.mjs` is byte-identical
(sha256 `f6eff489efed423b…`) to a local build of that branch after `npx tsc`, `npx eslint` and
`npm run server:build` passed, and `app/config` and `app/db` read `drwxrwxrwx`.

**Amendment (2026-12-27, fifth) — the fork image is rebuilt on upstream v1.19.6.**
Upstream released `v1.19.6` on 2026-12-26 with `voidauth/voidauth#717` (OIDC payload cleanup on a
forced sign-out), `canLogin` checks before granting access, an `X-Original-Url` hostname-must-match
`Host` check on `/authz/auth-request`, password lockout on the other password-based routes, the
accessToken grant fix, `sensitiveRateLimit` on every OIDC route with oversized-URL rejection, and a
GET-only `/healthcheck` — but still without #708, so the exit condition above holds and the pin
moves to
`ghcr.io/2017fighting/voidauth:v1.19.6-r1@sha256:3f6b96671ade17f4df9d96ecaadabb2f4e67784e93175779d28c058e6fec29d6`:
the `fork-image` branch rebuilt on `v1.19.6` (`899dd95`) with #708 re-applied on top (`f2db388`).
This time it is not a clean cherry-pick: v1.19.6 reads `X-Forwarded-Proto` / `Host` / `Uri` inside
the `/authz/forward-auth` handler and answers 400 when they are absent, so the route is re-cut as
`router.all(/^\/authz\/forward-auth(?:\/|$)/i, …)` calling `forwardAuthUrl(req)` ahead of that 400
check — the `Host` / `req.protocol` / `req.originalUrl` (mount prefix stripped) fallback is what
lets an Envoy Gateway ext_authz subrequest, which sends neither `X-Forwarded-Host` nor
`X-Forwarded-Uri`, resolve. The authz transaction skip and the `sensitiveRateLimit` skip for
`/api/authz/` are #708's too; `/authz/auth-request` keeps upstream's `router.all` and its new
hostname check untouched. Verified on the published layer: `/app/dist/index.mjs` is byte-identical
(sha256 `a22982db0b19c57f…`) to a local build of that branch after `npx tsc`, `npx eslint` and
`npm run server:build` passed, and the bundle holds `function forwardAuthUrl(req)` with the
`x-forwarded-uri ?? forwardAuthFallbackPath(req.originalUrl)` fallback and the route regex.

## Consequences

- Two components and one CronJob fewer on the identity path: no OPA, no `edge` client, no
  `rauthy-pam-sync`, no `filterOrder`. The gate is one `SecurityPolicy` per gated route, with
  no EnvoyPatchPolicy left.
- **The policy table leaves git.** Lint 4c's `hosts.json` assertion has no subject; what
  remains is the policy's shape and the runbook. A ProxyAuth row edited in the UI is live
  immediately and invisible to review — the property ADR-0078 and ADR-0085 both fought for,
  given up for the single-component gate.
- **One EnvoyPatchPolicy, and a cluster-wide switch, until the fork image (superseded).** The
  patch was position-dependent and the gate fail-closed, so an Envoy Gateway upgrade that
  reorders the filter chain would turn the edge dark until the index was re-measured. The third
  amendment deleted the patch and the switch with the fork image carrying #708.
- LDAP is plain on the pod network, and a user who enables MFA gives up their own LDAP bind
  (D2). Both are choices Rauthy did not force and VoidAuth does; neither has a consumer who
  is hurt by it today.
- **The component is, again, the younger one.** VoidAuth is a single-maintainer Node project
  (AGPL, one `dist/index.mjs`), and this is the third directory in four days. The mitigations
  are the ones ADR-0084 named and this repo already runs: pin the image, probe the bind path
  and the login path after every upgrade, keep Rauthy behind a soak so a rollback does not
  depend on VoidAuth behaving.

## Considered options

- **Keep Rauthy and fix the two patches in place.** Possible — `rauthy-pam-sync` works, and the
  three-component gate works (after two silent failures ADR-0085's amendments record). But the
  patches are the point: a directory whose signup cannot produce a bindable user, and a gate
  whose authorizer is a separate binary reading a forwarded token, are both shapes VoidAuth
  does not have.
- **VoidAuth with the Envoy oidc + OPA gate, issuer swapped.** One fewer moving part on the
  cutover and the policy table stays in git — and VoidAuth's ProxyAuth sits unused while OPA
  keeps verifying its tokens. Rejected because the gate is half the reason to move; if the
  ProxyAuth endpoint cannot be used on this edge, VoidAuth is a lateral move.
- **Authelia back as the gate, VoidAuth as the directory.** Authelia's handler already has the
  fallback this ADR patches in, and it is the only forward-auth that works on this edge
  unmodified. But its access_control is keyed on its OWN session, so VoidAuth's login would
  not satisfy it — two credential stores again, the duplication ADR-0084 exists to remove.
- **Wait for VoidAuth to ship the fallback before migrating.** The cleanest path and the one
  the upstream PR is for; rejected as the *plan* only because it has no date. The patch was the
  first bridge, replaced by the fork image carrying the fix (third amendment).
