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
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys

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
        # The upstream clone is external to this repo, so a missing one is not a
        # failure — CI and fresh checkouts simply cannot run the comparison.
        # Reported loudly rather than silently: a skipped check must never look
        # like a passed one.
        print(
            f"SKIP: no uklans/cache-domains clone at {upstream_dir} — "
            f"cannot verify the lancache zone list against upstream"
        )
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
    with open(corefile) as fh:
        match = ZONE_RE.search(fh.read())
    if not match:
        sys.exit(f"error: could not find the lancache zone line in {corefile}")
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
        return 0
    mine = current(args.corefile)

    missing = sorted(set(upstream) - set(mine))
    extra = sorted(set(mine) - set(upstream))
    if not missing and not extra:
        print(
            f"OK: {len(mine)} zones match upstream "
            f"(services: {', '.join(sorted(ENABLED_SERVICES))}; {args.upstream})"
        )
        return 0

    print(
        f"DRIFT: corefile {len(mine)} zones, upstream "
        f"{len(upstream)} for {', '.join(sorted(ENABLED_SERVICES))}"
    )
    for z in missing:
        print(f"  upstream only: {z}")
    for z in extra:
        print(f"  corefile only: {z}")

    if not args.write:
        print("\nre-run with --write to regenerate")
        return 1

    with open(args.corefile) as fh:
        text = fh.read()
    match = ZONE_RE.search(text)
    # Zones are sorted and space-separated on one line: the Caddyfile parser
    # rejects line-wrapped server-block zone labels (verified 1.8.2), so this
    # must stay a single line even when the scope grows.
    replacement = match.group(1) + match.group(2) + " ".join(upstream) + match.group(4)
    with open(args.corefile, "w") as fh:
        fh.write(text[: match.start()] + replacement + text[match.end() :])
    print(f"\nwrote {len(upstream)} zones to {args.corefile}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
