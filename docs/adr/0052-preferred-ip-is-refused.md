# 优选 is refused: a same-zone custom hostname is not served from a DNS-only record

Status: Accepted (2026-12-03) — a **refusal**, recorded after the change was implemented, applied
and measured. It does not amend ADR-0051 (the three-name public surface and the proxied CNAME per
name both stand as they are); it closes the question that ADR-0051 D3 left implicit, i.e. whether
a published name may resolve through a community edge list instead of the tunnel.

## The problem

ADR-0051 D3 made DNS the enforcement: a published name is a **proxied** CNAME at
`<tunnel-id>.cfargotunnel.com`, so Cloudflare decides which edge the client lands on. For a client
in mainland China that edge is often not the fastest one reachable, which is why the community
maintains lists of faster Cloudflare IPs (`cloudflare.182682.xyz`, `saas.sin.fan`) — the 優選
("preferred IP") practice. One published name has a client that can be in China with no tailnet in
the path (`ntfy`, ADR-0042, class `native`), so the question was whether that name could use one.

The mechanism appears to be: make the name's record **DNS-only** (a grey CNAME at the community
list), so the client's resolver — not Cloudflare — picks the edge; and keep the name answering
from this zone with a **Cloudflare for SaaS custom hostname**, which the docs rank above the zone's
own record. The docs support a custom hostname that is a subdomain of the zone itself (only the
apex is refused), which is what makes a single-domain version look possible.

## What was built and measured (2026-12-03)

Built end to end: a `preferred:` row field, `dns_record.public` with two attribute shapes (one
record, `content`/`proxied` switched in place — a second record collides with it at the API),
`terraform/cloudflare/saas.tf` with the custom hostname, a fallback origin `saas-origin.<zone>`
and its WAF skip, and a cutover in two applies. Three measurements, in order:

1. **The custom hostname activates but the certificate does not validate.** With
   `ssl.method = "txt"`, `status` goes `active` within seconds while `ssl.status` sits at
   `pending_validation`; the CA is `ssl_com` and it does **not** complete over HTTP — the two
   `_acme-challenge` TXT values from `ssl.validation_records` had to be placed by hand before the
   certificate issued. So this shape needs a manual DCV step every time a hostname is created or
   that certificate is reordered.
2. **With the certificate `active` and the record DNS-only, the edge refuses the name.**
   `curl https://ntfy.<zone>/v1/health` answered `403` with the page title *"DNS points to
   prohibited IP"* — Cloudflare **error 1000**, i.e. the request reached a Cloudflare IP for a
   hostname the edge does not attribute to the custom hostname.
3. **It is not a stale-state artifact.** A *fresh* name (`ntfy-s.<zone>`) was created
   hostname-first, its grey CNAME added after, its certificate validated to `ssl.status: active` —
   and it answered the same `403 / error 1000`. The zone's own DNS record wins for a hostname
   inside the SaaS zone, which is the *Certificate and hostname priority* page's "zone
   specificity" clause, and a grey record is exactly "not proxied" — the two facts together are
   the error.

Restoring the name (proxied CNAME at the tunnel) returned `200 {"healthy":true,"role":"active"}`
from a vantage outside the LAN, so the rollback is verified, not assumed. Every 優選 object was
then deleted: the custom hostnames, the fallback origin, `saas-origin.<zone>` and the
`_acme-challenge`/`_cf-custom-hostname` TXT records.

## The decision

**D1 — `ntfy` (and every other published name) stays a PROXIED CNAME at the tunnel.** No
`preferred` row field, no `saas.tf`, no fallback origin, no DCV records. The three-name surface,
the ingress, the WAF skip and ADR-0042's `base-url` are exactly what ADR-0051 left.

**D2 — The refusal is about the SHAPE, not the idea.** The measured blocker is "a custom hostname
whose hostname lives in the zone providing it, resolved through a DNS-only record". The
two-domain shape the practice guides actually use — the final name in a zone that is **not** on
this account, CNAME'd at the 優選 list, with this zone as the SaaS provider — was never tested
here and is not refuted.

**D3 — What would reopen this is one of two things**, and both are outside today's constraints:
a second domain whose zone is not on this Cloudflare account (the two-domain shape), or evidence
that Cloudflare has changed the same-zone precedence. Until then a re-attempt starts from this
ADR's measurements rather than from a blog post's screenshot.

## Consequences

- **The public path from mainland China is whatever Cloudflare's anycast gives it.** Nothing in
  this repo can improve that without the second domain; the honest options left are a different
  transport (refused in ADR-0051 facts 2–3) or accepting it.
- **The two operational facts stay useful** for anyone who does try the two-domain shape:
  `ownership_verification` is a create-time attribute that the API nulls once the hostname
  activates (so it cannot back a Terraform-managed TXT record), and `ssl_com` needs TXT DCV (so
  "HTTP DCV is automatic" is only true for a CA that supports it).
- **No infrastructure drifted.** `terraform plan` on the edge root reports no changes, the zone
  holds the same records it did before the work, and `ntfy` serves 200 from outside the LAN. The
  commit that added the feature still exists on `cf-fastip`; the revert that removed it is the
  record of what was tried.

## Considered options

- **Same-zone single-domain 優選** (the practice guides' `s.<zone>` + `s-s.<zone>` tip). Built and
  measured; refused on measurement 2 and 3.
- **A second name in the same zone** (`ntfy-s.<zone>`) to avoid touching `base-url` (ADR-0042).
  Measured — same `403 / error 1000` — so the same-zone wall is not about one name's history.
- **A Worker route in front of the name**, the practice guide's other method. Not tested: it
  needs the name's record DNS-only as well, so it inherits the same 1000. Re-testing it would be
  a new measurement, not a new argument.
- **A second domain as the SaaS provider** (the conventional two-domain shape). Viable and
  refused only on cost: it needs a domain this operator does not have, and the benefit lands on
  one client whose usual path through the tailnet skips Cloudflare entirely.
- **Do nothing.** Chosen.
