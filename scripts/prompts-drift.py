#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""Detect drift between the deployed prompts ConfigMap and its source repository (#132).

`apps/remote-agent/prompts-configmap.yaml` holds the five ADR-0004 prompt keys, COPIED VERBATIM
from `prompts/` in github.com/2017fighting/remote-agent at the tag pinned in
`apps/remote-agent/helmrelease.yaml`. Its header records the md5 of each source file and the
source commit — and until this script existed, nothing compared them: home-ops has no build
step, and `scripts/validate.sh` is offline by design. A silent divergence changes what every
agent run does, because prompt text is a job input, not documentation.

WHY NOT GENERATE THE CONFIGMAP FROM THE SOURCE: the prompt text must stay reviewable in git, and
a generated file that changes underneath a reviewer is the opposite of that. This keeps the copy
honest without making it derived.

THE COMPARISON IS BYTE FOR BYTE, and that is the whole difficulty. The ConfigMap value is a YAML
literal block, so the parsed string carries a trailing newline that the raw file also carries —
they match today, and a check that stripped whitespace would keep passing on the day they stop
matching. So: exact bytes, and the byte count is printed beside every digest, in the same shape
the header table already uses.

THE PIN IS THE SINGLE TAG TRUTH (helmrelease.yaml: `image.tag`), and it is honoured rather than
assumed: a pin that is not a tag the source can be checked out at — a sha, or a tag that was
deleted or moved — is exit 2 with the reason, never a pass. "No drift found" must never mean
"nothing was looked at".

Usage:
  scripts/prompts-drift.py                    # clone the pinned tag and compare (needs a token)
  scripts/prompts-drift.py --source DIR       # compare against an existing checkout (offline)
  scripts/prompts-drift.py --configmap FILE   # compare a different copy (tests, re-syncs)

Exit: 0 match (five md5s + byte counts on stdout) — 1 drift (each differing key with BOTH
      md5s and byte counts on stderr) — 2 cannot check (the pin is not a checkoutable tag, the
      token is absent, a source file is missing, git failed).

Env: REMOTE_AGENT_READ_TOKEN — read access to the (private) source repo. Only needed when this
     script does the cloning; `--source` needs nothing.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile

import yaml

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

DEFAULT_CONFIGMAP = os.path.join(REPO, "apps/remote-agent/prompts-configmap.yaml")
DEFAULT_HELMRELEASE = os.path.join(REPO, "apps/remote-agent/helmrelease.yaml")
DEFAULT_SOURCE = "https://github.com/2017fighting/remote-agent.git"

# The key face is fixed by ADR-0004: `_common` is concatenated first, then the role template.
# Listed here rather than derived from either side, so a key that goes MISSING from both is
# still a finding — a comparison that only walks the intersection cannot notice that.
KEYS = ("_common", "implement-spec", "implement-ticket", "review-spec", "review-standards")

PROMPTS_DIR = "prompts"


def report(text: str) -> None:
    print(f"prompts-drift: {text}", file=sys.stderr)


def die(msg: str) -> None:
    """Report that this check could not look, and exit 2.

    The single place exit 2 is produced, so "cannot check" cannot drift into "found drift" —
    the same three-code contract the cluster audits answer in (scripts/audit_common.py).
    """
    report(msg)
    sys.exit(2)


def md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def load(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            return yaml.safe_load(fh)
    except FileNotFoundError:
        die(f"no such file: {path}")
    except (OSError, yaml.YAMLError) as e:
        die(f"cannot read {path}: {e}")
    return {}  # unreachable; die() exits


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


def configmap_values(path: str) -> dict[str, bytes]:
    """The ConfigMap's `data`, as the bytes a Job actually reads."""
    doc = load(path)
    data = doc.get("data") if isinstance(doc, dict) else None
    if not isinstance(data, dict):
        die(f"{path}: no data: map — not a prompts ConfigMap")
    return {str(k): str(v).encode() for k, v in data.items()}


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

    The pin is an IMAGE tag (`spec...image.tag`), and the source publishes git tags as `v*`
    (its CI: `tags: ["v*"]` + `type=semver,pattern={{version}}`), so `0.1.0` ships as git tag
    `v0.1.0`. Both forms are tried, the literal one first, and the resolved ref is printed — the
    convention is made visible rather than assumed.
    """
    return [tag] if tag.startswith("v") else [tag, f"v{tag}"]


def clone_at_ref(url: str, tag: str) -> tuple[str, str, str]:
    """Check out the first candidate ref that exists; return (workdir, checkout, commit).

    The checkout is `workdir/repo` rather than the temp dir itself because git refuses to clone
    into a non-empty directory and the askpass helper lives beside it (a real failure caught
    here, not in CI).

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
            return workdir, dest, f"{ref} = {head.stdout.strip()}"
        shutil.rmtree(dest, ignore_errors=True)

    shutil.rmtree(workdir, ignore_errors=True)
    detail = proc.stderr.strip().splitlines()[-1] if proc.stderr.strip() else "no stderr"
    die(
        f"cannot check out pin {tag!r} from {url} — tried git ref(s): {', '.join(tried)} ({detail})\n"
        f"    The pin must be a tag that exists in the source repo, as the docker tag or with the "
        f"source's `v` prefix. A sha, or a tag that was deleted or force-moved, cannot be "
        f"compared — fix the pin in apps/remote-agent/helmrelease.yaml, or publish the tag."
    )


def head_of(checkout: str) -> str:
    """The commit a `--source` checkout is on, so a passing run records what it proved."""
    proc = subprocess.run(
        ["git", "-C", checkout, "rev-parse", "HEAD"], capture_output=True, text=True, check=False
    )
    return proc.stdout.strip() if proc.returncode == 0 else "unknown"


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
    deployed = configmap_values(args.configmap)

    if args.source:
        checkout, cleanup, commit = args.source, "", head_of(args.source)
        # Say what was actually compared. A checkout a human points at may be any commit, so this
        # run proves the copy matches THAT tree — not that the deployed pin resolves to it.
        provenance = f"{args.source} ({commit}); pin {tag} not verified — use the clone path to check the pin"
    else:
        workdir, checkout, resolved = clone_at_ref(args.url, tag)
        cleanup = workdir
        provenance = f"{args.url} at {tag} (git {resolved})"
    try:
        expected = source_values(checkout)
    finally:
        if cleanup:
            shutil.rmtree(cleanup, ignore_errors=True)

    findings: list[str] = []
    for key in KEYS:
        want, got = expected[key], deployed.get(key)
        if got is None:
            findings.append(f"  {key:<18} missing from the ConfigMap   source {md5(want)} {len(want)} bytes")
        elif got != want:
            findings.append(
                f"  {key:<18} DRIFT  ConfigMap {md5(got)} {len(got)} bytes"
                f"  ≠  source {md5(want)} {len(want)} bytes"
            )
    for key in sorted(set(deployed) - set(KEYS)):
        got = deployed[key]
        findings.append(
            f"  {key:<18} not in the source's five-key face  ConfigMap {md5(got)} {len(got)} bytes"
        )

    if findings:
        report(f"DRIFT between {os.path.relpath(args.configmap)} and {args.url} at {tag}:")
        for line in findings:
            print(line, file=sys.stderr)
        report(
            f"fix: copy the source file(s) over the ConfigMap's data keys, then update the md5/bytes "
            f"table in {os.path.relpath(args.configmap)}'s header"
        )
        return 1

    # A passing run is evidence, not silence: the same table the ConfigMap's header records.
    print(f"prompts-drift: OK — {len(KEYS)} keys match {provenance}")
    print(f"  {'key':<18} {'md5':<34} bytes")
    for key in KEYS:
        data = expected[key]
        print(f"  {key:<18} {md5(data):<34} {len(data)} bytes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
