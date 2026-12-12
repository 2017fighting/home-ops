# YAML key-order conventions

Field order for every YAML manifest in the repo — and most of it now lives where it is **enforced**, not here:

- **Structural order** — top level (`apiVersion` → `kind` → `metadata` → `spec` → `status`) and the order inside `metadata` — is `scripts/lint.py` **check 20**. The two sequences are `TOP_LEVEL_ORDER` and `METADATA_ORDER` in `scripts/checks/docs_order.py`; read them there, and read the check's `VENDORED` table before reordering an upstream copy.
- **Namespace presence** — every namespaced object names its namespace — is `scripts/buildroots.py`'s namespace guardrail (the `validate:checks` pass renders and judges in one process), judged on the render, where the schemas know which kinds are namespaced.
- **Per-kind field order** (an app-template HelmRelease's value tree, an HTTPRoute, a PVC, …) **no check models.** Mirror a recent real file in the same directory rather than inventing an order: `oxfmt` does not sort keys, and a diff that reorders one is noise somebody will ask about.

## File header comment

Every manifest starts with a `#` comment block (after the leading `---`) describing what the resource is and noting anything unusual — image variant, deps, what's SOPS'd. Mirror `apps/moviepilot/helmrelease.yaml` or `apps/jellyfin/helmrelease.yaml`. One line is fine for trivial resources.

## What NOT to sort

- **Values inside `configMap.data.*`** that are embedded config strings (e.g. an app's YAML/INI blob stored as a string) — leave the embedded content as-is. The formatter does not honour this: it re-indents a block scalar's lines when it reflows around it, the outer file stays valid, and only the string breaks. A `data` key named `*.yml`/`*.yaml` is therefore parsed on its own by `scripts/embeddedyaml.py` (`validate:embeddedyaml`; pre-commit's `embedded-yaml` row reads the staged tree) — if it names YOUR key after an `oxfmt --write`, re-indent the block to its neighbours and check again.
- **`env`/`data` maps** where order is meaningful to the image (rare; if an app's docs say order matters, leave it).
