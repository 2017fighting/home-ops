# The swarm holds a cluster identity: a pool ServiceAccount, not a kubeconfig

Status: Accepted (2026-12-09). It reads [ADR-0062](0062-an-app-off-app-template-and-a-public-webhook.md)
(the app whose pools this is about, and whose chart already separates the API's identity from the
pools'), [ADR-0029](0029-node-level-registry-credentials.md) (the precedent for a credential that lives
beside the thing that needs it rather than in an operator's shell) and ADR-0011 (why an ambient
`AWS_*` pair is the shape to avoid: a credential in the environment changes what every tool
believes it may do). **Amended 2026-12-10** ([ADR-0070](0070-pools-run-a-toolbox-image.md)): the DECISION
stands — the pools hold a cluster identity, and the ServiceAccount, the `view` binding and the
enumerated writes below are unchanged — while the MECHANISM that ships the client moved. `kubectl`
is no longer an initContainer copying `alpine/k8s` into an emptyDir; it is a `COPY --from` in the
image the pools run, so its tag now lives in `2017fighting/agent-swarm-images` and its bump is a
rebuild rather than a pod-template edit. Six more tools rode along in that image, which is why the
mechanism changed at all. It amends nothing else and adds no vocabulary to `CONTEXT.md`.
**Amended 2026-12-28**: the pools read a kubeconfig FILE that names the projected token and carries
no credential (`apps/agent-swarm/kubeconfig.configmap.yaml`, the note under *Alternatives rejected*);
the decision is unchanged.

## The problem

The operator's answer to "let the agents operate their own cluster" was, first, the obvious one:
hand over `/root/.kube/config`. That file is a **client certificate for `cluster-admin`, valid
until 2126**, and it is the wrong object on three counts.

- **It does not rotate.** Nothing expires it, nothing rewrites it. Deleting a binding revokes an
  in-cluster token; the only revocation for a certificate in a container is CA surgery.
- **It is a copy, twice over.** Into SOPS, then out of it at reconcile — the same value stored in
  a second place forever, which is the failure mode the Role-Password Mirror exists to prevent.
- **It lands in the pod.** Eleven autonomous harnesses, one of which (`researcher`,
  `discoverability-optimizer`) reads arbitrary web pages, sharing one credential that outranks
  everything else on the cluster. A prompt injection there is a `cluster-admin` prompt injection.

The cluster already offers the right object, and the chart already renders it:
`poolServiceAccount.create: true` gives every pool pod the ServiceAccount `agent-swarm-pool` with
a projected token at `/var/run/secrets/kubernetes.io/serviceaccount/token`, rewritten by the
kubelet on its own schedule. The token was already there and authorized nothing — `kubectl auth
can-i` was "no", correctly, because nothing bound it. So this is not a new mechanism: it is the
missing half of one the app was deployed with.

## The decision

**Bind `agent-swarm-pool`, read via upstream's `view`, write via an enumerated ClusterRole, and
ship `kubectl` into the pod.**

- **The identity is the chart's, not git's.** `rbac.yaml` declares no ServiceAccount: two objects
  with one name would give Helm and the Flux Kustomization joint ownership of it. The file binds
  `agent-swarm-pool` in `agent-swarm`, which is the name `releaseName: agent-swarm` +
  `poolServiceAccount`'s `<fullname>-pool` default produces — a contract stated in the file so the
  day someone sets `poolServiceAccount.name` is the day the comment is read.
- **Only the pools, never the API.** The chart keeps the two ServiceAccounts separate on purpose
  (so a cloud workload identity annotated onto the API stays off the agent pods); this uses that
  split as the blast-radius boundary. The API needs nothing from the API server — it serves the
  swarm's own HTTP API.
- **Read is `view`, because `edit` hands over Secrets.** `view` is the only built-in role with a
  broad, upstream-maintained read set that grants **no** Secrets access (`kubectl get
  clusterrole edit` shows `secrets` in a `get/list/watch` rule; so do `pods/exec`,
  `pods/attach` and `serviceaccounts` write). In this cluster every SOPS ciphertext is plaintext
  in-cluster, so a Secrets read is every database password, both API keys and the GitHub App's
  private key at once.
- **`view` alone was not enough, and the first version of this file was merged before that was
  measured.** An agent's first triage command (`kubectl get nodes`) 403'd: this cluster's
  `view` carries no `nodes`, no `storageclasses`, no `persistentvolumes`, and none of
  `gateway.networking.k8s.io` — the reads that answer "why is this pod Pending", and (for the
  routes) the read half of a write this file already granted. They are enumerated beside the
  writes now, and the lesson is recorded rather than the fix alone: `view`'s SHAPE is
  upstream's default set, not this cluster's, so "it is broad" was a claim about a role
  nobody had listed.
- **Write is enumerated**, because RBAC has no `deny`: the only way to keep Secrets out of a
  grant is to never say `resources: ["*"]`. The set is `pods/delete`, `services`, `configmaps`,
  `events`, the four workload kinds, Jobs/CronJobs, HPAs, Ingresses/NetworkPolicies, HTTPRoutes,
  Certificates, and patch-only on HelmReleases/Kustomizations/source objects and CNPG clusters.
  Held back with the reason written beside each exclusion: Secrets (read and write),
  `pods` **create** (a pod creator can `hostPath`-mount, and no admission policy here blocks it —
  that is node root), `pods/exec` and `pods/attach` (a shell in any pod defeats every other
  exclusion), `serviceaccounts/token` (one verb of impersonation), all RBAC (a self-widening
  grant), `namespaces`/CRDs/webhook configurations/nodes (cluster-scoped breakage of the thing
  being debugged from), and PVC/PV writes (claim deletion is data loss).
- **`kubectl` ships in, and the token is not a file anyone maintains.** The worker image has
  curl, jq, node, git and gh, and no client for the API server; one initContainer copies
  `kubectl` out of `alpine/k8s` (tagged at the cluster's server minor) into an emptyDir mounted
  at `/home/worker/.local/bin` — measured empty in the image and already first on the pool's
  PATH, so no env patch and nothing to restate when the image's PATH changes. The two halves are
  one change: a token nothing can use is not a capability, and a client without a grant 403s.

## What this is not

- **Not a git path.** Anything that changes what the cluster *should* be stays in git: Flux owns
  those objects and reverts a hand-applied spec inside its reconcile interval. The write set is
  the *operating* surface — restart, scale, delete a wedged Job, suspend, force a reconcile, roll
  CNPG — and every header says so, because an agent that "fixed" a Deployment with `kubectl apply`
  has produced a diff that will disappear.
- **Not a sandbox.** The identity lives in the pod: the agent process and every command it runs
  share it. The exclusions bound what a prompt-injected agent can reach; they do not make an
  untrusted prompt safe. Widening the file is a security decision and belongs in an ADR.

## Alternatives rejected

- **The operator's kubeconfig in a SOPS Secret, mounted into the pods.** The three counts above:
  no rotation, a second copy of an admin credential, `cluster-admin` inside the pod. It also makes
  every pool's `kubectl` depend on a Secret — i.e. on a Secrets *read* that `view` does not grant.

  *(Amended 2026-12-28: the pools now carry a kubeconfig FILE — `apps/agent-swarm/kubeconfig.configmap.yaml`,
  mounted at `~/.kube/config` by the HelmRelease's post-renderer — and it is still not this
  alternative. It holds no credential: it names the projected token's path and the mounted CA, so the
  identity, its rotation and its revocation are exactly as decided above, and `rbac.yaml` is still the
  whole grant. It exists because kubectl's in-cluster fallback — which found the same token with no
  file at all — is defeated by `--request-timeout` and any other client flag (upstream
  kubernetes/kubernetes#93474, open since 2020): the command falls through to `localhost:8080` and an
  agent reports "no kubeconfig in this worker", as the #66 NFS audit did on 2026-12-25. Measured on
  `agent-swarm-researcher-0` on 2026-12-28: `kubectl get pvc -A` lists every claim, the same command
  with `--request-timeout=5s` refuses localhost:8080, and this file passed as `--kubeconfig` runs
  both.)*
- **`edit` or `admin` via a ClusterRoleBinding, "for simplicity".** One line each, and each one
  silently includes Secrets read and `pods/exec`; `admin` adds RBAC write. A grant this broad is
  not simpler to reason about, it is simpler to *write*.
- **Per-namespace grants (a Role per app namespace).** The swarm's job is to explain cluster
  state; a per-namespace Role set means twenty bindings and a new one per app, and it still needs
  the cluster-scoped read (`nodes`, StorageClasses, CRDs) that a Role cannot express.
- **Giving the API's ServiceAccount the same grant.** The API is the component with the ingress
  path and the database; the pods that run the harness are the ones that need the cluster.
- **A `kubectl` download in each agent's setup script.** The swarm does have a per-agent
  setup-script hook, and it is runtime state in the database — the same place `CORS_ALLOWED_ORIGINS`
  was put and reset once already (ADR-0062's header). A binary the fleet depends on belongs in the
  pod template, pinned where Renovate and a diff can see it.

  *(That bullet is the argument ADR-0070 finished. "The pod template" turned out to be the wrong
  address for a binary the fleet shares: six more tools wanted the same slot, and an emptyDir is
  per-pod while an image layer is per-node. The principle — the fleet's binaries are pinned where
  Renovate and a diff can see them — is the one that survived; the file they are pinned in is a
  Dockerfile.)*
