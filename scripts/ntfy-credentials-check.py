#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Check ntfy's declarative credentials against ntfy's OWN startup rules (ADR-0043).

WHY THIS IS NOT IN scripts/lint.py: lint is the offline gate — a check there opens no file,
runs no command and never decrypts, which is what lets it run in CI with no age key. The
credentials in `apps/ntfy/ntfy-secret.sops.yaml` are only readable after `sops -d`, so this
lives here and runs where the key is: the lefthook pre-push hook, on the machine that has
it. A machine without the key is told so and the check is skipped, never silently passed.

WHAT IT PREVENTS (2026-11-25): a token one character too long. `tk_` + 30 was generated
where ntfy wants `tk_` + 29; `parseTokens` rejected the whole `auth-tokens` list; the server
refused to start; ntfy was down for ~20 minutes with nothing announcing it. `validate.sh`
was green the whole time — nothing in it knows what ntfy accepts. The commit right before
(`998d52a`, "tk_ + 29 chars, not 28") had made the same mistake once already.

THE RULES ARE NTFY'S, NOT THIS FILE'S. Each one below names the upstream function it mirrors,
and every one was taken by reading that function in the ntfy source at v2.38.1 — then
verified by running ntfy's real `parseUsers` / `parseAccess` / `parseTokens` over a case set
and comparing verdicts (19 cases, 11 valid / 8 invalid, all agreeing). Where a rule was
first MIS-copied, the parity run caught it: `ValidPasswordHash` also enforces a minimum
bcrypt COST, which the first draft of this check did not have.

  users   cmd/serve.go parseUsers;  user/util.go AllowedUsername;  user/util.go ValidPasswordHash
  tokens  cmd/serve.go parseTokens;  user/util.go ValidToken
  access  cmd/serve.go parseAccess;  user/types.go ParsePermission

Usage: uv run --script scripts/ntfy-credentials-check.py
Exit:   0 ok or skipped — 1 a credential ntfy would reject — 2 cannot run
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import subprocess

from audit_common import AuditError, Outcome, emit, run_cli

PROGRAM = "ntfy-credentials-check"
REPO = pathlib.Path(__file__).resolve().parent.parent
SECRET = REPO / "apps/ntfy/ntfy-secret.sops.yaml"
CONFIGMAP = REPO / "apps/ntfy/configmap.yaml"

# ---------------------------------------------------------------- ntfy's rules
# user/util.go allowedUsernameRegex
USERNAME = re.compile(r"^[-_.+@a-zA-Z0-9]+$")
# user/util.go allowedTokenRegex — "Must be tokenLength-len(tokenPrefix)", i.e. the 32 of
# user.Manager.tokenLength INCLUDES the 3-char "tk_" prefix. This is the line that was
# misread once; it is quoted here so the next reader sees the arithmetic.
TOKEN = re.compile(r"^tk_[-_A-Za-z0-9]{29}$")
# user/util.go ValidPasswordHash: prefix ∈ {2a, 2b, 2y}, then bcrypt.Cost() must parse the
# hash (version + 2-digit cost + 22-char salt + 31-char digest = 60 chars) — AND the cost
# must be >= auth-bcrypt-cost, which this deployment does not set, so the default applies:
# user/manager.go DefaultUserPasswordBcryptCost = 10.
HASH_PREFIXES = ("$2a$", "$2b$", "$2y$")
BCRYPT = re.compile(r"^\$2[aby]\$(\d{2})\$[./A-Za-z0-9]{53}$")
MIN_BCRYPT_COST = 10
# server/server.go topicRegex; the ACL parser lets '*' through as the wildcard
# (user/util.go allowedTopicPatternRegex "Adds '*' for wildcards!").
TOPIC = re.compile(r"^[-_A-Za-z0-9]{1,64}$")
# user/types.go ParsePermission — every spelling it accepts
PERMISSIONS = {
    "read-write": "rw",
    "rw": "rw",
    "read-only": "ro",
    "read": "ro",
    "ro": "ro",
    "write-only": "wo",
    "write": "wo",
    "wo": "wo",
    "deny-all": "none",
    "none": "none",
}
ROLES = {"user", "admin"}  # user/types.go Role — anything else is refused by parseUsers


class Problem(Exception):
    """One credential ntfy would refuse to start on."""


def split_list(value: str, what: str) -> list[str]:
    # The env vars are comma-separated lists (docs/config.md "Declarative tokens via env
    # variables"). An EMPTY value means "none configured" — ntfy's StringSlice reads it as
    # an empty list, and so does this.
    if value is None or value == "":
        return []
    items = [part for part in value.split(",")]
    if any(item.strip() == "" for item in items):
        raise Problem(f"{what}: an empty entry in the comma-separated list: {value.split(',').index('') + 1}")
    return items


def check_users(raw: str) -> dict[str, str]:
    """auth-users: `username:bcrypt-hash:role` lines → {username: role}."""
    users: dict[str, str] = {}
    for n, line in enumerate(split_list(raw, "NTFY_AUTH_USERS"), 1):
        parts = line.split(":")
        if len(parts) != 3:
            raise Problem(f"NTFY_AUTH_USERS[{n}]: expected user:hash:role, got {len(parts)} colon-separated parts")
        name, pw_hash, role = (p.strip() for p in parts)
        if not USERNAME.match(name):
            raise Problem(f"NTFY_AUTH_USERS[{n}]: username {name!r} is not allowed (user/util.go allowedUsernameRegex)")
        if name in users:
            raise Problem(f"NTFY_AUTH_USERS[{n}]: duplicate user {name!r}")
        if not pw_hash.startswith(HASH_PREFIXES):
            raise Problem(f"NTFY_AUTH_USERS[{n}] {name}: hash must be a bcrypt hash starting $2a$/$2b$/$2y$")
        m = BCRYPT.match(pw_hash)
        if not m:
            raise Problem(f"NTFY_AUTH_USERS[{n}] {name}: bcrypt hash malformed (want version + cost + 53 salt/digest chars, 60 total)")
        if int(m.group(1)) < MIN_BCRYPT_COST:
            raise Problem(
                f"NTFY_AUTH_USERS[{n}] {name}: bcrypt cost {m.group(1)} is below the minimum {MIN_BCRYPT_COST} "
                "(user/util.go ValidPasswordHash: password hash too weak)"
            )
        if role not in ROLES:
            raise Problem(f"NTFY_AUTH_USERS[{n}] {name}: role {role!r} is not one of {sorted(ROLES)}")
        users[name] = role
    return users


def check_tokens(raw: str, users: dict[str, str]) -> None:
    """auth-tokens: `username:token[:label]` lines."""
    for n, line in enumerate(split_list(raw, "NTFY_AUTH_TOKENS"), 1):
        parts = line.split(":")
        if len(parts) not in (2, 3):
            raise Problem(
                f"NTFY_AUTH_TOKENS[{n}]: expected user:token[:label] (2 or 3 parts), got {len(parts)} — "
                "a ':' in the label is not allowed"
            )
        name, token = parts[0].strip(), parts[1].strip()
        if name not in users:
            raise Problem(f"NTFY_AUTH_TOKENS[{n}]: user {name!r} is not provisioned in auth-users")
        if not TOKEN.match(token):
            raise Problem(
                f"NTFY_AUTH_TOKENS[{n}] {name}: token is {len(token)} chars, ntfy requires exactly 32 "
                "(tk_ + 29: user/util.go allowedTokenRegex; the length INCLUDES the prefix)"
            )


def check_access(raw: str, users: dict[str, str]) -> None:
    """auth-access: `username:topic-or-*:permission` lines."""
    for n, line in enumerate(split_list(raw, "NTFY_AUTH_ACCESS"), 1):
        parts = line.split(":")
        if len(parts) != 3:
            raise Problem(f"NTFY_AUTH_ACCESS[{n}]: expected user:topic:permission, got {len(parts)} parts")
        name, topic, perm = (p.strip() for p in parts)
        if name not in users:
            raise Problem(f"NTFY_AUTH_ACCESS[{n}]: user {name!r} is not provisioned in auth-users")
        if topic != "*" and not TOPIC.match(topic):
            raise Problem(f"NTFY_AUTH_ACCESS[{n}] {name}: topic pattern {topic!r} is not a valid topic")
        if perm not in PERMISSIONS:
            raise Problem(f"NTFY_AUTH_ACCESS[{n}] {name}: permission {perm!r} is not one of {sorted(PERMISSIONS)}")


def access_from_configmap() -> str:
    # NTFY_AUTH_ACCESS lives in the ConfigMap, not the Secret (it is a permission table,
    # not a credential — apps/ntfy/configmap.yaml). No decryption needed, plain YAML text
    # — read from HEAD for the same reason the Secret is (see decrypt()).
    rel = CONFIGMAP.relative_to(REPO).as_posix()
    blob = subprocess.run(["git", "show", f"HEAD:{rel}"], capture_output=True, cwd=REPO)
    if blob.returncode != 0:
        raise AuditError(f"{rel} is not committed on HEAD")
    text = blob.stdout.decode()
    m = re.search(r"^ {2}NTFY_AUTH_ACCESS:\s*(.+?)\s*$", text, flags=re.M)
    if not m:
        raise AuditError(f"{rel}: NTFY_AUTH_ACCESS not found")
    value = m.group(1).split(" #", 1)[0].strip()
    if value.startswith('"') and value.endswith('"'):
        return value[1:-1]
    return value


def decrypt() -> dict[str, str]:
    """stringData of the Secret as COMMITTED, decrypted. Raises Problem if it cannot.

    Read from `HEAD:` rather than the working tree, on purpose: this runs in pre-push, and
    what is being pushed is the commit — a working-tree file that differs from it (edited
    after committing) is not what Flux will apply. The blob goes to sops over stdin, so
    there is no plaintext on disk at any point; `--input-type` is given because sops
    names the creation rule by PATH, and a pipe has none.
    """
    if not SECRET.exists():
        raise AuditError(f"{SECRET.relative_to(REPO)} not found")
    blob = subprocess.run(
        ["git", "show", f"HEAD:{SECRET.relative_to(REPO).as_posix()}"],
        capture_output=True,
        cwd=REPO,
    )
    if blob.returncode != 0:
        raise AuditError(f"{SECRET.relative_to(REPO)} is not committed on HEAD (new file? commit it first)")
    try:
        proc = subprocess.run(
            ["sops", "-d", "--input-type", "yaml", "--output-type", "json", "/dev/stdin"],
            input=blob.stdout,
            capture_output=True,
        )
    except FileNotFoundError:
        raise AuditError("sops is not installed (mise install provides it)") from None
    if proc.returncode != 0:
        # The one expected cause on a machine without the age key. Report the reason
        # verbatim but never any decrypted content (there is none on this path).
        raise AuditError(
            f"sops could not decrypt {SECRET.relative_to(REPO)} (HEAD): "
            f"{proc.stderr.decode(errors='replace').strip()[:200]}"
        )
    try:
        return json.loads(proc.stdout)["stringData"]
    except (json.JSONDecodeError, KeyError, TypeError) as err:
        raise AuditError(
            f"decrypted {SECRET.relative_to(REPO)} is not a Secret with stringData: {err}"
        ) from None


# What to do about a finding, as ONE item: a paragraph a reader acts on, not fields to lay out.
REMEDY = (
    "  (this is exactly what took ntfy down on 2026-11-25: parseTokens rejects the WHOLE list,\n"
    "   the server exits, and a fail-only channel goes silent — fix the value, do not merge)"
)


def problems(secret: dict, access_text: str) -> tuple[dict[str, str], list[str]]:
    """`(users, problems)` — every credential ntfy's own startup rules would reject.

    ONE entry over the two texts (the Secret's stringData and the ConfigMap's permission table),
    because the three rule functions were never separately usable: `check_tokens` and
    `check_access` both need the users table `check_users` returns, so the ordering contract lived
    in `main()` where no test could reach it. The transport is still the caller's: `main` decides
    what to read and how to decrypt, so this answers over literals.

    A broken users table IS the whole answer: the other two are checked against it, so findings
    about tokens or topics read against a table that does not parse would be findings about the
    wrong thing.
    """
    try:
        users = check_users(secret.get("NTFY_AUTH_USERS", ""))
    except Problem as err:
        return {}, [str(err)]
    found: list[str] = []
    for check in (
        lambda: check_tokens(secret.get("NTFY_AUTH_TOKENS", ""), users),
        lambda: check_access(access_text, users),
    ):
        try:
            check()
        except Problem as err:
            found.append(str(err))
    return users, found


def age_key_present() -> bool:
    """Whether this machine holds the age key. CI and a fresh clone do not."""
    return bool(os.environ.get("SOPS_AGE_KEY_FILE")) or (pathlib.Path.home() / ".config/sops/age/keys.txt").exists()


def main() -> int:
    if not SECRET.exists():
        return emit(PROGRAM, Outcome.skip("apps/ntfy is not in this checkout"))
    # The age key is chezmoi-managed. Its absence is the normal state of CI and of a fresh
    # clone, and the lint still fully covers everything that is NOT the ciphertext — so this is
    # a skip with a reason, not a pass and not a failure.
    if not age_key_present():
        return emit(
            PROGRAM, Outcome.skip("no age key on this machine — CI has none; see CLAUDE.md Secrets")
        )

    users, found = problems(decrypt(), access_from_configmap())
    if not found:
        return emit(PROGRAM, Outcome.clean(f"OK ({len(users)} users match ntfy's startup rules)"))

    return emit(
        PROGRAM,
        Outcome.found(
            summary="FAIL — ntfy would refuse to start on this:",
            details=tuple(f"  {problem}" for problem in found),
            epilogue=REMEDY,
        ),
    )


if __name__ == "__main__":
    raise SystemExit(run_cli(PROGRAM, main))
