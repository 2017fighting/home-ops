# A client certificate is the third door: `mtls` on the row, enforced above the WAF skip

Status: Accepted (2026-12-08). Amends [ADR-0051](0051-public-edge-is-an-allowlist.md) — the public
surface grows from three names to five, and one sentence of its Consequences ("a TV cannot join a
tailnet") is corrected below — and reads [ADR-0041](0041-access-log-geo-enrichment.md) (the
measurement the zone WAF's two `block` rules answered), [ADR-0042](0042-ntfy-ios-push-via-upstream-relay.md)
(`ntfy`'s `base-url`, untouched), [ADR-0052](0052-one-name-resolves-through-a-community-edge.md) /
[ADR-0053](0053-a-custom-hostname-serves-the-preferred-name.md) (the 優選 hop, which does not escape
D5's limit) and [ADR-0056](0056-the-edge-terminates-tls13-only.md) (the edge's TLS floor is unchanged:
this certificate is verified at Cloudflare, never at Envoy).

## The problem

ADR-0051 took the zone off the internet and named what that cost: `vaultwarden` needs the tailnet on
any device that opens the password manager, `immich`'s share links stop working for anyone without
one, and a TV cannot join a tailnet at all. The trade was deliberate — 9,169 internet requests in
three days against a cluster whose operator uses four names — and the operator has now asked the
obvious follow-up: **Cloudflare supports mTLS, so can one of those names come back out, without
coming back to the scanners?**

The answer is yes, for exactly the clients that can hold a client certificate — which is neither of
the two classes ADR-0051 kept publishing, and not the TV. So the thing built here is not "mTLS on the
public edge". It is a third door beside **Ext Auth** and **Cloudflare Access**: a name may be
published *and* reachable only by clients presenting a certificate signed by the zone's CA, and the
row says so in one field.

## The facts that decide the shape

**1. "Cloudflare mTLS" names two products with different plans and different shapes.**

| | Zone-level mTLS (`SSL/TLS › Client certificates`) | Access mTLS (`Zero Trust › Service credentials`) |
| --- | --- | --- |
| Availability | every plan — but only the Cloudflare-managed CA; a CA you upload (BYOCA) needs Enterprise | "Enterprise and pay-as-you-go Zero Trust plans. It is **not included in the Free plan**" |
| Enforcement | `enable mTLS` per hostname, then a WAF custom rule on `cf.tls_client_auth.cert_verified`; uploading a CA alone blocks nobody | an Access application plus a policy using the `Valid Certificate` / `Common Name` selector |
| Quota | 100 active client certificates per zone on Free/Pro/Business, and no increase | — |

**2. Only some clients can present one.** Read from the projects' own docs and release notes on
2026-12-08 — not measured on a device here, which is what the first device install is for:

| name (class) | client | client certificate |
| --- | --- | --- |
| `vaultwarden` (`native`) | Bitwarden iOS / Android | **yes** — iOS 2026.4.1, Android 2025.2.0, self-hosted, imported as p12 in-app |
| `vaultwarden` | browser (Chrome/Edge), desktop app | partial — browsers read the OS/NSS store; the Windows desktop app has no in-app option, Firefox had an extension bug (#7077), the macOS Safari plugin has a broken report |
| `immich` (`native`) | Immich mobile (iOS/Android) | **yes, experimental** — `SSL client certificate [EXPERIMENTAL]`, p12/pfx, importable only before login |
| `immich` | immich web | yes (browser store) |
| `jellyfin` (`native`) | Android TV / iOS / web | **no** — `jellyfin-androidtv#4690` closed in favour of `jellyfin-meta#96`, unimplemented |
| `magpie` (`native`) | browser + `curl` on `/v1` | yes (browser store / `--cert`) |
| `ntfy` (`native`, published) | ntfy **iOS** | **no** — the app's certificate section is `_Supported on: Android_` |
| `flux-webhook` (`machine`, published) | GitHub webhook | no — GitHub cannot present one; the credential stays the Receiver's HMAC token |
| `router-ssh` (rowless) | `cloudflared access ssh` | no — the CLI's machine path is a service token (`--service-token-id/secret`), not a certificate |
| `authelia` (`native`) | browser | yes but circular — it is the SSO provider, so a certificate in front of it is a bypass of itself |

That table is the whole decision: **the three names ADR-0051 publishes cannot use this door** (two
of their clients cannot present a certificate at all, and the third is GitHub), and the apps that can
are `vaultwarden` and `immich` — the two ADR-0051 named as its price.

**3. A published name inherits the Free plan's request-body cap.** Cloudflare rejects a proxied
request body over the plan's limit with `413`: Free and Pro 100 MB, Business 200 MB, Enterprise up to
5 GB ("use smaller, separate requests … change your DNS record to DNS-only, or upgrade"). A third
party measured the exact threshold at 104,857,600 bytes passing and 104,857,601 failing. Immich's
mobile client uploads whole files; reports of 413 on long videos are on the record. The 優選 hop does
not escape this — a `preferred:` name is still served by Cloudflare, just by a different edge.

**4. The chain is declarable.** Provider v5.18 added `cloudflare_client_certificate` (`csr` +
`validity_days`, with `expires_on`/`status` readable) and v5.19 added
`cloudflare_certificate_authorities_hostname_associations` (`hostnames`, defaulting to the managed
CA) — so the association set is a derivation, not a dashboard click, and the only secret is the
private key that never leaves the device.

**5. The zone WAF is at the Free ceiling** (5 custom rules, ADR-0047 fact 1). A sixth rule is a plan
upgrade unless one retires.

**6. Enforcement is fail-open.** A hostname association alone blocks nobody, and the `block` rule is
what refuses: delete it, or let a certificate expire unrevoked, and the name answers the internet
with nothing but the app's own login in front of it. Every design decision about this door has to
assume that failure mode, because it is silent.
## Decisions

**D1 — `mtls: true` is a row field, and it is legal only on a `native` row that also says
`public: true`.** Same shape as `public` after ADR-0051: a permission ON the row, not a fifth **Gate
Class**. The class keeps its one remaining meaning (where **Ext Auth** places the name); `mtls` adds
nothing to that column and does not touch `apps/authelia/configmap.yaml`. It is refused on
`gated`/`sso` rows for the reason ADR-0051 refused `public` there — a browser-shaped name's problem
is not a missing credential, and a certificate in front of a name whose users are browsers is a
support burden (see fact 2's Firefox/Safari row), not a gate.

**D2 — Zone-level mTLS with Cloudflare's managed CA. Not Access mTLS.** Access mTLS is the better
product for a *person-shaped* door (per-application policy, `Common Name` selector, revocation-aware
selectors) and it is unavailable here on two counts: the plan (fact 1) and the client set (its
selectors gate the same clients that cannot present a certificate). Buying the plan to unlock a
policy language that addresses nobody would be the most expensive way to not answer this question.

**D3 — The row field derives FIVE surfaces, and order is load-bearing.** `public` keeps its three
(tunnel ingress, DNS record, WAF skip); `mtls` adds the hostname association and one `block` rule:

```hcl
(not cf.tls_client_auth.cert_verified
  or not (cf.tls_client_auth.cert_fingerprint_sha256 in { <issued here> }))
and http.host in { … }                                     # every `mtls` name
```

which **must be ordered above** `bypass-class-skip`: that rule is a `skip` with `ruleset =
"current"`, which ends evaluation of the phase for the hosts it matches, so a certificate rule below
it never runs for any published name (the same ordering trap `waf.tf` already documents for the two
scanner blocks). The `mtls` names stay in the skip as well, because a Bitwarden or Immich client
cannot solve a terminal **Managed Challenge** either.

**The identity pinned is the issued certificates' SHA-256, not the CA's.** The mTLS docs recommend
`cf.tls_client_auth.cert_issuer_ski` ("any certificate this CA signed"), and that is the cheaper
thing to write — but the CAs it would accept are an **account-level** set the dashboard can widen
with no diff in this repo, so the pin would hold against the internet and not against the account.
`cert_fingerprint_sha256` says "these devices" instead, and — the part that decided it — the set is
**derivable**: `cloudflare_client_certificate.device[*].fingerprint_sha256` is an attribute of the
resources that issued them, so the rule has no hand-written value, no value to read off a
certificate after the fact, and no bootstrap ordering to get wrong. The `cert_verified` disjunct is
not redundant with it: before the first device enrols there are no fingerprints and `in {}` is not
a valid expression, so the guard collapses to `not cert_verified` — fail-closed in the window where
nobody could be verified anyway.

The consequence worth naming: **revocation is a `git` operation as much as an API one.** Deleting a
device's CSR drops its fingerprint at the next apply, which is what "these devices" means; the
certificate itself should still be revoked in the dashboard, because the API keeps it active (and
its quota slot) until it is.

**D4 — The private key never enters the repo; the CSR does.** Each device gets its own keypair
generated on the device, and `terraform/cloudflare/client-certs/<device>.csr` is the committed
artifact (`cloudflare_client_certificate.csr`); the certificate that comes back is public too, so
nothing secret enters git or state. `validity_days = 3650`, so the expiry is a decade away and still
visible in a plan. Losing a device is a revocation (which frees its quota slot immediately); the
procedure belongs in `docs/agents/commands.md` beside the other rotation procedures, the way the
sops-age key does.

**D5 — First consumers: `vaultwarden` and `immich`. `immich` accepts fact 3's 413.** Vaultwarden is
the clean case (its clients cap mobile Sends at 100 MB themselves, and the server's hard single-file
limit is 525 MiB, so only a browser upload of a >100 MiB attachment can meet the edge's cap).
Immich is the case where this record knowingly buys an incomplete app: photos and short clips work,
long videos fail with a 413 the client shows as a stalled upload, and share links to people without
a certificate still do not work. The alternative — leaving it tailnet-only, where there is no cap —
was considered and rejected by the operator in favour of reachability; this is that preference
written down, not an oversight.

**D6 — The zone WAF's two scanner blocks retire, so the ceiling is four of five.** `probe-paths`
(`/.env` family and friends) and `block-hostile-asn` (AS135377) were written on 2026-11-27, against
ADR-0041's measurement of a *published zone* — thirty names answering anyone. That world is gone
(ADR-0051) and this record shrinks it to five names, two of which are certificate-gated. Keeping
them would have cost the sixth rule or a plan upgrade; deleting them costs a defence whose subject
(the scanner-visible name) is the thing that went away. What does NOT retire: the geo
`managed_challenge`, the `$my_vps` skip and the derived public-name skip.

**D7 — Fail-open is guarded twice, and the cutover puts DNS last.** Offline, `public_surface`
(`scripts/checks/gate.py`) grows a rule: a row that says `mtls: true` must have its hostname in the
association set, its hostname in the `block` rule, and that rule above the skip. **The cutover's
ordering is a graph edge, not a runbook step**: `cloudflare_dns_record.public` carries a
`depends_on` on the ruleset and the association, and the ruleset already depends on the certificates
its fingerprint set is read from, so one apply creates certificates → association → rule → records
and no record exists before the gate that refuses it. (The `manage_dns` variable looks like the
switch for "publish later" and is the opposite: `false` empties the `for_each` and destroys every
public record, the three of ADR-0051 included.) Online, a probe from
outside `$my_vps` fetches each `mtls` name with no certificate and expects a refusal, not the app —
a probe from an exempted address proves nothing, which is ADR-0047's lesson. The ordering is enforced where it cannot be skipped — in the dependency graph — because the reverse
order would publish a name that is not yet gated, the exact window this door exists to close.

## Consequences

- **The public surface is five names**: `flux-webhook`, `ntfy`, `router-ssh`, `vaultwarden`,
  `immich`. Two are certificate-gated; `ntfy`'s iOS client and GitHub's webhook keep their app-level
  credentials because no certificate is possible for them.
- **The tailnet is no longer the only way into the password manager or the photos.** That is the
  point, and it is also the regression this door must carry: a leaked device now leaks a certificate
  that works from anywhere until it is revoked, where before it leaked a tailnet key that worked from
  anywhere until it was revoked. The gate is not stricter than the tailnet — it is a *different*
  boundary, chosen because the clients cannot join one.
- **Vaultwarden's browser path has known jagged edges** (fact 2): Chrome/Edge with the identity in
  the OS store works, the Windows desktop app has no in-app certificate option, Firefox's extension
  has a history, and the macOS Safari plugin has a broken report. A fresh laptop is served by the web
  vault in a Chromium browser; that is the documented path, not a promise that every client works.
- **The 100 MiB cap is now a documented property of two more names.** It applies to `ntfy`
  attachments today and to Immich uploads from this change on. A future "just upgrade the plan" for
  it should read fact 3 first: Free and Pro are the same 100 MB.
- **ADR-0051's "a TV cannot join a tailnet" is wrong, and the corrected fact changes nothing about
  `jellyfin`.** Tailscale ships clients for Android TV (Android 8+) and Apple TV (tvOS 17+), so the
  sentence should have read "a TV's *Jellyfin client* cannot present a certificate, and the TV's
  tailnet story is a separate question". What keeps `jellyfin` out is fact 2's last row: every
  official Jellyfin client lacks certificate support, so publishing it would put the app's own login
  alone in front of a name the internet can resolve — the shape ADR-0051 retired.
- **`preferred:` and `mtls:` do not compose for a future name**: the 優選 hop changes which edge
  serves the name, not whether Cloudflare is in front of it, so a `preferred: true` + `mtls: true`
  row would still be certificate-gated and would still be capped. That combination is possible and
  pointless; if a row ever wants both, this is the paragraph to argue with.

## Considered options

- **Access mTLS** — rejected on D2 (plan, and a policy language aimed at the clients that cannot
  present certificates). Worth revisiting only for a person-shaped name, which is not what this
  problem is.
- **Zone-level mTLS on the three existing public names** — impossible on fact 2, not on cost: no
  client of `flux-webhook` or `ntfy` can present a certificate, and `cloudflared access ssh`'s
  machine path is a service token.
- **Validate the certificate in-cluster at Envoy** (`ClientTrafficPolicy` / a `SecurityPolicy`) —
  impossible, and worth writing down because it looks possible. The TLS handshake ends at
  Cloudflare; the client certificate never reaches the edge, and the only thing that could is a
  header, which is a weaker decision made later than the WAF's, after the request has already been
  carried through the tunnel.
- **Cloudflare Access service tokens for `vaultwarden`** — rejected: a Bitwarden client cannot send
  `CF-Access-Client-Id`/`-Secret`, so the credential would gate only the web vault and leave every
  mobile client out (the `native` problem, restated).
- **Upgrade the plan for Immich's large uploads** — the next step above Free is Pro, which is also
  100 MB; the step that buys 200 MB is Business and the useful one is Enterprise. The wrong purchase
  for a photo app on a home line, and it buys nothing this ADR needs.
- **Publish `jellyfin` behind its own login** — rejected: an app login with no second gate on a
  resolvable name is precisely what ADR-0051 measured and removed; and the TV's own tailnet path
  exists, which makes this the wrong question to answer by publishing.
