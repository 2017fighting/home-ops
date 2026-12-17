"""Rebuild the public copy of this repository: emit the scrub rules, or verify a candidate.

`docs/agents/commands.md` › "The public copy" is the procedure; this module is its two
mechanical halves, because both have a failure mode that a hand-typed command gets wrong:

  --rules-out FILE   the `git filter-repo --replace-text/--replace-message` rule file: the
                     cluster's domain, plus the credentials an early planning document had
                     quoted verbatim (PR #759 redacted them from the tree; the *history* still
                     carries them, so every rebuild needs them again). Only COUNTS are printed —
                     the values go to the file and nowhere else.
  --verify REPO      the checks that make a push safe, including the one that was missed the
                     first time (see PRECAUTIONS below).
  --copy-readme REPO the README section the copy needs and the archive must not have: the
                     archive says "here is the public copy", the copy says "this is one".

PRECAUTIONS, each learned by getting it wrong (2026-12-15):

  * `--replace-text` rewrites BLOBS ONLY. Commit messages need `--replace-message` with the
    same file, and a verification that greps `%s` (subjects) passes while 168 message BODIES
    still carry the domain. `--verify` reads `%B`.
  * An in-place rewrite cannot clear `refs/pull/*`: GitHub keeps a full tree per pull request
    (526 of them here) and serves it on a public repository. A FRESH repository has none, and
    that is why the copy is a rebuild rather than a mirror.
  * Secrets live in prose. A frozen planning document quoted five generated secrets and the
    pre-commit filter (which skips frozen trees) never saw them; `betterleaks git .` over the
    HISTORY found them. `--rules-out` exists so that discovery is not repeated by hand.
  * If a contaminated push went out, deleting and recreating the repository is the only way to
    be sure no unreachable object lingers — a fresh repository has nothing to linger.

Exit: 0 clean / 1 a finding / 2 the tool could not look (no such repo, no history).

Usage: uv run scripts/public-copy.py --archive /root/clone/home-ops --repo /root/clone/home-ops \
           --rules-out /tmp/public-replace.txt
       uv run scripts/public-copy.py --verify /tmp/rebuild --archive /root/clone/home-ops
       uv run scripts/public-copy.py --copy-readme /tmp/rebuild   # then COMMIT README.md

Run it from the archive's clone: `--archive` and `--repo` default to the checkout the script runs
from, so from the public copy the rule file is derived from already-scrubbed history (its
`noreply@example.com` becomes a "credential" rule and redacts the copy's tip). `--copy-readme`
edits the working tree only: commit it or the push carries the archive's README (and `--verify`
skips README, so that one goes unnoticed).
"""

from __future__ import annotations

import argparse
import pathlib
import re
import subprocess
import sys

# The zone the copy must never contain comes from the archive's own settings — never a literal,
# which is the one thing `scripts/domain-scan.py` will not let this file carry (ADR-0082 D5).
ZONE_PLACEHOLDER = "example.com"
GITEA_APP_INI = "apps/gitea/configmap-app-ini.yaml"
FIELDS = r"(?:PASSWD|SECRET_KEY|INTERNAL_TOKEN|JWT_SECRET|LFS_JWT_SECRET)"
# The mailer USER is a username beside a password; every other USER is a database role name.
MAILER_USER = re.compile(r"\s*USER\s*=\s*(nore\S+)\s*$")

COPY_README_HEADING = "## About this copy"
ARCHIVE_README_HEADING = "## The public copy"

COPY_README_SECTION = """## About this copy

This is the **public copy** of a repository that stays private. It was rebuilt from the private
archive with two things removed from every commit — files and messages alike: the cluster's domain
(it is one SOPS value, `${cluster_domain}`, in
`clusters/home/flux-system/cluster-settings.sops.yaml` — see
[ADR-0082](docs/adr/0082-the-cluster-domain-is-one-encrypted-value.md)) and a handful of
credentials that an early planning document had quoted verbatim.

Two consequences worth knowing before you read the record:

- **The commit hashes cited in `docs/adr/` and in commit messages do not resolve here.** They name
  commits in the private archive this history was rebuilt from. The *decisions* are unchanged; only
  the identity of the commits is.
- **Nothing here is applied anywhere.** The cluster reads the private archive. This copy exists to
  be read, forked and argued with.

"""


class CopyError(Exception):
    """The tool could not look (exit 2) — distinct from a finding (exit 1)."""


def _git(repo: pathlib.Path, *args: str, check: bool = True) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise CopyError(f"git {' '.join(args)} failed: {proc.stderr.strip()[:200]}")
    return proc.stdout


def _revs(repo: pathlib.Path) -> list[str]:
    return _git(repo, "rev-list", "--all").split()


def is_copy(repo: pathlib.Path) -> bool:
    """Whether `repo` is the public copy rather than the archive.

    The README heading is the normal tell; the origin URL catches a copy whose README is still the
    archive's (the first rebuild pushed before `--copy-readme` was committed).
    """
    readme = repo / "README.md"
    if readme.exists() and COPY_README_HEADING in readme.read_text(encoding="utf-8"):
        return True
    origin = _git(repo, "remote", "get-url", "origin", check=False).strip()
    return origin.rstrip("/").removesuffix(".git").endswith("home-ops-public")


def historical_secrets(repo: pathlib.Path) -> list[str]:
    """The credential values that ever sat in the gitea app.ini — recovered from history.

    They are no longer in the tree (PR #759), so a rebuild that only looked at the working tree
    would find none and publish them. Length ≥ 24 keeps placeholder markers (13 chars) out.
    """
    if not (repo / GITEA_APP_INI).exists() and not _git(
        repo, "log", "--all", "--format=%H", "--", GITEA_APP_INI, check=False
    ).strip():
        raise CopyError(f"no history for {GITEA_APP_INI} — is this the archive's clone?")
    shas = _git(repo, "log", "--all", "--format=%H", "--", GITEA_APP_INI).split()
    field = re.compile(rf"^\s*{FIELDS}\s*=\s*(.+)$")
    values: set[str] = set()
    for sha in shas:
        blob = _git(repo, "show", f"{sha}:{GITEA_APP_INI}", check=False)
        for line in blob.splitlines():
            matched = field.match(line)
            if matched and len(matched.group(1).strip()) >= 24:
                values.add(matched.group(1).strip())
            mailer = MAILER_USER.match(line)
            if mailer:
                values.add(mailer.group(1).strip())
    return sorted(values)


def zone_of(archive: pathlib.Path) -> str:
    """The archive's Cluster Domain, decrypted — or a CopyError when this machine cannot."""
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
    import clusterdomain  # noqa: PLC0415 - one import, for one value, on the publishing path

    note: list[str] = []
    value = clusterdomain.values(archive, note=note)[clusterdomain.KEY]
    if note or value == ZONE_PLACEHOLDER:
        raise CopyError(
            f"cannot read the archive's Cluster Domain ({'; '.join(note) or 'fallback'}) — "
            "pass --zone, or run this where the age key is"
        )
    return value


def write_rules(repo: pathlib.Path, out: pathlib.Path, zone: str) -> int:
    """Write the filter-repo rule file; print counts only, never a value."""
    values = historical_secrets(repo)
    lines = [f"{zone}==>{ZONE_PLACEHOLDER}"] + [f"{v}==>***REDACTED***" for v in values]
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f":: {out}: 1 domain rule + {len(values)} credential rule(s)")
    print(":: never commit this file; it is the plaintext of what the copy must not contain")
    return 0


def verify(repo: pathlib.Path, archive: pathlib.Path | None, zone: str) -> int:
    """Every check that makes a push safe. A finding is a line on stderr and exit 1."""
    findings: list[str] = []
    revs = _revs(repo)
    if not revs:
        raise CopyError("the candidate has no commits")

    # 1. blobs: the pickaxe shows any commit that introduced or removed the string.
    introduced = [line for line in _git(repo, "log", "-S" + zone, "--all", "--oneline").splitlines() if line]
    if introduced:
        findings.append(f"{len(introduced)} commit(s) introduce or remove `{zone}` in a file")

    # 2. messages, BODIES included — the check that was missed the first time.
    body = _git(repo, "log", "--all", "--format=%B")
    message_hits = body.count(zone)
    if message_hits:
        findings.append(f"{message_hits} line(s) of commit message still name `{zone}`")

    # 3. the credentials, over every commit (no longer in the tree, so git grep needs the revs).
    secrets = historical_secrets(archive or repo)
    for value in secrets:
        if _git(repo, "grep", "-l", "-F", value, "--", *revs, check=False).strip():
            findings.append(f"a {len(value)}-character credential from {GITEA_APP_INI} is still present")

    # 4. refs: a copy has main and nothing else; refs/pull/* is the reason it is a fresh repo.
    refs = _git(repo, "for-each-ref", "--format=%(refname)", "refs/heads").split()
    if refs != ["refs/heads/main"]:
        findings.append(f"branches are {refs or 'none'} — a copy carries only refs/heads/main")

    # 5. the tip, when the archive is here to compare: every path but README.md must be identical
    #    blob-for-blob. A single tree hash cannot answer this — the copy's README is deliberately
    #    a different document (`--copy-readme`) — and README is the only file that may differ.
    if archive is not None:
        theirs = _tree(archive, "origin/main")
        if theirs:
            ours = _tree(repo, "HEAD")
            differing = sorted(path for path in set(theirs) | set(ours) if path != "README.md" and theirs.get(path) != ours.get(path))
            if differing:
                findings.append(
                    f"{len(differing)} path(s) differ from the archive's tip, e.g. "
                    f"{', '.join(differing[:3])} — a leaked or lost file, not an intended difference"
                )

    for line in findings:
        print(f":: public-copy FAIL: {line}", file=sys.stderr)
    if findings:
        return 1
    print(f":: public-copy OK: {len(revs)} commit(s), no zone literal, no historical credential, main only")
    return 0


def _tree(repo: pathlib.Path, rev: str) -> dict[str, str]:
    """`{path: blob sha}` for a revision — the cheapest whole-tree comparison across clones."""
    out: dict[str, str] = {}
    for line in _git(repo, "ls-tree", "-r", rev, check=False).splitlines():
        meta, _, path = line.partition("\t")
        parts = meta.split()
        if len(parts) == 3 and parts[1] == "blob":
            out[path] = parts[2]
    return out


def copy_readme(repo: pathlib.Path) -> int:
    """Give the copy its own README section: the archive's says the copy exists, and it is here."""
    path = repo / "README.md"
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    start = next((i for i, line in enumerate(lines) if line.startswith(ARCHIVE_README_HEADING)), None)
    if start is None:
        raise CopyError(f"no `{ARCHIVE_README_HEADING}` section in {path} — nothing to replace")
    end = next(
        (i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")), len(lines)
    )
    path.write_text("".join(lines[:start]) + COPY_README_SECTION + "".join(lines[end:]), encoding="utf-8")
    print(f":: {path}: `{ARCHIVE_README_HEADING}` replaced with `{COPY_README_HEADING}`")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="public-copy.py", description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--rules-out", metavar="FILE", help="write the filter-repo rule file")
    mode.add_argument("--verify", metavar="REPO", help="verify a candidate copy")
    mode.add_argument("--copy-readme", metavar="REPO", help="replace the archive's README section")
    parser.add_argument(
        "--archive",
        default=None,
        help="the private archive's clone (default: this checkout) — the source of the credentials "
        "and of the tip tree a copy is compared against",
    )
    parser.add_argument("--repo", default=None, help="the archive's clone for --rules-out")
    parser.add_argument(
        "--zone",
        default=None,
        help="the Cluster Domain, when this machine cannot decrypt the archive's settings "
        "(it is read from there otherwise, so it is never written down in this file)",
    )
    args = parser.parse_args(argv)

    here = pathlib.Path(__file__).resolve().parent.parent
    archive = pathlib.Path(args.archive).resolve() if args.archive else here
    try:
        zone = args.zone or zone_of(archive)
        if args.rules_out:
            rules_repo = pathlib.Path(args.repo).resolve() if args.repo else here
            if is_copy(archive) or is_copy(rules_repo):
                raise CopyError(
                    "the rules must come from the archive's clone, but this is the public copy "
                    "(README says so, or origin is home-ops-public) — pass --archive and --repo"
                )
            return write_rules(rules_repo, pathlib.Path(args.rules_out), zone)
        if args.verify:
            if args.archive and is_copy(archive):
                raise CopyError(
                    "--archive must be the archive's clone, but it is the public copy "
                    "(README says so, or origin is home-ops-public)"
                )
            return verify(pathlib.Path(args.verify).resolve(), archive if args.archive else None, zone)
        return copy_readme(pathlib.Path(args.copy_readme).resolve())
    except CopyError as err:
        print(f":: public-copy could not look: {err}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
