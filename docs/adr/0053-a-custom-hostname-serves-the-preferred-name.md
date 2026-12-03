# A custom hostname with a pinned origin is what serves the preferred name, not a Worker

Status: Accepted (2026-12-03, evening). **Supersedes ADR-0052 D2–D4** — accepted the same day, and
refuted within hours by one field that ADR did not have. Keeps ADR-0052 D1 whole (`preferred:` is
the switch, and every preferred name resolves through the one `cdn.<zone>` hop). Amends nothing
else: ADR-0051's allowlist, the three public names, the WAF's two block rules and the one Access
application are untouched.

## The problem

ADR-0052 built four shapes and concluded that a Worker route was the only thing that makes a
DNS-only published name answerable — the SaaS shape it also built answered `1000` and could not
fetch a tunnel origin at all (`530 / 1016`). It kept the derivation (`origin-<label>.<zone>`, the
ingress rule rewriting `Host` back, the `preferred:` row field) because that half was right; it
retired the SaaS layer because that half was not.

It was not: the SaaS half was missing `custom_origin_server`. With the custom hostname's origin
pinned to the same derived name the Worker was fetching, the shape serves — and it is one
Cloudflare hop shorter, with a certificate of its own.

## What was measured (2026-12-03, evening)

1. **The fifth shape, and it serves.** Custom hostname `ntfy.<zone>` (`status: active`, ssl
   `dv`/`txt`, CA `ssl_com`) with `custom_origin_server = origin-ntfy.<zone>`, on the same DNS
   chain ADR-0052 built (`ntfy.<zone>` grey → `cdn.<zone>` grey → `cloudflare.182682.xyz`):
   `200` from the app, certificate `CN=ntfy.example.com` issued by *SSL Corporation / Cloudflare
   TLS Issuing ECC CA 4* — the custom hostname's own certificate, not the zone's.
2. **The probe has to be pinned, and the first one was not.** From this machine `ntfy.<zone>`
   resolves through the cluster's own CoreDNS to the **Edge VIP** (`192.168.9.64`), so a plain
   `curl`/`openssl` measures the LAN edge and reports the zone's `*.example.com` certificate —
   which is exactly what the first measurement here said before `--doh-url` was added. The public
   chain is only reachable with a pinned resolver (`curl --doh-url https://1.1.1.1/dns-query`) or
   a `--resolve` at a list address. Same discipline as `docs/edge-debugging.md`, one name deeper.
3. **The fallback origin is a prerequisite, not a route.** The SaaS zone will not activate a
   custom hostname until a fallback origin is set, and will not set one that is not a proxied
   record in the zone. Pointed at `fallback.<zone>` (proxied `A 192.0.2.1` — TEST-NET-1), it is
   `active` and nothing else changes: no preferred name ever uses it, because each pins its own
   origin.
4. **No human has to touch DNS.** For a custom hostname inside the SaaS zone, Cloudflare writes
   the ownership `TXT` itself (`_cf-custom-hostname.ntfy.<zone>`, no comment, not in Terraform) and
   no `_acme-challenge` record was needed — the hand-placed TXT values ADR-0052's fact 2 needed
   belonged to the shape that also lacked `custom_origin_server`.
5. **What could not be measured.** Whether the origin name needs the WAF skip (D5). Both foreign
   vantages available (San Jose, Tokyo) are on `$my_vps`, so the zone's `skip` rule exempts them
   and the probe cannot tell a challenge from a pass — a `fallback.<zone>` request from the same
   host timed out on `192.0.2.1` instead of answering `403 cf-mitigated`, which is the tell that
   the source was exempt. On this machine the CN source is exempt by country. So D5 is defence
   against a plausible failure, not a measurement of one.
6. **The plan, after importing the three live objects**: `0 to add, 4 to change, 0 to destroy`,
   and all four changes are prose — three DNS `comment`s and the WAF skip set. That is the check
   that this shape is declared and not a dashboard leftover.

## The decision

**D1 — carried over from ADR-0052, unchanged.** `preferred: true` is a row field, legal only with
`public: true`; every preferred name resolves through the shared `cdn.<zone>` hop, whose target is
`var.preferred_cname`.

**D2 — The serving half is a Cloudflare for SaaS custom hostname, and `custom_origin_server` is
the decision.** `saas.tf` declares one `cloudflare_custom_hostname` per preferred name
(`for_each = local.preferred_hosts`) whose `custom_origin_server` is
`local.preferred_origin_hosts[each.key]` — a reference, never a literal, because that map is also
what the tunnel ingress rule and the WAF skip read. Without this field the identical shape is
`1000`/`1016`; with it, the origin fetch is an ordinary request to a proxied record in this zone
and the tunnel serves it.

**D3 — The derived origin name, and the `Host` rewrite, stay exactly as ADR-0052 D3 built them.**
`origin-<first-label>.<zone>`, a proxied CNAME at the tunnel, with an ingress rule whose
`http_host_header` is the public name — so the existing HTTPRoute serves the traffic with no second
route and no rename (ADR-0042's `base-url` on ntfy's iOS clients is untouched). The Worker used the
same name; only the consumer changed.

**D4 — The fallback origin is a required field declared as one, not as a route.**
`local.preferred_fallback` (`fallback.<zone>`) with a proxied `A 192.0.2.1` and a
`cloudflare_custom_hostname_fallback_origin`. TEST-NET-1 on purpose: a request that ever reaches
this name — one would, only if a future custom hostname forgot `custom_origin_server` — fails
visibly instead of quietly serving whatever a real origin would. Every half is derived from
`length(local.preferred_hosts) > 0`, so the SaaS layer appears and disappears with the rows.

**D5 — The 優選 origin names join the zone WAF's skip set.** They are not a second door: every
request to a preferred name is fetched *from* `origin-<name>.<zone>` on behalf of the person who
made it, so a Managed Challenge there is answered to their client, which cannot solve one.
ADR-0052's consequences already claimed this ("carries the same gate as the name it mirrors") and
the file never did it. Unmeasured (fact 5), cheap, and it fails in the loud direction: a hostname
skip that rots stops exempting.

**D6 — The Worker retires.** `worker.tf`/`worker.js` are deleted and the two state entries drop
(the script was already gone from the account, so the refresh pruned them with no API call). The
root's token no longer needs `Account → Workers Scripts` or `Zone → Workers Routes`, and does need
`Zone → SSL and Certificates: Edit` for D2 — the scopes ADR-0052 D4 added were for the half that
went away.

## Consequences

- **The request path loses a hop.** client → the preferred Cloudflare edge → the custom hostname
  (TLS terminated, `custom_origin_server` resolved) → `origin-<name>.<zone>` (proxied, same zone) →
  tunnel → Envoy → the app. The Worker's `fetch` and its free-plan quota (100,000 requests/day) are
  gone from the path, and there is no script to keep in sync with the row.
- **The name has a certificate of its own** (`CN=ntfy.<zone>`, SSL Corporation), so the zone's
  universal certificate and its TLS floor no longer decide what a 優選 client sees.
- **`origin-<name>.<zone>` is still a real published name** — proxied, same app, same gate, called
  by nothing but Cloudflare. Nothing advertises it, and the WAF skip now exempts it too.
- **`custom_origin_sni` is deliberately unset**: Cloudflare then sends the custom origin server
  name as SNI, which is the tunnel's own contract (`origin_server_name = edge.<zone>` lives on the
  ingress rule, not here).
- **The DCV record is Cloudflare's**, not the repo's — `_cf-custom-hostname.<name>.<zone>` appears
  in the zone with no comment and no Terraform owner. Do not add it: the API nulls
  `ownership_verification` once a hostname activates, so a declared copy is a permanent plan diff,
  and a re-created hostname gets a *new* token that the declared value would break.
- **The rollback is the row.** Drop `preferred: true` and apply: the custom hostname, the fallback
  origin, the fallback record, the origin record, its ingress rule and its skip entry all go
  (`for_each`/`count` over an empty set). Destroying the custom hostname does not depend on any of
  them, so the order Terraform picks is safe.
- **Deploying the declaration was three imports** — `cloudflare_custom_hostname`, the fallback
  origin (zone id) and the fallback DNS record (`zone/record-id`) — against objects the dashboard
  had created earlier the same day. Nothing else about the apply was novel.

## Considered options

- **The Worker (ADR-0052 D2–D4).** It worked and it is one Cloudflare hop longer, with no
  certificate of its own and a script in the request path; it also needed the Workers scopes. It is
  recorded in ADR-0052 with its four measurements, which is where a future reader should go before
  proposing it again.
- **A second domain as the SaaS provider** (the conventional two-zone shape). Viable and still
  unrefuted; it needs a domain the operator does not have, and with `custom_origin_server` the
  same-zone shape does the job.
- **The fallback origin as the origin** (point it at the tunnel and set no `custom_origin_server`).
  ADR-0052 measured this: `530 / 1016`, because a Tunnel-backed origin resolves to Cloudflare's own
  anycast addresses.
- **Leaving the SaaS layer out of Terraform** (it was dashboard-created, and `terraform plan`
  reported nothing about it for half a day). Refused: the whole point of this root is that drift
  shows up in a plan, and ADR-0052 D4 already paid the import cost once for the Worker.
- **A dummy fallback origin that resolves nowhere** (no record at all). Refused by the platform:
  the fallback origin must be a proxied record in the zone before it activates. TEST-NET-1 is the
  nearest thing to "declared but unroutable" (D4).
