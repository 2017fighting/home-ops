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
  curl "$fam" -s --doh-url https://1.1.1.1/dns-query https://authelia.example.com/cdn-cgi/trace |
    awk -F= '/^ip=|^colo=|^loc=/{printf "%s=%s ", $1, $2}'
  echo "   ← $fam"
done
```

`/cdn-cgi/trace` is answered by Cloudflare itself on any proxied hostname, so it needs no
origin. Two traps decide *which* hostname you ask:

- **A non-zone hostname measures a different path.** The router sends `*.example.com`
  `direct` (`domain(geosite: self-raenzo) -> direct`), and the port whitelist sends
  `www.cloudflare.com` through a VPS. A trace from `www.cloudflare.com` and a request to
  `jellyfin.example.com` are two different sources; never infer one from the other.
- **A hostname with a rule of its own answers before `trace` can.** `router-ssh.<zone>` is an
  SSH origin — it has no HTTP surface at all — and the two HTTP names left (`ntfy`,
  `flux-webhook`) are the ones whose rules exist to let a browserless client through. Use a
  name from a tailnet-less vantage, or accept that the trace comes back from the edge itself:
  after ADR-0051 there is no `authelia.<zone>` to borrow (it is DNS-only from outside).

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
