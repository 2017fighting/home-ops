# Eight unused apps retired: the shelf that memory pressure made visible

Status: Accepted (2026-11-18). Issue #301. Supersedes **ADR-0021** (Paperclip authenticated,
not `local_trusted`) — its subject no longer exists. ADR-0023 (hapi-hub) and ADR-0031
(javdb-rss) are the precedents this follows, and both stay as history, as do ADR-0011
(remote-agent's Job template), ADR-0016 (the audits that report what this leaves behind)
and ADR-0020 (which uses several of these apps as Gate Class examples).

## The problem

The cluster ran out of memory headroom, not memory. Measured 2026-11-18:

| node | memory used | memory requests | limits |
|---|---|---|---|
| home-cp-0 | 69% | 77% | 277% |
| home-cp-1 | 62% | 63% | 220% |
| home-cp-2 | 68% | 66% | 171% |

Requests are the number that stops the next pod from landing (limits are 1.7–2.8× over
allocatable, which is a separate, older decision); used is what the node really spends.
Eight apps were no longer earning either number:

| app | requests | actual | what it still cost |
|---|---|---|---|
| paperclip | 2.50Gi / 5 pods | 906Mi | 10Gi iSCSI PVC, pg-paperclip, a live tenant namespace, the agent-sandbox CRD, the `patch-k8s-plugin` toolchain, ADR-0021 |
| karakeep | 0.69Gi / 2 pods | 651Mi | 10Gi NFS PVC, an authelia OIDC client + claims_policy, and a Chrome sidecar |
| omniroute | 0.38Gi | 833Mi | 5Gi PVC, an authelia OIDC client, a `redis-secret` mirror rule |
| peerbanhelper | 0.66Gi | 509Mi | 1Gi NFS PVC, pg-peerbanhelper |
| gitea | 0.50Gi / 2 pods | 158Mi | 20Gi NFS PVC (540MB of repos), pg-gitea, the `gitea-ssh` L4 name and its Service VIP |
| meilisearch | 0.12Gi | — | 5Gi PVC, one consumer (karakeep) |
| remote-agent | 0.12Gi | 86Mi | an 8Gi RWOP scratch PVC, its own StorageClass, a pvc-audit acceptance path, an ns-audit exemption |
| netspeed | 0.03Gi | — | speedtest already covers the same checks |

The reasons were eight different ones — a model gateway about to be replaced (bifrost), a
sandbox platform that never got used, a bookmark manager that needed Chrome plus a search
engine to store links, a git server made redundant by GitHub private repos, a peer-blocker
for torrents nobody runs, a Job runner whose results were not worth their memory, a
speedtest duplicate, and the search backend behind one of the above. What they had in
common was cost without a client, in exactly the shapes ADR-0023 and ADR-0031 taught this
repo to name: a live row, a route, a derived edge surface, a PVC nobody reads, and an
image tracked by renovate.

## The decision

Retire all eight, end to end, and keep none of their state.

- **Cluster**: `apps/<app>/` and the App Registry row are deleted together (lint check 1
  keeps them 1:1), and the prune-disarm runbook is mandatory, not advisory — the rendered
  Kustomization carries both prune markers, so removing the row collects nothing. Per app:
  `flux delete kustomization <app> -n flux-system` (the finalizer prunes the app's objects
  and helm-controller uninstalls the release) → `kubectl delete ns <app>` → delete the
  `Retain` PV by hand.
- **Their exclusive infrastructure goes with them**, because a declaration whose only user
  is gone is the "nobody can tell whether it is alive" state this repo's audits exist to
  make visible:
  - `pg-gitea`, `pg-paperclip`, `pg-peerbanhelper` — Database CR + `cluster.yaml` role row
    + role-password source + the app's DB dep, which lint check 3 requires to move together;
  - `infrastructure/agent-sandbox` (the `sandboxes.agents.x-k8s.io` CRD + controller),
    which existed so paperclip's sandbox provider could create one CR per agent run;
  - the `patch-k8s-plugin` toolchain (script, `scripts/plugin-patches/`, the mise task and
    the CLAUDE.md section) — a PVC-resident wrapper for a plugin defect, documented in
    ADR-0021's addenda, that nothing else can use;
  - `truenas-iscsi-delete`, whose entire header argued the Delete policy from
    remote-agent's per-ticket scratch volumes;
  - pvc-audit's `app.kubernetes.io/managed-by: remote-agent` acceptance path, a fifth way
    to explain a claim that accepted a claim on a label alone and now has no producer;
  - ns-audit's `paperclip-` prefix exemption, whose set was a function of rows in
    paperclip's own database.
- **Edge**: nothing to declare. Every Access application and WAF bypass rule derives from
  the row and the HTTPRoute, both gone, so one `terraform -chdir=terraform/cloudflare apply`
  removes them and nothing else. The gate refuses a plan containing a delete, so the plan
  is inspected and applied by hand; any other drift in it is a stop-and-look.
- **The `gitea-ssh` Service VIP is released, not reassigned.** (The address itself is written
  down only in the pool file, per ADR-0010 — it is the one place a VIP literal belongs.) The pool's
  ownership table drops its data row and its comment row marks the address free with the
  reason — declaring an owner for a Service that no longer exists is the misleading option.
  ADR-0005's prose named the literal in three places; it now reads "that Service's own VIP"
  and records the retirement, while the address-and-name history lives on in the pool file.
- **Data, deliberately not kept**: no archive, no tarball, no grace copy — the operator kept
  a copy by hand before this ran, which is what makes the ADR-0023 stance affordable here.
  `Retain` means the PV survives the PVC and the dataset survives the PV, so the PVs are
  deleted by hand and the backing stores are **reported, not touched**:

  | app | PV | backing |
  |---|---|---|
  | gitea | `pvc-76d970bf-23a5-4eea-a2a4-1710b5cba53c` | `/mnt/nova/k8s/pvc-76d970bf-23a5-4eea-a2a4-1710b5cba53c` (NFS, 20Gi claimed) |
  | karakeep | `pvc-a38ea1f4-72bd-4916-9cdb-e8f325b507f8` | `/mnt/nova/k8s/pvc-a38ea1f4-72bd-4916-9cdb-e8f325b507f8` (NFS, 10Gi) |
  | paperclip | `pvc-fdb8bbd2-c50f-4109-9256-f1b3caf08f78` | iSCSI zvol `csi-nova-pvc-fdb8bbd2-c50f-4109-9256-f1b3caf08f78` (10Gi) |
  | omniroute | `pvc-c7c37674-a352-409a-aa59-a1a27e00bef7` | `/mnt/nova/k8s/pvc-c7c37674-a352-409a-aa59-a1a27e00bef7` (NFS, 5Gi) |
  | meilisearch | `pvc-5bf90cc8-b3fa-4cfd-8152-81af7b107a68` | `/mnt/nova/k8s/pvc-5bf90cc8-b3fa-4cfd-8152-81af7b107a68` (NFS, 5Gi) |
  | peerbanhelper | `pvc-e1aa5bd1-18de-46d6-927b-18df964ee2cf` | `/mnt/nova/k8s/pvc-e1aa5bd1-18de-46d6-927b-18df964ee2cf` (NFS, 1Gi) |

  remote-agent's scratch PVC (`pvc-ec013d7e-c5ff-4e4b-98ab-d3115717e6ae`, 8Gi) is on the
  `Delete` class, so its zvol goes with the namespace and needs no entry.
- **The tenant namespace is deleted by hand**: `paperclip-609dc932-2bdf-4871-859d-59a14a8fa296`
  is the one namespace of that shape left in this cluster — created by paperclip's provider,
  declared nowhere, invisible to ns-audit once its prefix exemption is gone. The order is
  paperclip first, then the tenant namespace, then the agent-sandbox CRD (deleting the CRD
  is what collects any Sandbox CR still in it).
- **Fixtures move with the capture.** `scripts/tests/fixtures/ns.json`, `pvc.json`,
  `pv.json` and `volumeattachment.json` lose these namespaces and objects in the same
  commits as the declarations (ADR-0031's coupling). `gitea/gitea` was pvc.json's only
  helm-inventory exemplar, so it is *replaced* — by a fresh verbatim capture of
  `homarr/homarr` and its PV + VolumeAttachment — rather than dropped: the fixtures'
  internal consistency (every claim's `volumeName` and every attachment's PV exist in
  `pv.json`) is a property the audit tests rest on.
- **omniroute leaves before its replacement exists, and that gap is accepted.** Its real
  consumers were never in git: `pi-provider-omniroute` + `pi-omniroute-sync` in chezmoi's
  `dot_pi/private_agent/private_settings.json`, and the `/v1` endpoint Claude Code, Codex
  and Cursor call with a bearer key. Both in-cluster consumers (paperclip's adapter URLs,
  remote-agent's `OMNIROUTE_BASE_URL`) are retired in the same batch, so nothing in the
  cluster names it any more. The dotfiles entries stay exactly as they are until bifrost
  replaces the gateway — a dead provider in a model list is cheaper than a half-migrated one.

## Measured, after the live run (2026-11-18)

Same commands as the problem statement, taken once the eight namespaces, the tenant
namespace, the agent-sandbox CRD, the six `Retain` PVs and the Cloudflare objects were
gone:

| node | memory used | memory requests | limits |
|---|---|---|---|
| home-cp-0 | 69% → **56%** | 77% → **61%** | 277% → **201%** |
| home-cp-1 | 62% → **51%** | 63% → **53%** | 220% → **172%** |
| home-cp-2 | 68% → **68%** | 66% → **66%** | 171% → **172%** |

Cluster-wide requests went 25.4Gi → **20.45Gi** across 116 pods (−4.95Gi, matching the
5.0Gi table above). Actual usage dropped 22.6Gi → 19.9Gi, and cp-2 is the node that did
not move: everything it held was still in use.

The three audits are clean on the same day — `ns-audit` 48 namespaces (42 declared, 2
allow-listed), `pv-audit` 44 PVs with 0 orphans, `pvc-audit` 43 claims with 0
unexplained. The Cloudflare root needed one plan that removed exactly the four Access
applications these rows owned (netspeed, omniroute, paperclip, peerbanhelper — the
`sso`/`gated` classes) and updated one WAF skip expression (the `native`/`machine`
names, which never had an application of their own); the gate refused to apply it, so
it was inspected and applied by hand, and the following plan is empty.

## Alternatives rejected

- **Retire only the heavy ones (paperclip + karakeep + gitea)** — rejected: the remaining
  five are 1.5Gi of requests between them and each carries a full residue set (a Database,
  a PVC, an edge name, a StorageClass, an audit exemption). Half the runbook, half the
  benefit, and every one of them still asks the next audit what it is for.
- **Keep omniroute until bifrost is deployed** — rejected by the operator: it is the
  smallest actual consumer of the batch (833Mi) and the replacement is not yet specified,
  so waiting pins the whole batch on an undesigned app. The gap is named here instead.
- **A grace copy of `/data` for gitea's 540MB of repositories** — rejected: the operator
  archived what mattered by hand before this ran, and the PV → dataset chain is documented
  above, so nothing is deleted blind. A time-boxed copy kept "just in case" is how the
  next cleanup task gets created (ADR-0023's reasoning).
- **Keep `truenas-iscsi-delete` as a capability in case a future app wants scratch space**
  — rejected: it is a StorageClass whose whole documented rationale was one app's
  per-ticket volumes, and an unused class with a foreign-policy default is a trap for a
  future PVC. Re-adding it is one file.
- **Declare the released Service VIP as still owned by `gitea-ssh`** — rejected: the pool table is
  the one place VIPs are written down precisely so it cannot lie about who owns what.
- **Scale the apps to zero replicas and keep the rows** — rejected for ADR-0023's reason: a
  0-replica app with a live row, route, image and renovate group is indistinguishable from
  a broken one.

## Consequences

- Node memory requests drop by ~5.0Gi and actual usage by ~3.2Gi, and 59Gi of TrueNAS
  allocations stop being tracked by Kubernetes. The after-measurement is appended below
  once the live run finishes (issue #301).
- This cluster loses a self-hosted git server, a bookmark manager, an AI gateway, a peer
  blocker, an agent Job runner, a speedtest UI, a search backend and an agent-sandbox
  platform, with no immediate replacements. The one replacement named anywhere is bifrost,
  and it is only an intention: it is not tracked as an issue, which is the cost of the
  "leave the dotfiles alone" decision recorded above.
- Every CLI agent on the operator's machines points at a hostname that stops answering
  until bifrost lands (`omniroute.example.com` becomes an unmatched name on the tunnel —
  nothing publishes it and nothing gates it, so it is not a hole).
- ADR-0021 is superseded; ADR-0020 and ADR-0005 lose examples and are amended in place
  rather than rewritten, because the vocabulary they define is unchanged.
- `infrastructure/monitoring/vmrule-node-memory.yaml` has since been retired, together
  with the per-node question it asked, and its terminal-pod filter moved upstream instead
  of dying with it: the restored cluster-level `KubeMemoryOvercommit` reads
  `namespace_memory:kube_pod_container_resource_requests:sum`, whose recording rule is
  `max by (namespace, pod, container, home)` over `phase=~"Pending|Running" == 1`. So the
  class the filter guards (a Job with `ttlSecondsAfterFinished` and real requests
  lingering as phantom headroom) still cannot count, and the cluster still runs
  request-bearing CronJobs — the guard now lives in the upstream rule rather than in a
  local stand-in. With these retirements in place that alert is silent: cluster requests
  20.17 GiB against 22.06 GiB of allocatable left after losing the largest node, where the
  week before this run was 2.0-3.4 GiB over.
- Deleting the agent-sandbox CRD is irreversible for any Sandbox CR left in a tenant
  namespace. The order (app → tenant namespace → CRD) is what makes that a non-event.

## Amendment (2026-12-14) — the paperclip zvol, the one row that outlived the table

The table above lists paperclip's backing store as "reported, not touched". It survived the rest of
the batch by six weeks for a structural reason: it was a **zvol on the flat tree** —
`nova/pvc-fdb8bbd2-c50f-4109-9256-f1b3caf08f78`, 10 GiB `volsize`, 12.16 GiB with `refreservation` —
not an NFS dataset under `nova/k8s`. `dataset-audit` derives the trees it walks from each
StorageClass's `pool` + `datasetPath`, and the flat tree has neither, so no audit ever reported it.

The other five rows of that table are NFS datasets under `nova/k8s`; all five were deleted on
2026-12-14 with #502's batch. This one was found by hand on the same day: no PV, no PVC, no
`VolumeSnapshotContent`, no snapshot, no `pool.snapshottask` named it, and paperclip's tenant
namespace was already gone. **Destroyed 2026-12-14, 12.16 GiB back.**

The blind spot is the part to carry forward: it is now a Known gap in `docs/storage-snapshots.md`,
with `mise run dataset-audit -- --prefix nova` as the manual check that covers it (a prefix names a parent dataset — `nova/pvc` matches nothing).
