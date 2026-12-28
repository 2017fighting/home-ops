---
# cfsolve retired, and moviepilot is back on upstream's image

Status: Accepted (2026-12-28). Supersedes [ADR-0050](0050-cluster-only-solver.md) (the Solver in
the cluster, cluster-only — its D1–D5 stay as the record of a shape that no longer runs here).
Relates to **ADR-0025** (Egress Identity — the label the Solve Pair deliberately did not carry; the
pair leaves with it), **ADR-0026** (the image is written as upstream publishes it — restored for
moviepilot here), **ADR-0016** (`ns-audit` — the Namespace is deleted by hand, below).

## The problem

Two workloads stood or fell together, and one of them had already fallen:

- `apps/cfsolve` — the **Solver**: one HelmRelease (`ghcr.io/2017fighting/cfsolve-server` `0.2.4`,
  our build of the upstream cfsolve-server project), one SOPS secret whose three reflector
  annotations mirrored the bearer into moviepilot's namespace, one registry row with `deps: []`.
  Cluster-only, stateless, 512Mi requested. Its one caller was moviepilot.
- `apps/moviepilot` on the own-build fork (`ghcr.io/2017fighting/moviepilot:latest` — 21 commits
  ahead of upstream's `v3` branch and 505 behind it), which existed for exactly one thing:
  `BROWSER_EMULATION=cfsolve`, so PT-site sign-ins solved Turnstile and `cf_clearance` through the
  Solver instead of a browser. Around that fork had grown a second scaffold — the
  `autosignin-overlay` init container — whose only reason was that the fork was built once
  (2026-12-02) and baked jxxghp's AutoSignIn of that day (3.0.18) over every UI install.

The Solver's upstream is no longer maintained, and at retirement time it no longer solved: the
service the fork existed to call was not doing its job. Everything above was cost with no
expression — a fork image on a `latest` no rule tracks, an overlay to keep the fork's plugin tree
honest, a bearer mirrored into a second namespace, and a pod waiting for solves that did not come.

## The decision

Retire the Solver and put moviepilot back on upstream, in one merge:

- **moviepilot's image is `jxxghp/moviepilot-v3` again** — pinned at `3.3.10`, `IfNotPresent`, and
  Renovate resumes the `fix(container): update image jxxghp/moviepilot-v3` PRs it raised before
  the fork. `BROWSER_EMULATION=cloakbrowser` (moviepilot-env): upstream's default, and the engine
  V3 ships. `CFSOLVE_URL` / `CFSOLVE_PROFILE` leave the ConfigMap and the `CFSOLVE_TOKEN`
  secretKeyRef leaves the HelmRelease. PT-site challenges are answered by the CloakBrowser inside
  the pod again, its kernel on the `moviepilot-browser` claim; the 15-minute startup bound is
  what covers a first boot's kernel download.
- **The autosignin overlay goes with the fork.** It solved a fork-only staleness: a `latest`
  built once bakes a plugin tree as old as the build. Upstream's image bakes the same tree at
  build time (docker/Dockerfile `prepare_plugins`, `MOVIEPILOT_PLUGINS_REF=main`) and is rebuilt
  per release — `3.3.10` (built 2026-12-25) bakes jxxghp's AutoSignIn of that day, `3.0.21`
  (verified on the first pod's loader line, `加载插件：AutoSignIn 版本：3.0.21`; jxxghp's `main`
  reached `3.0.22` only after that build). Three patch versions past the `3.0.18` the overlay
  existed to replace, and re-baked with every bump. What returns is upstream's own behaviour: a
  plugin installed from the UI lives in the pod's writable layer and dies with the pod, and the
  startup sync — which restores only MISSING plugins — then loads the baked copy again: the same
  for every MoviePilot user, and not a seam here.
- **The DB only moves forward.** The fork added no revision — its `database/versions/` is a subset
  of upstream `v3.3.10`'s (tree diff), and the live `alembic_version` (`a6d9e4c2b731`,
  `music_artist_alias`) is a revision upstream still carries — so the first boot on the official
  image migrates forward and nothing else. The one-way rule (rollback = restore the pre-flip
  pg_dump) is unchanged.
- **cfsolve leaves end to end.** The registry row and `apps/cfsolve/` are deleted together (lint
  check 1 keeps them 1:1), and the `cfsolve` dep leaves moviepilot's row — its `reflector` dep
  stays, the role-password mirror is still read. No state to keep: no PVC, no DB; the Namespace
  holds the HelmRelease, the Service and the one Secret. Runbook after the merge, the registry's
  prune-disarm sequence: `flux delete kustomization cfsolve -n flux-system` (the finalizer prunes
  the app's objects and helm-controller uninstalls the release) → `kubectl delete ns cfsolve` (the
  Namespace carries both prune markers, so `ns-audit` would report it forever otherwise). The
  moviepilot-ns mirror needs no step of its own — reflector deletes an automatic mirror when its
  source goes (its README: "If the `source` is deleted, automatic mirrors are deleted") — but it
  is the one check worth making: `kubectl -n moviepilot get secret cfsolve-secret` → NotFound. If
  it lingers, delete it by hand: it is the Solver's bearer and has no reader left.
- **Edge and Terraform**: nothing to apply. The row never carried `edge:` or `public: true`
  (ADR-0050 D1), so `terraform/cloudflare` holds no record, ingress rule or WAF skip for it; a
  plan that shows the zone changing is drift, not this retirement.
- **Monitoring**: no `VMServiceScrape`, no `VMRule` and no alert named cfsolve — verified, not
  assumed (the `javdb-rss` lesson, ADR-0031). The one mention in `infrastructure/monitoring` is a
  dated narrative in the desizer comment ("magpie, cfsolve and friends"), left as the record it
  is. What the node pool gets back is the pod's 512Mi request.
- **Domain**: `CONTEXT.md`'s Solver and Solve Pair become **Retired**; ADR-0050 is marked
  superseded and kept as the record.

## Alternatives rejected

- **Keep cfsolve running for a future caller** — rejected: an unmaintained upstream that no longer
  solves is not a service to hold open. What it leaves behind is a bearer-gated relay with nobody
  at the gate.
- **Keep the fork image and only switch `BROWSER_EMULATION` back** — rejected: the backend was the
  fork's whole reason. Without it the fork is upstream minus 505 commits, on a `latest` nothing
  tracks, still needing the overlay to keep its baked plugins honest.
- **Keep the autosignin overlay on the official image** — rejected: it was a fix for a build
  cadence the official image does not have. Its baked copy is as new as the release.
- **FlareSolverr as the replacement** — rejected for ADR-0050's reason: a browser per solve. The
  browser moviepilot already ships is the cheaper one.

## Consequences

- Renovate tracks moviepilot again, through the same docker.io helm-values path as before the
  fork. The `ghcr.io/2017fighting/**` rule loses two images from its enumeration (the moviepilot
  fork and cfsolve-server) and nothing about its matching changes — it is a glob.
- The **Solve Pair** rule leaves with the pair: nothing in the cluster now hinges on two pods
  sharing an exit by declaring nothing. ADR-0025's Egress Identity label is therefore free to be
  set on moviepilot for its own sake — a per-pod exit decision it could not take while it was
  half of a pair.
- `ns.json` (ADR-0016's fixture) never captured `cfsolve`, so no test surface changes.
- Outside this repo: the fork (`2017fighting/MoviePilot`) and the plugins fork
  (`2017fighting/MoviePilot-Plugins`) are archived, so the fork's `fork-image.yml` builds stopped with
  them — nothing is still spending on either. Both ghcr images stay published; unreferenced they
  cost nothing.
- A future Solver is one ADR away, and ADR-0050 is the reasoning to re-read first — against the
  measurement that its upstream is unmaintained.
