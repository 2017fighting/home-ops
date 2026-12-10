---
# A commit is attributed per forge, not per pool

Status: Accepted (2026-12-10). It amends [ADR-0070](0070-pools-run-a-toolbox-image.md) — the
image gains its first behavioural patch, to upstream's entrypoint rather than to `PATH` — and
reads [ADR-0062](0062-an-app-off-app-template-and-a-public-webhook.md), the app whose pools
carry the identity. It defines one term in `CONTEXT.md`: **Forge Identity**.

## The problem

The same twelve pools work two accounts: `2017fighting/*` on GitHub and
`harbor.16view.com.cn/ylwy-python/*` on the company GitLab. A task in `home-ops` committed as
`liuyuzhao <lyz@anyget.com>` — the work address, in personal history — and the next one could
just as easily have gone the other way.

Two independent causes, and only the second one is interesting:

1. **The boot probe fails here, so the work identity won by default.** `docker-entrypoint.sh`
   asks `swarm-github-token --app-only` whether the API mints App tokens; that call POSTs
   `/api/github/installation-token` with no repo, and `src/github/app.ts` answers `404` unless
   `GITHUB_APP_INSTALLATION_ID` is set — a variable this deployment never declared. The whole
   GitHub block is then skipped, and the GitLab block (`git config --global user.email
   "$GITLAB_GIT_EMAIL"`) writes `lyz@anyget.com` into `~/.gitconfig`. Fixing that variable would
   have made the commit `2017fighting@users.noreply.github.com` — the right answer for this task,
   and still the wrong architecture.
2. **One pod holds one identity.** Upstream writes the FIRST configured forge's identity into
   `~/.gitconfig` and then exports `GIT_AUTHOR_*` / `GIT_COMMITTER_*`, "so repo-local config and
   session-level `git config` writes cannot change commit identity". An environment identity
   outranks every gitconfig, so while it is set no per-repository rule can exist at all. The pools
   auto-clone registered repositories at boot and a single task may touch two of them, so
   "whichever forge configured first" is not a race that can be tuned into a correct answer — it
   is the wrong axis. The identity belongs to the repository.

## The decision

**1. git picks the identity, per repository, from the remote URL.** The pod's `~/.gitconfig`
carries the GitHub identity as `[user]` (the default), and every other configured forge gets a
root-written `~/.gitconfig.forge-<forge>` plus one
`includeIf "hasconfig:remote.*.url:<host>/**"` per URL form — `https://`/`ssh://git@`/scp-like
`git@host:` are three different strings, and git's wildmatch reaches every depth only through
`/**`. This is the mechanism `~/.config/git/config`'s `includeIf "gitdir:/root/work/"` uses on
the workstation; the condition is the URL rather than the path because a clone path is this
deployment's choice (a registry row) and moves. It holds for a clone made at boot, for one made
mid-task, and for a working tree of each forge in the same pod.

**2. The `GIT_AUTHOR_*` / `GIT_COMMITTER_*` export is removed, not kept as a fallback.** The
include cannot be reached while it is set, and a fallback that only applies when nothing else did
would be the same per-pod identity with a longer explanation. What upstream bought with the pin —
a repository cannot rewrite the commit identity — is given up deliberately: a repo-local
`user.email` (and `git -c user.email=…`, which this repo's own scripts and upstream's evals use)
wins over the include, exactly as on a workstation. The name on a commit is attribution, not
authorization; the credential that pushes is the App's or the PAT, and neither is reachable from a
`user.email` line. The fragments and the includes are written by root at boot, so an agent gets
its identity from a file it did not write unless it says otherwise in one repository.

**3. It ships as a patch to upstream's entrypoint, applied by the image, asserted at build.**
`patches/0001-per-forge-git-identity.patch` in `2017fighting/agent-swarm-images` (ADR-0070's
layer) rewrites the identity section of `/docker-entrypoint.sh`; `Dockerfile` applies it with
`git apply` and then proves it (`bash -n`, `swarm_git_identity()` present, no
`export GIT_AUTHOR_EMAIL`). A `COPY` of a forked entrypoint was rejected: 1250 upstream lines
would freeze at the pinned base and silently drop every later entrypoint fix. A patch fails the
BUILD the day the base moves under it, which sends the reader to re-derive one hunk — the same
dissatisfaction Renovate's checksum rule is designed to produce. **The patch is where the change
lives, not a stopgap waiting on a branch:** this operator holds no push rights on
`desplega-ai/agent-swarm`. It is worth offering — the change is provider-general (GitHub,
GitLab, Azure DevOps and Bitbucket all already carry `*_EMAIL`/`*_NAME`, and the entrypoint
knob it replaces was `>1 forge` support from the start) — and the day upstream carries it,
ADR-0071's subject is the entrypoint's and this file goes with the patch.

**4. Where each identity is declared.** The personal default stays where it already was,
`apps/agent-swarm/helmrelease.yaml`'s `config.githubName` / `githubEmail`. The work identity is the
`GITLAB_EMAIL` / `GITLAB_NAME` / `GITLAB_URL` config rows in the dashboard, beside `GITLAB_TOKEN`:
the entrypoint sources `swarm_config` (rows with `exportToEnv`) before it configures any forge, so
those rows are already the boot-time input, and moving a company token into this repository's SOPS
file to make the identity declarative is a trade nobody asked for.

The one thing that has to move: `swarm_config` also held `GITHUB_EMAIL` / `GITHUB_NAME`
(`swarm@example.com` / `Agent Swarm`, from the onboarding wizard), and a sourced row overwrites the
pod env, so the HelmRelease values were shadowed at boot — the pods running on 2026-12-10 carried
the wizard's address while the file carried the account's. Both rows were deleted the same day
(`DELETE /api/config/<id>`, twice, logged by the API); a worker picks it up on its next container
start, because the env is resolved then and `~/.gitconfig` is written then. git is the source of
truth for the default identity, as it is for the rest of the deployment.

## Consequences

- **Both directions are verified against a live pool, not asserted.** The patched block was run
  against a throwaway `HOME` inside `agent-swarm-lead-0` (git 2.43.0, the image's) with three
  forges configured at once: `git commit` in a `github.com` checkout, a `harbor.16view.com.cn`
  https checkout, an scp-like `git@harbor.16view.com.cn:` checkout, a `dev.azure.com` and a
  `bitbucket.org` one produced five different author/committer pairs, and re-running the boot
  section left three includes and one fragment, not six.
- **A forge that stops being configured stops applying.** Every boot deletes the previous
  `includeIf` entries and fragment files before writing the current set — a restarted container
  keeps its filesystem, and a stale include would keep a removed account on new commits (and a
  missing fragment is a fatal git error, so the include is removed before the file).
- **An unlisted remote commits as the personal default.** That is the fail-safe direction: a
  work repository cannot leak into this repo's history, and a personal address reaching a work
  repository needs a forge this deployment configured as work.
- **`harbor.16view.com.cn` is now a work rule, not a reading of the boot order.** The GitLab
  identity applies whether or not GitHub is configured, so repairing the App probe (still worth
  doing — without it the pool gets no `credential.https://github.com` helper and no `gh` wrapper,
  so GitHub auth comes from wherever `gh`/git find a token) no longer changes whose name is on a
  commit.
- **`GITHUB_APP_INSTALLATION_ID` stays unset and stays a defect.** It only affects credentials
  now. Recorded here so it is not re-diagnosed from a commit author again.
- **The entrypoint patch is the fleet's second cross-repository coupling.** Raising the base tag
  is a rebuild that must re-apply the patch; the build refuses rather than half-applies, and
  `docs/agents/commands.md`'s upgrade step names it beside ADR-0070's kubectl pin.
- **Not every tag of a base carries the patch — the tag is a RUN number, not a content id.** The
  patch's PR merged in the same minute as two Renovate ones, and the workflow published once per
  merge: `v2.18.1-r4` and `-r5` are those rebuilds and carry r3's unpatched entrypoint; `-r6` is
  the patched build. Measured, not inferred — both images pulled and `/docker-entrypoint.sh`
  read (`swarm_git_identity()` absent, `export GIT_AUTHOR_EMAIL` ×4 still present in r4 and r5).
  So "published after the patch merged" is not the test; the test is the build's three assertions
  having run on that commit, i.e. the tag the patch's own run printed. The `workerImage` comment
  says so, and a tag below the first patched one of its base silently restores one identity per
  pod.
- **The `-rN` chain hides a second silent no-op: a change the publish filter does not name.**
  The workflow triggered on `Dockerfile` and on itself, so the PR that fixed the patch's
  trailing-slash defect (`-r7`) merged green and published NOTHING — the fix sat on `main` and in
  no image, with no red check anywhere, and only a pull of `-r6`'s entrypoint showed the deployed
  bytes were older than the branch. The filter now names `patches/**`. Both lessons are the same
  one: what a tag contains is established by reading the image, never by the merge's timestamp or
  its green checks.
- **The trailing slash is the reason `harbor.16view.com.cn` needs three globs, and why one of them
  was dead.** `GITLAB_URL` is written `https://host/` in `swarm_config`, upstream's `sed` stripped
  only the scheme, so the bare host kept the slash and the two non-https includes came out as
  `ssh://git@host//**` and `git@host/:**/**` — globs that match nothing. Measured on a live pool
  before the fix: a work repository cloned over https committed as `liuyuzhao`, and the same
  repository cloned over ssh committed as the personal default. Correct in `-r7`; the stale
  includes are removed by the boot cleanup rather than by hand.

## Alternatives rejected

- **Per-task injection: the runner sets `GIT_AUTHOR_*` from `repoContext` when it spawns the
  harness.** The closest to hand, and it cannot cover the two cases that actually happen: the
  auto-clone at boot happens before any task exists, and one task may touch two repositories —
  a process-wide identity is the same "one per process" answer as today's, one level smaller.
- **Per-pool identity** (a work pool that only ever sees GitLab). Which pool claims a task is the
  Lead Agent's routing decision, not an enforced property, and the pool roles are generalists
  (coder, reviewer, tester) rather than per-forge.
- **A `git` shim earlier on `PATH` that unsets the four variables and execs `/usr/bin/git`.** The
  identity would still come from `~/.gitconfig`, so the shim buys the same result with one more
  moving part — and the image's `PATH` starts with worker-owned directories, which the shim would
  have to outrank.
- **A `postRenderer` kustomize patch that mounts a `~/.gitconfig` from home-ops.** The entrypoint
  rewrites that file at boot and the exported pair outranks it anyway; the patch would look like
  the policy while changing nothing.
- **Forking the entrypoint (`COPY` a patched copy into the image).** Freezes 1250 upstream lines,
  silently drops later fixes, and turns every upstream release into a manual three-way diff.
- **Doing nothing but setting `GITHUB_APP_INSTALLATION_ID`.** Fixes this week's symptom by
  choosing the other winner; the first task that spans a personal and a work repository returns
  the same confusion.
