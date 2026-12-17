# Rauthy holds the directory

Status: Accepted (2026-12-16; proposed 2026-12-15). Supersedes [ADR-0069](0069-casdoor-holds-the-directory.md) in part
(the directory's *component*, not the fact that there is one), amends
[ADR-0077](0077-casdoor-issues-the-tokens.md) in part (the *issuer*), and was executed by
`rauthy-gate-migration-plan.md` (deleted 2026-12-16 with the retirement; in git history). It does not touch the gate — that is
[ADR-0085](0085-envoy-answers-the-gate.md).

## The problem

Casdoor has been the directory since 2026-12-10 and the OIDC provider since 2026-12-13. Two days of
real use produced two upstream bug reports and one defect that is not a bug we can wait out:

1. **MFA and LDAP are mutually exclusive.** `handleBind` refuses a bind outright when the account
   has MFA enabled (`if bindUser.IsMfaEnabled() { InvalidCredentials }`). The directory therefore
   cannot be both secure for the humans who use it and usable by the one consumer that speaks LDAP
   (Jellyfin). Every other gap is survivable; this one is a fork in the product's design.
2. **The LDAP surface cannot write.** Bind + Search only, so no PasswordModify: changing a password
   from any LDAP-using app is impossible, and a bind identity must be an organization admin because
   no read-only bind DN exists.
3. **What we bought Casdoor for is a database row.** Self-registration + approval works, but the
   policy table and the directory both live in Casdoor's DB, where a plan cannot declare them.

Two candidates were read in the source and one was measured:

- **Kanidm** would have worked through a fallback (`allow-primary-cred-fallback` + a domain switch,
  measured: a person with no posix credential binds with the primary password, and a TOTP account
  still binds with it), but the model carries three sharp edges we would have had to write down:
  LDAP bind reads an *optional* posix credential that **silently takes over** the moment it exists,
  usernames are SPNs (`zhao@idm.<zone>`) that the OIDC clients would store, and the default OIDC
  posture (ES256 + mandatory PKCE) would have needed a per-client matrix over all eight clients.
- **Rauthy** (v0.38.3) ships a **read-only LDAPS server written for this exact consumer** — its
  documentation names the Jellyfin LDAP plugin and gives the field table — and separates the two
  credentials the problem is about: LDAP bind checks the local password and **never does MFA**, so
  an account with MFA keeps working over LDAP. It also signs **RS256 by default** (what the current
  eight clients already use) and its `preferred_username` is a free field, so no username becomes a
  SPN.

## Decision

### D1 — One directory, on the cluster's Postgres

Rauthy at `idm.example.com`. Its data goes to **Postgres on the cnpg cluster** (`hiqlite = false`,
a new `rauthy` database, password under the Role-Password Mirror) rather than the default embedded
Hiqlite: the cluster already backs up, snapshots and restores Postgres, and a directory that needs
its own backup story is a directory that gets restored wrong. One replica; Rauthy's HA story is
Hiqlite's raft, which this deployment does not use.

One detail worth carrying into the manifest: Rauthy parses its `[cluster]` section **even when
`hiqlite = false`** (read in `rauthy_config.rs`), so the raft/api secrets and the single-node
`nodes` line must be present regardless, or the process panics at startup.

> **Amended 2026-12-16 — D2/D3 were blocked by the user-bind rule, fixed in 0.38.4.** Measured on 0.38.3:
> the Jellyfin LDAP-Auth plugin binds the user on a new connection, and Rauthy refused a confidential
> client's user bind without a same-connection service bind. `sebadob/rauthy#2109` (shipped in v0.38.4 the
> same day) makes user binds work on any connection — the client secret still gates the service bind and
> the directory search, a user bind only proves the user's own password and reads only that entry. The
> Jellyfin LDAPS path stands as written, on 0.38.4 or newer.

### D2 — LDAPS only, read-only, per-client subtree, cluster-internal

`[ldap] enable = true`, port 6360, `base_dn = dc=idm,dc=example,dc=com`. Implicit TLS only —
StartTLS does not exist (same as Kanidm), and behind a plain-HTTP Rauthy the LDAPS listener needs
its own certificate (`ldap.cert_path`/`key_path`, the `idm.example.com` cert). The port is
ClusterIP-only and never routed; the one consumer is inside the cluster.

The layout is per client: `cn=<client_id>,ou=clients,<base>` is the app's bind DN **and** its search
base, with `ou=people` (users, `uid`/`mail`/`cn`/`memberOf`) and `ou=groups` below it. Jellyfin is
one confidential client with the `password` flow enabled; its bind DN is
`cn=jellyfin,ou=clients,dc=idm,dc=example,dc=com` and its password is the client secret
(service bind). A user bind only works on a connection that already did that service bind — which
is exactly what the Jellyfin LDAP plugin does.

### D3 — A PAM username is what puts a person in the directory

LDAP's `uid` is the user's **PAM username**: an admin-created, immutable, lowercase Linux name. A
user without one is not in the directory and cannot bind. That is the one per-person admin action
beyond group membership — and it is also the mapping key the Jellyfin plugin matches on, so it is
created once and never renamed.

### D4 — MFA is opt-in per user; only the admins-only names force it

A user turns on passkeys/OTP in their own dashboard, or does not. **Amended 2026-12-17:** the
original text had `[mfa] admin_force_mfa = true` (the default) keeping the admin UI behind MFA;
that is now `false`, and the `rauthy` client's own `force_mfa` row is off too (Rauthy ignores that
flag on the admin client anyway). The only forced-MFA surface is the `edge` client
(`force_mfa = true`, Rauthy DB state per D9), whose four hosts — lanraragi, neokikoeru, qbittorrent
and syncthing — are the admins-only `gated` rows in `apps/opa/configmap.yaml`. Because LDAP bind
never does MFA (D2), an account with MFA keeps signing into Jellyfin with its password: the
exclusivity that forced this migration is gone by construction, not by a workaround.

### D5 — Self-registration is on, and a group is the only admission

`[user_registration] enable = true` with activation mail through the **Mail Relay** (Rauthy's SMTP
settings: `smtp-url: smtp-relay.smtp-relay.svc:25`, `smtp-from: Rauthy <rauthy@<zone>>`). The form
sits behind a proof-of-work challenge; the activation link is where the new account sets its first
password or passkey and where the address becomes verified. There is **no approval queue** — an
account with no group is an account with no access. `friends` stays the only admission that means
anything (Jellyfin's filter, Grafana's group mapping, the gate's policy rows), granted by hand.

### D6 — Passwords are reset, not migrated

Casdoor stores bcrypt; Rauthy accepts none of it. The two real people reset through Rauthy's own
password-reset/magic-link mail flow. No password-proxy step, no temporary password in a SOPS file.

### D7 — The username is the username

Accounts keep the names they have (`zhao`, `test`). `preferred_username` is a free field on the
user, so the OIDC clients keep seeing the same values they see today, and the Jellyfin plugin's
`uid` attribute is the PAM username (D3) so the existing mapping keys survive.

### D8 — RS256 stays; PKCE is per client; the `groups` claim needs its scope

Rauthy signs with **RS256** by default (Ed25519 and ML-DSA are available, not needed), which is
what all eight clients already consume. PKCE is configured per client and is off where the client
cannot do it. The `groups` claim is emitted **only when the client requests the `groups` scope**
(read in `token_set.rs`), so Grafana and the apiserver's OIDC config get it explicitly;
`email_verified` is emitted (the apiserver requires it).

### D9 — The directory is state, and the repo says so

Users, groups, PAM usernames, clients and their secrets are DB rows created through Rauthy's admin
API (a bootstrap API key from `bootstrap_dir`), kept as a **bootstrap script plus a runbook** — the
`init_data.json`-style "file is the truth" does not exist here either. What must not regress is
recorded as probes in the plan: the `ldapsearch`/`ldapwhoami` set against the Jellyfin subtree, and
the three-cell client matrix.

### D10 — The entity set is exactly what the Casdoor directory holds

`zhao` (groups `friends`, `admins`, `GrafanaAdmin`, `JellyfinAdmin`, plus a PAM username), the
`jellyfin` confidential client, the four groups, the eight application OIDC clients and the gate's
own `edge` client. `test` is **not** migrated: it exists to prove pipelines, not to be a person,
and its Jellyfin user keeps its data while losing its login source. The Casdoor bind accounts
`authelia` and `jellyfin-lldap-admin` retire with their consumers.

### D11 — Order of retirement

Casdoor retires after the gate has moved and the soak has passed; Authelia retires after a second
soak. Two old components, two rollback points: the plan never asks for both to be deletable in the
same PR.

## Consequences

- MFA and LDAP stop being exclusive, and nobody needs a second password: one credential signs into
  everything, and a TOTP/passkey account still binds to Jellyfin.
- We give up: the approval queue (a signup is an account with no access rather than a pending row),
  a declarative directory (DB state now), the "one binary is directory + issuer + gate" shape, and
  the alternative of a directory that also serves Unix (PAM hosts/NSS) — nothing in this cluster
  asks for that.
- One admin step per person remains (the PAM username, D3). It is immutable by design; a rename is
  a delete and re-create.
- Registration is reachable from the tailnet only. That is the current publication state
  (ADR-0051), not a new decision.
- **The component is younger than the one it replaces.** Rauthy is essentially a single-maintainer
  project. The mitigations are the ones this repo already uses: pin the image, probe the bind path
  and the login path after every upgrade, and keep the Casdoor and Authelia retirement behind two
  soaks so a rollback does not depend on Rauthy behaving.
- One more component whose data is not recoverable from git, now sitting on the database the
  cluster already backs up (D1).

## Considered options

- **Keep Casdoor and wait for an upstream fix.** The MFA/LDAP mutex is not a bug but the shape of
  `handleBind`: `IsMfaEnabled` → `InvalidCredentials`, with no fallback path. Waiting means the
  directory cannot do MFA for as long as it is the directory.
- **Kanidm (read in source, spiked).** Workable, and its fallback was measured to work with MFA on
  — but it needs a rule to stop anyone from enabling a posix credential (which silently takes over
  the LDAP bind), it turns every username into an SPN the clients store, and it would have made the
  eight clients a per-client ES256/PKCE matrix. Rauthy removes all three, at the cost of a younger
  project.
- **Return to lldap.** It never had registration, an OIDC issuer or any MFA story; it is the thing
  the Casdoor migration replaced.
- **Casdoor as the issuer, Rauthy as the directory.** Two stores, two sets of group names, and
  Casdoor would still need accounts to issue tokens from.
- **Kanidm or Rauthy plus Authelia as the gate.** Authelia keeps its own credential store, so MFA
  would be a second place passwords and second factors live — the duplication the directory exists
  to remove.
