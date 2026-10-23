#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""Detect drift between the deployed prompts ConfigMap and its source repository (#132).

`apps/remote-agent/prompts-configmap.yaml` holds the five ADR-0004 prompt keys, COPIED VERBATIM
from `prompts/` in github.com/2017fighting/remote-agent at the tag pinned in
`apps/remote-agent/helmrelease.yaml`. Its header records the md5 and byte count of each source
file, the tag, and the source commit — and until this script existed, nothing compared them:
home-ops has no build step, and `scripts/validate.sh` is offline by design. A silent divergence
changes what every agent run does, because prompt text is a job input, not documentation.

WHAT IS COMPARED, and why all of it:

  1. the five `data:` values against the raw source files, BYTE FOR BYTE. The ConfigMap value is
     a YAML literal block, so it carries a trailing newline the file also carries — they match
     today, and a check that stripped whitespace would keep passing on the day they stop
     matching. So: exact bytes, and the byte count is printed beside every digest.
  2. the header's md5/bytes TABLE against the same source files. It is the record a reader
     trusts without running anything; a stale row misleads them about what the copy is, even
     when the five values happen to be right.
  3. the header's recorded COMMIT against the commit the pin resolves to. A copy whose values
     match a different tree than the one it names came from somewhere else — and a commit id
     recorded by hand is the record most likely to rot, since nothing else reads it.

WHY NOT GENERATE THE CONFIGMAP FROM THE SOURCE: the prompt text must stay reviewable in git, and
a generated file that changes underneath a reviewer is the opposite of that. This keeps the copy
honest without making it derived.

THE PIN IS THE SINGLE TAG TRUTH (helmrelease.yaml: `image.tag`), and it is honoured rather than
assumed. It is a DOCKER tag while the source publishes git tags as `v*`, so both ref forms are
tried and the resolved one is printed. A pin that is not a checkoutable tag — a sha, or a tag
that was deleted or moved — is exit 2 with the reason, never a pass: "no drift found" must never
mean "nothing was looked at".

Usage:
  scripts/prompts-drift.py                    # clone the pinned tag and compare (needs a token)
  scripts/prompts-drift.py --source DIR       # compare against an existing checkout (offline)
  scripts/prompts-drift.py --configmap FILE   # compare a different copy (tests, re-syncs)

Exit: 0 match (five md5s + byte counts on stdout) — 1 drift (each differing key with BOTH md5s
      and byte counts on stderr) — 2 cannot check (the pin is not a checkoutable tag, the token
      is absent, the header has no table, a source file is missing, git failed). The three-code
      contract and the labelled reporting come from scripts/audit_common.py, so this member
      cannot word "cannot look" as "found something".

Env: REMOTE_AGENT_READ_TOKEN — read access to the (private) source repo. Only needed when this
     script does the cloning; `--source` needs nothing.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile

import yaml

from audit_common import die, report

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

DEFAULT_CONFIGMAP = os.path.join(REPO, "apps/remote-agent/prompts-configmap.yaml")
DEFAULT_HELMRELEASE = os.path.join(REPO, "apps/remote-agent/helmrelease.yaml")
DEFAULT_SOURCE = "https://github.com/2017fighting/remote-agent.git"

# The key face is fixed by ADR-0004: `_common` is concatenated first, then the role template.
# Listed here rather than derived from either side, so a key that goes MISSING from both is
# still a finding — a comparison that only walks the intersection cannot notice that.
KEYS = ("_common", "implement-spec", "implement-ticket", "review-spec", "review-standards")

PROMPTS_DIR = "prompts"

# One header row, e.g. "#   _common             68913def…   5941". Anchored on the digest shape
# rather than on column positions, so re-aligning the table is not a drift.
HEADER_ROW = re.compile(r"^#\s+(?P<key>\S+)\s+(?P<md5>[0-9a-f]{32})\s+(?P<bytes>\d+)\s*$", re.M)
# The provenance line's commit, e.g. "# (commit 893eedb38fcc…)". The header records it by hand;
# see the docstring's point 3.
HEADER_COMMIT = re.compile(r"\(commit\s+(?P<commit>[0-9a-f]{7,40})\)")


def md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def load(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            doc = yaml.safe_load(fh)
    except FileNotFoundError:
        die(f"no such file: {path}")
    except (OSError, yaml.YAMLError) as e:
        die(f"cannot read {path}: {e}")
    if not isinstance(doc, dict):
        die(f"{path}: not a YAML mapping")
    return doc


def pinned_tag(path: str) -> str:
    """`spec.values.controllers.main.containers.app.image.tag` — the one tag truth.

    Read from the HelmRelease rather than hardcoded: a bump is a one-line edit there, and this
    check must follow the pin it is actually deployed with or it checks nothing.
    """
    doc = load(path)
    try:
        return str(doc["spec"]["values"]["controllers"]["main"]["containers"]["app"]["image"]["tag"])
    except (KeyError, TypeError):
        die(f"{path}: cannot find the image tag at spec.values.controllers.main.containers.app.image.tag")


def configmap_data(path: str) -> tuple[dict[str, bytes], dict[str, tuple[str, int]], str]:
    """The copy's `data` as bytes, its header table, and the commit its header records.

    The table and commit come from the file's TEXT, not the parsed document: they are comments,
    which is the whole point — they are the provenance a reader trusts and nothing was checking.
    A missing table is exit 2 rather than a finding: there is no record to compare against, and
    reporting drift would name a fix ("copy the files") that would not address it.
    """
    try:
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
    except OSError as e:
        die(f"cannot read {path}: {e}")

    doc = yaml.safe_load(text)
    data = doc.get("data") if isinstance(doc, dict) else None
    if not isinstance(data, dict):
        die(f"{path}: no data: map — not a prompts ConfigMap")
    values = {str(k): str(v).encode() for k, v in data.items()}

    table = {
        m["key"]: (m["md5"], int(m["bytes"]))
        for m in HEADER_ROW.finditer(text)
    }
    if not table:
        die(
            f"{path}: no md5/bytes provenance table in the header — nothing to check the record "
            f"against (expected rows like '#   _common   <32-hex md5>   <bytes>')"
        )
    commit = HEADER_COMMIT.search(text)
    return values, table, commit["commit"] if commit else ""


def source_values(directory: str) -> dict[str, bytes]:
    """The five files under `<checkout>/prompts/`, as bytes. A missing one is "cannot check".

    Missing is exit 2 rather than drift because the source is the authority: if it does not have
    the file, there is nothing to compare the copy against, and reporting drift would name a fix
    (copy the file) that cannot be performed.
    """
    out: dict[str, bytes] = {}
    for key in KEYS:
        path = os.path.join(directory, PROMPTS_DIR, key)
        try:
            with open(path, "rb") as fh:
                out[key] = fh.read()
        except FileNotFoundError:
            die(f"source has no {PROMPTS_DIR}/{key} at {directory} — nothing to compare against")
        except OSError as e:
            die(f"cannot read {path}: {e}")
    return out


def candidate_refs(tag: str) -> list[str]:
    """The git refs a docker tag can correspond to, in the order to try them.

    The pin is an IMAGE tag (`spec...image.tag`), and the source publishes git tags as `v*` (its
    CI: `tags: ["v*"]` + `type=semver,pattern={{version}}`), so `0.1.0` ships as git tag
    `v0.1.0`. Both forms are tried, the literal one first, and the resolved ref is printed — the
    convention is made visible rather than assumed.
    """
    return [tag] if tag.startswith("v") else [tag, f"v{tag}"]


def clone_at_ref(url: str, tag: str) -> tuple[str, str, str, str]:
    """Check out the first candidate ref that exists.

    Returns (workdir, checkout, ref, commit). The checkout is `workdir/<ref>` rather than the
    temp dir itself because git refuses to clone into a non-empty directory and the askpass
    helper lives beside it (a real failure caught here, not in CI).

    Exit 2 when NO candidate is checkoutable. A token is demanded only for an http(s) remote —
    the private source repo — because a local path or file:// URL needs no credential, and
    asking for one there would make the check unusable in the very case it is testable.
    """
    remote = url.startswith(("http://", "https://"))
    token = os.environ.get("REMOTE_AGENT_READ_TOKEN", "")
    if remote and not token:
        die("REMOTE_AGENT_READ_TOKEN is unset — cannot clone the private source repo (or use --source DIR)")
    workdir = tempfile.mkdtemp(prefix="prompts-drift-")
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    if remote:
        # The token goes in an env-passed credential helper, never in the URL: an argv URL would
        # be visible in `ps` and echoed by git's own error messages.
        askpass = os.path.join(workdir, "askpass.sh")
        with open(askpass, "w", encoding="utf-8") as fh:
            fh.write('#!/bin/sh\ncase "$1" in *Username*) echo x-access-token ;; *) echo "$GIT_TOKEN" ;; esac\n')
        os.chmod(askpass, 0o700)
        env |= {"GIT_TOKEN": token, "GIT_ASKPASS": askpass}

    tried: list[str] = []
    proc = None
    for ref in candidate_refs(tag):
        dest = os.path.join(workdir, ref)
        tried.append(ref)
        proc = subprocess.run(
            ["git", "clone", "--quiet", "--depth", "1", "--branch", ref, url, dest],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        if proc.returncode == 0:
            head = subprocess.run(
                ["git", "-C", dest, "rev-parse", "HEAD"], capture_output=True, text=True, check=False
            )
            return workdir, dest, ref, head.stdout.strip()
        shutil.rmtree(dest, ignore_errors=True)

    shutil.rmtree(workdir, ignore_errors=True)
    stderr = proc.stderr if proc else ""
    detail = stderr.strip().splitlines()[-1] if stderr.strip() else "no stderr"
    die(
        f"cannot check out pin {tag!r} from {url} — tried git ref(s): {', '.join(tried)} ({detail})\n"
        f"    The pin must be a tag that exists in the source repo, as the docker tag or with the "
        f"source's `v` prefix. A sha, or a tag that was deleted or force-moved, cannot be "
        f"compared — fix the pin in apps/remote-agent/helmrelease.yaml, or publish the tag."
    )


def head_of(checkout: str) -> str:
    """The commit a checkout is on, so a passing run records what it proved."""
    proc = subprocess.run(
        ["git", "-C", checkout, "rev-parse", "HEAD"], capture_output=True, text=True, check=False
    )
    return proc.stdout.strip() if proc.returncode == 0 else ""


def row(key: str, *cells: str) -> str:
    """One aligned line of the provenance table, printed and compared in this one shape."""
    return f"  {key:<18} " + "  ".join(cells)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Detect drift between the prompts ConfigMap and its source repository.",
    )
    parser.add_argument("--configmap", default=DEFAULT_CONFIGMAP, help="the copy to check")
    parser.add_argument("--helmrelease", default=DEFAULT_HELMRELEASE, help="where the pin lives")
    parser.add_argument(
        "--source",
        default="",
        help="an existing checkout of the source repo (offline; skips the clone and the token)",
    )
    parser.add_argument("--url", default=DEFAULT_SOURCE, help="the source repository to clone")
    args = parser.parse_args()

    tag = pinned_tag(args.helmrelease)
    deployed, table, recorded_commit = configmap_data(args.configmap)

    if args.source:
        checkout, cleanup, commit = args.source, "", ""
        # Say what was actually compared. A checkout a human points at may be at any commit, so
        # this run proves the copy matches THAT tree — not that the deployed pin resolves to it,
        # and NOT that the header's recorded commit is right (that is only knowable once the pin
        # is resolved, which is the clone path's job).
        provenance = (
            f"{args.source} ({head_of(args.source) or 'not a git checkout'}); pin {tag} not verified — "
            f"use the clone path to check the pin"
        )
    else:
        checkout, ref, commit = clone_at_ref(args.url, tag)[1:]
        cleanup = os.path.dirname(checkout)
        provenance = f"{args.url} at {tag} (git {ref} = {commit})"

    try:
        expected = source_values(checkout)
    finally:
        if cleanup:
            shutil.rmtree(cleanup, ignore_errors=True)

    findings: list[str] = []

    # 1. the values themselves
    for key in KEYS:
        want, got = expected[key], deployed.get(key)
        if got is None:
            findings.append(row(key, "missing from the ConfigMap", f"source {md5(want)} {len(want)} bytes"))
        elif got != want:
            findings.append(
                row(key, "DRIFT", f"ConfigMap {md5(got)} {len(got)} bytes", f"≠  source {md5(want)} {len(want)} bytes")
            )
    for key in sorted(set(deployed) - set(KEYS)):
        got = deployed[key]
        findings.append(row(key, "not in the source's five-key face", f"ConfigMap {md5(got)} {len(got)} bytes"))

    # 2. the header's md5/bytes table, which is the record a reader trusts
    for key in KEYS:
        want = (md5(expected[key]), len(expected[key]))
        if key not in table:
            findings.append(row(key, "no row in the header's provenance table", f"source {want[0]} {want[1]} bytes"))
            continue
        if table[key] != want:
            findings.append(
                row(
                    key,
                    "STALE HEADER",
                    f"table {table[key][0]} {table[key][1]} bytes",
                    f"≠  source {want[0]} {want[1]} bytes",
                )
            )
    for key in sorted(set(table) - set(KEYS)):
        findings.append(row(key, "a row in the header's table that is not one of the five keys", ""))

    # 3. the recorded commit, against the one the PIN resolves to. Only the clone path can do
    # this: a `--source` checkout may be at any commit, so comparing its HEAD to the header would
    # report drift for a checkout that is simply not the pin.
    if recorded_commit and commit:
        if not (commit.startswith(recorded_commit) or recorded_commit.startswith(commit)):
            findings.append(
                row(
                    "commit",
                    "STALE HEADER",
                    f"header records {recorded_commit}",
                    f"≠  source is at {commit}",
                )
            )
    elif recorded_commit and not commit:
        # One side unknown; the note printed with the passing table below says which.
        pass

    if findings:
        report(f"DRIFT between {os.path.relpath(args.configmap)} and {provenance}:")
        for line in findings:
            print(line, file=sys.stderr)
        report(
            f"fix: copy the source file(s) over the ConfigMap's data keys, then update the md5/bytes "
            f"table and the commit in {os.path.relpath(args.configmap)}'s header"
        )
        return 1

    # A passing run is evidence, not silence: the same table the ConfigMap's header records.
    print(f"prompts-drift: OK — {len(KEYS)} keys match {provenance}")
    print(row("key", f"{'md5':<32}", "bytes"))
    for key in KEYS:
        data = expected[key]
        print(row(key, f"{md5(data):<32}", f"{len(data)} bytes"))
    if not (recorded_commit and commit):
        # Not a finding — but not a silent pass either: say which of the three records was not
        # compared. On stdout, because stderr is reserved for findings (a caller reads the exit
        # code and this line together, and `2>/dev/null` must not hide a partial verdict).
        print(
            f"  note: the header's commit was NOT compared "
            f"(header records {recorded_commit or 'nothing'}, source is "
            f"{commit or 'not resolved — the --source path cannot check it'})"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
