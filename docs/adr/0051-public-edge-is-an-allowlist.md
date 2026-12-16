# The public edge is an allowlist of three names; everything else is tailnet-only

Status: Accepted (2026-12-02). **Amended by [ADR-0063](0063-a-client-certificate-is-the-third-door.md)** (2026-12-08: five names, two of them certificate-gated; see the Amendment at the end). **Amends** ADR-0019 (the tunnel is still the transport, but
it no longer routes every name), ADR-0020 (the Gate Classes keep their vocabulary and lose
their Cloudflare consequences), ADR-0047 (the Egress Gate retires with the public names it
existed to admit an egress to), and ADR-0010 (the published-endpoints table's HTTP row is
one explicit record per name, not a wildcard). ADR-0042 (ntfy's `base-url`) and ADR-0044
(the punch, not the tunnel) are referenced, not changed. **Amended 2026-12-16
([ADR-0085](0085-envoy-answers-the-gate.md)): the allowlist and the class vocabulary stand; the gate
that answers for a published name is Envoy's OIDC filter + OPA, and Authelia/Casdoor are retired.**

## The problem

ADR-0020 replaced a 30-line hostname allowlist with ONE `*.<zone>` ingress rule, on the
argument that who may enter was decided by two gates behind it (Cloudflare Access + Authelia's
ext-auth), not by the ingress. That argument was about the GATES being right; it said nothing
about whether the zone should be *published at all*. Measured consequence (ADR-0041, three
days of the access log): 9,169 internet requests against a cluster whose operator uses four
names from outside, 7,486 of them one UCloud HK campaign aimed at `jellyfin` and `ntfy`, and
441 an `/.env`-family sweep. ADR-0047 answered with an Egress Gate — admit an egress IP after
a browser login — which is a *good* answer to "who may knock" and a bad answer to "why is
this name answering anyone at all".

The operator's call, in their words: drop the public edge; everything goes over the tailnet,
except the handful of consumers that can never join one.

## The facts that decide the shape

1. **The line is CGNAT** (ADR-0044: no public address, and the carrier does not preserve
   ports — measured `27257 → 38698`). A public ingress cannot be created locally, so the
   candidates are all "dial out and be relayed": a Cloudflare Tunnel, `frp` on the VPS, or
   Tailscale Funnel.
2. **Tailscale Funnel serves `<node>.<tailnet>.ts.net` and nothing else** (vendor docs;
   custom-domain support is an open feature request, `tailscale/tailscale#16389`). Taking it
   would rename every public URL — and ADR-0042 makes `ntfy`'s `base-url` load-bearing
   (the iOS poll topic is `sha256(base-url + "/" + topic)`, so a rename re-subscribes every
   topic on the phone), while `vaultwarden`'s `DOMAIN` and `immich`'s server URL are baked
   into every client.
3. **`frp` on the VPS is the chain ADR-0019 retired**, and it comes back with a VPS in the
   request path for everything it serves, a second TLS hop, and a hostname list that no
   longer has a derivation behind it.
4. **Three consumers cannot join a tailnet at all**: GitHub (the `flux-webhook` Receiver's
   caller — a public SaaS POSTs the event, and the credential is the Receiver's HMAC token),
   the ntfy iOS app (it must fetch the message body from this server; APNs pushes a
   notification, not the content), and the router's dropbear when the tailnet itself is the
   broken thing (a break-glass path that depends on what it exists to replace is not one).
5. **The zone is on the Free plan and at both WAF ceilings** (ADR-0047 fact 1): 5 custom
   rules, all used. A design that needs a sixth rule is a plan upgrade.
6. **`headscale` is on `vps-hk` with an explicit `A` record** and is not a tunnel name, so it
   keeps answering regardless. Its OIDC client no longer federates to Authelia: node
   registration is by pre-auth key (README: "三项都留空则不接"), and the OIDC block that
   `vps-deploy/config.env` still carries is a leftover to blank, not a dependency.
7. **A name with no DNS record does not exist.** That is the difference between a policy and
   a publication: the wildcard kept answering for names nobody published, so "unpublished"
   looked like Cloudflare's `1033`, which reads as a fault rather than a decision.

## The decision

**D1 — The public surface is a ROW FIELD, and it is three names today.**
`public: true` on an App Registry or Infra Pivot row means "this name stays on the internet".
It is legal on `native`/`machine` only — the two classes whose clients cannot hold a tailnet
tunnel — enforced by check 1b's conjunction rule, and a published row must serve a hostname
(the derivation would otherwise publish nothing, silently). Today:
`flux-webhook` (machine, fact 4), `ntfy` (native, fact 4), and `router-ssh` — the third is
not a row: it is a non-HTTP tunnel origin with no route and no registration (CONTEXT.md "Gate
Class"), declared once in `locals.tf`'s `extra_public_hosts` because no derivation can reach
it. Three names, one field plus one literal.

**D2 — The transport stays the Cloudflare Tunnel, narrowed to that set (fact 1 + 2).**
`tunnel.tf`'s ingress is `[for host in local.public_http_host_list]` plus the one SSH origin
plus the `http_status:404` catch-all. Funnel would rename the two HTTP names and break
ADR-0042's push topic; `frp` would restore the retired chain for no benefit beyond not liking
Cloudflare. The tunnel, its connector app, its token and its "no registered connection" alert
all stay exactly as they are — the change is the ingress list and nothing else.

**D3 — DNS is the enforcement, not the ingress (fact 7).**
The `*.example.com` record is deleted; each public name gets its own proxied CNAME. A name
absent from the set gets NXDOMAIN, which is the honest answer, and the tunnel's ingress
allowlist is the second layer rather than the only one. Check `public_surface` fails the lint
on a wildcard hostname, on a hostname literal in `tunnel.tf` that no row asked for, and on
either derivation disappearing from `locals.tf` — the offline half of "three names".

**D4 — The Gate Classes stay; their Cloudflare consequences go.**
`gated`/`sso`/`native`/`machine` keep their meaning (`gated`: ext-auth only; `sso`: no
ext-auth; `native`/`machine`: neither) and the table keeps its ext-auth column — that column
is still what check 4b weighs `apps/authelia/configmap.yaml` against, and Authelia's ext-authz
still runs in front of the `gated` names. What goes is the second half of ADR-0020: there is
no per-row Access application any more (16 of them retire), and the zone WAF's challenge-skip
set follows the `public` FIELD instead of the `native`/`machine` CLASSES — a name nobody
publishes needs no exemption.

**D5 — One Access application survives, for `router-ssh`, and it is not Authelia-backed.**
A bare SSH port behind a tunnel is the one shape here worth a person-shaped door, and the
client is a browser-openable CLI — the whole difference from `flux-webhook` and `ntfy`. The
IdPs are the account's own (GitHub / Google / One-time PIN, passed as
`TF_VAR_access_allowed_idp_ids`); an Authelia-backed IdP is IMPOSSIBLE here, because Access
makes the OIDC token exchange from Cloudflare's servers, so the issuer would have to be
public — and `authelia.<zone>` is not. The policy allows several IdPs at once on purpose: the
day one provider is down, the break-glass path still opens.

**D6 — The Egress Gate and the enrollment page retire (amends ADR-0047).**
`apps/enroll`, `terraform/cloudflare/enroll.tf`, the `zone_redirect` gate/canary rules and the
`my_vps` enrollment partition all go. The gate answered an un-enrolled egress with a link to a
page; with three names on the internet, all of them `native`/`machine`, there is no egress
whose enrollment state could matter. What SURVIVES from that ruleset is the one dashboard
rule it had adopted (`example.com/*` → `www.example.com/*`) — deleting the ruleset would have
deleted a redirect nobody asked to remove, which is why it moved to `redirect.tf` rather than
disappearing with `enroll.tf`.

**D7 — `scripts/cfmodel.py`, check 18 and its suite retire with their subject.**
The model existed to distrust a DERIVATION: one `edge:` field with three statements about two
Cloudflare products, each a comprehension in `locals.tf` that nothing can execute offline.
After D1 the derivation is one field projected onto one set, its consequences are three
projections of that same set, and the Access surface is one hand-written name. `public_surface`
in `scripts/checks/gate.py` asserts what remains (no wildcard, both projections present, no
stray literal, `enroll.tf` absent). Check 18's NUMBER stays a hole, like 15's — the number is
a citation key, and reusing it would turn the ADRs that cite it into false claims.

## Consequences

- **What the internet can reach**: exactly three names. `flux-webhook` (HMAC-authenticated
  Receiver), `ntfy` (its own `deny-all` ACL plus per-topic tokens; the zone WAF's block rules
  and geographic challenge still apply to everything OUTSIDE the skip), `router-ssh` (Cloudflare
  Access with the account's IdPs, then dropbear key auth). Nothing else resolves.
- **What is lost, knowingly**: a TV cannot join a tailnet, so `jellyfin` is reachable from
  computers and phones only; `immich`'s public share links stop working for recipients without
  a tailnet account; `vaultwarden` needs the tailnet on any device that opens the password
  manager, which is a real cost for a fresh laptop or a work machine. All four `native` names
  that are no longer published are one row edit away from coming back (`public: true`), which
  is the rollback for this ADR.
- **The `my_vps` list** keeps its other owner (`mihomo-headless-worker`'s `sync-ips`) and its
  other reader (the WAF's own skip), so nothing in Cloudflare is deleted for it.
- **`authelia.<zone>` is tailnet-only now.** Every in-cluster OIDC client still reaches it
  (Cluster DNS → the Edge VIP), and every tailnet client reaches it the same way; nothing
  outside the tailnet can log in to anything, which is the point.
- **The cutover is two applies, and the order is load-bearing** (`terraform/cloudflare/README.md`,
  "Cutover"): the explicit records go in FIRST, with `-var='manage_wildcard=true'` keeping the
  wildcard alive; the second apply (the default) deletes it. The reverse order leaves the
  public names unresolvable for as long as the apply takes.
- **The connector is now load-bearing for three names rather than thirty**, so its alert
  (`infrastructure/monitoring/vmrule-cloudflared-tunnel.yaml`) matters more, not less: a
  connector that cannot register means GitHub's webhook stops firing and iOS stops getting
  content, and nothing else reports it.
- **`vps-deploy/config.env`'s OIDC trio** is now inert (pre-auth keys are the only
  registration path) but still populated; blanking it is a separate one-line change in that
  repo, recorded here so the dependency is not rediscovered the hard way.

## Considered options

- **Tailscale Funnel for the three names.** Rejected on fact 2: `*.ts.net` only, which breaks
  ADR-0042's iOS topic (a `base-url` change re-subscribes every push topic on the phone) and
  every `vaultwarden`/`immich` client URL, and puts a beta product's per-tunnel bandwidth cap
  in front of a webhook.
- **`frp` on `vps-hk`.** Rejected on fact 3: it is the chain ADR-0019 removed, it makes the
  VPS a request-path hop with its own TLS and its own allowlist, and it would need a new
  derivation to stay honest — the exact cost this repo paid to stop paying.
- **Keep the wildcard record and rely on the tunnel ingress only.** Rejected on fact 7: an
  undeclared name would still resolve and answer Cloudflare's `1033`, which reads as "the
  service is down" rather than "this name is not published", and it publishes the existence of
  the whole zone's naming scheme to any dictionary query.
- **Gate the wildcard at Access instead of publishing three names** (the pre-2026-10-30
  design). Rejected: it gates names this repo does not own (workers, the R2 custom domain), so
  every one of them needs a hand-kept bypass — the enumeration ADR-0020 deleted.
- **Keep per-row Access applications for the `gated`/`sso` names anyway**, as "defence in
  depth" behind the tailnet. Rejected: an application whose hostname does not resolve gates
  nothing, and 16 of them would be a standing claim that the edge is gated when the edge is
  three names wide. The tailnet is the boundary now; per-app authorization is Authelia's
  ext-authz, which stays.
- **Delete the enrollment page but keep `enroll: true` rows** (the field without the gate).
  Rejected: an opt-in whose reader is gone is a lie in the row, and check 1b would have to
  keep a rule for a field nothing derives from.

## Amendment (2026-12-08, [ADR-0063](0063-a-client-certificate-is-the-third-door.md)) — five names, and the TV sentence was wrong

Nothing here is reversed; one sentence is corrected and the surface grows by a permission this ADR
did not have.

- **The surface is five names, not three.** `vaultwarden` and `immich` are published again behind a
  **Client Certificate Gate** (`public: true` + `mtls: true`, ADR-0063 D1/D5). D1's "three names
  today" stays true as the record of 2026-12-02, and the derivation it defined is what carries them:
  the same row field, with two more projections (the managed CA's hostname association and one WAF
  `block` ordered above the skip). What this ADR retired stays retired — no per-row Access
  application, no egress enrollment, no wildcard. What it did not anticipate is that "a name the
  internet may resolve" and "a name the internet may reach" can differ by a credential the client
  holds, which is the whole of ADR-0063.
- **The Consequences' fourth bullet is a fact error.** "a TV cannot join a tailnet" is false:
  Tailscale ships clients for Android TV (Android 8+) and Apple TV (tvOS 17+). The conclusion —
  `jellyfin` stays off the public edge — survives for a different reason, and it is the honest one:
  no official Jellyfin client can present a client certificate (`jellyfin-androidtv#4690` was closed
  in favour of `jellyfin-meta#96`, unimplemented), so publishing it would put the app's own login
  alone in front of a resolvable name — exactly the shape this ADR retired. The TV's own tailnet path
  is separate work, not a reason to publish.
