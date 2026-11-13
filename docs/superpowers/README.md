# superpowers — the retired record (frozen 2026-11-13)

**RETIRED** — frozen history. Nothing new is written here; see [ADR-0028](../adr/0028-superpowers-retired.md).

These 34 files — 16 plans and 18 specs, dated 2026-06-26 to 2026-11-02 — were written with the
superpowers spec-driven-development tooling. That workflow is gone from this repo: a design is now a
GitHub issue ([`docs/agents/issue-tracker.md`](../agents/issue-tracker.md), `/to-spec`), a decision is
an ADR (`docs/adr/`), and a domain term goes in `CONTEXT.md`. Nothing in `CLAUDE.md`, `CONTEXT.md` or
`.agents/` has named superpowers for months, so the only thing still pulling work in here was the
directory itself — and 13 of the 16 plans opened by telling an agent to run
`superpowers:subagent-driven-development`.

## Read it as history, not as instructions

- The **specs** record what was designed on that date. Their conclusions are superseded wherever a
  later ADR says so — several describe mechanisms that have since been retired (`Registry`, Workload
  Profile, `hapi-hub`, glance).
- The **plans** record how a change was executed, checkboxes and all. They are not runnable: their
  steps are done, and their vocabulary predates later ADRs.
- Each plan's first block now says so. That banner is the **one edit** the freeze allows (ADR-0028) —
  the `REQUIRED SUB-SKILL: Use superpowers:…` lines it replaced are in git history.

## What is enforced

`scripts/lint.py` check 16 (in `bash scripts/validate.sh`, therefore the pre-push hook and CI):

- `git ls-files docs/superpowers/` must equal the frozen list in the checker, **both directions**. A
  new file fails — that is the point of this directory being frozen. A removed file fails too,
  because six files outside the tree reference these paths and a deletion breaks them silently.
- This README must contain the marker line above, verbatim. A missing or gutted tombstone fails.

A deliberate change (adding a genuinely historical plan, deleting one) is an edit to the tuple in the
checker, in a commit that says why — not a new file dropped in.

## Where work goes instead

| Instead of                | Goes to                                                        |
| ------------------------- | -------------------------------------------------------------- |
| `specs/<date>-<name>.md`   | a GitHub issue (`gh issue create`, `/to-spec`)                  |
| `plans/<date>-<name>.md`   | the issue's checklist + `/to-tickets` children                  |
| anything decided          | `docs/adr/NNNN-<slug>.md`                                       |
| a new domain term         | `CONTEXT.md`                                                    |
