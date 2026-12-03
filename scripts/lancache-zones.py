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
from collections.abc import Sequence
from dataclasses import dataclass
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


@dataclass(frozen=True)
class CorefileState:
    """One parsed Corefile containing the lancache zone block."""

    text: str
    span_start: int
    span_end: int
    prefix: str
    suffix: str
    zones: tuple[str, ...]

    def rewritten(self, zones: Sequence[str]) -> str:
        """Return Corefile text with the single-line lancache zone list replaced by `zones`.

        Zones stay sorted and space-separated on one line because Caddyfile rejects
        line-wrapped server-block zone labels (verified 1.8.2).
        """
        replacement = self.prefix + " ".join(zones) + self.suffix
        return self.text[: self.span_start] + replacement + self.text[self.span_end :]


def parse_corefile(text: str, *, label: str = "Corefile") -> CorefileState:
    """Parse the lancache server-block zone line out of Corefile text."""
    match = ZONE_RE.search(text)
    if not match:
        # Not a finding: nothing here says the list is wrong, only that this check cannot see it.
        raise AuditError(f"could not find the lancache zone line in {label}")
    return CorefileState(
        text=text,
        span_start=match.start(),
        span_end=match.end(),
        prefix=match.group(1) + match.group(2),
        suffix=match.group(4),
        zones=tuple(match.group(3).split()),
    )


def read_corefile(corefile: str) -> CorefileState:
    """Read and parse `corefile` once for both drift judgement and optional `--write`."""
    try:
        text = pathlib.Path(corefile).read_text(encoding="utf-8")
    except OSError as err:
        raise AuditError(f"cannot read {corefile}: {err}") from err
    return parse_corefile(text, label=corefile)


@dataclass(frozen=True)
class Assessment:
    """Pure comparison result between upstream lancache zones and Corefile zones."""

    upstream: tuple[str, ...] | None
    mine: tuple[str, ...]
    missing: tuple[str, ...]
    extra: tuple[str, ...]
    services: str
    upstream_label: str


def judge(
    upstream: Sequence[str] | None,
    mine: Sequence[str] = (),
    *,
    services: Sequence[str] = sorted(ENABLED_SERVICES),
    upstream_label: str = DEFAULT_UPSTREAM,
) -> Assessment:
    """Compare normalized upstream zones against current Corefile zones (pure, total)."""
    svc_label = ", ".join(sorted(services))
    if upstream is None:
        return Assessment(
            upstream=None,
            mine=tuple(mine),
            missing=(),
            extra=(),
            services=svc_label,
            upstream_label=upstream_label,
        )
    up_zones = tuple(upstream)
    cur_zones = tuple(mine)
    return Assessment(
        upstream=up_zones,
        mine=cur_zones,
        missing=tuple(sorted(set(up_zones) - set(cur_zones))),
        extra=tuple(sorted(set(cur_zones) - set(up_zones))),
        services=svc_label,
        upstream_label=upstream_label,
    )


def render(assessment: Assessment, *, wrote_path: str | None = None) -> Outcome:
    """Project an `Assessment` into the family's `Outcome` grammar."""
    if assessment.upstream is None:
        # Non-fatal on purpose: CI and a fresh checkout have no external clone, so this must not
        # fail a gate — but it is a SKIP on stderr, never an OK line on stdout.
        return Outcome.skip(
            f"no uklans/cache-domains clone at {assessment.upstream_label} — "
            f"cannot verify the lancache zone list against upstream"
        )
    if not assessment.missing and not assessment.extra:
        return Outcome.clean(
            f"{len(assessment.mine)} zones match upstream "
            f"(services: {assessment.services}; {assessment.upstream_label})"
        )
    if wrote_path is not None:
        return Outcome.clean(f"wrote {len(assessment.upstream)} zones to {wrote_path}")
    return Outcome.found(
        summary=f"DRIFT — corefile {len(assessment.mine)} zones, upstream {len(assessment.upstream)} for {assessment.services}",
        details=tuple(
            [f"  upstream only: {z}" for z in assessment.missing]
            + [f"  corefile only: {z}" for z in assessment.extra]
        ),
        epilogue="\n  re-run with --write to regenerate",
    )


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
        return emit(PROGRAM, render(judge(None, upstream_label=args.upstream)))

    corefile = read_corefile(args.corefile)
    assessed = judge(upstream, corefile.zones, upstream_label=args.upstream)
    if args.write and (assessed.missing or assessed.extra):
        pathlib.Path(args.corefile).write_text(corefile.rewritten(assessed.upstream or ()), encoding="utf-8")
        return emit(PROGRAM, render(assessed, wrote_path=args.corefile))
    return emit(PROGRAM, render(assessed))


if __name__ == "__main__":
    sys.exit(run_cli(PROGRAM, main))
