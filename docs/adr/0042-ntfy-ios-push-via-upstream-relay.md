# ntfy: iOS push through the ntfy.sh relay, with postgres as the only store

Status: **Superseded by [ADR-0074](0074-ntfy-retired-push-leaves-the-cluster.md)** (2026-12-11) — the
server is retired; the phone in this design had to reach THIS cluster for every notification, which
a roaming phone does not do reliably. The reasoning below stays as the record of why it was chosen.
Relates to **ADR-0019** (the tunnel every public name rides on),
**ADR-0020** (Gate Class — this row is `native`), **ADR-0025** (egress identity: the relay hop
leaves through the router's proxy, so ntfy.sh sees the VPS address), **ADR-0026** (the image pin is
written as the upstream name) and **ADR-0030** (the Envoy edge whose `X-Forwarded-For` the
`behind-proxy` flag believes).

## The problem

A phone needs to receive notifications from machines that have no path to it. bark already does
that with a URL-encoded payload in a token; ntfy is taken instead because its clients exist for
Android, iOS, the desktop and the shell from one topic name, it carries attachments and message
priority, and it speaks plain HTTP (so any script can publish with `curl` and no SDK). None of
that is free on iOS:

- iOS gives an app no way to hold a background connection. Every self-hosted ntfy hits this, and
  upstream's answer is a deliberate hack: forward a `poll_request` to ntfy.sh, which pushes it
  through APNs, which wakes the phone, which then fetches the real message **from this server**.
  Without the hop, delivery is not broken — it degrades to "whenever the phone next wakes up",
  minutes to hours later.
- ntfy can keep its message cache, users/ACL/tokens and web-push subscriptions in either SQLite
  files or one PostgreSQL database. On this cluster the SQLite files would land on
  `truenas-nfs-retain`, whose WAL/shared-memory locking is the hazard `pg-qui`'s header already
  rejected, and this app would put more than one SQLite file there.
- ntfy's auth treats `admin` and ACL as mutually exclusive: an admin account **bypasses** the ACL
  entirely. The requested shape — "one person reads everything, each publisher writes exactly one
  topic" — is therefore only expressible with a non-admin subscriber.

## The decision

**D1 — iOS instant push goes through the ntfy.sh relay, and that pins two strings.** The row's
`base-url` is `https://ntfy.example.com` and `upstream-base-url` is `https://ntfy.sh` (never this
hostname: upstream's own known-issues list names the reversed value as the classic failure). The
pair is load-bearing, not configuration: the poll topic the phone subscribes to is
`sha256(base-url + "/" + topic)`, so a `base-url` that differs from the URL typed into the app's
Default Server shows up as a "New message" popup with no content, and **renaming the hostname
re-adds every iOS subscription by hand**. The relay learns only a topic hash and a message id; the
message itself never leaves the cluster for it.

**D2 — `native`, and the registry row is the whole gate wiring.** The clients are the iOS app, the
CLI and `curl` — none can answer a Cloudflare Access prompt or an Authelia forward-auth redirect,
so `gated` would break the only consumers the app exists for and `sso` does not apply (ntfy is not
an Authelia OIDC client). `native` derives its Authelia bypass entry and its zone-WAF skip, and
`scripts/lint.py` check 18 keeps the three sides in agreement. Nothing on the HTTPRoute: no
`parentRefs` (the App Registry template patches them), no auth filter. What actually gates the
service is ntfy's own `auth-default-access: deny-all`.

**D3 — postgres, and it is not the "small single-writer" case.** `database-url` makes one
PostgreSQL database the store for the message cache *as well as* users, ACL and access tokens
(`cache-file`/`auth-file`/`web-push-file` must NOT be set — upstream's §Database options says so,
and setting both is a config error). So the full Role-Password-Mirror apparatus is used: a
`pg-ntfy` Database CR, `role-password-ntfy.sops.yaml` (basic-auth, `cnpg.io/reload`, reflector
`^ntfy$`), a `managed.roles` row in the cluster (the Database CR does not create its owner), and
`infra-database-cluster` + `reflector` deps. The schema migrates itself at startup under a
version lock, so no init job. The trade-off accepted here is that the choice is effectively
one-way: going back to SQLite means re-seeding users/tokens and discarding the cache.

**D4 — `deny-all`, declarative credentials, no admin account at all.** Users, ACL entries and
access tokens are provisioned from SOPS on every start (ntfy re-syncs the config into the
database, on either driver), which is what makes the credentials part of the repo instead of
state someone typed into a pod once. `zhao` is a plain `user` with `zhao:*:ro`; each publisher is
`user` with `<name>:<topic>:wo` and one fixed `tk_` token. There is deliberately no admin: the
only thing admin adds is write-everywhere, which is exactly what the ACL shape exists to avoid.

**D5 — attachments are the app's only volume; Web Push is off.** Attachments need a directory
even when the database is postgres, so there is one 5Gi `truenas-nfs-retain` PVC capped at
`attachment-total-size-limit: 1G` (15M per file, expiry default 3h) — a limit inside the volume
rather than a volume sized to the limit. Web Push (VAPID) is the other half of the notification
surface and is skipped: it needs a key pair, a database table and an admin e-mail address that
only browser vendors' push services ever see, and the iOS app is the target.

**D6 — the relay runs on the free tier, with the 429s accepted and written down.** Forwarded poll
requests carry no `X-Forwarded-For`, so ntfy.sh rate-limits them per source IP, and this cluster
egresses through the router's proxy stack — one VPS address for every message. Over quota the
server logs a warning with the upstream's HTTP status and delivery falls back to "eventually";
nothing is lost. `upstream-access-token` (a paid ntfy.sh account) is the one-line upgrade and is
deliberately not in place yet.

**D7 — the container is non-root on :8080.** The image ships no `USER` and the NFS exports here
squash root, so the pod runs as `1000:1000` with `fsGroup: 1000` +
`fsGroupChangePolicy: OnRootMismatch` (jellyfin's note: the CSI NFS PVCs honour `fsGroup`, and the
policy stops a recursive chown over the network on every start). `:8080` rather than the image's
default `:80` so the port is not a privilege question at all.

## Consequences

- **One more app, one more database** (27 → 28 apps, 12 → 13 databases): the lint golden line
  changes in this same commit.
- **Renaming `ntfy.example.com` is a subscription migration**, not a DNS edit (D1). The name is
  also in the iOS app's Default Server and in `base-url`; all three are one string.
- **`behind-proxy: true` inherits the edge's spoofable `X-Forwarded-For`** (Envoy appends, ntfy
  reads the leftmost entry) — the same premise Authelia documents, and the reason the flag is not
  optional: without it every visitor collapses into the cloudflared pod's address, i.e. one rate
  limit bucket and one ban target for everyone.
- **No Grafana/Alertmanager → ntfy path exists upstream.** Every integration on upstream's list is
  a third-party relay, so the cluster's alerting does not start using this app by itself: wiring a
  sender is a separate change, and a "why is nothing arriving" question is answered by "nothing
  publishes yet".
- **`native` names skip the zone WAF challenge by hostname** (ADR-0020's WAF-skip derivation), so
  the only thing between the public internet and the publish API is ntfy's `deny-all` ACL — the
  reason D4 spends three paragraphs on credentials.
- **Attachment traffic and the message cache are the only things that can grow**; both are capped
  (1G on disk, 3h expiry) and both prune themselves, so there is no runbook for this app beyond
  the standard one: rotate a token in SOPS and let the reloader restart it.
