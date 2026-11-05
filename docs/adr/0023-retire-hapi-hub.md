---
# hapi-hub retired: the remote-session relay goes, and nothing of it is kept

Status: Accepted (2026-11-05). Issue #186. Supersedes nothing; ADR-0008 (the SQLite return) and
ADR-0020 (the gate classes, which use `hapi` as a `machine` example) stay as history.

## The problem

`hapi` was a remote-session relay: a self-hosted hub at `hapi.example.com` (`apps/hapi-hub`, image
`ghcr.io/2017fighting/hapi-hub` — the user's fork of tiann/hapi) plus a `hapi runner` on every
machine whose workspaces it offered, so an agent session could be started and watched from
elsewhere. Three machines ran a runner: the WSL box, a macOS machine and a Linux VM — each supervised
by the dotfiles repo (launchd LaunchAgent, systemd user unit) and fed by an `env.d` entry supplying
`HAPI_API_URL`.

The workflow it existed for stopped being used. What remained was cost without a client:

- a 5Gi `truenas-nfs-retain` PVC (117d old) holding `/data`: SQLite `hapi.db`, `settings.json`
  (CLI token + VAPID keys), `jwt-secret.json`, `owner-id.json` — identity material for a service
  nobody was pairing with;
- one derived name on the edge: the row's `edge: machine` puts `hapi.example.com` into the zone WAF
  skip (`terraform/cloudflare/locals.tf`), i.e. a trust exception for a dead host;
- a `machine` gate-class example in `CONTEXT.md` and the role-password naming-guard footnote that
  only ever fired for it;
- a supervisor unit pair + an encrypted `env.d` entry + an `npm:@twsxtd/hapi` pin in the dotfiles
  repo, and on the WSL box a daemon plus **1.9G** of runner logs under `~/.hapi`;
- a fork image with tag-sync CI, tracked by the `ghcr.io/2017fighting/**` renovate rule.

## The decision

Retire it end to end, and keep none of its state:

- **Cluster**: `apps/hapi-hub/` (4 files) and its App Registry row are deleted. The runbook is the
  registry's prune-disarm one, and it is mandatory, not advisory — the rendered Kustomization
  carries both `kustomize.toolkit.fluxcd.io/prune` and `fluxcd.controlplane.io/prune`, so removing
  the row collects nothing. Order: delete the row → `flux delete kustomization hapi-hub -n
  flux-system` (the finalizer prunes the app's objects, and helm-controller uninstalls the release,
  taking the Deployment/Service/PVC with it) → `kubectl delete ns hapi-hub` (the Namespace carries
  both markers too, so nothing collects it, and ADR-0016's `ns-audit` would keep reporting an
  undeclared namespace) → `kubectl delete pv <retained>`.
- **Data, deliberately not kept**: no archive, no tarball, no grace copy. `truenas-nfs-retain`'s
  reclaim policy is `Retain`, so the PV survives the PVC and the NFS dataset survives the PV —
  the PV is deleted by hand and the dataset path is reported, not touched. Each machine's `~/.hapi`
  is deleted with it.
- **Edge**: nothing to declare. `hapi.example.com` leaves `bypass_host_list` because the derivation
  reads the registry row and the HTTPRoute, both of which are gone — so the Cloudflare root needs
  one apply afterwards, and that apply must show exactly one line disappearing (a plan with any
  other drift is a stop-and-look, not an apply).
- **Machines**: the dotfiles source drops the launchd plist, the systemd unit, the `hapi.runner.*`
  data block and the `env.d` entry; the WSL box is torn down in place, the other two by hand. The
  name that answers on the tunnel afterwards is Traefik's default for an unmatched host — no route
  owns it any more, which is the point.
- **Outside this repo**: the `ghcr.io/2017fighting/hapi-hub` images stay published (unreferenced
  they cost nothing, and deleting published versions is irreversible); the fork `2017fighting/hapi`
  is archived, not deleted.

## Alternatives rejected

- **Retire the cluster side, keep the runners** — rejected: leaves a 5Gi PVC, a WAF-skip derivation
  and a fork image + renovate group for a hub with no clients, and makes every future audit ask
  again what it is for.
- **A ~1-month grace archive of `/data`, as ADR-0008 did for `pg-hapi`** — rejected: that grace
  existed because a store migration could go wrong and the PG-era history was the rollback card for
  it. This is not a migration; there is no successor to roll back to, and the value of the stored
  rows *was* the sessions — the workspaces they touched are the machines themselves.
- **Tar `/data` and `~/.hapi` first** — rejected: 1.9G of local logs plus a sqlite of old session
  metadata that only the retired binary understands well, kept against a "maybe" that would create
  the next cleanup task. The one irreplaceable artefact in there — the machine identity — is
  exactly what a fresh install would regenerate.
- **Keep the app declared but scaled to 0 replicas** — rejected: a 0-replica app with a live row,
  route, image and renovate group is the "nobody can tell whether it is alive" state `ns-audit` and
  `pv-audit` exist to make visible.

## Consequences

- The cluster loses a self-hosted service with no replacement: remote sessions across the three
  machines end here, permanently, including the hub's stored history.
- The edge keeps a name (`hapi.example.com`) that no row, route or Access application owns. Nothing
  publishes it and nothing gates it — an unmatched host on the tunnel, not a hole.
- `CONTEXT.md`'s `machine` gate class keeps three real examples (`flux-webhook`, `bark`,
  `remote-agent`), and the role-password naming guard keeps its lesson as a historical footnote.
- The dotfiles repo loses its only launchd unit: the launchd half of the "one data entry, per-platform
  adapters" supervisor pattern is now unexercised until a macOS service needs one again. Its
  documented exemplar moved to the `ssh` keyset, which has several live consumers.
- `renovate.json5`'s fork-image rule loses hapi-hub from the enumeration it explains (the rule is a
  glob over `ghcr.io/2017fighting/**`, so nothing about matching changes).
- The runner that reports a dead hub is gone, so the failure mode this ADR leaves behind is quiet:
  a machine whose teardown is skipped keeps retrying every 20s (`KeepAlive`/`Restart=always`) and
  writes to a log nobody reads. That is why the teardown is per machine and not only in source.
