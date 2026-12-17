"""Create a PAM account for every Rauthy user without one (ADR-0084).

The program ships as `apps/rauthy-pam-sync/sync.py` and is mounted from the ConfigMap
at `/app/sync.py`; the ConfigMap's `data.sync.py` block is generated from this file
by `scripts/embeddedpy.py --write`.

Rauthy's LDAPS directory only lists users that have a PAM account: `directory::load`
resolves each user's `uid` through `pam_users` (`book/src/work/ldap.md`, "the PAM
username is the `uid`"), so a user who registered without one is INVISIBLE to
Jellyfin's LDAP plugin while the service bind, the OIDC clients and the web login all
keep working. Rauthy has no auto-provision for it (`PamUser::insert` is only the admin
endpoint's), so this job closes the gap.

The source is `GET /pam/emails_unlinked` — a LEFT JOIN over `pam_users` — so the job
is idempotent by construction: a user it creates drops out on the next run, and an
empty list is the normal state. The username is the user's `preferred_username`
(Rauthy's `user_values`, the same field Jellyfin's `LdapUid` mapping names), falling
back to the email's local part, sanitised to the PAM regex `^[a-z][a-z0-9_-]{1,61}$`.

A collision (two emails with one local part) is left to the API to refuse, which makes
the Job failed rather than choosing a name nobody asked for — one un-provisionable
user must not silently become `alice-2` in Jellyfin's login box.
"""

import json
import os
import re
import urllib.error
import urllib.request

BASE = os.environ["RAUTHY_URL"].rstrip("/")
TOKEN = os.environ["RAUTHY_API_KEY"]
PAM_NAME = re.compile(r"^[a-z][a-z0-9_-]{1,61}$")


def api(method: str, path: str, body: dict | None = None) -> object:
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(
        BASE + path,
        method=method,
        data=data,
        headers={
            "Authorization": f"API-Key {TOKEN}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        raw = resp.read()
    return json.loads(raw) if raw else None


def pam_name(user: dict) -> str:
    values = user.get("user_values") or {}
    raw = values.get("preferred_username") or user.get("email", "").split("@")[0]
    name = re.sub(r"[^a-z0-9_-]", "-", str(raw).lower()).strip("-")
    if not name or not name[0].isalpha():
        name = f"u-{name}".rstrip("-")
    return name[:62].rstrip("-")


def main() -> int:
    emails = api("GET", "/pam/emails_unlinked")["emails"]
    if not emails:
        print("pam-sync: every user has a PAM account")
        return 0
    # `/users/{id}` is an ID lookup (`User::find` is `WHERE id = $1`), and the list
    # does not carry `user_values`, so the map is email -> id and the detail read
    # follows it — one GET per unlinked user, which is zero on a normal run.
    ids = {u["email"]: u["id"] for u in api("GET", "/users")}
    failed = 0
    for email in emails:
        user_id = ids.get(email)
        if user_id is None:
            print(f"pam-sync: {email} is unlinked but not in /users — skipped")
            failed += 1
            continue
        user = api("GET", f"/users/{user_id}")
        name = pam_name(user)
        if not PAM_NAME.match(name):
            print(f"pam-sync: {email} yields no legal PAM name ({name!r}) — NOT created")
            failed += 1
            continue
        try:
            api("POST", "/pam/users", {"username": name, "email": email})
        except urllib.error.HTTPError as err:
            print(f"pam-sync: {email} -> {name!r} refused ({err.code}): {err.read()[:160]!r}")
            failed += 1
            continue
        print(f"pam-sync: {email} -> {name!r}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
