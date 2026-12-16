# The gate answers from Casdoor: init_data.json is the policy table, and Authelia retires

Status: Proposed (2026-12-13). **Superseded by [ADR-0085](0085-envoy-answers-the-gate.md) (2026-12-16): the gate answers from Envoy's OIDC + OPA and Casdoor's Site table is retired with it.** It answers the question [ADR-0069](0069-casdoor-holds-the-directory.md)
left open ("Not a replacement for Authelia … a spike is the precondition") and lands after
[ADR-0077](0077-casdoor-issues-the-tokens.md) has moved every OIDC client, because a gate cutover
with clients still on Authelia would leave one component holding both roles for no reason. It
amends the Authelia-named paragraphs of [ADR-0020](0020-edge-gate-classes.md) (the Gate Class
vocabulary, which survives unchanged) and [ADR-0030](0030-envoy-gateway-edge.md) (the
`SecurityPolicy` object, whose shape survives with a new backend) and is executed by
`casdoor-migration-plan.md` §17.3 (PR-gate) and §17.5 (PR-retire) — deleted 2026-12-16, in git
history only.

## The problem

The Ext Auth gate is Authelia's `access_control`: one ConfigMap, first-match-wins, read by
`scripts/gatemodel.py` so that lint 4b/4c can hold the App Registry's Gate Class and the bypass
table against each other. It is the only policy table in the cluster and the one place "which gate
holds this name" has an answer. ADR-0069 declined to move it for two reasons it called unproven
and one it called structural. All three are now settled from the source (v4.37.0, the deployed tag):

1. **Envoy's ext_authz subrequest carries no `X-Forwarded-Host` by default.** Envoy Gateway
   forwards only Host, Method, Path, Content-Length and Authorization plus whatever
   `headersToExtAuth` lists; Casdoor's `HandleForwardAuth` reads `X-Forwarded-Host` (or
   `X-Original-URL`) and answers 400 without one. The fix is one list entry, not a spike.
2. **Casdoor's session cookie is host-only.** `casdoor_access_token` is set with no `Domain`
   (`service/oauth.go`), so there is no equivalent of Authelia's single `example.com` cookie.
   Instead, **every protected hostname gets its own OAuth round trip and its own cookie**; what
   makes it still feel like SSO is Casdoor's *own* session (`casdoor_session_id`, sliding 30
   days), which makes the authorize step silent from the second hostname on. The model is
   different, not broken — and the difference is a cost this ADR states below.
3. **~22 names move from a ConfigMap into Casdoor's database.** That was the structural one, and
   `init_data.json` is the answer ADR-0069 already named: `sites[]`, `rules[]` and
   `permissions[]` are all in its schema, and merge mode overwrites the fields a file names.

## Decision

**`SecurityPolicy/authelia-ext-auth` points at `casdoor.casdoor.svc:8000` at `/api/forward-auth`**,
in one change, and the policy table becomes `apps/casdoor/init-data.yaml`'s `sites[]` and
`permissions[]` (the plaintext layer of ADR-0077's two-layer `init_data.json`; CI reads it without
a key).

- **One `Site` per hostname — all twenty, not only the five gated ones.** A hostname with no Site,
  or a Site with no `casdoorApplication`, is a **403**, not a pass-through: Casdoor has no
  "ungated" answer. So the fifteen names Authelia bypassed each get a Site too.
- **Bypass is a `Permission`, not a path exemption.** `CheckLoginPermission` is deny-override,
  then allow, then *deny-by-default when only Allow permissions exist* — so "nobody is restricted"
  is a row, not an absence: `gate-bypass` with `users: ["*"]` (which `IsUserHit` treats as
  everyone), `resourceType: Application`, `effect: Allow`. The fifteen bypass Sites name
  `casdoorApplication: gate-bypass`. `PublicPaths` — Casdoor's per-path no-auth list — is
  **reserved for the Machine Hop**: it is path semantics, and the hop is a path.
- **The operator fallback is a `Permission` too.** Authelia's `subject: user:zhao, policy:
  one_factor` becomes `gate` with `users: [people/zhao]`; the five gated Sites name
  `casdoorApplication: gate`. Friends-group rules, when one is wanted, are one more `Permission`
  row (`groups: [people/friends]`, `resources: [gate]`) — the same act as Authelia's commented
  template, in a row instead of a comment.
- **The Gate Class Table does not change.** `gated` → asked, `sso`/`native`/`machine` → not asked:
  still true of the edge, whatever answers. What changes is where lint verifies it: `gatemodel.py`'s
  `AutheliaModel` becomes the **Gate Model**, reading `sites[]`/`permissions[]` instead of
  `access_control`; check 4b/4c keep their numbers (citations are `4b`/`4c` in a dozen documents)
  and change their subject; `gateclass.py`'s four rows stay and `test_gateclass.py` asserts them
  against the new file. The ORDER dimension the Authelia Model existed for — first-match-wins —
  has no counterpart in a count model, and the model is simpler for it.
- **The gate has its own `Application`** (`gate`: 30-day access token, no refresh token), because
  the cookie's lifetime *is* that application's access-token lifetime and a relying party's
  credential (ADR-0077's 168 hours) is a different thing.
- **A `ReferenceGrant` in `casdoor`** lets the `networking`-namespace `SecurityPolicy` reach the
  Service — the same object that makes today's gate real (`apps/authelia/referencegrant.yaml`),
  failing the same loud-but-only-at-the-policy way without it.

This is the project's **one real cutover**: Envoy Gateway allows one ext_authz per Gateway, so
there is no per-hostname middle state. It is fail-closed by construction (`failOpen: false`, and
an un-Accepted policy passes nobody), and it is verified before merge by a server dry-run and a
dump diff of the twenty Sites, then after by the probes in Verification.

## What this costs, stated as plainly as ADR-0069 stated its LDAP costs

- **Two-factor becomes one-factor, cluster-wide.** Authelia's `authorization_policy: two_factor`
  on seven OIDC clients has no Casdoor equivalent: MFA is an organization `mfaItems` rule or a
  user's own, and it applies to *every* login — gate, OIDC, the Casdoor UI — not per client. And
  ADR-0069's §11.3 still holds: a user with MFA enabled cannot bind over LDAP, so MFA for zhao
  costs zhao his Jellyfin login until Jellyfin speaks OIDC. **This ADR moves the cluster to 1FA
  for everyone**; the tailnet (ADR-0051) is the boundary it relies on. Turning MFA on for the
  operator, with Jellyfin moved to an OIDC plugin, is the next project, not a rider on this one.
- **No idle timeout.** Authelia signed a session out after 24 h of inactivity (2026-12-09); a
  Casdoor access token has an absolute lifetime and no inactivity clock. The gate cookie lives 30
  days from its last authorize, period. Revocation is by hand, as it was.
- **One redirect per hostname, on first visit.** After that `casdoor_session_id` makes it silent.
  Authelia's one-cookie model had no first-visit cost; this is the price of host-only cookies.
- **Identity headers are renamed** from `Remote-*` to `X-Forwarded-{User,Email,Groups}`. No app in
  the repo reads either set (the only consumer was the retired enrollment page), so nothing
  breaks — and nothing is gained by pretending the names are the same.
- **`casdoor.example.com` must be in the bypass table or the gate loops** on itself, exactly as
  `authelia.example.com` is today.

## Alternatives rejected

- **Per-route `SecurityPolicy` objects, moved hostname by hostname.** Envoy Gateway accepts one
  ext_authz per Gateway target; two policies on the same Gateway race. It is also the hand-mounted
  shape ADR-0020 retired (5 of 28 routes gated, the rest by nothing).
- **Keep Authelia as the gate forever, Casdoor as the IdP.** Two identity components, one of them
  unable to sign anyone up; the directory already moved. A gate that reads the directory it sits
  beside is one component, not two.
- **Bypass via `PublicPaths: ["/"]`.** Equivalent for a whole name, but it is the path mechanism,
  and using it for whole names leaves the Machine Hop no distinct home.
- **Put the age key in CI and keep one SOPS file.** Rejected in ADR-0077; the policy table being
  plaintext is what lets 4b/4c run at all.

## Verification

Before merge: `kubectl apply --dry-run=server` on the `SecurityPolicy` and `ReferenceGrant`, and a
dump diff showing the twenty-six Sites and their permissions exactly as the plaintext layer
declares them. After: the five gated names redirect an anonymous browser to
`casdoor.example.com/login/oauth/authorize`, a login at `<host>/caswaf-handler` sets the host-only
cookie, and the page then returns with `X-Forwarded-User` at the backend; the twenty-one bypass
names answer 200 with no cookie at all; and an OIDC client logs in without meeting the gate.
**Casdoor's pod killed closes the whole edge — bypass names included (500, not a pass-through).**
That is measured, not assumed: the Gateway-scoped policy asks about every request and *Casdoor*
answers the bypass Sites too, so an unreachable auth server is an unreachable edge, exactly as an
Authelia outage has been since ADR-0030 (`failOpen: false` is the switch, and it is the same one).
What survives is what never asked: already-issued OIDC tokens are self-contained, so the apps
that log in on their own keep working for anyone already signed in. Rollback is
`git revert` of one file, with Authelia still running — which is why Authelia is retired only
after a fourteen-day soak (the lldap rhythm, ADR-0069 D13) in a separate change whose checklist is
`casdoor-migration-plan.md` §17.5 (deleted 2026-12-16): the app directory, its registry row and the
six `deps` that
name it, its database and role mirror, the bind account `authelia` in Casdoor, the `gatemodel`
reader and its tests, the `PROTECTED_PUBLIC_NAMES` tuple, and every document that says "Authelia"
about the gate — with ADR-0020/0030/0047 annotated, not rewritten.
