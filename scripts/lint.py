#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""Consistency lint: the repo's seams, cross-checked (CONTEXT.md vocabulary).

This file is the CLI and nothing else: read the repository into a snapshot, run
the checks in order, print the report, exit. The two things it used to hold —
seventeen module-scope loops that each read their own files, and a report block
at the bottom of a 2 373-line file — are now `scripts/lintrepo.py` (the reader,
the only module that touches disk or git) and `scripts/checks.py` (the
invariants, each a function of one snapshot). Beside them sits
`scripts/tfread.py`, the HCL reader the two Terraform-reading checks share: it
takes text and answers a value or a reason, so no check parses HCL itself. And
above it, since #404, `scripts/cfmodel.py` — the **Cloudflare Model**
(CONTEXT.md): the `locals.tf` derivation read into what each Cloudflare surface
enforces, per hostname, with the unreadable cases as reasons. Same contract, one
level up: text in, data out, no `Finding`, no path.

WHERE THE CHECKS ARE. `checks.py` holds one function per invariant, and a
`Check(name, number, fn)` record for each in `checks.ORDER` (#410): the number is
the one CONTEXT.md, the manifests and several ADRs already write by hand
(`check 4b`, `check 13`), so a citation is readable from the code rather than
living only in a comment header. Check 15 retired with its subject (#228,
ADR-0026) and the number is deliberately not reused — the docs reference it, and
`Check.number` is a citation key, not a position. 18 is the Gate Class's
Cloudflare half (#333, `cloudflare_sets`), which reads `terraform/cloudflare/`
and is placed last so every earlier report keeps its position (ORDER states the
reasons). The identities are not ADDRESSABLE yet: this file reads no `sys.argv`,
so a document's citation is for a human to grep, not a subcommand (a `check N`
entry point is its own ticket).

WHAT THEY JUDGE. WHAT GIT IS TRACKING — the index: the file set is `git ls-files`
intersected with the scope patterns the reader owns, so a manifest that is not
staged is invisible until `git add` (and one that IS staged is judged before any
commit exists) and an ignored path cannot reach the gate at all — which is what
makes a local pass mean the same thing as a CI pass (#330). The decision, its
rejected alternative and its consequences are stated once, in
`scripts/lintrepo.py` under "WHAT THIS GATE JUDGES"; the reader's own cases are
`SnapshotContractTest`, `ScopeMatcherTest` and `GitScopeTest` in
`scripts/tests/test_lint.py`.

Exit codes, the contract every caller of this script answers in:

  0   repo consistent — one OK line on stdout
  1   violations found — the header, then one `  [check] …` line per finding
  2   this lint could not look — `LINT ERROR: cannot read/parse …` on stderr, so
      a caller can tell "the repo is wrong" from "I could not see"

Stdlib + PyYAML only — same dependency posture as the add-app skill's verify
step (kislyuk yq chokes on multi-doc; python yaml is the repo-blessed parser).
pyyaml itself is declared in the PEP 723 header above: `uv run --script
scripts/lint.py` (validate.sh does) provisions and caches it — no pip install.

The depth is at the module interface, not in this file: `snapshot()`, `ORDER`
and `report()` are each plain, so a test reaches the same seam a caller does —
`scripts/tests/test_lint.py` asserts one check at a time over a fixture tree and
commit, pins the file-set decision in both directions, and pins the real
repository's OK line.
"""

import pathlib
import sys

import checks
import lintrepo

REPO = pathlib.Path(__file__).resolve().parents[1]


def run(root: pathlib.Path) -> tuple[str, int]:
    """The report text and the exit code for one repository."""
    snap = lintrepo.snapshot(root)
    findings: list[lintrepo.Finding] = []
    for check in checks.ORDER:
        findings.extend(check.fn(snap))
    # A shape finding is reported for files a check actually read, which is why
    # it is assembled AFTER the run (see Snapshot.shape_report).
    findings[:0] = snap.shape_report()
    counts = {
        "apps": len(snap.apps),
        # The OK line's substrate count has no findings channel of its own: the rows are read
        # with a throwaway list, so a document nobody could read counts zero rows here and
        # the substrate check's own `[substrate]` finding is what says why.
        "substrate": len(checks.substrate_rows(snap, []) or ()),
        "databases": len(checks.pg_apps(snap)),
    }
    return lintrepo.report(findings, counts)


def main() -> int:
    try:
        text, code = run(REPO)
    except lintrepo.CannotRun as err:
        print(lintrepo.error_line(err), file=sys.stderr)
        return 2
    print(text)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
