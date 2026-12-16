"""The Cluster Domain, read once from SOPS and substituted where manifests ask for it.

CONTEXT.md "Cluster Domain" (ADR-0082) is the zone every app is published under — one value,
never a literal in a manifest. In the cluster kustomize-controller does the substitution
(`postBuild.substituteFrom` in both ResourceSet templates, fed by the root Kustomization's own
decryption). This module is the LOCAL half of the same contract, and it exists because the
render pass is what every offline judge reads:

  scripts/buildroots.py --render-all   the renders `kubeconform` and `server-dry-run` judge
  mise run render <dir>                the render a contributor eyeballs

A render that still says `immich.${cluster_domain}` is not the manifest Flux applies, and it is
not even VALID: a Gateway API `hostname` may not contain `$` or `{`, so the API server refuses it
and the schema catalogs reject it. Leaving the token in would turn "no age key here" into a
false failure on every route in the repo (measured against the real CRD schema: `hostname` is
`format: hostname`, so `${...}` fails both kubeconform and the dry-run).

So substitution happens HERE, on the rendered bytes, with the same value the cluster will use:

  WITH the age key (`~/.config/sops/age/keys.txt`, chezmoi-managed)  -> the REAL domain, so a
      local render is byte-for-byte what Flux applies, minus the labels kustomize adds.
  WITHOUT it (CI, a fresh clone, a fork)                              -> FALLBACK, `example.com`.
      The renders stay valid and the pipeline keeps being judged; only the value is a
      placeholder, which is exactly the state a public checkout is in.

A SKIP MUST NOT READ AS A VERDICT. When the key is absent this prints one line to stderr naming
the fallback and why (the `server-dry-run.py` contract, #488): a reader who sees `example.com` in
a render must be able to tell it apart from a repo that really uses that zone. The one thing this
module must never do is leave `${...}` in the output.

WHY NOT `envsubst`: it substitutes EVERY `${NAME}` it meets, including the ones apps own —
dynacat's `${AUTH_SECRET_KEY}` and `${OIDC_CLIENT_SECRET}`, openlist's `sed 's|__JWT_SECRET__|'`
shell — and it would blank them. The contract here is the same one Flux implements in its
non-strict shape: only keys the ConfigMap actually declares are substituted. Flux itself runs
STRICT (kustomize-controller v1.9.6 fails a build on an undefined variable, ADR-0082), so this
module can be the lenient side without breaking a render — a token it meets and the ConfigMap does
not declare is exactly the case a cluster build rejects.
"""

from __future__ import annotations

import functools
import json
import pathlib
import re
import shutil
import subprocess
import sys

# The one declaration, in the one file the root sync decrypts (ADR-0082 D2). Tracked as a
# *.sops.yaml so check 21's recipient rule covers it and the lefthook formatter leaves the
# ENC[...] payload's bytes alone.
SETTINGS = "clusters/home/flux-system/cluster-settings.sops.yaml"

# The key name is the placeholder: `data.cluster_domain` becomes `${cluster_domain}`.
KEY = "cluster_domain"
PLACEHOLDER = "${" + KEY + "}"

# What a checkout without the age key renders. RFC 2606 keeps it unroutable on purpose — the
# same rule that makes it safe in docs/ (ADR-0082 D4) makes it safe as a substituted value.
FALLBACK = "example.com"

# The substitution contract, spelled exactly as Flux's variable regex is not: we only need to
# find `${NAME}` tokens and look each up.
_TOKENS = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


class SettingsError(Exception):
    """The settings file exists but could not be read as a ConfigMap."""


def document(path: pathlib.Path) -> dict:
    """Decrypt a SOPS document and return it as a plain dict — the one place `sops` is invoked.

    `--output-type json` and a JSON round-trip, not YAML: the encrypted file's keys are plain
    strings and its values `ENC[...]`, so nothing here needs to parse YAML twice. A missing
    `sops` binary, a missing age key and a malformed document all land in the same place — the
    caller's fallback — because the alternative (an `OSError` out of a render pass) would turn
    "CI has no key" into a crash.
    """
    binary = shutil.which("sops")
    if binary is None:
        raise SettingsError("sops is not in PATH")
    proc = subprocess.run(
        [binary, "decrypt", "--output-type", "json", str(path)],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        # One line, not a traceback: no key, no age plugin, wrong recipient — all of them mean
        # the same thing to a render pass, and the caller names the fallback once.
        detail = (proc.stderr or "").strip().splitlines()
        raise SettingsError(detail[-1] if detail else f"sops exited {proc.returncode}")
    try:
        doc = json.loads(proc.stdout)
    except json.JSONDecodeError as err:  # pragma: no cover - sops emits JSON or nothing
        raise SettingsError(f"decrypted settings are not JSON: {err}") from err
    if not isinstance(doc, dict):
        raise SettingsError("decrypted settings are not a mapping")
    return doc


def _values_for(path: str) -> tuple[dict[str, str], str]:
    """`({KEY: value}, "")` on success, `({KEY: FALLBACK}, reason)` when the key is unavailable."""
    try:
        doc = document(pathlib.Path(path))
    except SettingsError as err:
        return {KEY: FALLBACK}, str(err)
    data = doc.get("data")
    if not isinstance(data, dict) or not isinstance(data.get(KEY), str):
        return {KEY: FALLBACK}, f"decrypted settings carry no string `data.{KEY}`"
    return data, ""


@functools.lru_cache(maxsize=8)
def _values_for(path: str) -> tuple[dict[str, str], str]:
    """`({KEY: value}, "")` on success, `({KEY: FALLBACK}, reason)` when the key is unavailable."""
    try:
        doc = document(pathlib.Path(path))
    except SettingsError as err:
        return {KEY: FALLBACK}, str(err)
    data = doc.get("data")
    value = data.get(KEY) if isinstance(data, dict) else None
    if value is None:
        # FLAT too: the real file is a ConfigMap (key under `data:`), but a sops document that
        # carries the key at the top level is the same value in the other shape the contract
        # suites answer with. `scripts/tfgate.py` reads both for the same reason.
        value = doc.get(KEY)
    if not isinstance(value, str):
        return {KEY: FALLBACK}, f"decrypted settings carry no string `{KEY}`"
    return {KEY: value}, ""


def values(repo_root: pathlib.Path, *, note: list[str] | None = None) -> dict[str, str]:
    """The substitution map for `repo_root` — the real Cluster Domain, or the documented fallback.

    `note`, when given, collects the one sentence explaining a fallback so the CALLER decides
    where it is printed: `buildroots.py` prints it once per pass on stderr, next to the render
    counts, and a test collects it silently instead of polluting the harness.
    """
    settings = (repo_root / SETTINGS).resolve()
    if not settings.is_file():
        if note is not None:
            note.append(f"{SETTINGS} is missing: rendering the Cluster Domain as {FALLBACK}")
        return {KEY: FALLBACK}
    mapping, reason = _values_for(str(settings))
    if reason and note is not None:
        note.append(
            f"cluster domain not decrypted ({reason}): rendering {PLACEHOLDER} as "
            f"{mapping[KEY]} — supply the age key to render the real one"
        )
    return dict(mapping)


def substitute(text: str, mapping: dict[str, str]) -> str:
    """Replace each `${NAME}` that `mapping` declares, and nothing else.

    A callback, not `str.replace` in a loop: one pass means a value that itself contained
    `${...}` could never be re-substituted, and an app's own `${AUTH_SECRET_KEY}` is left
    standing because it is not in `mapping` — `re.sub` only rewrites what the function returns
    differently.
    """

    def _one(match: re.Match[str]) -> str:
        value = mapping.get(match.group(1))
        return match.group(0) if value is None else value

    return _TOKENS.sub(_one, text)


def main(argv: list[str] | None = None) -> int:
    """`scripts/clusterdomain.py` — print the value or the placeholders, for shell callers.

    Two shell callers need the same answer and neither can import Python: the lefthook
    pre-commit scan (does a staged file contain the real domain?) and a `mise` task a
    contributor runs by hand. `--value` prints the domain, `--placeholder` the token, and a
    fallback prints its reason on stderr while still exiting 0 — the callers distinguish "no
    key" from "found something" by what they read, never by the exit code.
    """
    import argparse

    parser = argparse.ArgumentParser(prog="clusterdomain.py")
    parser.add_argument("--value", action="store_true", help="print the Cluster Domain")
    parser.add_argument("--placeholder", action="store_true", help="print ${cluster_domain}")
    parser.add_argument("--fallback", action="store_true", help="print the no-key fallback")
    parser.add_argument("--repo", default=".", help="repository root (default: cwd)")
    parser.add_argument(
        "--real",
        action="store_true",
        help="print nothing and exit 1 when the age key is absent (a caller that must not "
        "treat the fallback as the deployment's value)",
    )
    args = parser.parse_args(argv)

    if args.placeholder:
        print(PLACEHOLDER)
        return 0
    if args.fallback:
        print(FALLBACK)
        return 0
    note: list[str] = []
    mapping = values(pathlib.Path(args.repo), note=note)
    for line in note:
        print(line, file=sys.stderr)
    if args.real and note:
        return 1
    print(mapping[KEY])
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
