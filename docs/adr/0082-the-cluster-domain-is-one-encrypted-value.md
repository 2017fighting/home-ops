# The Cluster Domain is one encrypted value: the zone leaves the repository

Status: Proposed (2026-12-14). Amends nothing; it changes WHERE a value lives, not what the
cluster does. It reads [ADR-0051](0051-public-edge-is-an-allowlist.md) for the public surface
(whose allowlist is derived from the route hostnames this ADR rewrites), ADR-0011 for the gate
that carries Terraform's values, [ADR-0054](0054-post-quantum-sops-recipient.md) for the one age
recipient the new file is wrapped to, and [ADR-0028](0028-superpowers-retired.md) for the frozen
record whose prose this change also rewrites.

## The problem

The zone the cluster publishes under was written **1096 times across 178 files**: 25
`spec.hostnames` entries, every OIDC issuer and redirect URL, Casdoor's 40 callback URLs,
Authelia's session domain and access-control fallback, the CoreDNS authority strings, the
certificate's `dnsNames`, Terraform's tunnel ingress, DNS records, redirect rule and WAF skip, and
380 times in prose. Three consequences, and the third is the one that forced this:

1. **A fork edits all of it.** Changing the zone means finding every occurrence and hoping. The
   subdomain list is duplicated in three places (routes, Casdoor's `init_data.json`, Authelia's
   `access_control`), so even *renaming one app* is a three-file edit with no check that the three
   agree.
2. **The repository cannot be public.** It was private, and the operator wants it public: a
   public homelab whose zone is spelled out is an invitation, and the inventory of apps at
   version numbers is the more useful half of that invitation.
3. **The value had four different homes already.** `terraform/cloudflare/variables.tf` carried a
   `default = "<zone>"`; the manifests carried literals; `.sops.yaml`'s recipient identified an
   operator; and `scripts/checks/gate.py` derived the zone by *reading a route*. Four statements
   of one fact, none of them authoritative, and no check that any two agreed.

What this ADR is NOT: an attempt to hide the deployment from the internet. Certificate
Transparency, public DNS and a public GitHub App (below) all disclose more than a repository
does, and a zone name is not a secret. What it buys is narrower and real — **a repository that
can be read by strangers without publishing the address of every service behind it**, and a fork
whose ingress is one `sops edit` away.

## Decision

### D1 — One value, one file, encrypted

`clusters/home/flux-system/cluster-settings.sops.yaml` is a ConfigMap with **one key**:

```yaml
data:
  cluster_domain: <zone>
```

It is SOPS-encrypted to the repository's single post-quantum age recipient, so the plaintext zone
exists only in the cluster (decrypted) and on the operator's machine (decrypted on demand). **SOPS
leaves keys in plaintext**, which is what lets CI assert the key exists without a key of its own —
the same fact check 25 relies on.

### D2 — Substitution, not templating

Every manifest asks for the value as `${cluster_domain}`. Two mechanisms deliver it, and neither
is a new tool:

- **Flux** replaces it at apply time. Both ResourceSet templates (`app-registry.yaml`,
  `infra-pivot.yaml`) render `postBuild.substituteFrom: ConfigMap/cluster-settings` into every
  Kustomization they own, so one edit covers 60 rows.
- **Terraform** reads the same file. `scripts/tfgate.py` decrypts it and exports
  `TF_VAR_cluster_domain` (the root module, whose `.tpl` builds the kube-apiserver's OIDC issuer)
  and `TF_VAR_zone_name` (the Cloudflare root, which derives every DNS name). Both roots lost
  their literals; `zone_name` lost its default, so a bare `terraform plan` now refuses rather than
  planning against a stale zone.

**The token is lowercase on purpose.** It only ever appears inside a hostname, and hostnames are
compared case-insensitively by everything that reads them — the Gate Class model lowercases
Authelia's side (`gatemodel`), so an uppercase token made `class_of("home.${CLUSTER_DOMAIN}")`
miss the route `home.${CLUSTER_DOMAIN}`. A lowercase token needs no such normalisation anywhere.

**The root Kustomization decrypts too.** `spec.sync` generates the `flux-system` Kustomization,
and a generated object has no `spec.decryption` of its own — so `FluxInstance` carries one more
entry in `spec.kustomize.patches` (`target: kind: Kustomization`, `op: add /spec/decryption`),
which is the operator's own documented recipe. Without it the ConfigMap reaches the cluster as
`ENC[AES256_GCM,...]` and every substitution writes ciphertext where a hostname belongs.

**AND IT CANNOT BOOTSTRAP ITSELF.** The patch arrives *through* the same apply that first needs the
decryption: the root sync fetches the new revision, tries to BUILD it, and the encrypted document
has no readable `kind` — the build fails with `Object 'Kind' is missing` before `spec.decryption`
exists to fix it, and the FluxInstance never updates. So the cutover carries one manual step:
`kubectl -n flux-system patch kustomization flux-system --type=merge -p '{"spec":{"decryption":
{"provider":"sops","secretRef":{"name":"sops-age"}}}}'`, after which the repository owns the same
setting and the next reconcile is a no-op. Written down because it is a one-time, invisible
ordering constraint: a reader who deletes the file and re-applies will meet it again.

**The from-scratch order is different, and it is three steps, not one.** On an existing cluster
the `flux-system` Kustomization already exists and the patch can land on it. A cluster built from
nothing has no `ConfigMap/flux-system/cluster-settings` yet, so the very first root build fails for
a second reason on top of the missing decryption: the root Kustomization's `postBuild` names a
ConfigMap that does not exist. The order that works:

1. **Decrypt and apply the ConfigMap directly**, before the root build ever runs:
   `sops -d clusters/home/flux-system/cluster-settings.sops.yaml | kubectl apply -f -`.
   Only the operator's machine has the age key, and `sops-age` has to hold it in the cluster for
   Flux to decrypt the file itself later — that Secret is seeded with the same key material.
2. **Patch `spec.decryption` onto the root Kustomization** with the `kubectl -n flux-system patch`
   command above, once the Kustomization exists (the FluxInstance apply creates it).
3. **Then let the repository take over.** The next reconcile finds the ConfigMap already in the
   cluster and the decrypted document builds, so the file becomes the source of truth and the
   manual `kubectl apply` is never repeated.

**`optional: true` is NOT the fix for the missing ConfigMap.** It is the obvious guess and it is
wrong, and the reason is worth writing down because it is invisible in the YAML: `substituteFrom`
with `optional: true` tells the controller to proceed *as if the resource was present but empty,
with no variables defined* (the field's own doc comment). An empty variable map then means there is
nothing to substitute, so the substitution step is skipped and `${cluster_domain}` reaches the API
server **literally** — an invalid `spec.nfs.server` on hardlink-substrate's PV, rejected as an
immutable-field change. That is the 2026-12-15 regression (#754) this ADR exists to prevent,
delivered by the fix that looks like it. A missing ConfigMap must fail the build, loudly, before
anything reaches the cluster; that is the whole argument for ordering the manual `kubectl apply`
first. This is also why strict substitution does not save you here: strict only rejects a variable
the pass tried to resolve.

**Substitution is STRICT, and that is what the first apply taught.** kustomize-controller fails a
build on an undefined variable rather than passing it through, so the `postBuild` cannot be applied
blanket-wide without first escaping the `${...}` that belong to somebody else. Two were real —
openlist's init shell (`${JWT_SECRET}`, `${DB_PASSWORD}`, interpolated from its Secret env) and the
Grafana dashboards (`${datasource}`, `${network:regex}`, `${service:regex}`, `${__url_time_range}`,
`${__data.fields.client_ip}`) — and both went `BuildFailed` on the merge, taking seven dependent
Kustomizations with them, until they were escaped as `$${...}` (Flux's documented form, which
renders to `${...}`). The other four tokens in the tree are inside YAML comments, which kustomize
drops before substitution runs. The cost of strict is that a *typo'd* token fails a build instead
of reaching the cluster; D5's domain scan is what catches the ones a build cannot see.

### D3 — The render substitutes, so no judge ever sees the token

`${cluster_domain}` is not a valid hostname (`$` and `{` are not host-name characters), so a
render that kept it would fail the Gateway API schema and the live dry-run for a reason that has
nothing to do with the change. `scripts/buildroots.py` therefore substitutes **in the render**,
from the same file:

- with the age key present → the real zone, so `mise run render` and the `kubeconform` /
  `server-dry-run` passes judge the bytes Flux will send;
- without it (CI, a fresh clone, a fork) → `example.com`, printed once on stderr with the reason.
  A skip must never read as a pass (the `server-dry-run` contract, #488).

### D4 — Two placeholders, chosen by kind of text

`example.com` (RFC 2606, unroutable by construction) stands in for the zone in **prose and
fixtures** — ADRs, `docs/`, test fixtures, script comments. A live manifest says
`${cluster_domain}`, never `example.com`: the two are different claims, and a doc that reads
`dig immich.example.com` is a record of what was measured, not a value to deploy.

### D5 — Two gates, because one of them cannot know the value

- **Check 26 (CI, no key):** the settings file is tracked and declares the key; the root sync
  carries the decryption patch; both templates substitute from `cluster-settings`; and **no route
  hostname is anything but `<label>.${cluster_domain}`**. Structural, so it runs on a fork and on
  every PR.
- **`scripts/domain-scan.py` (local, needs the key):** no tracked file contains the real zone, and
  the ConfigMap's own `name`/`namespace` are the ones the templates look up — the two fields SOPS
  encrypts, so CI cannot compare them. Callers: the lefthook pre-commit hook (staged files) and
  `mise run domain-scan` (whole tree). Without a key it prints SKIPPED and exits 0.

### D6 — Identifiers derived from the zone are renamed to be zone-free

Three shapes were not hostnames and could not take a token; each is now a stable name that does
not encode the zone, so it never changes again:

| was | now | why it could not be a token |
|---|---|---|
| `home-ops.<zone>` (label/annotation prefix, 19 files) | `home-ops.internal` | a label key prefix is a DNS subdomain — no `$` |
| `punch.<zone>` (CRD group) | `punch.internal` | a CRD group is an API identity, and API identities must not follow a DNS name |
| `<zone>-com` / `wildcard-<zone>-com-tls` (Certificate, its Secret) | `edge` / `wildcard-tls` | a hyphenated spelling cannot be substituted; the name never needed the zone |

`punch.internal` is a **delete-and-recreate** (a CRD's group is immutable): Flux prunes the old CRD
and its two `Punch` CRs, then the `punch` row creates the new CRD and the dependent apps recreate
their CRs. It is also a **two-repository release**: `punch-controller` compiles the group into the
binary, so the CRD's group and the pinned image tag (`v0.3.0`) are one change — either half alone
leaves the controller watching a group no object is in, and the first symptom is a router whose
`/punches/desired` is empty. `home-ops.internal/egress: direct` is a live **Cilium selector** — the
window in which pods and policies disagree sends direct-egress traffic out of the proxy, so the PT
clients are paused for it (ADR-0025/ADR-0032's subject).

A RENAMED SECRET IS A FRESH ISSUANCE, so the certificate's two objects are applied and waited on
**before** the Gateway is pointed at them: a listener whose `certificateRefs` names a Secret that
does not exist yet takes every HTTPS name down until ACME completes. That pre-issue is also how
this change found a latent outage. The DNS-01 self-check was pointed at the LAN router, which
routes this zone to Cluster DNS — and Cluster DNS is authoritative for it, answering NXDOMAIN for
`_acme-challenge.<zone>` because no HTTPRoute derives that name. Measured 2026-12-15: four of six
identical queries to the router returned NXDOMAIN, two returned the record (`1.1.1.1` and a probe
pod answered every time). Issuance was a coin flip, and the live wildcard's next renewal — about
three weeks later, with nobody watching — would have failed the same way, expiring the edge's only
certificate. `dns01RecursiveNameservers` is now `1.1.1.1:53`; the flag's old comment ("the ISP
hijacks all external UDP DNS") no longer describes this network. The rename is this ADR's; the
resolver was a bug the rename surfaced.

### D7 — What is deliberately left, and why

`raenzo` (the registrable label, without the zone) survives in four identifiers that belong to
somebody else's system. Scrubbing them means changing that system, not this repo, and none of them
carries the zone:

- **the GitHub App slug** `raenzo-agent-swarm` — public at `github.com/apps/…` by nature, and
  `apps/agent-swarm`'s `githubBotName` must match the login the App actually posts as;
- **the router's syslog tag** `raenzo-intake` and its **geosite tag** `self-raenzo` — both are
  strings the router sends, so the repo follows them;
- **the directory DN** `dc=raenzo,dc=com` — Casdoor's LDAP base DN, i.e. live identity data.
  Renaming it is a directory migration, and it is where the zone change, if it ever happens,
  would follow the same cutover rather than precede it.

This is the honest boundary of D1: the *zone string* is gone from the repository; the *label*
survives in four places whose owner is not the repository. A reader who wants the deployment
can still find it — through CT logs, through DNS, through a public GitHub App. The repository is
reading material, not an address book.

## Consequences

- **Forking is one edit plus a re-wrap.** Set `cluster_domain` in the one file, then
  `sops updatekeys -y` it to your own age recipient (a fork inherits the operator's recipient and
  cannot decrypt it). The gate then refuses to apply until the value exists — a fork cannot
  accidentally plan against the original zone.
- **The lint's zone derivation did not change.** `_zone_of` reads the zone off the routes' own
  hostnames, and one check still can: a substitution keeps every route's suffix identical, so the
  derivation that ADR-0051 built the public allowlist on still works, in the cluster and offline.
- **The subdomain list is still duplicated.** 40 Casdoor callbacks and Authelia's bypass table
  still name `<app>.${cluster_domain}` one by one. That duplication is about *app identity*, not
  the zone, and dissolving it means deriving one from the other — a separate change with its own
  check. This ADR leaves those lists mechanically substituted and nothing more.
- **Two of the renames cost a window, and neither is rollback-free.** The CRD rename is a
  coordinated release with `punch-controller` (its ADR-0001 makes the tag the release identity, so
  the pin moves once, to a tag that exists); the label-prefix rename is a Cilium selector, so the
  PT clients are paused across it. Everything else in the sweep is inert at apply time: a token
  that resolves to the same string is a no-op.
- **A zone change is now one file, and a cutover.** `sops edit` sets the value for Flux and
  Terraform at once; the change still re-issues the certificate, rewrites 25 DNS records, moves
  every OIDC issuer (new issuer = new identity for every client, ADR-0061/ADR-0077), and has to
  be sequenced with the old zone live. That runbook is a follow-up, not this ADR.
- **The first apply is the expensive one.** Three things could only be checked by applying:
the root-decryption bootstrap (above), the strict-substitution escapes, and the certificate
rename's ACME path — which is where the DNS-01 outage surfaced. None of them would have been
found by `validate.sh`, however green: they are properties of Flux's execution order and of the
resolver the cluster actually asks.
- **The render pass stops being pure.** `mise run render` now reads a file outside the manifest
  tree, and its output differs between a machine with the key and one without. The alternative —
  leaving `${...}` in renders — would have made every schema and dry-run judge reject valid
  manifests, which is worse: the gate must judge the bytes that will be applied.
