# Envoy Gateway replaces Traefik as the edge controller

Status: **Accepted** (2026-11-15). Supersedes [ADR-0002](0002-traefik-v3-gateway-api-mode.md), whose two premises
have expired (below). Implementation deltas are appended to ADR-0010 (the Edge VIP's owner row), ADR-0019 (§4a's
client-IP probes, re-measured against the new edge) and ADR-0020 (how the gate is implemented, not what it decides).
**Superseded in part by [ADR-0085](0085-envoy-answers-the-gate.md) (2026-12-16): the single
Gateway-scoped `SecurityPolicy` this ADR put in front of the edge stands, but its `extAuth` backend
is OPA's gRPC plugin rather than Authelia's endpoint, and Authelia itself is retired.**

## The problem

ADR-0002 kept Traefik and drove it with Gateway API CRDs, for two reasons: Authelia's forward-auth had no standard
Gateway API binding, and Traefik v3 already satisfied "adopt Gateway API". Neither reason survives contact with the
current controller generation. Authelia has shipped `/api/authz/ext-authz/` since v4.37 — an endpoint built for
Envoy's ext_authz filter — and Envoy Gateway is the Gateway API reference implementation, where the things this
edge needs are *policy resources*: the gate, the client-IP trust, and the per-Gateway data plane.

Traefik's Gateway API mode is a provider beside its own CRDs, and that second-class-ness leaks into this repo's
topology:

- **The gate is a string, not an object.** `--entryPoints.websecure.http.middlewares=networking-authelia-forward-auth@kubernetescrd`
  in `infrastructure/traefik/values.yaml` is what gates every route. Nothing in the manifest graph expresses it;
  `scripts/lint.py` checks 4b/4c exist to read that string back and to assert the client-IP trust that goes with it.
  A gate that only a text match can verify is a gate one edit away from silence.
- **The dashboard needed topologist work.** Traefik's API is an internal entrypoint, so reaching it through a
  Gateway API route required a hand-built ClusterIP Service (`dashboard-service.yaml`), a route with two path
  prefixes, and a `two_factor` exception in Authelia's policy table.
- **Client-IP trust is static config.** `forwardedHeaders.trustedIPs` is the whole trust boundary (ADR-0019 §4a),
  spelled in a Helm values blob; the equivalent here is a `ClientTrafficPolicy` attached to a Gateway.

## The decision

**D1 — Envoy Gateway is the edge controller.** Envoy Gateway **v1.10.x** (1.10.0 released 2026-11-05, supported
through 2027-05-05), consumed as an `OCIRepository` of `oci://docker.io/envoyproxy/gateway-helm` so its pin is
Renovate-watched like every other chart pin (CONTEXT.md "Version Signal") — not a vendored manifest. The
`GatewayClass` is **`envoy-gateway`** with `controllerName: gateway.envoyproxy.io/gatewayclass-controller`, declared
explicitly in this repo rather than created by the chart, for the same reason ADR-0002 spelled out the Traefik one:
the class, the Gateway and the certificate are one reviewable unit.

**D2 — One Gateway, one listener.** Gateway **`edge`** in `networking`; the Edge ParentRef target becomes
`edge/networking/websecure`. The listener set collapses from two to one:

- `websecure` — HTTPS, `port: 443`, `mode: Terminate`, `certificateRefs: wildcard-tls`,
  `allowedRoutes.namespaces.from: All`. Unchanged in substance from Traefik's listener.
- `web` (HTTP) is **deleted**. Every route in the repo attaches to `websecure`; ACME is DNS-01 only
  (`infrastructure/cluster-issuers`); the tunnel origin is https; no manifest addresses an `http://` homelab name. The
  listener was already ungated (Traefik's middleware was attached to `websecure` only), so keeping it meant keeping
  an open plaintext surface and then having to reason about whether a Gateway-scoped ext_authz policy also gates
  :80. Deleting it removes the question.

**D3 — The gate is a `SecurityPolicy`.** In `networking`, `targetRefs` the Gateway `edge`, and:

- `extAuth.http.backendRefs` → `authelia.authelia.svc:9091`, `path: /api/authz/ext-authz/`. The `/api/authz/forward-auth`
  endpoint is not used: ext_authz is a different shape of the same question (Authelia decides, the proxy enforces).
  A `ReferenceGrant` in `authelia` is required because the policy and the Service are in different namespaces.
- `failOpen: false`, stated explicitly even though it is Envoy Gateway's default, because the default of a gate is
  the kind of thing that must be readable where the gate is.
- `headersToBackend: [Remote-User, Remote-Groups, Remote-Name, Remote-Email]` — the same identity headers Traefik's
  `authResponseHeaders` handed back, so app-side behaviour is unchanged.
- `headersToExtAuth` is load-bearing and is where this decision differs from Authelia's published snippet: Envoy
  Gateway's **HTTP** ext_authz sends only `Host`, `Method`, `Path`, `Content-Length` and `Authorization` by default
  (the gRPC path differs), so `cookie`, `authorization`, `x-forwarded-proto` **and `x-forwarded-for`** must be
  listed. Omitting `x-forwarded-for` does not fail — Authelia silently sees the Cloudflare connector's pod address
  instead of the client, which is precisely the collapse ADR-0019 §4a exists to prevent.

Authelia's `access_control` stays the cluster's ONE policy table: `default_policy: deny`, the `bypass` rule for the
`native`/`machine`/`sso` names, `two_factor` for the operator, `one_factor` fallback. A `bypass` decision is a 200 to
the ext_authz check, so the Gate Class vocabulary (`gated` / `sso` / `native` / `machine`) and the App Registry `edge:`
field are unchanged. The `traefik.example.com` `two_factor` rule is deleted with the dashboard — and must be, since
lint 4c already rejects a rule naming a hostname no route serves.

**D4 — Client IP: the CIDR, not the hop count.** A `ClientTrafficPolicy` on the Gateway sets
`clientIPDetection.xForwardedFor.trustedCIDRs: [10.244.0.0/16]` — the *same* value and the *same* meaning as
Traefik's `forwardedHeaders.trustedIPs` (`insecure: false`). Envoy Gateway also offers `numTrustedHops`; it is the
wrong tool here, because hops assume a fixed number of proxies in front of the edge while this edge has two ingress
paths with different depths (the Cloudflare connector is a hop, a LAN client is none). `trustedCIDRs` and
`numTrustedHops` are mutually exclusive.

**The gap this decision accepts, and why it is written down.** Traefik with `insecure: false` *overwrote*
`X-Forwarded-For` from an untrusted peer — measured 2026-10-29, ADR-0019 §4a probe 3 ("an untrusted peer's
X-Forwarded-For is overridden here"). Envoy does not do that: it computes the trusted client address from the
configured trust, but it forwards the client-supplied `X-Forwarded-For` entries and appends its peer
(`disableXForwardedForAppend` "does not remove or sanitize an incoming X-Forwarded-For header" — Envoy Gateway v1.10
API reference). Authelia v4.39 has no trusted-proxy key and reads the **first** entry unvalidated, so a non-pod peer
that sends its own `X-Forwarded-For` now chooses the address Authelia logs, bans on and matches `networks:` against.
Pods could already do this (it is in ADR-0019's trade-off); LAN clients could not. That is the widening, it is
accepted for the reason ADR-0019 accepted the pod half (the trust domain is the pod network, and the estate carries
no `networks:` rules), and it is re-measured rather than assumed at cutover. Restoring exact parity needs an
`EnvoyExtensionPolicy` (Lua/ExtProc) rewriting the header before ext_authz — bespoke code in the edge path for a
spoofing vector on the home LAN, declined.

**D5 — The data plane keeps its shape.** `EnvoyProxy` with `envoyDaemonSet` (one Envoy per node) and an
`envoyService.patch` pinning `loadBalancerIP: 192.168.9.64` plus `externalTrafficPolicy: Local`. The reasoning is
ADR-0002's and unchanged: Cilium's L2 announcement elects one node per Service, `Local` preserves the real client,
and only a DaemonSet guarantees the announcing node has a local proxy. HTTP/3 is measured, **off**, and **accepted as
out of scope**: the switch was written first (`ClientTrafficPolicy.spec.http3: {}`, parity with the Traefik
entrypoint), the proxy built its QUIC listener and readied the TLS secrets — and no QUIC handshake completed on the VIP
or on a nodePort on two nodes. That failure is still unexplained, but the requirement is withdrawn: nothing on the LAN
edge needs h3, and public traffic already speaks HTTP/3 at Cloudflare's edge, which terminates it before the tunnel —
the tunnel origin is TCP to `envoy-edge`, so the cluster's UDP path is not on the public path at all. `alt-svc` stays
unadvertised (advertising a protocol that cannot work is worse than not having it). #249 is closed `wontfix`; the old
Traefik edge's `http3.enabled: true` had never been measured either.

**D6 — The tunnel does not point at a generated name.** Envoy Gateway creates the proxy Service in the
**controller's** namespace (`envoy-gateway-system`) under a generated name (`envoy-networking-edge-…`), and rather
than write that string into `terraform/cloudflare/tunnel.tf`, the Service is **named in git**:
`envoyService.name: envoy-edge` (a direct field in the `EnvoyProxy` API, alongside `loadBalancerIP`,
`externalTrafficPolicy` and `name`), so the tunnel origin is
`https://envoy-edge.envoy-gateway-system.svc.cluster.local`. The generated name stays an implementation detail, and
an upgrade that changed the naming convention breaks nothing.

The plan of record was a separate ClusterIP **alias** Service in `networking`; the implementation dropped it for two
reasons found while writing it. `envoyService.name` exists, so the alias was a workaround for a field that is not
missing — and an alias cannot live in `networking` anyway: a Service selector matches pods **in its own namespace**,
so the alias would have had to sit in `envoy-gateway-system` regardless. One fewer object, same guarantee.

**D7 — Two build roots, three pivot rows, two releases.** `envoy-gateway-crds` (the CRD set, applied as plain manifests), `envoy-gateway` (the
controller release, the namespace, the GatewayClass) and then `edge` (Gateway, `EnvoyProxy` — it must live in the
Gateway's namespace to be attached through `infrastructure.parametersRef` — the wildcard Certificate, `SecurityPolicy`,
`ClientTrafficPolicy`, and the pre-cutover scratch route). The split is the repo's CRD-before-CR precedent
(`infra-database` / `infra-database-cluster`): kustomize-controller dry-runs a whole Kustomization before applying any
of it, so a CRD installed by one row cannot be used by objects in the same build.

**The CRDs are not a Helm release at all**, and the live cluster is what proved it: a Helm release is stored in a
Secret capped at 1 MiB, while this CRD set is ~2.9 MiB of schema (`envoyproxies` alone is 1.5 MiB). The chart's own
`crds/` copy would dodge that but is install-only (Helm never upgrades `crds/`), and `gateway-crds-helm` — the
project's "upgradeable" chart — fails outright:
`Secret "sh.helm.release.v1.envoy-gateway-crds.v1" is invalid: data: Too long`. So the CRDs are delivered the way
this repo already delivers the Gateway API ones: a `GitRepository` (`infrastructure/sources/envoy-gateway.yaml`) plus a
Kustomization pointing at `charts/gateway-helm/charts/crds/crds/generated`, which is plain YAML (verified: no `{{` at
v1.10.0 — the *templated* copy under `gateway-crds-helm/templates/` is unusable here). The source `ref.tag` is the CRD
set's version signal and moves together with the chart pin in `infrastructure/sources/gateway-helm.yaml`.

`edge` depends on `envoy-gateway` and on `gateway-api-crds`; every `deps: [{name: traefik}]` row
becomes `edge`, and `infrastructure/traefik` is deleted. `infrastructure/edge` is a **plain** root (no
`kustomization.yaml`): with the dashboard route gone it builds no HTTPRoute, so it needs neither the
`edge-parentref` component nor a hand-maintained resource list. That component keeps exactly two consumers
(`infrastructure/flux-webhook`, `infrastructure/monitoring`) and its patch target changes to `edge`.

**D8 — Observability keeps the data, loses the UI.** `traefik.example.com`, its ClusterIP Service, its HTTPRoute, the
`two_factor` rule, and the internal-entrypoint trick all go: Envoy Gateway's admin interface is a pod-local surface,
and wrapping Envoy's admin API in a Gateway route buys less than the metrics it would sit on. Instead: proxy metrics
scraped by a `VMPodScrape` on the proxy pods (replacing `traefik-vmpodscrape.yaml`), the vendored
`infrastructure/monitoring/dashboards/traefik-official.json` replaced by the upstream Envoy dashboard in the same
`configMapGenerator` slot, and access logging kept with today's header policy so the Logs leg is unchanged in kind.

**D9 — The invariant moves from a string to an object, and lint follows it.** `scripts/checks.py`'s `gate_policy` check
(the `[gate]` label) asserts the `SecurityPolicy`: it exists in the `edge` root, targets the Gateway (or its gated
listener), has `failOpen: false`, the ext-authz path, and `headersToExtAuth` covering `cookie` + `authorization` +
the forwarded headers. Check 4c's
client-IP assertion re-points at the `ClientTrafficPolicy` CIDR. The rest of the machinery is unchanged on purpose:
the App Registry `edge:` field, the Authelia-table agreement, and "every rule names a hostname a route serves" all
still hold, which is what makes the swap a controller change rather than a policy redesign.

**D10 — Cutover is staged, then atomic.** Envoy Gateway and a second Gateway come up on a spare LB address with a
scratch `test.example.com` route (backend `whoami`), so the whole chain — wildcard cert + SNI, Cluster DNS A record to
the test address, tunnel wildcard routing, ext_authz challenge, portal round-trip, HTTP/3, `:80` closed — is proven
before any real name moves. The flip is ONE commit: pin `.64`, change the parentRef in both copies (the component and
the App Registry template patch), repoint the tunnel origin, delete `infrastructure/traefik`, delete the scratch
route, and update `terraform/cloudflare/tunnel.tf`. Rollback is `git revert` (ADR-0003's precedent). The scratch route
is a normal HTTPRoute, so Cluster DNS publishes an A record for it during the window and the tunnel serves it
publicly — gated like any name, and deleted in the flip commit.

## Considered options

- **Keep Traefik; add Envoy Gateway as a second GatewayClass** — two edges, two VIPs, and either a per-app
  parentRef override (which CONTEXT.md's Edge ParentRef entry forbids: the template patch owns the field wholesale)
  or a per-namespace migration the one-place parentRef makes impossible. Also doubles the client-IP and two-factor
  surfaces that need reasoning about.
- **kgateway** — the option ADR-0002 floated and rejected as too new; it is now credible, but it is not the
  reference implementation and its ext_authz story is the same Envoy one, so the migration would buy less of the
  "policy objects are the API" argument.
- **Cilium Gateway** — one component fewer, but no ext_authz (Cilium's own `CiliumEnvoyConfig` would have to be
  hand-written), which is the exact re-plumbing ADR-0002 avoided and this ADR is replacing.
- **`numTrustedHops: 1`** — reads as the direct translation of a hop-count model, but this edge has two ingress
  paths with different depths; the CIDR is both closer to today's behaviour and correct on both paths.
- **Deployment with three replicas instead of a DaemonSet** — equal only while nothing is rescheduled; `Local`
  silently drops traffic on a node with no local proxy, which is the failure ADR-0002's DaemonSet exists to prevent.
- **Generated proxy Service name in Terraform** — one object fewer, and a public edge whose origin depends on a
  string no one wrote.
- **Keep a dashboard surface** (Envoy admin behind the same 2FA) — wrapping the admin API in a route is more moving
  parts than the metrics it would show; Grafana keeps the data.
- **An `EnvoyExtensionPolicy` that sanitizes XFF** — see D4.

## The verification gate

Run against the test address before the flip; every row must be green, and the measured answer is recorded here
afterwards.

1. **Cert + SNI** — `curl -sv --resolve test.example.com:443:<test-ip> https://test.example.com/` presents
   `*.example.com`; the tunnel's own SNI (`origin_server_name: edge.example.com`) is accepted by the listener.
2. **Gate answers in both directions** — an unauthenticated request returns the portal redirect (302 to
   `authelia.example.com`), and a fresh portal login returns 200 from `whoami` with `Remote-User` set.
3. **Gate is fail-closed, not fail-open** — with Authelia scaled to zero, the request must be denied (5xx), not
   served. This is the property `failOpen: false` buys and the one a default could silently flip.
4. **Client IP, four probes (ADR-0019 §4a, re-measured)** — public client arrives as its own address; LAN client as
   its own; a **pod's** forged `X-Forwarded-For` is believed (expected, unchanged); a **LAN client's** forged
   `X-Forwarded-For` is believed by Authelia (the D4 gap — record the observed address; Envoy's own
   `x-envoy-external-address` should still carry the true peer).
5. **HTTP/3** — `curl --http3 -sv --resolve test.example.com:443:<test-ip> https://test.example.com/` negotiates h3
   (UDP 443 present on the proxy Service; Cilium L2 announces the address).
6. **`:80` closed** — a TCP connect to port 80 on the edge VIP is refused, and no listener exists to gate.
7. **Cluster DNS** — `test.example.com` answers the test address from the LAN (proves the parentRef → A-record
   derivation followed the Gateway, which is what makes the flip safe for all names at once).
8. **Tunnel path** — the public name answers through the tunnel to the **alias** Service (not the generated one),
   with the gate in front of it.
9. **After the flip** — the three representative classes re-run against the real VIP: one `gated` app (302 then
   200), one `sso` app's own login (OIDC callback through the edge), one `native` name's app login; plus
   `flux-webhook.example.com` (Machine, token in URL) which must reach the receiver.

**Measured — PARTIAL, 2026-11-15, the staged window (spare address `.72`, Traefik still serving every real name).**
Rows are the gate above. The controller, the three Envoy pods and the test route are live; the tracked work is #248.

| row | result |
|---|---|
| cert + SNI | Gateway `edge` **Accepted + Programmed**, listener `websecure` `ResolvedRefs`, 3/3 envoy replicas, address = the spare staging address (`.72`, a temporary VIP row — see the note under Accepted consequences). The wildcard Secret resolved on the first reconcile — no new Certificate was issued |
| gate answers | `GET https://verify.example.com/` → **302** to `https://authelia.example.com/?rd=https%3A%2F%2Fverify.example.com%2F&rm=GET`, and Authelia's own log records the decision at `/api/authz/ext-authz/` — the endpoint, not the forward-auth one |
| gate is real | the SecurityPolicy was `Accepted=False` until `apps/authelia/referencegrant.yaml` existed ("backend ref to Service authelia/authelia not permitted by any ReferenceGrant"). Fail-closed, but the gate did not exist — the one failure this ADR's lint check has to catch offline |
| client IP, LAN | Authelia logged `remote_ip=192.168.9.239` — the client's own address, not the Envoy pod's (so `trustedCIDRs` resolves the direct path, and `x-forwarded-for` reaches Authelia) |
| client IP, forged (D4) | a LAN request carrying `X-Forwarded-For: 203.0.113.7` was logged as `remote_ip=203.0.113.7`. **The gap reproduces exactly as predicted**; Traefik would have overwritten it |
| Cluster DNS | `verify.example.com` → the Gateway's address from the in-cluster resolver: the parentRef-derived A record followed the new Gateway, which is what makes the one-commit flip safe |
| Service name | the proxy Service came out named **`envoy-edge`** with `EXTERNAL-IP` = the pin and **443 TCP + 443 UDP** — `envoyService.name` is honoured, so the alias Service stays unnecessary |
| CRD delivery | a Helm release could not carry them (`data: Too long` — 2.9 MiB against a 1 MiB Secret); the GitRepository row applies them and reports `Applied revision: v1.10.0` |
| HTTP/3 | `alt-svc: h3=":443"` is advertised and Envoy's config dump shows the listener `networking/edge/websecure-quic` with `quic_options` and its TLS secrets ready (`downstream_context_secrets_not_ready: 0`) — but `curl --http3-only` times out on **both** the VIP and a nodePort on two nodes (`ERR_HANDSHAKE_TIMEOUT`), so no QUIC packet completes a handshake. The Service does carry `https-443-h3 UDP 443→10443`. The failing hop is UDP inside this cluster, not Envoy's configuration — and the Traefik edge's `http3.enabled` was never measured either. **Accepted, unowned**: the row closes as a withdrawn requirement rather than a fixed bug (#249 `wontfix`), with the router's honk ruled out (it is not on the same-subnet path, and its verdict for a LAN destination is `direct`) |
| tunnel path | **proven**, via a temporary `verify.example.com` ingress rule above the wildcard (`87bdcf3`): a public request returns the same `302` to `https://authelia.example.com/?rd=…`, i.e. Cloudflare → connector → the NEW edge's Service (`envoy-edge.envoy-gateway-system.svc`) → ext_authz. Traefik would have answered 404 for that name, so the redirect is proof of which edge served it |
| `:80` | N/A on `.72` (the listener set has no HTTP listener); the live edge's `.64:80` is Traefik's until the flip |
| 2FA / portal round-trip | **proven by the operator** (browser, 2026-11-15): portal → TOTP → back to `verify.example.com` → whoami with the identity headers set |
| fail-closed | **proven after the flip**: Authelia scaled to 0 for 20 s → a gated name answers **500** (not the app, not a pass-through); restored, the gate answers 302 again |

What the staged window already cost, in failures: the CRD chart's 1 MiB Secret, and the missing ReferenceGrant. Both
were found by the cluster, neither by `scripts/validate.sh` — which is the argument for staging on a spare address
rather than flipping in one commit.

### The flip (2026-11-15, `c179622`)

Terraform moved the tunnel origin first (the new Service answers by DNS before it holds the VIP), then the `traefik`
Kustomization was deleted — its finalizer pruned the old edge and freed `.64`, which `envoy-edge` took within seconds.
Certificate untouched (129 days old, same object). Then, on the live VIP:

| probe | result |
|---|---|
| Service / DNS / routes | `envoy-edge` on `.64` (443/TCP only — UDP went with HTTP/3), `whoami.example.com` → `.64` from Cluster DNS, Gateway `edge` reports **30 attached routes** |
| bypass class (`whoami`, sso) | 200, whoami echo shows `X-Forwarded-For: 192.168.9.239` — the real LAN client |
| gated class (`lanraragi`) | 302 to `https://authelia.example.com/?rd=…&rm=GET` |
| sso OIDC (`gitea`) | 200 — its own login page runs |
| machine class (`flux-webhook`) | 404 on the bare path (the token route), i.e. reached and refused |
| fail-closed | Authelia at 0 → gated name answers **500** (fail-closed confirmed on the live edge) |
| audit | `ns-audit` OK (57 namespaces, `networking` now declared by `infrastructure/edge`); 61/61 Kustomizations Ready |

HTTP/3 is **not** an open row: the requirement is withdrawn (#249, `wontfix`). The measured failure stands, unowned.

## Accepted consequences

- **No `two_factor` admin surface at the edge.** The rule existed for the dashboard. Two-factor now appears only
  where an Authelia OIDC client sets `authorization_policy: two_factor` (grafana, gitea, outline, immich, …), which
  is where the operator actually administers things.
- **A LAN peer can choose the IP Authelia sees** (D4). Logs, per-IP bans and `networks:` rules are the surfaces;
  none of them is currently load-bearing for authorization (the subject/policy pair is), which is why this is a
  consequence rather than a blocker.
- **One Envoy per node.** Three data-plane pods with their own requests/limits, replacing three Traefik pods.
- **Gateway API CRDs do not move.** Measured against the v1.10.0 artifacts: Envoy Gateway bundles Gateway API
  **v1.6.1**, while `infrastructure/sources/gateway-api.yaml` already pins **v1.7.0** — so the `gateway-api-crds` row
  keeps sole ownership, the CRD chart's Gateway API half is explicitly off (`crds.gatewayAPI.enabled: false`), and no
  downgrade happens. One owner per CRD set: `gateway.networking.k8s.io` from upstream, `gateway.envoyproxy.io` from
  the CRD chart.
- **The VIP ownership table gains a temporary row.** The staged window needs an address the new data plane can hold
  while Traefik kept `.64`, so a second VIP — the one spare above the pool's free range — was declared as a `Staging VIP` owned by `envoy-edge`, pinned in
  `infrastructure/edge/envoyproxy.yaml`. The flip rewrites the pin to `.64` and deletes the row (ADR-0010 table, lint
  check 13 would reject the literal otherwise).
- **The Edge VIP's ownership row moves.** Its `owner` and `pinned_in` move from `networking-traefik` /
  `infrastructure/traefik/values.yaml` to `envoy-edge` / `infrastructure/edge/envoyproxy.yaml` (ADR-0010 table, lint
  check 13).
- **A new namespace.** `envoy-gateway-system` is declared in git with the same prune-disabled markers `networking`
  carries (ADR-0016's audit would otherwise report it, and Flux's pruner could cascade it).
- **The dashboard name disappears from the repo's vocabulary** — including its `two_factor` rule, which lint 4c
  would have rejected anyway.

## What a future reader would otherwise break

- **Do not add a per-route `SecurityPolicy` "for one app's needs".** A route-scoped gate makes the gate opt-in, which
  is exactly the regression ADR-0020 removed (5 hand-mounted routes out of 28). The Gateway-scoped policy is the
  gate; an app opts *out* through Authelia's policy table.
- **Do not re-add the HTTP listener without deciding who gates it.** A Gateway-scoped ext_authz applies to every
  listener; re-adding `web` for convenience either gates plaintext or needs a listener-scoped policy — a decision,
  not a listener.
- **Do not swap `trustedCIDRs` for `numTrustedHops`.** Hops encode a fixed proxy depth; this edge has two paths.
  The CIDR also keeps lint 4c's meaning.
- **Do not drop `x-forwarded-for` from `headersToExtAuth`.** It does not error: it silently turns every client into
  the connector's pod address.
- **Do not point the tunnel at the controller's generated proxy Service.** The alias Service is the contract.
- **Do not install the Gateway API / Envoy Gateway CRDs in the same build root as the objects that use them.**
  kustomize-controller dry-runs the whole build; the CRD must be applied by an earlier row.
- **Do not give the scratch route a real hostname** during the cutover window, and do not forget to delete it in the
  flip commit — Cluster DNS will keep publishing whatever it says.
- **Do not treat `failOpen: false` as a default to be tidied away.** It is the difference between a broken Authelia
  and an open edge.
