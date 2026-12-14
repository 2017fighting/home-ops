# One image is built from a fork: Casdoor's forward-auth needs four lines upstream, and a whole-site public path one more

Status: Accepted (2026-12-13). **Amended 2026-12-14: the binary carries two patches, not one, and
the PR that offered the first is closed** — upstream took that half its own way (`74de0513`), the
second half is offered as [casdoor/casdoor#6189](https://github.com/casdoor/casdoor/pull/6189), and
the exit below now names both. It amends [ADR-0026](0026-registry-retired-images-from-upstream.md)
(the rule this repo runs on) for exactly one image, with an exit condition written into the same
paragraph. It is the second half of a decision [ADR-0078](0078-the-gate-answers-from-casdoor.md)
already made — "the gate answers from Casdoor" — and it answers what that ADR's alternatives
listed as the fork-versus-shim question.

## The problem

ADR-0078 moves Ext Auth from Authelia to Casdoor's `/api/forward-auth`. Measured on the live edge
while building that switch, the endpoint has three inputs Envoy does not provide:

| Casdoor reads | Envoy's ext_authz sends | Consequence |
| --- | --- | --- |
| `X-Forwarded-Host`, else `X-Original-URL` | neither — and `headersToExtAuth` copies only what the request carries, so the edge cannot add one | **400 on every gated name** |
| `X-Forwarded-Uri` / `X-Original-URL`'s path | neither | `uri` defaults to `/`, so `publicPaths` matches whole sites and `/caswaf-handler` — **the callback that completes a login** — never runs |

That is not an Envoy defect: Traefik's `forwardAuth`, Caddy's `forward_auth` and nginx's
`auth_request` all set one of those headers, and Casdoor is written for them. Nor is it fixable on
this side: an `earlyRequestHeaders` mutation is visible to the backends and **not** to the
ext-authz subrequest (measured — a header whose value interpolated to `P/ext/deep?q=1` at the
backend never reached the auth server), and `pathOverride` *replaces* the path with a constant
rather than preserving it.

Both values are already in the subrequest. Its own `Host` is the original host, and its path is
the mount point plus the original path — Casdoor's access log shows the ext-auth request as
`GET /api/forward-auth/caswaf-handler`. Upstream simply does not read them.

## The decision

**One image, `ghcr.io/2017fighting/casdoor`, built from the pinned upstream image with only
`/server` replaced**, and pinned in the HelmRelease by tag **and** digest. The binary comes from
`2017fighting/casdoor@forwardauth-image` — the branch the workflow below checks out; the older
`@forward-auth-from-subrequest` is only where the first patch was offered — and that branch is
upstream `master` (2026-12-13) plus TWO behaviour commits and the three CI commits that build them:

1. the two fallbacks and the filter pattern below (9 lines of behaviour, 3 tests), offered as
   [casdoor/casdoor#6186](https://github.com/casdoor/casdoor/pull/6186) and answered upstream by
   `74de0513`;
2. **a whole-site public path is public whatever the encoding.** `isSitePublicPath` refuses a URL
   whose `url.RawPath` is set — a path-confusion guard — and it applied that guard to a
   `publicPath` of `/` as well, where there is nothing to confuse. A browser re-encodes what it
   does not have to (`@` → `%40`, which is not the canonical escaping, so Go sets `RawPath`), so a
   Site with `publicPaths: ["/"]` answered a **login redirect** for Jellyfin's own asset names
   (`/web/node_modules.%40jellyfin.sdk.bundle.js`) and the web client could not load its own
   bundle. Offered as [casdoor/casdoor#6189](https://github.com/casdoor/casdoor/pull/6189).

The first commit's behaviour:

```go
const (
    ForwardAuthPath        = "/api/forward-auth"    // main.go registers the filter with this
    ForwardAuthPathPattern = "/api/forward-auth/*"  // …and with this; see below
)

host := ...X-Forwarded-Host...
if host == "" { host = r.Host }

uri := r.Header.Get("X-Forwarded-Uri")
if uri == "" { uri = strings.TrimPrefix(r.URL.RequestURI(), ForwardAuthPath) }
```

The second constant is the part that took a second build to find: beego matches a filter
pattern with `path.Match`, which is exact, so the appended shape
(`/api/forward-auth/caswaf-handler`) never reached the filter at all — it fell through to the
API router and answered `{"status":"error","msg":"Unauthorized operation"}`. The first image
carried only the fallbacks and had exactly that symptom. Reading the subrequest's path is
worth nothing if the filter is never invoked for it.

Everything else in the image — `web/build`, `conf/app.conf`, `docker-entrypoint.sh`, the base
layer — is `casbin/casdoor:v4.37.0`, because the build copies the new binary onto the upstream
image rather than re-running its Dockerfile. A rebuild of the frontend would be a second thing to
trust, and this change cannot touch it.

What happened to #6186: hsluoyz closed it on 2026-12-13 — its filter registration still missed the
appended subrequest path — and replaced it with upstream `74de0513` on `master`, the same two
fallbacks plus `InsertFilter(ForwardAuthPath+"/*")`. Ours carries that registration as
`ForwardAuthPathPattern` for the same reason, so the two are behaviourally the same; #6189 has no
upstream counterpart. **Neither is in a release tag**: the newest is `v4.37.0` (2026-12-12), which
is older than `74de0513`.

One thing the tag understates, said here so a future base bump is not read as a re-tag: `v4.37.0`
is the base IMAGE. The Go binary is the branch head, and that was upstream `master` on 2026-12-13 —
including the five master commits made after the tag. Bumping the base means rebasing and
rebuilding, not only changing the tag.

**It is built by the fork's own workflow**, not on the operator's laptop:
`.github/workflows/forwardauth-image.yml` on branch `forwardauth-image` compiles the binary on a
runner, builds the overlay and pushes `ghcr.io/2017fighting/casdoor-forwardauth:<base>-forwardauth-<run>`,
printing the digest its log is the record of. (The first attempts were local builds pushed through
a proxy, which stalled on one large layer and made the image unreproducible besides; the workflow's
own push then needed a `write:packages` secret, because a package first created outside Actions is
not linked to the repository and this fork's workflow token is read-only by default.)

## What this costs, and the exit

- **Renovate stops tracking Casdoor.** The image repository is no longer `casbin/casdoor`, so the
  dependency bot that keeps every other app current has nothing to bump. The cost is bounded by
  the exit below; until then, an upstream Casdoor release is a deliberate act (rebase the branch
  onto the new tag, rebuild, re-test) rather than an automerge.
- **One image in this repo comes from a fork.** ADR-0026's claim was that upstream images with a
  pinned tag remove the mirror's whole class of failure. A fork adds back the smallest possible
  piece of it: a build only we can reproduce. The digest pin is what keeps it from becoming "the
  cluster runs whatever the tag meant that day".
- **The package is private.** Fine, and deliberately not a third credential: the nodes already
  authenticate to ghcr as `2017fighting` with `read:packages` (ADR-0029).

**Exit condition, stated as a condition rather than a hope:** when a Casdoor release tag contains
`74de0513` (or an equivalent) **and** #6189 (or an equivalent), the HelmRelease row returns to
`casbin/casdoor:<tag>@sha256:…`, the fork branch is deleted, and this ADR is annotated "closed" —
the same shape ADR-0026 itself used when the registry retired. One half is not enough: a tag with
the forward-auth fix alone still answers a login redirect for Jellyfin's own assets, which is a
regression the fork exists to avoid.

## Alternatives rejected

- **A shim in front of Casdoor** (nginx/Caddy rewriting the three headers). It works and needs no
  fork, but it puts a proxy whose whole job is four header lines on the path of every request the
  edge gates — a new failure mode in the one place ADR-0030's `failOpen: false` makes fatal, and a
  component nobody else in the cluster has.
- **Wait for upstream and keep Authelia as the gate meanwhile.** That is the status quo, and it is
  a real option: the OIDC half is done and Authelia's gate is not broken. Rejected because the
  operator's goal is Authelia's retirement, and the wait has no date.
- **Drop `publicPaths` and the callback from the gate's needs.** Neither is optional: the callback
  is a login, and `publicPaths` is the bypass mechanism for 21 of the 26 names.

## Verification

The image is verified in place of the old one, not instead of it: the Casdoor pod must come up on
the new digest, serve `/api/health`, keep every OIDC client working (a token fetched from the
issuer and its claims compared), and then — the reason the patch exists — a route-scoped
`SecurityPolicy` on a bypass name must answer **401 for a non-root path** (`/ext` on a Site whose
`publicPaths` is `["/"]`). Before the patch that request answered 200, because the path had
collapsed to `/`.
