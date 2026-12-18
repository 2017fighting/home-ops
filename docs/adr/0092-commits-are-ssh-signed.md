# A commit is SSH-signed by the key the deployment mounts

Status: Accepted (2026-12-18). It amends [ADR-0071](0071-a-commit-is-attributed-per-forge.md) —
the entrypoint patch family gains a second patch, in the same `2017fighting/agent-swarm-images`
layer — and reads [ADR-0062](0062-an-app-off-app-template-and-a-public-webhook.md) and
[ADR-0070](0070-pools-run-a-toolbox-image.md), the app and the image whose entrypoint is patched.
It defines one term in `CONTEXT.md`: **Commit Signing**.

## The problem

Every commit the twelve pools make is unsigned. The forge shows it as unverified, and nothing
about a commit's bytes says which agent produced it — the author line is attribution a
repository can rewrite (`git -c user.email=…` wins by design, ADR-0071 D2).

The pools also hold no SSH key at all. Git access is HTTPS with a minted token: the GitHub App's
credential helper (`swarm-github-token git-credential`), GitLab's `credential.*.helper` reading
`GITLAB_TOKEN`, and the same for Azure DevOps and Bitbucket. Upstream's entrypoint configures no
signing of any kind (`gpg.format`, `commit.gpgsign`, `user.signingkey` appear nowhere in it), so
a pod that wanted to sign had nowhere to put either the key or the config: `/home/worker` is the
image's, and the entrypoint rewrites `~/.gitconfig` as root on every boot.

The worker image is already able to sign: it ships git 2.43 (SSH signing landed in 2.34) and
`openssh-client`, whose `ssh-keygen -Y sign/verify` is what git shells out to. What is missing is
a key and the eight lines of git config.

## The decision

**1. SSH signing, not GPG.** `gpg.format=ssh`, one passphrase-less ed25519 key pair, public half
registered as a **Signing Key** (not an authentication key) on the accounts commits are
attributed to: `2017fighting` on GitHub (commits as `2017fighting@users.noreply.github.com`) and
the work account on `harbor.16view.com.cn` (commits as `lyz@anyget.com`, the `GITLAB_*` rows of
ADR-0071 D4). The forges verify "Verified" against that registration plus a verified e-mail, so
the key must be on **both** accounts while one key serves both forges. Two keys per forge is the
extension, not the start: `user.signingkey` then belongs in the `includeIf` fragment patch 0001
already writes for that host, not in the global config.

**2. The private key is a SOPS Secret mounted into every pool.**
`apps/agent-swarm/agent-swarm-git-signing.sops.yaml` holds `ssh_signing_key` (the whole OpenSSH
private key as one block scalar — no passphrase, nothing to unlock at task time). A postRenderer
patch in `apps/agent-swarm/helmrelease.yaml` mounts it read-only, `defaultMode: 0400`, at
`/etc/agent-swarm/git-signing` in every StatefulSet labelled `agent-swarm.dev/pool` — the eleven
pools, never the API (which does not commit). The key never goes into a process environment:
`swarm_config` rows (`GITLAB_TOKEN` style) and the HelmRelease `extraEnv` are env, dumped by
every child process and readable from `/proc/<pid>/environ`.

**3. `patches/0002-git-commit-signing.patch` in `2017fighting/agent-swarm-images` configures
git at boot, in the root phase.** It applies on top of `patches/0001` (its insertion point sits
in 0001's context) and the Dockerfile applies them in that order, then asserts the result as it
does 0001 (`bash -n`, the new variable and config lines present, `swarm_git_identity()` still
there). The block runs right after the identity block, while the entrypoint is still root and
before `gosu worker`:

- **It copies the mounted key to `$HOME/.ssh/agent-swarm-signing`, `chown worker:worker`, mode
  0600.** This is the whole reason the patch exists rather than a mount plus environment config:
  `ssh-keygen` refuses a private key that any other user can read ("It is required that your
  private key files are NOT accessible by others" — measured; a 0444/0440 file fails to sign),
  and a Kubernetes Secret volume's owner and mode cannot be made `worker`/0600 from the pod. The
  entrypoint is the only process that runs as root with the pod's full capability set here — the
  pool `securityContext` keeps default caps precisely so it can do this kind of prep (ADR-0062's
  postRenderer comment).
- **It derives `.pub` and `allowed_signers` from the private key** (`ssh-keygen -y`) instead of
  shipping them beside it in the Secret — one secret item, nothing to drift. The allowed-signers
  line uses the wildcard principal (`* ssh-ed25519 AAAA…`) because git's SSH verification passes
  the signature's principal (the committer e-mail) to `ssh-keygen -Y verify`, and the per-forge
  e-mails differ.
- **It sets** `gpg.format=ssh`, `user.signingkey=$HOME/.ssh/agent-swarm-signing`,
  `commit.gpgsign=true` and `gpg.ssh.allowedSignersFile` globally, so every commit in every
  checkout — a boot-time clone, a mid-task clone, a `git -c user.email=…` commit — is signed and
  `git log --show-signature` / `git verify-commit` verify locally too.
- **A missing key turns signing OFF and removes any earlier boot's config and copied key**, and
  the boot log says which state it got (`on — ssh key …` / `off (no key at …)`). This is a
  deliberate fail-open for the mount, fail-closed only for signing: `commit.gpgsign=true` with no
  usable key makes every `git commit` abort with "failed to write commit object" (measured), so
  a pool that lost its mount would fail every task instead of committing unsigned. The silence
  is bounded by the boot line and by a signed commit showing the signature in the forge.

**4. Deploying a key change is a Secret edit plus a rollout, not an image rebuild.** Replacing
the key = `sops`-edit the Secret (the pod mounts the new file on reschedule; a `kubectl rollout
restart` picks it up sooner), register the new public key on both forges. Old commits keep
verifying against the old key it was signed with; the old public key stays registered for that
reason. The image bump is only needed once, to carry patch 0002 — the same `-rN` step ADR-0071
describes, with a new tag required because a tag below the rebuilt one has the entrypoint with
no signing block at all (it boots `Git commit signing: off` because the block is absent, not
because the key is; read the image, as ADR-0071's consequence says).

## Consequences

- **One key pair, both forges — until a second key is wanted.** Both GitHub and GitLab accept SSH
  signing keys; a key is registered separately at each, and a commit signed with it shows Verified
  in the forge whose account owns the verified e-mail it carries. Sharing one key across the
  personal GitHub account and the work GitLab account means the same key identity signs personal
  and work commits; a per-forge key pair would need `user.signingkey` in the per-forge fragment
  instead of `[user]` default — named in decision 1, not done today.
- **The signing key is readable by every agent in the pool.** The worker owns the 0600 copy and
  its own shell runs as `worker`; signing is a capability the agent is meant to use, and it is
  not a push credential (push still uses the App installation token / PAT). Rotation limits
  exposure — a key past its rotation still gives a signature, which is why old keys stay
  registered only while their commits are worth verifying.
- **A repo-local `commit.gpgsign=false` or `user.signingkey` wins** over the global config, as
  identity does (ADR-0071 D2's trade), and `git -c commit.gpgsign=false` (upstream's own tests)
  keeps working. Signing is the default, not an enforced invariant.
- **A pool that loses the mount still commits, unsigned.** The gate is the boot log line; no
  check in `home-ops` sees it — the same seam ADR-0070 recorded for the image itself. A commit
  without a signature is visible in the forge as `Unverified`.
- **Two patches over one upstream file is now the maintenance shape.** 0002 applies on top of
  0001, in order; an upstream release that moves the lines under 0001 fails both builds' apply
  and assertions rather than half-applying either. Re-derive both hunks against the new base.
- **No passphrase, so there is no agent to unlock.** The key is unattended, like the token
  helpers; the alternative (ssh-agent + passphrase encrypted material) needs a secret for the
  passphrase and an agent process in every pod for a value nobody types.

## Alternatives rejected

- **GPG signing.** Needs gpg in the image and an agent secret-key ring in the Secret; SSH signing
  is the same feature with `ssh-keygen` that the image already has, and GitHub/GitLab both verify
  it.
- **A signing key baked into the image.** The image is a **public** ghcr package (ADR-0070's
  consequence); a private key in it is public.
- **The key in a `swarm_config` row or HelmRelease env, written to a file by a config line.**
  Puts a private key into every worker child's environment (`/proc/<pid>/environ`, logs, crash
  dumps) and gives no owner/mode control on the file it writes. The Secret mount is the only
  place it lives, and the patch is the thing that makes it a worker-owned file.
- **An initContainer copying the Secret into an emptyDir, plus `GIT_CONFIG_COUNT` env vars.**
  Works without rebuilding the image, but adds a second container to every pool StatefulSet and
  works against the pool `securityContext`'s capability posture; the entrypoint patch is the seam
  ADR-0071 already established for identity, and the config then lives in the same file.
- **Mounting the Secret at `$HOME/.ssh` and pointing `user.signingkey` at it directly.** No file
  owner/mode can be set on a Secret volume from the pod, and `ssh-keygen` refuses a group/other-
  readable key (measured: 0444 and 0440 both fail). Needs the copy either way; a mount at `.ssh`
  is where the copy goes.
- **`ssh-agent` with the key loaded at boot.** Still needs a worker-readable private key file,
  and adds a daemon and a socket to keep alive for no gain over a 0600 file `ssh-keygen -Y` reads
  directly.
- **Per-task `git commit -S` in prompts or setup scripts.** Not enforceable — an agent's `git
  commit` is as likely to omit the flag as remember it — and it would depend on a setup script
  that runs as `worker`, which cannot write the config the root entrypoint owns.
