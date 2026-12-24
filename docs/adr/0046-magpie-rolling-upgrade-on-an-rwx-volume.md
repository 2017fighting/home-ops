# magpie upgrades without an outage: an RWX volume, the rolling handover, and a probe before the promise

Status: Accepted (2026-11-26). Supersedes **ADR-0040** D3 (the `Recreate`-plus-drain shape, on the
premise that upstream's zero-drop rollout could not be expressed here). **Amended 2026-12-24:
[ADR-0099](0099-magpie-block-volume-keeps-the-rolling-handover.md) supersedes D1's ReadWriteMany
premise and D6's no-affinity rule** — the claim is ReadWriteOnce on `truenas-iscsi-snap30d` and the
two-pod overlap is pinned to one node by a required `podAffinity`. D2, D3 and the drain pair stand. Relates to **ADR-0040** (the
app, its `native` gate and its digest pin), **#217** (scheduling is resource limits alone — this
decision keeps it intact), **ADR-0001** (the cost of a dynamic-PV path in git, which is why D4 copies
instead), **ADR-0026** (the pin names bytes, not versions).

## The problem

Every magpie upgrade cut running work. `strategy: Recreate` (ADR-0040 D3) is old pod gone, new pod
starting: the in-flight agent turns die after `MAGPIE_DRAIN`'s 20s in-cluster default, and for the
length of the gap — image pull plus startup probe — new requests fail outright. The complaint that
started this is exact: "每次升级都要断掉我正在运行的会话."

D3 rested on a premise that turned out to be false in this repo. Upstream's zero-drop rollout needs
`maxSurge: 1`, `maxUnavailable: 0` and a **required `podAffinity`** pinning the new pod to the old
pod's node — but only *because their template uses a ReadWriteOnce volume*. `truenas-nfs-retain`
serves **ReadWriteMany** (`apps/qbittorrent-private/config-pvc.yaml` has claimed RWX on it since
2026-11-12), and upstream says so itself: with a ReadWriteMany volume, leave the affinity out. The
choice was never "a zero-drop rollout nobody can express" vs `Recreate`; it was "one claim migration"
vs `Recreate`. #217 was never in the way.

Two facts set the shape, both measured:

1. **The handover exists and is old enough.** Upstream tagged **v0.1.4526 on 2026-11-19** ("gateway: a
   Kubernetes rolling update runs two pods on one volume safely"): both pods answer requests, each
   refresh and each file write is locked across processes (`filelock`, `host.js lockRenew`), and the
   work only one magpie may do (renewing saved sign-ins, check-ins, plugin updates) is held by whoever
   owns `gateway.serving.lock`. Our pinned digest dates from 2026-11-25 (commit `89dde6b`), after that
   tag, and the channel only moves forward — so the bytes we run have it. Git pins bytes, not versions
   (ADR-0026), so the version is confirmed from inside the pod (`magpie --version`) as the first step of
   the probe, not from here.
2. **The handover depends on file locks, and this repo already distrusts them on this storage class.**
   `internal/gateway/serving.go`'s `take()` treats a file system that cannot lock as *"no other
   magpie"* and does the work anyway — its own log line says `can't be locked here … run one magpie on
   this folder at a time`. Two pods renewing one single-use refresh token spend it, i.e. break a
   sign-in. `infrastructure/database/cnpg-cluster/pg-qui.yaml` records the same suspicion from the other
   direction (qui moved off SQLite because its locking is unreliable over `truenas-nfs-retain`).

So the outage is removable, but nothing should be promised before the locks are demonstrated across
two nodes.

## The decision

**D1 — the volume becomes ReadWriteMany, declared in git.** A new `apps/magpie/config-pvc.yaml`
(`truenas-nfs-retain`, RWX, 20Gi) owned by the app dir, and the HelmRelease switches from the chart's
own claim to `existingClaim: magpie-config` — the shape `hath`, `lancache` and `qbittorrent-private`
already use. Same name, so nothing inside the app changes; the claim is visible to `pv-audit` instead of
being chart furniture. A PVC's `accessMode` is immutable, so this is a new claim, not an edit.

**D2 — `strategy: RollingUpdate`, one replica.** `apps/authelia` proves the chart takes the scalar. With
`replicas: 1`, Deployment arithmetic gives `maxSurge: 1`, `maxUnavailable: 0` (25% of one rounds up and
down respectively), which is exactly upstream's template — stated explicitly in the values, because the
default that produces it is arithmetic, not intent. `Recreate`'s justification disappears with the RWO
claim.

**D3 — the promise covers in-flight streams, and nothing else.** `MAGPIE_DRAIN: "300"` with
`terminationGracePeriodSeconds: 310` (upstream's own pair: the drain, then ten seconds to save state).
A turn of up to five minutes finishes instead of being cut at twenty seconds. What this does **not**
save, and the ADR says so rather than letting a rollout be blamed later: a terminal opened in the page,
or a plugin/agent process living in the old pod — those end with the pod under any strategy. The page
itself reconnects to the new pod, and chat/session state is files under `/config`, which the migration
preserves.

**D4 — the locks are probed before the strategy changes.** A throwaway RWX PVC and two pods on two
*different* nodes (a same-node probe proves nothing: `flock` over NFSv4 is emulated as byte-range locks
handled by the server). Pass requires all three: A holds → B is refused; A exits, including `kill -9` →
B takes it within a second; a 30-second tight loop never sees a double hold ("works but releases late",
or a cached false mutex, is the failure a single measurement misses). The PVC is deleted by hand
thereafter — `reclaimPolicy: Retain` means the PV *and* the NAS dataset outlive it, and `pv-audit` calls
that a finding. The commands and their output go into the issue, and the verdict into this ADR.

**Verdict (2026-11-26): passed.** Two pods on `home-cp-0` and `home-cp-1`, the production image
(`v0.1.4762`, uid 65532) over a throwaway RWX claim: the second pod was refused for as long as the
first held the lock; after the holder was force-deleted the waiter acquired in **3s**; and a 30-second
two-sided race produced `attempts=316 refused=209 acq=107 violations=0` beside `318 / 207 / 111 / 0` —
634 attempts, 66% refused by the server-side lock, 218 acquisitions, no double hold. The claim was
reclaimed (`Delete` patched onto the PV first) and `pv-audit` reports no orphans. NFS on this storage
class holds the locks the handover needs, so D1/D2/D5 proceed unchanged, and the iSCSI branch below is
not taken.

**D5 — the migration is a copy, and it is its own change.** Stop magpie, mount the old claim (via a
temporary PVC pre-bound to the retained PV with `volumeName`) beside the new one in a single pod, `rsync
-a`, then point the HelmRelease at the new claim. The alternative — a static NFS PV over the old
dataset's `/mnt/nova/k8s/pvc-<uid>` path — needs no copy and no downtime, but puts a dynamically
provisioned path in git, whose failure mode ADR-0001 already recorded as *silently empty*, the one
failure this app cannot afford. Two PRs, in order: **data first** (claim + copy, still `Recreate`, so a
bad copy shows up as a fresh-looking app rather than as a rollout in progress), then **strategy**
(rolling update, drain pair, header rewritten). The old PV is deleted only after the first rolling
upgrade succeeds and providers/sign-ins are seen intact — until then it is the rollback.

**Ran 2026-11-26.** The chart names its own claim `magpie`, so the old claim and the new
`magpie-config` coexisted and none of the `claimRef` surgery above was needed: one pod mounted both,
`tar` carried 639 files / 111,077,279 bytes, and sorted `sha256sum` manifests of the two trees matched
line for line. Helm pruned the old claim on resume and its PV went `Released`. It stayed — listed in `KEEP` in
`scripts/pv-audit.py` rather than failing the audit — until the same day's first rolling upgrade
proved the handover (two pods on the volume, the old one leaving only once the new one was Ready),
and was then deleted. Deleting it needs nothing but `Retain` patched to `Delete` on the released PV:
the provisioner then removes the NFS share, the dataset and the PV object itself, so the dataset is
gone with the record rather than quietly behind it. The app came back with all four
providers listed and `magpie healthcheck` exiting 0; the window was about four minutes.

**D6 — #217 is untouched.** No affinity is written: an RWX claim makes the two-pod overlap schedulable
anywhere, which is the whole point of D1. The one branch that would need a hand-rolled `podAffinity`
is the iSCSI fallback below, and that branch is **not taken** (D4 passed; it is recorded only as the
shape a failure would have forced).

## Open branch (not taken): if the probe had failed

iSCSI (block) would make the two-pod overlap expressible only by pinning both pods to one node, i.e. by
writing the `podAffinity` #217 forbids, and it would make magpie node-bound — `infrastructure/descheduler`
protects block-backed claims from eviction for that reason (2026-12-16, #704), and a node outage would
leave the app Pending the way the GPU apps are. The probe passed (D4), so this branch is **not taken**; it stays
here as the reason a future failure must not be met with an invented workaround. Had it been taken it
would have needed its own ADR — a D-numbered amendment — rather than a silent exception.

## Considered options

- **Keep `Recreate`, only raise the drain.** Survives a long turn, but the gap remains: every upgrade
  still fails new requests, and it is the same 20-second poisoning of every in-flight stream that
  prompted this. Rejected as the end state; kept as the probe's failure mode precisely because it is
  honest.
- **Rolling update on the RWO claim with `podAffinity`, upstream's literal template.** No migration, no
  copy, and the same lock risk as D1 — but it needs the affinity #217 removed, for a benefit (same-node
  mount) that an RWX claim gives for free. Rejected.
- **Static PV over the existing dataset (no copy).** Zero-copy and the shortest window, rejected in D5
  for ADR-0001's reason: a typo in a UID path is an empty `/config`, and `/config` is the deployment.
- **Two replicas by default.** No: magpie's serving work is single-holder by design (`serving.lock`), a
  standing second replica buys nothing and doubles the memory reservation.
