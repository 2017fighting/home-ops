# The pools run a toolbox image: our layer, our pins, one tag

Status: Accepted (2026-12-10). **Renumbered from 0069 the same day**: `0069-casdoor-holds-the-directory.md`
landed in the same hour and took the slot; that number's references are the directory's, and nothing
but this file's first hour ever called it 0069. It amends [ADR-0067](0067-the-swarm-holds-a-cluster-identity.md)
(the kubectl half of it moves from an initContainer copy into the image; the grant, the
ServiceAccount and the read/write sets are unchanged) and reads
[ADR-0062](0062-an-app-off-app-template-and-a-public-webhook.md) (the app). It defines one
term in `CONTEXT.md`: **Pool Toolbox**.

## The problem

An agent in this cluster has `curl`, `jq`, `node`, `git`, `gh`, `python3`, `bun`, a build
toolchain, Playwright's Chromium and `agent-browser` — and not one of `rg`, `fd`, `yq`, `mise`,
`uv` or `direnv`. Nine pools of a swarm whose tasks are mostly "read this repository and change
it" therefore reach for `grep -r` and `python -c` where a working agent reaches for `rg` and
`yq`. (The one `rg` in the image is cursor-sdk's, at `/opt/cursor-sdk/platform/bin/rg`, reached
through `CURSOR_RIPGREP_PATH` by that harness and by nothing else — it is not on `PATH`.)

Four facts about where a tool can come from here, all of them already recorded somewhere:

- **Upstream's own answer is the image.** `DEPLOYMENT.md` in `desplega-ai/agent-swarm`:
  "Bake additional system packages into the worker image or install them from a root-run
  startup script". Its `Dockerfile.worker` already ships ~20 CLIs that way, each one an
  `ARG VERSION` + `SHA256_amd64/arm64` pair.
- **The pools cannot install at runtime.** The harness runs as `worker` with no passwordless
  sudo, and `/home/worker` is the image's — not a volume — so a `bun i -g` or a `curl`-to-
  `/usr/local/bin` dies at the next reschedule, or sooner (`EACCES`).
- **The per-agent setup script is the wrong home, and ADR-0067 already rejected it** for
  `kubectl`: "A binary the fleet depends on belongs in the pod template, pinned where Renovate
  and a diff can see it." A setup script is runtime state in the database.
- **We made one exception already.** `kubectl` arrives through a postRenderer patch: an
  initContainer copies it out of `docker.io/alpine/k8s:1.35.10` into an emptyDir mounted at
  `/home/worker/.local/bin` (empty in the image, first on the pool's `PATH`). That trick works
  for one 56MB binary and does not scale: six more tools would mean six image pulls, six
  copies at every pod start, and — for `mise`, `uv` and `direnv` — upstreams with no image to
  copy out of at all.

## The decision

1. **One derived image, published from its own repository.**
   `ghcr.io/2017fighting/agent-swarm-worker`, built by `2017fighting/agent-swarm-images` as
   `FROM ghcr.io/desplega-ai/agent-swarm-worker:<tag>` — the **full** target, because `:slim`
   drops the Chromium/agent-browser the ux and coder pools use. Not a fork of upstream's repo:
   the product is one tag, and a fork would make "upstream released" a merge conflict instead
   of a `FROM` line.
2. **Seven tools, each pinned twice.** `mise`, `uv`+`uvx`, `direnv`, `fd`, `rg`, `yq` come from
   their GitHub release pages as static binaries with an `ARG <NAME>_VERSION` **and** an
   `ARG <NAME>_SHA256`; `kubectl` is `COPY --from=docker.io/alpine/k8s:<cluster minor>`. `apt`
   is deliberately absent: Ubuntu 24.04's `yq` is the Python reimplementation with
   jq-expression semantics, and `fd-find` installs a binary called `fdfind` — the two packages
   doing what a reader expects would each need a shim, and neither carries a checksum.
3. **The pools run that image, pinned by an immutable tag.** `workerImage` in
   `apps/agent-swarm/helmrelease.yaml`: `tag: v<upstream tag>-r<N>`, where N is the publishing
   repository's `github.run_number`. `-rN` fits the `-rN` convention `renovate.json5` already
   applies to `ghcr.io/2017fighting/**`, so the tag is watched; it is never repushed, because
   under `IfNotPresent` a repushed tag means two nodes running different bytes. The two version
   signals stay separate: upstream's release is the `FROM` line, ours is the `-rN`.
4. **`direnv` is installed and NOT hooked.** A shell hook turns the `.envrc` of any repository
   an agent clones into code that runs on `cd` — and `researcher` and `discoverability-optimizer`
   read arbitrary web pages for a living. The binary is on `PATH` so `direnv exec .` works; no
   profile change evaluates a `.envrc` on its own. `MISE_TRUSTED_CONFIG_PATHS` is left unset for
   the same reason (`mise trust` is the agent's decision, not the deployment's).
5. **Tool caches land on the Personal Volume.** `config.extraEnv` in the same file sets
   `MISE_DATA_DIR=/workspace/personal/.cache/mise` and `UV_CACHE_DIR=/workspace/personal/.cache/uv`
   — the one directory that survives a reschedule. Tool *binaries* stay in the image; only what
   `mise install` and `uv` fetch at runtime is per-agent.
6. **One image for all eleven pools.** A tool one role needs goes into this image; the fleet
   does not grow a variant matrix (and the one role that seemed to need a variant, ux, turned
   out to already have its browser in the full base).
7. **kubectl's pin now spans two repositories, and that step is written down.** Raising
   `terraform/variables.tf`'s `k8s_version` also means bumping `docker.io/alpine/k8s:<tag>` in
   the image repository, rebuilding, and bumping the tag here — recorded in
   `docs/agents/commands.md`'s cluster upgrade procedure. This is the cost of removal:
   ADR-0067 chose `alpine/k8s` precisely because "the tag tracks the cluster's SERVER minor",
   and the tag now tracks it from a repository that cannot see the cluster.

## Consequences

- **The cutover is a rolling restart of eleven pods.** A pool's identity lives on its Personal
  Volume and its tasks are the API's, so nothing is lost; a task in flight when its pod stops is
  escalated to the **Lead Agent** by the heartbeat reaper after its stall threshold (15 min by
  default, 30 min to stale cleanup) rather than being silently stuck in `in_progress`.
- **Divergence from upstream is now one file to read.** Every difference between what upstream
  ships and what these pools run is in the image repository's `Dockerfile`, and it is short by
  construction (a base line, six `ARG` blocks, one `COPY --from`).
- **A tool version bump is a two-step dance.** Renovate bumps the `ARG` and the checksum stays
  stale by design — the build fails on `sha256sum -c` until a human pastes the new SHA. That is
  the guard, not an oversight: a wrong binary must not reach a pool.
- **The pools' image is a public ghcr package.** It has to be: `home-ops`' hosted Renovate
  queries the tag anonymously, and a private package answers `no-result`, which is the
  "no version signal" failure ADR-0017 exists to prevent. What it exposes is upstream's image
  plus six public tools.
- **Not gated.** There is no `scripts/lint.py` check asserting that the pools run *our* image,
  so the silent failure — someone restoring `workerImage` to upstream's repository and the
  fleet quietly losing `rg`, `fd` and `yq` — is accepted rather than caught. The comment block
  above `workerImage` is the only thing standing in its way, which is a weaker guarantee than
  check 1's named exception for this chart.
- **The ADR-numbering half of that gap is closed; the image half is not.** Two decisions
  claimed number 0069 on 2026-12-10 with this lint green —
  `0069-casdoor-holds-the-directory.md` and the first version of this file — because both
  branches scanned `docs/adr/` for the highest number and neither could see the other.
  `check 23` now judges what nobody was reading: one number per decision, the `NNNN-slug.md`
  filename, and every `](NNNN-….md)` link resolving. It found two further instances of the
  same defect on its first run — 0061 linked `0020-gate-class-taxonomy.md` and 0067 linked
  `0029-one-ghcr-identity-per-node.md`, both targets renumbered long before — so the check
  arrives with those links repaired rather than with an exemption. Deliberately NOT judged:
  contiguity (ADR-FORMAT deletes the ADR a new one replaces, so a hole is the format's own
  shape) and prose that names a number without linking it.

## Alternatives rejected

- **ADR-0067's initContainer pattern for all seven tools.** Six images to pin and pull, six
  copies per pod start, an emptyDir of binaries the image could have shipped, and no answer for
  `mise`/`uv`/`direnv`, which are not distributed as images worth pulling.
- **Forking `desplega-ai/agent-swarm` and editing `Dockerfile.worker`.** Inherits a weekly
  upstream release cadence as rebase work, for a difference of seven lines.
- **`/workspace/start-up.sh` (upstream's documented hook) or agents installing their own tools.**
  Runs as `worker`, writes into an ephemeral home, and makes what an agent can do depend on what
  a previous task happened to install — non-deterministic in the one place determinism is cheap.
- **A thin *apt*-based image (`ripgrep`, `fd-find`, `yq`).** Two of those three are not the
  tools a reader thinks they are (above), and their versions would move with the base image,
  outside every Renovate rule.
- **Per-pool image variants** (`-tools`, `-tools-browser`, …). N tags to watch, a build matrix,
  a worse pull cache per node — to save layers on the eight pools that would take the superset
  anyway.
- **Installing `kubectl` from `dl.k8s.io` with a checksum (ADR-0067's own upgrade path).** It
  severs the mechanical link between the client's tag and the cluster's server minor, which is
  the property that ADR paid 322MB a node for. Copying from `alpine/k8s` keeps one tag that
  *is* the minor, and now keeps it in the image instead of in the pod template.
