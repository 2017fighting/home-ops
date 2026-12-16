# Envoy answers the gate: native OIDC, OPA decides

Status: Accepted (2026-12-16; proposed 2026-12-15). It replaces the *implementation* ADR-0078 chose (Casdoor's
`/api/forward-auth`) and drops the component an earlier draft of this ADR named (Pomerium) —
*What was measured* below is why. It keeps every
property ADR-0078 established: one policy object on the Gateway, fail-closed, a policy table that
lives in git, the Gate Classes, the Machine Hop. The directory and the token issuer are Rauthy
([ADR-0084](0084-rauthy-holds-the-directory.md)); the execution plan was
`rauthy-gate-migration-plan.md` (deleted 2026-12-16 with the retirement; in git history).

## The problem

The gate is Casdoor's `/api/forward-auth`, which costs four things and cannot pay for three of them:

1. **It is a fork** ([ADR-0079](0079-one-image-from-a-fork.md)): `HandleForwardAuth` reads
   `X-Forwarded-Host`/`X-Original-URL`, which an Envoy Gateway ext-authz subrequest does not carry,
   so the edge runs a four-line-patched build.
2. **The policy table is a database.** `init_data.json` is merged into Casdoor's DB at startup, so
   the repo carries a plaintext mirror for the lint to read and a SOPS overlay for three secrets —
   two files whose only reason to exist is that the real table cannot be read.
3. **It cannot ask for a second factor.** The same MFA/LDAP mutex ADR-0084 records means the
   directory's MFA is unavailable to the gate.
4. **Every gated name is its own login.** `casdoor_access_token` is host-only, so the first visit to
   each gated hostname costs a trip through Casdoor.

## What was measured before choosing (2026-12-15, the live edge + a throwaway namespace)

**Pomerium was the first candidate and it is out.** Its `authorize` service is the only Envoy
`ext_authz` implementation in the tree, but since `ENG-4730` (PRs #7170 → #7179, merged 2026-12) it
is wrapped in `extAuthzTokenGate`: every `Authorization.Check` must carry gRPC metadata
`x-pomerium-ext-authz-token` = `base64(HKDF-SHA256(shared_secret, "ext-authz-token", 32))`, sent by
*its own* Envoy as `initial_metadata`. An external Envoy cannot send it — Envoy Gateway v1.10.1's
`extAuth.grpc` exposes only `backendRef`/`backendRefs`/`backendSettings` and no metadata field — and
a live probe in a scratch namespace confirmed the rejection:

```
rpc error: code = Unauthenticated desc = invalid ext_authz token
```

Upstream issue #1997 (2021) said using `authorize` from a foreign Envoy was "possible… would need
testing"; #7170's own description treats a proxy that sends no token as the expected 503. The
remaining ways to keep Pomerium are a fork (again) or Pomerium as a reverse proxy for the gated
names (a second data plane, and the gate stops being one Gateway-level object). Both were rejected
in favour of what the edge already ships.

**What the edge already ships** (installed CRDs and the running data plane, read back from the
cluster rather than from docs):

- `SecurityPolicy.spec.oidc` — Envoy's `oauth2` filter: authorization-code flow with **PKCE**
  (`codeVerifierTTL`), `cookieDomain` ("requests to any subdomain will not require
  reauthentication"), `cookieNames.suffix` (one cookie set for the whole gated group),
  `forwardIDToken.header` (the ID token handed to the next filter), `logoutPath`, `scopes`.
- `SecurityPolicy.spec.extAuth.grpc` — a gRPC ext-authz backend, no metadata requirement.
- `SecurityPolicy.spec.authorization` — claim/header/CIDR/CEL rules, first-match-wins.
- `EnvoyProxy.spec.filterOrder` — and this is the one thing that must change: the default order is
  `ext_authz → basic_auth → oauth2 → jwt_authn`, i.e. **ext_authz runs before OIDC**, so an
  authorizer would never see the identity. Moving `envoy.filters.http.oauth2` above
  `envoy.filters.http.ext_authz` is a supported field on an object this repo already owns
  (`infrastructure/edge/envoyproxy.yaml`).
- The running data plane is **envoy 1.40.2**, which has `forward_id_token` (added in 1.39.0).
- `opa-envoy-plugin` implements `ext_authz.v3.Authorization/Check` natively with no token gate; its
  decision object can carry `allowed`, `http_status`, `body`, `headers`, `response_headers_to_add`,
  `request_headers_to_remove`, and it receives `parsed_path`/`parsed_query`/`parsed_body` beside the
  standard attributes.

**The spike that proved the chain** (throwaway namespace `spike-gate`, deleted afterwards; a scratch
Gateway with its own `EnvoyProxy`, `whoami`, OPA and three hostnames):

| probe | result |
| --- | --- |
| bypass host, no identity | **200** — OPA allows |
| a host the table asks, no identity | **403** — OPA denies by default |
| same host, a fixture HS256 `x-id-token` carrying `groups: [friends]` | **200** — the header reaches OPA, the signature verifies, the group rule matches |
| gated host, no cookie | **302** to `https://<issuer>/login/oauth/authorize?...code_challenge_method=S256&...` with `CodeVerifier-edge`/`OauthNonce-edge` cookies on `domain=<zone>` |
| the same gated request **with the `filterOrder` knob removed** | **403** — ext_authz runs first and there is no redirect to do |

Two structural findings came out of the same run and change how the objects are shaped:

1. **A route-level `SecurityPolicy` replaces the Gateway-level one for that route** — the status said
   `Overridden … for these routes: [spike-gate/gated]`, so the gated routes' policy must carry the
   `extAuth` block *as well as* `oidc` (the Gateway-level policy keeps answering for everything
   else). The duplication is the price of "one route, two filters, one policy object"; the lint
   asserts the two `extAuth` blocks are identical.
2. The default filter order must be changed for the combination to work at all (the A/B above): a
   gate whose authorizer runs before its authenticator has no identity to authorize.

The OIDC policy's discovery is fetched by the **controller**, so the issuer has to be resolvable
from inside the cluster — `https://idm.<zone>` is, because the edge serves it; a name that only
resolves from a browser would fail the policy with `Invalid OIDC: … no such host`.

## Decision

### D1 — Authentication is Envoy's, against Rauthy

One `SecurityPolicy` targeting the gated HTTPRoutes carries `oidc` with Rauthy as the provider
(`issuer: https://idm.example.com/auth/v1/` — Rauthy's issuer carries a path and a trailing
slash, measured — and the client `edge`), `scopes: [openid, profile, email, groups]`, `cookieDomain: .<zone>`, a pinned `cookieNames.suffix` and
`forwardIDToken: {header: x-id-token}`. The OIDC flow is the edge's own; there is no authenticate
service, no session store and no second proxy.

`cookieDomain` is a real upgrade over both predecessors: Authelia's and Casdoor's gate cookies were
host-only, so every gated hostname had its own login. One Rauthy session now covers the zone.

### D2 — Authorization is OPA, and it is one Rego table

`openpolicyagent/opa:*-envoy` in its own namespace, `plugins.envoy_ext_authz_grpc` on a ClusterIP
port, policy from a ConfigMap. The table answers the same question Casdoor's `sites[]` did:

- a **bypass** host is allowed without identity;
- a **gated** host requires a valid `x-id-token` — verified with `io.jwt.decode_verify` against
  Rauthy's JWKS (`/auth/v1/oidc/certs`) and its `iss` (`https://idm.<zone>/auth/v1/`) — plus whatever group the row names;
- a **Machine Hop** is a path-scoped rule under its host;
- anything not in the table is denied (the fail-closed direction that `RouteClass` already
  enforces at the registry level).

`SecurityPolicy.extAuth` stays Gateway-scoped and `failOpen: false` stays, so an OPA outage closes
the edge rather than opening it — the same shape ADR-0078 measured. The gated routes get their own
policy (D1's `oidc` plus a copy of this `extAuth` block), because a route-level policy overrides the
Gateway-level one rather than merging with it — measured, and the reason the two blocks are asserted
identical by the lint.

### D3 — The one non-default knob: filter order

`EnvoyProxy.spec.filterOrder` puts `envoy.filters.http.oauth2` before
`envoy.filters.http.ext_authz`. Without it OPA runs first, sees no identity, and every gated request
is denied before the login redirect could happen. This is stated here because it is invisible in
both the SecurityPolicy and the Rego file, and a future reader will otherwise "clean it up".

### D4 — `x-id-token` must reach ext_authz

`headersToExtAuth` lists `cookie` (unchanged) and `x-id-token`; the OIDC filter adds the header and
ext_authz runs after it (D3), so OPA reads the ID token rather than a session cookie. Whether the
forwarded ID token is visible to a *later* filter is the spike's central question (§5.1 of the
plan) — the OIDC filter forwards it as an upstream header, and the filter order is what makes it
reachable.

### D5 — The policy table is the Rego data, and lint reads it

The table the live gate consults is `apps/opa/configmap.yaml`'s `hosts.json` (a JSON sidecar the
Rego file imports, so the Python lint reads data and never parses Rego). It is asserted, and so is
the Envoy half that feeds it:

- **4b (`gate_bypass`) keeps reading Casdoor's `sites[]` for the soak.** During the two weeks
  Casdoor is the rollback: reverting the gate PR makes its Sites the live table again, so they must
  keep agreeing with the registry's `edge:` column — that is what 4b checks.
- **4c (`ext_auth_source`) asserts the live table and its wiring**: `hosts.json` against the
  registry (`gated`/`bypass` per row, Machine Hop paths in both places, no row for a host no route
  serves), `extAuth.grpc` reaching `opa/opa:9191`, `headersToExtAuth` carrying `x-id-token`,
  `EnvoyProxy.spec.filterOrder` putting oauth2 before ext_authz, and each gated app's route-level
  `SecurityPolicy` (`oidc` with Rauthy's issuer + `forwardIDToken: x-id-token`, and the Gateway's
  `extAuth` block repeated verbatim).
- When Authelia retires (the second soak), 4b's Casdoor reader goes with it and the hosts-table
  check becomes the only bypass assertion.

### D6 — The Gate Classes and the Machine Hop survive unchanged

`edge: gated` / `sso` keep meaning "the table asks" / "the table allows"; the template keeps
rendering one HTTPRoute per app; the Machine Hop keeps being a declared path exemption, expressed as
a path-scoped rule in the same Rego table. Nothing in ADR-0030's inversion changes: the policy is
still one object plus one table, and a new route is unreachable until it is in the table.

### D7 — Casdoor's fork retires; nothing replaces it

ADR-0079's fork exists to satisfy Casdoor's forward-auth header expectations. With the gate moved,
the image retires and the edge runs an unpatched upstream again.

### D8 — Authelia remains the rollback until the second soak

Two weeks of the new gate answering, then Casdoor's PR-retire, then Authelia's. Each is its own
`git revert` unit, as ADR-0084 D11 states.

## Consequences

- One policy table again, and it is a file a human can read — the property ADR-0078 lost when the
  table became a DB row. The difference from Authelia's era: the table is Rego data with an
  explicit deny-by-default, not an ordered ACL list whose first match wins.
- **One login per zone** (D1) instead of one per hostname, and a `logoutPath` that clears it.
- Two new moving parts on the edge path: OPA (a small Go binary, no datastore) and the
  `filterOrder` knob. Both are asserted by the lint; neither is a fork.
- The gate no longer needs `X-Forwarded-Host` reconstruction or a patched binary, because the
  OIDC filter and ext_authz both read the subrequest the edge actually sends.
- A directory outage is still an edge outage (`failOpen: false`), as measured under ADR-0078; what
  changes is that the *login* now also depends on Rauthy's OIDC endpoint, so a Rauthy outage takes
  gated names down with 302s that cannot complete rather than 503s.
- MFA is now reachable through the gate: it lives on the Rauthy credential, and the OIDC flow
  exercises it. That is the point of ADR-0084 and this ADR together.

## Considered options

- **Pomerium ext_authz (first draft).** Measured impossible with a stock binary: `extAuthzTokenGate`
  rejects every foreign Envoy (`invalid ext_authz token`), Envoy Gateway has no way to set gRPC
  metadata, and the gate is a deliberate security control added upstream in 2026-12.
- **Pomerium as reverse proxy for the gated names.** Works (measured: 302 to authenticate, 200 for
  a public route), but it puts a second data plane in front of 5 names, retires the Gateway-level
  policy (the class would decide a route's *backend* instead of a table entry), and gives up the
  `failOpen: false` single object.
- **Fork Pomerium to drop the token gate.** Three lines, and it disables the exact control upstream
  added; it also puts a second fork on the critical path (ADR-0079's lesson).
- **Envoy `authorization` claim rules instead of OPA.** Zero new components: `oidc` + `jwt` +
  `authorization.principal.jwt.claims` in the same SecurityPolicy. Rejected because the policy
  spreads across one object per route (or a CEL rule per host) and there is no single readable
  table — the property 4b exists to assert.
- **Authelia back as the gate.** Keeps everything, but its MFA is its own credential store: the
  directory's MFA would not reach the gate, which is the reason ADR-0084 exists.

## Amendment (2026-12-16) — the group D2 promised lands, and it is the directory's one admission

D2 said a gated host requires the identity "plus whatever group the row names". It shipped with
that half missing: the Rego's `gated` rule asked for a valid RS256 token and nothing else, so
`gated` meant *any* account that could sign in. Rauthy's self-service registration is on
(`[user_registration] enable = true`, ADR-0084 D5) and `admin_force_mfa` covers admins alone, so a
stranger who signed up — in no group, never approved — walked into all four gated names. That was a
WIDENING against the gate this ADR replaced: Authelia's `access_control` ended in
`subject: 'user:zhao', policy: 'one_factor'`, and Casdoor's `gate` permission was
`users: [people/zhao]`, so a non-member reached none of them.

The admission is now stated twice and asserted once:

- `apps/opa/configmap.yaml`'s row carries `"groups": ["admins"]` beside `class`/`paths`, and the
  Rego requires the ID token's `groups` claim to intersect it. A row with no `groups` makes the
  rule undefined and the host is denied; a group name no account holds denies the same way. The
  failure direction is "nobody can enter", never "everybody can".
- The registry row declares the same list as `gateGroups:` — legal on `edge: gated` alone and
  mandatory there — and check 4c compares the two halves, exactly as it already compares
  `paths`/`machinePaths`. `scripts/rowschemamodel.py` refuses an empty list, a wildcard and a
  repeated entry; `gatemodel` additionally refuses a `groups` list on a `bypass` row and a
  `policy.rego` that never mentions `row.groups`/`claims.groups`, so the data cannot quietly
  become decorative.

The value is `admins`, and that is the whole of the parity argument. Authelia's table ended in
`subject: 'user:zhao'` and Casdoor's `gate` permission was `users: [people/zhao]`, so what these
four names admitted was ONE person. The `group:friends` rule that sat beside Authelia's wildcard
was a commented-out template — "to open ONE gated app to them, add the domain here" — and no domain
was ever added, so no gated name was ever open to the group. `admins` is that one person in the
directory's own vocabulary (ADR-0084 D10 records `zhao` as its only member), which keeps the
contract CONTEXT.md states: group names, not usernames, are what the directory promises to keep
stable across a rename.

`friends` on a gated row is therefore a DECISION to widen it, not a default — and these four are
the operator's private services (a download client, a manga library, an audio library, file sync)
that the old gate kept to the operator alone. The mechanism is one word in two files; check 4c
fails until both say it.

Two things this amendment records because the code cannot:

- **The claim exists only because the route-level `SecurityPolicy` asks for it.** `scopes` carries
  `groups` on each of the four `gate-oidc` policies; drop it there and every gated name answers
  403 to everybody, with nothing red anywhere — the same class of silent failure `x-id-token` in
  `headersToExtAuth` already has. The lint asserts the token header; nothing asserts the scope.
- **This is the one gate rule not asserted by evaluation.** Check 4c's Rego assertion is a mention
  check — the model reads data and never runs OPA. The decision itself was verified by hand
  before landing: a scratch JWKS served locally plus one RS256 token per case, against the shipped
  `policy.rego` and `hosts.json` — a friend **200**; a registered account in no group, a
  self-registered account with no `groups` claim, an `admins`-only account and no identity at all
  **403**; a `bypass` host **200**; an undeclared host **403**.

## Amendment (2026-12-16) — the JWKS fetch never ran, so the gate denied everyone

The gate above shipped answering **403 to every gated request, for every user, including the
operator**, and nothing said so. Cause, measured on the live cluster the day it landed:

```
$ kubectl -n opa port-forward deploy/opa 18181:8181 &
$ curl -s -X POST localhost:18181/v1/query -d '{"query":"data.envoy.authz.jwks"}'
{}
```

`jwks` was undefined, so `claims` was undefined, so `gated` never fired. The Rego's `http.send`
passed `"cache_duration": "300s"` — the v0 spelling. OPA 1.23.2's `v1/topdown/http.go`
(`allowedKeyNames`) carries `force_cache_duration_seconds` and no `cache_duration`, so the request
failed before any HTTP was made:

```
$ opa eval -d h4.rego 'data.t4.a'
{"error": {"code": "eval_http_send_internal_error",
           "message": "eval_type_error: http.send: operand 1 invalid request parameters(s): {\"cache_duration\"}"},
 "status_code": 0}
```

and the policy's `raise_error: false` — there so a directory hiccup denies instead of erroring —
swallowed it. The names had been dark since this ADR's commit, which is also the commit that
deleted Casdoor's gate: the four gated hostnames had no working gate at all.

Two things this amendment records, because the code cannot:

- **The spike's proof did not cover this path.** The table above says a fixture `HS256` token
  through a host the table asks returned 200 — a static-key harness, not the JWKS fetch. The one
  builtin on the critical path (`http.send` against Rauthy) was never executed, offline or live,
  before the gate replaced a working one.
- **4c now asserts the two keys.** `scripts/gatemodel.py`'s `_rego_jwks_params` refuses
  `"cache_duration"` and refuses `"force_cache"` without `"force_cache_duration_seconds"`, naming
  the measurement. It is a mention check, as `_rego_reads_groups` is — the model does not run OPA
  — but it is the check that would have caught this one.
