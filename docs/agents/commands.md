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

## The GPU

Both GPU apps (jellyfin, immich-ML) pin cp-1 with an inline `nvidia.com/gpu` limit, so a cp-1 outage means those two pods are Pending until it returns — accepted (ADR-0039 retired the CPU-form switch: the CPU form had nowhere to run). The device runbook is `docs/gpu.md`, including the ordering rule for resetting cp-1's Tesla P4 after a hard VM reset — that one is a PVE-host operation.

```bash
mise run vmq 'DCGM_FI_DEV_GPU_UTIL'          # the device is alive and doing work
kubectl get node home-cp-1 -o jsonpath='{.status.allocatable.nvidia\.com/gpu}'   # 4
```

## Cluster audits (ADR-0016)

Objects that exist in the cluster but are declared nowhere — namespaces, volumes that outlive their claim, claims nothing accounts for, and the TrueNAS datasets behind them. None is part of `scripts/validate.sh`: that pass is offline by design, and these need a cluster. All of them exit 1 on anything found and 2 when they cannot run.

```bash
mise run ns-audit
mise run pv-audit
mise run pvc-audit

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

`pg`'s own recovery points: `kubectl -n database get backup -l cnpg.io/cluster=pg`. The
retired `pg-cluster`'s 671 objects are ownerless and labelled `cnpg.io/cluster=pg-cluster`
until #526.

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

Destroying the retired identity — the step that makes the pre-rotation ciphertexts in Git history
worthless — is #468, after the secrets inside the files have each been rotated (ADR-0054 D5).

Two things that look like failures and are not. `SOPS_AGE_KEY_FILE` is the **first** identity
source, not the only one: sops also reads `~/.config/sops/age/keys.txt`, so "the old key still
decrypts" is that fallback whenever the default file holds both identities — move it aside to
test honestly. And a PQ public key is ~1959 characters with digits in it, so
`grep -o 'age1[a-z0-9]*'` truncates it; take the `# public key:` line instead.

## Rotating a secret that a party outside the cluster also holds

Two secrets here are read by something that is not Flux, so editing the file alone breaks a live
integration. Both were rotated on 2026-12-05 after betterleaks found their **pre-rotation plaintext
in git history** — the plaintext `token:` in `96ae7ec` and the private key in `8c2011a`'s authelia
ConfigMap — which is why they had to be replaced rather than merely re-encrypted. A third, the
`github-ci` ntfy token at the end of this section, is read by GitHub Actions instead of by another
service, and has the same shape: the file alone is not the rotation.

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
gh api -X PATCH repos/2017fighting/home-ops/hooks/652318260 \
  -f "config[url]=https://flux-webhook.example.com<path from step 2>" \
  -f "config[secret]=$(sops -d infrastructure/flux-webhook/webhook-secret.sops.yaml \
        | uv run --quiet python -c 'import sys,yaml;print(yaml.safe_load(sys.stdin)["stringData"]["token"])')"
gh api -X POST repos/2017fighting/home-ops/hooks/652318260/pings    # 204 = GitHub accepted it
gh api repos/2017fighting/home-ops/hooks/652318260 --jq .last_response  # 200 OK = the cluster did
```

Both checks are needed: the ping's `204` only says GitHub queued the delivery, and it is
`last_response` that carries what the cluster answered. A `401` there means the two sides disagree
— check the URL *and* the secret, they are one token and go stale together. Pushes during the
window are not lost: the GitRepository polls every 5 minutes, the webhook only makes it immediate.

### The authelia OIDC signing key

`apps/authelia/authelia-oidc-jwks.sops.yaml` holds `oidc.pem`, mounted as `fileContent` by
`apps/authelia/helmrelease.yaml`. A new key invalidates every already-issued token; clients re-fetch
the JWKS themselves, so the visible cost is one re-login per user. Verify the served modulus
equals the new key's rather than assuming the rollout did it:

```bash
(umask 077; openssl genrsa -out /tmp/oidc.pem 4096)
sops edit apps/authelia/authelia-oidc-jwks.sops.yaml      # replace the whole PEM body
oxfmt --write apps/authelia/authelia-oidc-jwks.sops.yaml
kubectl -n authelia rollout status deploy/authelia

# The JWKS lives at /jwks.json on the authelia host — NOT at the usual
# /.well-known/jwks.json. The kid is derived from the key, so a new key is a new
# kid, and n is the modulus: 683 base64url chars = 4096 bits.
curl -s https://authelia.example.com/jwks.json | jq -r '.keys[] | "kid=\(.kid) n_chars=\(.n|length) e=\(.e)"'
# kid=ed74e6-rs256 n_chars=683 e=AQAB        (the 2026-12-05 rotation)
```

### The CI → ntfy publisher token

`.github/workflows/validate.yml` pushes one notification when validate fails on `main` (a red main
stalls the automerge backlog behind it — 18 hours on 2026-12-07). It publishes as the `github-ci`
identity, which lives in `apps/ntfy/ntfy-secret.sops.yaml` as a user plus an `NTFY_AUTH_TOKENS`
entry, with `wo` on the `github-ci` topic in the ConfigMap beside it. GitHub holds the same token as
two repository secrets, `NTFY_URL` (the topic URL) and `NTFY_TOKEN`:

```bash
# the token out of the SOPS file, never echoed
sops -d apps/ntfy/ntfy-secret.sops.yaml \
  | uv run --quiet --with pyyaml python -c 'import sys,yaml;print([t for t in yaml.safe_load(sys.stdin)["stringData"]["NTFY_AUTH_TOKENS"].split(",") if t.startswith("github-ci")][0].split(":")[1])' \
  | gh secret set NTFY_TOKEN --repo 2017fighting/home-ops
gh secret set NTFY_URL --repo 2017fighting/home-ops --body https://ntfy.example.com/github-ci
gh secret list --repo 2017fighting/home-ops
```

Rotation order is the opposite of the webhook's: the CLUSTER first (`sops` edit → merge, where the
reloader's rolling restart makes ntfy re-sync users and tokens into postgres on start), GitHub
second. A new token sent to an ntfy that still holds the old one is a 403 in a job whose whole
purpose is to say something when a run is red, so nobody would notice. An unset secret is not an
error either — the job prints `NTFY_URL is not set` and exits 0 — which is what a fork gets.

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

The edge answers differently per PoP, and "differs per PoP" is the easiest wrong conclusion here — it cost two reverts of a working gate on 2026-11-29. Pin the measurement before believing it (the general rule is in the global instructions: confounded probes invent bugs). `docs/edge-debugging.md` is the probes. There is no task to run: `mise run enroll-canary` retired with the Egress Gate (ADR-0051) — with three public names, no redirect rule reads `$my_vps` any more, so the list only decides the WAF skip and a PoP disagreeing about it is a challenge nobody solves, not a 302.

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
  -subj "/CN=<device>/O=raenzo"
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
