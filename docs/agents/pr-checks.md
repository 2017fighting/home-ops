# PR checks, merge bar and review

The gate a pull request has to pass here, and the same policy the swarm's agents follow when they open one against this repo.

## Before you push

- `bash scripts/validate.sh` — the whole test surface: the render, kubeconform, the consistency lint (`scripts/lint.py`), the contract suites and the `validate:checks` stage list (README › [Testing](../../README.md#testing) has the long version). It is the script the Validate workflow and the pre-push hook run, so a local pass and green CI mean the same thing.
- `oxfmt --check .` tree-wide — CI only. The pre-commit hook formats the files you staged; this is the pass that catches the file the hook never saw. Fix with `oxfmt --write .`.
- `actionlint` and `zizmor --offline .github/workflows` — only when the diff touches `.github/workflows/`. Both exit 3 on zero inputs, so neither says anything about a diff with no workflow file in it.
- Conventional Commits via `cog verify` (the commit-msg hook runs it), and the PR title has to be one too: it becomes the squash subject on `main`, which is the line `git log` keeps.
- Hooks stay on. No `--no-verify` and no `LEFTHOOK=0` — a failing hook is a finding, not an obstacle. A clone that never ran `mise install` has none to fail: `validate.sh` refuses on it since 2026-12-19 (`lefthook hooks are not installed in this clone`), because two commits reached `main` that way with only CI's `validate` behind them.
- The PR body states which of these ran, with the output.

## Before merge

- **Validate green on the PR head commit.** Merging over a red check is how `main` stayed red for 18 hours on 2026-12-07: #568 merged with a failing check and every Renovate automerge branch behind it stalled. A red `main` comes before any other merge. Nothing pushes that red-main alert today — it was ntfy's, and ADR-0074 retires ntfy until #662 wires a Slack webhook.
- **Every check that applies to the diff ran on the pushed head**, and the PR body says so. Re-run `validate.sh` after any push that changes a manifest.
- **At least one human approval on the head commit.** An agent approval does not merge. `main`'s branch protection asks for zero (it requires a PR and the `validate` check; the bar above is the review policy, the protection is the floor — the gap is deliberate, see ADR-0093's cutover record).
- **One logical change.** A bundled unrelated fix goes back to the author.
- **No plaintext secret in the diff.** A `*.sops.yaml` file appears only for a rotation or an addition.
- **A change to what a workload connects to — DSN, Service name, image, storage — carries its cutover step in the same PR.** The merge is the apply, so the quiesce or the snapshot is written down before the merge, not after it (`docs/storage-snapshots.md` › "The cutover is a merge").
- **Manual cluster steps the merge cannot perform** — `kubectl delete pvc` / `pv` for a substrate row removal, `mise run tf-apply` for Terraform — are listed in the body as post-merge work, with the exact commands.

GitHub's auto-merge is on for this repo (`platformAutomerge: true` since 2026-12-19 — the repository is public, and the free plan's refusal was about private ones), `main` requires the `validate` check, and the `automerge: true` rules in `renovate.json5` (toolchain, mise-action, magpie's digest) are merged by GitHub when that check turns green. Everything else — including every major and the minor/patch group — **a human merges; an agent approval does not merge.** Renovate's PRs and its Dependency Dashboard are authored as `app/renovate` (the Mend app), not `renovate[bot]` — a filter on the wrong login sees nothing.

## Reviewing

- Start from `CLAUDE.md`, then `CONTEXT.md` for the terms the diff uses. A diff that invents a term, or contradicts an ADR in `docs/adr/`, is a spec finding and not a style one.
- Check reachability, not presence. Flux renders a manifest only when it sits under a plain root `apps/<app>/`, or is a row in `clusters/home/app-registry.yaml` (or `hardlink-substrate.yaml` for the shared media mount). A correct file in the wrong place blocks.
- Every measurement, date and ADR number the diff adds must trace to the command or ADR that produced it. A body claiming "validated" without the output counts as unvalidated.
- Secrets are the highest-risk surface. An app reads the reflector-mirrored `<app>-role-password` Secret and never copies the cnpg password into an app-local SOPS file (Role-Password Mirror, `CONTEXT.md`).
- Shape: `scripts/lint.py` check 20 enforces top-level and `metadata` key order. Per-kind field order is modelled by no check, so mirror a neighbouring file in the same directory; yamllint enforces the leading `---`.
- Ask for the number behind a performance or behaviour claim — ADR-0058 for the validate pass, ADR-0007 for the formatter, ADR-0011 for Terraform.
- Render before you approve. Run `bash scripts/validate.sh` on the branch whenever manifests change; reviewer time is cheaper than a red `main` stalling Renovate.
- After 3 rounds with blocking findings still open, ask for a rethink of the approach instead of a fourth list.

## Where these come from

`scripts/validate.sh` and the `validate:checks` stage list in `.mise/config.toml` are the test surface; `lefthook.yml` and `.github/workflows/validate.yml` are where it is invoked. ADR-0007 owns the formatter and the local-only checks, ADR-0011 the Terraform gate, ADR-0058 the shape and cost of the pass.
