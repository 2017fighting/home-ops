# Node-level registry credentials: one ghcr identity per node, inherited by every pod

Status: **Accepted** (2026-11-13) and applied the same day: every row of the gate below passed — a package
that is genuinely private was pulled by a node that had never held it, and served to a second node by a
peer in 261 ms. Amends [ADR-0027](0027-spegel-peer-image-distribution.md) **D1** and annotates
[ADR-0026](0026-registry-retired-images-from-upstream.md)'s "zero credentialed pulls" conclusion — it
supersedes neither: no registry returns, no second image source appears, and Spegel's own property is
untouched.

## The problem

After ADR-0026 (retirement, #229) — which deleted the declaration and took the credential file out of the
repo — the cluster had **no image credentials at all**, and that was recorded as a *property*, not a gap.
(#228, the appliance-side half, never ran: the app is stopped but present, and both PATs still answer.
That is what makes D6 below possible, and it is why "the credentials were revoked" is a sentence to
check against GitHub, not one to copy.)

- `kubectl get secrets -A --field-selector type=kubernetes.io/dockerconfigjson` → nothing, in any
  namespace.
- `/etc/cri/conf.d/cri.toml` on every node carries an empty `registry.configs` table, and the only
  `hosts.toml` in the mirror directory (`/etc/cri/conf.d/hosts/_default/hosts.toml` — written by Spegel's
  init container then, by Talos since ADR-0027 D6) names a NodePort mirror and no `authorization` —
  ADR-0027 D1's "mirror requests carry no credentials", verbatim.
- The last credential in the system, zot's `credentials.json` (Docker Hub + ghcr PATs), left with the
  retired cache — out of the repo in #229, and out of service when the app was stopped. The token itself
  is still valid (D6).

It worked because every image was public. Measured 2026-11-13 with an **anonymous** ghcr token
(`/token?scope=repository:2017fighting/<pkg>:pull`), manifest `GET` per tag:
`autosubs:1.0.0`, `hath-rust:v1.19.0-r1`, `javdb-rss:1.2.0`, `qui:v1.35.0`, `remote-agent:0.8.1` → `200`;
`neokikoeru` and `oh-my-mdc` → anonymous `tags/list` 200. Not one of the seven app images needs a
credential today.

So the trigger is the first image that is *not* public. Three routes existed:

1. **Publish the package.** Cheapest, and the only one that costs the cluster nothing — but it is not
   always available (a package can contain data that must not be world-readable).
2. **Per-pod `imagePullSecrets`.** The common Kubernetes answer, and the one ADR-0027 D1 forbids.
3. **Node-level containerd credentials.** One identity per node, applied by containerd to every pull
   from that registry endpoint.

## The decision

**D1 — The credential belongs to the node, not to the pod.** Talos 1.13+ expresses this as a
`RegistryAuthConfig` document; its own field description is the scope, quoted so nobody has to infer it:
*"The authentication configuration will apply to all image pulls for this registry endpoint, by Talos or
any Kubernetes workloads."* That is the whole mechanism — it lands in the CRI plugin's
`registry.configs.<host>` table in `/etc/cri/conf.d/cri.toml`, so it covers kubelet pulls, every
namespace, every pod that will ever exist, and it needs nothing in any manifest. The legacy v1alpha1 map
spelling (`machine.registries.config.<host>.auth`) feeds the same table and is the diagnosis if the
document ever stops arriving.

**D2 — Why not per-pod secrets (the mechanism ADR-0027 forbids).** Because on this cluster they would be
theater. A pod secret authenticates the *pod's* pull; it does nothing about the path that actually serves
the image, since Spegel answers mirror requests **without credentials** — any image a node holds is
pullable by any pod, `imagePullSecrets` or not. Two mechanisms would then disagree about who may pull
what, and the weaker one (the mirror) wins silently. One node identity, stated once, is the honest
spelling of the same reality. It also cannot be forgotten: a new app dir, a `kubectl run`, a CronJob
added at 3 a.m. all inherit it.

**D3 — Scope: ghcr.io now; Docker Hub wired, off until its pair exists.** Every image this repo pulls
besides Docker Hub's lives under `ghcr.io/2017fighting` (7 apps) or upstream public registries
(`quay.io`, `registry.k8s.io`, `factory.talos.dev`). Docker Hub is supported by the same documents but
gated on the credential's presence, and it is written under **both** host spellings — `docker.io` and
`registry-1.docker.io` — because containerd looks the credential up by the endpoint it contacts, and the
`docker.io`-only form silently authenticated nothing in
[talos#10617](https://github.com/siderolabs/talos/issues/10617). An unused key in the configs map is
inert, so the pair costs one duplicated block and removes the guess.

**D4 — The credential never sits in git in the clear, and a missing one fails the gate.**
`terraform/registry-credentials.sops.yaml` beside the PVE root (the Cloudflare root's pattern, ADR-0020),
decrypted by `mise run tf-apply` into `TF_VAR_*` **inside that process only**. `ghcr_token` has **no
default**, so a checkout without the credential fails loudly at `plan` instead of converging all three
nodes back to anonymous pulls — the failure mode that matters here, because Talos apply-config reconciles
in place and reports success either way, and public images keep pulling fine, so nothing would look
wrong until the first private one (ADR-0011's reasoning, one layer down).

**D5 — The blast radius is stated, not mitigated away.** Every pod on every node can pull every package
this identity can see. That is a real widening: "private" becomes a fact about the cluster's *outside*,
not its inside, and a compromised workload can `docker pull` those packages through its node. It is
accepted for the same reason D2 rejects the alternative — the mirror already grants that reach for
anything cached, and a node identity that is read-only (`read:packages`, no `write`) cannot be used for
anything but reading. The token lives in exactly two places besides SOPS: each node's machine config
(root-only, and a `SecretDocument` — `talosctl get machineconfig` prints the document, not the token) and
the R2 state, which is the unavoidable half since the node config is the only place a node-level
credential can live. Rotation = `sops edit` + `mise run tf-apply`; containerd re-reads its config on the
next pull, no node restart.

**D6 — The credential is REUSED, not minted, and it was never revoked.** Both values were recovered from
git history — `git show 82afbdb^:truenas/zot/credentials.sops.yaml`, the file #229 deleted — so the
cluster's new node identity is the retired cache's own upstream identity, checked live on 2026-11-13
rather than assumed: the ghcr token answers `GET /user` `200` as `2017fighting`, is a **classic** token
with `x-oauth-scopes: read:packages` and no other scope, and the Docker Hub `dckr_pat_…` pair answers
`POST hub.docker.com/v2/users/login` `200`. That has a consequence the record has to follow: **#228's C5
leg — "revoke the Docker Hub and ghcr PATs" — never ran** (the issue is still open; the appliance app is
stopped but present), and it no longer means what it said. Revocation of these two is now a *rotation*
(mint a replacement, `mise run tf-apply`, revoke the old one), not a cleanup step, and #228 keeps only the
appliance-app-and-dataset leg. If the token is worse than believed at rotation time, the fix is a
fine-grained `Packages: read` token — the documents do not care which kind it is.

## The verification gate

The property to prove is the vendor's sentence, end to end — not that a document parses. Protocol, with
the mechanism split so a failure names its own cause:

1. **Config landed** — `talosctl -n <node> read /etc/cri/conf.d/cri.toml`: `registry.configs` must now
   carry `ghcr.io` with an `auth` table, and `registry.config_path` must still be
   `/etc/cri/conf.d/hosts` (the mirror directory, untouched by this change: the auth lives in the other
   file — and since ADR-0027 D6 the mirror files there are Talos's, not Spegel's).
2. **A private ref** — one anonymous cannot fetch. The test subject was already there:
   `ghcr.io/2017fighting/bark-forwarder` is private (anonymous token issued, request `403`) and is
   referenced by no workload, so proving this cost nothing and required no visibility flip — which is
   good, because this account's GitHub package-visibility API answers `404`, so "privatize oh-my-mdc
   temporarily" would have needed the web UI. The package was never modified.
3. **Cold pull on a node that does not hold it** — proves the credential reaches containerd. A `403` here
   would mean the document never reached `registry.configs`; a mirror miss that does not fall through
   would mean the NodePort path is the problem instead.
4. **The same ref on a second node** — must be served by Spegel: the serving peer's hit counter moves and
   the pull is an order of magnitude faster. This is the row that proves credentials did not turn the
   mirror into a second source or break it.
5. **Cleanup** — delete the test pods, in an EXISTING namespace (a fresh one fails `mise run ns-audit`).

Measured **2026-11-13**: the config applied with `tf-apply`, then pods pinned with `nodeName` (never in
parallel), wall clock from the kubelet's own `Successfully pulled image … in Ns` and from containerd's
`PullImage` / `stop pulling image` pair on the node.

| step | result |
|---|---|
| `cri.toml` `registry.configs` | all three nodes: `ghcr.io` **and** `registry-1.docker.io`, each with its own identity. The Docker Hub pair, written under both spellings, rendered as ONE table — Talos folds the `docker.io` alias into `registry-1.docker.io`, the endpoint containerd actually contacts, so the spelling that mattered is the one that survived |
| anonymous pull of the private ref | `ghcr.io/2017fighting/bark-forwarder:v1.2.0` / `:v1.1.0` → **403** |
| cold pull, node A (WAN, credentialed) | `cp-0` **8.32 s** for `:v1.2.0` (3.5 MB); `cp-1` **10.43 s** for `:v1.1.0` — both private, both confirmed absent from every node immediately before |
| the same ref, node B (Spegel peer) | `cp-2` **261 ms** for `:v1.1.0`: containerd `PullImage` at `09:11:18.420` → `stop pulling … bytes read=2794363` at `.681`, kubelet event **276 ms** — ~40× the WAN row. `cp-1`'s Spegel recorded `spegel_mirror_requests_total{cache="hit",registry="ghcr.io"} 1` with `spegel_mirror_last_success_timestamp_seconds` at that second, and `miss 3` for the three cold pulls |
| cleanup | the four `regcred-proof` pods deleted from `whoami`; the package itself was never touched |

**One finding this apply forced, recorded in ADR-0027's second addendum — whose causal story there was
later CORRECTED (addendum 3), and is corrected here too:** restarting containerd — which `tf-apply` does
whenever `cri.toml` must be regenerated — kills Spegel's containerd event stream and Spegel exits, but it is
**Talos, not Spegel,** that empties the mirror directory: `files.CRIConfigController` deletes every
directory under `/etc/cri/conf.d/hosts` it did not generate from `machine.registries`, on every
machine-config apply. The pod's init container is what would have put Spegel's file back, and it does not
re-run on a container restart — so `/etc/cri/conf.d/hosts` stays empty until the DaemonSet's pods are
recreated. It happened in this very apply: the gate's first pulls went to the WAN with zero mirror traffic
until `kubectl -n spegel rollout restart ds/spegel` restored the config on all three nodes. So the gate
reads `hosts.toml` too, not only the credential's own row — peer distribution is silently *disabled*, not
broken, by any CRI restart. Since ADR-0027 D6 the directory is machine config's, so neither half of that race
remains; since #244 `mise run spegel-verify` asserts it on every node after every apply.

## Accepted consequences

- **Private packages are cluster-public.** Any pod can pull them; a namespace boundary is not an image
  boundary. Apps that must not be pullable by a compromised sibling need a different control than
  visibility (see the ADR-0027 D1 note in "what a future reader would otherwise break").
- **The R2 state now carries the token.** It already carried cluster-admin material (CA, Talos client
  key), so the trust statement is unchanged in kind; it is a credential in state all the same, and
  `mise run tf-snapshot` archives encrypted copies of exactly this file.
- **A missing credential is loud at the gate, silent in the cluster.** `mise run tf-apply` refuses to
  run without the SOPS file; a bare `terraform plan`/`apply` will ask for `TF_VAR_ghcr_token` and stop
  too, because the variable has no default. The one silent path left is applying a plan made *before*
  the credential existed — the same stale-checkout trap ADR-0011's gate exists for.
- **Docker Hub pulls change character even when nobody wants a private Hub image**: an authenticated
  pull is billed to the account's rate limit instead of the shared anonymous one. The pair is present
  from the start (D6), so every pod's Hub pull is now authenticated — which is also why a Hub-side rate
  limit can no longer be debugged as "anonymous shared bucket".
- **The reused PAT predates this decision, so its history is not this ADR's to vouch for.** It was minted
  for the pull-through cache, lived in that appliance's `credentials.json` and in an encrypted file in git
  — the same two surfaces the node config and the R2 state are now. Nothing about that history got worse;
  saying it out loud is the point.

## What a future reader would otherwise break

- **Do not add `imagePullSecrets` "for the private image".** ADR-0027 D1 still forbids it, and D2 above is
  why: the mirror path ignores them, so they buy the appearance of isolation and nothing else. The node
  identity is the credential; if a workload must not see a package, that is a policy/network question,
  not a pull-secret one.
- **Do not write Docker Hub as `docker.io` alone.** talos#10617 is the recorded failure — the CRI path
  contacts `registry-1.docker.io`, so both keys are written on purpose. Deleting the "duplicate" is how
  Hub authentication silently disappears.
- **Do not move the boot set onto a private image because "the node has credentials now".** The credential
  does reach kubelet/installer pulls, which makes it *possible* — and would make the boot path depend on
  one token being valid and unrotated, a new single point of failure in the one place ADR-0026 decided
  the WAN alone should be enough.
- **Do not restrict `mirroredRegistries` "to keep the credential private".** Spegel never had the
  credential (D1 of its ADR); restricting hosts only changes *which* registries get a mirror, not who
  authenticates — and a per-host restriction would silently drop peer distribution for the others.
- **Deleting `registry-credentials.sops.yaml` is not the off switch.** `mise run tf-apply` dies naming the
  file, which is intended. Turning the credential off means deleting the `RegistryAuthConfig` documents
  from `terraform/control-plane.yaml.tpl` and applying — a decision, with this ADR to update.

## Addendum (2026-11-13, after #240 merged): what actually restarts containerd — and what therefore hits #239

`config_patches` is state, and what it stores is the patch **text**: editing a comment in
`terraform/control-plane.yaml.tpl` makes `terraform plan` report the three
`talos_machine_configuration_apply` resources as in-place updates. That is not drift and not a reason to
panic-apply — it is the patch string being compared verbatim. This ADR's own comment rewording did exactly
that after the merge.

Applying it costs nothing observable, because Talos merges the patch into a config whose parsed value did not
change: **no node is reconfigured and containerd is not restarted** (verified: after converging that
comment-only diff, `/etc/cri/conf.d/hosts/_default/hosts.toml` was still present on all three nodes and the
Spegel pods still showed `RESTARTS 0`).

The trigger for the containerd restart is therefore an **effective** machine-config change — these
`RegistryAuthConfig` documents themselves, the `20-customization.part` flip, `machine.install.image`, a node
label. Then `cri.toml` is regenerated and containerd restarts; Spegel's event stream dies and the pod is
restarted by the kubelet. Both halves were observed on 2026-11-13: the credential apply hit it, the
comment-only apply did not.

What that restart used to cost — the mirror directory emptied on every node and the DaemonSet recreation — is
ADR-0027 addendum 3's subject, and both halves of its fix are in place: D6 (the directory is machine
config's, so the controller that prunes it is the one that generates it) and D7 (`mise run spegel-verify`,
which `tf-apply` runs as its last step).

The practical rule is therefore now: **after an apply that changes the machine config for real, the apply
ends green only if `spegel-verify` passed on every node — that is the check, not a step to remember; after a
comment-only apply, expect a clean plan and touch nothing.**
