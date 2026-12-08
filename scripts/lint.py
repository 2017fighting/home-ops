"""Consistency lint: the repo's seams, cross-checked (CONTEXT.md vocabulary).

This file is the CLI and nothing else: read the repository into a snapshot, run
the checks in order, print the report, exit. The two things it used to hold —
seventeen module-scope loops that each read their own files, and a report block
at the bottom of a 2 373-line file — are now `scripts/lintrepo.py` (the
snapshot, the scope and the report contract) over `scripts/reporead.py` (the
git index itself: `git ls-files`, `git show` and ResourceSet rows, shared with
the build-root renderer and the audits that read the tree but are not the lint),
and `scripts/checks/` (the invariants, each a function of one snapshot). Beside
them sits `scripts/tfread.py`, the HCL reader the two Terraform-reading checks
share: it takes text and answers a value or a reason, so no check parses HCL
itself.
(`scripts/cfmodel.py` sat above it from #404 until ADR-0051: the **Cloudflare
Model**, which read the `locals.tf` derivation into what each Cloudflare surface
enforced. The derivation it modelled is one row field now, and the model went with
the three surfaces it compared.)

WHERE THE CHECKS ARE. The `checks/` package holds one function per invariant, and a
`Check(name, number, fn)` record for each in `checks.ORDER` (#410): the number is
the one CONTEXT.md, the manifests and several ADRs already write by hand
(`check 4b`, `check 13`), so a citation is readable from the code rather than
living only in a comment header. Check 15 retired with its subject (#228,
ADR-0026) and the number is deliberately not reused — the docs reference it, and
`Check.number` is a citation key, not a position. 18 retired the same way (it was
the Gate Class's Cloudflare half, #333; ADR-0051 removed the derivation it
compared), and its replacement `public_surface` declares no number, like the Gate
Class's five. The identities are not ADDRESSABLE yet: this file reads no `sys.argv`,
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

Stdlib + PyYAML only — the same dependency posture as the add-app skill's verify
step (kislyuk yq chokes on multi-doc; python yaml is the repo-blessed parser).
pyyaml comes from the repository's ONE project environment: `pyproject.toml` declares
it, `uv.lock` pins it, and `uv run scripts/lint.py` — what the `validate:lint` row and
validate.sh run — reads that environment. There is no install step to forget (#537).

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
    findings, counts = checks.evaluate(snap)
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
