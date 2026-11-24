# Paperclip runs `authenticated`, not `local_trusted`: the loopback wall

Status: Superseded by ADR-0036 (2026-11-18) — Paperclip is retired, so the mode decision has no subject.
Kept as history: it is the record of what `local_trusted` costs behind an ingress, and its
`ghcr.io/paperclipai/paperclip` references are read-off-source evidence, not declarations.

Paperclip (agent-team orchestration, `ghcr.io/paperclipai/paperclip`) ships two runtime modes.
`local_trusted` is the friction-free one — no login at all — and it is the mode the docs recommend for
a single-operator machine. It is unusable behind this cluster's ingress, and the reason is worth
writing down because the name suggests the opposite: **`local_trusted` only listens on loopback**.
`server/src/index.ts:756-761` throws `local_trusted mode requires loopback host binding` for any other
`HOST`, `index.ts:1049` uses that same `config.host` as the bind address, and
`packages/shared/src/network-bind.ts:41-46` rejects `bind != loopback` for the mode as well. Traefik
runs in another pod, so it can only reach a pod's own IP — never `127.0.0.1` inside that pod.

The obvious workaround — a second container in the same pod proxying `0.0.0.0:8080` to
`127.0.0.1:3100` — works, and was rejected. Making it work means every request arrives from loopback,
and in `local_trusted` a loopback peer IS the machine operator: `services/setup-token-session.ts:557-579`
grants a setup-token session to a loopback peer, `routes/agents.ts:6514` reserves some actions for
"a loopback peer in the local_trusted deployment mode". The app would then have no authentication of
its own and no way to distinguish the operator from the agent processes it spawns — with Authelia's
forward-auth as the only credential boundary in the entire stack. So: `PAPERCLIP_DEPLOYMENT_MODE=authenticated`,
`PAPERCLIP_DEPLOYMENT_EXPOSURE=private`, `HOST=0.0.0.0`, better-auth's own login, no sidecar, one more
login form.

## Consequences

- **Gate Class `sso`** (ADR-0020's vocabulary): Cloudflare's Edge Gate outside, the app's own login
  behind, and `paperclip.example.com` added to the Authelia offset list in `apps/authelia/configmap.yaml`.
  Not `gated` — a forward-auth prompt in front of the SPA's XHR and the agent bridge is the same
  mistake omniroute's `/v1` already taught this repo. Terraform derives the Access application from
  the row, so the class only lands after `mise run tf-cloudflare-apply`.
- **Database**: CNPG `pg-cluster` via the Role-Password Mirror, like every other stateful app — the
  Database CR, `role-password-paperclip.sops.yaml` and the `managed.roles` row all move together
  (lint check 3). `PAPERCLIP_MIGRATION_AUTO_APPLY=true` is mandatory in the same breath: without it
  the server refuses to boot against pending migrations (`index.ts:375`) and a fresh database
  crash-loops.
- **`PAPERCLIP_SECRETS_MASTER_KEY` is in SOPS, not generated onto the PVC.** Agent and project env
  values are encrypted with it, and upstream's own `doc/DATABASE.md` says a restore needs the database
  AND the key file. Since the database's recovery points are CNPG's (ADR-0013), the key being the only
  thing outside them would make every restore undecryptable.
- **Models go through OmniRoute**, in-cluster over ClusterIP: `ANTHROPIC_BASE_URL` at its ROOT
  (Claude Code appends `/v1/messages`) and `OPENAI_BASE_URL` at `/v1`, both keyed by a dedicated
  `OMNIROUTE_API_KEY` in the app secret — the same shape `apps/remote-agent` already uses. No provider
  keys land in this repo, and per-app spend stays visible in OmniRoute.
- **`PAPERCLIP_DB_BACKUP_ENABLED=false`**: Paperclip's own pg_dump timer would write hourly dumps into
  `/paperclip` on an NFS PVC, duplicating — and being less restorable than — the CNPG recovery points.

## Sandbox: the CRD version is a hard coupling, and the isolation is not free

Paperclip's Kubernetes sandbox provider (`@paperclipai/plugin-kubernetes`, `sandbox-cr` backend)
creates one `Sandbox` CR **`agents.x-k8s.io/v1alpha1`** per agent run
(`src/sandbox-cr-builder.ts:43`) — so this cluster runs `kubernetes-sigs/agent-sandbox`, vendored at
**v0.5.6**, not the latest release. agent-sandbox v1.0.0 **removed** the `v1alpha1` CRD version
(v1.0.9 serves `v1beta1` only), which means a "routine" bump of that vendored copy silently breaks
every agent run with "no matches for kind Sandbox in version v1alpha1". v0.5.6 is the last release
serving both, and is therefore a deliberate pin, not staleness. **Upgrade gate: paperclip must ship a
v1beta1 plugin before this copy moves to v1.0.x.** Renovate cannot see the tag inside a vendored
manifest, which is exactly the silence ADR-0017 recorded for truenas-csi.

Three further accepted costs, recorded so nobody "fixes" them:

1. **The plugin package is the one thing that cannot be declared in git.** The standard image bundles
   no sandbox provider — only the `cloud` Dockerfile target copies `packages/plugins/
   sandbox-providers/` in — while a self-hosted instance *does* try to auto-install the `kubernetes`
   provider at boot (`SELF_HOSTED_AUTO_INSTALL_KEYS`, `server/src/services/bundled-plugins.ts:127`).
   That attempt is fail-safe: with no bundle on disk it logs and boots on, so the install itself is a
   one-time `paperclipai plugin install @paperclipai/plugin-kubernetes` (or point
   `PAPERCLIP_KUBERNETES_PLUGIN_PATH` at a mounted copy), and what it writes lands in `/paperclip` +
   the database. Same shape as omniroute's OIDC step.

   What is NOT a manual step any more — the reason this paragraph changed after the first draft — is
   the sandbox *configuration*: `PAPERCLIP_EXECUTION_MODE=kubernetes` plus `PAPERCLIP_K8S_*` are
   declared in `apps/paperclip/configmap.yaml`, and on every boot the server persists
   `executionMode=kubernetes` and idempotently ensures a configured environment per company
   (`services/execution-policy-bootstrap.ts:71-131`). Two consequences are deliberate: local
   subprocess runs are **denied** (an agent can never quietly fall back to running inside the app
   pod), and therefore the instance **fails closed** — until the plugin is installed, every run
   fails instead of silently executing somewhere else.
2. **Two names for the model key.** In-pod adapters accept `ANTHROPIC_AUTH_TOKEN` (Bearer) or
   `ANTHROPIC_API_KEY` (`x-api-key`), but the sandbox plugin forwards only
   `ANTHROPIC_API_KEY`/`OPENAI_API_KEY`/`GOOGLE_API_KEY`/`GEMINI_API_KEY`/`OPENROUTER_API_KEY` from
   the server env into each run's Secret (`services/plugin-loader.ts:99-105`). The OmniRoute key is
   therefore stored under both names; a sandbox run with only the auth-token name starts with no
   model credential. Both names are verified against this cluster's OmniRoute (2026-11-03):
   `POST /v1/messages` answers 200 with `Authorization: Bearer` **and** with `x-api-key`, so the two
   execution paths authenticate as they are — the doubt came from probing `/v1/models`, the
   OpenAI-style catalog, which is Bearer-only. `TRUST_PROXY=1` (one hop: Traefik) is set for the same
   class of reason — without it every request looks like the ingress pod, and the per-IP limiter and
   audit trail collapse.
3. **Cluster-scoped RBAC on a pod that also holds a GitHub token** (`apps/paperclip/rbac.yaml`). The
   plugin creates a namespace per company and a Sandbox CR per run, so the server needs cluster-wide
   create/get/delete on namespaces and secrets. The grant is enumerated (no `*` verbs, no `*`
   resources) but the honest blast radius is "secrets in any namespace" — Kubernetes RBAC cannot say
   "only the namespaces you created".
4. **`paperclip-*` namespaces are undeclared by construction** — they are derived from company slugs
   in paperclip's database. The namespace audit therefore carried a documented PREFIX exemption
   (ADR-0016's rule preserved: an exception with a reason, everything outside the prefix still
   reported — the app and the exemption both went with ADR-0036), and the tenant pods' egress is
   deliberately unrestricted
   (`egressMode: cilium` with `egressAllowCidrs: ["0.0.0.0/0"]`), because agent work needs GitHub, npm
   and the model gateway and this is a trusted homelab.

## Addendum (2026-11-03, after the first login): the credential path is a gateway CONNECTION

The onboarding wizard's "Connect a model" step offers only *Claude API key*, *OpenAI API key* and
*subscription*, and it validates the key by POSTing it to a **hardcoded** provider endpoint —
`https://api.anthropic.com/v1/models?limit=1` — with the comment that "credentials are never sent to a
caller-supplied URL or through a redirect" (`server/src/services/ai-api-key-test.ts:8-13`). An
OmniRoute key is therefore rejected there *by design*: "The provider rejected this API key" is real
Anthropic answering. No adapter-registry or env change can fix that screen.

The supported route is the **AI connection** outside the wizard: Company Settings → Connections → Add
connection → provider **"Custom gateway"** (`ui/src/components/ai-connections/AiProviderSetup.tsx:54`),
which carries exactly what OmniRoute needs — `baseUrl`, `protocol` (`messages` for Claude Code,
`chat` for OpenAI-format harnesses), `auth: bearer`, and a free-form **model id list**
(`ai-provider-routing.ts`, kind `gateway`). That list is what removes the "only Claude and OpenAI"
appearance: the providers are a fixed six in code, but the gateway's models are whatever the operator
writes.

Consequence for this repo's env block: `defaultEnv` supplies the sandbox's **base URL**, not its
credential — the run runtime clears every AI auth env key and injects the connected credential
(`services/ai-connection-runtime.ts:346-368`). So the configmap cannot make runs authenticate on its
own, and the connection is not optional bookkeeping. Note also that `kind: gateway` rejects a plain
`http://` URL unless it is loopback, so the connection points at `https://omniroute.example.com` (the
LAN path — Edge VIP → Traefik) rather than at `omniroute.omniroute.svc`.

## Addendum 2 (2026-11-03): the harness TEST gates runs, and pi cannot pass it in a sandbox

Lifecycle verification probes the harness before an agent may run, so whatever the probe cannot
reach, the agent cannot reach either. Two measured facts decide the harness choice:

- **Claude Code verifies in a sandbox.** In a hand-built `Sandbox` pod with the plugin's exact
  securityContext, `claude --version` → 2.1.238, and a prompt reaches OmniRoute through
  `ANTHROPIC_BASE_URL` + the connected credential. The only friction is Claude Code's cosmetic
  "unrecognized model" note for gateway model ids, silenced by
  `CLAUDE_CODE_DISABLE_UNKNOWN_MODEL_WINDOW_ENFORCEMENT=1` in the adapter registry.
- **pi does not.** Its provider registry is a FILE — `models.json` under `PI_CODING_AGENT_DIR` —
  not an env var. `PAPERCLIP_PI_PROVIDERS` is a Paperclip-side contract that `execute.ts`
  materializes and ships for a *run*; the harness **test** never materializes it for a remote
  target. Measured inside a sandbox with `PAPERCLIP_PI_PROVIDERS` set: `pi --list-models` listed
  only the builtin `anthropic` provider, `pi --provider omniroute` answered "Unknown provider", and
  the builtin provider ignores `ANTHROPIC_BASE_URL` and 401s against api.anthropic.com. Because
  verification gates every run, a `pi_local` agent stays in `verifying` forever.

Consequences: `PAPERCLIP_K8S_ADAPTER_TYPE` is `claude_local` (the sandbox default, i.e. the probe
image), and sandbox agents use Claude Code. `pi_local` stays declared in the registry because the
package and its host CLI are useful outside a sandbox, but a Pi agent pointed at a sandbox
environment cannot verify until upstream materializes the provider file in the test path. Do not
"fix" this by loosening verification — the probe is the only thing that proves a run can reach a
model.

Also measured while debugging, both worth knowing: an exec WebSocket authorizes as **`get`** (then
upgrades) on `pods/exec`, so `create` alone yields a 403 that `kubectl auth can-i create pods
--subresource=exec` happily calls allowed; and the runtime test builds its pod from the
environment's DEFAULT adapter, not from the agent's, so that default must be the harness under test.

## Addendum 3 (2026-11-12): the sandbox path could never verify — two plugin defects, and the model nobody set

First real attempt to run an agent on this instance. Every agent sat in `verifying` with
`harness_test_failed`, the retry counter reached five figures, and the diagnosis required reading
the plugin's own error out of a JSON-RPC frame (the adapter deliberately logs only
`spawn_error`/`JsonRpcCallError` and redacts the message). Measured by wrapping the plugin worker's
`dist/worker.js` on the PVC for one cycle, then restored.

1. **Native file sync had no root.** `resolveSyncRemoteDir()` needs `lease.metadata.remoteCwd` and
   throws `Kubernetes file sync requires a workspace remote dir on the lease metadata.` The plugin's
   own `realizeWorkspace` returns `{cwd, metadata:{remoteCwd}}`, but the server files that under
   `workspaceRealization.remote.path` and never flattens it onto the lease — while the same lease
   reports `nativeFileSyncUnsupported: false`, so native sync is selected and can never run. The
   harness TEST is the worst case: it uploads the managed Claude config **before** any realization,
   so it fails unconditionally (`claude_managed_config_dir_failed`). Upstream: issue #13864, fixes
   #13733 (runs) and #14769 (probes), both still open as of this date and absent from image
   `2026.1106.0` and plugin `2026.1023.0`.
2. **The unrestricted egress policy was not unrestricted.** `egressAllowCidrs: ["0.0.0.0/0"]` renders
   as `toCIDRSet`, which Cilium matches against WORLD traffic only. Measured from a real sandbox pod:
   github.com and `192.168.9.163` (zot) answer, while both the model gateway's ClusterIP
   (`10.105.207.40:20128`) and the edge VIP in front of it (`192.168.9.64`) time out — every
   destination that ends at a cluster endpoint is dropped, so the probe can never reach a model and
   fails as `harness_probe_timed_out`. Narrower CIDRs do not help (`10.244.0.0/16` +
   `10.105.0.0/16` measured: still denied); only `toEntities: ["cluster"]` works.

Both are fixed locally by `scripts/patch-k8s-plugin-sync-root.sh` (`mise run patch-k8s-plugin`),
which installs a wrapper as the plugin's `dist/worker.js` — the write side of #14769 plus an extra,
additive `CiliumNetworkPolicy` (`paperclip-egress-cluster`) created only when the operator's
declared intent really is `0.0.0.0/0`, so a restricted policy is never widened. `--check`
compares the installed wrapper against the copy in git by hash; `--revert` restores the upstream
file. **Removal trigger: when the image ships #13733 and the plugin honours cluster destinations,
delete the script, its shim, its mise task, reinstall the plugin, and drop the extra policy from each
`paperclip-*` namespace.**

Third finding, and the one that needed no patch: with both defects fixed the probe still timed out,
because the agent's `adapter_config.model` was the literal `default`. The probe passes it as
`--model default`; the gateway answers **401** and Claude Code retries with exponential backoff
(10 attempts), which burns the entire 90 s probe budget. The same command with `--model`
OmniRoute's real id (`auto/best-coding`) returns immediately. So the AI connection of Addendum 1 is
not optional bookkeeping — without it the model is never resolved to a gateway id, and verification
fails for a reason no amount of network debugging will explain.

Footgun worth knowing before blaming the plugin for a stuck probe: a retained `Sandbox` CR keeps its
pod, and the tenant `ResourceQuota` counts it. Five leftover CRs (4 CPU / 8Gi limits each) exhausted
the 20 CPU quota of a namespace and every later probe failed with "Sandbox pod did not become Ready"
— `kubectl -n <tenant> delete sandbox --all` is the reset.

## Rejected

- **`local_trusted` + loopback-proxy sidecar** (above): inverts trust, needs a container that exists
  only to defeat a validation, and makes Authelia the sole gate on an operator console.
- **`authenticated` + forward auth (`gated`)**: two logins per session for no added boundary over the
  Edge Gate + app login already in place.
- **`edge: native`** (app login only, no Edge Gate): nothing would filter the public internet before a
  hostname whose pod holds a GitHub push token.
- **agent-sandbox `v1.0.9` with the plugin's `job` backend**: current CRD, but one-shot Jobs cannot do
  multi-command exec, so paperclip's adapter-install path — the thing that makes an agent run work —
  is documented as unsupported.
- **A derived image with the sandbox plugin baked in**: fully declarative, but this repo would own an
  image build pipeline it has no other use for.
