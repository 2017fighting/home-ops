# Authelia ← lldap LDAP backend — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Switch Authelia's `authentication_backend` from the file DB to an LDAP backend pointing at lldap, making lldap the single source of truth for users and passwords.

**Architecture:** Authelia (v4.39.20) already runs with a file user DB. lldap (v0.6.3) already runs at `lldap.lldap.svc:3890`. We (1) provision a dedicated bind user `uid=authelia` and the operator user `uid=zhao` in lldap, (2) ship the bind password to Authelia via a new SOPS key, (3) flip Authelia's `authentication_backend` block to `ldap` with `implementation: lldap` (which supplies all filters/attribute mappings) and add the matching env var, then (4) verify end-to-end. The file DB stays mounted but dormant so rollback is a one-line config revert. 2FA devices survive because Authelia keys them by username (`zhao`) in Postgres storage, not by backend.

**Tech Stack:** Flux CD (Kustomizations `authelia`, `lldap`), Kustomize, SOPS/age, Authelia 4.39.20, lldap 0.6.3 (bjw-s app-template), CNPG Postgres, Talos/Cilium cluster, prettier formatter.

## Global Constraints

(Copied verbatim from the approved spec; every task inherits these.)

- **Authelia image tag:** `4.39.20` (do not change).
- **lldap service:** `ldap://lldap.lldap.svc:3890` — port 3890, **plaintext**, ClusterIP-only (not routed off-node).
- **Base DN:** `dc=raenzo,dc=com`.
- **Bind user DN:** `uid=authelia,ou=people,dc=raenzo,dc=com`.
- **Operator user DN:** `uid=zhao,ou=people,dc=raenzo,dc=com` — username **must** be `zhao` to preserve existing 2FA devices.
- **Formatter:** `prettier` (NOT yamlfmt). 2-space indent. Leading `---` document marker preserved. YAML key order per `.agents/instructions/sorting.instructions.md`.
- **Secrets:** SOPS/age-encrypted; **all leaf values encrypted**; never commit plaintext. Flux decrypts in-cluster via the `sops-age` key (Kustomizations `authelia` and `lldap` both have `decryption.provider: sops`).
- **Flux Kustomization names:** `authelia` (path `./apps/authelia`), `lldap` (path `./apps/lldap`). Both `wait: true`, `prune: true`.
- **Push method:** this dev machine's global git `insteadOf` forces SSH, which is DPI-blocked. Push over HTTPS+token with `GIT_CONFIG_GLOBAL=/dev/null` prepended (see memory `github-push-from-dev-machine`).
- **No build/test step** — this is IaC. The "test cycle" for each task is: validate (`prettier --check`, `kustomize build … | kubectl apply --dry-run=client -f -`, `flux build kustomization …`) **before** applying, then live verification after.

## File map

| File | Change | Responsibility |
| --- | --- | --- |
| `apps/authelia/authelia-secret.sops.yaml` | Modify — add 1 key | Carries the LDAP bind password (encrypted) into the cluster |
| `apps/authelia/helmrelease.yaml` | Modify — add 1 env var | Maps the secret key onto `AUTHELIA_AUTHENTICATION_BACKEND_LDAP_PASSWORD` |
| `apps/authelia/configmap.yaml` | Modify — swap auth-backend block + header comment | The cutover: `authentication_backend.file` → `authentication_backend.ldap` |
| lldap web UI | Provision (no git) | Create `uid=authelia` + `uid=zhao`; add `zhao` to `admins` |

No new files in `apps/authelia/`. No changes to `kustomization.yaml`, `authelia-users-database.sops.yaml` (dormant), `authelia-oidc-jwks.sops.yaml`, `httproute.yaml`, `service.yaml`, or `clusters/home/main.yaml`.

---

### Task 1: Provision lldap directory entries and verify the bind

**Files:** none in git. All work happens in the lldap web UI (`https://lldap.example.com`) and via a one-shot debug pod.

**Interfaces:**

- **Consumes:** nothing.
- **Produces:** (a) bind user `uid=authelia,ou=people,dc=raenzo,dc=com` with a known password **P**; (b) operator user `uid=zhao,ou=people,dc=raenzo,dc=com`; (c) `zhao` is a member of the `admins` group. The password **P** is consumed by Task 2.

> Do this task **before** touching Authelia. If the bind does not work, the later cutover breaks all logins.

- [ ] **Step 1: Generate the bind password P and save it where you can reuse it.**

```bash
openssl rand -base64 24
```

Expected: a ~32-char base64 string. **Record it** — you will paste it into both the lldap UI (this task) and the SOPS secret (Task 2). Shell state does not persist between commands in this harness, so keep P in a note.

- [ ] **Step 2: Create the bind user in lldap.**

In the lldap UI (`https://lldap.example.com`, log in as admin):

1. **Users → Create user**
   - User ID: `authelia`
   - Email: `authelia@example.com` (or any value; this account is never emailed)
   - Display name: `Authelia bind`
   - Password: paste **P**
2. Save.

- [ ] **Step 3: Create the operator user in lldap.**

1. **Users → Create user**
   - User ID: `zhao`
   - Email: `hello@example.com`
   - Display name: `Ryan Valor`
   - Password: the operator's chosen login password (independent of P)
2. Save.

- [ ] **Step 4: Add `zhao` to the `admins` group.**

1. **Groups → admins → Add member → select `zhao` → Save.**
2. (Groups beyond `admins` — e.g. `dev`, `consoleAdmin`, `GrafanaAdmin` — are a separate operator decision per the spec. Create/assign them later as desired; the design does not assume any particular set. Whatever groups `zhao` joins will flow into Authelia's `memberOf` and the OIDC `groups` claim.)

- [ ] **Step 5: Verify the bind works, from inside the cluster, before touching Authelia.**

Run a throwaway pod with an LDAP client and search for `zhao` as the bind user:

```bash
kubectl run ldapcheck --rm -i --restart=Never --image=osixia/openldap-client:1.5.0 -- \
  ldapsearch -x -H ldap://lldap.lldap.svc:3890 \
    -D uid=authelia,ou=people,dc=raenzo,dc=com -W \
    -b dc=raenzo,dc=com '(uid=zhao)' cn mail
```

Expected: prompts for the bind password (paste **P**), then prints the `zhao` entry with `cn:` and `mail:` attributes. If you need it non-interactive, replace `-W` with `-w "$BIND_PW"`.

- [ ] **Step 6: Confirm the DN casing/schema matches.**

The output of Step 5 must show the entry's DN as exactly:

```
dn: uid=zhao,ou=people,dc=raenzo,dc=com
```

If the DN shape differs (e.g. `cn=zhao,ou=…`), **stop** — the `implementation: lldap` defaults assume `uid=` RDNs. Re-check that lldap created the user under `ou=people` with a `uid` RDN (it does by default; this is just a sanity gate).

> No git commit in this task — nothing in the repo changed.

---

### Task 2: Ship the LDAP bind password to Authelia via SOPS

**Files:**

- Modify: `apps/authelia/authelia-secret.sops.yaml` (add one key under `stringData:`)

**Interfaces:**

- **Consumes:** password **P** from Task 1.
- **Produces:** a live in-cluster Secret `authelia-secret` in namespace `authelia` containing key `AUTHELIA_AUTHENTICATION_BACKEND_LDAP_PASSWORD`. Task 3's HelmRelease env var resolves this key.

- [ ] **Step 1: Add the key to the SOPS secret (non-interactive, minimal diff).**

The target is a flat scalar under `stringData` (not a nested object), so `sops --set` is safe here (the 3.13.2 mangling bug only affects nested keys — see memory `sops-editing-workflow`).

```bash
# Replace <P> with the password generated in Task 1, Step 1.
sops --set '["stringData"]["AUTHELIA_AUTHENTICATION_BACKEND_LDAP_PASSWORD"] "<P>"' \
  apps/authelia/authelia-secret.sops.yaml
```

Expected: the file gains one new encrypted line under `stringData:`, the `sops.mac` updates, and `lastmodified` bumps. No other ciphertext lines change.

- [ ] **Step 2: Place the new key in the correct position (config-section order).**

`sops --set` appends the key at the end of `stringData`. Per the sorting convention (keys follow `configuration.yml` section order), `AUTHELIA_AUTHENTICATION_BACKEND_LDAP_PASSWORD` belongs **second**, right after `AUTHELIA_JWT_SECRET` and before `AUTHELIA_SESSION_SECRET` (it maps to `authentication_backend`, which precedes `session`). Move it with your editor so the block reads, in order:

```
  AUTHELIA_JWT_SECRET: ENC[…]
  AUTHELIA_AUTHENTICATION_BACKEND_LDAP_PASSWORD: ENC[…]
  AUTHELIA_SESSION_SECRET: ENC[…]
```

Do **not** alter the `ENC[…]` values — only reorder whole lines.

- [ ] **Step 3: Format with prettier (sops emits 4-space; prettier wants 2).**

```bash
prettier --write apps/authelia/authelia-secret.sops.yaml
```

Expected: no diff if already 2-space, or a one-time indent normalization. This is the documented SOPS/prettier interaction (memory `sops-prettier-indent-drift`).

- [ ] **Step 4: Decrypt-and-inspect to confirm the key is present and correctly placed.**

```bash
sops -d apps/authelia/authelia-secret.sops.yaml | grep -n AUTHELIA_AUTHENTICATION_BACKEND_LDAP_PASSWORD
```

Expected: one line showing the key (plaintext value redacted by your eye, but present). Confirm it sits between `AUTHELIA_JWT_SECRET` and `AUTHELIA_SESSION_SECRET`.

- [ ] **Step 5: Validate the manifest renders.**

```bash
kustomize build apps/authelia | kubectl apply --dry-run=client -f - >/dev/null && echo OK
```

Expected: `OK` (no validation errors; the Secret object is well-formed).

- [ ] **Step 6: Commit and push (HTTPS+token to dodge the SSH DPI block).**

```bash
git add apps/authelia/authelia-secret.sops.yaml
git commit -m "$(cat <<'EOF'
feat(authelia): add LDAP bind password for lldap backend

via [HAPI](https://hapi.run)

Co-Authored-By: HAPI <noreply@hapi.run>
EOF
)"
GIT_CONFIG_GLOBAL=/dev/null git push
```

- [ ] **Step 7: Reconcile the Secret into the cluster and confirm it landed.**

```bash
flux reconcile kustomization authelia --with-source
kubectl -n authelia get secret authelia-secret -o jsonpath='{.data.AUTHELIA_AUTHENTICATION_BACKEND_LDAP_PASSWORD}' | base64 -d >/dev/null && echo "key present"
```

Expected: Flux reports the kustomization reconciled; the second command prints `key present` (the key exists in the live Secret). Authelia has **not** been flipped yet, so this key is inert — no behavioral change.

---

### Task 3: Cutover Authelia to the LDAP backend

**Files:**

- Modify: `apps/authelia/configmap.yaml` (swap the `authentication_backend` block at lines 39–45; update the header comment at lines 2–12)
- Modify: `apps/authelia/helmrelease.yaml` (add one env var in the `env:` block, ~line 78)

**Interfaces:**

- **Consumes:** the live Secret key from Task 2; users `uid=authelia` and `uid=zhao` from Task 1.
- **Produces:** Authelia running with `authentication_backend.ldap` → lldap. All logins now authenticate against lldap.

> This is the one commit that changes behavior. Stakater Reloader (`reloader.stakater.com/auto: "true"` on the authelia controller) will restart the pod when the ConfigMap/Secret change, so the new backend takes effect on reconcile. Flux `wait: true` will report NotReady if Authelia fails to start — that is your fast-fail signal.

- [ ] **Step 1: In `apps/authelia/configmap.yaml`, replace the `authentication_backend` block.**

Exact replacement (note the 4-space indent, because this lives inside the `configuration.yml: |` block):

Before:

```yaml
authentication_backend:
  file:
    path: /config/users_database.yml
    password:
      algorithm: "argon2"
      argon2:
        variant: "argon2id"
```

After:

```yaml
authentication_backend:
  ldap:
    implementation: "lldap"
    address: "ldap://lldap.lldap.svc:3890"
    base_dn: "dc=raenzo,dc=com"
    user: "uid=authelia,ou=people,dc=raenzo,dc=com"
    # password supplied via AUTHELIA_AUTHENTICATION_BACKEND_LDAP_PASSWORD
    # (Secret/authelia-secret) — deliberately ABSENT here, matching the
    # storage.postgres.password convention. Env wins over file values.
```

`implementation: 'lldap'` supplies the `users_filter`, `groups_filter`, and all attribute mappings (`uid`, `mail`, `cn`, `memberOf`, group name `cn`) — no hand-written filters.

- [ ] **Step 2: Update the header comment in `apps/authelia/configmap.yaml` to document the new credential layout and the dormant file DB.**

Replace the existing comment block (lines 2–12) with:

```yaml
# Authelia configuration. All credential material lives in SOPS Secrets, NOT
# this ConfigMap:
#   - JWT/session/storage/SMTP/PG/Redis/HMAC secrets → AUTHELIA_* env vars from
#     Secret/authelia-secret (env maps AUTHELIA_<PATH> onto config keys; env
#     wins over file values, so those keys stay ABSENT below).
#   - LDAP bind password → AUTHELIA_AUTHENTICATION_BACKEND_LDAP_PASSWORD env
#     from Secret/authelia-secret. authentication_backend.ldap binds as
#     uid=authelia,ou=people against lldap.lldap.svc (in-cluster, plaintext —
#     port 3890 is ClusterIP-only).
#   - RSA OIDC issuer key → injected by the file filter
#     (X_AUTHELIA_CONFIG_FILTERS=template) from Secret/authelia-oidc-jwks via
#     fileContent (see jwks). JWKS is a list so it can't use the _FILE env path.
#   - users_database.yml → Secret/authelia-users-database, mounted at
#     /config/users_database.yml. DORMANT since the auth backend switched to
#     ldap→lldap; kept mounted so rolling back to the file backend is a one-line
#     config revert (see docs/superpowers/specs/2026-07-21-authelia-lldap-backend-design.md).
```

- [ ] **Step 3: In `apps/authelia/helmrelease.yaml`, add the env var.**

Insert this mapping as the **last** entry in the `containers.main.env` block (immediately after the `AUTHELIA_IDENTITY_PROVIDERS_OIDC_HMAC_SECRET` secretKeyRef, before `probes:`):

```yaml
AUTHELIA_AUTHENTICATION_BACKEND_LDAP_PASSWORD:
  secretKeyRef:
    name: authelia-secret
    key: AUTHELIA_AUTHENTICATION_BACKEND_LDAP_PASSWORD
```

(Indentation: 14 spaces for the env-key name, matching the sibling `AUTHELIA_*` keys.) This maps `authentication_backend.ldap.password` via Authelia's env-path convention.

- [ ] **Step 4: Format and validate before applying.**

```bash
prettier --check apps/authelia/configmap.yaml apps/authelia/helmrelease.yaml
flux build kustomization authelia >/dev/null && echo "build OK"
kustomize build apps/authelia | kubectl apply --dry-run=client -f - >/dev/null && echo "render OK"
```

Expected: `prettier --check` passes (no output, exit 0); `build OK`; `render OK`. If prettier reports formatting drift, run `prettier --write` on the two files and re-check.

- [ ] **Step 5: Commit and push.**

```bash
git add apps/authelia/configmap.yaml apps/authelia/helmrelease.yaml
git commit -m "$(cat <<'EOF'
feat(authelia): switch authentication backend to ldap (lldap)

authentication_backend.file → authentication_backend.ldap with
implementation: lldap, binding as uid=authelia against
lldap.lldap.svc:3890. Bind password via
AUTHELIA_AUTHENTICATION_BACKEND_LDAP_PASSWORD (authelia-secret).
File users_database.yml stays mounted but dormant for rollback.
2FA devices survive (keyed by username in Postgres storage).

via [HAPI](https://hapi.run)

Co-Authored-By: HAPI <noreply@hapi.run>
EOF
)"
GIT_CONFIG_GLOBAL=/dev/null git push
```

- [ ] **Step 6: Reconcile and confirm Authelia comes up healthy on the new backend.**

```bash
flux reconcile kustomization authelia --with-source
# Wait for the pod to restart (Reloader) and become Ready
kubectl -n authelia rollout status deployment/authelia --timeout=3m
```

Expected: Flux reports Ready; the deployment reaches `Successfully rolled out`. If it does **not** roll out within 3 minutes, proceed immediately to **Rollback** below and debug before retrying.

- [ ] **Step 7: Inspect Authelia logs for LDAP bind errors.**

```bash
kubectl -n authelia logs deployment/authelia --tail=80 | grep -iE 'ldap|error|fatal' || echo "no ldap/error lines"
```

Expected: `no ldap/error lines` (or only benign startup noise). Any `unable to bind`, `invalid credentials`, or `connection refused` line means rollback now.

**Rollback (if Step 6 or 7 fails):**

```bash
# Revert ONLY the configmap auth-backend block to file, re-push.
git revert --no-edit <commit-sha-from-step-5>
GIT_CONFIG_GLOBAL=/dev/null git push
flux reconcile kustomization authelia --with-source
```

The dormant file DB + its mount are untouched, so file auth resumes on the next reconcile. The SOPS key (Task 2) and env var are inert under the file backend and can remain.

---

### Task 4: End-to-end verification and rollback runbook

**Files:** none modified. This task only verifies the running system.

**Interfaces:**

- **Consumes:** Authelia on the ldap backend (Task 3); `uid=zhao` with its 2FA device (the device is the pre-existing one — username unchanged, so it still applies).
- **Produces:** confirmed working auth for the portal, an OIDC client, and a forward-auth app; a documented, tested rollback path.

- [ ] **Step 1: Log into the Authelia portal as `zhao` and complete 2FA.**

Open `https://authelia.example.com`. Sign in with username `zhao` and the operator password set in Task 1 Step 3. Expected: the existing TOTP/WebAuthn 2FA prompt appears (same device as before the cutover) and the login succeeds. If 2FA does not appear or rejects the existing device, the username mapping is wrong — confirm the lldap user is `uid=zhao` exactly.

- [ ] **Step 2: Confirm an OIDC client SSO flow (Grafana).**

Open `https://grafana.example.com` → Sign in with Authelia OIDC. Expected: redirect to Authelia → 2FA → back to Grafana, logged in as `zhao`, and server-admin if `zhao` is in the `GrafanaAdmin` lldap group (whichever groups you assigned in Task 1 Step 4).

- [ ] **Step 3: Confirm a forward-auth flow (Traefik dashboard).**

Open `https://traefik.example.com`. Expected: Authelia forward-auth intercept → 2FA (policy `two_factor` for `user:zhao`) → Traefik dashboard loads.

- [ ] **Step 4: Sanity-check one more OIDC client of your choice** (e.g. Headlamp at `https://headlamp.example.com`, which is `one_factor`) to confirm the `groups` claim still carries whatever lldap groups `zhao` is a member of.

- [ ] **Step 5: Record the rollback runbook** (already validated as trivial; nothing to run unless a future regression occurs):

> To revert Authelia to the file DB: `git revert 6325c39` (the cutover commit — removes BOTH the configmap ldap block and the HelmRelease env var), push, `flux reconcile kustomization authelia --with-source`. File-DB Secret and mount need no action. Do NOT revert only the configmap: the leftover env var materializes the ldap backend next to file: and Authelia 4.39 fatals at startup. Do NOT delete the SOPS key (→ CreateContainerConfigError).

- [ ] **Step 6: (Optional, later) cleanup task — not part of this plan.**

Once the ldap backend has run cleanly for a while, a separate change can remove `authelia-users-database.sops.yaml`, its `kustomization.yaml` entry, and the `users-database` persistence mount. Do **not** do that here — it would remove the rollback path.

---

## Self-review notes

- **Spec coverage:** spec sections → tasks map 1:1. "Change set" (3 files) → Tasks 2–3. "lldap-side provisioning" → Task 1. "Order of operations (provision before flip)" → the task ordering (1 → 2 → 3). "Rollback" → Task 3 Rollback + Task 4 Step 5. "Verification of done" → Task 4 + Task 3 Steps 6–7. "Why low-risk / 2FA continuity" → called out in Architecture and Task 4 Step 1.
- **No placeholders:** every code/command step contains concrete content; `<P>` is the one operator-supplied secret, called out explicitly as "the password generated in Task 1."
- **Key/name consistency:** the SOPS key `AUTHELIA_AUTHENTICATION_BACKEND_LDAP_PASSWORD`, the env var of the same name, the `secretKeyRef.key`, and the config comment all use the identical string; the bind DN `uid=authelia,ou=people,dc=raenzo,dc=com` is identical in Task 1, Task 3 Step 1, and the verify command. The Flux Kustomization name `authelia` matches `clusters/home/main.yaml:412`.
