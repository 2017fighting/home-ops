#!/usr/bin/env python3
"""Regenerate the lancache zone list in the Cluster DNS Corefile from upstream.

ADR-0005 calls the zone list "a regenerated artifact, not curated". This is the
regeneration, and it doubles as the drift check that was missing when the list
silently fell behind upstream for ~2 weeks (egs-cloudfront-chunks
.epicgamescdn.com, added upstream 2026-09-07, was absent until 2026-09-21).

SCOPE (2026-09-24): the cache serves **Steam downloads only**, so this artifact
is regenerated from the `steam` service of cache_domains.json alone
(steam.txt = `lancache.steamcontent.com`), not from all 113 upstream zones. It
is therefore one curated choice (which services) plus a regenerated list (that
service's zones). Widening the scope means adding a name to ENABLED_SERVICES
here AND to `lancacheZones` in mihomo-headless-worker/src/data.ts — the two are
the same list in two repos.

Normalization is exactly ADR-0005's regen steps — keep the three in sync:
  1. every line of every domain_files entry of an enabled service in
     cache_domains.json
  2. skip test.txt (canary/litmus hosts, not real zones)
  3. strip the leading `*.` — upstream means "the zone", which is what mihomo's
     `+.X` and this Corefile's server-block zone list both express
  4. dedupe
  5. drop entries that are subzones of another listed entry (the parent's zone
     block already answers them, here and in mihomo)

Usage:
  scripts/lancache-zones.py [--write] [--upstream DIR]

Without --write it only reports drift and exits 1 if the Corefile differs from
upstream. Stdlib only.

ANSWERS THROUGH THE FAMILY'S `Outcome` (2026-12-02): Clean on a match, Found on drift,
Skipped when there is no upstream clone to compare against, and CouldNotLook when the
Corefile's zone line cannot be found — that case used to exit 1, the same code real drift
exits, and the skip used to print on stdout, where a caller reading one line cannot tell it
from a pass.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import sys

from audit_common import AuditError, Outcome, emit, run_cli

PROGRAM = "lancache-zones"

# The zone line sits immediately before the `:53 {` that opens the lancache
# server block.
ZONE_RE = re.compile(
    r"(# lancache: all queries under these zones.*?\n)(\s*)(.*?)(:53 \{)",
    re.S,
)

# Services from cache_domains.json whose zones this cache actually serves. Steam
# only (2026-09-24): the cache disk and bandwidth are for Steam game downloads.
# Adding a service here is a deliberate scope change, not a regen — mirror it in
# mihomo-headless-worker src/data.ts `lancacheZones`.
ENABLED_SERVICES = {"steam"}

DEFAULT_UPSTREAM = os.environ.get("CACHE_DOMAINS_DIR", "/root/clone/cache-domains")


def normalize(upstream_dir: str) -> list[str] | None:
    """Return the normalized zone list for ENABLED_SERVICES, sorted.

    Returns None when the upstream clone is absent (nothing to compare).
    """
    manifest = os.path.join(upstream_dir, "cache_domains.json")
    if not os.path.exists(manifest):
        # The upstream clone is external to this repo, so a missing one is not a failure — CI and
        # fresh checkouts simply cannot run the comparison. Answered as `None` and turned into an
        # `Outcome.skip` by main(): this function reads, it does not report, and a skip printed
        # HERE used to land on stdout, where a caller reading one line cannot tell it from a pass.
        return None
    with open(manifest) as fh:
        domains = json.load(fh)["cache_domains"]

    raw: list[str] = []
    for domain in domains:
        if domain["name"] not in ENABLED_SERVICES:  # scope: see ENABLED_SERVICES
            continue
        for name in domain["domain_files"]:
            if name == "test.txt":  # step 2
                continue
            with open(os.path.join(upstream_dir, name)) as fh:
                for line in fh:
                    line = line.strip()
                    if line and not line.startswith("#"):
                        raw.append(line)

    stripped = {e[2:] if e.startswith("*.") else e for e in raw}  # steps 3-4
    final = [
        z
        for z in stripped
        if not any(z != o and z.endswith("." + o) for o in stripped)  # step 5
    ]
    return sorted(final)


def current(corefile: str) -> list[str]:
    """The zones the Corefile serves today, or a refusal if its zone line cannot be read."""
    try:
        with open(corefile) as fh:
            text = fh.read()
    except OSError as err:
        raise AuditError(f"cannot read {corefile}: {err}") from err
    match = ZONE_RE.search(text)
    if not match:
        # Not a finding: nothing here says the list is wrong, only that this check cannot see it.
        raise AuditError(f"could not find the lancache zone line in {corefile}")
    return match.group(3).split()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", help="rewrite the Corefile")
    parser.add_argument("--upstream", default=DEFAULT_UPSTREAM, help="path to the clone")
    parser.add_argument(
        "--corefile",
        default=os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "infrastructure/dns/configmap-corefile.yaml",
        ),
    )
    args = parser.parse_args()

    upstream = normalize(args.upstream)
    if upstream is None:
        # Non-fatal on purpose: CI and a fresh checkout have no external clone, so this must not
        # fail a gate — but it is a SKIP on stderr, never an OK line on stdout.
        return emit(
            PROGRAM,
            Outcome.skip(
                f"no uklans/cache-domains clone at {args.upstream} — "
                f"cannot verify the lancache zone list against upstream"
            ),
        )
    mine = current(args.corefile)
    services = ", ".join(sorted(ENABLED_SERVICES))

    missing = sorted(set(upstream) - set(mine))
    extra = sorted(set(mine) - set(upstream))
    if not missing and not extra:
        return emit(
            PROGRAM,
            Outcome.clean(f"{len(mine)} zones match upstream (services: {services}; {args.upstream})"),
        )

    if not args.write:
        return emit(
            PROGRAM,
            Outcome.found(
                summary=f"DRIFT — corefile {len(mine)} zones, upstream {len(upstream)} for {services}",
                details=tuple(
                    [f"  upstream only: {z}" for z in missing]
                    + [f"  corefile only: {z}" for z in extra]
                ),
                epilogue="\n  re-run with --write to regenerate",
            ),
        )

    text = pathlib.Path(args.corefile).read_text()
    match = ZONE_RE.search(text)
    # Zones are sorted and space-separated on one line: the Caddyfile parser rejects line-wrapped
    # server-block zone labels (verified 1.8.2), so this must stay a single line even when the
    # scope grows.
    replacement = match.group(1) + match.group(2) + " ".join(upstream) + match.group(4)
    pathlib.Path(args.corefile).write_text(text[: match.start()] + replacement + text[match.end() :])
    return emit(PROGRAM, Outcome.clean(f"wrote {len(upstream)} zones to {args.corefile}"))


if __name__ == "__main__":
    sys.exit(run_cli(PROGRAM, main))
