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

Usage: uv run scripts/ntfy-credentials-check.py [--repo PATH]
Exit:   0 ok or skipped — 1 a credential ntfy would reject — 2 cannot run
"""

import argparse
import json
import os
import pathlib
import re
import subprocess
from dataclasses import dataclass

import reporead
from audit_common import AuditError, Outcome, emit, require_yaml, run_cli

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


@dataclass(frozen=True)
class Assessment:
    """Pure judgement of ntfy's declarative credentials and access table."""

    users: dict[str, str]
    problems: tuple[str, ...]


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


def read_access_from_yaml(text: str, *, source: str = "apps/ntfy/configmap.yaml") -> str:
    """Extract `data.NTFY_AUTH_ACCESS` from ConfigMap YAML using PyYAML."""
    yaml = require_yaml(PROGRAM)
    # Lazy, like `_require_yaml` above: `yamlio` imports PyYAML at module load, and this member
    # runs with `dependencies = ["pyyaml"]` only through the PEP 723 header.
    import yamlio

    try:
        docs = [doc for doc in yamlio.load_all(text) if doc is not None]
    except yaml.YAMLError as err:
        raise AuditError(f"{source}: invalid YAML: {err}") from None
    if len(docs) != 1 or not isinstance(docs[0], dict):
        raise AuditError(f"{source}: expected one ConfigMap YAML mapping")
    data = docs[0].get("data")
    if not isinstance(data, dict) or "NTFY_AUTH_ACCESS" not in data:
        raise AuditError(f"{source}: NTFY_AUTH_ACCESS not found")
    value = data["NTFY_AUTH_ACCESS"]
    if value is None:
        return ""
    if not isinstance(value, str):
        raise AuditError(f"{source}: NTFY_AUTH_ACCESS must be a string, got {type(value).__name__}")
    return value


def _repo_paths(repo: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    if repo == REPO:
        return SECRET, CONFIGMAP
    return repo / "apps/ntfy/ntfy-secret.sops.yaml", repo / "apps/ntfy/configmap.yaml"


def access_from_configmap(repo: pathlib.Path = REPO, *, read_blob=reporead.git_show) -> str:
    # NTFY_AUTH_ACCESS lives in the ConfigMap, not the Secret (it is a permission table,
    # not a credential — apps/ntfy/configmap.yaml). Read from HEAD for the same reason
    # the Secret is (see decrypt()), with GIT_* stripped via reporead.git_show.
    _, configmap = _repo_paths(repo)
    rel = configmap.relative_to(repo).as_posix()
    try:
        blob = read_blob(repo, f"HEAD:{rel}")
    except reporead.RepoReadError:
        raise AuditError(f"{rel} is not committed on HEAD") from None
    return read_access_from_yaml(blob.decode("utf-8", "replace"), source=rel)


def _run_sops_stdin(blob: bytes) -> tuple[int, bytes, bytes]:
    """Decrypt a SOPS YAML payload on stdin via `sops -d`, raising `AuditError` if absent."""
    try:
        proc = subprocess.run(
            ["sops", "-d", "--input-type", "yaml", "--output-type", "json", "/dev/stdin"],
            input=blob,
            capture_output=True,
        )
    except FileNotFoundError as err:
        raise AuditError("sops is not installed (mise install provides it)") from err
    return proc.returncode, proc.stdout, proc.stderr


def decrypt(
    repo: pathlib.Path = REPO,
    *,
    read_blob=reporead.git_show,
    run_sops=_run_sops_stdin,
    secret_exists: bool | None = None,
) -> dict[str, str]:
    """stringData of the Secret as COMMITTED, decrypted. Raises AuditError if it cannot.

    Read from `HEAD:` rather than the working tree, on purpose: this runs in pre-push, and
    what is being pushed is the commit — a working-tree file that differs from it (edited
    after committing) is not what Flux will apply. The blob goes to sops over stdin, so
    there is no plaintext on disk at any point; `--input-type` is given because sops
    names the creation rule by PATH, and a pipe has none.
    """
    secret, _ = _repo_paths(repo)
    rel = secret.relative_to(repo).as_posix()
    if not (secret.exists() if secret_exists is None else secret_exists):
        raise AuditError(f"{rel} not found")
    try:
        blob = read_blob(repo, f"HEAD:{rel}")
    except reporead.RepoReadError:
        raise AuditError(f"{rel} is not committed on HEAD (new file? commit it first)") from None
    returncode, stdout, stderr = run_sops(blob)
    if returncode != 0:
        # The one expected cause on a machine without the age key. Report the reason
        # verbatim but never any decrypted content (there is none on this path).
        raise AuditError(
            f"sops could not decrypt {rel} (HEAD): "
            f"{stderr.decode(errors='replace').strip()[:200]}"
        )
    try:
        string_data = json.loads(stdout)["stringData"]
    except (json.JSONDecodeError, KeyError, TypeError) as err:
        raise AuditError(f"decrypted {rel} is not a Secret with stringData: {err}") from None
    if not isinstance(string_data, dict):
        raise AuditError(f"decrypted {rel}: stringData is not a mapping")
    return string_data


# What to do about a finding, as ONE item: a paragraph a reader acts on, not fields to lay out.
REMEDY = (
    "  (this is exactly what took ntfy down on 2026-11-25: parseTokens rejects the WHOLE list,\n"
    "   the server exits, and a fail-only channel goes silent — fix the value, do not merge)"
)


def judge(secret: dict, access_text: str) -> Assessment:
    """Judge `(users, problems)` over literal secret stringData and access text.

    A broken users table IS the whole answer: tokens and access are checked against it, so
    findings against an unparseable table would be findings about the wrong thing.
    """
    try:
        users = check_users(secret.get("NTFY_AUTH_USERS", ""))
    except Problem as err:
        return Assessment(users={}, problems=(str(err),))
    found: list[str] = []
    for check in (
        lambda: check_tokens(secret.get("NTFY_AUTH_TOKENS", ""), users),
        lambda: check_access(access_text, users),
    ):
        try:
            check()
        except Problem as err:
            found.append(str(err))
    return Assessment(users=users, problems=tuple(found))


def problems(secret: dict, access_text: str) -> tuple[dict[str, str], list[str]]:
    """Back-compatible `(users, problems)` tuple wrapper around :func:`judge`."""
    assessed = judge(secret, access_text)
    return assessed.users, list(assessed.problems)


def render(assessed: Assessment) -> Outcome:
    """Project an `Assessment` into the family's `Outcome` grammar."""
    if not assessed.problems:
        return Outcome.clean(f"OK ({len(assessed.users)} users match ntfy's startup rules)")
    return Outcome.found(
        summary="FAIL — ntfy would refuse to start on this:",
        details=tuple(f"  {problem}" for problem in assessed.problems),
        epilogue=REMEDY,
    )


def age_key_present() -> bool:
    """Whether this machine holds the age key. CI and a fresh clone do not."""
    return bool(os.environ.get("SOPS_AGE_KEY_FILE")) or (pathlib.Path.home() / ".config/sops/age/keys.txt").exists()


def main(
    repo: pathlib.Path = REPO,
    *,
    read_blob=reporead.git_show,
    run_sops=_run_sops_stdin,
    has_age_key=age_key_present,
    secret_exists: bool | None = None,
) -> int:
    secret, _ = _repo_paths(repo)
    if not (secret.exists() if secret_exists is None else secret_exists):
        return emit(PROGRAM, Outcome.skip("apps/ntfy is not in this checkout"))
    # The age key is chezmoi-managed. Its absence is the normal state of CI and of a fresh
    # clone, and the lint still fully covers everything that is NOT the ciphertext — so this is
    # a skip with a reason, not a pass and not a failure.
    if not has_age_key():
        return emit(
            PROGRAM, Outcome.skip("no age key on this machine — CI has none; see CLAUDE.md Secrets")
        )

    assessed = judge(
        decrypt(repo, read_blob=read_blob, run_sops=run_sops, secret_exists=True),
        access_from_configmap(repo, read_blob=read_blob),
    )
    return emit(PROGRAM, render(assessed))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=pathlib.Path, default=REPO, help="repository root to inspect")
    args = parser.parse_args()
    raise SystemExit(run_cli(PROGRAM, lambda: main(args.repo)))
