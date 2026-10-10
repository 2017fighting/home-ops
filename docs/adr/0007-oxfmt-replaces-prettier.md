# oxfmt replaces prettier; mise + lefthook own the local toolchain

Status: Accepted (2026-09-09)

The repo's formatter was prettier, run by a 80-line `.githooks/pre-commit` shell script that hunted for the prettier binary across three hardcoded paths. Worse, `core.hooksPath` was never set, so the hook — and the CLAUDE.md claim that it "enforces" formatting — was dead. Tool versions had drifted too: local kustomize 5.4.3 / kubeconform dev-build vs CI's pinned 5.7.1 / 0.6.7. This ADR records the replacement: **mise** pins the whole toolchain (`.mise/config.toml`), **lefthook** runs the hooks (local `lefthook.yml`), **oxfmt** formats YAML/JSON/JSON5 (`.oxfmtrc.json`).

## Considered Options

- **oxfmt via lefthook + mise (chosen)** — Rust formatter, ~7ms for 285 files; declarative hooks with glob-matched jobs; `mise install` on a fresh clone yields every binary the hooks need. oxfmt config was migrated from `.prettierrc.yaml` via `oxfmt --migrate=prettier`, keeping `printWidth: 120` and the `.prettierignore` patterns, so the repo-wide reformat churned **2 files / 6 deleted blank lines** — style continuity by construction.
- **Keep prettier, only migrate the hook runner** — zero reformat, inherits the verified SOPS safety. Rejected: prettier (node, ~1s/file) buys nothing oxfmt doesn't, and the verified-equivalence experiment below showed oxfmt is equally safe on SOPS files, removing the only real risk of switching.
- **Adopt `home-operations/.github` `lefthook.common.toml` wholesale (remote extends)** — rejected: its yaml/just/go/rust/actionlint/zizmor job surface would drag in tools this repo doesn't otherwise use, and `ref = "main"` means upstream hook changes land silently. We copied the *shape* into a self-contained `lefthook.yml` instead. (The actionlint/shellcheck/zizmor lint jobs were adopted deliberately — catch workflow problems pre-commit, not post-push.)
- **lefthook `mise-lock` job + committed lockfile** — rejected: Renovate's mise manager bumps `[tools]` versions but never regenerates `mise.lock`; a committed lock would fight every upgrade PR. Lockfile-less pins are Renovate-managed instead.

## Decision and key facts

- **SOPS files stay formatted by the hook** (`*.sops.yaml` matches the yaml job's glob). Verification to re-run before *any* future formatter swap — this is the invariant that makes auto-formatting encrypted files safe: oxfmt, like prettier, never re-wraps quoted `ENC[...]` payload strings. Tested 2026-09-09 on 3 samples (`role-password-openlist`, `grafana-oauth-secret` with long OAuth tokens, `flux-webhook-secret`): `sops -d` output **byte-identical** before/after `oxfmt --write`, files themselves unchanged. Re-wrapping a payload string would break the MAC and brick decryption; "formatter passes" is not the same claim as "decrypt output is byte-identical".
- **Leading `---` document markers survive** (spot-checked; the yamlfmt-era warning that motivated `.yamlfmt.yaml`'s retirement does not apply).
- **Markdown is excluded from formatting** (`**/*.md` in ignorePatterns): docs are Chinese prose with hand-broken lines (prettier-era `proseWrap: never`); a line-width reflow would produce permanent diff noise for zero benefit.
- **`.mise/` is excluded from oxfmt** — `mise fmt` (its own `format-mise` hook job) is authoritative there. One file, one formatter.
- **`python` needs a one-time `python3 -m pip install --user pyyaml`** for `scripts/lint.py` (mise's venv directive dropped `create_with_packages` support in this version; CI installs its own). *(Superseded 2026-10-09: pyyaml now rides a PEP 723 inline header in lint.py, run by mise-pinned `uv` — `mise install` is the entire bootstrap, no pip step.)*
- **kubectl pinned 1.33.x**, matching `terraform/variables.tf` `k8s_version` (skew ±1); the previous client 1.36.4 was +3 minors off. kustomize/kubeconform are pinned in `.mise/config.toml` only — the retired `validate.yml` also pinned them as workflow env vars, and those pins drifted from the local ones (5.7.1 vs 5.4.3) before it was deleted. The restored workflow runs the mise-provisioned tools for the same reason.

## Consequences

- Fresh clone bootstrap: `mise install` (tools + `lefthook install` via postinstall hook) + one pip install. No global tool assumptions. *(2026-10-09: the "one pip install" is gone — lint.py's pyyaml is PEP 723-declared and uv-run.)*
- pre-commit: format (yaml/json/mise) + lint (actionlint/shellcheck/zizmor). pre-push: full `scripts/validate.sh` (kustomize render + kubeconform + consistency lint) — caught before anything reaches git/Flux. Escape hatch: `LEFTHOOK=0 git push`. *(Workflow restored 2026-10-10: `validate.yml` was retired here on 2026-09-09 with the gap recorded openly — "web edits on GitHub and pushes from hookless machines have no validation gate until Flux reconcile surfaces the failure" — and that gap is now closed by CI running the same script.)*
- Renovate's mise manager now owns tool versions in `.mise/config.toml` (the drift that motivated this ADR can't recur silently).
- Reverting to prettier means a second repo-wide reformat plus re-verifying SOPS safety for prettier — cheap in words, noisy in diffs; that friction is the lock-in, and it is acceptable.
