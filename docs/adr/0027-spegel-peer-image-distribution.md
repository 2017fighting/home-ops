# Spegel: peer image distribution between nodes

Status: **Accepted** (2026-11-13 — the C3 measurement below landed; the abort rule never fired).

ADR-0026 retired the LAN image registry and deliberately deferred peer distribution to a second change:
upstream pulls are the baseline that ADR proved, and Spegel can only improve on a baseline that already
works. This is that second change. Spegel is a DaemonSet — one pod per node — that serves the images a
node already holds to the other nodes over the LAN, plus a containerd mirror config (written into
`/etc/cri/conf.d/hosts` by an init container) that makes every node ask its local Spegel first. It is not
a second image *source* — the retired registry's fatal property — because a mirror miss falls back to
upstream and nothing anywhere rewrites an image name.

## What it actually speeds up — and what it cannot

Spegel reads the containerd content store through **one** namespace (`client.WithDefaultNamespace`,
`pkg/oci/containerd/containerd.go`; the chart pins it to `k8s.io`). Talos keeps the system images — etcd,
kubelet, both installers, the whole `mise run verify-images` pinned set — in the separate `system`
namespace, which Spegel neither advertises nor serves. So the split is:

- **Peer-distributed: pod images** (`k8s.io`/CRI) — app rollouts, Renovate image bumps across
  2–3-replica workloads, CNPG operands, and the reboot-time DaemonSet pulls (vector, truenas-csi, k8tz —
  ADR-0026's post-reboot observation). This is where N nodes pulling the same tag pay N WAN round trips
  today.
- **Still WAN-only: the system/boot set** (`system`) — unchanged from ADR-0026's accepted consequence
  ("the node boot path now depends on the WAN"). No configuration of Spegel changes this; a second
  namespace is not a supported shape.

`mise run verify-images` keeps both of its meanings, cleanly split: its `--namespace system` rows remain
per-node WAN proofs (the namespace Spegel does not touch), and only its `--namespace cri` rows can be
peer-served on the second and third node. #166's lesson — every node must actually *hold* the set — is
namespace-agnostic and intact.

## The decision

**D1 — All registries mirrored; the security property accepted in writing.** `mirroredRegistries` stays
empty (chart default): every registry host gets a mirror entry, miss falls back upstream. The property
that comes with it: **Spegel serves mirror requests without credentials, so any image a node holds is
pullable by any pod in the cluster, no `imagePullSecrets` involved.** This is accepted because the
cluster has *zero* credentialed pulls — the only `imagePullSecrets` strings in the repo are JSON-schema
property definitions inside `infrastructure/agent-sandbox/`'s vendored spec, not usage — and the last
credentials in the system, the retired registry's Docker Hub and ghcr PATs, are revoked with the
appliance in #228. **Introducing `imagePullSecrets` for any private image reopens this ADR** — that is
the trap the "What a future reader would otherwise break" list repeats. (The alternative was taken
instead, on 2026-11-13: **node-level** credentials via Talos `RegistryAuthConfig` — ADR-0029 — which
leaves the property in this paragraph exactly as written, because the mirror still asks for no
credential; what changes is that each node can reach the private image by itself, so "any pod may pull
what any node holds" stops being a widening and becomes the whole story. Two riders on the sentence
above as well: #228 has not run, so nothing was revoked, and ADR-0029 reused both PATs — the revocation
clause there now means *rotate*, not *revoke*.)

**D2 — The Talos integration is three facts, all verified live.** (a) Talos's CRI defaults set
`discard_unpacked_layers = true` in `/etc/cri/conf.d/00-base.part` — Spegel exits at startup if it is
("discard unpacked layers cannot be enabled", `pkg/oci/containerd/containerd.go`), so the machine config
gains a `/etc/cri/conf.d/20-customization.part` entry (`machine.files`, `op: create`) overriding it. One
mechanism correction from the apply run: Talos does **not** write the `.part` file to disk — it folds the
entry into the regenerated `cri.toml` as an "in-memory customization" (the regenerated file says so in
its header), restarts the CRI service, and the machine config entry is what makes it durable across
future regenerations. Running pods survive the restart (the shim is a separate process), and
`use_local_image_pull` plus the runtime keys from `00-base.part` survive the merge. (b) Talos's registry config path is
`/etc/cri/conf.d/hosts`, already the CRI plugin's `config_path` (verified in the live `cri.toml`), so
the chart needs one value: `spegel.containerdRegistryConfigPath: /etc/cri/conf.d/hosts`. That directory
was empty on all three nodes before first deploy, and Spegel's init container *owns* it
(`prependExisting: false` replaces any `hosts.toml` it finds; the post-delete hook DaemonSet removes its
files on uninstall) — hand-writing files there is the documented way to lose them. (c) The namespace
needs `pod-security.kubernetes.io/enforce: privileged` (hostPath socket + content store + a writable
host config dir; Talos's default profile rejects all three).

**D3 — Infra placement, fleet-pinned chart.** `infrastructure/spegel/` (hand-written namespace with the
prune marker, HelmRelease, kustomization) + one row in the infra pivot (`deps: infra-sources`,
`wait: false` — nothing depends on Spegel, and an unhealthy Spegel must never gate the chain; fallback
means the cluster simply pulls WAN). The chart is OCI-only (`oci://ghcr.io/spegel-org/helm-charts/spegel`,
chart version = release tag minus `v`, pinned `0.8.1` in `infrastructure/sources/spegel.yaml`) — the
victoriametrics/app-template precedent. That `ref.tag` is not Renovate-covered (the built-in helm-release
manager reads only `HelmRelease.chart.spec`, which `chartRef` does not use); bumps are manual, and the
fleet-wide gap is its own issue (#232). Everything else in the chart's values stays default: 128Mi
memory, `system-node-critical` priority, tolerations for all taints (control-plane scheduling is on),
hostPath state at `/var/lib/spegel`.

**D4 — Exposure is the chart's default shape: NodePort 30020, `trafficDistribution: PreferSameNode`.**
The init container writes mirror targets of the form `http://$(NODE_IP):30020`, so each node's containerd
talks to its own pod; pod-to-pod routing (libp2p, TCP+QUIC 5001) rides the pod network. 30020 was
verified free (no NodePort Service exists cluster-wide; Cilium kube-proxy-replacement serves the rest).
No NetworkPolicy applies anywhere in the cluster today, so no policy work is needed.

**D5 — Observability: one scrape, one rule, because Spegel's failure mode is silence.** A mirror miss is
the designed fallback, so a broken Spegel looks exactly like a working one — pulls succeed, just slowly,
from the WAN. `infrastructure/monitoring/spegel-vmpodscrape.yaml` collects
`spegel_mirror_last_success_timestamp_seconds` (the debug page's "Last Mirror Success"; **absent** until
the first mirror hit), and `vmrule-spegel.yaml` alerts when no mirror has been served for 7 days —
treating absence as stale, not as zero, because the series does not exist until Spegel succeeds at least
once. This rule is the standing defense of ADR-0026's first trap: the next time pulls feel slow, the
answer is "look at why peer distribution is idle", not "add a mirror back".

**D6 — Not Egress Identity traffic, not a boot dependency.** Node-level pulls ride the proxied path
exactly as in ADR-0026 (kubelet/containerd are host processes; the CNI selects endpoints). Spegel's own
image is its bootstrap: `ghcr.io/spegel-org/spegel:v0.8.1` must come from the WAN before any peer exists
— fine, that baseline is what ADR-0026 measured. A wiped node still needs the WAN for its first pull of
anything.

## The measurement gate

The ADR flips to Accepted only on evidence, per ADR-0026's discipline. The trap specific to Spegel: a
mirror miss silently falls back, so "nothing is broken" is indistinguishable from "nothing is being
served" without a deliberate probe. Protocol (run at C3, after the DaemonSet is ready on all nodes):

1. **Functional** — the upstream two-pod test: run `ubuntu:25.04` (verified absent everywhere first) on
   two different nodes with `imagePullPolicy: Always`; the second node's pull must come from the first.
   Evidence: the pod's `Last Mirror Success` (debug web) shows a duration, not `Pending`.
2. **Timed table** — per row: confirm the ref is ABSENT on every node (`talosctl image list`), pull on
   node A (cold WAN, wall clock), then the same ref on nodes B and C (expect peer-served). Rows: one
   small `ghcr.io` image (latency row), one mid-size `docker.io` image (app-rollout row), and one
   **boundary row** — an old installer tag pulled `--namespace system` on every node, expected WAN-served
   on all three (proving D1's namespace boundary, not just asserting it).
3. **Abort rule** — if no mirror success occurs, or the second/third-node pulls are not clearly faster
   than the ADR-0026 WAN baseline, C2 is reverted (`flux delete kustomization spegel`, the chart's
   post-delete hook removes the mirror config) and C1 is reverted (`git revert` + `tf-apply`) and this
   ADR stays Proposed.

Measured **2026-11-13**, pods scheduled with `nodeSelector` (never in parallel), wall clock from the
kubelet's own `Successfully pulled image … in Ns` event; every "first node" pull was confirmed ABSENT
on all three nodes beforehand (`talosctl image list --namespace cri`). The peer rows are full-image
serves — cp-2's spegel recorded 9 mirror **hits** for the podinfo pull (manifests, config and every
layer), with DHT resolves at ~0.5 ms once warm.

| row | image (size) | first node, cold WAN | second node, peer | speedup |
|---|---|---|---|---|
| ghcr.io, pod pull | `ghcr.io/stefanprodan/podinfo:6.13.0` (33.9 MB) | cp-1 **13.96 s** | cp-2 **1.09 s** | 12.8× |
| docker.io, pod pull | `docker.io/library/redis:8.10-alpine` (39.5 MB) | cp-0 **19.50 s** | cp-2 **1.38 s** | 14.1× |
| boundary: `system` ns, `talosctl image pull` | `ghcr.io/siderolabs/kubelet:v1.35.9` (64 MB) | cp-0 **17.8 s**, cp-1 **19.0 s**, cp-2 **35.0 s** — WAN every time, **zero** mirror traffic | — | the split, proven |

**Two findings the measurement forced, both now load-bearing config/comments:**

- **The upstream default `mirrorResolveTimeout: 20ms` is too tight here.** The first pull round died
  wholesale as "could not find peer" — the fetch loop's idle budget expired before the cold DHT
  lookup's first peer arrived, every request fell back upstream, and the miss counters told a story no
  timing could distinguish from "Spegel not working". Raised to `1s` in the HelmRelease values: a
  miss still costs only DHT-query completion (~5 ms measured), never the budget itself.
- **`talosctl image pull` is its own path — it neither consults the mirror nor fully feeds it.** Node
  pulls through the talosctl API skip containerd's hosts.toml mirror entirely (zero mirror traffic in
  every round), and they retain manifests + config but still discard layer blobs even with
  `discard_unpacked_layers = false` in effect — a talosctl-pulled image is therefore *not* servable to
  peers. The kubelet/CRI path retains everything (verified: config and layers served from a pod-pulled
  image). Consequence, recorded gladly: `mise run verify-images` (talosctl-based) keeps BOTH of its
  meanings untouched — per-node WAN proof AND boot-wedge prevention — and no preflight pull ever
  pollutes the peer measurement.

The measurement gate is passed: the abort rule never fired, the peer rows are ~13× the WAN rows, and
the boundary row behaved exactly as the namespace split predicts.

## Cutover

Three commits ordered by reversibility:

- **C1 — the machine config flip** (`terraform/control-plane.yaml.tpl`): the `machine.files` entry for
  `20-customization.part`. Applied once to all three nodes via `mise run tf-apply` (plan reviewed);
  containerd restarts, running pods keep running, and alone this changes nothing but node disk usage
  (content blobs are retained once unpacked). **Revert**: `git revert` + `tf-apply`.
- **C2 — the deployment** (`infrastructure/spegel/` + `sources/spegel.yaml` + pivot row + monitoring +
  this ADR + the CONTEXT.md term): ordinary Flux reconcile. Must land *after* C1 or the DaemonSet
  exit-loops on the discard check. **Revert**: `flux delete kustomization spegel -n flux-system` (the
  helm post-delete hook clears `/etc/cri/conf.d/hosts`), then delete the namespace.
- **C3 — the measurement**: fill the table above, flip the status line, commit.
## Accepted consequences

- **Node disk retains unpacked layers** from C1 on: `discard_unpacked_layers = false` keeps content blobs
  that Talos's default would delete after unpacking — roughly doubling the image footprint growth rate on
  50 GB node disks. Only future pulls are affected; already-discarded blobs are not retroactively kept
  (each node starts serving only what it pulls after the flip).
- **A quiet week is alert-visible, not silent**: the 7-day staleness rule makes "peer distribution is
  idle" an email rather than a feeling. On a cluster with Renovate minor/patch automation and descheduler
  evictions, mirror serves should happen weekly; if they stop, the rule fires and D5's question is asked.
- **The system/boot set stays WAN-only** — peer distribution narrows ADR-0026's cost (pod pulls), it does
  not remove it. `mise run verify-images` is unchanged by this ADR, by design.
- **Mixed-state windows during Spegel's own upgrades**: the DaemonSet rolls one node at a time
  (chart-default RollingUpdate), rewriting `hosts.toml` per node; containerd re-reads hosts files per
  pull without restart, so the window is a no-op for correctness.

## What a future reader would otherwise break

- **Do not add `imagePullSecrets` without reopening D1.** The day a private image matters, "every cached
  image is cluster-pullable without credentials" stops being a vacuous truth, and the scope decision
  (all registries) has to be made again — restricting `mirroredRegistries` then would limit *which*
  hosts get mirrored, not add authentication to the ones that stay. (That day came 2026-11-13 and was
  answered without a pull secret at all: the credential lives on the node, where containerd applies it to
  every pull — ADR-0029. This bullet still forbids the pod-level shortcut.)
- **Do not delete the `20-customization.part` entry "because Talos defaults say so".** With it gone the
  DaemonSet exit-loops on startup — loud. Worse would be a partial state where it lingers in git but a
  node was rebuilt from a stale config: pulls silently all fall back upstream and the staleness rule is
  the only thing that says so.
- **Do not hand-write files into `/etc/cri/conf.d/hosts`.** Spegel's init container owns that directory
  and replaces conflicting `hosts.toml` files by default; if per-host overrides ever become necessary,
  that is `spegel.prependExisting`, decided in the open, not a file dropped next to Spegel's.
- **Do not expect peer distribution for the system images.** The `system` namespace is outside Spegel's
  single-namespace view (D1's split); a future "but why didn't the installer come from the peer?" has
  this ADR's boundary row as its answer.
- **Do not "fix" the NodePort.** 30020 is the chart default and the mirror target the init container
  writes; changing one without the other makes every node's containerd talk to a closed port — and the
  fallback would hide it.
- **Do not tune `mirrorResolveTimeout` back toward the 20ms upstream default "because resolves are
  sub-millisecond".** They are — once warm. The budget buys the COLD lookup (query setup against an
  empty lookup cache), and the C3 first round failed wholesale at 20ms exactly there. The knob's cost
  on a miss is DHT-query completion, not the budget.

## Addendum (2026-11-13): D3's "not Renovate-covered" note is superseded (#232)

D3 pinned the chart at `0.8.1` and recorded that the `ref.tag` would age silently. Correct about the
mechanism, wrong about the permanence: what was missing was never an extractor. Renovate's `flux`
manager has updated `OCIRepository` `ref.tag`/`ref.digest` since renovatebot/renovate#41882 (merged
2026-04-27) — it had simply never been pointed at `infrastructure/sources/`, since its default
`managerFilePatterns` is `gotk-components.y(a)ml` alone and the original proposal in #232 assumed the
gap needed a hand-written `customManager` regex.

#232 added the file patterns, so this pin is now a dashboard row like any other. It reads
`ghcr.io/spegel-org/helm-charts/spegel 0.8.1` with no pending update, which is the honest state — 0.8.1
is current upstream. Chart bumps still arrive as PRs a human merges (a chart is not an image); what
changed is that their *absence* is now a signal too.

## Addendum (2026-11-13): a containerd restart leaves the mirror config EMPTY until the pods are recreated

Found during ADR-0029's apply — the first time containerd was restarted with Spegel running (C1's restart
predates Spegel's deploy, so this interaction had never been exercised).

What happens, in order: Talos regenerates `/etc/cri/conf.d/cri.toml` and restarts containerd → Spegel's
event stream to containerd dies (`error reading from server: EOF`, `exit with error: event channel closed`)
→ Spegel exits → the kubelet restarts the container, but **init containers do not re-run on a container
restart**, and the init container is what writes `/etc/cri/conf.d/hosts` (`main.go`,
`containerd.AddMirrorConfiguration`). Result: the hosts directory is empty on every node, containerd has no
mirror to ask, and every pull goes to the WAN with **zero** mirror traffic. D5's silent-fallback shape, but
instant rather than drift.

**CORRECTED (2026-11-13, addendum 3): the cause recorded here was wrong.** This addendum originally read
"Spegel exits, and **its exit path removes the mirror configuration it wrote**". Spegel has no such path —
nothing in it deletes the file, and its `registry` container does not even mount that directory. The
directory was emptied by **Talos's own CRI config controller**, before Spegel noticed anything; see
addendum 3 for the code, the decision, and why the difference changes the fix. The ordering above is the
consequence, not the cause.

Only the pre-existing 7-day staleness rule would have noticed, and only a week later. What did notice,
immediately: the ADR-0029 measurement (8-15 s pulls, `spegel_mirror_requests_total` absent,
`/etc/cri/conf.d/hosts` empty on all three nodes). Recovery is one command, no data:

```
kubectl -n spegel rollout restart ds/spegel && kubectl -n spegel rollout status ds/spegel
talosctl -n <each node> read /etc/cri/conf.d/hosts/_default/hosts.toml   # must name that node's NodePort
```

Peer distribution is *disabled*, not broken — nothing fails, which is exactly why this belongs in the traps
list rather than in the incident history. The fix is tracked as **#239** (fold a `rollout restart` into the apply
gate, alert on the missing file, or get Spegel to re-add it when its main container starts):

- **Every `tf-apply` that touches the CRI config, and every node upgrade, hits this.** Treat "read
  `hosts.toml` on one node" as part of the post-apply check, not as optional triage; the alternative is a
  cluster that quietly pays the WAN until someone reads a dashboard a week later.
- **Do not "fix" it by writing the file by hand.** Whoever owns that directory — the init container today,
  Talos once the native mirror lands (addendum 3) — hand-writing over it is the documented way to lose it;
  the fix is to make the owner rewrite it.
- **Do not read a healthy DaemonSet as a healthy mirror.** `3/3 Running` was true throughout the outage:
  the registry container serves fine, it just has nothing configured for containerd to ask.

## Addendum (2026-11-13): the cause is Talos's CRI config controller — a native mirror and a gate (#239)

Triggered by the correction above: the second addendum's causal story did not survive contact with Spegel's
source, so the fix could not be chosen from it. What the code says, both sides:

- **Spegel never removes it.** `containerd.CleanupMirrorConfiguration` has exactly one caller
  (`pkg/cleanup/cleanup.go:23`), reached only from the `cleanup` subcommand, which the chart runs **only** as
the `post-delete` Helm hook (`charts/spegel/templates/post-delete-hook.yaml`) — uninstall, never upgrade or
pod restart. The long-running `registry` command has no cleanup, no signal handler and no cleanup on "event
channel closed" (`main.go:161` is the only `AddMirrorConfiguration` call, in `configuration`); and its
container does not even mount the directory (upstream spegel#66 chose that on purpose). Removal on shutdown
was considered and declined upstream (spegel#67, #767).
- **Talos deletes it, every apply.** `files.CRIConfigController.syncHosts()` (v1.14.5,
  `internal/app/machined/pkg/controllers/files/cri_config.go`) writes the directories that
  `containerd.GenerateHosts()` derives from `machine.registries`, then removes any *file* in them it did not
  write and `RemoveAll`s any *directory* under `/etc/cri/conf.d/hosts` it did not produce. With no registry
  mirrors in the machine config, that set is empty — so Spegel's `_default/` and its `_backup/` both go. The
  trigger is any `apply-config`: COSI bumps the resource version even when the content is identical, so a
  `tf-apply` that changes nothing about the CRI config still empties the directory. The prune is **not new
  in 1.14** — v1.13.5 has the identical logic in `cri_registry_config.go` — so a Talos downgrade is not an
  escape; what 1.14 changed is the storage backing (talos#13558: `/etc` became a tmpfs-backed overlay),
  which is also why the tree is gone after a reboot. The init container covers the reboot case, which is
  why only the apply path was ever noticed.)
- **The two mechanisms are mutually destructive.** Spegel's `clearConfig` deletes everything in that path
  except `_backup`, Talos's controller deletes everything it did not generate. Whichever ran last won, and
  for one round the answer was "neither". This supersedes D2's "the init container owns that directory":
  Spegel never owned it, and could not have kept it.

**D6 — the mirror config moves to Talos's machine config.** A `RegistryMirrorConfig` document with
`name: "*"` (→ `_default`) and one endpoint, `http://<node ip>:30020`, rendered per node by Terraform (the
`cp_configs` map is already `for_each`); `skipFallback` unset, so the registry itself stays the fallback and
a peer miss behaves exactly as before; and `spegel.containerdMirrorAdd: false`, so the init container never
runs and can never `clearConfig` over Talos's directory. The node IP rather than `localhost` is upstream's own
requirement (`spegel.dev/docs/usage/node-configuration/`: "The mirror host has to be the node ip and not
`localhost` or `127.0.0.1`"), and it is the shape already measured here (261 ms, peer-served from cp-1's
Spegel). Two accepted differences from Spegel's template: Talos emits no `dial_timeout = '200ms'` (it
hardcodes `capabilities = [pull, resolve]` and nothing else — a closed local port refuses immediately, so
that budget only matters if the address blackholes), and `trafficDistribution: PreferSameNode` (D4) still
carries the "prefer the local pod" intent that the endpoint alone does not express.

The alternative considered and rejected: override the CRI plugin's `config_path` to a directory outside
`/etc` (a `/var` path survives reboots, and a later `.part` wins the merge). It fixes persistence but not
ownership — Talos would still write and prune its own tree beside ours, and the file we depend on would be
written by nobody, which is the shape that failed here in the first place. D6 makes the writer the deleter.

**D7 — and a gate, because the failure is silent either way.** `mise run spegel-verify`
(`scripts/spegel-verify.py`), the last step of `mise run tf-apply`: per node, through `talosctl`, the
`_default/hosts.toml` has to exist and name **that node's** endpoint (a file naming a peer is as wrong as
none), and `cri.toml` has to keep `discard_unpacked_layers = false` and `config_path = /etc/cri/conf.d/hosts`
— the second is what makes the first mean anything, since containerd could be reading a different directory
entirely. Cluster-side, the DaemonSet has to be `numberReady == desiredNumberScheduled`: a configured node
with no Spegel pod behind the NodePort falls back to the WAN just as quietly. It answers in the audit
family's 0/1/2 contract (`scripts/audit_common.py`) and is **report-only**: once Talos owns the file,
restarting Spegel cannot restore it, so there is nothing to auto-remedy — the message says what to check, and
exit 1 is what a half-applied cluster gets.

**Both halves are in place.** D7 landed first (#244), so the switch that follows is observed by something
already trusted; D6 lands as the change that adds the document to `terraform/control-plane.yaml.tpl` and
`containerdMirrorAdd: false` to `infrastructure/spegel/helmrelease.yaml`.

The switch is self-cleaning, and that is worth knowing before inspecting a node: the machine-config apply has
Talos write `_default/hosts.toml` over Spegel's file — the *same* content, which is why `spegel-verify`
cannot tell that the writer changed, and deliberately so: the file is the interface, not the identity of
whatever produced it — and the controller removes the `_backup/` directory Spegel's init container left
behind, because it generated no such directory. Either order is safe for pulls; only ownership differs. And
while `containerdMirrorAdd` is still `true`, any Spegel pod recreation clears the directory again, which is
why the two files belong in one change rather than two.

What this still does not cover, deliberately: **a `talosctl upgrade` restarts containerd with no terraform
apply involved**, so the gate never sees it. The standalone `mise run spegel-verify` is that half (run it
after an upgrade), and D5's 7-day rule stays the backstop for the case nobody ran anything. The two halves
land as two changes on purpose — the gate first, so the switch is observed by something already trusted.

Upstream: Talos's own Spegel guide prescribes `containerdRegistryConfigPath: /etc/cri/conf.d/hosts` and never
mentions that its controller prunes that directory, and no Talos or Spegel issue reports the interaction;
the docs gap is filed as `siderolabs/docs#938` — the cheap fix for everyone else in this position.

## Addendum (2026-11-17): D5's expression read a restarted pod as a 7-day absence

`SpegelMirrorStale` fired once, and it was the rule's fault, not Spegel's. `mise run spegel-verify` passed on
all three nodes; VictoriaMetrics' own history showed mirror hits on 11-14, 11-15, 11-16 and at 09:59 that same
morning; the gauge read 0 only because a `talosctl apply-config` at 12:04 had restarted containerd, which
bounced all three Spegel containers together (`exitCode: 255`, `reason: Unknown`) — so "0 since startup" was
two hours old, not a week. The comparison `time() - max(gauge or vector(0))` cannot tell those apart, because
the sentinel value of a never-served pod *is* epoch 1970. Result: every fleet-wide restart pages about an hour
later (`for: 1h`), which is precisely the noise that gets a silent-fallback detector muted.

The fix is a guard, not a longer window: the alert is suppressed while the freshest Spegel process
(`process_start_time_seconds{job="spegel/spegel"}`) is younger than the same 7d, so a restarted pod has to
re-earn its silence and the "idle beyond any quiet week" meaning is unchanged. Both arms keep their
`or vector(0)`, so total scrape absence — where no `process_start_time` series exists either — still fires,
preserving D5's original sentinel case. Verified against live VictoriaMetrics rather than by reading: with the
daemon 52 minutes old the guard arm is true (suppressed); with the job name misspelled it is empty (not
suppressed).

The accepted cost, stated so a future reader does not re-derive it: a fleet restarted more often than weekly can
never look stale, so repeated Spegel restarts must be caught as restarts (`KubePodCrashLooping`) rather than by
this rule. D5 stays the backstop for the case nobody ran anything; it is no longer also a restart reporter.
