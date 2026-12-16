# The public edge has two gates and three gate classes; the tunnel routes every name

Status: Accepted (2026-10-29). **Amended 2026-11-15** (ADR-0030): the in-cluster gate's IMPLEMENTATION changed — the Traefik entrypoint middleware became a Gateway-scoped `SecurityPolicy` (ext_authz) against Authelia's `/api/authz/ext-authz/` — while every DECISION here is unchanged: the two gates, the four classes, the `edge:` field, the bypass table and its lint agreement all carried over verbatim. **Amends ADR-0019** (its point 1 "locally-managed because that is
what makes the allowlist real" and its rejected-option "Cloudflare Access in front of the allowlist"),
one day after that ADR was accepted. DNS (ADR-0010), Cluster DNS (ADR-0005) and the single-Gateway
edge (ADR-0002) are unchanged. **Superseded in part by [ADR-0085](0085-envoy-answers-the-gate.md) (2026-12-16): the four classes, the `edge:` field and the bypass rule all stand, but the table a `gated` name is absent from is `apps/opa/configmap.yaml`'s and check 4c weighs it; the Authelia/Casdoor gate this was written against is retired.**

> **Status 2026-10-30 (one day later) — AMENDED: the wildcard application is gone; Access gates
> exactly the tunnel names.** The wildcard gate was intercepting zone-proxied names this repo has
> no say over — workers custom domains (`cfst`, `mihomo`), the R2 bucket (`assets`), future Pages
> names — which the only derivation there is (HTTPRoute hostnames) cannot see, so no bypass could
> ever cover them without a hand-kept enumeration of things OUTSIDE the repo. Polarity inverted
> instead: one Access application per `gated`/`sso` route hostname (`local.gated_hosts`,
> `access.tf`), and the wildcard application + bypass applications + `bypass-edge` policy are
> deleted. Cloudflare-edge names (workers/Pages/R2, the apex) are now open by construction, with
> no list to maintain. Costs accepted knowingly: a new `gated` app is edge-open until the next
> `tf-cloudflare-apply` runs (Forward Auth / the app's own OIDC hold the line meanwhile), and an
> undeclared name is edge-open rather than edge-gated — the blast radius of a wildcard aimed at
> the whole zone was the larger cost. Sessions are per-application now, but the binding session
> was always Authelia's 12h, so the wildcard's 24h advantage was theoretical. The wildcard/bypass
> wording below is the original, kept for the record.
>
> **Status 2026-10-30 (later the same day) — `iyuu` reclassified `machine` → `gated`.** The `machine`
> class means *no human*; iyuu is a web UI whose own login page is the account, so the token-in-URL
> reading the table below gives it was wrong. The row now takes both gates (Access + Forward Auth) and
> its hostname left the Authelia bypass list. Two derived surfaces moved with it: Terraform dropped
> `iyuu.example.com` from the WAF `skip` rule and added an Access application for it, so the class change
> only lands after `mise run tf-cloudflare-apply`. The `machine` example list below keeps its original
> wording; read `iyuu` out of it.
>
> **Status 2026-11-03 — `mdcng` decommissioned.** Its App Registry row, its Hardlink Substrate row and
> `apps/mdcng` are gone, so no `gated` example it appears in below is live any more; read it out of the
> `gated` row of the table. Nothing in the model moved: the class it sat in lost a member, not a meaning,
> and the two derived surfaces (the Access application for `mdcng.example.com`, the WAF `skip` rule — of
> which it was never part) follow on the next `mise run tf-cloudflare-apply`.
>
> **Status 2026-11-28 — `iyuu` decommissioned.** The app is gone (row, substrate row and `apps/iyuu`),
> so `iyuu.example.com` no longer resolves to a route and the `machine` example list below — which the
> 2026-10-30 note already told the reader to read it out of — now has nothing left to subtract. The
> class model is untouched: a `gated` row lost a member. Its derived surfaces follow on the next
> `mise run tf-cloudflare-apply` like `mdcng`'s: Terraform drops the `iyuu.example.com` Access
> application (the WAF `skip` rule it left in 2026-10-30 is unaffected — a `gated` name keeps its
> challenge). The auth site MoviePilot authenticates against (`AUTH_SITE: iyuu` + `IYUU_SIGN`) is
> **not** this app and is unaffected: that is iyuu.cn's token, one of several PT-account auth sources.

> **Status 2026-11-28 — AMENDED: the derivation has a stated counterpart, and the Authelia side is
> no longer hand-typed-and-diffed.** Nothing decided here changed — the two gates, the four classes,
> the `edge:` field, the bypass table and its lint agreement all stand — but the table above ("one
> field and four statements of its consequences") was written down nowhere, so `gated` and `sso` were
> indistinguishable from either file: both sit on the Access surface, and the ext-auth difference
> survived only as a comment beside a literal set in `scripts/checks.py`. Two things now state it:
>
> - `scripts/gateclass.py` (CONTEXT.md "Gate Class Table") — four rows, three verdicts each:
>   ext-auth (`none`/`bypass`), Access application, zone WAF skip. `NAMES` is the membership test
>   check 1b validates `edge:` with, so the vocabulary is data rather than three literals in three
>   files, and a fifth class is one row plus whatever each file needs.
> - `scripts/autheliamodel.py` (CONTEXT.md "Authelia Model") — the model `cfmodel` already is, one
>   guest over: text in, a model out, no path, no finding, no sentence. It answers the placement
>   question ORDER-AWARE, which is what this ADR's "the Authelia side stays hand-written" sentence
>   did not notice: `access_control` is **first-match-wins**, so the check's old reading (every
>   `policy: bypass` domain collected into a set) counted a shadowed rule as an exemption — green
>   while the client it was meant to exempt still met the gate. A rule carrying a `domain_regex`, a
>   `subject` or a wildcard domain is now UNKNOWABLE for the names it touches, never "no bypass".
>
> Check 4b reads both ResourceSets' rows through the table's ext-auth column, which retired the
> `NON_APP_BYPASS` literal set (`authelia`, `grafana`, `punch` and `flux-webhook` now arrive from
> their own rows — the last three are infra-pivot rows, which is why the set existed). Check 18's
> comparison and wording are untouched: this DERIVATION is still the thing that is enforced, and the
> table's two Cloudflare columns are asserted against the real `locals.tf` in a test, not read by a
> check. §6's "never public is an Authelia rule" keeps its shape; what changed is who reads it.

`apps/cloudflared/configmap.yaml` carried one explicit `hostname:` line per public name — 30 of them,
mirroring the 28 in-cluster HTTPRoute hostnames plus `grafana` and `flux-webhook`, held in agreement
by convention alone (nothing could assert it offline). It was also the *only* thing gating most of
them: 23 of the 28 routes were behind nothing but each app's own login page. So the list was both
unmaintainable and not the protection it looked like. This ADR replaces the per-name list with two
gates, one wildcard, and one per-app classification.

- **Edge Gate** = Cloudflare Access, with **Authelia as its only IdP** (generic OIDC). It answers one
  question — "is this a person whose account exists in lldap?" — for *one* wildcard application
  (`*.example.com`), so adding an app never touches Cloudflare. Authorization stays where it already
  was: `access_control` in `apps/authelia/configmap.yaml`.
- **Forward Auth** = Authelia's forward-auth middleware attached to the Traefik `websecure`
  **entrypoint** (`--entryPoints.websecure.http.middlewares=networking-authelia-forward-auth@kubernetescrd`),
  so every router is challenged by default. `clusters/home/edge-sso.yaml` and the five per-namespace
  Middleware copies are retired; exceptions are `access_control` rules and nothing else.
- **Tunnel Ingress** = one `*.example.com` rule (+ `http_status:404` fallback), owned by Terraform
  (`cloudflare_zero_trust_tunnel_cloudflared_config`) so the tunnel is **remotely managed**, the
  connector runs on `TUNNEL_TOKEN`, and the SOPS credentials JSON is retired. Publication is no
  longer something this repo expresses: an undeclared name is Traefik's own 404.

## The load-bearing part: three of the four gate classes are "not both gates"

The gates are browser-shaped, and a chunk of the catalog is not a browser. Every app therefore
carries one field on its App Registry row — `edge: gated | sso | native | machine` — and it is the
only thing that drives both sides:

| `edge` | Edge Gate (Access) | Forward Auth | why |
|---|---|---|---|
| `gated` | yes | yes | the app has no SSO of its own (`lanraragi`, `mdcng`, `javdb-rss`) |
| `sso` | yes | **no** | the app *is* an Authelia OIDC client; a forward-auth in front of its own login is a second gate with no second answer (`outline`, `gitea`, `grafana`, `headlamp`, `qui`, `karakeep`, `openlist`, `moviepilot`, `omniroute`) |
| `native` | **no** | **no** | a human-facing app whose own clients cannot speak browser auth — Jellyfin's TV app, the Bitwarden and Karakeep mobile apps; the app's own login is the only real gate |
| `machine` | **no** | **no** | no human at all — `flux-webhook`, `bark`, `hapi`, `iyuu`, `remote-agent`; a token in the URL is the credential |

`native` and `machine` are mechanically identical (both bypass both gates); they are separate values
because one of them has a person signing in, and that is what decides whether the app needs
`lldap`-backed credentials (**jellyfin** gets the Jellyfin LDAP plugin against `lldap.lldap.svc:3890`
— that is the "friends are created once" mechanism, and it is the only way a TV app can use an lldap
account).

> **Amended 2026-12-14 (lldap retired, ADR-0069): the paragraph above is history on two counts.**
> The directory is **Casdoor**, and `lldap.lldap.svc` no longer resolves — its app dir, cnpg database
> and role Secret were deleted. `native`/`machine` no longer decide who needs directory credentials:
> **jellyfin** and **authelia** are the only two LDAP consumers left, both against
> `ldap://casdoor.casdoor.svc:3890`, and the "friends are created once" mechanism now reads Casdoor's
> `posixGroup`/`memberUid` entries instead of lldap's.

Terraform derives the Cloudflare side from the rows: `yamldecode(file("clusters/home/app-registry.yaml"))`,
filter `edge ∈ {native, machine}`, emit one `decision: bypass` application per name. The Authelia side
stays hand-written — but it is a *policy table*, not a topology copy — and `scripts/lint.py` gains a
check that the two sets agree (every non-`gated`/`sso` row has a matching bypass rule and vice versa).
That assertion is the actual cure for the disease this ADR is about: the old list could not be checked.

## What a future reader would otherwise break

**1. The Edge Gate is not a second identity system — Authelia is its only IdP, and lldap is the only
account store.** Cloudflare users, `email_domain` allowlists and one-time PIN are deliberately unused:
the policy is a single `login_method` include on the Authelia IdP, so "who may exist" is answered by
lldap and "who may enter *this* app" by `access_control`. Adding a friend = one lldap account, no
Cloudflare change.

**2. `authelia.example.com` must bypass Access, and it is the one bypass that is not derived from a
registry row.** Without it the IdP is behind the gate that needs the IdP — a login loop. This is also
why the Edge Gate is a *hard* SPOF for public access: Authelia down = no new Access sessions. Accepted,
because Authelia was already the only authorizer; the LAN path (Cluster DNS → Edge VIP → Traefik → no
Access) stays as the way in.

**3. Forward Auth attaches to the entrypoint, so Authelia is now the gate for all of `websecure`,
LAN included.** One middleware, one rules file, no per-route filters — and the failure mode is the
whole edge 302ing to the portal. Client IP truth is *Traefik's*, not Authelia's: Authelia has no
trusted-proxy option (v4.39) and simply takes the **first `X-Forwarded-For` entry unvalidated**, so
`forwardedHeaders.trustedIPs` (the pod CIDR, §4 above) is the entire boundary — and every `networks:`
rule inherits both its correctness and its spoofability (a client-supplied XFF prefix surviving
Cloudflare is the way to forge one).

That boundary is no longer a chain of assumptions: it was **measured 2026-10-29**, and the four probes
live in ADR-0019 §4a — the place to read, and the place to extend, when re-measuring. The decision the
measurement produced is written where it is configured and asserted where it would otherwise rot:
`forwardedHeaders.insecure: false` is stated in `infrastructure/traefik/values.yaml` (it is Traefik's
default and changes no rendered arg, so only an assertion keeps it from silently disappearing), and
`scripts/lint.py` check 4c fails the build if that key goes missing, if `trustedIPs` empties or goes
wildcard, or if a rule names a name/CIDR the cluster does not have. Nothing public depends on a network
rule today: the one such rule that existed was **deleted in #153** — the frp-era sidecar carve-out named
four hostnames no HTTPRoute served and two CIDRs from the previous cluster, so it gated nothing while
reading like policy and would have bypassed silently the day a route appeared under one of those names.
A re-introduced network rule must now name a name a route actually serves and a CIDR from lint's
`KNOWN_NETWORKS` (currently the pod CIDR alone).

**4. Stale facts, and what #153 did with them (2026-10-29).** Three assumptions this ADR inherited:

- *The LAN bypass rules still list `10.42.0.0/16` / `10.43.0.0/16`; the running pod CIDR is
  `10.244.0.0/16`.* The stale CIDRs went out with the rule that carried them, and a wrong CIDR is now a
  lint failure rather than silence (`KNOWN_NETWORKS`, §3).
- *`subject: user:zhao` assumes lldap's username is `zhao`.* **Confirmed** — Authelia's own storage
  holds exactly `zhao` and `authelia` in `user_opaque_identifier`
  (`kubectl -n database exec pg-cluster-1 -c postgres -- psql -U postgres -d authelia -c 'select username from user_opaque_identifier'`),
  so the 2FA rule matches the operator instead of falling through to the `one_factor` fallback.
  *(2026-12-14: the assumption still holds, against Casdoor rather than lldap — ADR-0069 kept the DN
  shape and made the username the user's `name`/`cn`. The two stored rows predate the migration: they
  are the lldap-era session identities, which is why Authelia still answers to `zhao`.)*
- *`traefik.example.com` has no route, so its `two_factor` rule is inert.* The dashboard is now served
  (`api.dashboard: true`, `insecure: true` on the internal `traefik` entrypoint) and routed by
  `infrastructure/traefik/httproute.yaml` through a ClusterIP-only Service; the chart's public Service
  still carries no 8080 port, so the only path from outside the pod network is websecure → forward-auth
  → 2FA, LAN and public alike. Enabling the dashboard was chosen over deleting the rule: the rule was
  the only thing that kept the admin surface at two factors.

**5. Session budget: Access 24h, Authelia 12h with 30min inactivity.** Two gates with mismatched
clocks means "Access thinks you are in, Authelia asks again"; the Authelia cookie is the one the apps'
OIDC clients sit behind, so it is the longer-lived of the two after Access. `session.cookies[].domain`
is already `example.com`, so no per-app client changes.

> **Amended 2026-12-09.** The Access half retired with the wildcard edge (ADR-0051). The Authelia
> half now reads **30 days / 24h inactivity**: the 12h/30min numbers re-prompted on every idle
> tab, and the argument above is the reason it moved rather than a reason it had to stay — the
> cost of a long session is carried by the tailnet (and, for the five published names, by
> ADR-0063's Client Certificate Gate), not by the cookie. `apps/authelia/configmap.yaml` records
> the trade and the revocation procedure; the numbers live there, never here.

**6. "Never public" is an Authelia rule, not a mechanism.** No name is LAN-only today. If one ever
must be, it is one `access_control` rule (`domain` + `networks` + `policy`) — *not* a second Gateway.
Envoy-shaped homelabs get structural isolation because Envoy Gateway materializes a Service per
Gateway (see the zariel comparison below); this cluster runs ONE Traefik instance = one Service = one
`websecure` socket, so a second Gateway here would be a second set of listeners on the same socket —
zero isolation for a whole duplicate DaemonSet.

**7. Cloudflare is in the path of every public request and its ToS/limits did not change** (100 MB
body cap, no video proxying off-Enterprise) — `jellyfin` and `immich` remain knowingly exposed.

**8. Cloudflare's OIDC client does not fetch claims — Authelia must hand them over in the id_token.**
Access authenticated the user and then failed with "user email was not returned", because
`claims_policies.cloudflare` existed with its comment block and **no `id_token:` list**: Authelia
emitted only the required claims, so `email` never left the provider. Authelia's integration guide
files this client under "Known Bugs" (it ignores the spec's userinfo flow) and prescribes exactly
that escape hatch, while the Cloudflare side additionally needs
`config.claims = [email, email_verified, preferred_username]` because it does not discover them.
The two lists are ONE contract — changing one without the other re-breaks login with the same opaque
message, and neither side logs the claim it was missing.

**9. A third gate sits in front of both gates, and it is not in this ADR's model: the zone's own
WAF challenges every request from outside China/HK/Japan.** It predates this root (a dashboard
`managed_challenge` rule, plus a `skip` for the operator's `$my_vps` list) and it is browser-shaped
in exactly the way the Gate Class table warns about: a terminal Managed Challenge cannot be solved
by a webhook POST, a TV app or a phone app, so for `native`/`machine` clients the geo challenge is
not a gate but an outage. Measured 2026-10-30: every GitHub delivery answered `403` with
`Cf-Mitigated: challenge` (`gh api repos/…/hooks/<id>/deliveries`), `jellyfin` answered `403` from a
US/SG vantage while `CN`/`HK`/`JP` and `$my_vps` reached the origin — i.e. the whole class was
broken abroad, not one host. The fix lives in `terraform/cloudflare/waf.tf`, which now OWNS the whole
zone custom ruleset (`default`, phase `http_request_firewall_custom`): one new `skip` rule whose
expression is `http.host in {<native/machine hosts>}`, generated from the same rows as the Access
bypass applications. Consequences a future reader must not undo: (a) the exemption is keyed on
**hostname**, never on GitHub's published IP ranges — those move (`api.github.com/meta`) and a stale
CIDR list fails where no local probe looks; (b) it skips the managed-rules and rate-limit phases too,
so the class cannot be re-broken by a phase that is empty today; (c) adopting the ruleset means every
WAF edit is now a plan diff — a dashboard edit shows up as drift and an apply reverts it, where before
it was invisible — the same trade this ADR already made for Access and DNS; (d) the edge token
therefore needs a fourth permission, zone-scoped `Zone WAF: Edit`.

## Considered Options

- **Keep the per-name allowlist, add Access only for named apps** — the shape recommended at first:
  narrow Access in front of the identity/admin names, Authelia for the rest. Rejected after the gate
  classes surfaced: the 23 ungated names needed a real gate anyway, and a narrow Access would have
  been a third user store to explain to the friends it was meant for.
- **A second Traefik instance (reproducing zariel's Envoy split)** — `gatewayClass`-filtered instances,
  two Services/VIPs, routes published by which Gateway they attach to. Genuinely gives "unreachable"
  instead of "rejected", and it does work in Traefik v3.8+. Rejected: a second DaemonSet, a second
  values file and a second GatewayClass, for a distinction nothing in the catalog currently needs.
- **Path-scoped exemptions (`/api/*`) for native clients** — more precise than host-level bypass.
  Rejected: every app's login and API paths differ, so the matrix becomes a new hand-kept table —
  the very thing being deleted. Host-level bypass puts the gate where the app's own login already is.
- **Terraform inside the existing `terraform/` root** — one state, no extra wiring. Rejected: an
  Access policy edit would share a state lock and a plan review with node provisioning; the CF root
  gets its own key in the same R2 bucket (`terraform/cloudflare/`).
- **A separate "webhook domain" (a second zone with no security features) or a DNS-only record
  pointing at the VPS** — both move the webhook out from behind Cloudflare's WAF instead of
  exempting it. Rejected: the second zone is a second state, a second certificate story and a second
  Access story for one endpoint, and a grey-cloud record cannot reach a tunnel at all
  (a tunnel only serves proxied CNAMEs), so it would resurrect the VPS the same ADR removed.

## Consequences

- **The public edge is no longer self-healed by Flux.** Access applications, the tunnel config and the
  wildcard DNS record live in Terraform; a dashboard edit is invisible until someone runs `terraform
  plan`. That is the price of putting the edge where a declarative API exists at all — and it is why
  the derivation (registry rows → both sides) matters: one file is still the truth.
- **A new app is public the moment its route merges** (wildcard ingress, wildcard Access app). The
  compensating control is that the gates are on by default: `gated`/`sso` are challenged without any
  per-app work, and only an explicit `native`/`machine` row opens a host.
- **Authelia's `access_control` becomes the only policy table in the cluster** — one file to read when
  "why can X reach Y?" is asked, and one file for lint to check against the registry.
- **Retirements:** `apps/cloudflared/configmap.yaml`'s ingress block, `cloudflared-credentials.sops.yaml`
  (→ `TUNNEL_TOKEN`), `clusters/home/edge-sso.yaml`, the five `authelia-forward-auth` Middleware
  copies, and CONTEXT.md's **Tunnel Allowlist** / **Edge SSO** terms.
- **Two facts only the operator can supply:** the Zero Trust team name (`<team>.cloudflareaccess.com`
  — the OIDC redirect URI) and the API token's scope: Access + Tunnel account-wide, **plus** a
  zone-scoped `DNS Write` policy with the zone in its resources (the existing
  `cert-manager-cloudflare-secret` is DNS-01 only, and an account-only scope reads no DNS records),
  **plus** a zone-scoped `Zone WAF: Edit` now that `waf.tf` owns the custom ruleset.
  Both land in `terraform/cloudflare/secrets.sops.yaml`, not in `env.d` — a `cfut_` user token is
  already exported there under `CLOUDFLARE_API_TOKEN` for wrangler, so a shell value would silently
  authenticate terraform as the wrong identity. Both were rotated right after the cutover (the
  setup transcript held them); a rotation again touches two halves, and the Authelia half only
  reaches the cluster once it is PUSHED — a rotation that is committed but not pushed leaves the
  IdP holding a secret the provider rejects.
- **Verification must run from outside the LAN, and on both paths, and from outside the zone's own
  geography:** a public browser check passes through two gates that Cloud DNS can hide; `whoami`,
  `jellyfin` (native bypass) and `flux-webhook` (machine bypass) each need one check, or a class is
  silently unenforced — and every one of those checks run from CN/HK/JP misses the WAF challenge
  entirely, which is precisely how the 2026-10-30 webhook outage survived a day of local probing.
