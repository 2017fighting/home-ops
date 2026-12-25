# PVC snapshots: migrate, restore, delete

The procedures ADR-0055 owes. Read the ADR for the *why*; this is the *how*, and it assumes the
five classes in `infrastructure/storage/storageclass-truenas-nfs-snapshots.yaml` exist.

The one sentence that explains every step below: **the schedule is the StorageClass's, and the
driver reads it exactly once, when it creates the volume.** Everything here exists because of that
— a volume cannot be re-tiered in place, and a volume that is not created by a `CreateVolume` the
driver performed has no schedule at all.

## Verify that a volume is actually scheduled

Read the task back out of the appliance; do not infer it from the PVC's class. The PV's
`volumeHandle` names the dataset, and the task is keyed to that name.

```bash
# 1. the dataset
kubectl get pv -o json \
  | jq -r '.items[] | select(.spec.claimRef.name=="<pvc>") | .spec.csi.volumeHandle'
#   -> nova/home-ops/nfs/snap30d/pvc-<uuid>

# 2. the task, on the NAS (bearer token from the driver's Secret)
#    `yq` NEEDS `-r`: without it the value keeps its YAML quotes, the appliance is handed
#    `"2-fnV…"` and answers `401 Invalid API key` for a key that is fine (measured 2026-12-14,
#    #718 — 69 bytes and a 401 against 67 bytes and a 200 for the same key). scripts/dataset-audit.py
#    names this trap when it hits a 401.
sops -d infrastructure/storage/truenas-csi-secret.sops.yaml \
  | yq -r '.stringData."api-key"' > /dev/shm/tn.key && chmod 600 /dev/shm/tn.key
curl -s -H "Authorization: Bearer $(cat /dev/shm/tn.key)" \
  "https://truenas.example.com/api/v2.0/pool/snapshottask" \
  | jq -r '.[] | select(.dataset|test("pvc-<uuid>")) | "\(.id) \(.enabled) \(.dataset) \(.lifetime_value)\(.lifetime_unit)"'
rm -f /dev/shm/tn.key

# 3. what it has produced so far
curl -s -H "Authorization: Bearer <key>" \
  "https://truenas.example.com/api/v2.0/pool/snapshot?limit=0" \
  | jq -r '.[] | select(.id|test("pvc-<uuid>@")) | .id'
```

A task exists from the moment `CreateVolume` returns, but **its first snapshot is not until the
next scheduled minute on the appliance's clock** — a volume migrated at 14:00 has nothing to restore
from until 03:20 the next morning.

## Checking that a tier is still producing

Nothing in the cluster alerts on a stopped `pool.snapshottask` (ADR-0073 retired the Snapshot watch;
see Known gaps). The three reads above, run by hand, are the whole check — and `mise run dataset-audit`
reports, for every dataset under a tier, its newest snapshot and the ids of the tasks still keyed to
it, which answers the same question for the whole estate in one command.

## Growing a claim in place

Every class carries `allowVolumeExpansion: true`, so the request is always the same one line:

```bash
kubectl -n <ns> patch pvc <pvc> -p '{"spec":{"resources":{"requests":{"storage":"<new size>"}}}}'
```

**NFS: online**, as ADR-0055 says — the driver raises the dataset's `refquota`, the pod keeps
running, and `df` shows the new size on its next read.

**Block: two steps, and the second one is a pod restart.** Measured 2026-12-16 on a throwaway
`truenas-iscsi-scratch` claim (1 → 2 GiB, #704): the patch returned at once, the zvol and its
`refreservation` reached 2 GiB on the appliance within seconds, and `/sys/block/<dev>/size` inside
the running pod already read the new size — but `df` still showed `973.4M` and the PVC carried
`Resizing/True` **and** `FileSystemResizePending/True`. The filesystem is grown at **NodePublish**,
so it waits for the next pod start. Deleting and recreating the pod cleared both conditions:
`capacity` read `2Gi`, `df` read `1.9G`, the 50 MiB written before the patch were byte-identical
(md5), and a 1.2 GiB write landed at 790 MB/s.

Two consequences for a block claim. **Budget the restart** — the volume stays at its old size until
the pod comes back, so grow `hath-cache` (the one claim large enough for the downtime to matter)
while its app is idle. And **the reservation grows with the claim**: a zvol is fully reserved
(ADR-0075), so 544 → 608 GiB takes another 64 GiB of pool the moment the zvol grows, not as the
data arrives.

## Migrate one PVC onto a tier

`spec.storageClassName` is immutable, so this is always "a new PVC, then move the data". The copy
runs in a pod that mounts both claims (step 4 says why not on the appliance itself), and it leaves
the driver's bookkeeping (NFS share, `nfsPath`, `refquota`) untouched. When the two claims live in
different namespaces — a rename, where a PVC reference is namespace-local — one pod cannot mount
both; see "When the two claims sit in different namespaces" below.

```bash
ns=<namespace>; new_claim=<new-claim>

# ---- PR 1: declare the new PVC, and nothing else (apps/vaultwarden/data-pvc.yaml is the
#      worked example). Zero downtime — the app keeps its old claim while the driver creates the
#      dataset, the NFS share and, because this is a CreateVolume and not a restore, the task.
flux reconcile kustomization apps -n flux-system
kubectl -n "$ns" get pvc "$new_claim"        # Bound
#   ...then prove the task exists; "Verify" above is that check. Do not skip it: a volume with no
#   task is precisely the failure this whole scheme exists to prevent, and nothing reports it.

# ---- CONVERT THE APP'S WHOLE PERSISTENCE SET, NEVER A SUBSET. See the box below; getting this
#      wrong does not fail the apply, it silently mounts an empty volume where the data was.
```

### Creating many claims at once breaks the driver, and the breakage is silent

Batch 2 declared fourteen claims in one PR and reconciled them together. Fourteen concurrent
`CreateVolume` calls against one websocket was more than the driver's TrueNAS session survived:
the controller log shows `truenas: not connected` and `context canceled` part-way through, and the
sidecar's `--timeout=60s` gave up on the rest. The PVCs all came back **`Bound`**. Eight of them were
broken:

- four had a dataset and **no NFS share** — unmountable, `mount failed: exit status 32`;
- four had dataset and share and **no snapshot task** — mountable, and silently unscheduled, which
  is the one outcome this whole scheme exists to prevent.

The second kind is the dangerous one, because every check that looks at Kubernetes says the volume
is fine. So:

- **Create a few claims per reconcile, not a batch.** Three or four at a time was fine; fourteen was not.
- **After creating claims, verify three things per volume on the appliance** — dataset, NFS share,
  snapshot task — against the list of PVs. "Verify" above is the per-volume check; it is not
  optional after a bulk create.
- **A broken volume is rebuilt, not patched.** Delete the PVC and PV, destroy the dataset and any
  task, reconcile again. Patching the missing share by hand leaves the driver's bookkeeping
  disagreeing with the appliance, and the driver's idempotent early-return in `CreateVolume` means
  a retry against an existing dataset never creates the share at all — it returns the class
  parameters as `volumeAttributes` and nothing else. That is what the four unmountable volumes
  looked like: a PV whose `volumeAttributes` has no `nfsPath`.

This is worth an upstream report against `truenas/truenas-csi`: a half-created volume should fail
`CreateVolume` rather than return success.

### The app-template trap: converting a subset renames what you did not touch

`app-template` names a PVC **it** creates after how many it creates: with two or more they are
`<release>-<key>`; with exactly one it is the release name. Converting one of two chart-created
claims to `existingClaim` therefore leaves one, and the survivor **is renamed** — a brand-new empty
volume under a new name, mounted where the old data used to be. Nothing errors; the app starts and
fails its own data check.

That is not hypothetical: batch 1 converted `immich`'s `model-cache` only, and `upload` silently
became a fresh empty 200 Gi claim named `immich`. `jellyfin` (3 created → 2) was unaffected — only
the 2 → 1 case renames. So:

- **Convert every chart-created claim in the release in the same PR.** A release with zero
  chart-created claims has nothing left to rename, which is the only stable state.
- Standalone `*-pvc.yaml` files are immune — that is one more reason the convention is every
  migrated claim becomes one.
- If it already happened: the data is on the appliance (`Retain` keeps the dataset of a pruned
  claim), the old `PVC` object is not. Mount the old dataset with a direct `nfs:` volume in a
  mover pod and copy it into the new claim — `docs/storage-snapshots.md`'s own copy step, with the
  source being an NFS path instead of a claim.
- A PVC created by a **failed** Helm upgrade is outside Helm's prunable diff forever: the upgrade
  never became the release baseline, so no later reconcile can see the object it left behind. Check
  for one after any upgrade that timed out, and delete it by hand (task → dataset → PV, as below).

```bash

# ---- copy, from a pod that mounts BOTH claims — not from the appliance. Its SSH account has
#      neither sudo nor write access to a dataset (the files are root:root), so a NAS-local rsync
#      is not available to us. The pod is the equivalent: every export is created with
#      mapall root:wheel (the driver's default), so the pod's root IS the share's root and what
#      lands is what the source held, owner included — and an NFS owner is the one thing a block
#      claim must not keep (the chown step below).
kubectl -n "$ns" apply -f - <<EOF
apiVersion: v1
kind: Pod
metadata:
  name: pvc-mover
spec:
  restartPolicy: Never
  containers:
    - name: mover
      image: alpine:3.22
      command: ["sh", "-c", "sleep 3600"]
      volumeMounts:
        - {name: old, mountPath: /old}
        - {name: new, mountPath: /new}
  volumes:
    - name: old
      persistentVolumeClaim: {claimName: "<old-claim>"}
    - name: new
      persistentVolumeClaim: {claimName: "$new_claim"}
EOF
kubectl -n "$ns" wait --for=condition=Ready pod/pvc-mover --timeout=120s
kubectl -n "$ns" exec pvc-mover -- sh -c 'apk add --no-cache rsync >/dev/null'
kubectl -n "$ns" exec pvc-mover -- sh -c 'command -v rsync'      # wait for this before the next line
kubectl -n "$ns" exec pvc-mover -- sh -c \
  'rsync -aHA --numeric-ids /old/ /new/ && du -sb /old /new'

# ---- quiesce, then take the delta. The first pass ran against a live volume, so this is what
#      makes the copy exact; seconds, because only what changed since that pass moves.
kubectl -n "$ns" scale deploy/<app> --replicas=0     # or the StatefulSet / HelmRelease's replicas
kubectl -n "$ns" exec pvc-mover -- rsync -aHA --numeric-ids /old/ /new/
kubectl -n "$ns" exec pvc-mover -- du -sb /old /new

# ---- NFS → BLOCK ONLY (a `truenas-nfs-*` source, a `truenas-iscsi-*` target): hand the copy to
#      the app, from the root mover pod. `--numeric-ids` copies the source's owner verbatim, and
#      on an NFS export that owner is an artifact, not the app's uid (the paragraph below). It
#      bites only here: fsGroup on the block claim cannot rescue it — it chowns the GROUP
#      recursively and sets the setgid bit on the volume root (`OnRootMismatch` skips even that
#      when the root already matches) and never touches an owner — so `0:65532` mode 0600 is
#      `permission denied` for the app on its first start. `<uid>:<gid>` is the app's own:
#      runAsUser/runAsGroup where it sets them, else the fsGroup paired with the image's nonroot
#      user (magpie: 65532:65532). AFTER the last rsync, never before — `-a` re-applies the
#      source's owner to every file a pass transfers. Not `--chown`/`--usermap`: the copy stays
#      faithful (a block→block move needs the owner it copied) and the owner decision stays a
#      visible step with its own check — the two `find` lines: what came over, then nothing.
uid=<uid>; gid=<gid>
kubectl -n "$ns" exec pvc-mover -- sh -c "find /new ! -uid $uid | head"   # the offenders, if any
kubectl -n "$ns" exec pvc-mover -- chown -R "$uid:$gid" /new
kubectl -n "$ns" exec pvc-mover -- sh -c "find /new ! -uid $uid | head"   # empty now
kubectl -n "$ns" delete pod pvc-mover

# ---- PR 2: point the app at the new claim — app-template:
#      persistence.<name>.existingClaim: <new-claim>, dropping storageClass/size/accessMode,
#      all three of which are ignored once a claim exists. Merging it restarts the pod on the new
#      volume, and that restart is the entire downtime.
#
#      EXPECT THE OLD CLAIM TO GO BY ITSELF. Helm owns the claim it created, so the moment the
#      chart stops declaring it, Helm deletes it — it went Terminating within seconds of the merge
#      on the first migration, without anyone asking. `Retain` keeps the dataset, so the old
#      volume is still on the appliance as a hand-recoverable copy, but the "both claims coexist"
#      rollback window closes at merge time, not at a cleanup step you choose.
```

**The owner an NFS export shows is an artifact, and a block claim takes it literally.** Every CSI
NFS share here is created with mapall root:wheel — on the appliance `midclt call sharing.nfs.query`
shows `mapall_user: root` and `mapall_group: wheel` on every share commented
`CSI volume nova/home-ops/nfs/<tier>/pvc-<uuid>`, and `/etc/exports` renders each one as
`anonuid=0,anongid=0,all_squash` (read on the appliance 2026-12-25) — so the server authorizes
every client as root:wheel, and the on-disk owner is whatever an earlier root copy or chown left
there (magpie: `0:65532`), not the uid the app runs as. Over NFS that never shows: root reads
anything, which is why the mover pod works and why the app read files it did not own. On the block
device the kernel checks the real owner, and `0:65532` mode `0600` is unreadable for uid 65532.
That is ADR-0099 › Ran (2026-12-24, PRs #62 and #64): the first pod on `magpie-state-block`
logged `permission denied` on `providers.json`, `logins.json`, `settings.json` and
`caller-keys.json`, and `chown -R 65532:65532` from a root pod on the claim, app at zero
replicas, cleared it. The step above is that fix, placed before the mover pod goes away; it
applies to every `truenas-nfs-*` → `truenas-iscsi-*` move, while block→block and NFS→NFS moves
keep the owner they copied. A volume that legitimately holds several uids — not seen in this
estate yet — needs a decision per owner, not one recursive chown.

Budget the copy at the **NFS round trip**, not the pool's write speed — the bytes cross the
network twice, so halve the link: ~50–125 MB/s, i.e. seconds for a small volume and 30–70 minutes
for a 200 GiB one. That is the price of not being root on the appliance, and it is why the large
volumes migrate in their own window.

**`-aHA`, not `-aHAX`.** The first real migration failed `code 23` on
`rsync_xal_set("…", "security.selinux"): Not supported` — the source carries a `security.selinux`
xattr the target export refuses with `ENOTSUP`, so `-X` turns every affected file into an error
while transferring it correctly anyway (`/data` needed a second pass to stop reporting one).
Nothing this estate stores depends on extended attributes; ACLs (`-A`) do matter and are supported.
Verify with `diff -r --brief`, never with rsync's exit code alone.

```bash
# ---- after PR 2 is verified live: retire the old claim. ORDER MATTERS — see "Deleting" below.
kubectl -n "$ns" delete pvc "<old-claim>"
```

For a `scratch` volume — and for a cache whose contents are cheaper to regenerate than to copy —
skip the copy entirely and do only PR 1 + PR 2: the app fills the new claim itself. When the bytes
are worth keeping and the app cannot stop while they move, the copy runs to a **point in time**
rather than to equality — see the live-writer clause below for what to record instead.

**Two practicalities the batch-2 copies settled.** First, the copy's source is the old dataset's
NFS path, not its claim: mount it with a direct `nfs:` volume (`server: truenas.example.com,
path: /mnt/<volumeHandle>`) and the app never has to stop for the first pass. The delta pass is
then seconds. Second, run the copy **in the pod** (a `command:` that ends by printing
`du -sb` of both sides and a file count), not through a long `kubectl exec`: an `exec` holding an
NFS pipe open for more than a few minutes is cut by the API server's streaming timeout, and it
takes the pipe with it. `apk add rsync` needs a beat to land before the next `exec` — a `127` on
`rsync` means it has not, not that the copy failed.

**Budget by file count, not bytes.** Batch 3 made this concrete: `lanraragi-library` at 46 GiB in
25,653 files took 75 minutes; `syncthing-folders` at 11 GiB in **95,383** files (a code workspace
under `.git`) took 3 h 20. Over NFS every file is a round trip, so a tree of small objects crawls at
~10 files/s whatever the link does, and the `du -sb` figure climbs by megabytes per quarter-hour
while it looks stuck. Check `find -type f | wc -l` against the source before concluding a copy has
hung — bytes alone will tell you it is not moving when it is.

**Delete the copy pods before stopping the app**, and let the delta pods go the same way — the
`dataset is busy` ordering under "Deleting" is the reason.

Verify a copy on three axes, because each one alone has lied at least once: `rsync --dry-run
--itemize-changes --delete` reporting zero pending entries, `du -sb` agreeing on both sides, and
`find -type f | wc -l` agreeing on both sides. Then the delta pass is the same command, once more,
after `scale --replicas=0`.

**A source with a live writer cannot be copied to an exact result, and here the second pass is not
cheap.** `hath-upload-cache` is the measured shape (2026-12-13, #685): **437.7 of 453.5 GiB** and
**255/255** top-level directories complete, with a spot check of three subdirectories short by 1–4
files each (1,372 → 1,368, 2,297 → 2,296, 3,277 → 3,273). None of that is a copy defect: the
missing files are the intake the copy outran, 15.8 GiB of it over ~20 hours at ~50 files/s. The
delta pass that makes every other copy in this section exact is a **full metadata walk** here
whatever the byte delta is — another 16–20 hours across 3M files — so at this size "just run it
twice" is a budgeting decision, not a handful of seconds.

So decide which of three the volume is before the copy starts:

- **the app can stop for the delta pass** — the ordinary case, and what the block above assumes:
  quiesce, run the delta, and require all three axes to agree.
- **the app cannot stop and it refills itself** (`hath`'s cache, `lancache-store`, any `scratch`
  volume): accept the shortfall, and write the three measurements into the PR rather than a claim
  of equality — bytes on both sides, directories completed, and a per-subdirectory file count.
  A point-in-time gap is acceptable **only** for a volume whose app regenerates what is missing.
- **the app cannot stop and it does not refill** (a library, a database, someone's state): do not
  copy it live at all. Take the outage, or restore a snapshot ("Restore from a scheduled
  snapshot") — a gap that nothing regenerates is data loss nobody notices until much later.

### When the two claims sit in different namespaces, the copy is a socket between two pods

The `pvc-mover` pod above mounts **both** claims, which a namespace rename cannot do: a PVC
reference is namespace-local and the claim is `ReadWriteOnce` on a block tier, so the old claim in
the old namespace and the new claim in the new namespace can never share a pod. The obvious
substitute — `kubectl exec src -- tar -cf - . | kubectl exec -i dst -- tar -xf -` — works, but it
drags every byte through the operator's laptop; the fast path is the two pods talking to each
other, one `tar` stream over a TCP socket on port 9000. That is the shape the 2026-12-16
qbittorrent cutover used (#807, `qbittorrent-private/qbittorrent-config` →
`qbittorrent/qbittorrent-config`): **rc=0 in under a minute for 1.23 GiB, in-cluster, the archive
never leaving the nodes.**

**Quiesce the source first — 0 replicas is not enough on its own.** Suspend the HelmRelease, or its
next 30m reconcile puts the replica back and writes into the volume mid-stream:

```bash
flux suspend helmrelease <release> -n <old-ns>
kubectl -n <old-ns> scale deploy/<app> --replicas=0
```

An earlier, interrupted attempt in that cutover left Qt `.conf` temp files and a `.nfs…`
silly-rename behind for exactly this reason.

```bash
# ---- source pod, in the OLD namespace — serves `tar -C /state -cpf - .` on :9000
kubectl -n <old-ns> apply -f - <<'EOF'
apiVersion: v1
kind: Pod
metadata:
  name: state-src
spec:
  restartPolicy: Never
  containers:
    - name: src
      image: library/python:3.15-alpine
      command:
        - python3
        - -c
        - |
          import socket, subprocess
          s = socket.socket()
          s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
          s.bind(("0.0.0.0", 9000))
          s.listen(1)
          print("SRC listening on 9000", flush=True)
          conn, addr = s.accept()
          print("SRC conn from", addr, flush=True)
          rc = subprocess.call(["tar", "-C", "/state", "-cpf", "-", "."], stdout=conn)
          print(f"SRC stream rc= {rc}", flush=True)
      volumeMounts: [{name: state, mountPath: /state}]
  volumes:
    - name: state
      persistentVolumeClaim: {claimName: <old-claim>}
EOF
kubectl -n <old-ns> wait --for=condition=Ready pod/state-src --timeout=300s
# wait for "SRC listening on 9000" in `kubectl -n <old-ns> logs state-src` before the next step

# ---- destination pod, in the NEW namespace — connects by pod IP (SRC_IP env)
src_ip=$(kubectl -n <old-ns> get pod state-src -o jsonpath='{.status.podIP}')
kubectl -n <new-ns> apply -f - <<EOF
apiVersion: v1
kind: Pod
metadata:
  name: state-dst
spec:
  restartPolicy: Never
  containers:
    - name: dst
      image: library/python:3.15-alpine
      env:
        - {name: SRC_IP, value: "$src_ip"}
      command:
        - python3
        - -c
        - |
          import os, socket, subprocess
          c = socket.create_connection((os.environ["SRC_IP"], 9000), timeout=10)
          c.settimeout(None)   # the inherited fd MUST be blocking — see below
          p = subprocess.Popen(["tar", "-C", "/state", "-xpf", "-"], stdin=c)
          rc = p.wait()
          print(f"DST extract rc= {rc}", flush=True)
          c.close()
      volumeMounts: [{name: state, mountPath: /state}]
  volumes:
    - name: state
      persistentVolumeClaim: {claimName: <new-claim>}
EOF
kubectl -n <new-ns> wait --for=condition=Ready pod/state-dst --timeout=300s
kubectl -n <old-ns> logs -f state-src      # SRC conn from (...) / SRC stream rc= 0
kubectl -n <new-ns> logs state-dst         # DST extract rc= 0
```

**The line that is not optional: `c.settimeout(None)`.** The first attempt failed with a signature
that reads like data corruption:

```
SRC conn from ('10.244.0.100', 56016)
SRC stream rc= -13
DST … tar: invalid tar magic
DST extract rc= 1
DST after: 4096	/state   DST entries: 1
```

`-13` is SIGPIPE on the source `tar`; the destination had stopped reading after `tar: invalid tar
magic`, which is busybox tar's complaint about the *header's magic bytes*. The archive was fine —
the first block had a valid checksum and `ustar` at offset 257, and rebuilding the same stream into
a `tar -tvf -` inside the source pod reproduced the failure immediately. **Cause**:
`socket.create_connection((ip, 9000), timeout=10)` returns a socket in timeout mode, which sets
`O_NONBLOCK` on the underlying fd. `subprocess.Popen([...], stdin=sock)` hands that fd to `tar`,
whose `read()` then returns `EAGAIN` — not EOF, not a short read — so tar declares the magic
invalid and exits 1; the server's write hits a closed socket and dies of SIGPIPE. An inherited fd
must be blocking: `c.settimeout(None)` (or `os.set_blocking(c.fileno(), True)`; you can check it
with `os.get_blocking(c.fileno()) is True`).

**Verify with per-file md5, not `du -sb` or `find | wc -l`.** `tar` cannot archive unix sockets and
says so (`tar: ./qBittorrent/ipc-socket: socket ignored`), so the two sides will never agree on
bytes or entry count — in this cutover that was exactly the 181 vs 179 entry gap and the ~60 KiB
`du` difference, not a copy defect. Compare per-file hashes instead (and for the big ones, md5
alone):

```bash
for x in "<old-ns> state-src" "<new-ns> state-dst"; do
  set -- $x
  kubectl -n "$1" exec "$2" -- sh -c 'cd /state/qBittorrent && md5sum \
    torrents.db torrents.db-wal torrents.db-shm qBittorrent.conf \
    categories.json rss/download_rules.json rss/feeds.json watched_folders.json'
done
```

8/8 hashes matched on 2026-12-16 between `qbittorrent-private/qbittorrent-config` and
`qbittorrent/qbittorrent-config`, including the 1.246 GiB `torrents.db`; the two sides' entry
counts differed only by the sockets. Delete both copy pods once the hashes match, before the app
comes up on the new claim.

**A destination `Job` is convenient but its completed pod cannot be `exec`ed into** (`cannot exec
into a container in a completed pod`), so any follow-up check needs its own pod or must be folded
into the Job's own script — this cutover's md5 list ran that way, from a separate verify pod,
after deleting the copy Job.

### A claim the chart names itself cannot be copied into, so it is recreated instead

Everything above assumes the new claim can exist **beside** the old one — that is what makes the
copy a run-with-no-downtime. Two shapes break that assumption, and the second one is worth
recognising because it looks like the first:

- a `volumeClaimTemplate` on a StatefulSet (`database/valkey-data`, `vmalertmanager`): the class
  lives in the template, the claim's name is the pod's, and the template is immutable;
- a **named** claim the operator creates from a spec (`vmsingle`, `vlsingle` — `VMSingle.spec.
  storage` is a pass-through PVC spec and the claim is `vmsingle-<cr>`): the name is fixed by the
  operator, so a second claim on the new class cannot have it.

In both cases the only claim that can carry the target name is the one created **after** the old one
is gone, so the class change is not a migration but a recreate: edit the class in git, let it
reconcile, then delete the claim and let the operator provision the empty replacement. **The data in
the old volume is then only on the appliance**, under a `Released` PV, until it is destroyed.

The naive order — delete the claim, delete the StatefulSet, wait — **deadlocks**, and both halves of
that were measured on 2026-12-05 (#488, `vmsingle` and `vmalertmanager`):

- **`kubernetes.io/pvc-protection` keeps the claim alive while any pod references it** — including
  the `Pending` pod the operator creates *because* you deleted the claim, so "delete the claim, then
  set `replicaCount` back to 1" hangs on its own new pod. `vmsingle` also still had a **Succeeded**
  pod from ten days earlier among the pods that referenced the claim. Scale the workload to zero
  first (`VMSingle`/`VLSingle` accept `spec.replicaCount: 0`; the operator honours it), delete every
  pod the check below returns — whatever its phase — then delete the claim, then scale back.

  ```bash
  claim=<claim>; ns=monitoring
  kubectl -n "$ns" get pods -o json | jq -r --arg c "$claim" '
    .items[] | select(any(.spec.volumes[]?; .persistentVolumeClaim.claimName==$c)) | .metadata.name'
  ```

- **A recreated StatefulSet adopts the existing claim by name**, so deleting the STS first is not a
  reset — the operator rebuilds it within seconds, its pod mounts the old claim, and the claim can
  then never be deleted. What does work: drop the claim's `pvc-protection` finalizer (the `Retain`
  reclaim policy means the *data* is on the PV, not in the PVC object, so removing the guard costs
  nothing here), confirm the claim is gone, then delete the STS so the rebuild finds no claim and
  creates a fresh one on the new class.

  ```bash
  kubectl -n monitoring patch pvc "$claim" --type merge -p '{"metadata":{"finalizers":null}}'
  kubectl -n monitoring wait --for=delete pvc/"$claim" --timeout=60s
  kubectl -n monitoring delete sts vmalertmanager-victoria-metrics-k8s-stack
  ```

Then **expect the first dataset destroy to be refused once.** An iSCSI zvol returns `422 dataset is
busy` for a few minutes after its pod is gone — a LUN/session drain, not the stuck shape the
"Deleting" section records for NFS datasets (which clears with a lazy unmount on the appliance).
Both monitoring zvols went `200` on a retry four minutes later. So: retry once after a few minutes,
and only after that read a `busy` as the stuck kind.

That is a legitimate answer when the volume holds a bounded, replayable asset rather than state:
the three monitoring claims went this way on 2026-12-05 (#488), dropping 1.8 GiB of series, 14 days
of logs and 544 KiB of silences, because the alternative was a maintenance window plus binding each
old PV to a temporary claim to copy out of. It is **not** an answer for app state — those keep the
copy walk above.

Verified after the change, per the "Verify" section, all three: `volumeHandle`
`nova/home-ops/iscsi/snap7d|snap30d/pvc-…`, and a `pool.snapshottask` on the appliance at `40 3`/7
DAY, `40 3`/7 DAY and `20 3`/30 DAY (tasks 37, 38, 39).

Either way, say it out loud before merging: what is being thrown away, and what the operator is
expected to rebuild. A tier change that silently lands as "the volume came back empty" is exactly
the failure this document exists to prevent.

### A Cluster's storage is a recreate too, and its copy is a physical one

A CNPG `Cluster` cannot even take the walk above: one `spec.storage.storageClass` covers every
instance, `spec.storage` changes are not reconciled onto existing claims, and the class only reaches
a volume the driver created from nothing. So re-tiering PGDATA is: declare a second Cluster on the
new class, copy the data into the volume the driver creates for it, cut the consumers over, then
delete the old Cluster — all of it in `#488 PR3`, with the reasoning in ADR-0057.

**The copy is `bootstrap.pg_basebackup`, not a restore, and that is not a preference.** Verified in
`truenas-csi` v1.4.0: `createVolumeFromSource` returns one branch *before* the three create functions
that call `createSnapshotTaskFromParameters`, so a volume restored from a `VolumeSnapshot` gets **no
snapshot task and no error**; it builds the iSCSI extent with `defaultISCSIBlocksize` (512) instead
of the class's `iscsi.blocksize` (4096); and the new zvol is a ZFS clone whose origin is the old
dataset, which then cannot be destroyed until the clone goes. pg_basebackup into a driver-created
volume has none of those, and it needs a credential the apps' roles do not have: a login with
`REPLICATION` (`app` is `rolsuper=f, rolreplication=f`; `postgres` has no usable password because
`enableSuperuserAccess` is off), which is why `pgbootstrap` exists and why the `Cluster` lists it in
`managed.roles`.

The cutover itself, in the order that keeps the data honest:

```bash
# 0. both Clusters are declared and the copy has converged (pg is Healthy, same row counts)
# 1. STOP. A DSN merge IS the cutover — see "The cutover is a merge" below. If the DSNs are
#    already on main, step 4 has effectively happened; measure, don't quiesce.
# 2. verify: pg-cluster has zero client backends; pg's row counts are identical-or-higher
# 3. move the 14 Database CRs to pg — see "The Database CRs" below, it is NOT an edit
# 4. flip the 14 DSNs to pg-rw.database.svc.cluster.local (or confirm Flux already did)
# 5. retire the old Cluster — see "Retiring the old Cluster" below. It is NOT a plain
#    `kubectl delete`: the owner chain must be cut first or every recovery point goes.
```

#### The cutover is a merge, not a window

Measured 2026-12-05: the DSNs reached `main` with the Cluster-rename PR, so the *next*
unrelated merge made Flux roll all 13 writers to `pg` at once, before the "quiesce" step
had run. Seven rows were written to the old cluster in the copy→cutover gap (append-only
queue/history tables, already superseded on `pg`) — nothing lost, but the designed order
never happened. **Treat the merge that ships the DSN change as the window itself**, or ship
the DSNs in a PR that is merged *inside* the window. Do not assume the flip waits for you.

#### Retiring the old Cluster: cut the owner chain first

`kubectl delete cluster pg-cluster && kubectl delete scheduledbackup pg-cluster-daily` as
written destroys the entire recovery-point history, and neither ADR-0013's ownership rule nor
`Retain` saves it:

- the 357 `Backup` objects are owned by the **ScheduledBackup** (`backupOwnerReference: self`,
  `controller: true`) — deleting it GCs them, and with them the 150 snapshots they own;
- 164 of the 314 `VolumeSnapshot` objects are owned by the **Cluster** itself (the pre-fix
  `snapshotOwnerReference: cluster` ones) — deleting it GCs those.

So, in this order — and **read the owners off the live objects, never off an ADR**:

```bash
# 1. cut every link: ownerRefs off the Backups, then off the VolumeSnapshots
kubectl -n database get backup -l cnpg.io/cluster=<old> -o name \
  | xargs -n1 -I{} kubectl -n database patch {} --type json -p '[{"op":"remove","path":"/metadata/ownerReferences"}]'
kubectl -n database get volumesnapshot -l cnpg.io/cluster=<old> -o name \
  | xargs -n1 -I{} kubectl -n database patch {} --type json -p '[{"op":"remove","path":"/metadata/ownerReferences"}]'
# 2. COUNT them. Write the numbers down.
# 3. delete the ScheduledBackup, then the Cluster
# 4. COUNT again — the numbers must be identical. If they fell, the chain was not fully cut.
```

The mechanism is ordinary Kubernetes GC: a dependent with no `ownerReferences` outlives its
former owner; with one, it does not. Verify it on a throwaway pair before trusting it with
671 objects. What remains is a set of ownerless objects plus two `Released` PVs whose `Retain`
datasets hold the ZFS snapshots — the 30-day window, spent on the appliance and in the API
 alike.

#### The Database CRs are not renamed, they are deleted and recreated — under `retain`

`Database.spec.cluster` is **immutable**: the CRD carries `self == oldSelf` on it ("cluster
reference is immutable after creation"). Renaming 14 CRs to `pg` in place made Flux's dry-run refuse
the whole `infra-database-cluster` Kustomization and nothing else in it applied either (#519, caught
only by the webhook). There is no field-manager or annotation route around a CEL rule.

So the CRs move in three steps, and the **order is what makes it safe**:

1. `databaseReclaimPolicy: retain` on every CR that is still on `pg-cluster` (done in git — the
   default is `delete`). This is the load-bearing line: under `delete`, step 2 is `DROP DATABASE`
   for thirteen apps at once, and step 3 then recreates each CR pointing at an **empty** database —
   a silent, total loss that reads as success. Under `retain` the database outlives its CR. Verified
   live on 2026-12-05 rather than read from a doc: a throwaway `Database` under `retain` was deleted
   and `pg_database` still listed its database afterwards.
2. `kubectl -n database delete database <name>` for each — by hand, because Flux cannot delete an
   object its manifest still declares, and because the manifests are what step 3 changes.
3. Point the 14 files at `pg` and reconcile: each CR is recreated **against the database the copy
   already brought over** — the operator adopts an existing database of that name, it does not
   create a fresh one. Verified live on 2026-12-05 the same way as `retain`: a database with a row
   in it, its CR deleted under `retain`, the CR recreated → the row was still there. Confirm with a
   **row count against the pre-cutover numbers**, not with the CR existing — `status.phase` is left
   empty by this operator version and reads as "nothing happened" either way.

If a step fails, nothing is lost at any point: before step 2 the CRs are simply still there; between
2 and 3 the databases exist on both Clusters with no CR on either; after 3 the old Cluster's copies
are untouched until step 5.

Verify per new volume, as always: `volumeHandle` at `nova/home-ops/iscsi/snap30d/pvc-…`, and a
`pool.snapshottask` on the appliance at `20 3` / 30 DAY — on **both** instances, since one
`storageClass` covers the pair.

### The 30-day window, and how it closes

The old Cluster's datasets are its last copy of PGDATA and they outlive its CR by a month. Closing
the window is a deliberate sequence, not a cleanup — the `Backup`/`VolumeSnapshot` objects are
`k8s-state` assets that name ZFS snapshots inside those datasets, so destroying the datasets first
leaves k8s pointing at handles that will never resolve. Ran end to end on 2026-12-16 for
`pg-cluster` — closed at day 11 of its 30 by decision, #526 — and the counts below are that run's:

1. delete the old Cluster's `Backup` objects, or the reaper's allowlist will keep listing recovery
   points that no longer exist. Their `VolumeSnapshot`s do **not** go with them: both lost their
   ownerRef when the Cluster was deleted, so all 314 survived this step and step 2 is required;
2. delete the `VolumeSnapshot`s by the Cluster's label (`cnpg.io/cluster=<old>`);
3. delete the `VolumeSnapshotContent`s that **name the datasets**, on `spec.source.volumeHandle`.
   Neither a cluster label nor `spec.source.snapshotHandle` will find them: a dynamically
   provisioned content keeps its handle in `status.snapshotHandle` (`spec.source.snapshotHandle`
   is only set for pre-provisioned snapshots), so a `jq` reading the spec selects nothing and
   leaves every content behind — the exact state the order here exists to prevent. A hand-made
   milestone `VolumeSnapshot` carries no `cnpg.io/cluster` label at all, so nothing in steps 1–2
   ever sees it and only `recursive` in step 4 would take it: check for contents naming the
   dataset, and decide what happens to them before destroying anything;

   ```bash
   kubectl get volumesnapshotcontent -o json \
     | jq -r '.items[]
         | select((.spec.source.volumeHandle // "") | test("<first-8-of-uuid>|<second-8>"))
         | .metadata.name' \
     | xargs -r kubectl delete volumesnapshotcontent
   ```

   Order 2 → 3 is load-bearing for a second reason: the contents carry
   `volumesnapshotcontent-bound-protection`, so they sit in `Terminating` until the
   `VolumeSnapshot` referring to them is gone (the snapshots' own
   `volumesnapshot-as-source-protection` releases on its own within a couple of minutes);
4. destroy the datasets (task → dataset, per "Deleting" below; expect one `422 dataset is busy` and
   retry after a few minutes, as the note above the iSCSI section explains);
5. delete the `Released` PVs, and the `truenas-iscsi-retain` class once no PV names it;
6. confirm: 0 `Backup`/`VolumeSnapshot` on the label, 0 contents naming the datasets, both datasets
   404 on the appliance, no `pool.snapshottask` still keyed to them, and `mise run pv-audit` clean.

## Restore from a scheduled snapshot

These are ZFS snapshots, so k8s cannot see them. Recovery adopts one into a
`VolumeSnapshotContent` using the "pre-provisioned" convention. Three objects, in this order.

Ran end to end on 2026-12-04 (`vaultwarden`, 3.2 MiB, `snap30d`): adopted, cloned, mounted,
`diff -r` identical, and the clone confirmed to carry **no** snapshot task — the cost ADR-0055
predicts for anything created from a `VolumeSnapshot`.

**Before you start: the tier's directory must exist.** A clone is created by the driver's
`createVolumeFromSource`, which calls `CloneSnapshot` and *not* `createNFSVolume` — so it never sets
`create_ancestors` the way a plain volume does. Restoring into a tier that has never held a volume
fails, and it fails with the wrong message: `NotFound: source snapshot … not found`, blaming a
snapshot that is present and listed. Create the parent first (the first plain volume migrated into a
tier does it too):

```bash
curl -s -X POST -H "Authorization: Bearer <key>" -H 'Content-Type: application/json' \
  -d '{"name":"nova/home-ops/nfs/<tier>","type":"FILESYSTEM","create_ancestors":true}' \
  https://truenas.example.com/api/v2.0/pool/dataset
```

```bash
# the exact handle, from the appliance (see "Verify" above)
handle='nova/home-ops/nfs/snap30d/pvc-<uuid>@auto-2026-12-05_03-20'
```

```yaml
# 1. the VolumeSnapshot, deliberately Pending — it names content that does not exist yet
apiVersion: snapshot.storage.k8s.io/v1
kind: VolumeSnapshot
metadata:
  name: restore-vaultwarden
  namespace: vaultwarden
spec:
  volumeSnapshotClassName: truenas-csi
  source:
    volumeSnapshotContentName: restore-vaultwarden
```

```bash
kubectl -n vaultwarden get volumesnapshot restore-vaultwarden -o jsonpath='{.metadata.uid}'
# 2. paste that uid into volumeSnapshotRef.uid below, then apply
```

```yaml
# 3. the Content that adopts the ZFS snapshot. deletionPolicy: Retain — no CSI path may ever
#    delete this snapshot, and `source.snapshotHandle` is the whole point of the object.
apiVersion: snapshot.storage.k8s.io/v1
kind: VolumeSnapshotContent
metadata:
  name: restore-vaultwarden
spec:
  volumeSnapshotClassName: truenas-csi
  deletionPolicy: Retain
  driver: csi.truenas.io
  source:
    snapshotHandle: nova/home-ops/nfs/snap30d/pvc-<uuid>@auto-2026-12-05_03-20
  volumeSnapshotRef:
    name: restore-vaultwarden
    namespace: vaultwarden
    uid: <uid from step 1>
```

```yaml
# 4. a PVC from it. storageClassName: truenas-nfs-scratch, NOT the app's tier — a volume created
#    from a snapshot gets no snapshot task (ADR-0055), so putting it on a snap* class would be a
#    lie the class cannot keep.
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: restore-vaultwarden
  namespace: vaultwarden
spec:
  accessModes: [ReadWriteOnce]
  storageClassName: truenas-nfs-scratch
  dataSource:
    apiVersion: snapshot.storage.k8s.io/v1
    kind: VolumeSnapshot
    name: restore-vaultwarden
  resources:
    requests:
      storage: 5Gi
```

Mount it in a throwaway pod, take what you need, then delete the PVC (`Delete` on `scratch` really
does free the dataset). If the restore is meant to *become* the app's volume, recreate it as a plain
PVC on the right tier and `rsync` into it — the same walk as a migration, for the same reason.

## Deleting a `snap*` PVC

`Retain` means `DeleteVolume` never runs, and `DeleteVolume` is what calls
`deleteSnapshotTaskForDataset`. A PVC deleted without the steps below leaves a dataset whose
periodic task keeps snapshotting it **forever** — invisible, unbilled, and on a pool with 20 TiB
free of 87. Fixed order, or the task outlives the data it was protecting. The protocol's own
plumbing outlives it the same way, and how much of it there is depends on the protocol: an NFS
share dies with the dataset (step 4 needs nothing extra for it), while an iSCSI extent and its
target do not, so step 2 exists only for those:

```bash
handle=nova/home-ops/nfs/snap30d/pvc-<uuid>     # an iSCSI handle is
                                                # nova/home-ops/iscsi/snap30d/pvc-<uuid>

# 1. the task — this is what stops new snapshots appearing. DELETE on the id, and the
#    `POST .../snapshottask/delete` this step used to print is a 404 on TrueNAS-25.10.4 — the
#    same verb-moved-to-id route as the dataset below, measured 2026-12-14 (#724) against the two
#    tasks that outlived lldap's directory claim: `POST .../snapshottask/delete` answered 404 for
#    both, `DELETE .../snapshottask/id/<id>` answered 200 `true`. Get the id from the audit's
#    report (it prints every task keyed to a dataset, not just the newest).
curl -s -X DELETE -H "Authorization: Bearer <key>" -H 'Content-Type: application/json' -d '{}' \
  https://truenas.example.com/api/v2.0/pool/snapshottask/id/<task-id>

# 2. iSCSI ONLY — the extent and its per-volume target, the rest of what `DeleteVolume` does.
#    Skip this step for an NFS volume. On iSCSI the zvol also carries an `iscsi/extent` whose
#    `path` is `zvol/<handle>` and a target named `csi-<handle, / -> ->`, and `Retain` left both
#    of them pointing at a dataset that is about to stop existing (#809, 2026-12-17: extent 103
#    and target 99 outlived qbittorrent's old claim). Find them by the volume's uuid:
uuid=<uuid>
curl -s -H "Authorization: Bearer <key>" https://truenas.example.com/api/v2.0/iscsi/extent \
  | jq -r --arg u "$uuid" '.[] | select(.path // "" | test($u)) | "\(.id)\t\(.path)"'
curl -s -H "Authorization: Bearer <key>" https://truenas.example.com/api/v2.0/iscsi/target \
  | jq -r --arg u "$uuid" '.[] | select(.name // "" | test($u)) | "\(.id)\t\(.name)"'

#    Delete the EXTENT first: on 25.10.8 (measured 2026-12-17) that cascades its `iscsi/targetextent`
#    row, where `DELETE .../iscsi/targetextent/id/<id>` with a `{}` body answered 422 `force: Input
#    should be a valid boolean`. Then the target, and read both lists back empty.
curl -s -X DELETE -H "Authorization: Bearer <key>" -H 'Content-Type: application/json' -d '{}' \
  https://truenas.example.com/api/v2.0/iscsi/extent/id/<extent-id>
curl -s -X DELETE -H "Authorization: Bearer <key>" -H 'Content-Type: application/json' -d '{}' \
  https://truenas.example.com/api/v2.0/iscsi/target/id/<target-id>

# 3. confirm nothing new arrived (compare against step 1's list after a few minutes)

# 4. the dataset, and with it every snapshot it held. Through the API, not SSH: `zfs destroy`
#    needs root and the appliance's SSH account is not root. Note the verb — dataset deletion is
#    DELETE on the id, and `POST .../id/<ds>/delete` is a 404 that reads like a missing dataset.
#    RECURSIVE GOES IN THE BODY, NOT THE QUERY — measured 2026-12-09 on a `snap30d` cohort
#    member: `?recursive=true` answered 422 `cannot destroy …: filesystem has children`, listing
#    the dataset's own snapshots, and `?recursive=1` answered the same. The body form returned
#    200. The trap is that the FAILED call had already deleted the dataset's NFS share, so the
#    second attempt's error was the only evidence the dataset was still there at all.
curl -s -X DELETE -H "Authorization: Bearer <key>" -H 'Content-Type: application/json' \
  -d '{"recursive": true, "force": false}' \
  "https://truenas.example.com/api/v2.0/pool/dataset/id/$(uv run --quiet python -c \
    'import urllib.parse,sys;print(urllib.parse.quote(sys.argv[1],safe=""))' "$handle")"

# 5. the Released PV, and any KEEP entry in scripts/pv-audit.py that named it
kubectl delete pv <pv>
```

### Finding what was missed: `mise run dataset-audit`

The steps above are a procedure, and a procedure somebody skips leaves no trace a Kubernetes
check can see. `scripts/dataset-audit.py` (#487, ADR-0055) is the detector: it reads the live
StorageClass list for the trees this repo owns (`pool` + `datasetPath`), asks the appliance for the
datasets under each, and compares them against every PersistentVolume's `spec.csi.volumeHandle` and
static `spec.nfs.path`. What is left over is the invisible storage — 23 datasets under `nova/k8s`
alone when the issue was filed, the largest 432 GiB.

```bash
sops -d infrastructure/storage/truenas-csi-secret.sops.yaml \
  | yq -r '.stringData."api-key"' > /dev/shm/tn.key && chmod 600 /dev/shm/tn.key
export TRUENAS_API_KEY="$(cat /dev/shm/tn.key)"
mise run dataset-audit
rm -f /dev/shm/tn.key

# A host-managed tree the audit deliberately does not audit by default (ADR-0059: it is not a
# Snapshot class artifact): the k3s-era nova/important/app, 62 GiB with no PV naming it.
mise run dataset-audit -- --prefix nova/important/app
```

Every orphan is reported with its `used`, its newest snapshot (any name — a hand-taken `@migrate`
is as interesting as an `auto-…` when the question is "what does this hold") and the **id of every
`pool.snapshottask` still keyed to it**. That last field is what makes the report actionable rather
than a `zfs destroy` prompt: on a `snap*` tier the task is the thing step 1 has not happened to
yet, and once someone deletes the dataset without it, the task has nothing to snapshot and
TrueNAS starts failing it silently. Every task, not the newest: one dataset can carry more than
one, and the two are reported as separate lines because both have to be deleted.

A dataset someone decided to keep goes in the script's `KEEP` map with its reason — the same
contract `scripts/pv-audit.py` and `scripts/pvc-audit.py` carry, and the reason a deliberate
recovery point does not fail the audit with exit 1 forever. ADR-0013's four hand-taken
`VolumeSnapshotContent` objects are the first candidates: their handles name datasets that went
with the `datasetPath: k8s` change, they are kept as the only trace of the 22 lost recovery
points, and each has to be entered by name with its own reason. The same bucket also catches a
content whose handle names a dataset that is gone for a reason nobody chose — which is the shape a
half-deleted volume leaves.

Deleting the PVC before step 1 is recoverable (do 1–4 anyway); deleting the dataset before step 1
is not, because the task then has nothing to snapshot and TrueNAS will start failing it silently.

Step 4 needs no fifth step for the NFS share: destroying a dataset through the API removes the
shares that point into it (verified on seven datasets in batch 1 — zero dangling shares
afterwards), which is the half `DeleteVolume` normally does. Confirm it if you ever destroy a
dataset whose share does not sit under it, because a share pointing at a missing path is a broken
export, not a no-op. The iSCSI half is step 2, and it does *not* clean itself up: a zvol destroyed
with its extent still attached leaves the extent pointing at a path that no longer exists.

**`dataset is busy` (HTTP 422, errno 16) is a stuck ZFS unmount, and a lazy unmount on the
appliance clears it — no reboot needed (measured 2026-12-25).** Each one refuses `DELETE` with
`cannot unmount … pool or dataset is busy` — no NFS share left, no client holding it, no stage
mount on any node (`talosctl -n <ip> mounts`), no child dataset — and `zfs unmount -f` **as root
on the appliance refuses too**. That is not a wedge. Nothing in userspace holds these; a kernel
reference does, and the one that fits every observation is knfsd's: its export lookup and file
caches outlive the share, and `fuser`/`lsof` cannot see kernel threads (ADR-0099 caught the one
visible shape, an NFSv4 open state still listed for a node). `-f` does nothing on Linux because
OpenZFS maps `MS_FORCE` to `MNT_FORCE` (`lib/libspl/include/os/linux/sys/mount.h`, 2.3.9), which
the kernel honours only for filesystems that implement `umount_begin` (NFS, FUSE); ZFS does not, so
it is the plain umount again. The kernel's own lazy unmount is the release:

```bash
# on the appliance, as root; the mountpoint is /mnt/<handle>
sudo umount -l /mnt/nova/home-ops/nfs/snap30d/pvc-<uuid>
zfs get -H -o value mounted nova/home-ops/nfs/snap30d/pvc-<uuid>   # -> no
```

It returns at once, the mount leaves `/proc/mounts`, and the dataset is then step 4's to delete:
`DELETE` once more. Before the lazy unmount, confirm the share is really gone — `sudo exportfs
-v` and `/proc/fs/nfsd/exports` empty — because a live export holds the mount legitimately, and
the fix for that is the share, not the unmount.

**The lazy unmount frees the mount, not the superblock.** If `DELETE` still answers `busy`
afterwards, read `sudo cat /proc/fs/nfsd/clients/*/states`: an `open` naming one of this volume's
files is ADR-0099's shape, a stale NFSv4 open the node never closed (its `filename` is relative
to the export root, so grepping the uuid finds nothing — look for the file). The server never
laundries it on its own: it expires state per *client*, and the node renews every few seconds for
its other 77 states. Release it where it is narrowest — the one client, not the appliance:

```bash
# on the appliance: the client directory whose info names the node
sudo grep -E 'address|name' /proc/fs/nfsd/clients/*/info
echo expire | sudo tee /proc/fs/nfsd/clients/<id>/ctl   # forces that client's lease to expire
```

The node's `hard` mounts recover their state transparently; `systemctl restart nfs-server` does
the same to every node at once, and a node reboot is the blunt version of both. Then `DELETE`
once more.

Verified on `snap30d/pvc-ed6ebd31…` (TrueNAS 25.10.8, kernel 6.12, OpenZFS 2.3.9): share gone,
export table empty, `zfs unmount` and `zfs unmount -f` refused through 15 s of retries, `umount -l`
immediate — and the `DELETE` five minutes later still refused, because `states` listed
`magpie/log-v1.bin` open for `home-cp-2` (ADR-0099's leftover). `echo expire` on that one client;
the node came back with its 38 live states, the stale open did not, and the provisioner's next
`DeleteVolume` logged `Volume deleted successfully` — PV and dataset both gone, no reboot. The
reboots that "cleared" the earlier ones were the blunt version of both steps — a reboot is the
largest lazy unmount and an expire of every client at once. The stuck ones are
`Released`, superseded, referenced by nothing; the batch-2/3 three went after the 2026-12-10 window
(`docs/hypervisor.md` › the window, step 6) and #704's four after the next one. The 2026-12-14 pass
that cleared `nova/k8s`'s 22 orphans (and four others) went 26-for-26 on the first attempt, and
seeding each delete from the audit's own report (no share, no task, nothing mounted) is what made
that possible. `nova/k8s` is down to its single deliberate `KEEP` dataset — `pvc-03fd36c6`,
javdb-rss's state (ADR-0031).

What is **not** the cause: size, tier, app, or how long you waited (15 s, 15 s and 95 s between
last unmount and first `DELETE`). What **might** be, unverified: all three were the small volume of
an app whose *second* volume still had a mover pod mounted at the time. The four `lanraragi`
retires and every batch-1/2 one had their movers deleted **before** the app pod stopped, and none
stuck. So the working rule is an ordering, not a timer:

> finish every copy pod in the namespace, **then** stop the app, **then** wait a beat, **then** `DELETE`.

And a rule that *is* settled: **do not retry a busy `DELETE` in a loop.** Once the first attempt has
failed, twenty minutes of retries change nothing — stop, `umount -l` the mountpoint on the
appliance (above), then `DELETE` once more. #502 is the record of the ones that waited for a
reboot before that was known.

**Do not conclude "busy" means "in use" without checking all three places**: the share list, the
NFS clients, and the kubelet's mounts. In every case the first two were empty and the third was only
visible from the node — `kubectl debug` cannot reach it (kube-system enforces PodSecurity
`baseline`, which rejects the sysadmin profile), `talosctl … mounts` can.

## Known gaps

- **Nothing alerts on a stopped task.** A `pool.snapshottask` that is disabled by hand, deleted, or
  left behind by a half-created volume produces no failure, no event and no age — the shape ADR-0013
  recorded for a `ScheduledBackup` that read as healthy for 68 days. The Snapshot watch that closed
  this gap for four days was retired by ADR-0073; its design (ADR-0059) and the measurements a
  replacement needs are kept. Until one exists, the manual check is "Verify that a volume is actually
  scheduled" above, or `mise run dataset-audit` for the whole estate.
- **A stopped task is only visible through what it produced — and today, only by hand.** The check
  above measures snapshots, not contents: a task that succeeds and produces an empty or corrupt
  snapshot passes it. The only check for that is a restore drill, which is the section above.
- **A hand-made task is unwatched.** `nova/data` and `nova/data/media` cover the hardlink
  substrate and were outside the watch's denominator by construction: the watch read StorageClasses,
  and a hand-made task is not one (ADR-0059 states why that is deliberate).
- **A tier change is a migration**, not an edit: the `snapshot.*` keys reach no volume that already
  exists.
- **`pg` (né `pg-cluster`) is on this path only as a recreate**, covered above: the class change is
  a Cluster bootstrap, not a claim migration, and its old datasets lived out a 30-day rollback
  window with ADR-0057 as the decision record — that window closed at day 11 on 2026-12-16 (#526),
  destroying both datasets, 318 snapshots and 671 objects. The three monitoring claims moved on
  2026-12-05 by being recreated empty — see "A claim the chart names itself" above.
- **`truenas-nfs-retain` was empty for a day, and agent-swarm refilled it.** `database/valkey-data`
  moved to `truenas-nfs-snap7d` on 2026-12-08, and this bullet used to say the class had had no bound
  claim since then; the same launch bound **eleven** — `agent-swarm`'s `personal-*`
  `volumeClaimTemplates` claims (ADR-0062), which are `truenas-nfs-retain` and sit in the legacy
  `nova/k8s` tree with no schedule at all. So the class did not retire, it changed hands, and the
  sentence was true only for the hours between the two. ADR-0075 moves those eleven onto
  `truenas-iscsi-snap30d` on 2026-12-13, which is what makes it true again — and as of 2026-12-14
  **no object names the class at all**: no bound claim, no `Released` PV. The last dataset it ever
  provisioned was `pvc-03fd36c6` (javdb-rss's state), carried as a `KEEP` entry until it turned out
  to be a mislabel rather than a decision — ADR-0031 had explicitly rejected keeping that data, and
  its amendment records the correction — so dataset, PV and entry all went, and #704's three stuck
  `personal-*` datasets went in the same pass. The class is still declared; retiring it is its own
  change. It was retired on 2026-12-15 (#747), and deleting the manifest was enough: the `storage`
  Kustomization carries `spec.prune: true`, so the object went with the reconcile — the
  `prune: disabled` markers on a Kustomization protect THAT object from its parent's GC, never what
  it contains (`CONTEXT.md` › **Infra Pivot**). The empty `nova/k8s` root was destroyed by hand
  afterwards, which also dropped `nova/k8s` from `dataset-audit`'s denominator — the blind spot the
  next Known gap describes.
  (Its `volumeClaimTemplate` twin is the reason a class move for a StatefulSet is a claim recreate,
  not an edit: the class lives in a chart value and the claim's name is the pod's.)
  `truenas-iscsi-retain` remains the opposite case: deleted by #524 while its rollback window was
  still open, so its two `Released` PVs named a missing class (ADR-0057, amended 2026-12-07). That
  window closed at day 11 (#526, 2026-12-16) and took the two PVs with it, so as of that date no
  object names the class in either sense.
- **The flat `nova/pvc-*` tree is outside the audit's denominator.** `dataset-audit` derives the trees
  it walks from each StorageClass's `pool` + `datasetPath`, so a volume created before those existed
  — `nova/pvc-<uuid>`, neither key present — is invisible to it even when nothing names it at all.
  ADR-0036's paperclip zvol (`nova/pvc-fdb8bbd2…`, 12.16 GiB, "reported, not touched" on 2026-11-03)
  sat there unreported for six weeks and was found by hand on 2026-12-14, the same day javdb-rss's
  `Retain` claim turned out to be a real volume (ADR-0031's amendment) — the same shape, one level
  further out. The manual check is `mise run dataset-audit -- --prefix nova` — a prefix names a PARENT
  dataset, so `nova/pvc` matches nothing and the audit refuses rather than reporting clean. That run
  reports the five host-managed trees (`nova/data`, `nova/home-ops`, `nova/important`, `nova/k8s`,
  `nova/snapshots`) as unclaimed too, which is expected; read it by name. Worth running beside the
  default after a batch of retires rather than on a schedule. The legacy `nova/k8s` tree, 52
  datasets when #487 was filed, is gone: `truenas-nfs-retain` retired (#747) and its last child, the
  empty root, destroyed on 2026-12-14. The last member this repo held under `nova/pvc-*` was
  `pg-cluster`'s pair, destroyed 2026-12-16 when #526 closed the window early at day 11 — so the
  tree is empty today and the gap's next live instance arrives by the same route: a volume created
  before `pool` + `datasetPath` existed, with nothing left naming it.
