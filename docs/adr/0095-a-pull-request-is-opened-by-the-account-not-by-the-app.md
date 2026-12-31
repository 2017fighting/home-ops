---
# A pull request is opened by the account, not by the App

Status: Accepted (2026-12-22; the account renamed `raenzo-bot` → `raenzo-1s` on 2026-12-31 — see the amendment at the end). It reads [ADR-0071](0071-a-commit-is-attributed-per-forge.md),
whose **Forge Identity** decides whose name a commit carries, and [ADR-0062](0062-an-app-off-app-template-and-a-public-webhook.md),
the App whose webhook and reactions are unchanged here. It supersedes the deployment half of
#845 (`GITHUB_APP_REPO_OWNERS` back to `2017fighting`, "PAT stays") and withdraws one
consequence of ADR-0071 ("`GITHUB_APP_INSTALLATION_ID` stays unset and stays a defect"). It
defines one term in `CONTEXT.md`: **Push Identity**.

## The problem

The repository's contributors list carried four names on 2026-12-22: `2017fighting` (1509
commits), `renovate[bot]` (210), `raenzo-agent-swarm[bot]` (24) and the legacy `renovate-bot`
(10). The third is the swarm's, and it is a second spelling of work the swarm already signs
`RyanValor <hello@…>`: 24 squash commits since 2026-12-13 (`2ec013f2`) are authored
`raenzo-agent-swarm[bot] <366385071+raenzo-agent-swarm[bot]@users.noreply.github.com>`,
committer `GitHub <noreply@github.com>`, every one merged by the human. The commits inside
those branches carry the Forge Identity — SSH-signed, and GitHub resolves that address
to the `RyanValor` account (PR #30, `refs/pull/30/head`: `author.user.login = RyanValor`) —
and GitHub kept exactly that much: a `Co-authored-by: RyanValor <hello@…>` trailer
under an author line naming the bot.

Two facts produce that, and neither is a git setting:

1. **GitHub writes the squash commit's author as the PR's author.** The merger is only the
   committer. So whoever opens the PR decides whose name lands on `main`, and the Forge
   Identity inside the branch never reaches the list the graph counts.
2. **The PR's author is whoever's token opened it.** An App installation token is the bot;
   a PAT is its user. PR #30's own body records which one the worker held: "No approval
   posted: the author's token cannot approve its own PR" — the agent's token was the PR
   author's, and the PR author is the bot.

Which token a worker holds is decided by the API (`src/github/app.ts`,
`getWorkerInstallationToken`): a call naming a repo of an owner listed in
`GITHUB_APP_REPO_OWNERS` is minted for that repository's installation; any other call is
minted for the fixed `GITHUB_APP_INSTALLATION_ID`, or answered 404 when neither is set, and
`scripts/swarm-github-token.sh` then falls back to `GITHUB_TOKEN`. On 2026-12-22 the pools
ran the second path without anyone having chosen it: the boot probe (`--app-only`, no repo)
404s because no installation id was ever declared, no `/usr/local/bin/gh` wrapper exists, and
`gh auth status` says `RyanValor (GITHUB_TOKEN)` on every pool. The five bot PRs (#9, #10,
#20, #21, #30, 2026-12-19 → 12-21) were opened by a pod generation replaced on 2026-12-22,
so the path they took is not recoverable from the cluster; what is recoverable is that the
outcome hung on the probe ADR-0071 called a defect "worth doing" — and had it been repaired,
every PR after would have been the bot's.

## The decision

**1. No owner is listed, and no fixed installation is declared.** `GITHUB_APP_REPO_OWNERS`
leaves `apps/agent-swarm/helmrelease.yaml`; `GITHUB_APP_INSTALLATION_ID` stays unset, now on
purpose. The second is the decisive one: set, it passes the boot probe, installs the `gh`
wrapper and the credential helper, and every repo-named call for an owner nobody listed is
minted for that fixed installation — the bot again. The first is the other door (a listed
owner is minted for directly), so both stay empty. With both unset every
`swarm-github-token` call is answered 404 and every push and PR is `GITHUB_TOKEN`: the
`raenzo-1s` PAT.

**2. Push Identity and Forge Identity are the same account on GitHub: `raenzo-bot`, renamed
`raenzo-1s` on 2026-12-31; the email is the account's GitHub noreply address
`372130674+raenzo-1s@users.noreply.github.com`.** Both identities are
`raenzo-1s <372130674+raenzo-1s@users.noreply.github.com>` — the Forge Identity
(`config.githubName`/`githubEmail`, ADR-0071) and, because the PR is the account's, the
squash commit — so the graph folds the
swarm's work into one entry instead of a grey unlinked name. The account was created on
2026-12-22 for the swarm; `bot@` at the cluster domain was verified on it until the email
moved to the noreply address on 2026-12-31, and the pools' SSH
signing public key is registered on it as a signing key (ADR-0092 — a key sits on one GitHub
account, so it left `RyanValor`). `RyanValor` had held the role for four days (#845,
2026-12-18) and hands it over: its PAT is revoked and its invitations withdrawn.

**3. The App stays for what a PAT cannot do here: receive the webhook and post the
reaction.** `githubBotName` (`@raenzo-agent-swarm`) and `GITHUB_WEBHOOK_SECRET` are
unchanged, and `GITHUB_BOT_ALIASES` keeps exactly two logins — the bot's and the account's
(`raenzo-agent-swarm[bot],raenzo-1s`) — because `isBotAssignee` needs both. The bot's login
keeps appearing on 👀 reactions and in webhook actor fields; it stops appearing in history.

**4. The 24 existing commits are left as they are.** Rewriting them is possible and cheap
here — one branch, no tags, no open PRs, 186 commits since the first bot commit, and 19 of
the 24 have no PR page in this repository at all — and it was declined on 2026-12-22: a
force-push onto the `main` Flux applies, to move a number on a graph. The five PR pages
would keep the bot as PR author either way.

## Considered options

- **Rebase-and-merge for the swarm's PRs.** Lands the branch's own commits, so the author
  is the Forge Identity with no deployment change. Rejected as the mechanism: it depends on
  the human picking a method per PR, multi-commit PRs land as multiple commits, and the
  `(#N)`-suffixed squash that every ADR here cites by number stops being the landing shape.
  It remains a correct fallback for a one-off.
- **GraphQL `mergePullRequest(input: {mergeMethod: SQUASH, authorEmail: …})`.** The field
  exists (`MergePullRequestInput.authorEmail`, introspected on this account: "The email
  address to associate with this merge"). Not adopted: whether GitHub accepts another
  account's address from the merger's token, and which *name* it then writes, was not
  verified, and it is a per-merge ritual in place of a decision.
- **No App at all** — plain repo webhooks with `GITHUB_WEBHOOK_SECRET`, `githubBotName:
  raenzo-1s`, one alias. The end state if the bot should vanish from reactions too; not
  needed for history, and it rewires the webhook path ADR-0062 built, so it is left alone.
- **Repairing the probe** (`GITHUB_APP_INSTALLATION_ID`, ADR-0071's "worth doing").
  Withdrawn: it is now the opposite of the decision. The 404 is the mechanism.
- **History rewrite** (`git-filter-repo --mailmap`, force-push `main`). Declined, see
  decision 4. The mailmap line, if that ever changes, is
  `366385071+raenzo-agent-swarm[bot]@users.noreply.github.com` to `raenzo-1s` at
  `config.githubEmail`.

## Consequences

- **The merge is a rollout of everything that mounts `agent-swarm-config`.** The variable
  lives in `config.extraEnv`; the ConfigMap's `checksum/config` sits on every pool's and the
  API's pod template, so the twelve pools and the API restart — in-flight tasks are lost and
  MCP drops for every session for the seconds the API takes to come back (13 s to Ready,
  measured in #30's body). Merge in a window, as with any cutover here.
- **`raenzo-1s` must hold write on every repository in `swarm_repos`.** The App's
  installation was account-wide; the PAT reaches what the account was invited to. The five
  GitHub repositories registered on 2026-12-22 — `agent-swarm-flows`, `fork-sync`, `home-ops`,
  `pi-slack-signal`, `pi-switch` — got write invitations for `raenzo-1s` the same day (ids
  353042097–353042102); `RyanValor` had been read-only on the last two, so a push there
  failed under its PAT exactly as it does under an unaccepted invitation.
- **The pushing credential is a long-lived user PAT, not a one-hour installation token.**
  Its blast radius is what `raenzo-1s` can reach, and on 2026-12-22 that is write on every
  private repository but the archive — 27 invitations — behind a classic token with every
  scope (the operator's choice, recorded so it is not read as an oversight; `repo` +
  `workflow` is all the swarm needs, and narrowing it is a `sops edit` plus the same
  rollout). Rotation is `sops edit` on `apps/agent-swarm/agent-swarm-secret.sops.yaml`. A
  Secret change rolls nothing — the pod templates carry `checksum/config` only — so a new
  PAT lands in a HelmRelease change that rolls the pools, or it waits for the next one;
  this ADR's own row deletion is what carried the first one.
- **ADR-0071's consequence is rewritten, not contradicted.** `GITHUB_APP_INSTALLATION_ID`
  still stays unset; it is no longer a defect. "Repairing the App probe" would re-enable the
  `gh` wrapper and the credential helper, and every repo-named call for an unlisted owner
  would then mint the fixed installation — the bot again.
- **The graph keeps `raenzo-agent-swarm[bot]` at 24.** Nothing after this ADR lands under
  that name; `raenzo-1s` (created `raenzo-bot`) is the entry the swarm's work accumulates in.

## Amendment (2026-12-31) — the account is renamed `raenzo-1s`

GitHub renamed the dedicated account `raenzo-bot` to `raenzo-1s`. The signing key on the
account and the PAT in `agent-swarm-secret` did not move, so no Secret changed.
`apps/agent-swarm/helmrelease.yaml` now sets `config.githubName: raenzo-1s`,
`config.githubEmail: 372130674+raenzo-1s@users.noreply.github.com` (the account's GitHub
noreply address, replacing `bot@` at the cluster domain) and
`GITHUB_BOT_ALIASES: raenzo-agent-swarm[bot],raenzo-1s` — the alias list is matched against
the exact login in webhook payloads, which carry the new name. The `raenzo-bot` mentions kept
above are historical (the account as created on 2026-12-22).
