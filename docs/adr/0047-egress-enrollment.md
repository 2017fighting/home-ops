# A `native` app can be closed at the edge: 出口登记 is a partition of `my_vps`, written by a cluster app, read by one redirect rule

Status: Accepted (2026-11-29). Relates to **ADR-0020** (the Gate Classes — `native` is *knowingly
exposed* there, and this ADR is the first thing that changes that for one member without inventing a
fifth class), **ADR-0041** (the access-log evidence for what actually lands on those names),
**ADR-0011** (a credential that reaches state lives inside one process, not in the shell),
**ADR-0019** (the tunnel is where publication stopped being a policy — the gate is a separate object).
Amends the *reading* of `rules-dat` **ADR-0005** ("own IPs are one set projected to the WAF
allowlist"): the list now has two declared partitions, and only one of them is that set.
**Superseded in part by [ADR-0051](0051-public-edge-is-an-allowlist.md) (the enrollment gate retired
with the public names it existed to admit an egress to) and by [ADR-0085](0085-envoy-answers-the-gate.md)
(2026-12-16: the gate reasoned about here is Envoy's OIDC filter + OPA, and Authelia is retired).**

## The problem

Two of the four `native` rows are reachable by anyone on the internet with only their own login page in
front: `jellyfin` and `immich`. ADR-0020 accepted that knowingly — the class exists because its clients
cannot answer a browser gate, so any gate put in front of them is a gate that turns into an outage for a
TV app rather than a gate. The cost of that acceptance is on the record: three days of the edge's access
log (ADR-0041, 2026-11-24 → 27) hold 9,169 internet requests, of which 7,486 were one UCloud HK campaign
aimed at `jellyfin` and `ntfy`, and 441 were an `/.env`-family sweep. The zone WAF now blocks the
fingerprints and the ASN — but a block list of what has *already* been seen is a different instrument
from "this name is only open to networks I let in".

The ask, in the operator's words: the first time a client arrives from a new egress IP, it should be
able to prove it is somebody (Authelia), and that proof should open the name for that egress for a
while — a knock, not a password. Native clients cannot do the knocking themselves, and they do not have
to: every machine behind one NAT shares an egress IP, so a browser on the same LAN can do it for them.

## The facts that decide the shape

Each of these was read out of the live configuration or the vendor's API reference, not assumed:

1. **The zone is on the Free plan and sits at both ceilings.** One custom list (taken: `my_vps`), five
   WAF custom rules (all used, `waf.tf`). A design that needs a second list or a sixth rule does not fit,
   and a design that needs neither fits without a plan upgrade.
2. **A WAF custom rule cannot redirect.** `http_request_firewall_custom` offers block / challenge /
   js_challenge / managed_challenge / skip / log. `redirect` is available only in Single Redirects
   (`http_request_dynamic_redirect`) and Bulk Redirects; Single Redirects exist on every plan (Free: 10
   rules) and the phase runs *before* the WAF phase. So the only way to answer an un-enrolled client
   with a link is a redirect rule — which is also the only way to do it without spending a WAF slot.
3. **List items have no expiry.** The create-list-items body is `{ip, comment}` and nothing else: there
   is no `expires_on`, so a TTL is a fact this repo has to keep and enforce itself.
4. **Authelia 4.39 has no login hook.** The webhook notifier is an open PR (milestone v4.40.0), and the
   signed-CloudEvents one is open too. Nothing in Authelia will call out "this person just logged in".
5. **The identity is already injected.** `infrastructure/edge/securitypolicy.yaml`'s `headersToBackend`
   forwards `Remote-User`, `Remote-Groups`, `Remote-Email`, `Remote-Name` to the backend. An app behind
   Ext Auth therefore *reads* who logged in — it does not have to become an OIDC client to find out.
6. **`my_vps` already has an owner, and it is a full reconcile.** It is the second projection of
   `rules-dat`'s `geosources/self-vps.txt`, written by `mihomo-headless-worker`'s `sync-ips`:
   `planListItems` computes `remove` for every item not in the declared set. A second writer's items are
   deleted by the next run of a command whose whole purpose is to make the list match one set.
7. **The Lists API is not a request-path API.** One pending bulk operation per account, `10040`
   rate-limiting, and no `PATCH` (a comment change is a delete + create). Fine at a few writes a week,
   wrong at a write per request.
8. **An egress address is not a stable identity.** IPv6 privacy addresses rotate within hours, so a
   `/128` is stale before its TTL; a `/64` is the network and survives. On `100.64.0.0/10` the address is
   shared with strangers, and carrier NAT on *public* ranges is indistinguishable from a plain customer
   — so "is this egress shared?" is not a question any rule can answer reliably.

## The decision

**D1 — The gate is a Single Redirect rule, not a WAF rule.**

```
http.host in {<hostnames of rows with enroll: true>}
and not ip.src in $my_vps
  → 302 https://enroll.example.com/?next=<http.host>
```

It costs no WAF slot (fact 1), it is the only phase that can redirect (fact 2), it runs before every
other gate, and it is stateless — which is what makes the failure mode in D6 recoverable. The exclusion
`not ip.src in $my_vps` is not an optimisation: it is the escape hatch that keeps the operator's own
egress out of the redirect the moment the rule lands (D8).

**D2 — The state is a partition of `my_vps`, owned by a comment prefix.**

No second list (fact 1), no Terraform ownership of the list (fact 6 — it is another repo's projection),
and one written contract: an item whose comment starts `enroll:` belongs to the enrollment writer and to
nobody else. `sync-ips` gains exactly one rule — skip those items before planning — and its own set keeps
owning everything else. The prune job reads the same prefix, so ownership is stated once and in one
direction: `enroll:<user>|<expiry>`.

The one overlap case has a stated winner: if an IP is both in the declared own-IP set and enrolled, the
own-IP set wins and `sync-ips` deletes the enrolled item (the list is a set of addresses; the duplicates
would otherwise both be created).

**D3 — Enrollment is a cluster app whose identity comes from Ext Auth.**

`enroll.example.com` is a `gated` row like any other: Edge Gate (Access) then Ext Auth. Authelia
authorises it with a plain `domain` + `policy: one_factor` rule placed **above** the
`domain_regex: '^.*\.example\.com$'` fallback — no `subject`, because a rule carrying one is UNKNOWABLE to
`autheliamodel` (ADR-0020's amendment), and a name whose policy the model cannot read is a name whose
placement nothing can check. The group fact (`Remote-Groups` ∋ `friends`) lives in the handler, which is
the same division every other app here makes: Authelia says *who you are*, the app decides *what that
buys you*.

The handler is four steps — read `Remote-User`, read `CF-Connecting-IP`, write the item, redirect to
`next` — because no OIDC client, no session, no callback and no CSRF state machine is needed (fact 5).

**D4 — Seven days, and the comment carries the expiry, not the enrollment date.**

`enroll:alice|2026-12-06` is what the item says. The prune job therefore needs no TTL of its own
(`expiry < today` and it goes), and a second TTL for a different class of item is a change to the writer
only — no reader moves. Seven days is a knob, not a principle: long enough that a working client does not
notice the gate, short enough that a visitor who stopped watching stops being trusted without anybody
remembering to remove them.

**D5 — Granularity: v4 `/32`, v6 `/64`, CGNAT included.**

The address written is the *network* the client arrived from at the granularity that survives (fact 8):
a `/32`, or a `/64` because a rotating `/128` would expire in hours. A `100.64.0.0/10` source is enrolled
like anything else: refusing it would break exactly the mobile client this whole mechanism exists for (the
phone on 5G), and the substitute — "detect a shared egress and refuse" — is not implementable, since the
signal only exists for RFC 6598 and the carrier's public-NAT addresses look like anybody else's. What
bounds the grant is not the address class but the TTL, and behind the gate there is still Jellyfin's own
login.

**D6 — Failure is loud on the page and silent at the gate.**

A failed write answers the enrollment page with the error and a retry, and never with a 302 to `next`: a
bounce the user cannot see reads as "jellyfin is broken", and the gate would send them straight back, so
the browser is the only thing that eventually reports the problem. The gate itself keeps no state: the
next request asks again, so a lost write costs one more attempt, not a wrong grant. An empty list is
**fail-closed** — everybody is redirected, including the operator's own egress if `my_vps` were emptied —
and `enroll.example.com` is deliberately not in the gated host set, which is what keeps the one page you
need reachable while everything else redirects.

**D7 — `?next=` is shape-checked, never fetched.**

Its whole contract is one shape, `^[a-z0-9-]+\.example\.com$` — a bare `<name>.<zone>`, no scheme, no
path, no port, no userinfo — and the value is then concatenated into the `Location` as
`https://<next>/`. The redirect rule sends exactly that (a host, never a URL: the path is the page's to
append, and passing one only widens the shape the page has to refuse). The value is attacker-supplied
and its only job is to be a `302` target, which is exactly the shape of an open redirect: the front half
of the link is a domain the user trusts, and a login that already happened on this flow (12h Authelia
session) means the victim is not prompted again. The blast radius is phishing reputation rather than
access — but the console for it is five lines and one regex.

**D8 — No feature flag: the first apply is safe by construction.**

A `var.enable_enroll_gate` was considered and declined. It would guard a rule whose own expression
already excludes `ip.src in $my_vps` — the operator's egress is on that list, so the first apply cannot
lock the operator out of their own name, and the escape hatch if the expression is wrong is one of the
VPS addresses on the same list (an SSH session, not a browser). A flag whose "off" state is reachable
only before the first apply buys one apply and then rots.

**D9 — The row field is `enroll: true`, and the Gate Class Table gains a fourth column.**

Legal on `edge: native` only: `gated`/`sso` already have browser gates and an IP gate in front of them is
a second lock on the same door, while `machine` has no human to enroll. `scripts/gateclass.py` grows the
column (`egress`: `none` / `enroll?`) so "what a class asks of this surface" stays one row per class, and
the derivation in `terraform/cloudflare/locals.tf` reads the rows — the name set in D1 is derived, never
hand-written.

## Considered and rejected

- **A Worker does gate + write + prune.** Simplest placement (no tunnel, no cluster) and rejected on this
  repo's own terms: no code in the repository, no `terraform plan` diff, a secret that lives outside SOPS,
  and `wrangler` as a second delivery channel beside Flux. The observable consequence of that reject is
  D3's shape — the cluster pays for keeping it declarative.
- **The allowlist lives at the origin (Envoy), not in Cloudflare.** No CF token, no external mutable
  state, and Envoy can answer with a page of our own. Rejected because the list's second consumer is the
  WAF skip: an enrolled egress should also stop meeting the geo challenge, and that judgement happens at
  the edge, before the tunnel. An origin-only list would leave the same client challenged on one gate and
  exempt on the other.
- **Upgrade to Pro and keep two lists.** The clean ownership split, for $20/month. Rejected only on
  price/fit: the two sets never need different treatment in a rule (`ip.src in $my_vps or ip.src in
  $enrolled` is one expression), and D2's prefix rule costs one line in a script this repo already runs.
- **Enrollment = appending to `rules-dat`'s `extras/self-vps.txt`.** Attractive because the list keeps
  exactly one writer. Rejected twice over: visitor egress addresses would land in the geoip `self-vps`
  code, so the router and phones would treat a stranger's network as "ours" (direct egress), and a
  dat rebuild plus R2 propagation is minutes — a grant that takes five minutes to work is a gate that
  looks broken.
- **A WAF `block` instead of a redirect.** One rule instead of one rule, no new phase. Rejected: at the
  five-rule ceiling it costs an existing rule, Free cannot customise the 403 body, and the first thing the
  user needs — where do I go to fix this — is the one thing a 403 cannot say.
- **Sliding TTL (renew on every visit).** Rejected on API shape (fact 7): the gate would write per
  request, and the Lists API is a one-pending-operation interface.
- **Enrollment implemented as an Authelia OIDC client.** Rejected on fact 5: the handler would own a
  session, a callback and CSRF state in exchange for an identity header the edge already supplies.
- **Per-host grants** (a person may enroll for one app only). The list is IP-level; expressing
  per-host trust needs a list per host, and Free has one.
- **Refusing `100.64.0.0/10`.** See D5.

## Consequences

- `native` stops being a synonym for "open to the internet". Two of its four members now have an edge
  gate; the class's own definition does not move, because the gate is not one a *client* answers — it is
  answered on the client's behalf, by a browser behind the same NAT.
- **A TV app learns about the gate only by failing.** Nothing in the flow can tell a Jellyfin client
  "enroll first"; the human reads "cannot connect" and has to know the page exists. This is the cost ADR-
  0020 measured for the class, and the gate does not remove it — it moves it to the first visit only.
- **A new internet-facing, pre-auth endpoint holds an `Account Filter Lists: Edit` token.** That is a
  wider permission than it needs and the API offers nothing narrower (the token can edit every list in
  the account). The blast radius is bounded by what the credential cannot do: it cannot read or write
  WAF rules, DNS, Access or the tunnel, and the worst case in its own scope is emptying `my_vps` — which
  moves this repo's own egress *behind* the gate rather than opening it. It is a SOPS secret in the app's
  own file, injected as env, per ADR-0011: no ambient `CLOUDFLARE_*` in any shell.
- **`rules-dat` ADR-0005's "one set, one source" is now a statement about the geoip projection only.**
  The Cloudflare list has two declared partitions with owners (D2); the geoip code keeps exactly one
  source and enrolled addresses must never reach it.
- **The TTL is the compensating control and it costs a re-login every seven days.** A client that stops
  being watched silently loses its grant at the expiry — the intended behaviour, and the one thing that
  makes "somebody else's IP" not permanent.
- **The zone's redirect phase becomes Terraform's.** Like `waf.tf` before it, an existing dashboard
  Redirect Rules entry point turns the first apply into an import, not a create.

## Migration order

The order is a contract in two places: the prefix rule must land **before** anything writes an `enroll:`
item (or the next reconcile deletes it), and the redirect rule must land **after** the enrollment page
answers (or the first visitor meets a dead end).

1. **`rules-dat`** — amend ADR-0005: the list is the union of two partitions, the geoip projection is one
   of them, and `extras` never carries a visitor address. No code.
2. **`mihomo-headless-worker`** — `planListItems` skips items whose comment starts `enroll:` (and deletes
   one when its address is in the declared set); `CONTEXT.md`'s 豁免名单 entry gains the partition
   sentence; a test pins the skip.
3. **`home-ops`, everything but the gate rule** — `scripts/gateclass.py` fourth column; the App Registry
   row for `enroll` (`edge: gated`) and `enroll: true` on `jellyfin`; the Authelia rule; `apps/enroll`
   (HelmRelease, HTTPRoute, SOPS secret, hourly prune CronJob); `terraform/cloudflare` gains
   `local.enrolled_hosts` and the new `enroll.tf`, whose rule is created disabled-or-absent until step 4.
4. **`home-ops`, the gate** — enable the redirect rule, then enroll the operator's own browser and one
   TV client from the LAN.
5. **The image repo** — the handler itself, built to `ghcr.io/2017fighting/enroll` and referenced by tag
   like every other self-built image here.

Before the first apply of step 3, check the zone for existing Redirect Rules: if the dashboard has any,
the entry point ruleset is imported first, exactly as `waf.tf`'s two dashboard rules were.

One more thing to verify there, because D1's expression depends on it: **list references in redirect
filters landed 2026-11-27** (changelog, "Use IP and ASN lists in response-side and other CDN rule
filters" — before that a `Single Redirect` could not name a list, which is why the community answer to
the same design was "write the CIDRs into the rule"). If the zone rejects `ip.src in $my_vps` in this
phase, the gate still works — it simply has no operator exemption, so the first apply redirects the
operator too, and D8's escape hatch (an SSH session to a VPS on that list, then edit and apply) becomes
the only way back in. That is a survivable first apply, not a good steady state: the operator's own
egress would then meet the gate on every request that is not already carrying an enrolled item.

## Amendment (2026-11-29): three facts the first apply measured

The decisions are unchanged; the apply taught three things that the plan could not, and each
one was load-bearing at the moment it landed.

1. **The phase's entry point already existed, and it was not empty.** It held one
   dashboard-written rule — `example.com/*` → `www.example.com/${1}`, 301, query preserved.
   Adopting a ruleset makes this root the owner of *every* rule in it, so declaring only the
   gate would have deleted that redirect. `enroll.tf` now declares it first, `ref` pinned to
   the id the API reports, **outside** the `enrolled_hosts` conditional — so the rollback
   (`rules = []`) removes the gate and leaves the apex redirect alone. Same shape as
   `waf.tf`'s two adopted rules, and the reason `terraform import` (not a create) was the
   first step: import id is `zones/<zone_id>/<ruleset_id>` in provider v5 — the bare
   `<zone_id>/<ruleset_id>` that v4 accepted fails with `invalid discriminator segment`.
2. **The edge token needed a fourth policy: `Zone → Dynamic URL Redirects: Edit`.** Not
   "Single redirect" (the name a docs issue reports), and not implied by `Zone WAF: Edit`.
   Without it `zones/<zone>/rulesets` and the WAF entry point answer `200` while
   `.../phases/http_request_dynamic_redirect/entrypoint` answers `request is not authorized`
   — a message that reads like a dead token and is really a missing *phase* permission.
3. **A redirect rule in a CDN phase cannot carry `logging`.** The provider's dry run during
   `plan` failed with `it can only be used with the skip action`; removing
   `logging = { enabled = true }` (which `waf.tf`'s rules do use) made the same plan valid.
   So the evidence that the gate fired is the `302` itself and the enrollment page's own
   record of who arrived — not a Security Events row. Accepted cost, not an oversight.

First apply, verified against the live zone through DoH (the LAN path answers from the Edge
VIP and never meets any of this):

    example.com           -> 301 https://www.example.com/          (the adopted rule, alive)
    enroll.example.com    -> 302 https://homelab.cloudflareaccess.com/.../access/login/...
                                                                  (Edge Gate first, as designed)
    jellyfin.example.com  -> 302 https://enroll.example.com/?next=jellyfin.example.com
                                                                  (the gate fires; bare host, no path)

`ip.src in $my_vps` was accepted in a redirect filter, which was the one capability nobody
could confirm before applying (D1's second pre-apply check). The escape hatch itself is
unproven from inside the house — an egress that *is* on that list has to be the one to show
the `302` not appearing.

### Amendment (2026-11-29, later the same day): the gate is PAUSED — the list does not resolve everywhere

The API accepted `ip.src in $my_vps` in the redirect filter (fact 4 above), and that is not the
same thing as *evaluating* it. Measured from the operator's own egress — an address that is on
`$my_vps` — the same rule gives opposite answers per PoP:

    SEA   (8/8 requests)  702 -> https://enroll.<zone>/?next=jellyfin.<zone>     (list treated as empty)
    LHR   (2/2 requests)  302 -> https://jellyfin.<zone>/web/                    (list resolved, exempt)

In SEA, `not ip.src in $my_vps` is therefore always true, so the gate fires for **everyone,
including clients that already enrolled** — and an enrolled client then loops: enroll writes the
address, the redirect sends it back, the address is still not exempt. That is an outage, not a
rough edge, so all five rows had their `enroll: true` commented out with a dated reason and the
set went empty (`rules = []`); the apex→www rule and the enrollment page stay.

`authelia` was excluded from the start for a different and permanent reason — see the loop guard
in the Gate Class tests: gating the IdP closes the login the enrollment page itself needs.

**Before re-enabling, run this from an egress that IS on `$my_vps`** (the operator's own, or any
VPS on the list). The verdict must read `allowed` on every PoP it prints, SEA included:

```bash
for i in $(seq 1 20); do
  out=$(curl -s --doh-url https://1.1.1.1/dns-query -D- -o /dev/null -m 15 \
        https://jellyfin.example.com/)
  colo=$(printf '%s' "$out" | awk -F- '/^cf-ray:/{print $NF}' | tr -d '\r')
  loc=$(printf '%s' "$out"  | awk -F': ' '/^location:/{print $2}' | tr -d '\r')
  case "$loc" in *enroll*) v=GATED ;; *) v=allowed ;; esac
  echo "$colo $v"
done | sort | uniq -c
```

Re-enable = uncomment one `enroll: true` per row and let `test_the_gate_is_paused_and_this_is_what_turning_it_back_on_changes`
fail into its new literal — that failure is the checkpoint, not an obstacle.

### Amendment (2026-11-29, third revision): the WAF phase is not reliable either — the gate is OFF

The previous amendment moved the gate to the WAF phase on the premise that `ip.src in $my_vps`
is reliable there. **That premise was wrong, and the evidence that produced it was
mis-attributed.** The geo-challenge skip has looked reliable for weeks because the operator's
proxied egress is a Hong Kong VPS and the challenge rule exempts `CN`/`HK`/`JP` by *country* — the
list was never the thing doing the work.

Measured with the block rule live (same client, same minute, `ip.src` ON the list):

    jellyfin   SEA 403        LHR 302 -> /web/
    ntfy       SEA 403        SJC 200

The blanket reading of that ("SEA does not evaluate list references") turned out to be **too
broad**, and the correction is worth keeping because it changes what to try next. The same
account-level list, read by a rule in the *same* WAF phase, is honoured on SEA:

    rule                                         phase            SEA result (listed US egress)
    list-canary        (redirect)                dynamic_redirect  NOT resolved (13/13 -> 302)
    block-unenrolled   (block)                   firewall_custom   NOT resolved (403 on listed IP)
    geo challenge      (`not ip.src in $my_vps`) firewall_custom   RESOLVED (no challenge, 10/10)
    `bypass-class-skip` (no list at all)         firewall_custom   n/a (host-only, works everywhere)

So the list itself reaches every PoP — it is account-level, and the geo rule proves a rule can read
it from SEA. What differs is *per rule*, and why is not something this repo can answer from
outside; it is exactly the kind of thing that has to be measured per candidate rather than
reasoned about. A block is also worse than the
redirect was: a redirect at least tells the browser where to go, while SEA answers `403` to
clients that are on the list — the operator included. It was reverted within minutes of applying
(`d488e50`), the fifth WAF slot and the standalone `$my_vps` skip were restored, and the gate is
off again.

**A canary, so "waiting" is measurable.** The redirect phase now carries one rule whose only job
is to ask that question with no blast radius: `list-probe.<zone>` and `not ip.src in $my_vps`,
redirecting to the enrollment page. From an egress that IS on the list, `302` means the PoP did
not resolve the list and `404` (the edge through the tunnel) means it did; `mise run enroll-canary`
prints the tally per PoP. It costs one of the ten redirect rules and nothing else, and it is the
gate's condition of return.

**What this leaves.** No allowlist-based Cloudflare gate can work today from a client that lands
on SEA, in any phase. The pieces that do not depend on that evaluation are all still in place and
still true: the enrollment page and its group check, the item shapes, the partition, the prune.
Enforcement is the one thing waiting. Two ways forward, and the choice is the ticket's, not this
amendment's: wait for the capability to reach SEA (the check in the previous amendment is the
test, and it must be run with a candidate rule live — apply, probe, revert if SEA fails, which is
exactly what happened twice today), or move enforcement in-cluster where `CF-Connecting-IP` is a
header this repo already trusts and Cloudflare's phase semantics cannot reach.

### Resolution (2026-11-29, same day): the "broken PoP" was a dual-stack ghost — the gate is ON

The two reversals above were chasing a ghost, and the ghost was this repo's own data:

**The home network has two egress addresses and only one of them was on the list.** The router's
own rules send every `*.example.com` name `direct` (`domain(geosite: self-homelab) -> direct` in
`/etc/honk/config.dae`), so a request from inside the house leaves from the **home WAN**, never
from a VPS — and the home WAN is dual-stack: `120.244.157.23` (on the list, `120.244.157.0/24`)
and a China Mobile PD prefix `2409:8a00:4812:5f90::/60` (**not** on the list). Anycast then sends
the two families to different PoPs — IPv4 to LHR/LAX/SJC, IPv6 to **SEA** — so the same curl in the
same minute answered `404` or `302` depending on which family the connection used, and the obvious
reading was "SEA is broken".

Every measurement that "proved" it had the same hole: the source was never pinned. Once it is,
the picture is boring:

    source 120.244.157.23 (listed)   v4   LHR/LAX/SJC   30/30  list resolved
    source 2409:8a00:…    (unlisted) v6   SEA            8/8   302  <- correct behaviour
    after adding 2409:8a00:4812:5f90::/60 to extras:v6   SEA          20/20  list resolved

So: the list reference works everywhere; the gate was right both times it was reverted for being
"broken"; and the fix was one line in `rules-dat/extras/self-vps.txt` (the `/60`, not one `/64` —
the LAN holds a `/60` PD, so any of sixteen prefixes can be the source). The gate is back in the
redirect phase, the five rows say `enroll: true`, and the canary stays as the alarm.

**Two rules for whoever probes this next**, both learned the hard way:

1. Pin the address family (`curl -4` / `curl -6`) *and* read the source back
   (`…/cdn-cgi/trace` prints `ip=` and `colo=` for that exact hostname). An unpinned dual-stack
   probe measures the network, not the rule.
2. A `/24` for the IPv4 CGNAT and nothing for IPv6 is the shape that produces a false alarm: the
   list and the traffic disagree about which family exists.
