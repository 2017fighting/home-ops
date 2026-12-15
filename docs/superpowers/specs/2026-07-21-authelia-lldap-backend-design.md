# Authelia ← lldap LDAP backend

**Date:** 2026-07-21 **Status:** Approved (design) — pending implementation plan **Scope:** `apps/authelia/` (configmap, helmrelease, SOPS secret) + manual provisioning in lldap

## Goal

Switch Authelia's `authentication_backend` from the current file database (`/config/users_database.yml`, single user `zhao`) to an LDAP backend pointing at lldap (`lldap.lldap.svc:3890`). lldap becomes the single source of truth for users and passwords. This is the end state the lldap HelmRelease already anticipated ("it may become authelia's LDAP backend").

## Non-goals

- Enabling TLS on the lldap LDAP listener (port 3890 stays plaintext in-cluster).
- Removing the file backend (kept dormant for rollback; cleanup is a later change).
- Deciding the lldap group model (handled separately by the operator; the design is group-agnostic).
- Migrating the existing argon2id password hash — lldap manages its own hashing, so `zhao` gets a freshly-set password in lldap.

## Decisions (from brainstorming)

| Decision        | Choice                                                                   |
| --------------- | ------------------------------------------------------------------------ |
| Transition mode | **Cutover**, file DB kept dormant for rollback                           |
| Bind account    | **Dedicated `uid=authelia,ou=people,dc=homelab,dc=com`** (not `cn=admin`) |
| Groups          | **Decided separately** — design must not assume a specific group set     |
| Transport       | **Plaintext `ldap://` in-cluster** (lldap 3890 is ClusterIP-only)        |

## Why this is low-risk despite being auth-critical

Two facts make the cutover safe:

1. **2FA devices are keyed by username, not by backend.** Authelia stores TOTP and WebAuthn credentials in its Postgres **storage** DB, keyed by username. As long as the lldap user is `uid=zhao`, every existing 2FA device keeps working after the flip — no re-registration, no OIDC token invalidation beyond a normal re-login.
2. **Rollback is a one-line config revert.** Because the file DB Secret, its mount, and its `kustomization.yaml` entry all stay in place, reverting `configmap.yaml`'s `authentication_backend` block back to `file` immediately restores file auth on the next Flux reconcile.

## Change set (in git)

### 1. `apps/authelia/configmap.yaml`

Replace the `authentication_backend.file` block:

```yaml
# before
authentication_backend:
  file:
    path: /config/users_database.yml
    password:
      algorithm: "argon2"
      argon2:
        variant: "argon2id"
```

with:

```yaml
# after
authentication_backend:
  ldap:
    implementation: "lldap"
    address: "ldap://lldap.lldap.svc:3890"
    base_dn: "dc=homelab,dc=com"
    user: "uid=authelia,ou=people,dc=homelab,dc=com"
    # password supplied via AUTHELIA_AUTHENTICATION_BACKEND_LDAP_PASSWORD
    # (Secret/authelia-secret) — deliberately ABSENT here, matching the
    # storage.postgres.password convention. Env wins over file values.
```

`implementation: 'lldap'` is Authelia's native profile for lldap's schema. It sets sensible defaults for `users_filter`, `groups_filter`, and all attribute mappings (`username` → `uid`, `mail` → `mail`, `display_name` → `cn`, `member_of` → group lookup via `memberOf`) — so no hand-written LDAP filters are needed.

Update the ConfigMap header comment to reflect the new credential layout (the bind password now lives in `authelia-secret`; `users_database.yml` stays mounted but unused).

### 2. `apps/authelia/helmrelease.yaml`

Add one env var alongside the existing `secretKeyRef` block:

```yaml
AUTHELIA_AUTHENTICATION_BACKEND_LDAP_PASSWORD:
  secretKeyRef:
    name: authelia-secret
    key: AUTHELIA_AUTHENTICATION_BACKEND_LDAP_PASSWORD
```

This maps `authentication_backend.ldap.password` (the env-path convention used by every other Authelia secret in this file).

### 3. `apps/authelia/authelia-secret.sops.yaml`

Add one new SOPS-encrypted key: `AUTHELIA_AUTHENTICATION_BACKEND_LDAP_PASSWORD`, holding the bind user's password. Re-encrypt the file with `sops` so all leaf values stay encrypted (per repo convention). The pre-commit prettier hook will format it on commit.

### What stays unchanged

- `authelia-users-database.sops.yaml` — dormant, mounted, unused by the ldap backend.
- The `users-database` persistence mount in `helmrelease.yaml`.
- `kustomization.yaml` resource list.
- All `access_control` rules (`subject: 'user:zhao'` is username-based, backend-independent).
- All OIDC client definitions, storage, session, notifier config.

## lldap-side provisioning (manual, outside git)

Performed by the operator in the lldap web UI **before** flipping Authelia:

1. **Create `uid=authelia,ou=people,dc=homelab,dc=com`** — the bind service account. Generate a strong password for it; **this password is what goes into the SOPS key** in change #3 above. (lldap has no read-only ACL tier, but a dedicated account is still least-privilege in spirit and matches Authelia's guide.)
2. **Create `uid=zhao,ou=people,dc=homelab,dc=com`** — operator login, email `hello@example.com`, display name "Ryan Valor", operator-chosen password.
3. **Add `uid=zhao` to groups** the OIDC clients expect — `admins` at minimum. Remaining groups (dev, consoleAdmin, GrafanaAdmin, …) are the operator's separate decision; the design does not assume a specific set. Whatever groups `zhao` is a member of in lldap will flow through Authelia's `memberOf` mapping into the OIDC `groups` claim, so Grafana (`GrafanaAdmin` → server admin) and Headlamp (RBAC) keep working once the equivalent lldap groups exist.

## Order of operations (provision before flip)

1. Create `uid=authelia` + `uid=zhao` in lldap UI; add `zhao` to `admins`.
2. Generate the bind password → write to `authelia-secret.sops.yaml` (SOPS) → commit/push → Flux reconciles the Secret.
3. **Verify the bind before flipping Authelia.** From an authelia pod (or a throwaway `ldap-utils` pod):
   ```
   ldapsearch -x -H ldap://lldap.lldap.svc:3890 \
     -D uid=authelia,ou=people,dc=homelab,dc=com -W \
     -b dc=homelab,dc=com '(uid=zhao)'
   ```
   Must return the `zhao` entry. If this fails, do **not** proceed — fix the bind user/password or base DN first.
4. Edit `configmap.yaml` (file → ldap) + `helmrelease.yaml` (env var). Commit, push → Flux reconciles.
5. **End-to-end test:**
   - Log into `https://authelia.example.com` as `zhao` — the existing 2FA prompt must appear and accept the registered TOTP/WebAuthn device.
   - Log into one OIDC client (Grafana) — SSO redirect + 2FA must succeed.
   - Hit one forward-auth app (Traefik dashboard at `traefik.example.com`).

## Rollback

Roll back with `git revert 6325c39` (the cutover commit) and push — that commit contains both the ConfigMap's `authentication_backend.ldap` block and the HelmRelease env var, so the revert removes both at once and file auth resumes on the next Flux reconcile. The dormant file DB Secret, its mount, and its kustomization entry are untouched by the cutover and need no action.

Do **not** revert only the ConfigMap's auth-backend block: the `AUTHELIA_AUTHENTICATION_BACKEND_LDAP_PASSWORD` env var would still materialize `authentication_backend.ldap` alongside the restored `file:` backend, and Authelia 4.39 exits fatally at startup ("only one of the 'file' or 'ldap' backend is configured") — verified empirically with the pinned image. Deleting the SOPS key instead is also wrong (an empty env var → CreateContainerConfigError). After a `git revert 6325c39`, the SOPS key from ab1685d remains but has no consumer and is inert.

## Risk

| Risk | Likelihood | Impact | Mitigation |
| --- | --- | --- | --- |
| Bind user/password mismatch or `uid=zhao` absent in lldap | Medium | **All logins fail** (OIDC + forward-auth) | Step 3 `ldapsearch` gate before flipping; trivial rollback |
| Wrong attribute/filter mapping | Low | Login fails | `implementation: lldap` uses upstream-tested defaults — no hand-written filters |
| lldap unavailable | Low | Login fails | lldap is already deployed, healthy, and a cluster dependency; same failure mode as any auth-backend outage |
| 2FA devices lost | Very low | Re-registration required | Cannot happen — devices are keyed by username `zhao`, which is preserved |

## Verification of done

- `ldapsearch` as `uid=authelia` returns `uid=zhao`.
- Authelia pod logs show a successful LDAP bind on login (no `ldap:` errors).
- `zhao` can log into authelia.example.com with 2FA.
- At least one OIDC client (Grafana) and one forward-auth app (Traefik) work end-to-end.
- Rollback path confirmed: reverting `configmap.yaml` restores file auth.

> **Errata (2026-08-16):** The original "Why this is low-risk" pillar 2 claimed rollback was a one-line config revert. This was wrong for Authelia 4.39 (env-materialized ldap backend alongside a file backend fails startup fatally). The §Rollback section above has been corrected; the low-risk claim still holds — the revert is one `git revert` command, just not one config line.
