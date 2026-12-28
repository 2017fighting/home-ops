# A Solver in the cluster, cluster-only: the caller owns the exit and the cookie jar

Status: Accepted (2026-12-02). **Superseded by [ADR-0100](0100-retire-cfsolve-moviepilot-returns-to-upstream.md)
(2026-12-28): the Solver's upstream went unmaintained and stopped solving, so `apps/cfsolve` is
retired together with the moviepilot fork that called it — the row, the app, the secret and its
mirror are gone, and moviepilot is back on `jxxghp/moviepilot-v3` with CloakBrowser. The facts
and the reasoning below are kept as the record.** Relates to **ADR-0002** in the cfsolve repo (the
service keeps no state between requests), **ADR-0025** (Egress Identity — the label this pair
deliberately does NOT carry), **ADR-0026** (the image is written as upstream publishes it),
**ADR-0030** (the edge — which this name never reaches). Second app after `smtp-relay` with no
HTTPRoute and no dep on `edge`.

## The problem

MoviePilot signs into PT sites daily. Those sites sit behind two kinds of Cloudflare challenges:
a token-shaped Turnstile widget on their login form, and a cookie-shaped challenge page that issues
`cf_clearance`. Neither can be answered by a plain HTTP client, and the previous answer in this
ecosystem — FlareSolverr — runs a headless browser for every solve.

`cfsolve` (own build, `ghcr.io/2017fighting/cfsolve-server`) solves both without a browser: a
stateless Rust HTTP service, env-only config, ~250 MiB per solve, no DB and no session. Its own
ADR-0002 fixed the contract before this deployment existed: every request carries its own `proxy`
and `profile`, and the service keeps nothing — no session id, no cookie jar, no cached clearance —
because a clearance is bound to the IP + User-Agent it was obtained from, and only the caller knows
which exit its subsequent requests use.

## The decision

**D1 — Cluster-only, no Gate Class.** `apps/cfsolve` is a ClusterIP Service and nothing else: no
HTTPRoute, so the registry row carries no `edge:` (lint reads the class only on rows that own a
route), no Access application, no WAF skip, no ext-auth bypass entry. The caller is a pod, and the
service is reachable at `http://cfsolve.cfsolve.svc:8080` — a name no browser ever resolves. This
is `smtp-relay`'s shape, not `flux-webhook`'s: a `machine` row would have been correct for a
crawler that lived outside the cluster, and that is not where the caller is.

**D2 — The token is the only gate, and it is set.** With no edge in front, `CFSOLVE_SERVER_TOKEN`
(SOPS, reloader-rolled) is what stops this pod being an open relay: a solver sends arbitrary
requests from its own exit to whatever URL the body names. Upstream starts with the token unset and
only WARNs; here the secret exists before the first deploy. The caller's bearer is a MIRROR, not a
copy: `cfsolve-secret` carries the three reflector annotations (regex `^moviepilot$`) and
moviepilot reads key `CFSOLVE_SERVER_TOKEN` as its `CFSOLVE_TOKEN` via `secretKeyRef` — the
Role-Password Mirror pattern applied to a non-DB secret. Rotation is a single `sops edit` that
propagates to both pods; a second copy in `moviepilot-secret` would drift, and the symptom of a
drifted copy is `code=unauthorized` on every solve.

**D3 — The Solve Pair shares an exit by declaring nothing.** A clearance is valid only from the
exit that obtained it, so MoviePilot's later requests must leave from the same address cfsolve's
solve used. In this cluster that is achieved with NO manifest on either side: both pods carry
**Proxied Egress** by default (the router's transparent proxy, CONTEXT.md "Egress"), and neither
carries an **Egress Identity** label. The caller sends `proxy: "direct"` — which in cfsolve means
"no per-request proxy", NOT Direct Egress in this repo's vocabulary; the router still owns the exit.
The trap this records: adding `home-ops.internal/egress: direct` to ONE of the two silently
invalidates every clearance the other obtains. Add it to both or neither. No lint check exists —
the relation is two absences, and nothing is assertable; the HelmRelease headers carry it instead.

**D4 — `MAX_CONCURRENCY=2` with a 1 GiB limit.** Upstream's bound is `floor((GiB − 0.1) / 0.4)`;
the default pairing is 4 + 2 GiB. Daily sign-ins need one in-flight solve, and the cluster's node
memory is the scarce resource (ADR-0036), so the smallest pairing that still leaves headroom for
the ~474 MiB the allocator retains after a few serial solves is the right one.

**D5 — `0.1.0`, tracked by the existing Renovate rule.** The image tag is bare semver (the git tag
is `v0.1.0`, the image tag is not); the `ghcr.io/2017fighting/**` packageRule's regex versioning
accepts both forms and the builtin `helm-values` manager scans `apps/**/helmrelease.yaml`, so
unlike punch-controller this needs no custom manager.

## Consequences

- A router change to the transparent proxy is a cfsolve change: the engine verifies
  `challenges.cloudflare.com` against system roots and its ClientHello IS the fingerprint, so a
  stack that starts terminating TLS breaks every solve with `upstream_unreachable` while the pod
  stays Ready. The POST smoke test in `apps/cfsolve/helmrelease.yaml` is the probe for that.
- The service's `/metrics` (Prometheus text, same port, bearer-exempt) is ClusterIP-only and
  unscraped; a `VMServiceScrape` is one file away if the queue/build families earn a dashboard.
- Scaling `MAX_CONCURRENCY` is a two-field change (env + memory limit) that must keep D4's
  inequality; the formula lives in the HelmRelease header.

## Alternatives rejected

- **A public `machine`-class name.** Correct for an out-of-cluster crawler, wrong for this one: a
  zone WAF skip and a bearer-authenticated open relay on the internet, to serve a caller that can
  reach a ClusterIP.
- **FlareSolverr.** A browser per solve — hundreds of MiB and seconds of startup for what cfsolve
  does with one HTTP client and a profile file.
- **An Egress Identity label on cfsolve "for a clean exit".** It would break the Solve Pair: the
  clearance would be bound to a pool address MoviePilot does not send from.
