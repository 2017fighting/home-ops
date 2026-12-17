# ConfigMap Python blocks are generated from same-directory `.py` sources

Status: Accepted (2026-12-17). It amends the "stdlib Python in a ConfigMap" phrasing of
[ADR-0057](0057-iscsi-tiers-and-the-reaper-that-bounds-recovery-points.md) and
[ADR-0086](0086-hath-cache-fill-through-in-cluster-proxy.md), and the implementation record of
[ADR-0025](0025-egress-identity-from-the-cni.md). The runtime form is unchanged: every shipped
program still runs on `library/python:*-alpine` with the ConfigMap mounted at `/app` (or
`/scripts`), stdlib only, no repo-owned image and no registry push.

## The problem

Seven programs shipped inside ConfigMap `data.<name>.py` blocks:
`egress-canary/configmap.yaml` (`canary.py`), `hath/egress-proxy-configmap.yaml` (`proxy.py`),
`qbittorrent/configmap.yaml` (`init_conf.py`, `announce.py`, `warm.py`),
`rauthy-pam-sync/configmap.yaml` (`sync.py`) and `cnpg-reaper/configmap.yaml` (`reaper.py`).
A block scalar is a poor source of truth:

- editing Python inside YAML is indentation-sensitive and gets no editor or linter help —
  `ruff` could only read it through `scripts/embeddedpy.py --check`'s extract-to-scratch pass,
  and five test suites loaded their subject through the same extractor;
- each program's rationale sat in the ConfigMap header, split from the code it explains;
- `oxfmt` treats a `data:` scalar as opaque and can re-indent it without the outer document
  noticing — the hazard `scripts/embeddedyaml.py` was written for.

## The decision

- **The source of truth is a sibling `.py` file** named by the key, next to its manifest:
  `data.<name>.py` ↔ `<manifest directory>/<name>`. No mapping table exists.
- **`scripts/embeddedpy.py` renders the block from that source.** `--write` rewrites only the
  generated region — a marker comment above the key, the key line, and the body indented four
  spaces with blank lines empty (the shape `oxfmt --check` is idempotent on) — and keeps the
  manifest's header prose and every other `data` key byte-for-byte.
- **The no-argument run is a byte-exact drift check** answering the audit family's `Outcome`
  contract (0 one clean line on stdout, 1 findings on stderr, 2 when discovery finds nothing).
  It is its own stage, `validate:embeddedpy`, in `validatescope.TREE_STAGES`, so a reduced
  pre-push still runs it. The check is bidirectional across `apps/` and `infrastructure/`: a
  ConfigMap key without its `.py` source, a tracked `.py` no ConfigMap claims (orphan), two
  blocks claiming one source, and a block that is not a literal scalar are findings too.
- **The runtime stays a ConfigMap-mounted stdlib script.** A canary or a reaper that needs its
  own image, registry push and digest pin still costs more to keep alive than the thing it
  watches (ADR-0025, ADR-0057, ADR-0086).
- **Program rationale moves into the `.py` module docstring**; the ConfigMap header keeps only
  manifest-level facts (mount path, ports, reloader, RBAC).
- **The gates follow the source layout.** `validate:ruff` is `ruff check .` over real `.py`
  files; the extract-to-scratch path is gone. The five program suites load their `.py` through
  `harness.load_shipped_module()`, and `scripts/tests/test_embeddedpy.py` is rewritten as the
  generator's contract suite.

## Considered Options

- **kustomize `configMapGenerator` with `files:`** — rejected: app directories are plain build
  roots (#72), and a `kustomization.yaml` reappearing there is a lint finding; a generated-name
  suffix would also not be rewritten inside a HelmRelease's values block (the ConfigMap name a
  chart value references is not a kustomize name reference), and infrastructure and app
  directories would diverge in mechanism.
- **A repo-owned image per program** — rejected for the reason the three ADRs above already
  state: the push/digest upkeep exceeds the program.
- **Keep the YAML inline, extract only for linting** — rejected: it leaves editing, rationale
  and formatter hazards where they were.
- **Hand-kept YAML plus a check, no `--write`** — rejected: every script edit would mean hand
  re-indenting the block; `--write` is the same pattern `scripts/lancache-zones.py` already
  uses for the regenerated Corefile list (ADR-0005).

## Consequences

- After editing a shipped `.py`, run `uv run scripts/embeddedpy.py --write` to update its
  ConfigMap block; `validate:embeddedpy` fails the push if the two disagree.
- Adding a shipped program means adding the sibling `.py` and the ConfigMap key — nothing to
  register — and deleting a program's ConfigMap key while keeping the `.py` now fails as an
  orphan instead of going unnoticed.
- The ConfigMap YAML is generated artifact for its `*.py` keys: the marker line says so, and a
  reviewer reads the `.py` diff rather than the re-indented block.
