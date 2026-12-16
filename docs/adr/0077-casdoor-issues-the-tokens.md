# Casdoor issues the tokens: the OIDC provider moves off Authelia one client at a time

Status: Proposed (2026-12-13). **Superseded by [ADR-0084](0084-rauthy-holds-the-directory.md) (2026-12-16): Rauthy issues the tokens, Casdoor is retired.** Amends [ADR-0069](0069-casdoor-holds-the-directory.md) in one
sentence — "Authelia stays the gate and the OIDC provider" — of which the second half stops being
true here; the first half stands until [ADR-0078](0078-the-gate-answers-from-casdoor.md). It reads
ADR-0069 for the directory's shape (the `people` organization, the group names as the contract) and
[ADR-0051](0051-public-edge-is-an-allowlist.md) for why no identity surface is published. The
execution plan is `casdoor-migration-plan.md` §17–§19 (deleted 2026-12-16 with the retirement; it
lives in git history), beside the directory migration it continues.

## The problem

Authelia holds three roles in this cluster: the **Ext Auth** gate (the `SecurityPolicy` asks it
about every request), the **OIDC Provider** (eleven clients log in against it), and a directory
consumer (it binds Casdoor over LDAP). ADR-0069 kept all three there on purpose — replacing the
gate was "a separate, larger project" with two unproven preconditions. The operator has since
decided Authelia is to be retired **whole** (2026-12-13), which makes the OIDC role the first half
to move: it is the one that can move **one client at a time**, and every client that moves stops
depending on a component slated for deletion.

The constraint that shapes the move is OIDC's own: **a new issuer is a new identity**. Every client
re-binds its users when its issuer changes — by `email` or `preferred_username` where it can, by a
fresh `sub` where it cannot. That is not a cost to engineer away (`sub` is Casdoor's `user.Id`, a
UUID, in every token format it has); it is a cost to **spread out**: one client per change, each
with its own rollback to the Authelia issuer while Authelia still runs.

## Decision

**Casdoor is the OIDC Provider at `https://casdoor.example.com`** (no path, like Authelia's issuer),
and each Authelia client becomes one Casdoor `Application`:

- **One `Application` per client**, `organization: people`, `owner: admin` — the same one-to-one
  shape as Authelia's `clients[]`, so `init_data.json` reads like the ConfigMap it replaces and a
  client's rollback is deleting one entry. `people-app` stays the signup/login portal and is no
  app's client. Not a shared application: that model is for multi-organization SSO, and it would
  tie eight clients' signing key, group format and token lifetimes to one row.
- **The signing key is Authelia's, imported.** Casdoor's JWKS is built from a `Cert`'s
  *certificate*, and `populateContent` skips generation when both `certificate` and `privateKey`
  are present — so the one RSA key Authelia has signed with since the old k3s cluster goes in as
  `certs[admin/authelia-oidc]` (a 20-year self-signed certificate wraps the same public key), and
  **both issuers publish the same `kid` for as long as they coexist**. A client that has not moved
  yet is unaffected by one that has. The overlap ends when the last client moves; one key in two
  issuers is the price of moving them one at a time, and it is paid for days, not years.
- **`TokenFormat: JWT-Custom` + `tokenAttributes`, and this one was measured, not read.**
  Casdoor has three token formats and none of them gives a relying party all four things it
  needs: the standard OIDC claim names, `groups`, `email_verified` **always present** (OIDC
  Core §5.7 makes it required under the `email` scope — a `false` must be sent, not omitted),
  and a token that does not carry the whole `User` row. The default `JWT` format embeds that
  row (`properties`, `ldap`, `isAdmin`, `signinWrongTimes`, `lastSigninIp`, …) and names the
  username `name`. `JWT-Standard` was the first choice here and the first real token refuted
  it on 2026-12-13: `UserStandard` has **no `groups` field** and `getStandardClaims` never adds
  one, so `groups` was absent; `email_verified` was absent for zhao (`omitempty` on a `false`);
  and `id`/`owner` came along. `JWT-Custom` keys its `tokenFields` claims by the Go field's
  snake-case (`name`, `emailVerified`) — wrong for the same reason — **but its
  `tokenAttributes` reflect any `User` field under any claim name, and are merged last.** So
  the eight OIDC Applications carry `tokenFields: []` — empty, which `GetUserInfo` reads as "no
  whitelist, answer every field" (it emits the standard names itself under the `profile`
  scope) and `getClaimsCustom` reads as "emit no whitelisted fields", so the ID token carries
  nothing but the six attributes — and six `tokenAttributes` mapping
  `Name`/`DisplayName`/`Avatar`/`Email`/`EmailVerified`/`Groups` to
  `preferred_username`/`name`/`picture`/`email`/`email_verified`/`groups` — the first five
  verbatim, and `groups` as the **bare** names because `tokenGroupFormat: Name` is what
  `getTokenUser` applies to the `Groups` field before any format reads it. That is the value
  every consumer already reads (Grafana's `role_attribute_path`, dynacat's `allowed-groups`,
  the apiserver's `groups` claim mapping), so no consumer changes a line of claim
  configuration. The gate's two Applications keep `JWT-Standard`: forward-auth reads the
  database, not the token's claims, and a narrow token is the right default where nothing
  reads the wide one.
- **Lifetimes per role.** OIDC clients: `expireInHours: 168`, `refreshExpireInHours: 168` (the
  seven days Authelia's `lifespans.refresh_token` gave). The gate gets its own `Application`
  (`gate`, 30 days, no refresh) in ADR-0078 — a browser session and a relying party's credential
  are different things and should not share a row.
- **Casdoor accepts only PKCE S256, and PKCE is optional.** A `code_challenge_method`
  of `plain` is refused (`controllers/auth.go`); an absent `code_challenge` is not — the token
  endpoint then falls back to `client_secret`. So every client moves as it is: outline (1.9.2,
  `plugins/oidc/server/auth/oidc.ts`) and qui send S256 automatically when the discovery document
  advertises it (Casdoor does), and openlist — whose `ssologin.go` builds a bare `AuthCodeURL`
  with no verifier — moves without one, on its secret. Stricter than Authelia only in that `plain`
  is not an option for anyone.
- **`access_token_signed_response_alg: none` has no Casdoor equivalent**: every token is RS256.
  Grafana is the only client that asked for `none` today; it moves with a login → refresh →
  survive-the-access-token-lifetime probe, and reverts by changing three URLs back.
- **Consent is not asked.** `CheckConsentRequired` returns false for an application with no
  `customScopes`, so dynacat's `consent_mode: implicit` — added because Authelia's default showed a
  consent page on every visit (2026-12-09) — has nothing to preserve.

### Where the configuration lives

The directory already lives in postgres, not git (ADR-0069, "Consequences"), and `init_data.json`
is the declarative path that ADR named. It is taken now, in a two-layer shape the repo's CI
posture forces:

- `apps/casdoor/init-data.yaml` — **plaintext**: `sites[]`, `permissions[]`, `applications[]`
  without their secrets, `certs[]` without the private key. This is what lint reads.
- `apps/casdoor/init-data.sops.yaml` — **the secrets only**: `certs[].privateKey` and the eight
  `applications[].clientSecret`. Casdoor compares `clientSecret` in constant time against the
  **plaintext** (it stores no hash), so each app's existing SOPS value is carried over verbatim and
  the app's own secret file does not change.
- An **initContainer merges** them into the one `/init_data.json` Casdoor reads, keyed by
  `owner/name`. Lint check 25 asserts the SOPS overlay's key set equals the placeholders the
  plaintext skeleton declares — readable without the age key, because sops encrypts a value and
  leaves its key in clear — so a client added to the skeleton without its secret is a finding at
  commit, not a login that fails at the token endpoint (where the merge would otherwise stop the
  pod at `Init:Error`).

This rather than one SOPS file for everything because **CI never decrypts SOPS in this repo**:
`validate.sh` withholds ciphertext from the schema pass, check 21 reads the age *stanza* without a
key, and the only two consumers of the age private key are Flux in-cluster and `mise run` on the
operator's machine. Putting the key into GitHub Actions to let two lint checks read a policy table
would hand CI the plaintext of every secret in the cluster — a trust surface no check is worth.
A reader needs the plaintext to judge the policy, so the policy is plaintext.

### Which clients

| Client | Where its config lives | Moves by |
| --- | --- | --- |
| outline | git (ConfigMap endpoints + SOPS secret) | one PR |
| qui | git (`QUI__OIDC_ISSUER` + SOPS) | one PR |
| dynacat | git (`issuer-url` + SOPS) | one PR |
| grafana | git (infra monitoring HelmRelease + SOPS) | one PR |
| headlamp | git (SOPS) **and the Kubernetes apiserver** (`terraform/control-plane.yaml.tpl`, `jwt[0].issuer.url`) | one PR for the first, `mise run tf-apply` for the second — a merge does not move the apiserver |
| immich, openlist, moviepilot | **not in git** — each app's own UI / database / plugin config | by hand, recorded in the PR that moves the git-side clients |
| headscale (vps-hk), proxmox (pve), home-assistant (homeassistant.lan) | off-cluster | **dropped** (operator, 2026-12-13); a future need is one new `applications[]` row, unrelated to this move |

The three UI-configured clients are left where they are, deliberately. Making immich's `IMMICH_OAUTH_*`
env override its database, or openlist's scheme loader declarative, are three small projects with
their own acceptance — none shares a rollback unit with this one. ADR-0069's "the directory now
lives in a database" gap is annotated, not fixed.

## What this costs

- **Every user of every client is a new OIDC identity once.** Apps that key on `email` or
  `preferred_username` re-attach to the old account (Grafana's `login_attribute_path`, Outline's
  `OIDC_USERNAME_CLAIM`, the apiserver's `claim: email`); an app that keys on `sub` creates a
  second account and the old one is orphaned. The per-client acceptance step is "the old user is
  still the old user", and it is not optional.
- **A client cannot be moved and its discovery checked offline.** Each app resolves the issuer at
  its own pace (dynacat fatally at startup — its `deps: authelia` becomes `deps: casdoor`); the
  acceptance is a login, not a plan.
- **Two issuers sign with one key for the length of the move.** A token minted by Authelia
  validates against Casdoor's JWKS and vice versa. Audiences differ per client, so a token is
  refused by the wrong app, but the overlap is real and is closed by the last PR, not forgotten.
- **`authelia.example.com` stays `native` and unpublished** until ADR-0078's soak ends, for the
  same reason it is today: a moved client's rollback needs it.

## Alternatives rejected

- **Move every client in one change.** One mis-mapped claim (Grafana's `role_attribute_path`, for
  instance) and eleven apps are logged out together, with one rollback that reverts the correct
  moves too. The per-client rollback unit is the whole reason for the imported key.
- **A fresh Casdoor-generated signing key, switched atomically.** Cleaner cryptographically, and it
  forbids the overlap — so it forbids moving one client at a time.
- **A shared application** (`isShared`, URL client_id). Fewer rows; one signing application whose
  cert, group format and lifetimes every client inherits. The one-to-one shape is what makes a
  client's row readable as the Authelia block it replaces.
- **Declare the three UI-configured clients now.** Scope: three unrelated apps' internal config,
  three acceptance criteria, no shared rollback.

## Verification

PR-1 (the key, the eight applications, the init_data mount) is verified by **dump diff**: a
`casdoor -export` taken before the mount and one after, identical except timestamps — because
`init_data.json` in merge mode overwrites every field it names, and an `applications[]` entry that
omits `clientSecret` would blank it. Then `/.well-known/openid-configuration`'s `jwks_uri` must
list the `kid` Authelia's JWKS lists today, and one real ID token decoded must carry
`preferred_username`, `email`, `email_verified` (present even when false) and the bare `groups`
— and must not carry `properties`, `ldap`, `isAdmin`, `id` or `owner`. **That token is fetched
without a browser**: `POST /api/login?clientId=…&responseType=code&redirectUri=…&scope=…
&code_challenge=…` with the user's credentials in the body (the `application` in the body and
the `clientId` in the query must name the SAME Application — Casdoor refuses otherwise), then
`POST /api/login/oauth/access_token` with the secret and the verifier. It is how the first
`JWT-Standard` token was taken, and the token is what changed the format. Each client PR is
verified by a login whose four claims are compared with the Authelia-era values (`sub` differs,
the other three do not), the old user still being the old user, and a refresh that outlives the
access token.

**The apiserver's half is the one that was never working, and the migration is where it was
found.** `terraform/control-plane.yaml.tpl` names the issuer whose ID tokens the API server
validates (`audiences: [headlamp]`, username from `email`, groups from `groups`). After the
issuer moved, a real token was refused — `oidc: email not verified` — and the audit log showed
`hello@example.com` had appeared **zero** times: the path had never accepted a token, under
Authelia either, because Kubernetes requires `email_verified: true` when the username claim is
`email` and the `people` organization's rule left it false for both humans. So
`apps/headlamp/oidc-rbac.yaml`'s `User hello@example.com` had never matched, and headlamp's
access worked only through its `-in-cluster` ServiceAccount. The fix is a data change, not a
manifest: `POST /api/update-user` with `emailVerified: true` for the two real accounts (their
mailboxes are real). After it, the token authenticates as `hello@example.com` with
`groups: [friends admins GrafanaAdmin JellyfinAdmin]`, `kubectl get nodes` succeeds through the
`admins` binding, and a token minted for another audience is still refused. `casdoor-migration-plan.md`
§17.4b (deleted 2026-12-16) carries the log and the steps.
