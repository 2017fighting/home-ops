# superpowers retired: the SDD record is frozen, and nothing new is written into it

Status: **Accepted** (2026-11-13) and implemented the same day. Issue #234. **Superseded by [ADR-0087](0087-superpowers-deleted-not-frozen.md) (2026-12-16): the record was deleted rather than kept frozen, and check 16 narrowed from a frozen path list to a shape assertion (`docs/**/plans|specs`, and this tree's own path).** Supersedes nothing — no ADR
ever established `docs/superpowers/`, it accumulated — and no ADR is superseded by it: ADR-0023 and ADR-0026
already treat the tree as history ("the `docs/superpowers/` record must keep saying it", ADR-0026 D6 — that
sentence now reads through ADR-0087's amendment on ADR-0026).

## The problem

`docs/superpowers/` holds 34 files — 16 plans and 18 specs, dated 2026-06-26 to 2026-11-02 — written by
the superpowers spec-driven-development tooling. The workflow they served is gone: a design is a GitHub
issue ([`docs/agents/issue-tracker.md`](../agents/issue-tracker.md), `/to-spec`), a decision is an ADR,
a domain term goes in `CONTEXT.md`. Nothing in `CLAUDE.md`, `CONTEXT.md`, `README.md` or `.agents/` had
named superpowers for months.

So the only thing left pulling work into the directory was the directory, and it pulled in two ways:

- **A live instruction.** 13 of the 16 plans open with `REQUIRED SUB-SKILL: Use
  superpowers:subagent-driven-development (recommended) or superpowers:executing-plans`. An agent sent
  to a plan was told to run software the operator no longer has.
- **A false convention.** `docs/superpowers/specs/<date>-<name>-design.md` reads as this repo's way of
  recording a design. A fresh spec written "where the others live" would land beside those looking
  equally current, and nothing in the repo would object.

The cost is not the 34 files — they are a useful record, and six files outside the tree reference them
by path (`clusters/home/app-registry.yaml`, `clusters/home/hardlink-substrate.yaml`,
`infrastructure/sources/cilium.yaml`, `renovate.json5`, `docs/research/dscp-egress/03-hath-and-platform.md`,
ADR-0026's body). The cost is that the *next* file would look like the obvious place to put it.

## The decision

Freeze the tree as a read-only record, and make "no new content" mechanical rather than advisory.

- **Freeze in place — not moved, not deleted.** `docs/superpowers/` keeps every path, so all six inbound
  references (and the 17 internal plan↔spec links) stay valid and ADR-0026's body needs no edit. A
  tombstone at `docs/superpowers/README.md` states what the tree is, how to read it, and where work goes
  instead.
- **A gate.** `scripts/lint.py` check 16 asserts that `git ls-files docs/superpowers/` equals a frozen
  path list **in both directions**: an addition fails (the freeze) and a deletion fails (it breaks the
  inbound references silently — the exact set is the cheaper of the two honest options). It also asserts
  the tombstone's marker line verbatim, so deleting or gutting the tombstone fails too. It runs inside
  `bash scripts/validate.sh`, so it lands in the pre-push hook and CI with no new wiring, and it lives
  beside the retired-registry tombstone (check 15) as the second member of one family: a retired thing
  is given a place it cannot grow from and an assertion that it has not.
- **One edit inside the record.** The 13 `REQUIRED SUB-SKILL` lines become a retired banner pointing at
  the tombstone; the rest of every plan is byte-identical. "Frozen" means *no new design content*, not
  "preserve an instruction to run retired software" — the originals stay in git, and saying so here is
  what keeps the gate from being read as a claim nobody edited anything.
- **The rule is stated up front**, where an agent decides where to write: `CLAUDE.md` (Agent skills),
  `docs/agents/domain.md` (file structure) and `README.md` (Design record), each pointing at ADR-0028.
- **The ignore entries stay.** `.gitignore` keeps ignoring `.superpowers/` (the tool's scratch dir) and
  `.oxfmtrc.json` keeps it in `ignorePatterns` — they must agree, or a formatting pass would walk a
  directory git cannot see. The `.gitignore` comment carries the explanation (JSON takes no comments):
  the tool is retired, and the ignore is what keeps a stray scratch directory from ever being
  committed.

## Alternatives rejected

- **Move to `docs/archive/superpowers/`** — a stronger "this is dead" signal, at the cost of rewriting 17
  internal and 6 external references, ADR-0026's body included. It also buys no safety the gate does not
  already provide: what stops the next file is the check, not the directory's name.
- **Delete the tree** — the strongest signal and git history would keep the content, but six files would
  point into nothing and ADR-0026's own sentence ("the record must keep saying it") would need rewriting
  to remain true. Deleting a record to prevent additions is the more destructive way to solve a naming
  problem.
- **Prose only: tombstone + a `CLAUDE.md` line, no check** — an instruction that cannot fail a push is not
  a guardrail in this repo (check 15's precedent). It also depends on an agent reading the tombstone
  before opening a plan, which is exactly what an agent in a hurry does not do.
- **`.gitignore` the path instead of gating it** — new files could not be staged, but tracked files stay
  tracked, git-based checks can no longer see into the directory, and the tree keeps looking like an
  active working directory.
- **A replacement design-doc tree (`docs/specs/`)** — creating a new home for designs in the same change
  that retires one is how the same problem recurs. Specs are issues; that decision already exists in
  `docs/agents/issue-tracker.md` and needs no directory.

## Consequences

- Adding or removing a file under `docs/superpowers/` now fails `bash scripts/validate.sh`, the pre-push
  hook and CI with a named error naming both ADR-0028 and the file. Changing the record deliberately is
  an edit to the tuple in `scripts/lint.py`, in a commit that says why.
- The record stays browsable and keeps every link it had. The registry retirement's tombstone (check 15)
  and this one are checked independently and neither can be satisfied by the other.
- Nothing under `docs/superpowers/` is a current statement about this cluster. Where a plan and an ADR
  disagree, the ADR wins; where a spec names a mechanism that no longer exists, `CONTEXT.md`'s
  `_Avoid_` notes name the retired word.
