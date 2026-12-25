# Commands

One branch per heading — run only the one you need. `mise tasks` lists every task with a one-line description; `CLAUDE.md` keeps the two commands every session needs (`mise trust` → `mise install`, then `bash scripts/validate.sh`) and the rules that make them non-optional. The invariants behind these commands — credentials, gates, why a pass is offline by design — live in `CLAUDE.md` (`## Secrets`) and `docs/adr/`.

## Manifests

Render and validate locally the way Flux does.

```bash
kustomize build infrastructure/<component> | kubectl apply --dry-run=client -f -
flux build kustomization <name>             # from the path Flux would sync
```

## Flux health (live cluster)

```bash
flux check
flux get kustomizations -A
flux get helmreleases -A
flux reconcile ks <name> --with-source   # the cutover, now: re-fetch main and apply ONE Kustomization
                                         # (app intervals are 1h — a merge otherwise waits for them)
```

**Read state as data, not from `flux get`.** Its column layout follows the terminal width, so an
`awk -F'\t' '$5'` that indexed READY in one window indexes SUSPENDED in the next — a loop that
prints `not-ready=0` for four minutes while 53 Kustomizations reconcile (2026-12-19, twice in
one session). The one-liner that does not move:

```bash
kubectl -n flux-system get kustomizations -o json | jq -r '.items[] | select(
  ([.status.conditions[]? | select(.type=="Ready") | .status][0]) != "True"
) | .metadata.name'                        # every line is a name not Ready; empty = all are
```

Same shape for the source and the HelmReleases: `kubectl -n flux-system get gitrepository flux-system
-o jsonpath='{.status.artifact.revision}'`, `kubectl -n <ns> get helmrelease <name> -o jsonpath=
'{.status.conditions[?(@.type=="Ready")].message}'`.

`flux build kustomization <name>` under Manifests above is the offline half; everything here talks to
the cluster.

### A target is down (`TargetDown` on `<ns>/<job>`)

Walk it outside-in — the alert names the scrape, the cause is one hop further in each time:

```bash
kubectl -n <ns> get endpointslices                 # empty / ready=false → no pod is serving the port
kubectl -n <ns> get pods -o wide                   # 0/1: the pod is up, the container is not listening
kubectl -n <ns> describe pod <pod> | sed -n '/Events:/,$p'
                                                  # `Startup probe failed … connection refused` = the process
                                                  # is still starting (or looping: #650); `OOMKilled` /
                                                  # `BackOff` = it is dying
kubectl -n <ns> logs deploy/<app> --tail=200 | cut -c1-200
mise run vmq  'up{namespace="<ns>"}'               # what vmagent last saw, per target
mise run vmq  'ALERTS{namespace="<ns>"}'           # pending AND firing, as vmalert holds them
mise run vlogs 'namespace:<ns>'                  # the pod's logs as vector shipped them (pre-restart pods too)
```

`vmq` / `vlogs` are the whole metrics and log store (`scripts/query.sh` — read-only, exit 2 = could not
look, NOT "empty"; the mise `[vmq] $ …` line is stderr). Output shape, from `lookups.py`'s `pretty()`:
`vmq` is one pretty-printed JSON document (`jq` it); `vlogs` is one JSON record per LINE when more
than one line matched (parse line by line — a whole-document `json.load` fails with "Extra data"),
a pretty-printed document when exactly one did, and nothing when none did. `| stats by (_time:1h)
count() as n` turns a noisy stream into a table before it reaches the context.
replace the `kubectl port-forward` + `curl` + `python -c` incantation — `query.sh`'s header counts 16,
16 and 12 of those in one session before it existed, and the 2026-12-10 hath session added two more.
Measuring a process INSIDE a pod: `/proc/<pid>/io` and `/proc/<pid>/stat` sampled twice a few seconds
apart gives bytes read, syscalls and CPU ticks without touching the filesystem — `df` and `du` on a
`hard` NFS mount block for as long as the server is slow, past any `kubectl exec` timeout.

## ConfigMap programs

The `.py` programs the cluster mounts — egress canary, hath proxy, qbittorrent's three, cnpg-reaper — are source files beside their ConfigMap manifest; the `data.<name>.py` block is generated from them (ADR-0090). Edit the `.py`, then regenerate; `validate:embeddedpy` is the drift check.

```bash
uv run scripts/embeddedpy.py --write   # regenerate every data.<key>.py block from its sibling .py
uv run scripts/embeddedpy.py           # drift check: what validate:embeddedpy runs
```

## The GPU

Both GPU apps (jellyfin, immich-ML) pin cp-1 with an inline `nvidia.com/gpu` limit, so a cp-1 outage means those two pods are Pending until it returns — accepted (ADR-0039 retired the CPU-form switch: the CPU form had nowhere to run). The device runbook is `docs/gpu.md`, including the ordering rule for resetting cp-1's Tesla P4 after a hard VM reset — that one is a PVE-host operation.

```bash
mise run vmq 'DCGM_FI_DEV_GPU_UTIL'          # the device is alive and doing work
kubectl get node home-cp-1 -o jsonpath='{.status.allocatable.nvidia\.com/gpu}'   # 4
```

## Cluster audits (ADR-0016)

Objects that exist in the cluster but are declared nowhere — namespaces, volumes that outlive their claim, claims nothing accounts for, and the TrueNAS datasets behind them. None is part of `scripts/validate.sh`: that pass is offline by design, and these need a cluster. All of them exit 1 on anything found and 2 when they cannot run.

> Run these from a checkout at the revision the cluster is on: "declared" means *tracked in this checkout's git index*, so a `main` that is behind reports every app merged since as undeclared (2026-12-12: `pi-slack-signal`, one merge after the checkout).

```bash
mise run ns-audit
mise run pv-audit
mise run va-audit
mise run pvc-audit
mise run image-audit
mise run spegel-verify
mise run sizing-audit

# The storage-layer one (#487, ADR-0055): datasets no PV names, and VolumeSnapshotContents
# naming a dataset that is gone. Reads the live StorageClass list to decide which trees exist,
# and the appliance for what is in them — so it needs the driver's API key, which the runbook's
# Verify step shows how to read out of SOPS. `-- --prefix nova/important/app` aims it at a
# host-managed tree the default denominator deliberately excludes (ADR-0059).
mise run dataset-audit
```

## Talking to the databases (`pg`)

The instance pods are the CNPG operand, not a shell: no `sh`, no `tar`, no `psql` outside
the `postgres` container. Two shapes work and three don't (each of the three cost a round
trip on 2026-12-05):

```bash
# SQL goes in over stdin, as the postgres user, on the local socket — no Service hop, no
# quoting through a shell, so `$$` and `'` survive:
kubectl -n database exec -i pg-1 -c postgres -- psql -U postgres -d <db> -tA <<'SQL'
select count(*) from <table>;
SQL
# as an app role, through a Service (the apps' own path):
kubectl -n database exec pg-1 -c postgres -- env PGPASSWORD="$(kubectl -n <ns> get secret <app>-role-password -o jsonpath='{.data.password}' | base64 -d)" \
  psql -h pg-rw.database.svc.cluster.local -U <app> -d <db> -tAc 'select 1'
```

- **`kubectl cp` fails** (`exec: "tar": not found`) — feed the script over stdin instead.
- **`exec <pod> -- sh -c '…'`** on these pods fails (`sh: not found`), and nesting it inside
  another `sh -c` turns `$$` into a PID. The `-i … <<'SQL'` form above is the only one that
  has not bitten.
- **A bootstrap Job's pod is not the instance**: its container is `pgbasebackup` (or `join`),
  not `postgres`. `-c postgres` → `container not valid for pod`.
- **`Database` CRs carry no `cnpg.io/cluster` label** — `-l cnpg.io/cluster=<name>` matches
  nothing on them; address them by name. `Cluster`/`Backup`/`VolumeSnapshot` objects DO
  carry it.
- **`kubectl apply --dry-run=server` is the only local judge of admission** (CEL rules,
  webhooks, immutable fields) — `validate.sh`'s schema pass cannot see them. Run it on the
  *rendered* root, not a single file: `mise run validate:server-dry-run`. Exactly ONE refusal is
  not a finding (#576): `namespaces "<app>" not found` from the root an App Registry row points
  at, when that row (in the same commit) declares the namespace — a new app's namespace arrives
  with its merge, so there is nothing to pre-create and `kubectl create namespace` would only
  make git and the cluster disagree.

`pg`'s own recovery points: `kubectl -n database get backup -l cnpg.io/cluster=pg`. The retired
`pg-cluster`'s 671 objects were ownerless and labelled `cnpg.io/cluster=pg-cluster` — #526 deleted
them on 2026-12-16 together with their two datasets, so that label now selects nothing and its
`0` is the expected answer, not a missing Cluster.

### A `supervised` rollout is waiting for you

`primaryUpdateStrategy: supervised` (cluster-pg.yaml) makes every image, resource or operator
change update the replicas and then **stop in front of the primary**. Nothing is broken and
nothing is yet finished: the Cluster reports `Cluster in healthy state`, every instance is up,
and the only remaining step is a command nobody runs automatically. Measured 2026-12-22: the
image bump merged at 02:00Z, the replica was on it by 02:03Z, the promote came at 03:04:54Z —
**61 minutes parked**, and the wait was invisible until someone looked.

```bash
# 1. is it parked? (`Waiting for user action` is the phase that says so)
kubectl -n database get cluster pg -o jsonpath='{.status.phase}{"\n"}'
kubectl cnpg status pg -n database
# 2. WHICH pod to promote: the one already on the new spec — exactly one exists when this is
#    what a rollout left behind, and it is never the pod still holding the old one.
kubectl -n database get pods -l cnpg.io/cluster=pg \
  -o custom-columns='NAME:.metadata.name,IMAGE:.spec.containers[0].image'
# 3. the switchover onto that replica (the namespace is `database`)
kubectl cnpg promote pg <that-replica> -n database
```

Then leave it alone: the operator rolls the **former** primary as an ordinary replica (the
event is `Upgrading instance <name>`), and `kubectl cnpg status` ends with both images equal.
No second promote, no restart.

- **`promote` and `restart` are not interchangeable**: after an `imageName` change only the
  switchover completes the rollout — `kubectl cnpg restart pg <primary>` is the other supported
  answer, for a change an in-place restart can apply (a parameter), not an image.
- **The switchover is a failover**, so pg stops accepting writes for a moment and the primary
  moves; app retries carry it (a plain blip, not the 3-minute no-primary window that
  `unsupervised`'s in-place primary restart produced on 2026-12-19). `CNPGPrimaryAbsent` allows
  5m, but do not sit through it expecting a fix: promotion is seconds.
- **The plugin comes from `mise install`** (`kubectl-cnpg`, declared in `.mise/config.toml`
  under its aqua path because mise's registry has no short name for it). Do not reach for
  upstream's `install-cnpg-plugin.sh` — that is a version nobody pinned.
- **`CNPGManualSwitchoverRequired` is the alert for this state** (`vmrule-pg-health.yaml`),
  added 2026-12-22 after the 61-minute wait above: it reads
  `cnpg_collector_manual_switchover_required`, which is 1 on the pod still holding the old
  spec and 0 everywhere else. Its `pod` label names the instance that must be REPLACED, i.e.
  the one you do not promote.

## Pre-upgrade image verification (#166)

Read-only since the registry retired (#223). The `kube-*`/`kubelet` set for EVERY k8s minor step between the cluster's current version and the target, both Image Factory installer schematics — pulled for real on every node, serially. A manifest that answers 200 proves nothing. Not in `scripts/validate.sh` (it needs the live cluster and really pulls). Running it against the current versions is the idempotency check; `--dry-run` prints the plan.

```bash
mise run verify-images --dry-run
mise run verify-images --talos v1.14.5 --k8s v1.35.10
```

### The same minor step also rebuilds the pools' toolbox image (ADR-0070)

The agent-swarm pools carry their `kubectl` inside `ghcr.io/2017fighting/agent-swarm-worker`, whose
source image is `docker.io/alpine/k8s:<cluster minor>`. Nothing in this repo can see that seam, so
raising `k8s_version` in `terraform/variables.tf` is three steps, not one:

1. bump `docker.io/alpine/k8s:<tag>` in `2017fighting/agent-swarm-images`' `Dockerfile` (the
   `COPY --from` line) — Renovate is deliberately disabled for it, see that repo's `renovate.json5`;
2. publish (`workflow_dispatch`) and read the `v<upstream>-r<N>` tag the run prints;
3. bump `workerImage.tag` in `apps/agent-swarm/helmrelease.yaml` to it.

Skipping 1–3 does not break anything loudly: the pools keep a `kubectl` one minor off, which the
client tolerates in either direction — which is exactly why it needs to be written down.

### An upstream base bump must re-apply the entrypoint patch (ADR-0071)

`2017fighting/agent-swarm-images` carries one behavioural patch over upstream's
`/docker-entrypoint.sh` — the per-forge commit identity, `patches/0001`, and the reason the pools
no longer export `GIT_AUTHOR_*`. Renovate's `FROM` PR needs no action from you when the patched
lines are untouched; when upstream moves them, **the image build fails on `git apply` instead of
publishing**, and the fix is to re-derive that hunk against the new base (never to drop the patch
and never to `COPY` a forked entrypoint — ADR-0071's alternatives record why). The build also
asserts the result (`bash -n`, `swarm_git_identity()` present, no `export GIT_AUTHOR_EMAIL`), so a
half-applied patch cannot reach a pool.

After the tag lands here, a pool restart is the whole cutover: `~/.gitconfig` and the identity
fragments are rewritten at boot, and no volume holds them. Check it in one command — `kubectl -n
agent-swarm exec agent-swarm-lead-0 -c lead -- gosu worker git config --global --get-regexp
'^includeif'`, which must list one entry per URL form of `harbor.16view.com.cn` and nothing else.

## Rotating the SOPS age key (ADR-0054)

The one hand-made object in the cluster: `flux-system/sops-age` is the decryption key for every
Kustomization, and it stays hand-made because committing it puts the plaintext key in Git and
managing it with Flux makes the controller's key depend on the controller having already
decrypted it. The private key is chezmoi-managed (`~/.config/sops/age/keys.txt`); the recipient
in `.sops.yaml` must be `age1pq1…` (post-quantum, ADR-0054 D1).

Rotate in this order so no reconcile ever meets a file it cannot read — two identities in the
cluster Secret **before** the first re-wrapped file lands, the legacy one removed **after**:

```bash
# 1. a new PQ identity beside the old one in the workstation key file (age >= 1.3 defaults to PQ)
age-keygen -o ~/.config/sops/age/keys.new && cat ~/.config/sops/age/keys.new >> ~/.config/sops/age/keys.txt
chezmoi add --encrypt ~/.config/sops/age/keys.txt        # the chezmoi source is the custody copy

# 2. the cluster Secret carries BOTH identities (data key name must end in .agekey)
kubectl -n flux-system create secret generic sops-age --from-file=age.agekey=$HOME/.config/sops/age/keys.txt \
  --dry-run=client -o yaml | kubectl apply -f -

# 3. .sops.yaml names the new recipient, then every file is re-wrapped in place (run from the repo root)
sops updatekeys -y <each *.sops.yaml>                   # plaintext byte-identical; comments + MAC survive
bash scripts/validate.sh

# 4. after the commit is on main and Flux is Ready: drop the legacy identity everywhere
kubectl -n flux-system create secret generic sops-age --from-file=age.agekey=<pq-only key file> \
  --dry-run=client -o yaml | kubectl apply -f -
```

Destroying the retired identity is #468, and it did not happen the way this section planned. Measured
2026-12-14: the workstation key file, the chezmoi source and the cluster Secret are all PQ-only, but
the legacy X25519 identity is still on the workstation **verbatim**, in a pi session transcript
(`~/.pi/agent/sessions/--root-wt-home-ops-sops-pq--/2026-12-04T01-45-56-927Z_….jsonl`, mode 0644,
carrying the key in a tool result), and that string decrypted `c75a828^`'s webhook ciphertext on that
date. The session ran on provider `magpie / group/default`, so the key was also in a model request —
off this machine — and is therefore not provably destroyed anywhere. Grepping is the check that
finds this class of copy, not a path list: `AGE-SECRET-KEY-1` is the legacy prefix, and under `$HOME`
it hit three transcripts (two of them a *different* age identity). The current PQ key is in four, by
the same route — a property of reading a key file into an agent, not of this rotation.

Two things that look like failures and are not. `SOPS_AGE_KEY_FILE` is the **first** identity
source, not the only one: sops also reads `~/.config/sops/age/keys.txt`, so "the old key still
decrypts" is that fallback whenever the default file holds both identities — move it aside to
test honestly. And a PQ public key is ~1959 characters with digits in it, so
`grep -o 'age1[a-z0-9]*'` truncates it; take the `# public key:` line instead.

### Retiring the pre-2026-12-04 ciphertexts (history rewrite, #468)

What this buys is narrow, and saying so first keeps it from being believed twice: the superseded
ciphertexts stop being **reachable**, so the tree no longer publishes 243 sops blobs of which 196 are
old wrappings. It does not make them unreadable — that was the destroyed identity's job, and by the
paragraph above one copy is a text file on disk. Rotating the secrets *inside* the files (ADR-0054
D5) is what closes the window; on 2026-12-14 that was dropped by decision, and ADR-0054's amendment
records the exposure as accepted rather than closed. Run this only when `main` is what you want the
rewrite to keep: the tip survives as-is, every commit above it is replaced.

Preconditions, each measured the hard way:

- **Close the open PRs first.** `refs/pull/*` is read-only and holds every PR head, so an open PR
  keeps its commits reachable on GitHub no matter what this clone does.
- **Fetch every branch from GitHub, not from a local remote.** `git fetch origin
  '+refs/heads/*:refs/heads/*'`. GitHub served 7 heads while this clone had 30 local branches, and 4
  of the 7 existed only as `refs/remotes` — a run that misses a branch leaves that branch's history on
  the server, unrewritten and still reachable.
- **A fresh clone, no worktree.** filter-repo wants a fresh clone (`--force` overrides the check and
  not the reason for it), and it resets the working tree at the end — which is why today's ciphertexts
  are set aside first.

```bash
cd /path/to/a/fresh/clone && git fetch origin '+refs/heads/*:refs/heads/*'

# 1. the tip's ciphertexts, set aside: the filter deletes them from the working tree too
git ls-tree -r --name-only main | grep '\.sops\.ya\?ml$' > /tmp/sopslist
tar -cf /tmp/sops.tar -T /tmp/sopslist

# 2. the replacement list — regenerate it, never copy one: it holds the secrets themselves.
#    betterleaks 2.x dropped --log-opts/--report-format: `git .` with no --revision is "HEAD
#    and all non-note refs" (the `--all` this asked for), `-o` takes the report path, and the
#    JSON is an envelope (.findings[].rule_id / .match.value). No `-c`: the list wants every
#    finding, so stock rules — .betterleaks.toml is the hook's filter, not this scan's.
#    (Measured 2026-12-16: this pipeline and the v1 one produce the same 10 values.)
betterleaks git . -o /tmp/leaks.json
jq -r '.findings[] | select(.rule_id|test("private-key|credential-uri")|not) | .match.value' /tmp/leaks.json \
  | awk 'length($0)>=13' | grep -vE '^(__|env\.|ghp_x|mysecr|\.\*)' | sort -u \
  | sed 's|$|==>***REMOVED***|' > /tmp/repl.txt
chmod 600 /tmp/repl.txt /tmp/leaks.json
# the `credential-uri` rule reports a bare password, too short to replace safely anywhere: write
# the URI prefix by hand, `<user>:<password>@` taken from the finding, and never the password alone
printf 'user:pass@==>***REMOVED***\n' >> /tmp/repl.txt
# PEM blocks whose body is real base64: `\s*MII` is a DER SEQUENCE, so a fixture spelled `abc` survives
printf 'regex:(?s)-----BEGIN [A-Z ]*PRIVATE KEY-----\\s*MII.*?-----END [A-Z ]*PRIVATE KEY-----==>***REMOVED***\n' >> /tmp/repl.txt

# 3. one pass. `--prune-empty never` keeps commits that only ever touched a sops file; the default
#    dropped 19 of them here, which is history with nothing but ciphertext in it and no reason to lose
uvx --from git-filter-repo git-filter-repo --force --prune-empty never \
  --invert-paths --path-regex '.*\.sops\.ya?ml$' \
  --path infrastructure/flux-webhook/webhook-secret.yaml \
  --replace-text /tmp/repl.txt --replace-refs delete-no-add

# 4. today's ciphertexts back, as one commit on top
tar -xf /tmp/sops.tar && git add -A
git commit -m 'chore(sops): re-add the ciphertexts the history rewrite removed'
```

Three details of that command are load-bearing. `--path-regex` also matches `.sops.yaml` itself
(recipients, no secret) and step 4 brings it back with the rest. `--replace-text` rewrites prose in
the tip as well, deliberately — the dead credentials spelled out in docs — so step 4's diff against
the pre-rewrite tip **is** the review of what changed outside the sops paths (measured 2026-12-14: one
line, the retired proxy credential quoted in ADR-0007's prose). And `--path infrastructure/flux-webhook/webhook-secret.yaml`
is there because that file's whole body was the plaintext token at `96ae7ec`: rotating the token did
not remove the blob, and no path regex reaches a file that is no longer a `*.sops.yaml`.

Verify before pushing — the invariant is an equality, not a count:

```bash
# the only sops blobs left in history are the ones at the tip
test "$(git rev-list --all --objects | grep '\.sops\.ya\?ml' | awk '{print $1}' | sort -u | wc -l)" \
   = "$(git ls-tree -r main | grep -c '\.sops\.ya\?ml')"
betterleaks git .   # the scan from step 2; ADR-0054's run: 41 findings → 22, every survivor a placeholder
bash scripts/validate.sh && oxfmt --check .
```

Then push. `--force --mirror` is the obvious shape and the wrong one: mirroring also tries to
**delete** refs the clone does not have, `refs/pull/*` among them, and exits "failed to push some
refs" after the pushes — the failure the plan already predicted. A wildcard refspec pushes exactly
the branches this clone has (the set the precondition fetched) and prunes nothing, which leaves
`refs/pull/*` alone.

```bash
git remote add origin git@github.com:2017fighting/home-ops.git   # filter-repo removed it
git push --dry-run --force origin 'refs/heads/*:refs/heads/*'    # then again without --dry-run
```

Do not build that refspec with `sed 's|^|refs/heads/&:refs/heads/&|'` over a file of branch names —
`&` expands to the empty match at `^`, so the name is appended at the *end* and every argument becomes
`refs/heads/:refs/heads/<name>`, which git rejects with `src refspec refs/heads/ does not match any`,
one line per branch (measured 2026-12-14, twice).

After the push:

- Flux sees a new SHA for `main`, so **every** Kustomization takes a new revision and re-applies.
  This is a cluster-wide reconcile, not a docs commit: `flux reconcile source git flux-system`, then
  watch the revisions settle.
- Every other clone re-clones — worktrees share this `.git`, anything else does not, and a clone that
  keeps its old objects and later pushes puts them back.
- Renovate's cached clone holds the old refs; it re-clones on its next run.
- The residue, stated once: GitHub keeps unreachable commits readable by SHA until its own GC, and a
  `refs/pull` head keeps a whole PR's commits alive. Measured: with `refs/pull` present the
  pre-rotation webhook ciphertext still answered `cat-file`; after deleting those refs and `git gc
  --prune=now`, it and the plaintext `96ae7ec` file were both gone. `.git` goes 49 MB → 13 MB.

## Rotating a secret that a party outside the cluster also holds

Two secrets here are read by something that is not Flux, so editing the file alone breaks a live
integration. Both were rotated on 2026-12-05 after betterleaks found their **pre-rotation plaintext
in git history** — the plaintext `token:` in `96ae7ec` and the private key in `8c2011a`'s authelia
ConfigMap — which is why they had to be replaced rather than merely re-encrypted. (A third, the
`github-ci` ntfy token, was read by GitHub Actions and had the same shape; it went with ntfy,
ADR-0074.)

### The GitHub → Flux webhook token

`infrastructure/flux-webhook/webhook-secret.sops.yaml` holds a value that is *two* credentials: the
HMAC secret, and the input notification-controller hashes to produce `status.webhookPath`
(`/hook/<hash>`). A new token therefore means a new URL, and GitHub holds both. Cluster first,
GitHub second, with the 5-minute GitRepository poll covering the window in between:

```bash
# 1. new value, never echoed (600 perms, removed after)
(umask 077; openssl rand -hex 32 > /tmp/fw-token)
sops edit infrastructure/flux-webhook/webhook-secret.sops.yaml   # paste it into `token:`
oxfmt --write infrastructure/flux-webhook/webhook-secret.sops.yaml

# 2. merge, then pull it in and let the Receiver recompute its path. The path is derived
#    from the token, and it does NOT change when the Secret alone changes — only a
#    Receiver reconcile recomputes status.webhookPath. Measured 2026-12-05: the Secret
#    held the new 64-char token while the path still answered with the old hash.
flux -n flux-system reconcile source git flux-system
flux -n flux-system reconcile kustomization flux-webhook --with-source
flux -n flux-system reconcile receiver github-receiver        # no --force; it does not exist
kubectl -n flux-system get receiver github-receiver -o jsonpath='{.status.webhookPath}'

# 3. GitHub's side — needs admin:repo_hook. The URL and the secret change together.
gh api -X PATCH repos/2017fighting/home-ops/hooks/727027310 \
  -f "config[url]=https://flux-webhook.example.com<path from step 2>" \
  -f "config[secret]=$(sops -d infrastructure/flux-webhook/webhook-secret.sops.yaml \
        | uv run --quiet python -c 'import sys,yaml;print(yaml.safe_load(sys.stdin)["stringData"]["token"])')"
gh api -X POST repos/2017fighting/home-ops/hooks/727027310/pings    # 204 = GitHub accepted it
gh api repos/2017fighting/home-ops/hooks/727027310 --jq .last_response  # 200 OK = the cluster did
```

The hook id is the one recreated on 2026-12-19 when the repository took its name (ADR-0093 D3) —
the webhook is the one thing a rename does not carry, so it is `POST repos/…/hooks`, not a PATCH,
the first time. Find the current id with `gh api repos/2017fighting/home-ops/hooks --jq '.[].id'`.

Both checks are needed: the ping's `204` only says GitHub queued the delivery, and it is
`last_response` that carries what the cluster answered. A `401` there means the two sides disagree
— check the URL *and* the secret, they are one token and go stale together. Pushes during the
window are not lost: the GitRepository polls every 5 minutes, the webhook only makes it immediate.

To recreate the hook from scratch (a new repository, or a rename — an archived repository cannot
send hooks, so the hook stays behind with the old name):

```bash
ZONE=$(uv run --quiet scripts/clusterdomain.py --value)
PATH=$(kubectl -n flux-system get receiver github-receiver -o jsonpath='{.status.webhookPath}')
TOKEN=$(sops -d infrastructure/flux-webhook/webhook-secret.sops.yaml \
  | uv run --quiet python -c 'import sys,yaml;print(yaml.safe_load(sys.stdin)["stringData"]["token"])')
gh api -X POST repos/2017fighting/home-ops/hooks -F name=web -F active=true \
  -F 'events[]=ping' -F 'events[]=push' -F 'config[content_type]=json' \
  -f "config[url]=https://flux-webhook.${ZONE}${PATH}" \
  -f "config[secret]=${TOKEN}" -F 'config[insecure_ssl]=0'
gh api -X POST repos/2017fighting/home-ops/hooks/<hook-id>/pings
gh api repos/2017fighting/home-ops/hooks/<hook-id> --jq .last_response   # 200 OK = the cluster received it
```

### Repository settings through `gh api`: JSON bodies, and read the field back

**Edit a repository field with `--input -` and a JSON body, never with `-f`.** On `PATCH
/repos/{owner}/{repo}` the form-encoded `-f new_name=…` answers `200 OK` and changes nothing —
the response carries the OLD name and no error (2026-12-19: two renames "succeeded" that way
while the repository kept its name, and a deploy key landed on the one still called `home-ops`).
The same `-f` IS right on `/hooks`, where `config[url]=…` is a nested field the form parser
handles. So: repository fields → JSON body; hooks → `-f`/`-F`. And after either, read the field
back — the 200 is not the evidence, the read is:

```bash
gh api -X PATCH repos/2017fighting/home-ops --input - <<'EOF'
{"allow_auto_merge": true}
EOF
gh api repos/2017fighting/home-ops --jq .allow_auto_merge          # true, or it did not take
```

Two settings answer 200 and stay `disabled` on a personal account's free plan regardless:
`security_and_analysis.secret_scanning_non_provider_patterns` and `…validity_checks` are
GitHub Advanced Security. `secret_scanning` and `secret_scanning_push_protection` do take.

### Verify `main` is protected

Push an EMPTY commit from `main` itself and expect the refusal; then drop it:

```bash
git checkout main && git commit --allow-empty -m "test: direct push must be refused"
git push origin HEAD:main        # ! [remote rejected] … (protected branch hook declined)
git reset --hard HEAD~1
```

Run it from `main` and only from `main`. From the head branch of an open PR, `HEAD:main` is a
fast-forward and GitHub books it as THAT PR's merge — PR #2 landed that way on 2026-12-19, as a
push meant to be a test. A dry-run (`--dry-run`) proves nothing here: it asks permission, not the
protection rule, and prints `Everything up-to-date`.

### VoidAuth: the directory, its contents, and its keys

VoidAuth is the **User Directory** and the **OIDC Provider** (ADR-0091). Its contents — groups,
OIDC clients — are database rows the UI writes, and `scripts/voidauth-bootstrap.py` is what says
what they SHOULD be. It logs in through VoidAuth's own OIDC interaction (no API key exists), so
it needs the admin password by environment; `auth_admin`'s is the operator's, kept beside the PVE
token, never in git:

```bash
# the admin password lives OUTSIDE the repo, beside the PVE token — it is the operator's
# credential, not the cluster's, and nothing in the cluster reads it
export VOIDAUTH_PASSWORD="$(sops -d ~/.config/voidauth/admin.sops.yaml | sed -n 's/^password: //p')"
uv run scripts/voidauth-bootstrap.py            # dry run: reports drift, exit 1 if any
uv run scripts/voidauth-bootstrap.py --apply    # close it
```

It logs in once and keeps the session in a cookie jar under `$TMPDIR` (VoidAuth puts every
mutation behind one 60-per-minute limiter), so a dry run and its `--apply` cost one login. After
editing a group or client in the UI, run the dry run: a UI edit the declaration does not know is
drift it names, and `--apply` reverts it.

**The ProxyAuth Domains are the gate's table** (ADR-0091 D3) and are NOT in the script — they
name hostnames, which change with the registry. They are rows in VoidAuth's database, written in
the admin UI (Admin → ProxyAuth), and the gate consults them on EVERY request to the edge. The
rows the registry's `gated` names require:

| Domain | Allowed Groups | MFA Required |
| --- | --- | --- |
| `lanraragi.<zone>/*` | `auth_admins` | yes |
| `neokikoeru.<zone>/*` | `auth_admins` | yes |

Two ProxyAuth rows outlive their `gated` registry rows (2026-12): `syncthing.<zone>/*` (the
app retired) and `qbittorrent.<zone>/*` (the row is `native` since 2026-12-25 — the WebUI's own
login is the gate — and its SecurityPolicy is gone, so nothing sends the name to VoidAuth).
Neither row is consulted any more: deleting one is cleanup, not a routing step. Until it is
deleted a `git revert` of the change is instant, so delete once the change has soaked.
(`mdcng.<zone>/*` is a `gated` row since 2026-12-20 and is not in this table yet — verify it
live before adding it.)

A `gated` registry row's `gateGroups` is the declaration these rows are held to. Every other
hostname needs NO row: VoidAuth's own name is always let through (`request_to_self_url`), and an
undeclared hostname gets a redirect to the forbidden page — which is why a row that is MISSING
closes its name rather than opening it. **Create the rows BEFORE the gate PR merges**; the
moment `edge-ext-auth` points at VoidAuth an empty table is dark names. Check what is live:
```bash
curl -sk -b "$JAR" https://auth.<zone>/api/admin/proxyauths | jq -r '.[] | "\(.domain)  groups=\(.groups|join(","))  mfa=\(.mfaRequired)"'
```

(the `$JAR` is the bootstrap script's session — `ls $TMPDIR/voidauth-bootstrap-*.cookies`.)

**The gate needs no Envoy Gateway upgrade step any more.** `infrastructure/edge/envoypatchpolicy.yaml`
and `enableEnvoyPatchPolicy` were deleted 2026-12-18 when `apps/voidauth` moved to the fork image
carrying voidauth/voidauth#708 (ADR-0091 D4 third amendment): VoidAuth's forward-auth falls back
to Host / protocol / the original URL (stripping the `/api/authz/forward-auth` mount prefix Envoy
appends) and accepts every HTTP method. The three `apps/<app>/securitypolicy.yaml` keep
`extAuth.http.path: /api/authz/forward-auth` and `headersToExtAuth` unchanged, and check 4c keeps
the per-gated-row policy assertions (each gated row has a policy, no non-gated app carries
`extAuth`, no Gateway-scoped `extAuth`).

A **forbidden?reason=proxyauth_domain_no_match** on a gated name is its ProxyAuth Domain row
missing or misspelled (a `synthhing.<zone>/*` typo did exactly that) — the list query above is
how to see it. A gated name answering **400** on GET or **404** on POST/PUT/DELETE from
`auth.<zone>` means the pod is running an image without #708 — check
`apps/voidauth/helmrelease.yaml`'s pinned digest; upstream 1.19.4 lacks the fallback and answers
404 for every path but `/` once Envoy appends the prefix.

### Two facts that cost time to learn

- **`sops edit` rewrites the whole file, and that is not a mistake.** The pinned sops 3.13.3
  re-emits at 4-space indent and re-wraps the data key, so a one-scalar rotation shows as every
  line changed. `oxfmt --write` restores the repo's 2-space shape and the file still decrypts
  (ADR-0007 verified quoted payloads survive formatting). Review with `sops -d <file> | diff`, not
  by reading ciphertext.
- **`sops set` takes its flags before its positionals**, and the value must be JSON-encoded —
  `sops set <file> [INDEX] --value-file <f>` fails with "Invalid set index format", and a bare
  string on stdin fails with "Value for --set is not valid JSON", both of which look like a bad
  index. Two forms work: `sops set --value-file <f> <file> '["stringData"]["key"]'`, and
  `--value-stdin` with the JSON encoding of the value piped in (`python -c 'import json,sys;
  print(json.dumps(sys.argv[1]))' "$value" | sops set --value-stdin <file> '["stringData"]["key"]'`),
  which is the one to use for a secret because the value never reaches the process list. For a
  rotation, `sops edit` is still the one to reach for.

## The Cloudflare edge

The edge answers differently per PoP, and "differs per PoP" is the easiest wrong conclusion here — it cost two reverts of a working gate on 2026-11-29. Pin the measurement before believing it (the general rule is in the global instructions: confounded probes invent bugs). `docs/edge-debugging.md` is the probes. There is no task to run: `mise run enroll-canary` retired with the Egress Gate (ADR-0051) — with five public names, no redirect rule reads `$my_vps` any more, so the list only decides the WAF skip and a PoP disagreeing about it is a challenge nobody solves, not a 302.

The ORIGIN's TLS floor is ADR-0056's: TLS 1.3 only, hybrid `X25519MLKEM768`, classical RSA certificate. Two probes answer whether it still holds — run them against the Edge VIP, not a public name, or CoreDNS answers you about the LAN edge and you learn nothing about the tunnel:

```bash
# the PQ group must negotiate (hybrid key exchange, ADR-0056)
openssl s_client -connect 192.168.9.64:443 -servername edge.example.com -tls1_3 -groups X25519MLKEM768 \
  </dev/null 2>&1 | grep -i "negotiated TLS1.3 group"
# TLS 1.2 must be REFUSED — an alert, never a cipher. A cipher here means the floor moved.
openssl s_client -connect 192.168.9.64:443 -servername edge.example.com -tls1_2 \
  -cipher 'ECDHE-RSA-AES128-GCM-SHA256@SECLEVEL=0' </dev/null 2>&1 | grep -i alert
```

### Enrolling or revoking a device's client certificate (ADR-0063)

A client certificate is the one credential this edge checks that a scanner can neither guess nor
brute-force, and it is what publishes `vaultwarden` and `immich`. **Every change has two halves, and
neither alone is a revocation:**

- **git controls the PIN.** `waf.tf` derives the admitted SHA-256 fingerprints from
  `cloudflare_client_certificate.device[*]`, one per `client-certs/<device>.csr`. Adding a device =
  generate its keypair where you will install from, commit the CSR (`client-certs/README.md`),
  `mise run tf-cloudflare-apply`. Deleting the CSR removes that fingerprint at the next apply.
- **the API controls the CERTIFICATE.** A CSR deleted from git stops being ADMITTED; it does not
  stop being ACTIVE, and every active certificate holds one of the zone's 100 quota slots. Revoke it
  in the dashboard (`SSL/TLS › Client Certificates`) as well — the Terraform resource has no revoke
  attribute.

```bash
openssl req -new -newkey rsa:2048 -nodes \
  -keyout ~/.config/mtls/<device>.key -out terraform/cloudflare/client-certs/<device>.csr \
  -subj "/CN=<device>/O=homelab"
mise run tf-cloudflare-apply
terraform -chdir=terraform/cloudflare output -raw mtls_client_certificates \
  | jq -r '."<device>"' > ~/.config/mtls/<device>.crt
openssl pkcs12 -export -legacy -inkey ~/.config/mtls/<device>.key \
  -in ~/.config/mtls/<device>.crt -out ~/.config/mtls/<device>.p12
```

The `.p12` is what the app takes — Bitwarden when you set the self-hosted server URL, Immich under
"SSL client certificate [EXPERIMENTAL]" **before** the first login. An expired certificate (10 years)
and a fingerprint that is in git but no longer admitted both look identical from the client: "cannot
reach the server". The pair that tells them apart is the two-`curl` probe in
`terraform/cloudflare/README.md`'s ADR-0063 cutover — one without the certificate (expect `403`), one
with it (expect `200`).

## Terraform (PVE/Talos provisioning only)

State is in R2 — two roots, two keys in the same bucket: `terraform/terraform.tfstate` and `terraform/cloudflare/terraform.tfstate` (ADR-0020). PVE credentials come from the global chezmoi `env.d` (interactive shell). Anything that READS STATE needs the R2 credential, which only `scripts/bin/terraform` has (ADR-0011, #361); `## Secrets` in `CLAUDE.md` records why it is not in the environment.

```bash
terraform -chdir=terraform fmt -check      # no state access, so no credential
PATH="$PWD/scripts/bin:$PATH" terraform -chdir=terraform validate
PATH="$PWD/scripts/bin:$PATH" terraform -chdir=terraform plan
mise run tf-apply                          # gated apply: clean tree + ff-only pull + plan review

# Cloudflare edge (Access + tunnel) — its OWN root and state (ADR-0020), same gate:
PATH="$PWD/scripts/bin:$PATH" terraform -chdir=terraform/cloudflare validate
mise run tf-cloudflare-apply               # read terraform/cloudflare/README.md BEFORE the first run

# Archive either root's state by hand (the gate does both after a successful apply):
mise run tf-snapshot                       # main root
mise run tf-snapshot terraform/cloudflare  # edge state
```
