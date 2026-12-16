# The LAN registry is retired: images come from upstream, and the claim that justified it was never measured

Status: **Accepted (2026-11-13) and implemented in full.** **Amended 2026-12-16: `docs/superpowers/` is gone.** ADR-0087 deleted the record ADR-0028 had frozen, so the two body sentences below that name it ("the record must keep saying it", and the harbor names it still contains) are statements about a tree that no longer exists; they are left as written, and `git log --diff-filter=D -- docs/superpowers` is where that content now lives. Nothing else in this ADR changes: the registry's retirement, its measurement and its tombstone's own retirement are unaffected. The measurement gate passed on every row
and the `cp-2` reboot proved the boot path; see "The measurement gate". Proposed 2026-11-12. On
acceptance this supersedes
[ADR-0022](0022-truenas-apps-declared-in-repo.md): that ADR's decision ("the registry app is declared in
this repo and applied over the TrueNAS API") does not turn out to have been wrong, it stops having a
subject, because there will be no registry app to declare. ADR-0006's footnote ("mirrored names must be
written literally") loses its reason and gets annotated in the same change. The *speed* half of the
registry is replaced by peer distribution, deliberately as a **second** change: see "Why Spegel is not
part of this".

## The problem

`harbor.example.com:8443` — a zot app on the TrueNAS VM, declared in `truenas/zot/` — has been doing two
jobs that were never separated, because one sentence held them together:

1. **A cache.** Pulls from `cp-2` were slow (that machine was the router's MAC-filtered one), so a LAN
   pull-through cache was stood up to fetch on every node's behalf.
2. **The only route to any image at all.** `docs/registry.md` asserted that "nodes cannot pull upstreams
   directly … cp-2 has no WAN at all", which made the cache the single image source: every pod image is
   rewritten onto it at admission by the Kyverno `registry-proxy-cache` ClusterPolicy, and seven system
   images are pinned to it in the Talos machine config, including the OS itself.

Job 1's premise is gone. Direct egress stopped being a property of a machine in ADR-0024 and became an
**Egress Identity** in ADR-0025, so no workload needs pinning to `cp-2` to get it. Job 2's premise is the
subject of this ADR, and it turns out to have been **assumed from its own symptoms** — see the next
section. What is left is a single point of failure that presents as a cluster-wide CNI-looking outage,
a NAS that is supposed to be storage and nothing else, and roughly a dozen artefacts that exist only to
serve it.

## What the record actually says

This matters more than the decision, because the same mistake is available to the next reader.

- **No probe was ever recorded.** Nothing in the repo measures an upstream pull from any node. The claim
  is stated three times (`docs/registry.md:26-32`, `docs/adr/0022:10-11`, `CONTEXT.md` "Registry Host") and
  rests on three *failures* during the 2026-10-31 upgrade — etcd, then pause, then kubelet wedging on
  `cp-2`. A wedge proves a pull failed at one moment; it does not prove a node has no path out.
- **The claim was inverted in a single commit, without new evidence.** `terraform/control-plane.yaml.tpl`
  used to read "Nodes pull upstream directly … cp-2 reaches quay/ghcr/registry.k8s.io directly"; commit
  `032589f` replaced it with "cp-2 (MAC-filtered, no WAN)". The commit message calls the old comment
  "false on today's network" and cites the wedges — the same symptoms, read the other way.
- **The repo contains direct counter-evidence, in a comment and in running state.** The Kyverno policy
  excludes `headlamp` and `jellyfin` from its **ghcr** rule — and only from that one rule — with the note
  "nodes have WAN, proven by headlamp", and those two namespaces really do pull `ghcr.io/...` upstream
  names today. (The narrowness matters and is measured below: a `docker.io/` ref launched in `jellyfin` is
  still rewritten, so the correct sentence is "these namespaces prove an upstream `ghcr.io` pull", not
  "these namespaces are exempt from the rewrite".) `infrastructure/gpu-operator` says "cp-1 has WAN" for a
  first bring-up.
- **The mechanism the story needed was removed and the story survived it.** "cp-2 is different" was the
  router's MAC row (`nikki.@lan_access_control[0]`, `proxy=0`). ADR-0024 records that row being deleted
  first (#198); `infrastructure/cilium/l2-policy.yaml` records `cp-2` measuring as an ordinary L2 peer
  afterwards. Afterwards nothing at the router can tell the nodes apart, and the per-node claim was left
  standing anyway.
- **The two descriptions of `cp-2` were never compatible.** ADR-0024 calls it the machine the router
  *excludes from proxying* (the most direct node, not the least connected); `docs/registry.md` calls it
  the machine with no WAN. That conflation is a vocabulary failure, and this ADR fixes it in the glossary
  (**Proxied Egress** vs **Direct Egress**) instead of restating it.

The honest reading: the registry was built on a real observation (pulls failed on `cp-2` during an
upgrade) and an unmeasured generalisation (therefore no node can reach an upstream). The observation was
true; the generalisation cost a VM's worth of infrastructure and a cluster-wide SPOF, and it also drafted
seven system-image pins that *by themselves* became a second source of wedges ("un-pinned kubelet was the
third wedge") — a fix that manufactures the failure class it was meant to prevent.

## Decision

**D1 — There is no LAN registry.** `truenas/zot/` is deleted, the Kyverno `registry-proxy-cache`
ClusterPolicy is deleted, and the five `registryAliases` in `renovate.json5` are deleted. Upstream images
are written with their upstream names, in git, and nothing rewrites them. The ClusterPolicy was the repo's
only `kyverno.io` object, so the engine goes with the policy — its HelmRelease, build root, HelmRepository
and pivot rows — rather than leaving a webhook and three controllers deciding nothing (#225).

**D2 — The Talos machine config stops naming the registry.** `machine.install.image` and
`terraform/main.tf`'s `nvidia_patch` go back to `factory.talos.dev/installer/<schematic>:<talos>` (they
must stay written: the schematic carries `iscsi-tools` / the NVIDIA extensions). `kubelet`, `etcd`,
`coreDNS` and `kube-apiserver`/`-controller-manager`/`-scheduler` go back to **Talos defaults** — the pins
existed only to route through the mirror, and each of them was a hand-written copy of a version Talos
already derives from `talos_version` / `k8s_version`. The single `machine.registries.mirrors` entry
(`registry.k8s.io` → the registry's root-hosted `pause`/`etcd` copies) is **deleted, not repointed**:
containerd goes upstream, and `scripts/warm-registry.sh`'s root push machinery, its `crane` dependency and
its zot-wedge detector go with it.

**D3 — The pre-upgrade check survives; the warming does not.** `scripts/warm-registry.sh` becomes
`scripts/verify-images.sh` (`mise run verify-images`): read-only, it walks the same per-minor `kube-*`
chain and both schematic tags and runs `talosctl image pull` on every node, failing loudly if a node cannot
hold the target set. #166's lesson — "a manifest that answers 200 proves nothing, pull it on every node" —
is the half worth keeping; a cache that must be pre-filled is what is being deleted.

**D4 — A tombstone gate, because nothing checks image names today.** `scripts/validate.sh` gains one
assertion: the literal `harbor.example.com` and the path `truenas/zot` may not appear under `apps/`,
`infrastructure/`, `clusters/`, `terraform/`, `renovate.json5` or `.mise/`. `docs/` is exempt (ADRs and
the `docs/superpowers/` record must keep saying it), and `scripts/` is exempt until C5 closes — see D6.
Today's gate would have let a *partial* de-mirroring pass green, which is the one failure mode this change
can realistically produce; the assertion is tightened to a repo-wide ban as C5's last commit. **Superseded at
C5 — the gate was deleted with its subject, not tightened** (Addendum).

**D5 — `scripts/tn-api.py` outlives the change.** It is the rollback lever (C4 stops the appliance app
instead of deleting it, and `start` is what makes that a real lever) and the only clean path to delete the
app and the `nova/data/cache/zot` dataset later. It, its vendored zot schema and its contract test are
deleted in C5, not C3 — done, #228.

**D6 — The appliance removal is a dated follow-up, 14 days after C4** (the C5 step below).
Stopped-but-present is a deliberate divergence between git and the appliance, recorded in the
follow-up issue, and it is also the window in which the two upstream credentials in
`truenas/zot/credentials.sops.yaml` stay valid. They are revoked at C5, together with the dataset.

**D7 — The decision is gated on a measurement, not on this argument.** See "The measurement gate". If the
numbers do not hold, C2 does not happen and this ADR stays Proposed.

## Why Spegel is not part of this

Spegel is the replacement for the speed half, and it is a separate change with its own ADR. The rationale
for the separation: Spegel is a second mechanism with its own bootstrap problem (its own image must be
pullable before the peers exist), its own Talos integration (`discard_unpacked_layers = false`, the
`/etc/cri/conf.d/hosts` config path, a privileged namespace, and an init container that *clears* that
directory), and its own security property (mirror requests carry no pull credentials, so any cached image
becomes cluster-pullable). Shipping it with the removal means a wedge in
the proof step has two candidate causes. The retirement does not need it: upstream pulls are the baseline
this ADR proves, and Spegel can only improve on a baseline that already works.

## The measurement gate

Protocol (run at C2, before the Terraform flip; this section is the ADR's evidence). The loop is four
commands per image, so it is reproducible without a committed script — absence, timed pull, presence,
digest:

```bash
IP=<node-ip>; REF=ghcr.io/oras-project/oras:v1.3.0; NS=cri
talosctl -n $IP image list --namespace $NS | grep -F "$REF"   # must print NOTHING
talosctl -n $IP image pull --namespace $NS "$REF"             # wall clock = the measurement
talosctl -n $IP image list --namespace $NS | grep -F "$REF"   # now present, with its size
crane digest "$REF"                                           # must equal the stored sha
```

`--namespace system` for `etcd`, `kubelet` and both installers (containerd's image namespaces are
separate); `cri` for everything else. Both installers were pulled on every node, not only the one that
boots each schematic, because the pinned set is a set.

Measured **2026-11-12** on the running cluster (`v1.14.5`, k8s `v1.35.10`), all three nodes, one node
at a time (never in parallel — a queued pull measures the queue). Every image below was confirmed ABSENT
from that node's own `talosctl image list` immediately before its pull, so every number is a cold pull.
The wall clock is the whole `talosctl image pull` call: DNS, TLS, manifest/index resolution and the
download. That is why the small images are the SLOW rows (11 s for 12 MB, 2.7 s for 64 MB): under ~30 MB
the number is the path's latency (a multi-arch index is several round trips), not the line's bandwidth.
Do not divide these into a "WAN speed" — the 632 MB row (44 s) is the one that says anything about
throughput, and what it says is "about 14 MB/s on the proxied path, from the worst-connected node".

| what | image (amd64 size) | `cp-0` | `cp-1` | `cp-2` | served by |
|---|---|---|---|---|---|
| uncached `ghcr.io` | `ghcr.io/oras-project/oras:v1.3.0` (12 MB) | 10.9 s | 10.9 s | 10.7 s | upstream |
| uncached `quay.io` | `quay.io/kiwigrid/k8s-sidecar:2.8.0` (29 MB) | 9.0 s | 9.6 s | 9.5 s | upstream |
| uncached `docker.io` | `docker.io/traefik/whoami:v1.10.3` (2.9 MB) | 11.0 s | 11.1 s | 11.0 s | upstream |
| `registry.k8s.io`, uncached tag | `registry.k8s.io/pause:3.9` (322 kB) | 8.9 s | 8.5 s | 8.5 s | upstream, after a mirror miss |
| pinned set: `etcd` | `registry.k8s.io/etcd:v3.7.2` (22 MB) | 10.2 s | 9.8 s | 9.9 s | upstream, after a mirror miss |
| pinned set: `kube-apiserver` | `registry.k8s.io/kube-apiserver:v1.35.10` (28 MB) | 1.9 s | 1.8 s | 1.8 s | upstream, after a mirror miss |
| pinned set: `coredns` | `registry.k8s.io/coredns/coredns:v1.15.0` (25 MB) | 1.8 s | 10.5 s | 10.8 s | upstream, after a mirror miss |
| pinned set: `kubelet` | `ghcr.io/siderolabs/kubelet:v1.35.10` (64 MB) | 2.7 s | 2.7 s | 2.7 s | upstream |
| pinned set: installer, iscsi schematic | `factory.talos.dev/installer/c9078f94…:v1.14.5` (147 MB) | 18.4 s | 18.7 s | 12.5 s | upstream |
| pinned set: installer, nvidia schematic | `factory.talos.dev/installer/4ba64c42…:v1.14.5` (632 MB) | 44.0 s | 41.3 s | 36.2 s | upstream |
| whole set, cold | 10 images, ≈960 MB | 118.8 s | 124.9 s | 113.6 s | — |
| **the boot path** | `cp-2`, rebooted 2026-11-13 after the flip: etcd `Running/OK` at +19s, kubelet `Running/OK` at +25s, node `Ready`; post-reboot DaemonSet pulls were all upstream (`docker.io/timberio/vector`, `ghcr.io/truenas/truenas-csi`, `quay.io/k8tz/k8tz`), and **no node pulled from the registry that day** (per-node `image list` CREATED audit) | — | — | — | upstream |

Read together: **no node failed, so the abort rule did not fire.** `registry.k8s.io/pause` and `etcd` both
came down from upstream on all three nodes, `cp-2` among them — the node the old claim said had no WAN.
The pull half of the gate is cleared; the boot-path row is the only one left, and it is left on purpose: a
successful pull is not a boot, which is why D7 reboots `cp-2` at C2 (#224) instead of trusting this table.

DNS is in every row: resolution failing is how these pulls fail, and none did. (All three nodes resolve
through the local stub `127.0.0.53` with search domain `lan`; a pull proves DNS + TCP + TLS + content in
one measurement, which is why there is no separate socket probe here.)

**The `registry.k8s.io` caveat, stated so it is not read past.** The machine config still points
`registry.k8s.io` at the registry, so a ref the mirror HOSTS is a LAN pull and this table would be lying
about it. The tags above were chosen so the mirror does not host them (`crane manifest --insecure
harbor.example.com:8443/pause:3.9` → `MANIFEST_UNKNOWN`; the mirror's root serves only `pause:3.10.2` and
`etcd:v3.7.3`), which makes those rows an upstream measurement with one extra hop: containerd tries the
mirror, the mirror answers 404, containerd falls through to `registry.k8s.io`. What rules out "the mirror
answered anyway" is the digest — the index the nodes stored is byte-identical to the upstream one
(`pause:3.9` → `sha256:7031c1b2…`, `etcd:v3.7.2` → `sha256:7c6c2398…`).

**The one row the mirror really does own is the tag that boots — resolved 2026-11-13.** `pause:3.10.2`
was already resident (and `pinned`) on all three nodes, so it could not be measured cold without
evicting a live system image. What the flip-day check proved instead, with the mirror entry deleted from
all three machine configs: the upstream-named `registry.k8s.io/pause:3.10.2` ref pulls clean on every
node, and the resident copy's digest (`sha256:f548e0e8…`) is byte-identical to the index upstream serves
today — so the boot sandbox resolves to the same bytes whether the node has it cached or must fetch it.
A mirror-era `harbor.example.com:8443/pause:3.10.2` ref lingers in the content stores as residue; it is
unreferenced by any config and harmless.

**Admission was not suspended, and did not need to be.** The protocol above called for suspending the
Kyverno rewrite; this run left it installed (suspending it is a live-state edit, and a 10-second window of
rewritten-by-nobody pods is a worse risk than the measurement needs). The node-level pulls are containerd
pulls and never pass through admission at all, and for the pod-level proof (below) the namespace the policy
already excludes was used instead. What the pod-level proof DID discover, and what should be corrected in
this ADR's own vocabulary: the policy excludes `headlamp`/`jellyfin` from its **ghcr** rule only. A
`docker.io/` ref launched in `jellyfin` was rewritten to
`harbor.example.com:8443/dockerio/traefik/whoami:v1.10.2` and pulled from the registry, so "those two
namespaces pull `ghcr.io` upstream" is true, and "those two namespaces are excluded from the rewrite" is
not — the exclusion is narrower than the sentence. (That pod was deleted; no other object was touched.)

**Pod-level proof (2026-11-12, `jellyfin`, scheduled to `cp-2`).** A short-lived pod
`upstream-pull-proof` with `ghcr.io/stefanprodan/podinfo:6.10.0` (33 MB, held by no node, k8tz injection
suppressed with `k8tz.io/inject: "false"` so nothing else in the pod could pull). Result: the admitted pod
spec carries `ghcr.io/stefanprodan/podinfo:6.10.0` verbatim, the kubelet's events read `Pulling image
"ghcr.io/stefanprodan/podinfo:6.10.0"` → `Successfully pulled image … in 8.831s (Image size: 33147821
bytes)`, the running container's `imageID` is the upstream digest `sha256:c78ef84…`, and `cp-2`'s image
list gained the ghcr ref. So a pod in an excluded namespace pulls from upstream, with its upstream name
intact — what C1 makes true for every workload and C3 makes true with no policy installed at all. Pod
deleted afterwards; `jellyfin` is back to its own workload and nothing else in the cluster was touched.

Abort rule: any node failing `registry.k8s.io/pause` or `etcd` means C2 is reverted and this ADR stays
Proposed. `cp-2` is the node rebooted — it holds no workload whose loss is data loss, and etcd keeps quorum
at 2/3. Nodes are reconfigured one at a time (`mise run tf-apply`, plan reviewed each time), never all
three in one apply: `talos_machine_configuration_apply` reconciles in place with no reboot and no error, so
a wrong image is silent until the node is rebuilt or upgraded.

## Cutover

One change, four commits in one PR, ordered by how reversible each one is; C5 is a dated follow-up issue.

- **C1 — de-mirror the pod side (a no-op).** Every hardcoded pod-level ref goes back to upstream: the seven
  `quay.io` Cilium refs, `cnpg`'s operator image + `DEFAULT_IMAGE_NAME`, the operand `spec.imageName`, the
  `vchord` extension image (the one place admission never saw), `snapshot-controller` — and every comment
  that described the rewrite, because those comments are the prose version of the mechanism this ADR
  deletes, and a comment that says "Kyverno rewrites this to Harbor" outlives the code it describes. No app
  image ever named the mirror, so `apps/` carries comments only. While the Kyverno policy is still
  installed these refs are rewritten at admission exactly as before, so a normal reconcile verifies the
  commit. The `gpu-operator` TODO block (and its `nvcr`/`nvcrio` prefix typo) dies here too, keeping only
  the "cp-1 has WAN" fact it carried. Renovate's custom managers follow the names (`snapshot-controller`
  anchors on the path, not the host; the `coredns` `.tpl` manager dies with C2, where its subject does).
- **C2 — the Talos flip (the measured step).** Installer images → `factory.talos.dev`; kubelet/etcd/coreDNS/
  kube-* pins deleted; the `registry.k8s.io` mirror block deleted. Applied node by node, then `cp-2` is
  rebooted for the boot-path proof. **Revert**: re-apply the previous machine config — no reboot, no data
  loss, and the registry still exists at this point.
- **C3 — the retirement proper.** Delete `truenas/zot/`, the Kyverno policy, the `renovate.json5` aliases,
  `warm-registry`→`verify-images`, the `crane` tool, `docs/registry.md`, the three `## Registry` glossary
  terms, and the `CLAUDE.md`/`docs/gpu.md`/`docs/agents/domain.md` bullets; add the glossary's
  Proxied/Direct Egress terms, the tombstone assertion, and ADR-0022's status line. **Revert**: `git
  revert`, plus `tn-api.py start` if the appliance was already stopped.
- **C4 — stop the appliance app** (`mise run tn-stop`, i.e. `tn-api.py stop`). From here the registry exists
  but serves nobody; git no longer describes it, on purpose.
- **C5 (follow-up, dated +14 days)** — enumerate the appliance's apps and confirm zot was the only one,
  revoke the Docker Hub and ghcr PATs, delete `nova/important/app/zot` and the `nova/data/cache/zot`
  dataset, delete `scripts/tn-api.py` + `scripts/schemas/zot-schema-*.json` + `scripts/tests/test_truenas_audit.py`
  + the `tn-apply`/`tn-audit` mise tasks, tighten the tombstone to a repo-wide ban, and run `mise run
  ns-audit` for a leftover `harbor` namespace. **The revocation leg is superseded, not done**: C5 never
  ran, and ADR-0029 (2026-11-13) reused both PATs as the cluster's node-level registry credential — so they
  are rotated (mint, apply, revoke the old one), never simply revoked, and C5 keeps only the
  appliance-and-dataset half.

### Addendum — C5 executed 2026-11-16, eleven days early, because its window was already over

C5 was dated fourteen days after C4 stopped the app (2026-11-13), because `tn-api.py start` made the
retirement revertible for that fortnight. It was not. Enumerating the appliance's applications — C5's first
step — found `app.query` returning **no applications at all** and `app.config zot` answering `[ENOENT] App
zot does not exist`: the app C4 stopped had since been deleted, so the one lever the window existed for
could not be pulled. Waiting the remaining eleven days would have protected nothing, and would have left a
**plaintext copy of a live credential** on the NAS meanwhile — `/mnt/nova/important/app/zot/config/`
still held `config.json` and `credentials.json`, the latter carrying the same ghcr and Docker Hub pairs as
`terraform/registry-credentials.sops.yaml` (sha256 equal on all four values), which ADR-0029 had meanwhile
put on every node's pull path. C5 ran 2026-11-16, the appliance steps completing the same day (their
listing and the freed bytes are in #228, the work queue; this ADR records the decision and the reason it
stopped waiting).

- **Inventory** — `app.query` → `[]`: the appliance runs no applications, so the retired one was not merely
  the only app of interest, it is gone; nothing else on the box is app-managed.
- **Appliance** — deleted `/mnt/nova/important/app/zot/` (config plus the plaintext credentials above),
  `/mnt/nova/data/cache/zot/` (the retired registry's blob store) and `/mnt/nova/data/cache/harbor/` (the
  predecessor harbor's leftovers, which C5's text did not name — the same retirement, one generation back).
  `nova/data/cache` itself was left alone: it is a dataset shared with ~30 unrelated cache directories, so
  C5's "cache dataset" turned out to be a directory inside it, not a dataset.
- **Revocation** — not done, per the supersession recorded in C5 above.
- **Client** — `scripts/tn-api.py`, its vendored zot schema, its contract test, its frozen declaration
  fixture and the `tn-apply`/`tn-audit` mise tasks are deleted, together with validate.sh's call to that
  contract test. The offline pass is green without them; the audit family's own contracts
  (`scripts/tests/test_image_audit.py` since #477's split) are untouched.
- **ns-audit** — `OK — 57 live namespaces, all accounted for (50 declared, 2 allow-listed, kube-* ignored)`;
  the retired stack left no namespace behind.

**D4 is superseded here, not satisfied.** With `tn-api.py` deleted, the two literals survived only in
documentation and in the gate's own definition. A one-time `git grep` over every tracked file found them in
`docs/` (history, exempt by D4 itself), in `CONTEXT.md`'s glossary entry — now rewritten — and in `lint.py`'s
own copy of them. What was left to guard against was a copy-pasted ADR-0026 snippet reaching a new manifest,
and the price of guarding it permanently was an exemption list plus a checker that may not spell the string it
checks for. The gate goes with its subject; the decision and its reasoning stay here, and the check number
is retired rather than reused, because documentation refers to it by number.

## Accepted consequences

- **The cluster has no LAN-side copy of any image.** After C4 the only source is the upstream registry over
  the WAN (proxied, on the router's whitelisted 443). An upstream or proxy bad day means new pods wait, and
  a cold pull is as slow as the line; the mitigation is that a pull which has happened keeps working from
  the node's content store, and that most images are digest-pinned. Peer distribution narrows this later,
  it does not remove it — a wiped node still needs the WAN for its first pull.
- **The node boot path now depends on the WAN** in a way it did not: with the pins and the mirror gone,
  a node that cannot resolve or reach `registry.k8s.io` wedges at etcd. That is why the measurement gate
  reboots `cp-2` rather than trusting a `talosctl image pull`.
- **Node-level image pulls are not, and do not need to be, Egress Identity traffic.**
  `CiliumEgressGatewayPolicy` selects Cilium endpoints; kubelet and containerd are host processes and have
  none (the same reason `hostNetwork` pods can never be `direct`). Node pulls ride the router's ordinary
  proxied path — which is exactly what the measurement gate measures, and the reason a slow pull is an
  accepted cost rather than a surprise.
- **A stopped app with no declaration is drift by design for 14 days.** Anyone looking at the NAS in that
  window finds a zot app the repo does not describe; the ADR and the follow-up issue are the only places
  that explain it.
- **"Zero credentialed pulls" was true of the retirement, not forever.** Every claim above about
  credentials (D1's description of the retired registry, and ADR-0027 D1's "the cluster has zero
  credentialed pulls") describes the state on 2026-11-13. **ADR-0029** (2026-11-13) added node-level
  `RegistryAuthConfig` credentials for `ghcr.io` — and, when supplied, Docker Hub — so a node can pull a
  private package without any `imagePullSecrets`. Read the claims above as "no credential is *needed*
  for any image this repo declares today", which is still exactly true; the retired mirror's own
  credentials remain revoked.

## What a future reader would otherwise break

- **Do not reintroduce a mirror "for speed".** The next time pulls feel slow, the answer is peer
  distribution (Spegel) or a bigger line, not a second image source — the SPOF cost is recorded here.
- **Do not paste a `harbor.example.com` ref back in.** The tombstone assertion will fail CI; that is the
  assertion doing its job, not a lint bug to be worked around.
- **Do not re-pin system images "to be safe".** The pins were a workaround for the mirror, and unpinned
  kubelet was one of the three wedges they caused. `mise run verify-images` is the safety, and it is
  read-only.
- **`docs/superpowers/` still contains the harbor names** and it is a historical record; reading it as
  current configuration is the mistake this ADR's "What the record actually says" section exists to stop.
