---
# bark retired: push notifications are ntfy's, and every sender moved first

Status: Accepted (2026-11-25). **Its premise is void since [ADR-0074](0074-ntfy-retired-push-leaves-the-cluster.md)
(2026-12-11)**: ntfy is retired, so push is nobody's again and bark comes back as the successor. The
teardown runbook and the fail-only reasoning below stand. Relates to **ADR-0042** (ntfy, the successor), **ADR-0020** (the Gate
Class — bark's row was `machine`), **ADR-0016** (the audits that would keep reporting it) and
**ADR-0023** (the hapi-hub retirement this one follows the shape of). ADR-0014, ADR-0015,
ADR-0020, ADR-0023 and ADR-0029 keep their bark sentences as history and are not edited.

## The problem

bark (`apps/bark`, `finab/bark-server`, `bark.example.com`) was the cluster's push-notification
server: a machine POSTed a JSON body to `/<device key>` and the bark iOS app showed it. ntfy
stood beside it since ADR-0042 (2026-11-24) because of iOS instant delivery and because one
topic name works from every client. Two servers for one job is the state this removes.

What kept bark alive was not the server, it was the **senders** — and they were harder to
enumerate than "the app row":

- the router's config backup (`immortalwrt-image`, `router-backup`) and the VPS headscale
  backup (`vps-deploy`, `headscale-backup`), both **fail-only**;
- the coding agent's own notifier (`pi-notify`), configured outside this repo.

bark's own pod log could not have listed them: the two backups are silent unless something
breaks, so a quiet log is exactly what a live fail-only channel looks like. The senders were
found from the other side — each one's repository — not from bark's.

## The decision

Retire bark end to end, **after every sender was moved and had proved the new path**. The order
is the decision; the deletion is the easy half.

- **Senders first, each proven by a real failure.** A fail-only channel that has never
  failed is untested, so each sender was switched and then made to fail on purpose:
  `router-backup` against a wrong bucket (upload denied → `die` → ntfy `HTTP 200`), and
  `headscale-backup` through systemd against a wrong bucket (`restic init` → `Access Denied` →
  `on_err` → ntfy `HTTP 200`). Both are the failure shape ADR-0006 / vps-deploy's ADR-0002 had
  measured for bark.
- **Two bugs went with the move**, both bark-era and both the kind a fail-only channel hides:
  neither script's `curl` had `-f`, so a 401/403 was "sent" as far as the log was concerned;
  and `router-backup test-alert` printed "已发送" whether or not it had been. All fixed in the
  senders' own repos (vps-deploy #1, immortalwrt-image #1) — HTTP status in the log, `exit 1`
  on failure.
- **Cluster: the prune-disarm runbook, mandatory.** Delete the App Registry row → `flux delete
  kustomization bark -n flux-system` (the finalizer prunes the app's objects; helm-controller
  uninstalls the release, taking Deployment/Service/HTTPRoute with it) → `kubectl delete ns
  bark` (both prune markers are on it, so nothing collects it and `ns-audit` would report it)
  → `kubectl delete pv pvc-21e085ae-4d0b-44c0-a8e6-67352452b48b`. The volume had a **live
  VolumeAttachment** at decision time (`csi-d245342e…` on `home-cp-2`), so after the PVC goes,
  `mise run va-audit` must show the attachment gone and not stuck (issue #84's shape) before
  the PV is deleted.
- **Data, deliberately not kept.** `/data` held bark's SQLite database: device keys and
  already-delivered messages. A notification is worth something for the seconds it is on a
  screen; none of it is a recovery point. `truenas-nfs-retain` means the PV outlives the PVC
  and the dataset outlives the PV — the PV is deleted by hand and the dataset
  (`nova/k8s/pvc-21e085ae-…`) is reported, not touched.
- **Edge: the Cloudflare root needs one apply, and read its plan before trusting it.**
  `bark.example.com` leaves the zone-WAF skip because the derivation reads the registry row
  and the HTTPRoute, both gone. It was never an Access application: `machine` derives no
  Edge Gate. The name keeps answering on the tunnel afterwards — the edge's own 404, no
  route owning it, which is the point. **The plan was not the one-line diff this decision
  first wrote down**: it showed `bark` leaving *and* `ntfy.example.com` entering, because the
  root had not been applied since ntfy's row landed (2026-11-24) — the state still held the
  previous skip set. Lint check 18 was green throughout, correctly: it compares terraform's
  *configuration* with the rows, not Cloudflare with either. So "the registry derives it" is
  true of the config and silent about the zone, and the apply that retires one app is where
  the previous app's omission surfaces. Read the whole plan; a second line is a finding,
  not noise.
- **Outside this repo:** `docker.io/finab/bark-server` stays published by upstream; nothing
  of ours is. The bark iOS app on the phone is removed by hand.

## Alternatives rejected

- **Keep bark declared but scaled to 0** — rejected: a 0-replica app with a live row, route,
  volume and WAF-skip line is the "nobody can tell whether it is alive" state `ns-audit` and
  `pv-audit` exist to make visible.
- **Delete bark in the same change as the ntfy publishers** — rejected: it inverted the
  order. A fail-only sender switched before ntfy knows its token fails *silently* (401, a WARN
  in a journal nobody tails), and deleting the server at the same time removes the fallback.
  The publishers landed first (home-ops #346), were proven with a 200, and only then did the
  senders move.
- **Wait a grace period between "switched" and "deleted"** — rejected: unlike ADR-0023's
  hapi-hub, nothing here could want a rollback *to* bark. Each sender's rollback is its own
  `git revert` plus its bark key — which is in git history if ever needed. A timed wait
  would only have produced a second cleanup task.
- **Archive `/data` first** — rejected: a SQLite database only the retired binary reads, held
  against a "maybe", is the next cleanup task (the same reasoning as ADR-0023).

## Consequences

- **The teardown, as run (2026-11-25), so the next one has a measured runbook rather than a
  predicted one.** After the merge the ResourceSet reconciled and did exactly nothing to bark:
  the rendered Kustomization stayed, re-synced to a revision with no `apps/bark/`, and went
  `Ready=False` ("path not found") with every object still running — the prune-disarm the
  runbook warns of, seen live. `flux delete kustomization bark` asked for confirmation and,
  non-interactive, aborted harmlessly (use `--silent`). Its finalizer removed
  Deployment/Service/HTTPRoute and helm-controller uninstalled the release; the PVC went with
  it and the PV went `Released`. The pod's VolumeAttachment detached on its own within
  seconds — `va-audit` clean — and that is the step worth waiting for rather than assuming
  (issue #84 is what a detach that does not finish looks like). The apply showed the two-line
  plan described under Edge; afterwards a second plan said *No changes*, which is the only
  statement that the zone and the root agree. `ns-audit`, `pv-audit`, `va-audit`: all clean.
- **27 apps, 8 substrate rows, 13 databases** (28 before): the lint's golden line changes in
  the same commit, by its own rule.
- **Three audit fixtures lose one object each** (`ns`, `pv`, `volumeattachment`) and the
  pinned breakdown lines change with them (10 → 9 volumes, 6 → 5 attachments). They stay
  internally consistent: the attachment whose PV every `va-audit` finding case is derived from
  is now the `hath` one, and the relation "its PV is in `pv.json`" still holds.
- **A name with no owner.** `bark.example.com` resolves on the tunnel and is answered by the
  edge's unmatched-host 404 — as `hapi.example.com` has been since ADR-0023.
- **`CONTEXT.md`'s `machine` Gate Class keeps one real example (`flux-webhook`)** and the
  class itself stays: it is the class a token-in-the-URL service needs, and the next one
  registers by adding a row, not a new vocabulary.
- **The fail-only pattern is now the one thing the notification surface leans on**, on both
  senders and on `pi-notify`. What makes it safe is not the server but the `-f` and the honest
  exit code — a silent 401 was one `curl` flag away on both sides for as long as bark existed.
- **The 2026-11-25 outage is the reason for a new gate.** Adding the publishers generated a
  token one character too long (`tk_` + 30 against `tk_` + 29 — `tokenLength` *includes* the
  prefix); ntfy rejected the whole `auth-tokens` list, refused to start, and was down ~20
  minutes with `validate.sh` green throughout, because nothing in it knows what ntfy accepts.
  `scripts/ntfy-credentials-check.py` now runs in the pre-push hook, where the age key is:
  ntfy's own startup rules, taken from its source and verified by parity against its real
  `parseUsers` / `parseAccess` / `parseTokens` (19 cases, 0 mismatches). It judges the
  committed blob, not the working tree, and skips with a reason where there is no key.
