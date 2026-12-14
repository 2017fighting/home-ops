---
# An app off app-template, and a second public machine name: agent-swarm

Status: Accepted (2026-12-08). It amends nothing, and it is the first app in the repo whose
chart is not `app-template` and the fourth name on the public internet (ADR-0051 left three:
`flux-webhook`, `ntfy`, `router-ssh`). The Gate Class table is applied unchanged; what is new
is that one app needs TWO rows to use it twice.

## The problem

[agent-swarm](https://github.com/desplega-ai/agent-swarm) is a self-hosted "AI work" system: a
**lead agent** takes a goal, decomposes it into tasks, and routes them to **worker agents**, each
running a harness (Claude Code, Codex, pi, …) in its own container. It keeps tasks, agents,
schedules, workflows and a vector memory in a database, and it is the first workload in this
repo whose shape two existing conventions cannot describe.

**1. It cannot be an app-template app.** A pool is a StatefulSet of identical workers, and each
pod persists its identity — a UUID minted on first boot — on its OWN volume through
`volumeClaimTemplates`. app-template's `persistence` renders one claim per release, and its
`statefulset` controller does not expose `volumeClaimTemplates`, so a per-pod identity has
nowhere to live. That is not a preference: the resume-after-reschedule behaviour the app is built
on depends on it.

**2. Its webhook cannot be a path on its own name.** The GitHub App POSTs to
`/api/github/webhook`. GitHub is a third party that can neither join the tailnet nor answer an
Ext Auth redirect, so the webhook needs a `machine` name — and `public: true`, because ADR-0051's
public surface is an allowlist and GitHub's servers are not on the tailnet. But one registration
row carries ONE `edge:` and ONE `public:`, and the dashboard is a browser: `native` (its own API
key is the gate) and tailnet-only, exactly magpie's model. A **Machine Hop** is the mechanism for
"one name, two credentials" (ADR-0061) — and it is legal on `gated` alone, never on a
`public: true` row, because a path exemption on a published name is an open path on the internet
wearing a path's clothes.

**3. The chart's database plumbing collides with the Role-Password Mirror.** The chart takes a
Secret holding a full `DATABASE_URL`; composing that from the CNPG password would copy the one
copy into an app-local SOPS file, which is precisely what the mirror forbids. The API also
accepts a separate `DATABASE_PASSWORD` (`src/be/storage-root.ts`), which is the shape the mirror
wants — but the chart has no values path for it.

**4. Storage is not the usual `truenas-nfs-retain` question.** The server image ships no `USER`
(so it runs as root), and these NFS exports squash root (`apps/ntfy`'s header records the
measurement). A root-running API cannot write an NFS claim.

## The decision

**1. The app keeps its own chart, as a NAMED exception to fleet uniformity.** `apps/agent-swarm`
renders `oci://ghcr.io/desplega-ai/charts/agent-swarm` through the SAME `chartRef` mechanism every
app-template app uses, pointing at a new `OCIRepository` in `infrastructure/sources/` (Renovate's
`ref.tag` manager sees it, exactly as it does for app-template). The exception is therefore WHICH
source, not WHICH mechanism — `chart.spec.sourceRef` accepts only HelmRepository/GitRepository/
Bucket, so an OCI chart could not travel that way even if we wanted it to. `scripts/checks/
registration.py` gains `FOREIGN_CHARTS` — one dict entry naming the app and its source — and still
holds everything that CAN be held: no `spec.chart`, an OCIRepository `chartRef`, and the source
name the dict names. Hand-rendering the chart was rejected: the rendered output is the chart's
tested artifact, and committing it would turn every upstream release into a manual three-way diff.

The alternative — relocating the workload to `infrastructure/` where both app checks are silent —
was rejected for the reason the checks exist: a workload's home should not be chosen to dodge a
rule, and the deviation should be visible where the rule is.

**2. Two rows, because one row has one gate.** `agent-swarm` is `edge: native`, tailnet-only, with
the dashboard and the API on ONE hostname split by path (`/api`, `/mcp`, `/health`, `/status`,
`/p`, `/@swarm` to the API; everything else to the dashboard bundle). `agent-swarm-webhook` is
`edge: machine`, `public: true`, and its HTTPRoute matches ONLY `/api/github/webhook`. The route
therefore cannot reach the API's root, and the signature GitHub puts on every POST
(`X-Hub-Signature-256`, checked against `GITHUB_WEBHOOK_SECRET`) is the credential — which is what
`machine` means. The cross-namespace backend is granted by one `ReferenceGrant` beside the Service
it protects, the `apps/authelia` pattern.

One public name for both was rejected: the dashboard would sit on the internet behind nothing but
a bearer key, and ADR-0051 publishes only names whose clients *cannot* join the tailnet.

**3. The password stays the mirror's, and the chart is patched, not copied.**
`agent-swarm-db` holds a passwordless `DATABASE_URL`; a `spec.postRenderers` kustomize patch adds
`DATABASE_PASSWORD` as a `secretKeyRef` to the Reflector-mirrored `agent-swarm-role-password`.
The mirror rule survives, rotation is still "edit one source SOPS file", and the seam is stated in
the HelmRelease rather than hidden in a vendor's values.

**4. Two storage classes for one app, for one measured reason.** The API's 10Gi (at-rest
encryption key + page-session secret) is `truenas-iscsi-snap7d` — a block tier root can write and
ADR-0055 calls "irreplaceable but small". The personal volumes are `truenas-nfs-retain` with
`fsGroup: 1000`, the worker image's own user. Forcing uid 1000 on the API as well was rejected as
a bet on an image nobody has run that way.

## What this accepts

- **Two lint exceptions**, both narrow and named: `FOREIGN_CHARTS` (a chart that is not
  app-template) and `CHART_APPS` in `scripts/routemodel.py` (a route whose backends are not
  `releaseName`-derived — the check still holds name+port+namespace completeness). A third
  assertion moved with them: `test_gateclass`'s published-row set and the `ns-audit` fixture
  now count this deployment's two names and two namespaces.
- **The full 11-pool default roster** at upstream sizing: ~6 GiB of requests, 44 GiB of limits,
  230 GiB of PVCs. Measured against the cluster at deploy time: ~10.9 GiB of request headroom
  across three nodes, so everything schedules — but idle pools reserve 512Mi each and two
  concurrent builds on one node can evict. The roster is one values edit away from smaller.
- **An account-wide GitHub App install.** The token can reach every repository the account
  installs the App on; the per-repo gate is `swarm_repos` registration, not the installation.
  This was chosen deliberately over a single-repo install.
- **`role:` is overridden to `worker` on the ten worker pools, because the chart's default is
  wrong for its own CLI.** `AGENT_ROLE` is not a label: the entrypoint execs it
  (`exec agent-swarm "$AGENT_ROLE"`, `docker-entrypoint.sh:1208`) and the CLI's commands are
  `lead` and `worker` only (`src/cli.tsx:754,763`). The chart ships `role: coder`-style values,
  so every non-lead pool died with `Unknown command: coder`; what makes an agent a coder is
  `templateId`, which the chart keeps. Upstream's own `docker-compose.example.yml` agrees
  (`AGENT_ROLE=worker` + `TEMPLATE_ID=official/<role>`), so this is the chart drifting from its
  reference deployment, and the workaround belongs in values rather than in a patch.
- **The pools run as upstream's root user, with `allowPrivilegeEscalation: false`.** The
  worker entrypoint needs root *with its default capabilities*: it runs `git config --system`
  (writes `/etc/gitconfig`), builds a git template under `/usr/local/share/agent-swarm`, and
  writes `/workspace/.mcp.json` — a directory the image chowns to `worker`, so root needs
  `DAC_OVERRIDE` for it. Both narrower postures were tried on the live cluster and each failed
  at boot, one EACCES at a time: root with `capabilities.drop: [ALL]` could not write
  `/workspace`; uid 1000 could write `/workspace` but not `/usr/local/share`. A real sandbox
  belongs in a RuntimeClass, not in a pod-level capability drop, and that is left undone here
  rather than pretended.
- **A public name with no edge gate.** `/api/github/webhook` is reachable by anyone on the
  internet; the only gate is the signature, which is a shared secret in SOPS. That is the same
  posture `flux-webhook` has carried since before ADR-0051. It is inert until that secret
  exists: `initGitHub` returns early without `GITHUB_WEBHOOK_SECRET`
  (`src/github/app.ts:71`), which is why the wizard runs BEFORE the merge that first
  applies the row.

## Implementation

- `infrastructure/sources/agent-swarm.yaml` — the pinned `OCIRepository`.
- `apps/agent-swarm/` — HelmRelease (chart, post-renderer, storage classes, magpie gateway env),
  HTTPRoute (path split), UI Deployment + Service, ReferenceGrant, the two SOPS Secrets.
- `apps/agent-swarm-webhook/httproute.yaml` — the path-scoped public face.
- `infrastructure/database/cnpg-cluster/` — `pg-agent-swarm`, `role-password-agent-swarm`, and the
  `managed.roles` row that makes the owner role exist.
- `clusters/home/app-registry.yaml` — the two rows; `apps/authelia/configmap.yaml` — the two
  bypass entries the Gate Class Table requires (check 4b compares both halves).
- `scripts/checks/registration.py`, `scripts/routemodel.py` — the two named exceptions.
- `scripts/wizard-agent-swarm.sh` — the human-only steps (GitHub App, magpie caller key).

Recovery note, measured on the first deploy: helm-controller refuses to upgrade a release whose
existing StatefulSets are already failing — it reports `failed early due to stalled resources`
within a second and applies NOTHING, so a fix merged to git can never land while the pools
crashloop. The deadlock breaks without hand-editing specs: scale the pools to 0
(`kubectl -n agent-swarm scale sts --all --replicas=0`), which reads as healthy to helm, then
`flux reconcile helmrelease agent-swarm -n agent-swarm`; the upgrade re-applies the pod template
and restores `replicas: 1`.

Removal follows the app runbook with one addition: the twelve StatefulSets hold
`volumeClaimTemplates` claims (`api-data-*`, `personal-*`), which no row and no
prune marker covers. Delete both rows, `flux delete kustomization` both names, delete
the claims by their LIVE names (`kubectl -n agent-swarm get pvc`,
`kubectl -n agent-swarm-webhook get pvc`), then both namespaces — both carry the
prune-disabled markers, so neither is garbage-collected.

## Amendment (2026-12-09) — agent-fs is on, and it is why an agent's file can be downloaded

The values above shipped with `agentFs.enabled: false`, and the no-agent-fs prompt section
("Documents: Markdown task attachments") is what the agents then followed. Measured on the first
completed task that delivered a document, that guidance produces a row nothing can serve:

- the lead registered `kind=shared-fs` with `path=/workspace/shared/misc/<agent-id>/<name>.md`, and
  `defaultProviderId` stamped `provider_id=agent-fs` on it — `shared-fs` defaults to that
  (`src/be/db/tasks/attachment-write.ts`) whether or not an agent-fs exists;
- `/workspace/shared` in a pool pod is a **per-pod emptyDir** (`sharedVolume.existingClaim` was
  never set; the mount is the node's disk), so the bytes exist inside one pod on one node, and the
  API pod mounts only `api-data`;
- `GET /api/fs/tasks/{task}/files/{attachment}/raw` streams from the ACTIVE provider and
  `backingProviderId` answers null for every pointer row, so the route replies
  `404 "Attachment is not available for download via the active file provider"` — while the
  dashboard still renders that same row as a downloadable, previewable file.

Every agent deliverable in this cluster was therefore a dead link, reachable only by `kubectl exec`.
That is a defect of this deployment's values, not of the task that hit it.

**Decision: `agentFs.enabled: true` with `storageProvider: local`.** agent-fs keeps its SQLite
database and blobs on its own claim under `/data/storage`, and the chart renders no S3 secret at
all in that mode — so the earlier "opt-in shared FS wants an S3 bucket this cluster has none of"
note is stale for chart 2.18.0. Attachments become `kind: agent-fs` objects: streamed back through
the API, previewable in Comb, searchable, and verified by `store-progress` against the agent's own
credentials before task state changes.

**Its claim is `truenas-iscsi-snap30d`** — ADR-0055's "irreplaceable-but-small" 30-day tier, because
that volume is the ONLY copy of every deliverable plus agent-fs's own org/drive/version rows; block
rather than NFS for the reason already in the STORAGE header, and measured again for this image:
`config.User` is empty, so agent-fs runs as root and these NFS exports squash root. 10Gi at the
chart default — documents, not build artifacts.

**Three prefixes join the route: `/agentfs`, `/share`, `/site`.** They are agent-fs's, served by the
API's streaming proxy (`AGENT_FS_PROXY`, on by default once `AGENT_FS_API_URL` is set; `publicUrl`
stays blank so Comb and the file links derive `<PUBLIC_MCP_BASE_URL>/agentfs`). Without them the
SPA's `/` catch-all answers the dashboard's Files view with its own NotFound page while the API
behind it is healthy. This widens the PATH surface of an existing `edge: native` name, not its
audience.

What this accepts:

- **The claim is the record.** `snap30d` is a floor under it, not a backup: nothing else holds those
  blobs, so a lost claim loses the deliverables it held.
- **First boot downloads the local embedding model** into the same claim (the chart's default
  `EMBEDDING_PROVIDER=local`). The chart gives agent-fs no probes, so the API's boot seeder can log
  a skipped provisioning and the on-demand path (`resolveAgentFsSharedContext`) provisions it on the
  first filesystem request instead. This bullet used to end "the provider is `agent-fs` from boot
  either way, because `AGENT_FS_API_URL` is static env" — **that was false**, measured on the first
  deploy after #619 and corrected by the 2026-12-10 amendment below.
- **The container's requests/limits are a starting point, not a measurement** (512Mi request, 2Gi
  limit), sized for that embedding model.
- **One more pod and one more claim** in an app this ADR already recorded as fitting the cluster
  "only just".

## Amendment (2026-12-10) — `OnRootMismatch` is a match test, and the pool claims never matched

Issue #623 reported a pool held in `Init` for ~7 minutes after a node move, with
`VolumePermissionChangeInProgress … processed 1514 files` on its `truenas-nfs-retain`
claim. It was filed against the sentence "`OnRootMismatch` refuses to chown an NFS tree on
every start", and that sentence is wrong twice over: the policy **skips** the recursive
chown when the claim's root directory already carries `fsGroup`, and **runs** the whole
walk when it does not. It also was never in this ADR — it lived only in the HelmRelease's
STORAGE header — which is why the fix touches both, and why this amendment is the record
the issue asked for.

**Measured** (`kubectl exec` into the pools, 2026-12-10): the claim roots were `1001:1001`
while `fsGroup` was `1000`, and the trees under them held 17,076 entries on `lead-0`
(747M, 663M of it the ADR-0070 tool caches), 4,062 on `coder-0` and 1,316 on
`researcher-0`. `worker` is **uid/gid 1001** in the pools' image, and the entrypoint
chowns the claim root to `worker:worker` on every start (`docker-entrypoint.sh:384`) — so
the root was put back out of match on every boot, and every re-attach owed a full-tree
chown however the pod was scheduled. This was never a node-move accident. The `1000` was
not the worker's id at all: it is the image's `ubuntu` group.

**Decision: `fsGroup: 1001`**, one number, release-level so the API, agent-fs and all
eleven pools agree. The walk is removed rather than documented: the root the kubelet
compares against is now the one the workload writes back. The old value granted nothing —
the pools run as root with `DAC_OVERRIDE`, and membership of `1000(ubuntu)` is a distro
artifact, not an authorisation.

What this accepts:

- **The number is a contract with the entrypoint**, and the entrypoint lives in the worker
  image's uid. ADR-0070's layer is rebuilt on every upstream release, so a rebuild that
  moves `worker`'s uid re-arms the walk silently; nothing in `validate.sh` can see across
  that seam, which is why the HelmRelease comment states it where the number is.
- **The existing bytes stay as they are.** The trees hold a mix of `0:1000`, `0:1001` and
  `1001:1001`; the policy judges only the root, and root writes with `DAC_OVERRIDE`, so no
  migration is owed.
- **A one-time chown on the next attach** for the API's and agent-fs's block claims, whose
  roots still carry the old group. Both are small, and neither is the NFS tree this is
  about.
- **`/workspace/personal`'s size is untouched.** 20Gi was never a measurement and 663M of
  that tree is a tool cache — #642's subject. With the walk gone, tree size is a
  disk-budget question rather than a startup-latency one. #642 closed there and #716 carried
  the remainder: on `coder-0`, 2026-12-14, the tree is 3.6G of which **3.2G is `.bun-cache`**,
  and that cache has to stay on the claim — bun hardlinks `node_modules` out of it, so
  splitting them across filesystems turns every link into a copy (ADR-0075's 2026-12-14
  amendment). No manifest changed.

The tier the API's claim sits on — `truenas-iscsi-snap7d`, ADR-0055's
"regenerable-but-slow", holding the at-rest encryption key — is **not** decided here. The
header now says what it actually is and #641 carries the migration question.

## Amendment (2026-12-10) — the provider is chosen once, so the boot race is permanent

The 2026-12-09 amendment asserted that the provider is `agent-fs` from boot because
`AGENT_FS_API_URL` is static env. It is not: `selectProvider()` requires the URL *and* a
key, memoizes the result for the life of the process, and the key only exists once
provisioning has succeeded. Measured on the first deploy after #619: the API's boot seeder
ran at t+5s while agent-fs was still pulling (210MB, 40.8s to listen), logged
`[seed:agent-fs-provision] FAILED shared-org-drive: ECONNREFUSED`, left
`AGENT_FS_PROVISION_HASH=retry-pending`, and `GET /api/fs/capabilities` then answered
`{"providerId":"local-fs"}` for the rest of the pod's life. A
`kubectl rollout restart sts agent-swarm-api` fixed it; nothing else would have.

**Why nothing repairs it.** `runAllSeeders()` is called once, before the HTTP server binds
(`src/http/index.ts:833`). The only other route to a key is `resolveAgentFsSharedContext()`
→ `ensureAgentFsSharedProvisioning()` (`src/be/seed/agent-fs-provision.ts:167,248`, which
sets `process.env.API_AGENT_FS_API_KEY` and then calls `resetFileStorageProvider()`), and
it is reached from exactly two routes: `GET /api/fs/me` and `POST /api/fs/agent-credentials`
(`src/http/fs.ts:534,285`). Every other fs route — capabilities, task-file upload,
download — takes the memoized provider and cannot repair what it observes.
`POST /api/config/reload` clears the memoization but only re-reads `swarm_config`, so with
no key row yet it re-selects `local-fs`.

**Why it is worse than a degradation.** An upload in the window is recorded with
`provider_id=local-fs`; `sendDownload` compares `backingProviderId(row)` against the active
provider and answers `404 "Attachment is not available for download via the active file
provider"` for that row forever, while the bytes stay on the API's claim.

**Decision: a `lifecycle.postStart` probe on the API container**, added by the existing
`agent-swarm-api` postRenderer patch. *(Deleted 2026-12-14 — upstream's fail-closed landed in
v2.19.0; see the amendment at the end of this section.)* It waits for the API's `/health`, exits immediately
when `/api/fs/capabilities` already reports `agent-fs` (the ordinary case, which therefore
pays nothing), and otherwise waits for agent-fs `/health` — which only answers once the
embedding weights are loaded — then calls `POST /api/config/reload` with the operator key
the API already holds. Every path exits 0, and the hook runs beside the entrypoint, so the
control plane keeps its own boot schedule; `wait-for-api` is deliberately not reused, since
that pattern gates the caller on the API rather than on a filesystem.

What this accepts:

- **The window is shortened, not closed** *(superseded 2026-12-14: upstream made it harmless
  and then removed it — see the amendment below)*. An upload that lands before agent-fs
  answers is still a `local-fs` row. Closing it needs a change upstream — the issue
  desplega-ai/agent-swarm#4087 carries three candidates, of which only "refuse writes while
  the intended provider is unavailable" makes the window harmless; the other two shorten it.
- **One more thing to keep true** *(gone with the hook, 2026-12-14)*. The hook hardcodes
  agent-fs's Service (`agent-swarm-agent-fs:7433`), its `/health` and the API's operator key.
  The chart owns all three, and no check in this repo models a `lifecycle` block — a chart
  bump that renames the Service makes the hook a 10-minute no-op that logs and exits, not a
  failure.
- **A reload re-inits Slack, GitHub, Linear and AgentMail** *(gone with the hook, 2026-12-14)*
  on the one boot where the
  provider had to be repaired. It is the same work boot already did, and it happens at most
  once per container start.

## Amendment (2026-12-14) — upstream closed the window, so the `postStart` probe is gone

`desplega-ai/agent-swarm#4087` is **closed** by #4107 (merged 2026-12-10, `b77120a`), first
shipped in **v2.19.0** — `v2.18.1` does not contain it. The condition the 2026-12-10
amendment set ("closing it needs a change upstream") is therefore met, and the probe that
amendment decided on has been deleted from `apps/agent-swarm/helmrelease.yaml`.

Which half does what:

- **Fail closed — the closing half.** While `AGENT_FS_API_URL` is set and the selected
  provider is still `local-fs`, task-file upload answers
  `503 agent-fs is configured but not provisioned yet` and writes **no row**. There is no
  `local-fs` row left to become a permanent 404 after the flip.
- **Ensure-on-route — the shortening half.** fs routes retry shared provisioning in that
  state (single-flight, one attempt per 5s, a request waits at most 3s), so
  `GET /api/fs/capabilities` repairs the provider itself. `POST /api/config/reload` is no
  longer the only repair path — which is why the hook had nothing left to do.
- **Four-var selection.** `selectProvider()` now delegates the required-env check to
  `AgentFsProvider`'s constructor (URL, key, org, drive) and falls back to `local-fs` on
  `FilesError`, so a half-hydrated env degrades instead of throwing on every fs route. That
  is a silent fallback, not a refusal — the fail-closed 503 above is what keeps the window
  harmless.

Measured on this cluster with the API image the chart has run since the 2.19.2 bump
(`ghcr.io/desplega-ai/agent-swarm:2.19.2`): `/openapi.json` documents the 503, the compiled
binary carries the same string, and `GET /api/fs/capabilities` answers `agent-fs`.

What is still open upstream:

- **Inbound chat attachments bypass the guard** (upstream #4114, its F1):
  `src/slack/inbound-files.ts` and `src/integrations/chat-sdk/attachments.ts` call
  `getFileStorageProvider()` directly, so an attachment arriving over Slack/chat-sdk during
  the boot window can still be stamped `local-fs`. #4114 was closed by #4124, whose subject
  was F2 (concurrent provisioning creating duplicate orgs); F1 is unaddressed on `main`. It
  does not reach this deployment: `apps/agent-swarm/` configures neither Slack nor AgentMail,
  and the live API carries no `SLACK_*`/`AGENT_MAIL_*` env. Turn either on and this paragraph
  is the one to re-read.

## Amendment (2026-12-14) — the claim holds nothing irreplaceable, so `snap7d` stands and #641 needs no migration

#641 was filed on a premise nobody had measured: that the API's 10Gi carries the cluster's only
at-rest encryption key, which would put `truenas-iscsi-snap7d` — ADR-0055's *regenerable-but-slow* —
out of step with the tier table. Measured 2026-12-14 before deciding anything, the premise is false
in every part.

- **The key is an env var, and it is SOPS's.** `src/be/crypto/key-bootstrap.ts` resolves
  `SECRETS_ENCRYPTION_KEY` first and reaches `<data dir>/.encryption-key` only when that is absent.
  The live value is the one in `apps/agent-swarm/agent-swarm-secret.sops.yaml`: 44 characters, 32
  bytes after decode, sha256 prefix `27186c98ec70` on both sides. The file does not exist.
- **The page-session secret does not exist yet.** `src/utils/page-session.ts` has the same
  precedence, with `.page-session-secret` third and auto-generation fourth, written on the first page
  launch. `pages` has **0** rows, so nothing was ever signed and nothing written.
- **The claim is empty, not merely free of those two files.** Inside the pod `/app/data` holds only
  `lost+found` (`df` 2.1 MiB of 9.8 GiB). The appliance reports `usedbydataset` 2,264,224 B and
  `usedbysnapshots` 988,144 B, and the six `@auto-…` snapshots of task 44 (daily 03:40, 7 days, on
  `nova/home-ops/iscsi/snap7d/pvc-713a3580…`) each use 0–204 KiB, the two newest 0 B.
  `task_attachments` holds no `local-fs` row at all (agent-fs 10, github 19, url 2), so
  `/app/data/fs` was never a provider root in anger — and since v2.19.0 it cannot become one (the
  amendment above).
- **There was no NFS volume to copy it from.** The claim's only PV, `pvc-713a3580…`, was created
  2026-12-08T08:29:09Z — at launch — on `truenas-iscsi-snap7d`; no released PV names the claim; all
  37 historical versions of the HelmRelease state `snap7d` for `api.storage` (ADR-0075's NFS→iSCSI
  window changed `poolDefaults.storage`, the eleven personal volumes, and nothing else); and a scan
  of the roots of all 58 `nova/k8s` + `nova/home-ops/nfs` datasets found no `.encryption-key`, no
  `.page-session-secret` and no `agent-swarm-db.sqlite`.

**Decision: the class stays `truenas-iscsi-snap7d`, and #641 closes with no migration.** The volume
is what its class says it is. Nothing on it is irreplaceable: the at-rest key lives in SOPS and
reaches the process as an env var, and the page-session secret regenerates on demand at the cost of
the sessions it signed (none). The two sentences in this ADR's decision §4 — "at-rest encryption key
+ page-session secret", and the claim that ADR-0055 calls that volume "irreplaceable but small",
which ADR-0055 assigns to `snap30d` — were the error; the class was right. A migration would also
have been a claim recreate rather than an edit, because `storageClass` is immutable on a claim the
chart names (`docs/storage-snapshots.md` › "A claim the chart names itself") — downtime for nothing.

Stated so it is not re-litigated from memory: **`snap30d` becomes the answer only if** a `local-fs`
attachment row appears (an inbound chat attachment, the residual above) or page sessions must
survive a claim recreate. The first is what the 7-day window actually covers; the second is
`PAGE_SESSION_SECRET` from the auth Secret — a values change, not a tier change, and one worth
making when pages get used rather than now, when `pages` is empty.

The claim's cost is reservation, not data: 12.16 GiB withheld for a 10 GiB volsize, because an
iSCSI zvol is fully reserved (`refreservation`), and that is the price of a `/app/data` that
survives a reschedule.
