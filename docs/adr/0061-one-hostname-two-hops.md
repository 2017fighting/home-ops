---
# One hostname, two hops: the machine hop is a declared PATH, not a fifth Gate Class

Status: Accepted (2026-12-08). Amends [ADR-0020](0020-edge-gate-classes.md) as ADR-0051 did
(the class→gate relation), and depends on ADR-0030's single Gateway-scoped Ext Auth. It is the
first application of the Gate Class table to a shape the four classes do not describe.
**Amended 2026-12-16 ([ADR-0085](0085-envoy-answers-the-gate.md)): the table is
`apps/opa/configmap.yaml` and check 4c weighs its `paths` against the row's `machinePaths`; check 4b
retired with Casdoor.**

**Amended 2026-12-12 — the mechanism stands, its only instance is gone.** PiSwitch was retired
and its successor (`pi-slack-signal`) is NOT a hop: it has no browser hop to gate, so its whole
name is `machine`. The row field, the policy-table shape and `gatemodel`'s reader all
stay, with their contract suites; what follows is the reasoning that built them, and the next
app with one name and two credentials is what they are waiting for.

## The problem

**The problem, as it stood on 2026-12-08.** PiSwitch (`ghcr.io/2017fighting/pi-switch`) gave one running `pi` a second window: a web client
that mirrors the terminal session and can drive it. The server is one stateless Bun process, and
it answers TWO hops on ONE hostname:

| hop | client | credential |
| --- | --- | --- |
| `/` (and `/web`, the browser's own WebSocket) | a browser | an Ext Auth session — that client can prompt, abort and steer every attached pi |
| `/ext` (a WebSocket) | the extension inside each machine's `pi` | `Authorization: Bearer $PISWITCH_TOKEN`, compared on the upgrade request |

The edge challenges every request on the listener (ADR-0030: one Gateway-scoped `SecurityPolicy`,
`failOpen: false`), so the two hops cannot both be described by one Gate Class:

- **`gated`** puts the browser hop behind Authelia — and answers the extension's upgrade with a 302
  that no machine can follow. The app is then half-deployed: the window is there and no machine can
  connect to it.
- **`machine`** exempts the name whole — and hands the web client, which can drive every attached
  pi, to anyone who can reach the edge. The app's own README states the opposite contract ("never
  expose `/` unauthenticated"; "the proxy is what decides who may open the page"), and the token is
  a machine's credential, not a login.

Nothing else in the cluster has this shape today. Every other app's hops want the same gate.

## What we measured before deciding

Two facts decided this, both measured on 2026-12-08 against the live cluster rather than read off
documentation:

1. **The edge's ext-authz call carries the REAL request path.** `infrastructure/edge/securitypolicy.yaml`
   sets `extAuth.http.path: /api/authz/ext-authz/`, and Envoy Gateway's API documents `path` as a
   *prefix*: "the original request path will be appended to the path specified here". The rendered
   config dump confirms the field (`path_prefix: /api/authz/ext-authz/` on the listener's
   `envoy.filters.http.ext_authz/…` filter), so a request for `/ext` is authorized at
   `/api/authz/ext-authz//ext`.
2. **Authelia's path is clean by the time `resources:` sees it.** Authelia's ext-authz handler takes
   the endpoint sub-path as the request path and builds the authorization object with
   `utils.URLPathFullClean`, which is `path.Clean` plus trailing-slash and query preservation — so
   `//ext` becomes `/ext`, and the `resources:` regexes Authelia documents (`^/ext$`,
   `^/ext([/?].*)?$`) match the request a browser would otherwise get.

A `resources:` bypass rule therefore works through *this* edge as it stands, with no Envoy change.

What did NOT work is the model. `scripts/gatemodel.py` listed `resources` in `UNMODELLED` alongside
`domain_regex`, `subject` and `query`, so a rule carrying one made its hostname UNKNOWABLE — a
`cannot judge` finding, on purpose: a regex matching a set nobody can enumerate must not be read as
"this name is exempt". And even a readable one left no way for a registration row to STATE the
exemption it depends on, so the policy table and the registry could drift apart silently.

## The decision

**A `gated` name may declare a Machine Hop: the request paths its own credential protects.** One row
field, one shape the lint reads, one comparison.

- **The row declares it.** `machinePaths: ['/ext']` on the App Registry row
  (`clusters/home/app-registry.yaml`), legal on `edge: gated` only, refused on a `public: true` row,
  refused with `/` in it (that is a whole-name bypass wearing a path's clothes), refused with a
  regex metacharacter (the value is a path, not a pattern).
- **The policy table grants it.** One `bypass` rule in `apps/authelia/configmap.yaml`, above the
  operator fallback: one literal `domain`, `resources:` of anchored literal paths. It is the only
  path-scoped rule in the cluster's one policy table, and it runs where every other exemption lives.
- **`gatemodel` reads exactly that shape and nothing wider.** `PathScope` normalizes `resources:`
  into unspecified / listed / unreadable; `Bypass.PARTIAL` answers "exempt on these paths"; `_hop`
  accepts a rule only when it is `policy: bypass` on ONE literal domain with no `networks:` and no
  other predicate. Every other `resources:` value stays a cause of its own, so an unreadable pattern
  is still a `cannot judge` finding and never a silent whole-host match.
- **Check 4b compares the two**, and names each way they can drift: a path exemption no row declares
  (an unreviewed hole in the gate), a declaration the policy table does not grant (the machine hop
  is challenged and the extension gets a redirect), a path set that differs from the row's, a
  declaration under a WHOLESALE bypass (the web hop is ungated too), and a hop on a `sso`/`native`/
  `machine` name (a half-exemption where the class promises a whole one).

PiSwitch was the first row carrying it — `edge: gated`, `machinePaths: ['/ext']`,
`deps: [edge, authelia]`, no `public:`, so the name resolved on the LAN/tailnet only, as every
non-published name does since ADR-0051 — until it was retired (see the amendment above):

## Alternatives rejected

- **A fifth Gate Class (`gated-hop`).** It would have to carry the path anyway (a class cannot know
  `/ext`), so it is the same field plus a vocabulary entry only one row can use — while the class
  table's whole value is that each row of it states ONE consequence per column. `gated` still says
  where the name is placed; the hop says which paths that placement does not cover.
- **Two hostnames** (`piswitch-ext.example.com` with `edge: machine`, `PathExact /ext` only). Clean
  at the name level, and `hostclass` resolves class per hostname — but a second hostname needs a
  second row, and a row renders a Namespace and a Kustomization. That is a second owner for one app's
  objects, or a ReferenceGrant across namespaces for a backend one namespace over.
- **A second listener on the shared Gateway, with no ext-auth.** No per-app model change, but it opens
  an ungated port on the edge — every future route that attaches there inherits the hole, and the
  "challenged unless exempted" inversion ADR-0020/0030 established is exactly what it would undo.
- **`edge: machine` and accept it.** Two lines, no model change, and it publishes a remote control for
  every attached agent to anyone on the LAN/tailnet. The app's own documentation says not to.
- **Teaching `gatemodel` to read `resources:` generally.** Refused: the safety property is that a
  pattern matching a set nobody can enumerate leaves the name unanswerable. Only the anchored LITERAL
  shape is readable, and anything else keeps the old verdict.
- **Putting a second login in the app.** It would make `machine` honest — but PiSwitch deliberately
  ships no account system ("the proxy is what decides who may open the page"), and a second login is a
  second place to get authentication wrong.

## Consequences

- The Gate Class keeps four values, and "gated" now has one documented exception shape. CONTEXT.md
  gains **Machine Hop** as a term; the Gate Class entry points at it.
- `scripts/gatemodel.py` grows `PathScope`, `Bypass.PARTIAL`, `Verdict.paths`, `_hop`/`_hop_shape`,
  `_literal_path`, `resources_scope` and `AutheliaModel.path_domains`; `scripts/rowschemamodel.py`
  grows the `machinePaths` row field (both rosters, `gated`-only) and its cross-field invariants.
  The reader stays pure (stdlib + PyYAML + the repo's pure models) — the path grammar is parsed by
  hand rather than with `re`, so the module's import contract does not change.
- The pattern is available to the next app with a machine hop, at the cost of one row field and one
  policy rule. The lint is what keeps that honest: an exemption nothing declares is now a finding in
  both directions.
- On PiSwitch, `/ext` was reachable by every client that could reach the edge, and the ONLY gate on
  it was `PISWITCH_TOKEN`, compared by the server. That is the trade every hop makes: the token is
  the whole protection of that one path, so rotating it is one SOPS file and every machine's copy
  of it, changed together. (For PiSwitch that was `apps/piswitch/piswitch-secret.sops.yaml` and
  each machine's `~/.pi/agent/pi-switch.json`, until the app left.)
- A browser that reaches the web hop gets Authelia's `one_factor` session for `user:zhao` (the
  operator fallback rule), not a second factor. No dedicated rule was added: a `subject:`-carrying
  one would be an UNMODELLED predicate on the same hostname the hop rule is judged on, i.e. it would
  make PiSwitch unanswerable for check 4b — the place where extra strength would cost the check that
  guards it.
