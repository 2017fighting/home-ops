# Central Mail Relay: one maddy for all outbound app mail

Status: Accepted (2026-09-10)

Five apps (authelia, gitea, multica, outline, vaultwarden) each carried a complete smarthost config — host, TLS dialect, per-app credential plumbing — pointing at the same upstream, `smtp.qiye.aliyun.com`, all authenticating as `noreply@example.com`. The same qiye password lived as **five SOPS copies** (authelia `AUTHELIA_NOTIFIER_SMTP_PASSWORD`, gitea `GITEA__mailer__PASSWD`, three `SMTP_PASSWORD` keys); rotation meant five coordinated edits, and each app spoke a different TLS-flag dialect that had to be maintained independently.

Two load-bearing facts were **probed live against qiye** (2026-09-10, real submissions with the repo-held credential, before any code was written):

1. **Header From is free within the domain**: envelope `noreply@` + header `From: gitea@example.com` → delivered. Per-app From addresses need **zero** additional mailboxes or credentials.
2. **Envelope sender must equal the authenticated account**: envelope `gitea@` under `noreply@` auth → 503 at DATA. Apps set envelope = header From, so a relay must rewrite the envelope.

## Considered Options

- **Per-app direct smarthost config (status quo)** — rejected: N credential copies, N-copy rotation, N TLS dialects; the exact sprawl the Role-Password Mirror already retired for DB passwords.
- **Central relay with per-app upstream accounts** — rejected: probe fact #1 makes extra accounts pointless; the relay exists to consolidate the credential, not to multiply it.
- **Central relay, single credential, envelope rewrite (chosen)** — maddy rewrites every envelope sender to `noreply@` and passes header From through; apps submit plaintext/unauthenticated in-cluster.
- **Direct MX delivery from the cluster** — rejected: residential egress, no rDNS; recipient-side spam treatment by construction.

## Decision and key facts

- **maddy 0.9.5** (upstream latest at deploy time) as `apps/smtp-relay`: own namespace, App Registry row (profile `proxy` — the same egress path the five apps already used successfully), 2 replicas, **ClusterIP-only** (no LB, no Cluster DNS name — cluster-internal by scope).
- **In-cluster contract**: `smtp-relay.smtp-relay.svc:25`, plaintext, unauthenticated — a deliberate trust decision for a single-tenant cluster; **no NetworkPolicy** (any workload can send; revisit only if untrusted namespaces ever land).
- **Envelope rewrite**: `modify { replace_sender regexp "(.+)" "noreply@example.com" }` in `default_source`. Header From untouched → per-app addresses (`gitea@`, `authelia@`, `vaultwarden@`, `outline@`, `multica@example.com`). These have **no qiye mailboxes behind them** — replies bounce (accepted, noreply semantics; a real inbox can be created in the qiye admin later without touching the relay).
- **Upstream**: `targets tls://smtp.qiye.aliyun.com:465` (implicit TLS) + **`starttls off` — required**. maddy 0.9 defaults `starttls` to true and still checks the STARTTLS extension on `tls://` endpoints; qiye never advertises STARTTLS after the SMTPS handshake, so every delivery failed with `TLS required but unsupported by downstream` (caught by the live e2e probe on deploy day; the reference config this deployment started from carries the same latent bug via `attempt_starttls yes`).
- **Queue on emptyDir**: mail queued while qiye is down is lost if its pod is deleted in that same window (rollout/drain) — accepted for notification mail. 2 replicas smooth rollouts. An NFS-backed durable queue was considered and rejected: a mail queue on NFS fsync semantics is a worse failure mode than a rare lost notification.
- **Single credential**: `smtp-relay-secret` (SOPS) is the only place the qiye password exists. Rotation = one `sops edit` + reloader rollout; consumers are unaffected.
- **Consumer switches verified from upstream sources** (not guessed): authelia `disable_starttls: true` (maps to `gomail.NoTLS`), gitea `PROTOCOL = smtp`, multica `SMTP_TLS` removed (its STARTTLS is opportunistic — absent advertisement means plaintext), outline `SMTP_SECURE=false` + `SMTP_DISABLE_STARTTLS=true`, vaultwarden `SMTP_SECURITY=off`. Registry rows carry the `smtp-relay` dep.
- **E2E proof**: submission through `svc:25` with envelope+header `gitea@` → `delivered {attempt:1}`; envelope rewrite confirmed in maddy logs.

## Consequences

- A new mail-sending app points at `smtp-relay.smtp-relay.svc:25`, picks a From under `example.com`, and adds the `smtp-relay` registry dep — no credential, no TLS dialect.
- qiye password rotation collapses from five edits to one; the five retired SOPS copies are deleted.
- The relay is a single point of failure for **all** outbound mail: a relay outage delays mail (senders retry), but queued-but-undelivered mail is lost on pod deletion during an upstream outage.
- A future qiye policy change (e.g. enforcing From == account) would surface as bounces at the relay — watch via maddy openmetrics (`vmpodscrape.yaml`, delivery failures/queue depth).
- The in-cluster open relay is fenced only by cluster tenancy: any pod can send as any `@example.com` header sender. That is the accepted trade for a single-tenant cluster.
