# ntfy retired: push leaves the cluster, and only the SENDER reaches anything

Status: Accepted (2026-12-11). **Amended the same day, before anything of the successor was
built: the replacement is Slack, not bark** (an incoming webhook per sink). **Amended again the
same day, when the first sender was actually wired: `alertmanager`, and the rule is one webhook per
SINK rather than per sender** (#664 — see "One webhook per sink"). The removal below is unchanged
and so is the rule underneath it — the *sender* is the only end that has to reach anything. bark's
paragraphs stay as the reasoning that got us here; the Decision and the Consequences say what the
successor is.

Supersedes **ADR-0042** (the server this retires) and answers
**ADR-0043** (bark's own retirement, whose premise — "push notifications are ntfy's" — no longer
holds, while its teardown runbook still does). Relates to **ADR-0051** (the public allowlist
`ntfy` was one of), **ADR-0052**/**ADR-0053** (the DNS-only/优选 shape `ntfy` was the only
instance of), **ADR-0020** (the `native` Gate Class, whose instance count drops by one and whose
definition does not change), **ADR-0055** (the snap30d tier the attachments claim was on) and
**ADR-0023** (the hapi-hub retirement this one follows the shape of).

## The problem

ntfy's iOS delivery does not push the message; it wakes the phone and lets the *phone* fetch the
message from this cluster. ADR-0042 D1 spells the hop out (a `poll_request` to `ntfy.sh`, APNs
wakes the app, the app GETs the body from `ntfy.example.com`) and calls it a permanent part of the
design. It is permanent and it is on the wrong side of the network: **the receiving end has to
reach this cluster**, and a phone that is roaming (mainland China ↔ elsewhere) has an unreliable
path to Cloudflare — which is exactly the hop every notification depends on.

This is not a measurement, and saying so is part of the record: the failure is intermittent and
tied to where the phone is, so it never produced a clean probe — it produced "notifications do not
arrive" often enough that the design's premise stopped being worth defending. ADR-0042 chose ntfy
over bark for its clients (Android, iOS, desktop, shell from one topic name), for attachments and
for plain HTTP. None of those is the constraint that decides it.

The successor inverts which end must be reachable. bark would have handed the **body** to the
platform push service (APNs) itself, so the phone needs nothing from this cluster — only the
*sender* does, and the senders are the same machines that already POST today: a fail-only backup
job, a CI job, the coding agent, an alerting rule. Sender reachability is a server-to-server hop
that already works; receiver reachability is the thing that does not.

**And the successor is Slack, not bark** (amended the same day). A Slack incoming webhook is the
same inversion with nothing to run and nothing to keep: the sender POSTs to a URL Slack issued, and
Slack owns everything past it — transport, the phone app, history, the lot. Nothing of ours is
deployed, published, backed up or audited, which is exactly the class of thing this teardown just
spent a day deleting. The cost is the one that made ntfy attractive (ADR-0042 chose it because its
clients existed everywhere and the server was ours): the notification's CONTENT leaves the house and
is read by a third party. That is the trade taken — the alternative was a self-hosted server whose
one client cannot reliably reach it.

## The decision

Retire ntfy now, end to end, and wire the successor as its own change. The order is deliberate even
though nothing is wired yet: the reason to remove ntfy is the phone's path, and that path does not
improve while we wait — while every day it lives is a day a public name, a WAF skip and a database
exist for a client that cannot reliably use them.

**One webhook per sink, and that is a decision, not an accident.** A Slack webhook URL *is* its
credential — there is no account, no ACL and no admin to separate publishers the way ntfy's
`deny-all` plus one write-only token per sender did. So the separation is per-URL: six senders, six
webhooks, and a leaked one can post as that sender and no other. Rotating or revoking one leaves the
other five alone. None of the six needs to live in this repo — see the last column.

**One webhook per SINK, not per sender** (amended 2026-12-11, #664 — the first sender to be wired
forced the distinction). This paragraph first said "one webhook per sender", and `alertmanager`
split it on its first day: an incoming webhook is **bound to one channel when Slack issues it**, so a
sender that wants two channels needs two URLs. The rule that survives is per *sink* — ``(sender,
channel)`` — and the reason is unchanged: a leaked or revoked URL exposes exactly the one channel it
posts into. One sender holding several URLs is not the accident the original sentence forbade; one
URL shared by several senders is.

**The senders are the checklist, not the app.** Six identities published to ntfy, plus the cluster's
own alertmanager — seven now, and this list is what the successor has to wire before it is done.
Six of them live outside this repo, so each is its own follow-up change (issue #662); the seventh
lives in it:

| identity | sender | where it is wired |
| --- | --- | --- |
| `pi` | the coding agent's notifier | the agent's own config, outside this repo |
| `grafana` | Grafana alerting | Grafana's own store (no contact point in `infrastructure/monitoring`) |
| `moviepilot` | the download pipeline | pasted into its UI |
| `router` | `router-backup` (immortalwrt-image), **fail-only** | the router's `/etc/router-backup/secrets.conf` |
| `vps-deploy` | `headscale-backup` (vps-deploy), **fail-only** | `/etc/vps-deploy/backup.env` |
| `github-ci` | `validate.yml`'s red-main alert | two GitHub repository secrets |
| `alertmanager` | vmalertmanager, delivering every cluster alert. **Two sinks**: `#homelab-alerts` for alerts, `#homelab-gitops` for `FluxConverged` alone | `infrastructure/monitoring/vmalertmanager-config.sops.yaml` — in this repo (#664) |

A fail-only channel with no server is **silent, not broken**: the two backups send only when
something already failed, and their `-f`/`exit 1` (ADR-0043's fix) still reports the *backup's*
failure in the log. What is lost in the meantime is the message, not the signal that a message was
due.

**The cluster, the edge and the gate.**

- App Registry row, `apps/ntfy/`, `pg-ntfy` + its `managed.roles` row + `role-*-ntfy.sops.yaml`,
  and the `ntfy-attachments` PVC. 31 → 30 apps, 14 → 13 databases.
- The PV is deleted by hand after `mise run va-audit` shows its attachment gone (issue #84's
  shape), and the TrueNAS dataset (`nova/k8s/pvc-…`) is **reported, never touched** — a 3h-expiry
  message cache is not a recovery point, which is ADR-0043's reasoning about bark's SQLite and
  holds here for the same reason — and now applies to nothing at all, since a webhook keeps no
  state here either.
- Edge: the row IS the derivation. Removing it takes the DNS-only CNAME, the `preferred: true`
  优选 chain (`cdn.<zone>`, the custom hostname with its certificate, `origin-ntfy.<zone>`, the
  tunnel ingress rewrite, `fallback.<zone>` and the SaaS fallback origin) and the zone-WAF skip
  entry with it — all of it derives from `local.preferred_hosts`, so all of it counts out to zero.
  The apply is `mise run tf-cloudflare-apply`, **read line by line**, and a second plan must say
  *No changes*: ADR-0043 caught a second, unexpected line the last time a row left this file.
  Until that apply lands the name still resolves and the tunnel still owns a host with nothing
  behind it.
- `apps/authelia/configmap.yaml`'s bypass entry goes with the row (check 4b keeps the two in step);
  the tunnel alert stops counting ntfy among the names it says are dead.
- **The 2026-11-25 outage gate goes with its server.** `scripts/ntfy-credentials-check.py` judged
  `NTFY_AUTH_*` against ntfy's own startup parsers, because a malformed value takes the server down
  with `validate.sh` green (ADR-0043's outage). With the server gone the rule has no subject, and a
  webhook URL is not a credential this repo can judge offline anyway — nothing an ntfy parser knows
  about. The audit
  family is **eight members**; what `Skipped` learned from that gate (a skip is not a pass, and its
  reason goes to stderr) stays, and so does `reporead.git_show`, whose only caller it was: reading
  the COMMITTED bytes is a guarantee the next credential gate will want.
- **`validate.yml`'s red-main job is deleted, not left dormant.** It pushed a notification when a
  push to `main` failed validate (the 2026-12-07 / #568 18-hour red `main`). A job whose own header
  explains a dead endpoint is the drift this repo's ADRs exist to stop, and a Slack webhook's
  request shape (`POST` with `{"text": …}`) is a different one, so the step is a rewrite either way.
  The two repository secrets are deleted by hand; until #662 wires a webhook, a red `main` shows up
  as GitHub's failure mail alone.

## Alternatives rejected

- **Keep ntfy alive until the successor is wired and cut over in one step.** The phone's path is the
  reason to remove it, and waiting does not improve it. It also keeps a public name, a WAF-skip
  entry, a database and a message cache alive for a client that cannot use them — the "nobody can
  tell whether it is alive" state ADR-0043 refused for a scaled-to-zero bark.
- **Leave `notify-red-main` dormant (it already skips when `NTFY_URL` is unset).** Free today, and
  a YAML block explaining ntfy to every reader until the wiring PR rewrites it anyway.
- **Stand up a placeholder endpoint so the fail-only senders keep a live target.** A fake app, a
  fake row and a WAF-skip line to police, bought to change whose log a silent failure lands in.
- **Repoint the six senders at the SMTP relay in the meantime.** Touches three other repos for a
  channel that Slack is meant to replace, and email on a phone is the notification nobody reads.
- **Leave the alertmanager on email (#664).** The cluster's own alerts were the one sender that
  already worked, and moving them looks like churn. Rejected on the same sentence as the bullet
  above — the mailbox is where a cluster alert goes to not be read — and because keeping two
transports is two things that can fail and only one of them tells you when it does.
- **Give the alertmanager one `channel:` per webhook instead of two URLs (#664).** An incoming
  webhook carries its channel; `channel:` is only needed for a bot token against
  `chat.postMessage`. Writing it in the config would add a second copy of a name Slack already owns,
  and would not split `FluxConverged` away from the rest — a webhook posts where it was created.
- **Keep `Watchdog` on so the Slack channel gets a heartbeat (#664).** The alert fires by design and
  would have to be watched by something OUTSIDE this cluster to mean anything; with no external
  dead-man's switch, re-enabling it is a message nobody reads in a channel people read. The
  consequence of leaving it off is written down instead (see Consequences).
- **Remove the 优选/Cloudflare-for-SaaS machinery as well** (it has zero instances after this).
  Rejected: a DNS-only name is a client-side decision that has nothing to do with push — the phone
  picks its own edge — and ADR-0053's shape should be one row away for the next such name, not a
  rebuild. It costs nothing to keep declared: every object in it counts out to zero.
- **Keep the PVC/PV (or the database) for the successor's attachments and message cache.** A
  webhook keeps neither, so there is nothing to inherit; a claim named `ntfy-attachments` would
  outlive its reason, and `databaseReclaimPolicy: delete` already says what this database is worth.

## Consequences

- **30 apps, 7 substrate rows, 13 databases** (31/7/14 before): the lint's golden line moves in
  the same commit, by its own rule (`scripts/tests/fixtures/lint/main.stdout`).
- **The public surface is five names, all proxied**: the four rows that say `public: true` —
  `flux-webhook` and `agent-swarm-webhook` (`machine` authority), `vaultwarden` and `immich`
  (Client Certificate Gate) — plus `router-ssh`, the one rowless origin. The **DNS-only preferred
  shape has no instance**, and `Published Address` / `优选 Origin` in `CONTEXT.md` say so; the
  mechanism, its terraform and the `public_surface` checks that pin it stay.
- **A name with no owner — and not quite NXDOMAIN, measured.** After the apply nothing serves
  `ntfy.example.com`, but the name still ANSWERS as NOERROR/empty (NODATA) rather than NXDOMAIN: the
  custom hostname's ownership record, `_cf-custom-hostname.ntfy.example.com` (a grey TXT Cloudflare
  wrote itself), outlives the hostname, and a name with a record at a *child* is an empty
  non-terminal, not an absence. A name that never existed answers NXDOMAIN on the same zone — that
  comparison is the measurement. ADR-0053 already said that TXT is not ours to declare; deleting it
  by hand is what would make the name truly absent, and nothing does that automatically.
- **The cluster's alerts now leave through Slack, and the Mail Relay kept its other customers**
  (#664, `infrastructure/monitoring/vmalertmanager-config.sops.yaml`). Alertmanager delivers to
  `#homelab-alerts`, with `FluxConverged` alone in `#homelab-gitops`. The four `global.smtp_*` keys
  and both `email_configs` receivers went with it; the Mail Relay itself is untouched, because other
  apps still submit their mail through it.
- **One transport, accepted rather than mitigated.** With the mailbox gone there is a single delivery
  path: a revoked webhook, a Slack policy change, or an alertmanager that cannot reach Slack fails
  silently from the cluster's point of view — `AlertmanagerFailedToSendAlerts` would have to travel
  over the channel that is failing, and `Watchdog` stays disabled
  (`defaultRules.rules.Watchdog.enabled: false`). This is the same exposure the mailbox had, not a
  new one, and the levers if it stops being acceptable are a second webhook on a second transport or
  an external dead-man's switch that pings this sender.
- **Nothing announces anything until #662 wires the six webhooks.** The fail-only pattern is still
  the whole notification surface (ADR-0043's closing point) and it now has no server behind it.
  Each of the six is follow-up work in its own repo or dashboard; this ADR is the list. The seventh,
  `alertmanager`, IS wired (#664) — so what announces anything today is cluster alerts only.
- **ADR-0062's citation now points at a deleted file**: it records the NFS root-squash measurement
  as `apps/ntfy`'s header's, and that header went with the app. The fact it cites, restated: these
  NFS exports squash root, so a container running as root cannot write a claim — which is why
  `apps/agent-swarm`'s two storage classes exist, and what its comment now points at.
- **`CONTEXT.md` loses `Upstream Relay`, `Publisher User` and the `Push Notification Server` concept
  itself** — a relay hop, a write-only topic account and a server are all ntfy's mechanisms, and the
  successor has none of them: a webhook URL is the identity *and* the credential, and there is no
  account, topic or subscriber on our side at all. What the glossary keeps is the durable
  distinction, now under **Notification Webhook**: which end has to be able to reach anything.
- **The teardown, as run (2026-12-11), so the next one has a measured runbook rather than a
  predicted one.** After the merge Flux did nothing to the app, exactly as ADR-0043 warns: the
  rendered Kustomization went `Ready=False` ("kustomization path not found") with Deployment,
  Service, HTTPRoute, PVC and the `pg-ntfy` CR still live. `flux delete kustomization ntfy
  --silent` → the finalizer pruned the app's objects and helm-controller uninstalled the release →
  `kubectl delete ns ntfy` (gone in 20s) → the PV went `Released`, its VolumeAttachment detached on
  its own within seconds (`va-audit` clean, 44 attachments) → `kubectl delete pv` → the CNPG
  Database CR dropped the `ntfy` database, and the `ntfy` **role had to be dropped by hand**
  (`DROP ROLE ntfy`; removing a row from `managed.roles` deletes nothing) → the edge apply → the two
  repository secrets deleted.
- **The 优选 hop belongs to names this root never declared, and taking it down took seven with it
  (measured 2026-12-11 — the one real damage of this retirement).** `cdn.<zone>` was
  `count = var.manage_dns && length(local.preferred_hosts) > 0`, so the apply that removed ntfy
  deleted it. Seven dashboard-made records CNAME at it — `www`, `geodata`, `mihomo`, `assets`,
  `oci`, `track`, `vps` — and every one of them stopped resolving at once: `www.example.com` is the
  apex redirect's target, and `geodata.example.com` is where the router and mihomo download the
  geosite/geoip files. It was restored by hand within minutes (same content: DNS-only CNAME at
  `var.preferred_cname`), verified end to end (`geodata.example.com/geosite.dat` → `200`, 2.2 MB;
  `www.example.com` → `200`), and then **imported** into state as `cloudflare_dns_record.cdn_hop`
  with `count = var.manage_dns ? 1 : 0`, so it now outlives every preferred row. The trap is the
  field's name: `preferred: true` decides how a name RESOLVES; `cdn.<zone>` is what names resolve
  *through*, and its consumer list is not a property of this repository.
- **The edge apply takes TWO runs, and the first one fails on a real API rule.** The gate refuses a
  destructive plan by design ("inspect it, then apply by hand if intended") and deletes `tfplan` as
  it exits, so the hand-apply from `terraform/cloudflare/README.md` is the path. The first apply
  destroyed the custom hostname (with its certificate), both `ntfy` records, `cdn.<zone>` and the
  fallback ORIGIN, then failed on `fallback.<zone>` with API error **1039** — *"Deletion of this
  record is not allowed. This has been configured as a fallback origin server for SSL for SaaS"* —
  even though the origin's own destruction had already reported complete. A second plan a minute
  later was the one record, and it applied. So: dropping the last `preferred: true` row is a
  two-apply teardown, and code 1039 on the fallback record is expected, not a mistake.
