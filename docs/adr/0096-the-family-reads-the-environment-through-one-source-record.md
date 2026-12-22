---
# The family reads the environment through one Source record

Status: Accepted (2026-12-22). It defines one term in `CONTEXT.md`: **Source**. It reads the
**Outcome** entry, whose report half is unchanged, and it implements
[#44](https://github.com/2017fighting/home-ops/issues/44) — the architecture review's candidate 1,
carried through a grilling that moved the subject from the family's CLI half to its read half. It
needs no other ADR superseded: the report contract (`Outcome`, `emit`, `run_cli`) stands exactly as
#450 left it.

## The problem

`Outcome` had been one deep module since #450, and `auditharness.SharedContract` already proved its
contract per member with byte-parity goldens. What that suite could not reach was the other half. A
member's read — "ask the environment, and treat an absent binary, a non-zero exit or an unparseable
answer as *could not look*" — was written out **seven** times: in `clusterread`, `lookups`,
`clusterdomain`, `domain-scan`, `verify-images`, and twice inside member files. Each copy worded its
own failure, and one member (`sizing-audit`) also kept its own exception (`ReadError`), its own
translation into an exit code, and its own OK line — which `emit` prefixed a second time, so it
printed `sizing-audit: sizing-audit: OK …` with no golden to see it.

The harness's coverage stopped at the same boundary: `Member.primary` was a kubectl resource and
`run_audit` wrote kubectl/talosctl stubs, so `dataset-audit` (an appliance REST API) and
`sizing-audit` (PromQL through the apiserver proxy) each built a private `Ports` class and a private
`run()`. The family's own glossary said so, and treated it as settled: *"Joining MEMBERS means
extending the harness, which is its own change."* It was not a coverage gap someone had overlooked;
it was a shape the harness could not express.

## The decision

**D1 — The seam is the ENVIRONMENT, not the CLI.** A Source is one addressable place a check asks a
question of: the cluster API, a node, the metrics store, the appliance. Four verbs behind one
injected record (`Sources`), with `SOURCES` as the real set and a recorder in tests — the shape
`lookups.Ports` already documents, deliberately reused so the repo has one answer to "how does a
module reach the world" rather than two.

**D2 — One failure, raised.** Every verb raises `CouldNotLook` (renamed from `AuditError`, which was
a code word for the glossary's third answer), translated once by `run_cli`. The port offers no
tolerant twin: `ns-audit` needs a detail-level answer that must not fail the audit, and it tolerates
at its one call site, so tolerance stays a decision a judge makes about its own subject instead of a
shape the interface advertises. One verb answers ABSENCE instead of raising — `talosctl` returns
`None` for a path a node does not have — because a missing file is `spegel-verify`'s finding.

**D3 — The repository is not a Source.** Git's index and the tracked manifests moved to
`manifests.py`: a repo read has no environment to blame, its unparseable documents are skipped (the
lint fails the push over them), and its blank answer is a judge's `Refusal`. The parser stays lazy in
that module, so a member that reads only a cluster still loads no YAML.

**D4 — Modules are named after their terms.** `audit_common` → `outcome.py` (the answer), `sources.py`
(the question), `manifests.py` (the tree), and `pv_backing` → `pvshape.py` for the two audits that
render it. `require_yaml` moved to the module that parses.

**D5 — The port is the only substitution point; the checkout is a parameter.** `main(root=…,
reads=SOURCES)`. The per-member `main(*, kubectl=…)` kwargs, `try_kubectl=` and `load_*_audit`'s
module-global rebinding all went with it. `root` is an input rather than a Source — it is what a
member JUDGES — which made the blank-derivation case provable end to end for the first time: an empty
checkout plus a recorder whose every verb raises proves *no read happens*, where the old case proved
only that a rebound global returned `set()`.

**D6 — The harness is total for the eight members that read an environment.** A case's world is the
fixture vocabulary its member asks: `resource -> objects` (kubectl), `query -> rows`
(`Member.metrics_read`, fed to both the in-process recorder and the store's own envelope through the
stub's new `get --raw`), and the appliance's verb as one more key in the same world. `dataset-audit`
skips only the subprocess smoke case, because standing in for an HTTP appliance needs a server rather
than a binary.

## Considered options

**A `run(audit)` template** — the framing the review started from. Rejected: with one option per
member (ns reads twice and enriches, `va` answers an empty read with exit 1 on purpose, dataset has a
second read), the interface becomes a configuration for the members' differences, which is shallower
than the sequencing it hides.

**The CLI half behind one entry** — `audit(main)` translating `CouldNotLook` and owning the OK line.
Rejected as the *whole* change: it fixes the class of defect `sizing-audit` shipped, but leaves the
seven read paths and the harness gap untouched. It survives as D2's one translation, which is what
`run_cli` already was.

**A tolerant twin per source** — `kubectl` and `kubectl_try`. Rejected: one caller needs it, and the
record would carry a second slot for every source that can be unreadable.

**Keeping `AuditError`** — no churn across 13 importers. Rejected: the glossary's third answer is
"could not look", and this is the value that means it; the alias would have kept the translation
alive in prose forever.

## Consequences

- **One place decides "could not look".** `sources.py` is the only module in the family that spawns a
  process, and `scripts/tests/test_sources.py` asserts that by scanning every member by name — the
  acceptance criterion is a test, not a convention.
- **The harness covers eight of nine**, with `sizing-audit`'s clean and finding output recorded as
  goldens for the first time. `lancache-zones` stays outside it and says why: it reads no environment.
- **Two defects were found by the change, not by a review.** The double prefix is gone and its
  spelling is pinned by a case. Separately, `sizing-audit`'s window comparison divided the seven-day
  threshold by 60 while the window was already in hours, so **every container was flagged as sample
  debt, always** — found the first time a full seven-day fixture ran through the member. Both land
  here because a harness that cannot see a member cannot see its arithmetic either.
- **`sizing-audit`'s two refusals are now values**, not exceptions: an empty store answer is
  `refuse_empty`, and "requests came back with no usage series" is the member's own `Refusal`.
- **The appliance's identity moved** to `sources.py` (`TRUENAS_URL`, the key from the environment,
  the 5xx retry), so `dataset-audit` no longer holds an address and a credential path beside its
  judgement. Its 401 message still names the read before the credential (#718).
- **A future Source is one field plus an adapter**, and a member that gains a second read gets it
  from the record rather than from a new import. The cost is one module more than the family had and
  three more `validate:` stages.
