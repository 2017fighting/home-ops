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
  first filesystem request instead — the provider is `agent-fs` from boot either way, because
  `AGENT_FS_API_URL` is static env.
- **The container's requests/limits are a starting point, not a measurement** (512Mi request, 2Gi
  limit), sized for that embedding model.
- **One more pod and one more claim** in an app this ADR already recorded as fitting the cluster
  "only just".
