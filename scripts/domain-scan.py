"""The local half of the Cluster Domain gate: the real zone must not appear in any tracked file.

ADR-0082 D6. CI cannot run this — the repository never gives GitHub an age key, by design (`check
25` states the same fact for the same reason) — so the assertion that needs the VALUE lives on
the machine that has one. Two callers, one contract:

  lefthook pre-commit   every staged file, before the commit exists
  mise run domain-scan  every tracked file, when a contributor wants the whole tree

WHAT IT JUDGES, and why each of the two halves exists:

  1. NO TRACKED FILE CONTAINS THE REAL DOMAIN. The ConfigMap is ciphertext, so the literal only
     appears where someone typed it: a new HTTPRoute, an OIDC redirect, an ADR written from
     memory, a test fixture pasted from `kubectl get`. Check 26 catches the first two shapes
     structurally (CI-side); this catches the rest, which is why it reads text and not YAML.
  2. THE CONFIGMAP THE TWO TEMPLATES NAME IS THE ONE THIS FILE DECLARES. `metadata.name` and
     `metadata.namespace` are ENCRYPTED (`sops` has no `encrypted_regex` in `.sops.yaml`), so a
     ciphertext reader — check 26, CI — cannot compare them with the `cluster-settings` in the
     templates' `postBuild.substituteFrom`. That comparison needs a key, so it happens here, and
     a rename of either side surfaces as a substitution that injects nothing.

NO KEY, NO VERDICT — the run exits 0 and says so on stderr, naming both halves it skipped. That
is the `server-dry-run.py` contract (#488) applied to a scan: a skip must never read as a pass,
and a pre-commit hook must not block a contributor whose key is not in `~/.config/sops/age/`.

WHAT THIS CANNOT SEE: the render's own text (`buildroots.py` substitutes before writing, so a
render with a key is EXPECTED to contain the domain — scanning it would fail on the deployment's
correct bytes), the git history (`filter-repo` is the rewrite, not this), and the issue tracker
(`gh` sweep, ADR-0082's migration section).
"""

from __future__ import annotations

import argparse
import pathlib
import subprocess
import sys

SCRIPTS = pathlib.Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import clusterdomain  # noqa: E402
import reporead  # noqa: E402

# A finding is `path:line: the real domain`. Binary files are skipped by decoding: a ciphertext
# block decodes as text (base64) and contains no plaintext domain anyway, and an image or a
# `.csr` must not make this crash.
SKIP_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".woff", ".woff2", ".pdf", ".csr", ".crt", ".key"}


def settings_identity(repo: pathlib.Path) -> tuple[str, str] | None:
    """`(name, namespace)` of the settings ConfigMap, decrypted — None when unreadable.

    The two fields `check 26` cannot compare, because SOPS encrypts `metadata` alongside the
    values (`.sops.yaml` declares no `encrypted_regex`, `unencrypted_suffix` only exempts keys
    ending in `_unencrypted`) — so a ciphertext reader sees an encrypted `name`, not the string
    the two templates look up.
    """
    try:
        doc = clusterdomain.document(repo / clusterdomain.SETTINGS)
    except (clusterdomain.SettingsError, OSError):
        return None
    meta = doc.get("metadata")
    if not isinstance(meta, dict):
        return None
    name, namespace = meta.get("name"), meta.get("namespace")
    if not isinstance(name, str) or not isinstance(namespace, str):
        return None
    return name, namespace


def scan(repo: pathlib.Path, files: list[str], needle: str) -> list[str]:
    """Every `path:line` a tracked file contains the needle in, case-insensitively."""
    haystack = needle.lower()
    findings: list[str] = []
    for rel in files:
        path = repo / rel
        if path.suffix.lower() in SKIP_SUFFIXES:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for number, line in enumerate(text.splitlines(), start=1):
            if haystack in line.lower():
                findings.append(f"{rel}:{number}: {line.strip()[:160]}")
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="domain-scan.py",
        description="Fail when the real Cluster Domain appears in a tracked file (local only).",
    )
    parser.add_argument("files", nargs="*", help="Files to scan (default: every tracked file)")
    parser.add_argument("--repo", default=None, help="Repository root (default: the git toplevel)")
    args = parser.parse_args(argv)

    repo = pathlib.Path(args.repo).resolve() if args.repo else pathlib.Path(
        subprocess.run(
            ["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=False
        ).stdout.strip()
        or "."
    )

    note: list[str] = []
    mapping = clusterdomain.values(repo, note=note)
    if note:
        # Both halves are skipped, not passed: name them, so a green hook on a keyless machine
        # is not read as "the tree is clean".
        for line in note:
            print(f":: domain-scan SKIPPED: {line}", file=sys.stderr)
        print(
            ":: domain-scan SKIPPED: the real domain literal and the settings ConfigMap's own "
            "name were NOT judged (no age key on this machine)",
            file=sys.stderr,
        )
        return 0

    domain = mapping[clusterdomain.KEY]
    files = args.files or sorted(reporead.git_ls_files(repo))
    findings = scan(repo, files, domain)

    identity = settings_identity(repo)
    if identity is None:
        findings.append(
            f"{clusterdomain.SETTINGS}: decrypted but carries no metadata.name/namespace — "
            "the substitution would inject nothing, since kustomize-controller looks the "
            "ConfigMap up BY NAME in the Kustomization's namespace"
        )
    else:
        name, namespace = identity
        if (name, namespace) != ("cluster-settings", "flux-system"):
            findings.append(
                f"{clusterdomain.SETTINGS}: the ConfigMap is {namespace}/{name}, but both "
                "templates substitute from ConfigMap/cluster-settings in flux-system — a rename "
                "on either side is a substitution that silently injects NOTHING"
            )

    if findings:
        print(
            f":: {len(findings)} Cluster Domain finding(s) — the domain is a substitution "
            f"({clusterdomain.PLACEHOLDER}), never a literal (ADR-0082):",
            file=sys.stderr,
        )
        for line in findings:
            print(f"    {line}", file=sys.stderr)
        return 1
    print(f":: domain-scan OK: {len(files)} file(s), no occurrence of the Cluster Domain")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
