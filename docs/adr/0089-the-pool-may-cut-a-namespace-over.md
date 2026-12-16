# The pool may cut a namespace over: the six excluded verbs, under two admission policies

Status: Accepted (2026-12-16). It amends [ADR-0067](0067-the-swarm-holds-a-cluster-identity.md),
whose last paragraph says a widening of `apps/agent-swarm/rbac.yaml` is a security decision and
belongs in an ADR — this is that decision, and 0067's exclusion list is superseded only where the
sections below say so. It reads [ADR-0055](0055-pvc-snapshots-are-a-storageclass-tier.md) (the
snapshot that makes a claim deletion survivable) and [ADR-0016](0016-undeclared-namespace-audit.md)
(the audits that find the namespaces and volumes a deletion leaves behind). It adds no term to `CONTEXT.md`.

## The problem

`#807` renamed `qbittorrent-private` to `qbittorrent`. The merge is the new namespace, not the
move, so the PR body carried an eleven-step cutover — and six of those steps were a human's for
one reason only: ADR-0067 had excluded the verb, each time with a written reason.

```console
$ kubectl create namespace qbittorrent          # namespaces create/delete
$ kubectl apply -f apps/qbittorrent/qbittorrent-config-pvc.yaml   # pvc create
$ kubectl apply -f -  # state-src / state-dst pods                # pods create
$ kubectl -n … exec state-src -- tar -C /state -cf - . | …        # pods/exec
$ kubectl delete namespace qbittorrent-private                    # namespaces delete
$ kubectl delete pv media-hardlink-substrate-qbittorrent-private  # pv delete
$ flux delete kustomization qbittorrent-private -n flux-system     # kustomizations delete
```

The operator ran them from a laptop. The result was correct and the operator paid for it with the
one thing the swarm exists to save, and the window that ran long when it did (`punch` down on a
port conflict from 15:06Z) was a window nobody could close without the same laptop. "The agents
operate the cluster" is not true while the ordinary rename is an operator task.

The reasons the verbs were excluded are not wrong, though, and they do not survive into the new
grant automatically:

| verb | 0067's reason | still true? |
| --- | --- | --- |
| `pods create` | a creator mounts a `hostPath` and is root on the node; no admission policy here blocks it | **yes** — the reason to add a policy, not to keep the verb out |
| `pods/exec`, `pods/attach` | a shell in any pod defeats every exclusion above | **partly** — true for the pods that hold the cluster's secrets, not for an app's own pods |
| `namespaces create/delete` | cluster-scoped breakage of the thing agents debug from | **yes for delete** — a claim-level `deny` needs an admission policy |
| `PVCs / PVs write` | claim deletion is data loss | **yes** — but the cutover's step 6 is exactly that deletion, ordered after a verified copy |
| `kustomizations delete` | a diff Flux would have to notice before anything ran again | **yes for the root**; no for the app's own object |

## The decision

**Grant the six verbs, and move each stated reason from the verb list into an admission policy
that refuses the specific shape.** Kubernetes 1.35 serves `admissionregistration.k8s.io/v1`
`ValidatingAdmissionPolicy`, so the floor is declarative, in git, and auditable next to the grant.

- **`pods create`** — a claim reference is namespace-local and the tier is `ReadWriteOnce`, so a
  cutover copy is two pods and one stream. `agent-swarm-pool-pod-shape` refuses a pod created by
  this ServiceAccount that carries a `hostPath` volume, `privileged` container, `hostNetwork`,
  `hostPID` or `hostIPC`, and refuses any `serviceAccountName` other than `default` or
  `agent-swarm-pool`. That last clause is load-bearing rather than tidy: a pod may run as any
  ServiceAccount **in its own namespace**, so a pod created in `flux-system` as
  `kustomize-controller` would inherit a token that outranks the pool's own. The same policy keeps
  pod creation out of the protected namespaces below.
- **`pods/exec`, `pods/attach`** — RBAC cannot say "only the pods you created", and neither can a
  policy: the request carries no provenance. So the acceptance is written down instead of argued
  away: **a shell in an app pod reads that pod's decrypted env, i.e. that app's secrets.**
  `agent-swarm-pool-protected` refuses exec and attach in the namespaces whose env is the
  cluster's secrets rather than one app's — `flux-system` (the SOPS age key),
  `database` (the CNPG superuser), `agent-swarm` (both API keys and the GitHub App key),
  `monitoring`, `cert-manager`, `kube-system` and the rest of the list in the file. The invariant
  that survives is narrower and honest: **no Secrets read, and no shell into a pod that carries
  them.**
- **`namespaces create/delete`** — create is what the App Registry row does; delete is step 6.
  `agent-swarm-pool-protected` refuses the delete for the protected set, so the pool cannot delete
  the namespace it runs in or the ones the cluster is debugged from. Deleting any OTHER namespace
  still takes its PVCs and Secrets with it — that is the cutover's intent, and it is why the
  repo's `mergeChecks` already require the manual step in the PR body before the merge.
- **`PVCs / PVs`** — create (Flux adopts the identical claim instead of creating an empty one),
  delete and patch, plus `persistentvolumes delete` for the static `Retain` PV the namespace
  deletion leaves behind. The data-loss objection stands and becomes a runbook rule this file
  cannot enforce: **snapshot (ADR-0055), copy, compare the two sides against each other (file
  count and bytes, not the prewarm estimate in `helmrelease.yaml`), then delete.** #807 is the
  worked example and its body is the procedure.
- **`kustomizations delete`** — `yes | flux delete kustomization <old>` is how the old app stops
  re-rendering mid-copy. Every Kustomization lives in `flux-system`, and this file's protected set
  is checked against the ObjectMeta name as well as the namespace, so the cluster root
  (`flux-system`) and this app's own grant (`agent-swarm`) stay out of reach: a cutover that needs
  one of those deleted asks a human.

**What is still held back, unchanged:** Secrets (read and write), `serviceaccounts/token`, all RBAC
write, CRDs, webhook configurations, and `nodes` write. The Secrets exclusion has a visible cost
the cutover felt: step 8 registered the new OIDC callback through Rauthy's API, whose key is a
SOPS file the pod cannot decrypt (no age key in the image), so that step stays a human's. Closing
it is not a verb — it is a credential decision and would be its own ADR.

## What this is not

- **Not a sandbox, and not a smaller blast radius than ADR-0067 had.** The identity still lives in
  the pod, and the pool can now create workloads, exec into app pods and delete namespaces. What
  changed is that the two escalations a prompt-injected agent would reach for first — node root
  through a `hostPath`/`privileged`/host-namespace pod, and `cluster-admin` through another
  ServiceAccount's token — are refused at admission rather than by absence.
- **Not a licence to `kubectl apply`.** Flux still owns what the cluster *should be*, and
  `pods create` for a two-hour `sleep` is not a manifest. The distinction is 0067's and stands.
- **Not the operator path.** Everything a cutover needs remains a documented runbook
  (`docs/storage-snapshots.md` and the PR body), and the pool follows it. The grant makes the
  operator optional, not the procedure.

## Alternatives rejected

- **Leave the verbs out and keep the cutover a human's.** The honest status quo, rejected on the
  measurement in the first section: the one workflow that most needs the cluster identity is the
  one it cannot do, and the operator's laptop is the bottleneck during a window that grows.
- **Grant `admin`, or bind `cluster-admin` for the window.** `admin` adds Secrets read (every SOPS
  ciphertext is plaintext in-cluster) and RBAC write, which is self-widening: the pool could edit
  these two policies away, or bind itself to `cluster-admin`. A grant that can widen itself is not
  a grant.
- **Scope the new verbs per namespace with a Role.** The cutover creates the namespace it operates
  in, so there is nothing to bind in advance; and `pods/exec` across twenty app namespaces is
  twenty bindings that drift from the App Registry. The cluster-scoped role plus a policy list is
  the same protection with one maintenance point.
- **A `hostPath`/`privileged` gate in a webhook instead of CEL.** A webhook is a running server to
  keep available and its own failure policy to reason about; `ValidatingAdmissionPolicy` is the
  same check with no process, no certificate, and the expression in the same file as the grant.
- **`pods/ephemeralcontainers` instead of `pods/exec`.** It is exec with a different name: it
  would need the same policy, and `kubectl debug` is a worse fit for a two-pod `tar` stream than
  `exec` is.

## Consequences

- A cutover is now agent-runnable up to its Secrets-gated step. #807's step 8 is the shape of what
  stays human, and a future rename should list it that way in its PR body rather than as "manual".
- The policy expressions are the security boundary, so they are the review surface: a diff to
  either `agent-swarm-pool-*` policy is a diff to what a prompt-injected agent can do, and
  `validate.sh` cannot judge CEL offline (the schema pass sees the object shape, not whether the
  expression compiles). After the first apply, `kubectl get validatingadmissionpolicy` must show
  both objects — a rejected policy would leave the grant without its floor.
- `kubectl auth can-i --list --as=system:serviceaccount:agent-swarm:agent-swarm-pool` is the read-back
  that the grant landed, and `--as` a fake pod creation is the read-back that the floor holds:
  a pod with a `hostPath` volume must be refused with the policy's message, not admitted.
