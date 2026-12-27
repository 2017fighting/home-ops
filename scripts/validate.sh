#!/usr/bin/env bash
# Render + schema-validate every kustomization in the repo, then run the
# consistency lint. This is the repo's test surface (architecture review
# 2026-08-31, candidate D): kustomize builds exactly what Flux would apply —
# minus in-cluster SOPS decryption — and kubeconform checks the rendered
# objects against Kubernetes core schemas plus the datree CRDs catalog
# (the same catalog the repo's yaml-language-server $schema comments use).
#
# ResourceSet templates (clusters/home/*.yaml) are rendered too — see the
# "ResourceSet render" section below for why kustomize cannot cover them.
#
# The contract suites — the cluster-side audits' CLI contracts, the lint's, the renderer's (which
# now carries the namespace guardrail's, #477) and the stage list's own — run here too, and belong
# in this offline pass *because* their dependencies are stubbed: a family's exit codes, its single
# OK line on stdout and what a finding says are all observable without a cluster or a hypervisor,
# and every regression these families have had was in exactly that surface (see each suite's
# header). What they cannot check is the live cluster — that is what
# `mise run ns-audit|pv-audit|va-audit|pvc-audit|spegel-verify` are for.
#
# All of those are STAGES: named once in .mise/config.toml under `validate:checks`
# (the shell lint among them, `validate:shellcheck`), run by mise in the order their own
# `depends` rows demand. This script renders, conforms and then runs that list — the
# reasoning for the list and for its one load-bearing order lives WITH the rows in the
# config, stated once; the "ONE stage list" section near the bottom is only about how
# this script invokes mise.
#
# Speed (2026-09-09): the original serial per-dir loop took ~50s. Two fixes:
#   1. Schema sources. kubeconform's built-in 'default' alias points at
#      kubernetesjsonschema.dev, which is dead — every schema lookup paid a
#      connect timeout there. Core-k8s schemas now come explicitly from
#      yannh/kubernetes-json-schema (the repo the 'default' alias was
#      supposed to serve; flattened {{.ResourceKind}}{{.KindSuffix}}.json
#      layout under master-standalone/), CRDs still from the datree catalog.
#      Everything 200s once, lands in .kubeconform-cache, and only 404s
#      (kinds missing from datree) re-hit the network per run.
#   2. Parallelism. Kustomize renders run in bounded batches (JOBS, default:
#      nproc or getconf — see detect_jobs for why not just nproc) into temp
#      files, then ONE kubeconform pass validates them all
#      with internal concurrency (-n) — a single process so concurrent cache
#      writes can't race. Each render carries an index filename (000.yaml) beside
#      one `manifest.json` record, so the sorted output stays deterministic and
#      the record maps a summary back to its root (ADR-0097).
#   3. The 2026-12-05 pass (151s -> ~50s here): (a) every YAML read goes through
#      scripts/yamlio.py, whose libyaml loader is 5-8x faster than PyYAML's
#      pure-Python parser — that alone took the pass to 100.6s; (b) the stage list
#      runs at $JOBS instead of one at a time (91.9s -> 20.3s measured at four),
#      which REVERSES the "concurrency buys no wall clock" note this comment used
#      to carry; (c) the server-side dry-run judges its renders $JOBS at a time
#      (44s -> 22s) with a per-worker KUBECACHEDIR. JOBS is capped at 8 for all three.
#   4. The 2026-12-06 pass (53.5s -> ~30s here), after measuring where the 53.5s actually went
#      -- and it was NOT the interpreters: a stage's floor is ~130ms (uv run's own share is 28ms
#      of that), while 33.5s of the pass was the Go binaries and the live API. Three fixes:
#      (a) the schema pass is handed renders with the SOPS ciphertext documents withheld
#      (`--conform-out`, scripts/rendereddocs.py): asking two catalogs for a schema for
#      `kind: ENC[...]` returns a 404 that is never cached, 5.3s of the 9.0s pass;
#      (b) the dry-run spends one kubectl per WORKER instead of one per render (24.0s -> 14.0s)
#      -- each process costs ~0.75s before its first object and the API saturates near 2x the
#      serial time, so the invocation count was the thing to attack (see that script's
#      PARALLELISM note);
#      (c) kubeconform's `-n` gets 2*JOBS, because it is a goroutine count (4.4s -> 2.2s).
#      The same pass also SHARDED the lint's suite and scoped the pre-push run to what changed
#      (38.4s full, 18.4s for a manifest-only push, measured 2026-12-06). Both are decisions with
#      numbers behind them, and both live in ADR-0058 with the reasoning.
#
# Local:   bash scripts/validate.sh            (needs kustomize + kubeconform + uv
#                                              + flux-operator + mise, which sequences the
#                                              stage list — shellcheck is a stage, run by mise)
#          JOBS=1 ... to force serial rendering, dry-running and staging while debugging
# Override kubeconform path: KUBECONFORM=/tmp/kubeconform bash scripts/validate.sh
set -euo pipefail
cd "$(dirname "$0")/.."
KUBECONFORM="${KUBECONFORM:-kubeconform}"
FLUX_OPERATOR="${FLUX_OPERATOR:-flux-operator}"

# 这道闸门只装在那个跑过 `mise install` 的 clone 里：lefthook 的 pre-commit / commit-msg /
# pre-push 是 `[hooks] postinstall` 装的，一个没跑过它的 clone 提交时不格式化、不扫密、
# 不验消息——什么都不说。2026-12-19 实测：公开副本的 clone 建于 12-15，`.git/hooks/` 一直
# 是空的，两个上了 main 的提交只过了 CI 的 validate，pre-commit 一行都没跑；而手跑
# `validate.sh` 是绿的，因为这份脚本当时不查这件事。CI 不装 hooks（checkout 带来 .git，
# 但没有 postinstall），所以按 GITHUB_ACTIONS 跳过——那边的闸门是 workflow 本身。
# 修复只有一句：`mise install`。
if [ -d .git ] && [ -z "${GITHUB_ACTIONS:-}" ] && [ ! -e .git/hooks/pre-commit ]; then
    echo "VALIDATE: lefthook hooks are not installed in this clone (mise install)" >&2
    exit 1
fi

# 核数要**便携地**取。原写法是 `JOBS="${JOBS:-$(nproc)}"`，而 nproc 来自 coreutils ——
# macOS 自带的那份里没有（实测 /bin/bash 3.2.57），于是 `set -e` 直接以 127 退出：
# 在这类机器上**整条闸门是哑的**（pre-push 只会说 "failed to push some refs"，
# 看不见真正的原因）。getconf 是 POSIX 的，两边都有；取不到就退回 4
# —— 一个不会把机器打满的值。
detect_jobs() {
    local n=""
    if command -v nproc >/dev/null 2>&1; then
        n=$(nproc 2>/dev/null || true)
    fi
    if [ -z "$n" ] && command -v getconf >/dev/null 2>&1; then
        n=$(getconf _NPROCESSORS_ONLN 2>/dev/null || true)
    fi
    case "$n" in
        "" | *[!0-9]*) n=4 ;;
        *) if [ "$n" -lt 1 ]; then n=4; fi ;;
    esac
    printf '%s\n' "$n"
}

JOBS="${JOBS:-$(detect_jobs)}"
# A cap, and the reason is arithmetic rather than taste: `detect_jobs` answers the core count,
# and this pass drives one subprocess per step (a kustomize render, a kubectl dry-run, a mise
# stage). On a 32-core box an uncapped value would start 32 interpreters for 42 rows and make
# the API server absorb 32 dry-runs for a wall-clock gain of zero: 8 measured exactly what 4 did
# and 16 was slower (2026-12-05). `JOBS` may also arrive from the environment, so it is
# re-validated here rather than trusted.
case "$JOBS" in
    '' | *[!0-9]*) JOBS=4 ;;
esac
if [ "$JOBS" -lt 1 ]; then JOBS=4; fi
if [ "$JOBS" -gt 8 ]; then JOBS=8; fi
# kubeconform's `-n` is a GOROUTINE count inside one process, not a process count — the "8
# workers measured exactly what 4 did" finding behind JOBS' cap is about process startup (the
# renders and the dry-runs), which this pass is not. Twice the core count measured 2.2s against
# 4.4s (2026-12-06), so it gets 2*JOBS, capped where that probe stopped.
CONFORM_WORKERS=$((JOBS * 2))
if [ "$CONFORM_WORKERS" -gt 8 ]; then CONFORM_WORKERS=8; fi
# Exported because the stage list reads it too: `validate:test-lint` runs the lint's 157 cases as
# `$JOBS` shards, so the pass's one knob reaches the one stage that can use more than one
# interpreter. A `mise run validate:test-lint` by hand falls back to 4.
export JOBS

# Scope selection and the tree-judging stage list (`TREE_STAGES`, `SCRIPT_SURFACE`) live in
# `scripts/validatescope.py` and are pinned by `scripts/tests/test_stage_list.py` (ADR-0058 D5).
CACHE="$PWD/.kubeconform-cache"
mkdir -p "$CACHE"
command -v kustomize >/dev/null || {
    echo "kustomize not found in PATH" >&2
    exit 2
}
command -v "$KUBECONFORM" >/dev/null || {
    echo "kubeconform not found (set KUBECONFORM=<path>)" >&2
    exit 2
}
# Only the tools THIS script runs by name are preflighted. `python3` and
# `shellcheck` used to be two of them and neither is any more: every Python entry
# point goes through `uv run` (the repository's ONE project environment, #537), and
# the shell lint is a mise stage (`validate:shellcheck`) that the stage list at the
# bottom runs — so a preflight for either here tested a tool this file never calls,
# and would have stopped the pass on a machine that had everything it did need.
# `uv sync --locked` runs from the `[deps.uv]` provider in `.mise/config.toml` —
# `mise install`'s postinstall hook runs `mise deps`, and every `mise run` / `mise exec`
# runs it automatically when the venv is missing or stale — so the venv exists before
# this pass starts; `uv run` would sync it anyway on first use.
command -v uv >/dev/null || {
    echo "uv not found in PATH (mise install)" >&2
    exit 2
}
# mise runs the stage list at the bottom of this script (the contract suites, the lint,
# the shell lint), so it is a tool this pass needs the way it needs uv. It is also where
# every other tool here comes from, so a machine missing it fails in a dozen less useful
# places anyway.
command -v mise >/dev/null || {
    echo "mise not found in PATH (it provisions every tool this pass runs)" >&2
    exit 2
}
# flux-operator renders the ResourceSet templates below. It is NOT the same
# binary as `flux` — the core CLI has no `operator` subcommand
# (flux2 2.9.6 `flux build` knows only kustomization + artifact).
command -v "$FLUX_OPERATOR" >/dev/null || {
    echo "flux-operator not found (set FLUX_OPERATOR=<path>); mise install provides it" >&2
    exit 2
}

CORE_SCHEMAS='https://raw.githubusercontent.com/yannh/kubernetes-json-schema/master/master-standalone/{{.ResourceKind}}{{.KindSuffix}}.json'
CRD_SCHEMAS='https://raw.githubusercontent.com/datreeio/CRDs-catalog/main/{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json'
# The datree catalog lags the flux-operator this repo pins: its resourceset_v1.json
# lacks `spec.steps` (supported and rendered by operator 0.61.0, and by the
# flux-operator CLI this repo pins for the ResourceSet render pass), so a stale
# catalog rejects manifests the operator accepts. This local copy is extracted
# verbatim from the operator's own CRD and takes precedence for that one kind;
# every other kind still resolves against the two network catalogs above.
# Regenerate when bumping the operator pin:
#   curl -fsSL https://raw.githubusercontent.com/controlplaneio-fluxcd/flux-operator/v<TAG>/config/crd/bases/fluxcd.controlplane.io_resourcesets.yaml \
#     | uv run --with pyyaml python -c 'import sys,yaml,json; json.dump(yaml.safe_load(sys.stdin)["spec"]["versions"][0]["schema"]["openAPIV3Schema"], sys.stdout)' \
#     | oxfmt --stdin-filepath resourceset_v1.json > scripts/schemas/fluxcd.controlplane.io/resourceset_v1.json
# (pyyaml, not yq: yq is not in the mise toolchain and its Go variant emits YAML
# for JSON-filepaths, which oxfmt then rejects — see scripts/lint.py's parser note.)
LOCAL_CRD_SCHEMAS="$PWD/scripts/schemas/{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json"

WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
RDIR="$WORK/rendered"
CDIR="$WORK/conform"
mkdir -p "$RDIR" "$CDIR"

fails=0

# Build-root discovery, plain-root synthesis, parallel kustomize rendering, ResourceSet template
# rendering, per-root failure attribution, AND the namespace guardrail all live in
# scripts/buildroots.py (#335, #477): one git-index authority shared with
# scripts/checks/roots.py, one uv invocation instead of per-root workers or sidecar failure
# files, and one parse per render — the guardrail ("every namespaced object names its namespace",
# sorting.instructions.md) reads the bytes the renderer just produced rather than re-reading the
# scratch directory from a second process. Its findings fail this block too, because a render
# Flux's apply would reject is not a pass. The module is named directly (#546): this pass and
# `mise run render` both reach it through `uv run`, with no shell adapter to drift.
#
# `--conform-out` is the same render minus the documents no offline judge can see (`kind: ENC[...]`
# and the `sops:`-bearing shapes — scripts/rendereddocs.py owns the rule). The schema pass reads
# THAT directory: asking two catalogs for a schema for a ciphertext "kind" costs a 404 that is
# never cached, 5.3s of the 9.0s pass measured 2026-12-06, and could never have produced a verdict.
# RDIR keeps every document because `server-dry-run` below counts and names the ones it skipped.
if ! uv run --quiet --locked scripts/buildroots.py --render-all "$RDIR" --conform-out "$CDIR" --jobs "$JOBS" --require-resourcesets --flux-operator "$FLUX_OPERATOR"; then
    fails=$((fails + 1))
fi

# One kubeconform pass over every conformable render (internal -workers = $CONFORM_WORKERS), made
# by scripts/schema-pass.py: the invocation this file used to spell out, plus the one thing the
# shell pipeline could not do — a failed pass runs again, twice at most, when its output PROVES
# the failure is schema downloads and nothing else (summary printed, Invalid 0, every Error a
# download). A manifest finding, an unparseable render or a run that died fails on its first pass
# as it always did. The rule, its bound and the runs that motivated it (2026-12-26/27, `Invalid: 0`
# every time) are in that module's header. Output lines carry the index filename (000.yaml) and
# are sorted there, so each root's details regroup before its Summary deterministically; the
# manifest names the root each index came from.
# The render's record count, not the conform directory's emptiness, gates the two offline judges:
# an all-ciphertext tree has an empty conform set but a manifest with records, and admission
# must still run over the full render.
MANIFEST_RECORDS=0
if [ -f "$RDIR/manifest.json" ]; then
    if ! MANIFEST_RECORDS=$(uv run --quiet --locked scripts/rendermanifest.py --count "$RDIR"); then
        fails=$((fails + 1))
        MANIFEST_RECORDS=0
    fi
fi
shopt -s nullglob
renders=("$CDIR"/*.yaml)
shopt -u nullglob
if [ "${#renders[@]}" -gt 0 ]; then
    if ! uv run --quiet --locked scripts/schema-pass.py "$CDIR" \
        --kubeconform "$KUBECONFORM" --cache "$CACHE" --workers "$CONFORM_WORKERS" \
        --schema-location "$CORE_SCHEMAS" \
        --schema-location "$LOCAL_CRD_SCHEMAS" \
        --schema-location "$CRD_SCHEMAS"; then
        fails=$((fails + 1))
    fi
elif [ "$MANIFEST_RECORDS" -gt 0 ]; then
    echo ":: schema pass skipped: no render in $CDIR has a document an offline judge can see" \
        "(all withheld as SOPS ciphertext)" >&2
fi

if [ "$MANIFEST_RECORDS" -gt 0 ]; then
    # The half the offline gate cannot hold: admission. A schema is a SHAPE — it does not see a
    # CEL rule evaluated against the object that already exists, a webhook, or an immutable
    # field. On 2026-12-05 PR #519 renamed 14 `Database.spec.cluster` (a `self == oldSelf`
    # path); every stage above was green; Flux's dry-run refused the whole Kustomization.
    # Same renders, one `kubectl apply --dry-run=server` each, nothing applied. Needs a
    # kubeconfig, which CI does not have: there it SKIPs — exit 0, on stderr, with the
    # reason, the contract the audit family's `Skipped` answer set. It lives in this body, not as a
    # validate:checks row, for the two reasons .mise/config.toml gives the guardrail above:
    # it consumes the scratch directory this pass owns (no standalone form), and every row
    # of that list is offline by contract while this one is not. It is gated on the manifest
    # having a record, so an all-ciphertext tree still reaches the live API.
    if ! uv run --quiet --locked scripts/server-dry-run.py "$RDIR" --jobs "$JOBS"; then
        fails=$((fails + 1))
    fi
elif [ ! -f "$RDIR/manifest.json" ]; then
    echo ":: admission skipped: $RDIR/manifest.json was not written by the render pass" >&2
else
    echo ":: admission skipped: $RDIR/manifest.json has no records" >&2
fi

# ---------------------------------------------------------------------------
# The contract suites, the lint and the shell lint — from ONE stage list
# ---------------------------------------------------------------------------
# The list of stages, and the reason its one order matters, are in .mise/config.toml
# beside `validate:checks` — stated once, with the rows. Nothing here restates either, and
# nothing here names a suite: `mise run validate:checks` is exactly what this pass runs, so
# a contributor can run the same thing by hand (and one stage at a time while iterating).
#
# What IS this script's to say is how mise is invoked:
# `--jobs "$JOBS"`, the same value the renders and the dry-run use, because the "roughly a
# minute of CPU-bound work" this comment used to keep serial measures 91.9s serial and 20.3s
# at four (2026-12-05) — and mise prefixes every parallel line with `[<stage>]`, so
# attribution survives the interleaving. `JOBS=1` restores the old order for a debugging
# session. `--continue-on-error` because one failing suite must
# not hide the verdict of the rest — before this, the shell-lint block sat BELOW the
# lint, so a lint failure (bare under `set -e`) took the shellcheck pass and every contract
# suite with it, unreported.
#
# mise's own failure report names each failed stage and its status, which is the attribution
# this block's predecessor got from its per-check `if !`. The counter below still counts the
# block once: what the summary answers is "how many KINDS of check failed", and which stage
# it was is in the report directly above it.
SCOPE_LINE=$(uv run --quiet --locked scripts/validatescope.py)
read -r SCOPE_KIND SCOPE_COUNT SCOPE_STAGES <<<"$SCOPE_LINE"
if [ "$SCOPE_KIND" = "reduced" ]; then
    # Stated on stderr because a skip must never read as a pass, and named in full rather than
    # as a count: a reader has to be able to see WHICH stages ran.
    echo ":: scope: $SCOPE_COUNT path(s) changed, none of them on the script surface — running" >&2
    echo "   the stages that judge the TREE (${SCOPE_STAGES// /, }) and skipping the contract suites." >&2
    echo "   VALIDATE_FULL=1 runs the whole list." >&2
    read -r -a _stages <<<"$SCOPE_STAGES"
    _mise_args=()
    for _stage in "${_stages[@]}"; do
        if [ "${#_mise_args[@]}" -gt 0 ]; then
            _mise_args+=(":::")
        fi
        _mise_args+=("$_stage")
    done
    if ! mise run --continue-on-error --skip-deps --jobs "$JOBS" "${_mise_args[@]}"; then
        fails=$((fails + 1))
    fi
else
    if ! mise run --continue-on-error --jobs "$JOBS" validate:checks; then
        fails=$((fails + 1))
    fi
fi

if [ "$fails" -ne 0 ]; then
    # "check(s)", not "build root(s)": the counter carries the namespace guardrail, the
    # contract suites and the render/conform pass alike, so the old wording under-reported
    # which kind of failure a reader was looking at. Each contributing block prints its own
    # attribution above this line (buildroots.py attributes each failed root on stderr,
    # mise emits per-stage failures), so the counter only has to say HOW MANY kinds failed.
    echo "VALIDATE: $fails check(s) failed" >&2
    exit 1
fi
if [ "$SCOPE_KIND" = "reduced" ]; then
    echo "VALIDATE: all kustomizations render + conform, and the stages that judge the tree are" \
        "green; the contract suites were NOT run (no script changed — VALIDATE_FULL=1 runs them)"
else
    echo "VALIDATE: all kustomizations render + conform, every stage of validate:checks green"
fi
