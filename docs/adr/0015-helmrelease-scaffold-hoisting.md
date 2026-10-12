# Recommendation: hoist the HelmRelease spec scaffold into the registry template; leave the values in the app file

Status: Recommendation (2026-10-12). **Not implemented** — this ADR records the assessment that
issue #73 asked for, so the decision can be made and later audited against the numbers rather
than re-derived. Nothing described under "What would change" is true on disk today.

Every `apps/*/helmrelease.yaml` repeats the same `spec`-level scaffold — `spec.releaseName`,
`spec.targetNamespace`, `spec.interval`, `spec.chartRef`, `spec.valuesFrom` — where each field is
either a constant or a pure function of the application's name. The investigation asked whether
hoisting that into the App Registry's rendered Kustomization is worth it, and where the line
should be. It is, for that scaffold; **not** for `values`.

## What the investigation actually found

Measured over every `apps/*/*helmrelease.yaml` — **31 files, 3,810 lines** (the dataset is 31,
not 30: `apps/glance/glance-helmrelease.yaml` does not match an `apps/*/helmrelease.yaml` glob,
which is why lint's own helper globs `*helmrelease.yaml`). Each figure below is a count over
those files; the `values:` share counts lines below each file's `values:` key, and the scaffold
share counts lines whose key is fixed across all 31 or derived from the app's name.

The categories below partition the 3,810 lines — each line is counted once, and they sum
exactly:

| | lines | share |
|---|---|---|
| everything under `values:` | 2,492 | 65% |
| comments (418 leading blocks + 277 inline) | 695 | 18% |
| the five hoistable fields and their subtrees | 341 | 9% |
| `apiVersion` / `kind` / `metadata` — must stay (see below) | 186 | 5% |
| `timeout` / `install` / `upgrade` | 23 | 1% |
| `---` document markers | 31 | 1% |

(The first draft of this ADR counted "everything below `values:`" as 2,669 and comments as a
separate 695 — double-counting the comments that sit inside the values block. This table is a
true partition instead.)

The candidate for hoisting is **341 lines, 9% of the file mass (~11 lines per file)** — not the
1,126-of-7,122 skeleton the parent ticket originally estimated, which predated the removal of the
namespace files and the edge-parentref component lines. Three findings decided the boundary:

1. **The bulk is not duplication, and it is not the scaffold.** 65% of the lines live under
   `values:`, and the parts of it that *are* shared are shared only partially. 23 leaf paths
   appear with an identical value in ≥10 apps (`image.pullPolicy: IfNotPresent` in all 29 that set
   it, `service.main.controller: main` in 28, the reloader annotation in 28, `readiness.enabled:
   true` in all 24 that set it, Glance tab annotations in 17-18). Hoisting all of them would remove
   ~439 lines — more than the scaffold — but each one
   would become a value the reader cannot see in the app file it belongs to.
2. **The comments are the file's real content, and they cannot be hoisted.** 695 lines — 18% —
   are comments, and they carry migration history, image-pin rationale, storage decisions and the
   reason a probe or a mount is shaped the way it is. They are irreducibly per-app, and they are
   the thing a reader opens the file for.
3. **The remaining per-app values are genuinely per-app, and few apps would override anything.**
   Of the 31 apps, 29 set `image.pullPolicy` to the same value, so hoisting it makes the shared layer the de facto
   specification and demotes the exceptional apps to overrides — the inverse of what the file is
   for. Only 2-9 apps would ever override any given shared leaf.

## What would change, and what would not

**Hoisted into the registry template's `spec.patches`** (all five vary only by being the app's
name, or not at all): `spec.releaseName`, `spec.targetNamespace`, `spec.interval: 30m`,
`spec.chartRef`, and the three-line `spec.valuesFrom` block naming `<app>-workload-profile`.

**NOT hoisted, and this is the part the first draft of this ADR got wrong:** `apiVersion`, `kind`,
`metadata.name` and `metadata.namespace` must **stay in the app file**. App directories are plain
build roots, and kustomize-controller generates the `kustomization.yaml` by autodetecting
Kubernetes manifests — a file without `apiVersion` and `kind` is **not recognised as a manifest
and is dropped from the build entirely** (verified: autodetecting a directory whose only file
lacks them produces an empty `kustomization.yaml`, and `kustomize build` then errors
`kustomization.yaml is empty`). Keeping them is also what gives the patch something to target.
They cost ~4 lines per file (186 total, including the `metadata:` and `spec:` keys) and cannot be moved.

**NOT hoisted: the entire `values:` block, and every comment.**

So the real reduction is **341 lines fleet-wide (9%), ~11 per file** — the `spec`-level
fields only. That is a smaller prize than the ticket's framing implied, and the honest number to
weigh against the reader cost below.

## Decision

**Recommendation: hoist the five `spec`-level scaffold fields. Change nothing else.** That would remove pure boilerplate
with no reader-visible loss: none of those fields carries per-app meaning, and `releaseName` /
`targetNamespace` vary *only* because they are the app's name. One exception needs handling:
`qbittorrent-private` renders `releaseName: qbittorrent`, so that single row needs an explicit
override (or a row field) — its `values` are unaffected either way.

## Considered Options

- **Hoist the `spec` scaffold into the registry template's `spec.patches` (chosen).** The registry
  already renders each app's Kustomization, and a Flux Kustomization's own `spec.patches` merges
  into the objects it builds. Verified against the pinned versions, not assumed:
  - `<< inputs.name >>` **does** resolve inside a patch body. A probe ResourceSet with two rows
    rendered `releaseName`, `targetNamespace` and the `<app>-workload-profile` ConfigMap name per
    row (`qui` vs `hath`), so the name-derived fields can genuinely be templated once.
  - The patch **deep-merges** into the HelmRelease rather than replacing it. Verified by patching
    `releaseName` and `values.controllers.main.containers.app.image.pullPolicy` onto `apps/qui`:
    the app's `image.repository`, `image.tag`, `persistence` and `service` all survived, and only
    the patched leaves changed.
  - A patched field **wins** over the same field written in the app file (a test `interval: 99h`
    in the patch beat the app's `30m`). That is exactly why this hoists only fields no app needs
    to vary — the mechanism is not safe for values a future app might want to set.
  - **Output-neutrality checked for all 31 apps**, including `glance` (whose file is named
    `glance-helmrelease.yaml` and which the first draft of this ADR missed entirely): stripping the
    five fields from each file and merging the template patch back reproduces the original document
    exactly, **31 of 31**, once `qbittorrent-private` gets its documented `releaseName` override.
    Also confirmed end-to-end for `bark` through
    `flux build kustomization` with a stripped file on disk — the rebuilt HelmRelease carries the
    original `releaseName`, `targetNamespace`, `interval`, `chartRef`, `valuesFrom` and an
    untouched `values:` block.
- **Hoist the 23 shared `values:` leaves too.** Rejected. It is the larger reduction (~20% combined with the scaffold)
  and the mechanism supports it — `valuesFrom` entries merge in order, later overwriting earlier,
  then inline `values` overwrite those, so a shared preset could sit *before* the workload-profile
  ConfigMap and still be overridden per app. Rejected because it hides the effective probes, pull
  policy and service keys from the file a reader opens, and because 29 of 31 apps sharing a value
  means the shared layer becomes the spec, not a default.
- **Generate each HelmRelease from the registration row.** Rejected as out of scope, and it is the
  larger question #69 already identified: it would require the row to express every app's image,
  ports, persistence and mounts. It is the only way to reach the acceptance criterion in the parent
  ticket that asked for "no file repeats its name as a literal", which is why that criterion was
  recorded as unmet rather than attempted here.
- **Leave the files alone.** Rejected: the scaffold is genuinely machine-derivable, the mechanism
  is verified, and the alternative is 31 copies of the same five fields drifting independently.

## Consequences

Under this proposal:

- Each app file **would lose** its `spec.releaseName`, `spec.targetNamespace`, `spec.interval`,
  `spec.chartRef` and `spec.valuesFrom` — ~11 lines, roughly a sixth of a small file like `bark`
  (63 lines) and a fifteenth of a large one. Its `apiVersion`, `kind`, `metadata` block,
  `values:` block and comments all stay.
- A reader **would need to know** that those five fields come from the registry template. That is
  the cost, and it is bounded: they are the fields no app varies, and the template is one file
  with one comment explaining it. The add-app skill and `CONTEXT.md` would have to say so, and
  lint should eventually reject the block reappearing the way it rejects a re-added
  `kustomization.yaml`.
- Implementing it **would add** a second patch to `spec.patches`, which already carries the
  HTTPRoute edge identity — an existing mechanism, not a new one.
- The 695 comment lines and the 65% that is `values:` are untouched. Any future proposal to shrink
  these files further should start from those two facts, not from the scaffold.

## Why this is not linked from CONTEXT.md yet

Every ADR reference in `CONTEXT.md` points at a shipped mechanism. This one describes a
proposal, so adding a pointer would read as "the repo works this way" — the exact failure
(superseded prose) that several tickets in this repo exist to repair. The link belongs there
in the change that implements the hoist, together with the lint assertion that rejects the
scaffold reappearing, so the glossary and the enforcement land together.
