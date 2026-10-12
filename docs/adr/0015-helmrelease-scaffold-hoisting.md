# The HelmRelease scaffold is hoisted into the registry template; the values are not

Status: Recommendation (2026-10-12). Not yet implemented — this ADR records the assessment
that issue #73 asked for, so the decision can be made and later audited against the numbers
rather than re-derived.

Every `apps/*/helmrelease.yaml` repeats the same top-level scaffold — `apiVersion`, `kind`,
`metadata.name`/`metadata.namespace`, `spec.releaseName`, `spec.targetNamespace`,
`spec.interval`, `spec.chartRef`, `spec.valuesFrom` — where each field is either a constant
or a pure function of the application's name. The investigation asked whether hoisting that
into the App Registry's rendered Kustomization is worth it, and where the line should be. It
is, for the scaffold; **not** for `values`.

## What the investigation actually found

Measured across all 30 files (3,717 lines). Each figure is a count over those files — the
`values:` share is the number of lines below each file's `values:` key, and the scaffold share
is the lines whose key is fixed across all 30 or derived from the app's name:

| | lines | share |
|---|---|---|
| inline comments | 681 | 18% |
| strictly fixed, identical in all 30 files (`interval: 30m`, `chartRef`, `valuesFrom`) | ~192 | 5% |
| name-derivable scalars and the rest of the top-level scaffold | ~90 | 2% |
| **everything under `values:`** | **2,615** | **70%** |

The candidate for hoisting is therefore **~7-8% of the file mass**, not the 1,126-of-7,122
skeleton that the parent ticket originally estimated — that figure predated the removal of the
namespace files and the edge-parentref component lines.

Three findings decided the boundary:

1. **The bulk is not duplication, and it is not the scaffold.** 70% of the lines live under
   `values:`, and the parts of it that *are* shared are shared only partially. 23 leaf paths
   appear with an identical value in ≥10 apps (`image.pullPolicy` in 28, `service.main.controller`
   in 27, the reloader annotation in 27, four probe settings in 20-23, Glance tab annotations in
   17-18). Hoisting all of them would remove ~430 lines — more than the scaffold — but each one
   would become a value the reader cannot see in the app file it belongs to.
2. **The comments are the file's real content, and they cannot be hoisted.** All 681 comment
   lines are inline (there are no leading blocks left). They carry migration history, image-pin
   rationale, storage decisions and the reason a probe or a mount is shaped the way it is. They
   are irreducibly per-app, and they are the thing a reader opens the file for.
3. **The remaining per-app values are genuinely per-app, and few apps would override anything.**
   Of the 30 apps, 28 share `image.pullPolicy`, so hoisting it makes the shared layer the de
   facto specification and demotes the exceptional apps to overrides — the inverse of what the
   file is for. Only 2-9 apps would ever override any given shared leaf.

## Decision

**Hoist the top-level scaffold only. Leave `values:` entirely in the app file.**

Moving the scaffold removes ~9-11 lines of pure boilerplate per file with no reader-visible
loss: none of those fields carry per-app meaning, and `releaseName`/`targetNamespace` vary
*only* because they are the app's name (`releaseName` differs from the directory name in exactly
one app, `qbittorrent-private` → `qbittorrent`, so that single row needs an explicit override).
The `values:` block stays exactly where it is, comments included.

## Considered Options

- **Hoist the scaffold into the registry template's `spec.patches` (chosen).** The registry
  already renders each app's Kustomization, and a Flux Kustomization's own `spec.patches` merges
  into the objects it builds. Verified against the pinned versions, not assumed:
  - `<< inputs.name >>` **does** resolve inside a patch body. A probe ResourceSet with two rows
    rendered `releaseName`, `targetNamespace` and the `<app>-workload-profile` ConfigMap name
    per row (`qui` vs `hath`), so the name-derived fields can genuinely be templated once.
  - The patch **deep-merges** into the HelmRelease rather than replacing it. Verified by
    patching `releaseName` and `values.controllers.main.containers.app.image.pullPolicy` onto
    `apps/qui`: the app's `image.repository`, `image.tag`, `persistence` and `service` all
    survived, and only the patched leaves changed.
  - One consequence to record: a patched field **wins** over the same field written in the app
    file (a test `interval: 99h` in the patch beat the app's `30m`). That is exactly why this
    ADR hoists only fields no app needs to vary — the mechanism is not safe for values a future
    app might want to set.
  - **Output-neutrality checked for all 30 apps**, not extrapolated from one: stripping the
    listed fields from each file and merging the template patch back reproduces the original
    document exactly (0 of 30 differ). Also confirmed end-to-end for `bark` through
    `flux build kustomization` with a stripped file on disk — the rebuilt HelmRelease carries
    the original `releaseName`, `targetNamespace`, `interval`, `chartRef`, `valuesFrom` and an
    untouched `values:` block.
- **Hoist the 23 shared `values:` leaves too.** Rejected. It is the larger reduction (~19%
  total) and the mechanism supports it — `valuesFrom` entries merge in order, later overwriting
  earlier, then inline `values` overwrite those, so a shared preset could sit *before* the
  workload-profile ConfigMap and still be overridden per app. Rejected because it hides the
  effective probes, pull policy and service keys from the file a reader opens, and because 28 of
  30 apps sharing a value means the shared layer becomes the spec, not a default.
- **Generate each HelmRelease from the registration row.** Rejected as out of scope, and it is
  the larger question #69 already identified: it would require the row to express every app's
  image, ports, persistence and mounts. It is the only way to reach the AC in the parent ticket
  that asked for "no file repeats its name as a literal", which is why that AC was recorded as
  unmet rather than attempted here.
- **Leave the files alone.** Rejected: the scaffold is genuinely machine-derivable, the
  mechanism is verified, and the alternative is 30 copies of the same eight fields drifting
  independently.

## Consequences

- Each app file loses its `apiVersion`/`kind`/`metadata`/`releaseName`/`targetNamespace`/
  `interval`/`chartRef`/`valuesFrom` block — roughly a third of a small file like `bark` (63
  lines) and a tenth of a large one. What remains is the `values:` block and its comments.
- A reader must now know that the scaffold comes from the registry template. That is the cost,
  and it is bounded: the fields affected are ones no app varies, and the template is one file
  with one comment explaining it. The add-app skill and `CONTEXT.md` must say so, or the next
  reader will re-add the block (which lint should then reject, the way it rejects a
  `kustomization.yaml` reappearing).
- `spec.patches` is already used by the same template for the HTTPRoute edge identity, so this
  adds a second patch to an existing mechanism rather than a new one.
- `qbittorrent-private` needs its `releaseName: qbittorrent` kept as an explicit override, or
  the row needs a field for it. Its `values` are unaffected either way.
- The 681 comment lines remain the file's substance. Any future proposal to shrink these files
  further should start from the fact that they are 70% values and 18% comments, neither of which
  the scaffold hoist touches.

## Why this is not linked from CONTEXT.md yet

Every ADR reference in `CONTEXT.md` points at a shipped mechanism. This one describes a
proposal, so adding a pointer would read as "the repo works this way" — the exact failure
(superseded prose) that several tickets in this repo exist to repair. The link belongs there
in the change that implements the hoist, together with the lint assertion that rejects the
scaffold reappearing, so the glossary and the enforcement land together.
