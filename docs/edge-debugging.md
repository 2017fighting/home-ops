# Edge debugging: a per-PoP difference is a hypothesis, not a finding

The Cloudflare edge is 300+ datacenters running software that rolls out **per PoP**, so
"it works from here, it fails there" is a real phenomenon — and it is also the easiest
wrong conclusion in this repo. On 2026-11-29 exactly that cost two reverts of a working
gate: the "failing PoP" was the one the home's **IPv6** path reaches, and the address on that
path had simply never been put on the list (ADR-0047's Resolution has the full post-mortem).

## Pin the source first, judge second

Two probes, in this order. The first one is the one people skip.

### 1. Who am I, to *this* hostname

```bash
# by family — a dual-stack client is TWO clients, and they can land on different PoPs
for fam in -4 -6; do
  curl "$fam" -s --doh-url https://1.1.1.1/dns-query https://flux-webhook.example.com/cdn-cgi/trace |
    awk -F= '/^ip=|^colo=|^loc=/{printf "%s=%s ", $1, $2}'
  echo "   ← $fam"
done
```

`/cdn-cgi/trace` is answered by Cloudflare itself on any proxied hostname, so it needs no
origin. Two traps decide *which* hostname you ask:

- **A non-zone hostname measures a different path.** The router sends `*.example.com`
  `direct` (`domain(geosite: self-homelab) -> direct`), and the port whitelist sends
  `www.cloudflare.com` through a VPS. A trace from `www.cloudflare.com` and a request to
  `jellyfin.example.com` are two different sources; never infer one from the other.
- **A hostname with a rule of its own answers before `trace` can.** `router-ssh.<zone>` is an
  SSH origin — it has no HTTP surface at all — and the HTTP names left are the ones whose rules
  exist to let a browserless client through (`flux-webhook` is the one that answers a plain
  request today; `ntfy`'s rule went with it, ADR-0074). Use a name from a tailnet-less vantage,
  or accept that the trace comes back from the edge itself: after ADR-0051 no DNS-only name
  is left to borrow (`authelia.<zone>` was the last one, and it does not exist at all since
  Casdoor/Authelia were retired on 2026-12-16).
- **A LAN resolver answers this zone, and that is not the edge you meant.** The cluster's own
  CoreDNS serves `*.example.com` from the routes, so `immich.<zone>` or `flux-webhook.<zone>`
  resolves to the **Edge VIP** (`192.168.9.64`) at a machine on the LAN: a plain `curl`/`openssl`
  then measures the LAN edge, reports the zone's `*.example.com` certificate, and looks exactly
  like a broken CDN name. Pin the public path with `--doh-url https://1.1.1.1/dns-query` (or
  `--resolve` at one address from the public chain). Measured 2026-12-03: the first probe of the
  SaaS shape did exactly this and blamed the zone certificate for a name whose own certificate is
  `CN=<name>.<zone>`.
- **An operator vantage is exempt by construction, so it cannot test the challenge.** Every VPS in
  `~/.ssh/config` is on `$my_vps`, which the zone WAF's skip rule exempts before the geo challenge
  is consulted: a request from San Jose and one from Tokyo answered `200` on a name and an origin
  that a stranger's US client might be challenged on. The tell was a probe to `fallback.<zone>`
  (proxied at `192.0.2.1`) **timing out on the origin** instead of answering `403
  cf-mitigated: challenge`. If the verdict needs an un-exempt source, find one — a same-zone
  guess from `$my_vps` is a measurement of `$my_vps`.

### 2. Does the rule behave, and at which PoP

There is no task for this any more: `mise run enroll-canary` retired with the Egress Gate
(ADR-0051). It asked the redirect phase whether a PoP resolved `$my_vps`, which mattered while
an un-enrolled egress was answered with a `302`; with three public names, the list only feeds
the zone WAF's `skip` rule (`waf.tf`), so the observable is different — a challenge on a name
that should be exempt:

```bash
# from a vantage outside CN/HK/JP: expect the origin's answer, never `403 cf-mitigated: challenge`
curl -s -o /dev/null -D - -H 'User-Agent: GitHub-Hookshot/x' \
  https://flux-webhook.example.com/ | head -1
```

Read it with the address beside it (`step 1`): a `403` from an address that IS on `$my_vps`
is the rule broken; the same `403` from an address that is NOT on it is the rule working. That
is the whole discipline in one sentence: **the verdict only means something next to the source
that produced it.**

## When a check disagrees with the platform

Before that becomes a decision — a revert, an ADR amendment, a ticket — show three things:
the address family, the source address as Cloudflare saw it, and whether that address is on
the list. Two of the three is how a ghost gets written down as a fact.
