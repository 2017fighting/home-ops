---
# A render's identity is one manifest record

Status: Accepted (2026-12-22). It amends the `--render-all` contract of
`scripts/buildroots.py` (#335, #477) and the consumer side of `scripts/validate.sh`'s offline
judges. The proposal is GitHub issue #46, the second candidate from the 2026-12-22
`scripts/` architecture review. It defines no new term in `CONTEXT.md`; `manifest.json` is the
pass's own file format.

## The problem

The renderer builds a record per root (`buildroots.Rendered`) and then threw it away at the
process boundary. It invented a filename that encoded the root (`042__apps__qui.yaml`), and the
next process reconstructed the root by parsing that string back — plus two hardcoded special
cases in `server-dry-run.py` (`root_of` and `SUBSTRATE_RENDER`). The seam kept only the name,
so identity was a spelling convention rather than data.

Two consequences followed:

1. **A fail-open the shell encoded.** `scripts/validate.sh` gated BOTH the schema pass and the
   admission pass on the *conform directory* being non-empty, then ran admission over the full
   render directory. An all-ciphertext tree leaves the conform directory empty, so admission
   was skipped for a render that was not empty — a path that cannot even be expressed once the
   conform set is a field of the record.
2. **Two spellings of "which files apply in a plain app directory"** with nothing linking
   them: `buildroots.render_dir` synthesised a plain root from its direct `*.yaml` entries
   (`.yml` and nested directories invisible), while `scripts/checks/roots.py` independently
   flagged `.yml` files and nested directories as "applies in the cluster, never rendered
   offline". Editing one said nothing about the other.

## The decision

- **One manifest per pass.** `buildroots.py --render-all` writes `<out_dir>/manifest.json`
  beside the renders, in render order. Each record carries `file` (basename only, `000.yaml`),
  `kind` (`root` or `resourceset`), `root` (repo-relative path, null for a ResourceSet),
  `name` (ResourceSet name, null for a root), `conform` (the file in the conform directory, or
  null when the render had nothing an offline judge may see), and `failure` (the failure
  header, or null). Render files on disk keep only the index in their name; kubeconform still
  receives paths, so the conform directory mirrors the index (`<conform>/000.yaml`).
- **Consumers read the record, not the name.** `server-dry-run.py` reads
  `<rendered-dir>/manifest.json`; `root_of()` is deleted rather than ported. The Hardlink
  Substrate is the record with `kind == "resourceset"` and `name == "hardlink-substrate"`, so
  no filename suffix survives in either consumer. A missing or unparseable manifest is exit 2
  ("cannot run"), never a silent no-exemption pass; renders and records must match one-to-one.
- **The manifest's record count gates admission.** `validate.sh` reads the count through
  `scripts/rendermanifest.py --count` and runs `server-dry-run.py` over the full render
  directory whenever the manifest has at least one record. An all-ciphertext tree still reaches
  admission; the schema pass skips it with a stated reason on stderr rather than deciding
  admission too.
- **One plain-root listing rule.** `buildroots.PlainRootListing` states both halves once:
  `files` is what the offline pass renders, and `yml` / `subdirs` are what Flux autodetects
  that the flat `*.yaml` listing misses. `checks/roots.py` reports the `.yml` and nested
  directory cases from that same record, so the verdict (both remain lint errors) is decided in
  one place. The `.yml` / nested consequence is unchanged.
- **The offline-judge split stays in `rendereddocs`.** `rendereddocs.conform_text` turns the
  already-parsed documents into the conform half and its withheld count, without re-parsing
  the render text; the existing `judgeable_text` helper stays out of production.

## Considered Options

- **One record per root beside each render** (for example `000.json` next to `000.yaml`) —
  rejected: it repeats the per-file seam the manifest replaces, makes kubeconform and
  `server-dry-run` aggregate N small files, and leaves no single ordering statement for the
  pass.
- **Port `root_of()` to read the manifest's filename or keep a suffix match** — rejected:
  parsing identity out of a filename is the defect, and the Hardlink Substrate is a record
  field, not a name convention.
- **Carry the App Registry and Hardlink Substrate declarations in the manifest** — rejected for
  this change: the renderer does not own those declarations, and whether the pass should carry
  them is a separate question (#46's open question), not a consequence of moving identity into
  records.
- **Gate admission on the manifest file existing but not its record count** — rejected: an
  empty manifest and a manifest of failed roots are different facts; the count is what lets
  an all-ciphertext render pass the gate while an empty repository does not.

## Consequences

- A render is `000.yaml`; a developer looking up its root reads `manifest.json` (or the
  finding line, which prints the root path or ResourceSet name from the record).
- `buildroots.py`, `server-dry-run.py`, `validate.sh` and `checks/roots.py` share the manifest
  and the plain-root listing record, so a new judge reads a field instead of a filename.
- An all-ciphertext tree now triggers the admission stage (which still skips on a machine with
  no reachable cluster, as before). A missing or broken manifest is a visible exit 2 instead of
  a green with exemptions silently off.
- `test_render_root.py`, `test_rendereddocs.py`, `test_server_dry_run.py` and
  `test_stage_list.py` pin the manifest, the all-ciphertext gate, and the removal of filename
  identity.
