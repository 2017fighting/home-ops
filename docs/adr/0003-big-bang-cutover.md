# Big-bang cutover for non-GPU apps

Status: Accepted (2026-07-07)

We migrate all non-GPU apps to the new cluster in a single DNS cutover (build the full new
cluster — infra → base apps → selfhost-apps, testing each — then flip all non-GPU subdomains
at once), rather than cutting over app-by-app. GPU apps (emby, immich) are excluded and stay
on the old cluster until GPU work resumes.

The trade-off is blast radius: a broken app blocks the whole flip, versus gradual migration's
per-app abortability. Big-bang was chosen because the app catalog is tightly coupled (the
media pipeline, shared Authelia SSO) and running two halves in parallel against shared data
invites concurrent-write conflicts — a single synchronized flip with a DNS-rollback escape
hatch was preferred over a long partial-overlap period.

## Consequences
- The old cluster cannot be decommissioned until GPU work resumes; it shrinks to emby +
  immich (+ dependencies) and keeps running, so old + new coexist long-term.
- The media pipeline temporarily spans both clusters: emby (old, GPU) reads what new-qbt
  writes over the shared NFS `data/media` dataset. This works (NFS multi-client, hardlinks
  within the same dataset) but must be remembered during the overlap.
- Rollback is a DNS flip back to the old Traefik — fast, but all-or-nothing across the
  non-GPU set.
