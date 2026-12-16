# oxfmt replaces prettier; mise + lefthook own the local toolchain

Status: Accepted (2026-09-09). **Amended 2026-12-16: two of the three vendored trees are gone.**
`docs/superpowers/` went with [ADR-0087](0087-superpowers-deleted-not-frozen.md) (the record ADR-0028 had
frozen), and `.claude/` went with the ECC install-state that was its last file — an install-state naming
another checkout, whose three `SKILL.md` were deleted in 6954b7f8 (2026-12-02) and whose tool is installed
nowhere here. `.agents/skills/` is the one the exclusion still covers, for the original reason: chezmoi
overwrites it on every apply. The body below is left as written.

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

## Amendment (2026-12-05) — three more tools, and the gate that stays local

The formatter decision above is untouched. This records the second wave: a
secret scanner, a commit-message check, and a semantic YAML lint, all pinned in
the same `.mise/config.toml` (the "one pin file, one source" rule this ADR
established) and all run by lefthook rather than by a new runner.

### The tools, and why not the obvious alternative

- **betterleaks 1.10.1** for secrets. Gitleaks — the incumbent in every
  comparison table — is *feature complete* by its own README: "Future releases
  will be security patches only. I'm shifting my focus to Betterleaks." The
  successor is by the same authors, keeps the rule format, and ships 466 rules
  against 222.
- **cocogitto 7.0.0** for the commit-msg hook (`cog verify --file`). The
  alternative was commitlint, which needs node on every commit — this repo has
  node only as oxfmt's runtime, and a 10ms Rust binary beats node startup for a
  check that runs on `git commit` and nothing else. `cog.toml` keeps the
  defaults; only merge commits are skipped.
- **yamllint 1.38.0** for semantics oxfmt cannot see. Formatting and validation
  are different claims: a formatter will happily produce `SMTP_SECURITY: off`,
  which YAML reads as boolean `false`. That one was live in
  `apps/vaultwarden/configmap.yaml` and is fixed in the tree-conformance commit.

### What the scan found, measured rather than assumed

The scan was run over the working tree **and** the full history before the hook
was wired, because "no scanner" also means "no idea what is in there":

- working tree, stock rules: **7** findings; with `.betterleaks.toml`: **3** —
  a tracker passkey quoted verbatim in a research note and `http://***REMOVED***…`
  in a comment and a research note. All three are redacted, not allowlisted.
- full history, stock rules: **41**. Two of them are *live*, which was
  established by comparison rather than by reading the paths:
  - the plaintext flux-webhook `token:` in `96ae7ec` has the **same sha256** as
    today's value decrypted from `webhook-secret.sops.yaml`;
  - the private key in `8c2011a`'s authelia ConfigMap shares its leading
    base64 with today's `oidc.pem` in `authelia-oidc-jwks.sops.yaml`.
  Both are rotated (a later commit, with the GitHub-side hook updated after the
  merge because Flux derives the receiver path from the token). The rest are a
  retired app's credentials (gitea, `d9f8c8a`) or vendored/frozen text, and
  history is deliberately **not** rewritten: after rotation the residue is a
  dead key, and a `git filter-repo` rewrites every clone and Flux's own view of
  `main` for no additional protection.

### Two facts a hook must be written against, not guessed at

- `betterleaks git --pre-commit` **alone scans nothing** and prints "no leaks
  found". Measured 2026-12-05 with a secret staged: `--pre-commit` → 0 findings,
  `--pre-commit --staged` → 1. The hook uses the pair. A secrets gate that
  scans nothing is worse than no gate, because it is believed.
- betterleaks loads `.betterleaks.toml` automatically only under
  `--unsafe-auto-load-config`, so the hook passes `-c .betterleaks.toml`. A
  config discovered in a checkout could suppress findings; an explicit path
  cannot.

### The carve-outs, stated so they are not rediscovered

`.yamllint` is strict — `document-start`, `truthy` and `comments-indentation`
are raised to error, because their defaults are warnings and this ADR's own
predecessor learned what an unenforced convention is worth. Two rules cannot be
error, and both are explained in the file: `line-length` (221 of the flagged
lines are unwrappable `# yaml-language-server: $schema=` URLs) and
`*.sops.yaml` (ciphertext scalars written by sops itself; re-wrapping them is a
re-encryption, and the decrypt byte-identity this ADR verified would then be a
linter's decision). The vendored trees (`.agents/skills/`, `.claude/`,
`docs/superpowers/`) are excluded because chezmoi overwrites the first two on
every `apply` and ADR-0028 froze the third — a hook that demands a fix the next
bootstrap reverts is red forever.

### Consequences

- `pre-commit` stays `parallel: true`. The three new rows are safe to run
  concurrently: betterleaks reads the staged git objects while the formatters
  rewrite the worktree, and `cog verify` reads one argument.
- **The gate is workstation-only, deliberately.** `scripts/validate.sh` and
  `validate.yml` are unchanged, so a commit made in GitHub's web editor, or from
  a machine without `mise install`, gets no YAML or secret check. This is the
  same class of gap the restored `validate.yml` closed for rendering, accepted
  here because the yamllint profile has to stay in lockstep with a tree that
  only a local run can repair, and because a red PR from a stale remote profile
  costs more than the web-edit path is worth. If that changes, the row to add is
  one `mise run validate:yaml` stage plus one workflow step — not a new tool.

## Amendment (2026-12-06) — the Python environment: one project, one lock, one pin

Nothing above is retracted. mise still pins every CLI, and this ADR's "one pin
file, one source" rule is what the change below obeys. What it settles is the
half of the toolchain the first amendment never named: where Python comes from.
(#537)

### The two defects it removes

- **Two interpreters, neither of them the checkout's.** `uv run --script` built an
  ephemeral environment per entry point and picked its own interpreter (measured
  on one machine: a uv-managed 3.14.5), while the shell adapters called `python3`
  (mise's 3.15.2). `requires-python = ">=3.11"` was satisfied by both, so which
  CPython ran the gate was a property of the machine rather than of the tree; the
  two `scripts/__pycache__/*cpython-31*.pyc` sets were the evidence.
- **34 copies of one dependency, and no lock.** `dependencies = ["pyyaml"]`
  appeared in 34 headers (19 more were `[]`), the ~20 imported library modules
  declared nothing and free-rode on whichever entry point started them, and
  `pyyaml` was whatever the index answered at the first cache miss.

Speed was explicitly NOT the argument: 20 invocations measured 1.29s in script
mode against 1.10s in project mode — ~10ms per call, ~0.5s across the whole stage
list.

### The decision

- Root `pyproject.toml` (`[project]` name/version, `requires-python = ">=3.11"`,
  `dependencies = ["pyyaml"]`, `[tool.uv] package = false`) plus a committed
  `uv.lock`. Every entry point, suite and shell adapter reads that one
  environment. The 53 PEP 723 headers are gone — a header is *honoured* even
  without `--script` (verified), so adopting a project meant deleting them, not
  just dropping a flag.
- `requires-python` is the floor the CODE needs; the PIN lives in
  `.python-version`. They answer different questions, so they are allowed to
  disagree.
- `python` leaves `[tools]`: uv owns the interpreter and Renovate's `pyenv`
  manager owns `.python-version`. mise cannot read that file (verified), so
  there is exactly one pin and no pair that can drift apart.
- Every `uv run` in the gate carries `--locked`. Without it, `uv run` silently
  rewrites `uv.lock` when `pyproject.toml` and the lock disagree (verified: a
  hand-added dependency appeared in the lock, exit 0) — and `validate:lock` runs
  concurrently with the rows under `--jobs`, so the drift the gate exists to
  catch could be repaired by a stage before the gate looked.
- The shell adapters name a RUNNER, not an interpreter: `uv run --quiet --locked
  --project <repo root>`. `scripts/query.sh` keeps its 0/2 contract and answers
  `2` for a missing `uv`; the terraform wrappers answer `1` in `GateError`'s
  voice. The extensionless `scripts/bin/terraform` is the fifth one a
  `--include="*.sh"` search misses.
- `ruff` stays a mise tool. The line is: CLIs come from mise, imported libraries
  come from the lock.

### What was not taken, and why

- **A lockfile per script** (`uv lock --script`): one `pyyaml` entry costs a
  21 KB lock file; 34 of them would enter the tree and no Renovate manager reads
  them.
- **Pinning `pyyaml` in each header** instead: still 34 declarations, still no
  lock, and nothing keeps them in step.
- **Keeping the `python` pin in `[tools]` and pointing uv at it**
  (`UV_PYTHON_PREFERENCE=system`): `.python-version` is read by both uv and
  Renovate's pyenv manager, while mise's copy would be a second source nothing
  else reads.

### Consequences

- `mise install` still bootstraps everything: its postinstall hook runs
  `uv sync --locked` before installing the git hooks, and mise runs a hook with
  cwd = the config's directory, so `.venv` lands at the repo root even from a
  subdirectory (verified).
- `.venv/` is gitignored, and that line carries weight beyond tidiness:
  `ruff check .` respects it and `reporead` only sees tracked files.
- A `pyproject.toml` edit that never reached `uv lock` now fails
  `validate:lock`. CI provisions uv's interpreter from `actions/cache`
  (`~/.local/share/uv/python`) because mise no longer installs one.
- `scripts/tests/*-stub.py` keep their shebang and stay stdlib-only: the kernel
  executes them, so they cannot read the project environment. Entry points
  dropped theirs for the opposite reason. Suites that run a shell adapter put a
  `uv` STUB on the PATH they build (`scripts/tests/uv-stub.py`) — it records the
  argv, which is the half of the adapter's contract the swap actually changed.
- Renovate cannot regenerate `uv.lock` (the hosted app runs no `uv`), so
  automated `pyyaml` bumps are disabled; a bump is
  `uv lock --upgrade-package pyyaml`, by hand.
- Landed in two PRs so `main` stays green between them: the environment first
  (#537), then the pin handover — `[tools] python` removed, `.python-version`
  added, CI cache and the `.python-version` Renovate rule.

## Amendment (2026-12-11) — the Python patch is a human's edit, not Renovate's

The 2026-12-06 amendment's third bullet is half retracted: `.python-version` is
still the one pin and uv is still its only reader, but **Renovate no longer owns
it** — its `pyenv` rule is `enabled: false` (#595).

### What the red was

Renovate raised `3.15.2 → 3.15.3` inside the `toolchain` group, and validate
failed with:

```
error: No interpreter found for Python 3.15.3 in managed installations or search path
hint: uv embeds available Python downloads and may require an update to install new versions.
```

Reproduced on this machine with the same uv (0.13.13): `uv python list` offers no
3.15.3 build, and `uv python find` under a `3.15.3` pin is that same error. The
newer uv that came in the same PR (0.13.14) does not carry it either — which is
the whole point: the pin was not merely wrong, it was **ahead of the thing that
installs it**. And the failure is the group's, not the pin's: `uv`, `ruff`,
`node`, `flux2` and `flux-operator` sat behind the same red check.

### The decision

- `.python-version` stays at `3.15.2`, and a human bumps it. The invariant
  Renovate cannot see is `pin ≤ what the pinned uv can install`: python's patch
  ships before python-build-standalone builds it, and uv's copy of the download
  list changes only when uv itself releases.
- The upgrade path, recorded in `renovate.json5` beside the disabled rule:
  `uv python list` until the target patch is no longer `<download available>`
  (or `uv python install 3.15.x` succeeds), then edit `.python-version`, then
  `bash scripts/validate.sh`.
- This is the existing talos/kubectl shape, not a new one: a pin that only a
  person moves stays in the file, with its Renovate rule disabled in front of it.

### What was not taken

- **Drop `.python-version` and let uv resolve `requires-python`.** uv picks the
  newest interpreter it embeds (measured with 0.13.13: 3.15.2), so it would be
  green by construction — but the interpreter becomes a property of the uv
  BINARY rather than of the tree, which is exactly the drift #537 removed. A uv
  bump would move the gate's CPython with no diff saying so.
- **Pin the minor (`3.15`).** uv treats a partial version as a request, so the
  patch floats with uv's embedded list — attractive — but it has the property
  above: which CPython ran the gate is written down nowhere. It is the fallback
  if stale patches ever become the thing that hurts instead.
- **Keep tracking but leave the group** (`groupName` unset, no automerge): the
  PR would still be red, just on its own branch. The red is the symptom; the pin
  outrunning uv is the defect, and only a human can judge that edge.

### Consequences

- No PR ever adjusts the interpreter again. The `toolchain` group holds mise
  `[tools]` rows and nothing else, so one member's red can no longer stall the
  rest.
- The CI cache key `hashFiles('.python-version')` keeps working unchanged: the
  file still names a full version, so a bump is still a cache miss.
- `requires-python = ">=3.11"` is untouched — the floor is still the code's, the
  pin is still the checkout's.

## Amendment (2026-12-16) — the secrets hook is a patch stream now (betterleaks 2.0.2)

Nothing above is retracted, and the "one pin file, one source" rule is what the
change obeys. What it settles is the secrets scanner: its pin moved from 1.10.1
to 2.0.2 (#790), which pulled two of the 2026-12-05 amendment's facts out from
under the hook.

### What 2.0 removed, and what replaced it

`--pre-commit`, `--staged`, `--log-opts` and `--pre-receive` are gone, and the
scanner no longer runs `git` at all — the staged scan is a caller-produced patch
stream. Upstream's v2 migration table states the replacement plainly
(`protect --staged --source PATH` → "pipe `git diff --cached` into
`betterleaks stdin --git-diff`"), and the scanner parses that patch itself.

That is a change of responsibility, not just of spelling: 1.10.1 chose what to
read and the hook chose a flag pair; 2.x trusts whatever bytes it is handed, so
the gate's correctness moved into the `git diff` invocation.

### The facts a hook must be written against, measured

Run 2026-12-16 against a repository with a secret staged:

- **The pipeline detects it.** `git diff --cached … | betterleaks stdin
  --git-diff` reports 1 finding carrying the path and line, exit 1; an empty
  index is "no leaks found", exit 0 — the same answers the 1.10.1 pair gave.
- **`set -o pipefail` is load-bearing.** A failing `git diff` (bad ref, locked
  index) hands an empty stream, which reads exactly like a clean pass: rc 0
  without pipefail, rc 129 with it. This is the 2.x form of the failure the
  2026-12-05 measurement recorded for `--pre-commit` alone.
- **`--src-prefix=a/ --dst-prefix=b/`.** Under `diff.noprefix=true` the parser
  drops one path component (`.agents/skills/x` arrives as `skills/x`), so
  `.betterleaks.toml`'s frozen-tree prefilter stops matching — silently, and in
  the direction that scans MORE, i.e. produces findings no one can fix.
- **`--no-ext-diff` and `--no-textconv`.** A diff driver from config or
  `.gitattributes` replaces the patch text with its own output; both measured
  the staged secret MISSED and exit 0.
- **`--no-color`.** A colorized diff is not a parseable patch; that run reports
  "no leaks found in incomplete scan".

The unit of failure moved with the responsibility: 1.10.1's trap was a wrong
flag pair, and every 2.x trap is in the stream — the parser cannot tell a patch
from something that merely looks like one, so each flag above is a switch that
turns the gate off without saying so.

### The other two 2026-12-05 facts

- **Config discovery is gone, not opt-in.** 1.10.1 loaded a target-local
  `.betterleaks.toml` only under `--unsafe-auto-load-config`; v2 has no
  discovery at all and resolves exactly one config (`-c`, then
  `BETTERLEAKS_CONFIG`, then `BETTERLEAKS_CONFIG_TOML`, then the embedded
  defaults). `-c .betterleaks.toml` stays in the hook — now the only way this
  tree's rules are used, rather than an explicit-path safety choice.
- **The Expr helpers are top-level.** `.betterleaks.toml` was written in v1's
  spelling (`filter.matchesAny(…)`); v2 has no `filter` namespace and rejects
  unknown fields, so the file no longer compiled — `betterleaks config check`
  named it, and the gate failed CLOSED rather than silently. Two helper names
  changed (`matchesAny`, twice).

### Detection did not change on this tree

The migration's risk is a different rule set, so it was measured rather than
assumed: the whole history of this repository, each binary with a config valid
for it, gives the same findings — 28 with `.betterleaks.toml` and 69 with stock
rules, identical by rule, path and line in both runs. ADR-0054's numbers stay as
its own dated measurement; nothing here contradicts them.

### Consequences

- `pre-commit` stays `parallel: true`, for the reason stated above: this row
  reads the index while the formatters rewrite the worktree.
- The gate is still workstation-only; this change does not touch that.
- `docs/agents/commands.md`'s history-scan runbook was translated in the same
  change (`-o`, the `.findings[]` envelope, `.rule_id`/`.match.value`), measured
  to produce a byte-identical replacement list.
