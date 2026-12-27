# The validation pass stays Python — its cost is the API and the process count, not the interpreter

Status: Accepted (2026-12-06). Records the measurement behind `scripts/validate.sh`'s second speed
pass, and settles the question the first one raised: **no, this gate is not rewritten in Go.** It
also states what the pass now skips, since "faster" is only a win if a reader can still tell a
green from a skip. Touches `scripts/validate.sh`, `scripts/buildroots.py`,
`scripts/rendereddocs.py`, `scripts/server-dry-run.py`, `scripts/tests/test_lint.py` and the
`validate:checks` rows in `.mise/config.toml`.

## The problem

The pre-push hook runs `scripts/validate.sh`, so its wall clock is paid on every push. Two speed
passes had already taken it from 151s to ~50s (`validate.sh`'s header keeps their numbers). It
measured **53.5s** on this four-core box (2026-12-06, warm schema cache), and the standing question
was whether "that pile of Python" was the reason — and whether a rewrite in Go would fix it.

It was not, and a rewrite would not. Measured, not argued:

| block | wall | serial-equivalent | what it actually is |
|---|---|---|---|
| `buildroots.py` (kustomize + flux-operator) | 0.8s | ~2s | Go binaries; Python only orchestrates |
| `kubeconform` | 9.0s | — | already Go — 5.3s of it wasted |
| `server-dry-run.py` | 24.0s | 48.7s | 374 `kubectl apply --dry-run=server`, ~70ms each |
| `mise run validate:checks` (44 stages) | 19.5s | 66.5 CPU-s | `test-lint` alone 14.4s |

The interpreter is a rounding error in that table: `uv run --quiet --locked python -c pass` is
**28ms**, a stage's whole floor is ~130ms, and `scripts/lint.py` judges all 307 tracked manifests in
**535ms**. The single Python cost was inside one suite — 157 cases in one process, 14.4s — and its
own profile blamed `pathlib.relative_to` (63 595 calls) and 6 386 YAML parses, not the language.

## Decisions

**D1 — No Go rewrite.** The 24s dry-run is bound by the API server, not by the client: with the
same 374 objects, one invocation takes 26.9s serially and four run at 13.3s, and eight run at 13.4s
— the API saturates near 2×, so a faster client has nothing to buy. `kubeconform` is already Go.
The 44 stages are 38 contract suites' worth of behaviour (3 529 lines in `test_lint.py` alone) and
their interpreter cost is 28ms per process. A rewrite is weeks of work to recover the interpreter's
share of ~5s of parallel startup. What would actually remove the dry-run's 14s is a different
capability — evaluating the CRDs' `x-kubernetes-validations` rules locally, which is a new feature
(and a new way to be wrong about admission), not a port.

**D2 — The schema pass never sees a ciphertext document.** A SOPS document's `kind` is
`ENC[AES256_GCM,…]` (or its `sops:` block makes it unapplicable), so kubeconform asked both
catalogs for a schema for a kind that cannot exist, got a 404 from each, and — because only a 200
is cached — paid the round trip again on every run: **39 documents, 5.3s of the 9.0s pass, zero
verdicts possible.** `scripts/rendereddocs.py` now owns that rule once, and `buildroots.py` writes
a second render directory (`--conform-out`) with those documents withheld. The same module answers
`server-dry-run`, which already skipped them — the two judges cannot disagree about what is
ciphertext, because there is one predicate.

**D3 — The dry-run spends one `kubectl` per WORKER, and pays for attribution only on a red.** Each
process costs ~0.75s before its first object (TLS, auth, reading the discovery cache) and ~70ms per
object after that; one invocation per render spent that 57 times and still ran the pool at the speed
of the largest render (56 of the 374 documents live in one ResourceSet render). Bundling whole
renders per worker took **24.0s → 14.0s**, which is the API's floor. What bundles break is
attribution — an invocation carrying six renders names no file — so a refused bundle has its
renders re-judged one at a time, in parallel, and only on the red path (measured: a red costs 20s
at `--jobs 4` against a green 14s).

**D4 — The lint's suite is sharded by class.** It is the one stage `--jobs` could not help: a suite
runs in one interpreter or it does not. `--shard I/N` takes whole `TestCase` classes (so an
expensive `setUpClass` is paid once, not once per shard) and the row runs `$JOBS` of them; mise
still sees one stage and `validate:lint` still `depends` on it, so the load-bearing order survives.
A shard that selects zero cases exits 1: a shard that judged nothing is a broken split, never a
green.

**D5 — A pre-push run is scoped by what changed; CI never is.** 38 of the stages judge the
SCRIPTS. A manifest-only change (a new app, a bumped image) cannot regress a suite that tests a
Python module, and running them was 20.4s of the 53.5s. `scripts/validate.sh` now looks at
`git diff $(git merge-base origin/main HEAD)` plus untracked files against one explicit **script
surface** (`scripts/`, `pyproject.toml`, `uv.lock`, `.python-version`, `ruff.toml`, `.mise/`) and,
when nothing on it changed, runs only the three stages that judge the TREE: the lint, the lancache
zone list, and ruff (which also reads the Python embedded in `apps/*/configmap.yaml`, so a YAML
change can affect it). Measured: **38.4s → 18.4s** for a one-file manifest change, still exit 1 on
a manifest that lost its namespace.

The surface is written as what the suites read, never as "what is not YAML": a path nobody listed
lands on the full list. Three more ways back to the full list, all fail-safe — `VALIDATE_FULL=1`,
no merge base (CI's shallow clone, a repo without a remote), and an **empty** diff (a manual run
with nothing staged is somebody asking for the whole gate). CI runs the full list because it has no
merge base to scope against, which is the property that matters: the scope is a convenience for the
machine that has the developer's context, never a weaker gate nobody re-checks.

## What this does not do

- **The dry-run still needs a cluster, so CI still skips it** (exit 0, stderr, with the reason).
  Its 14s only exists where a kubeconfig does — that is unchanged and intended.
- **No stage was deleted or weakened.** The reduced run runs 3 rows instead of 44, on an explicit
  condition, and says so on stderr with the full list of what it ran.
- **The schema cache is still a network dependency on a cold cache.** Every schema is fetched once
  per machine and then answered from `.kubeconform-cache`, and only a 200 is cached. That fetch is
  not retried: a cold run that fetched ~10 new kinds at once came back in 19.6s reporting 16
  errors, and the same run answered 2.2s clean once the cache was warm (2026-12-06). If that shows
  up again it wants a retry, not a bigger `-n`.
- **The remaining floor is the API and 70 CPU-seconds of suites.** On four cores the stage list is
  throughput-bound (66.5 CPU-s in 19.5s), so the next win there is fewer stages, not faster ones.

## Amendment (2026-12-27) — the schema pass retries, and only on downloads

The third bullet under "What this does not do" is half retracted: **the fetch is retried.**
Four Validate attempts across three runs went red on 2026-12-26/27 with `Invalid: 0` and 1 to 74
`Errors`, every error a `failed downloading schema at https://raw.githubusercontent.com/…` —
PR #75's run 52061448477 (21 errors on attempt 1, 1 on attempt 2, green on attempt 3) and the
Renovate runs 52013005444 (21) and 52031566415 (74). Each line ends at `giving up after 3
attempt(s)` with no cause: a 5xx once kubeconform's own retries are spent. The cause is in how
kubeconform 0.8.0 walks the catalogs: it moves on from a 404, but gives up on a kind the moment
one of them fails to ANSWER (`downloadSchema` returns the error instead of falling through), so a
flaky probe of the yannh catalog is an error even when datree holds the schema in
`.kubeconform-cache` — and no cache can fix that class, because only a 200 is ever cached and
every CRD kind re-probes yannh on every run.

**`scripts/schema-pass.py` now makes the pass**, with the same invocation the shell spelled out
and one addition: a failed pass runs again — three passes, sleeping 10s then 30s — **only when
its output proves the failure is download-only**: the summary line was printed, `Invalid` is 0,
and every `Error` is one of the loader's three "could not fetch the schema" messages. Anything
else (an `is invalid:` line, an unmarshalling error, a missing file, a cache that cannot be
written, a run that printed no summary) fails on its first pass exactly as before, so a manifest
finding is never retried into a pass and a failure the classifier does not recognise is never
retried at all. `scripts/tests/test_schema_pass.py` pins the rule against those CI lines and
against the real binary's wording, and is a stage of `validate:checks`.

The schema locations stay in `scripts/validate.sh` (the Validate workflow's cache key hashes that
file), and the table above is untouched: the retry adds wall clock only to a run the network
reddened, and a red that is not the network's costs nothing.
