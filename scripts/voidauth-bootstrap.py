"""Declare what VoidAuth must hold: the groups and OIDC clients the apps consume (ADR-0091).

VoidAuth's directory is database state (ADR-0091 D3, the trade ADR-0084 D9 made for Rauthy): the
admin UI writes rows, and nothing in git says what the rows should be. This is the answer — a
declaration of the GROUPS and OIDC CLIENTS the cluster depends on, applied idempotently through
VoidAuth's admin API, so the next directory migration is one command rather than thirty clicks.

WHAT IT DOES NOT DECLARE: the ProxyAuth Domains (the gate's table, PR3) — those name hostnames
that change with the registry, and the runbook states them; and users — a password never enters
git, so `zhao` is invited by hand (docs/agents/commands.md).

LOGIN IS A THREE-STEP OIDC INTERACTION, not an API key (VoidAuth mints none): the `auth_internal_client`
authorize request sets the interaction cookie, `/api/interaction/login` with `auth_admin`'s password
completes it, and the resume sets `x-voidauth-session` on the zone. The password arrives as
`VOIDAUTH_PASSWORD` in the environment — never an argument, never a file this script owns.

CLIENT SECRETS (decision (ii), 2026-12-18): each client keeps the secret Rauthy issued it — the
app's SOPS file is the source, and this script reads it and hands it to VoidAuth, so the issuer
swap changes no app's secret and `git revert` is a one-file change. The three UI-configured clients
(immich, moviepilot, openlist — their OIDC settings live in their own databases) read theirs from
`apps/voidauth/ui-client-secrets.sops.yaml`, the one copy beside the app's own DB row.

Usage:
  VOIDAUTH_PASSWORD=… scripts/voidauth-bootstrap.py            # dry run: report drift, exit 1
  VOIDAUTH_PASSWORD=… scripts/voidauth-bootstrap.py --apply    # create/patch what differs

Exit codes follow `audit_common`: 0 clean, 1 drift (or, under --apply, applied), 2 could not look.
The password is read from the environment; when absent the script answers 2 rather than prompting,
because a prompt is a thing a CI run cannot answer. Stdlib + this repo's `audit_common` and
`clusterdomain` only.
"""

from __future__ import annotations

import argparse
import hashlib
import http.cookiejar
import json
import os
import pathlib
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from audit_common import Outcome, emit  # noqa: E402
import clusterdomain  # noqa: E402

PROGRAM = "voidauth-bootstrap"

REPO = pathlib.Path(__file__).resolve().parent.parent

# ── the declaration ─────────────────────────────────────────────────────────────────────────

ADMIN_USER = "auth_admin"  # VoidAuth's built-in first admin (ADR-0091 D6)
ADMIN_GROUP = "auth_admins"  # VoidAuth's built-in admin group; the gate's only admission (D5)

# name → (autoAssign, why). Every group here has a consumer in the cluster; a group with none
# is a label, and labels belong in the UI, not in a declaration (ADR-0091 D5).
GROUPS: dict[str, tuple[bool, str]] = {
    "JellyfinUser": (
        True,
        "the Jellyfin LDAP plugin's search filter; autoAssign so every signup may use Jellyfin, "
        "and removing it from one user is how that user is kept out",
    ),
    "JellyfinAdmin": (False, "the Jellyfin LDAP plugin's admin filter"),
    "GrafanaSuperAdmin": (False, "Grafana role_attribute_path"),
    "GrafanaAdmin": (False, "Grafana role_attribute_path"),
    "GrafanaEditor": (False, "Grafana role_attribute_path"),
    "GrafanaViewer": (False, "Grafana role_attribute_path"),
}

# client_id → (redirect paths on the zone, secret source)
# The set is the OIDC clients the apps consume — the seven Rauthy held on 2026-12-18, read from
# its API before the swap. `jellyfin` is absent: Jellyfin binds to the LDAP service account now,
# not to a password-grant client. `edge` — the Envoy OIDC filter's client for the four gated
# names — was TRANSITIONAL: it existed so the issuer swap (#828) could land before the gate swap
# without a window where the gated names could neither log in nor be verified, and it retires
# with OPA. A client present in VoidAuth but not declared here is reported as drift and deleted
# under --apply, so running this once after the gate PR is what removes `edge`.
CLIENTS: dict[str, dict] = {
    "outline": {
        "redirects": ["auth/oidc.callback"],
        "secret": ("apps/outline/outline-secret.sops.yaml", "OIDC_CLIENT_SECRET"),
    },
    "qui": {
        "redirects": ["api/auth/oidc/callback"],
        "secret": ("apps/qui/qui-secret.sops.yaml", "QUI__OIDC_CLIENT_SECRET"),
    },
    "headlamp": {
        "redirects": ["oidc-callback"],
        "secret": ("apps/headlamp/headlamp-oidc-secret.sops.yaml", "OIDC_CLIENT_SECRET"),
    },
    "grafana": {
        "redirects": ["login/generic_oauth"],
        "secret": ("infrastructure/monitoring/grafana-oauth-secret.sops.yaml", "client-secret"),
    },
    "immich": {
        "redirects": ["auth/login", "user-settings", "api/oauth/callback"],
        "secret": ("apps/voidauth/ui-client-secrets.sops.yaml", "IMMICH_OIDC_CLIENT_SECRET"),
    },
    "moviepilot": {
        "redirects": ["api/v1/plugin/OidcAuth/callback"],
        "secret": ("apps/voidauth/ui-client-secrets.sops.yaml", "MOVIEPILOT_OIDC_CLIENT_SECRET"),
    },
    "openlist": {
        "redirects": ["api/auth/sso_callback?method=get_sso_id", "api/auth/sso_callback?method=sso_get_token"],
        "secret": ("apps/voidauth/ui-client-secrets.sops.yaml", "OPENLIST_OIDC_CLIENT_SECRET"),
    },
}

GRANT_TYPES = ["authorization_code", "refresh_token"]
RESPONSE_TYPES = ["code"]
AUTH_METHOD = "client_secret_post"  # what every one of these speaks (Rauthy's flows, measured)
SCOPES = "openid offline_access profile email groups"  # VoidAuth's client default


# ── sops ────────────────────────────────────────────────────────────────────────────────────


def sops_decrypt(path: pathlib.Path) -> dict:
    proc = subprocess.run(
        ["sops", "-d", "--output-type", "json", str(path)],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"sops -d {path.relative_to(REPO)}: {proc.stderr.strip()}")
    doc = json.loads(proc.stdout)
    data = doc.get("stringData") or doc.get("data") or {}
    return data


def declared_secret(client_id: str) -> str:
    """The client's secret from the SOPS file that declares it. Every client has one now: the
    three whose OIDC settings live in their own database read theirs from ui-client-secrets.
    """
    rel, key = CLIENTS[client_id]["secret"]
    value = sops_decrypt(REPO / rel).get(key)
    if not value:
        raise RuntimeError(f"{rel}: key {key!r} is missing or empty")
    return value


# ── the VoidAuth session ────────────────────────────────────────────────────────────────────


class VoidAuth:
    """A logged-in admin session: three steps, cookie-jar on disk, TLS to the edge's own name.

    The jar is a FILE under the system temp dir, so a dry run and the `--apply` that follows it
    log in once between them. That is not convenience: VoidAuth puts every POST/PUT/PATCH/DELETE
    behind one `sensitiveRateLimit` of `API_RATELIMIT` (60) per MINUTE (`server/util/rateLimit.ts`),
    and the login alone spends one. A jar younger than the interaction TTL is reused as-is after
    `/api/user/me` confirms it still carries an admin.
    """

    SESSION_MAX_AGE = 60 * 60  # the interaction TTL; the session cookie itself is a year

    def __init__(self, base_url: str, password: str, session_dir: pathlib.Path | None = None) -> None:
        self.base = base_url.rstrip("/")
        self.password = password
        tag = hashlib.sha256(self.base.encode()).hexdigest()[:12]
        self.jar_path = (session_dir or pathlib.Path(tempfile.gettempdir())) / f"{PROGRAM}-{tag}.cookies"
        self.ctx = ssl.create_default_context()
        self.jar = http.cookiejar.MozillaCookieJar(str(self.jar_path))
        if self.jar_path.exists():
            try:
                self.jar.load(ignore_discard=True, ignore_expires=False)
            except (OSError, http.cookiejar.LoadError):
                self.jar = http.cookiejar.MozillaCookieJar(str(self.jar_path))
        # The edge presents the zone's Let's Encrypt certificate; the name resolves through Cluster
        # DNS, which is not on the public internet's path. Verify by name, not by IP.
        #
        # NO automatic redirect following: the three login steps are each ONE hop of a redirect
        # chain (authorize → interaction, resume → cb), and the session cookie is set on the hop
        # urllib would have swallowed. `_request(follow=True)` walks a chain explicitly when that
        # is what is wanted.
        class _NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, ANN201
                return None

        self.opener = urllib.request.build_opener(
            _NoRedirect(),
            urllib.request.HTTPCookieProcessor(self.jar),
            urllib.request.HTTPSHandler(context=self.ctx),
        )

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: dict | None = None,
        follow: bool = False,
    ) -> tuple[int, dict | str, str | None]:
        url = path if path.startswith("http") else f"{self.base}{path}"
        data = None
        headers = {"accept": "application/json"}
        if body is not None:
            data = json.dumps(body).encode()
            headers["content-type"] = "application/json"
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        retry_after = None
        try:
            with self.opener.open(req, timeout=60) as resp:
                raw = resp.read()
                redirect = resp.headers.get("location")
                status = resp.status
        except urllib.error.HTTPError as e:
            raw = e.read()
            redirect = e.headers.get("location")
            status = e.code
            retry_after = e.headers.get("retry-after")
        except urllib.error.URLError as e:
            raise RuntimeError(f"{method} {path}: {e.reason}") from e
        self.jar.save(ignore_discard=True, ignore_expires=True)
        if follow and redirect and status in (301, 302, 303, 307, 308):
            return self._request("GET", redirect, follow=True)
        if status == 429:
            # The one-minute sensitive limiter. Honour its Retry-After (capped) and try once more;
            # a second 429 is a finding, not a wait.
            time.sleep(min(float(retry_after or "5"), 30))
            return self._request(method, path, body=body, follow=follow)
        try:
            parsed = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            parsed = raw.decode(errors="replace")
        return status, parsed, redirect

    def logged_in(self) -> bool:
        """True when the jar on disk still carries an admin session — no login spent."""
        if not self.jar_path.exists() or time.time() - self.jar_path.stat().st_mtime > self.SESSION_MAX_AGE:
            return False
        status, me, _ = self._request("GET", "/api/user/me")
        return status == 200 and isinstance(me, dict) and bool(me.get("isAdmin"))

    def login(self) -> None:
        if self.logged_in():
            return
        cb = urllib.parse.quote(f"{self.base}/api/cb", safe="")
        # Step 1: the authorize request oidc-provider answers with the interaction cookies.
        status, _, redirect = self._request(
            "GET",
            f"/oidc/auth?client_id=auth_internal_client&response_type=none&scope=openid&redirect_uri={cb}",
        )
        if status not in (302, 303) or not redirect:
            raise RuntimeError(f"authorize answered {status}, expected a redirect to the interaction")
        # Step 2: the login itself; VoidAuth answers {success, location} — the resume URL.
        status, body, _ = self._request(
            "POST",
            "/api/interaction/login",
            body={"input": ADMIN_USER, "password": self.password},
        )
        if status != 200 or not isinstance(body, dict) or not body.get("success"):
            raise RuntimeError(f"login as {ADMIN_USER} answered {status}: {body!r}")
        # Step 3: the resume finishes the interaction and sets x-voidauth-session on the zone.
        # It is a redirect chain (resume → /api/interaction → /api/cb), each hop one request, and
        # the cookie jar carries the session the first hop set. `/api/interaction/exists` is NOT
        # the probe — it answers 404 once the interaction is consumed, which is exactly success.
        self._request("GET", body["location"], follow=True)
        status, me, _ = self._request("GET", "/api/user/me")
        # `/me` answers the id and the flags, not the username; `isAdmin` is the thing every
        # route this script calls is gated on (adminRouter.use(checkCanLogin, checkAdmin)).
        if status != 200 or not isinstance(me, dict) or not me.get("isAdmin"):
            raise RuntimeError(f"the session is not an admin session after the resume: {status} {me!r}")

    # admin API — all under /api/admin, all JSON

    def groups(self) -> list[dict]:
        _, body, _ = self._request("GET", "/api/admin/groups")
        return body if isinstance(body, list) else []

    def upsert_group(self, name: str, *, auto_assign: bool, group_id: str | None = None) -> dict:
        body = {
            "name": name,
            "mfaRequired": False,
            "autoAssign": auto_assign,
            "users": [],
            "customClaims": [],
        }
        if group_id:
            body["id"] = group_id
        status, out, _ = self._request("POST", "/api/admin/group", body=body)
        if status != 200:
            raise RuntimeError(f"group {name}: POST answered {status}: {out!r}")
        return out

    def clients(self) -> list[dict]:
        _, body, _ = self._request("GET", "/api/admin/clients")
        return body if isinstance(body, list) else []

    def client(self, client_id: str) -> dict | None:
        status, body, _ = self._request("GET", f"/api/admin/client/{urllib.parse.quote(client_id)}")
        return body if status == 200 and isinstance(body, dict) else None

    def client_body(self, client_id: str, zone: str, secret: str) -> dict:
        return {
            "client_id": client_id,
            "client_name": client_id,
            "redirect_uris": [f"https://{client_id}.{zone}/{r}" for r in CLIENTS[client_id]["redirects"]],
            "client_secret": secret,
            "token_endpoint_auth_method": AUTH_METHOD,
            "response_types": RESPONSE_TYPES,
            "grant_types": GRANT_TYPES,
            "skip_consent": True,  # first-party clients; the consent screen is a click nobody needs
            "require_mfa": False,
            "hide_from_home": False,
            "groups": [],
        }

    def delete_client(self, client_id: str) -> None:
        status, out, _ = self._request("DELETE", f"/api/admin/client/{urllib.parse.quote(client_id)}")
        if status != 200:
            raise RuntimeError(f"client {client_id}: DELETE answered {status}: {out!r}")

    def create_client(self, body: dict) -> dict:
        status, out, _ = self._request("POST", "/api/admin/client", body=body)
        if status != 200:
            raise RuntimeError(f"client {body['client_id']}: POST answered {status}: {out!r}")
        return out

    def patch_client(self, body: dict) -> dict:
        status, out, _ = self._request("PATCH", "/api/admin/client", body=body)
        if status != 200:
            raise RuntimeError(f"client {body['client_id']}: PATCH answered {status}: {out!r}")
        return out


# ── the comparison ───────────────────────────────────────────────────────────────────────────


def group_drift(existing: list[dict]) -> list[str]:
    """Group names missing, or present with the wrong `autoAssign`."""
    by_name = {g["name"]: g for g in existing}
    out: list[str] = []
    for name, (auto_assign, _) in GROUPS.items():
        g = by_name.get(name)
        if g is None:
            out.append(f"group {name}: missing (autoAssign={auto_assign})")
        elif bool(g.get("autoAssign")) != auto_assign:
            out.append(f"group {name}: autoAssign is {g.get('autoAssign')}, declared {auto_assign}")
    for name in by_name:
        if name not in GROUPS and name != ADMIN_GROUP:
            out.append(f"group {name}: in VoidAuth but not declared (left alone — undeclared is not wrong)")
    return out


def client_drift(existing_id: str, have: dict | None, want: dict) -> list[str]:
    if have is None:
        return [f"client {existing_id}: missing"]
    out = []
    for key in ("redirect_uris", "token_endpoint_auth_method", "response_types", "grant_types", "skip_consent", "require_mfa"):
        want_v, have_v = want[key], have.get(key)
        same = sorted(have_v or []) == sorted(want_v) if isinstance(want_v, list) else have_v == want_v
        if not same:
            out.append(f"client {existing_id}: {key} is {have_v!r}, declared {want_v!r}")
    return out


# ── main ─────────────────────────────────────────────────────────────────────────────────────


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog=PROGRAM, description=__doc__.split("\n\n")[0])
    parser.add_argument("--apply", action="store_true", help="create/patch what differs; default is a dry run")
    parser.add_argument("--url", help="VoidAuth's APP_URL; default derives from the Cluster Domain")
    args = parser.parse_args(argv)

    password = os.environ.get("VOIDAUTH_PASSWORD")
    if not password:
        return emit(PROGRAM, Outcome.could_not_look("VOIDAUTH_PASSWORD is not set — the admin password arrives by environment only"))

    zone = clusterdomain.values(REPO).get("cluster_domain", "")
    base = args.url or f"https://auth.{zone}"
    if not args.url and not zone:
        return emit(PROGRAM, Outcome.could_not_look("no --url and the Cluster Domain did not decrypt"))

    try:
        va = VoidAuth(base, password)
        va.login()
    except RuntimeError as e:
        return emit(PROGRAM, Outcome.could_not_look(f"could not open an admin session: {e}"))

    findings: list[str] = []
    try:
        # groups
        have_groups = va.groups()
        g_drift = group_drift(have_groups)
        findings.extend(g_drift)
        if args.apply:
            by_name = {g["name"]: g for g in have_groups}
            for name, (auto_assign, _) in GROUPS.items():
                g = by_name.get(name)
                if g is None or bool(g.get("autoAssign")) != auto_assign:
                    va.upsert_group(name, auto_assign=auto_assign, group_id=g["id"] if g else None)
        # clients
        for client_id in CLIENTS:
            secret = declared_secret(client_id)
            want = va.client_body(client_id, zone, secret)
            have = va.client(client_id)
            drift = client_drift(client_id, have, want)
            findings.extend(drift)
            if args.apply and drift:
                if have is None:
                    va.create_client(want)
                else:
                    # VoidAuth REQUIRES client_secret on every PATCH of a non-public client (it
                    # does not leave the stored one alone — measured 2026-12-18, 400 otherwise);
                    # `want` carries the declared secret, which is the same value it stored.
                    va.patch_client(want)
        # a client in VoidAuth that the declaration does not name is retired state, not a stray:
        # `edge` after the gate PR. Reported as drift; deleted under --apply.
        declared = set(CLIENTS)
        for c in va.clients():
            cid = c.get("client_id")
            if cid and cid not in declared:
                findings.append(f"client {cid}: in VoidAuth but not declared (retired) — deleted under --apply")
                if args.apply:
                    va.delete_client(cid)
    except RuntimeError as e:
        return emit(PROGRAM, Outcome.could_not_look(str(e)))

    if not findings:
        return emit(PROGRAM, Outcome.clean(f"OK — {len(GROUPS)} groups and {len(CLIENTS)} clients as declared"))

    summary = f"applied {len(findings)} change(s)" if args.apply else f"{len(findings)} drift(s) — run with --apply"
    return emit(PROGRAM, Outcome.found(summary=summary, details=[f"  {f}" for f in findings]))


if __name__ == "__main__":
    sys.exit(main())
