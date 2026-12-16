# Domain Docs

How the engineering skills should consume this repo's domain documentation when exploring the codebase.

## Before exploring, read these

- **`CONTEXT.md`** at the repo root, or
- **`CONTEXT-MAP.md`** at the repo root if it exists — it points at one `CONTEXT.md` per context. Read each one relevant to the topic.
- **`docs/adr/`** — read ADRs that touch the area you're about to work in. In multi-context repos, also check `src/<context>/docs/adr/` for context-scoped decisions.

If any of these files don't exist, **proceed silently**. Don't flag their absence; don't suggest creating them upfront. The `/domain-modeling` skill (reached via `/grill-with-docs` and `/improve-codebase-architecture`) creates them lazily when terms or decisions actually get resolved.

## File structure

This is a **single-context** repo:

```
/
├── CONTEXT.md                  ← glossary + the Rebuild design language
├── docs/
│   ├── adr/                    ← numbered ADRs, system-wide decisions
│   ├── agents/                 ← this skill-set's per-repo config
│   └── *.md                    ← single-topic runbooks (gpu, hypervisor, storage snapshots,
│                                  talos/k8s upgrades)
├── apps/<namespace>/           ← self-hosted apps, one dir per app
├── infrastructure/<component>/ ← cluster infra, one dir per component
├── clusters/<name>/            ← Flux root sync + App Registry + infra pivot
└── terraform/                  ← PVE + Talos provisioning
```

**There is no design-doc tree, and one must not be created.** A design is a GitHub issue
(`docs/agents/issue-tracker.md`), a decision is `docs/adr/`, a domain term is `CONTEXT.md`.
`scripts/lint.py` check 16 fails any tracked `docs/**/plans/` or `docs/**/specs/` path — and the retired
`docs/superpowers/` tree by name — so a dated `…-design.md` has nowhere to land. The SDD record that used
to sit there was deleted in ADR-0087 (`git log --diff-filter=D -- docs/superpowers` is what is left of it).

There is no application code here — manifests are the product. An "implementation" you're looking for is a directory under `apps/` or `infrastructure/`, and the decision that shaped it is usually an ADR.

The tree is k8s-only again: the registry's non-k8s declaration directory left with #226 (ADR-0026), and `scripts/tn-api.py` — the TrueNAS middleware client that was the retired appliance app's lever through the removal window — left with that app in #228.

## Use the glossary's vocabulary

When your output names a domain concept (in an issue title, a refactor proposal, a hypothesis, a test name), use the term as defined in `CONTEXT.md`. Don't drift to synonyms the glossary explicitly avoids.

This repo's glossary is unusually strict — it names its banned synonyms inline (_Avoid_: "server"/"agent", "k3s refactoring", "node type"). Treat those _Avoid_ lists as binding when writing tickets and specs.

If the concept you need isn't in the glossary yet, that's a signal — either you're inventing language the project doesn't use (reconsider) or there's a real gap (note it for `/domain-modeling`).

## Flag ADR conflicts

If your output contradicts an existing ADR, surface it explicitly rather than silently overriding:

> _Contradicts ADR-0007 (oxfmt replaces prettier) — but worth reopening because…_
