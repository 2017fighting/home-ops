# Casdoor holds the directory; Authelia still holds the gate

Status: Accepted (2026-12-10). **Superseded by [ADR-0084](0084-rauthy-holds-the-directory.md) (2026-12-16): Casdoor is retired — Rauthy holds the directory.** **Amended 2026-12-14: lldap is retired** (the soak ended at ten days,
not fourteen; see the amendment at the end — the rollback this ADR promised is now a snapshot
rebuild). It reads [ADR-0020](0020-edge-gate-classes.md) (the Gate Class and
the "one user store" claim this restates), [ADR-0026](0026-registry-retired-images-from-upstream.md)
(a pinned tag is the version signal), [ADR-0051](0051-public-edge-is-an-allowlist.md) (why an `sso`
name cannot be published) and [ADR-0055](0055-pvc-snapshots-are-a-storageclass-tier.md) (the lldap
volume's retirement). It amends ADR-0020's two `lldap` references rather than its vocabulary, and
adds one term to `CONTEXT.md` (**User Directory**).

## The problem

**Nobody could join without the operator.** Authelia has no registration flow, and lldap's UI is an
admin console — so a friend, a family member, a new household device owner existed only after
someone opened lldap, typed a username and a temporary password, and told them what it was. Every
addition was an operator task, which is fine at two people and does not survive wanting more.

That is the whole motive. It is worth stating plainly because the migration **costs** capability
elsewhere, and a reader who only sees "we moved the directory" will not understand why:

- Casdoor's LDAP server implements **Bind + Search only** (`ldap/server.go`: two routes registered,
  no Add/Modify/Delete/PasswordModify). Nothing can change a password through it.
- A user with MFA enabled is **refused at bind** (`handleBind` → `bindUser.IsMfaEnabled()` →
  InvalidCredentials). Casdoor's MFA and any LDAP consumer are mutually exclusive.
- There is **no read-only bind account**: wildcard searches need a global admin or that
  organization's org admin, so Authelia's and Jellyfin's bind identities can read the whole
  directory if they leak (they still cannot write a byte).
- lldap stores OPAQUE (`opaque-ke`) registration records; Casdoor hashes with bcrypt/argon2. No
  password can be carried across, so everybody sets one again.

## The decision

**Casdoor is the directory. Authelia stays the gate and the OIDC provider.** `apps/casdoor/` runs
`casbin/casdoor:v4.34.0` with postgres (`pg-casdoor`), serves the web UI at `casdoor.example.com`
(`edge: sso`, authelia bypasses it — a gate in front of the store it binds is a loop) and an
unrouted LDAP port on `casdoor.casdoor.svc:3890`.

- **The DN shape is preserved**, because so much else keys off it: the organisation is named
  `people`, so `ou=people,dc=homelab,dc=com` is still the base, users are still `cn=<name>` in every
  place a consumer looks, and the bind DNs are still `cn=<account>,ou=people,dc=homelab,dc=com`.
- **Usernames are the user's `name`.** Casdoor publishes it as `cn` and puts a UUID in `uid`
  (`buildUserSearchEntry`: `uid=<user.Id>,cn=<user.Name>`), and Authelia is configured with
  `attributes.username: cn`. The alternative — leaving Authelia on `uid` — authenticates people
  successfully and then stores a UUID as the session identity, which turns `subject: user:zhao`
  into a rule that matches nobody, with no error anywhere.
- **Group names are the contract, and all four move.** `friends` (Authelia ACLs, dynacat's
  sign-in allow-list and page groups), `admins` and `GrafanaAdmin` (Grafana's
  `role_attribute_path`), `JellyfinAdmin` (the LDAP plugin's admin filter). A migration that built
  only `friends` would silently demote the operator in Grafana.
- **Jellyfin's restrictions survive**: the plugin keeps its friends-only search by
  `memberof=cn=friends,ou=people,…` and its admin group by `memberof=cn=JellyfinAdmin,ou=people,…`,
  because Casdoor publishes `memberOf` (in DN form) *and* translates a `memberOf` equality filter
  into "members of that group". Both facts are the reason this migration is small; they are also
  the newest code Casdoor has, which is why the image tag is pinned and why the acceptance step
  below exists.
- **passwords are re-set, not carried** (the only route: see the OPAQUE line above). Two real humans,
  one window, a temporary password each and the Casdoor page to change it.
- **Signup is on, approved, and grants nothing.** `people-app` has `enableSignUp` +
  `signupApproval` and an empty `defaultGroup`: a new account can sign in to the Casdoor console
  and nothing else, because every app's actual permission comes from `friends`. A person enters
  `friends` when the operator puts them there — the same act as before, now one click instead of
  account creation.
- **Third-party login is a layer, not a substitute.** A WeChat/QQ signup creates a user with **no
  password**, and LDAP binds with a password. Casdoor can close that loop — `SetPassword` skips
  the old-password check when `Password == ""`, and `NeedUpdatePassword` makes the login API issue no
  credential at all, only `RequiredUpdatePassword` — so the flow is "third-party signup → forced
  set-password → then (and only then) LDAP works". No provider is configured yet: WeChat's web
  login needs a company, an approved app and a filed domain, none of which is settled here.

## What this is not

- **Not a replacement for Authelia.** That is a separate, larger project, and the honest reason is
  mechanical: Casdoor's gate equivalent is `/api/forward-auth` — a reverse-proxy subrequest that
  finds the site by `X-Forwarded-Host` and returns `X-Forwarded-User/Email/Groups` from a
  `casdoor_access_token` cookie — while this cluster's gate is Envoy Gateway `SecurityPolicy`
  ext_authz asking Authelia, whose whole policy table lives in git as a ConfigMap and is read by
  `scripts/gatemodel.py` to keep the App Registry honest. Two things gate it: it is unproven that
  the ext_authz subrequest carries `X-Forwarded-Host`, and it is unproven that the Casdoor session
  cookie can cover `*.example.com` the way Authelia's single `example.com` cookie does. A spike is
  the precondition, and `init_data.json` (+ a dump diff) is the chosen way to keep such a policy
  table declarative if it ever happens.
- **Not a second user store.** There is still exactly one directory; the term's `_Avoid_` line in
  `CONTEXT.md` now points at Casdoor instead of lldap, and lldap was deleted on 2026-12-14
  (amendment below).
- **Not public.** `casdoor.example.com` carries no `public:` — ADR-0051 permits publication on
  `native`/`machine` rows only, and an identity store on the internet is the shape it retired. The
  consequence is also the migration's unfinished half: a friend who has not joined the tailnet
  cannot reach the signup page, so "lower the cost of joining" is currently "lower it for people
  who can already reach the cluster".
- **Not MFA.** See above: MFA in Casdoor breaks the LDAP bind. 2FA stays in Authelia, and it needs
  no re-enrolment because the username does not change.

## Alternatives rejected

- **Proxy password checks back to lldap** (`user.Ldap` → `CheckLdapUserPassword`). Zero resets, but lldap
  must live until every person has set a Casdoor password anyway, and leaving the proxy is a two-step
  API dance with the user holding no usable password between them. Paid once for two people, the reset
  is cheaper than the dependency.
- **Keep lldap, put an admin UI in front of it.** Fixes the operator task without touching a single
  consumer — and adds a component instead of replacing one, with no signup flow to point at.
- **Import lldap's password hashes into Casdoor.** Not a trade-off, an error: an OPAQUE registration record
  is not a bcrypt/argon2 digest, and the result is a directory where every login fails.
- **Move Jellyfin to an OIDC plugin and drop LDAP entirely.** This would remove the bind/MFA
  conflict and the org-admin bind account in one move, and it is the better end state — but it
  re-does Jellyfin's user mapping and its own login surface, so it is a candidate for a later ADR
  rather than a bundle with a directory swap.
- **Retire lldap the day the cutover lands.** The two-week soak is the rollback: the old bind
  passwords stay in SOPS and reverting is one `git revert` until then.

## Consequences, including the ones that hurt

- **No password change from Authelia or Jellyfin.** Authelia's `password_change` is disabled and its
  `password_reset` points at Casdoor; the plugin's `AllowPassChange` becomes false. Casdoor's web UI is
  the only place a password changes, which is a UX regression that the signup benefit has to outweigh.
- **Two org-admin bind accounts** (`authelia`, `jellyfin-lldap-admin`), long random passwords, SOPS-managed,
  reachable only inside the cluster. Accepted knowingly: Casdoor's LDAP model has no read-only DN.
- **Authelia's RootDSE discovery must be allowed to fail** (`permit_feature_detection_failure: true`)
  and LDAP pooling must stay off — Casdoor answers neither health check, and the default failure
  mode of the first is a refused start.
- **Every LDAP filter has to stay inside Casdoor's attribute set.** An unknown attribute does not
  error: `buildSafeFilter` turns the whole filter into `1 != 1`, so the symptom of a wrong filter is
  "connected, zero users". `(objectClass=person)` is exactly that trap; `posixAccount` is not.
- **A Casdoor upgrade can change LDAP behaviour** — this is community-maintained code (the
  `memberOf` support is recent). Upgrading the tag means re-running the acceptance probes before
  anyone else meets the change.
- **The directory now lives in a database, not in git.** Unlike `configuration.yml`, org/users/groups
  are rows in postgres; `init_data.json` is the declarative path and is not used yet. That is a
  known, recorded gap in this repo's "git is the truth" posture, not an oversight.

## Verification (the part that is not optional)

Three `ldapsearch` probes from a pod, before either consumer is cut over: a user entry by
`cn=zhao` (must return `cn`/`uid`/`mail`/`memberOf`), the `friends` group by
`(&(objectClass=posixGroup)(cn=friends))` (must list `memberUid` = names), and the plugin's own
admission filter `(&(memberof=cn=friends,ou=people,dc=homelab,dc=com)(|(uid=zhao)(mail=zhao)))`
(exactly the members). A non-member must return zero rows for the second one. Any zero result is an
attribute Casdoor does not know — not a credentials problem.

## Amendment (2026-12-14) — lldap is retired, ten days into the soak

#640's gate said "not before 2026-12-24, and only if Authelia + Jellyfin + the OIDC clients have
been quiet in between". The soak was cut to ten days **deliberately, not by oversight**: lldap
served zero requests for the last 24 h before it went (its logs are the hourly `cleanup_db` and
nothing else — measured at 2026-12-14 02:45Z), both consumers had been answering from Casdoor since
2026-12-10, and no declaration in this repo points at lldap any more. The risk the soak bought was "the old bind still works"; the
cost of keeping it was a second directory whose password records no one was updating.

What went, in one commit: `apps/lldap/` (HelmRelease, ConfigMap, HTTPRoute, PVC, SOPS secret), its
App Registry row, its `access_control` bypass entry, `pg-lldap.yaml`, `role-password-lldap.sops.yaml`,
their two `kustomization.yaml` lines and the `lldap` row in `cluster-pg.yaml`'s `spec.managed.roles`.

**The rollback this ADR promised is gone with it.** Until today reverting was one `git revert` of
the cutover commit (Authelia's address, bind DN and bind ciphertext moved together, and Jellyfin
was a file copy). Now it is "restore the `lldap-directory` volume from its `snap30d` snapshot, then
revert the cutover" — a dated act, which is why the deletion was a ticket and not cleanup.

Three things this amendment records because the commit could not do them:

- **The PVC and PV are deleted by hand**, after the claim is provably snapshotted. The
  `snap30d` class already takes one snapshot a day with 30-day retention (task `id=17`, latest
  `…@auto-2026-12-14_03-20`); the PV's reclaim policy is `Retain`, so deleting the claim leaves a
  `Released` PV whose dataset survives until someone deletes the PV too.
- **Casdoor's `lldap.example.com` Site is deleted by hand.** The Site and the `gate` application's
  `https://lldap.example.com/caswaf-handler` redirect URI were dropped from
  `apps/casdoor/init-data-configmap.yaml` in the same commit, but `initDataMerge` **never deletes**
  (ADR-0077): the redirect URI is rewritten because the file names it, the Site is not because the
  entry is gone. Nothing compared `sites[]` with the App Registry — that claim in that file's
  header was wrong and was corrected — so this pairing was human-enforced on the day.
  **Amended 2026-12-14: it is lint-enforced now** — `scripts/gatemodel.py`'s `GateModel` reads
  `sites[]`/`permissions[]`, so check 4b reports a registered name with no Site and a Site no
  route serves. What lint still cannot do is delete: `initDataMerge` only writes what the file
  names, so the Site above is still a hand-deletion.
- **The two `CASDOOR_TEMP_PASSWORD_*` keys stay** in `apps/casdoor/casdoor-secret.sops.yaml` until
  both humans have changed their Casdoor password (`select last_change_password_time from "user"
  where owner='people'` non-empty). At retirement it is still empty for `zhao`, so the temp password
  is still the live record and deleting the keys would delete the only copy of the working password.
  That half of #640 is its own change.

The two hard constraints this ADR rests on are unchanged by the retirement and are now the whole
directory's contract: LDAP here is **Bind + Search only**, MFA-enabled users **cannot bind**, and
every bind identity must be an **organization admin**.
