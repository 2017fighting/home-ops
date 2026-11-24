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
# The contract suites — the cluster-side audits' CLI contracts, the PVE watchdog's, the
# namespace guardrail's, the lint's, the renderer's and the stage list's own — run here too,
# and belong in this offline pass *because* their dependencies are stubbed: a family's exit
# codes, its single OK line on stdout and what a finding says are all observable without a
# cluster or a hypervisor, and every regression these families have had was in exactly that
# surface (see each suite's header). What they cannot check is the live cluster — that is what
# `mise run ns-audit|pv-audit|va-audit|pvc-audit|spegel-verify` are for.
#
# The shellcheck pass runs here over EVERY *.sh (2026-11-02, #166). The pre-commit
# hook only lints the staged files, so a script added in a commit that touched no shell file,
# or edited on GitHub, had never been linted anywhere — CI ran no shell lint at all.
# Same reason for its being here: it is an offline check that belongs to the repository,
# not to how a file reached it.
#
# All of those are STAGES: named once in .mise/config.toml under `validate:checks`, run
# by mise in the order their own `depends` rows demand. This script renders, conforms and
# then runs that list — see the "ONE stage list" section near the bottom, which is also
# where the reasoning for the order lives.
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
#      writes can't race. Rendered files are named NNN__<root-path>.yaml, so the
#      sorted output stays deterministic and maps summaries back to roots.
#
# Local:   bash scripts/validate.sh            (needs kustomize + kubeconform + uv
#                                              + flux-operator + mise, which sequences the
#                                              stage list — shellcheck is a stage, run by mise)
#          JOBS=1 ... to force serial rendering while debugging
# Override kubeconform path: KUBECONFORM=/tmp/kubeconform bash scripts/validate.sh
set -euo pipefail
cd "$(dirname "$0")/.."
KUBECONFORM="${KUBECONFORM:-kubeconform}"
FLUX_OPERATOR="${FLUX_OPERATOR:-flux-operator}"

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
# point goes through `uv run --script` (which provisions its own interpreter), and
# the shell lint is a mise stage (`validate:shellcheck`) that the stage list at the
# bottom runs — so a preflight for either here tested a tool this file never calls,
# and would have stopped the pass on a machine that had everything it did need.
# lint.py carries its own pyyaml (PEP 723 header); uv resolves + caches it on
# first run, so there is no manual install step to forget.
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

# Which directories are build roots at all. This is the WALK, not the kind decision: what
# to do with each root (kustomize build, or synthesise a file list) is render-root.sh's
# job, because `mise run render` has to be able to answer it for a single root too.
#
# Collect them in deterministic order: every kustomization.yaml except Components (those
# are includes, not build roots — kustomize build refuses them), then Flux-style plain
# dirs (below).
roots=()
while IFS= read -r kf; do
    if grep -q '^kind: Component' "$kf"; then
        continue
    fi
    roots+=("$(dirname "$kf")")
done < <(find apps infrastructure clusters -name kustomization.yaml | sort)

# Flux kustomize-controller also builds PLAIN directories: with no
# kustomization.yaml it synthesizes one from the directory's YAML files
# (non-recursive). The infra pivot relies on this for sources/, cilium/,
# cert-manager/, cluster-issuers/, edge/ (infrastructure/envoy-gateway is NOT one:
# it carries a kustomization.yaml because creation order matters there) — and the Flux
# sync.path (clusters/home) for the ResourceSets + infra pivot list.
#
# App directories are plain too (2026-10-12): their kustomization.yaml held
# nothing but the boilerplate + a list of the directory's own files, so the 31
# files were deleted and the app dirs now build the same way the infra ones do.
# The synthesised list in render-root.sh is flat and non-recursive, which matches Flux
# here: no app dir has a subdirectory, and a nested kustomization would be its own root
# anyway (flux-system/ under clusters/home is exactly that case, and is listed above).
for d in apps/*/ infrastructure/*/ clusters/home/; do
    [ -f "${d}kustomization.yaml" ] && continue
    compgen -G "${d}*.yaml" >/dev/null || continue
    roots+=("${d%/}")
done

WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
RDIR="$WORK/rendered"
mkdir -p "$RDIR"

# Promote one render's result: on failure keep the captured stderr as
# <out>.buildfail and drop the partial stdout, so the kubeconform pass never
# sees a half-rendered file. Shared by both renderers (kustomize and
# flux-operator) — the .buildfail convention and the scan below are one
# mechanism, so the promotion belongs in one place.
#
# Callers MUST capture the exit code as `cmd || rc=$?` and pass it in. Under
# `set -e` a bare `cmd` followed by `save_render "$out" "$?"` never reaches this
# function — the shell exits first and no .buildfail is ever written, which
# loses the diagnostic AND the failure attribution. Verified: with `|| rc=$?`
# the capture happens, without it the script dies beforehand.
save_render() { # $1=out path  $2=exit status of the render that produced $1.err
    if [ "$2" -ne 0 ]; then
        rm -f "$1"
        mv "$1.err" "$1.buildfail"
    else
        rm -f "$1.err"
    fi
}

# Render one root: scripts/render-root.sh -> $RDIR/NNN__<root-path>.yaml. That script is
# the ONE implementation of "decide the root's kind, then build it" (#335) — the same one
# `mise run render <root>` runs, so a contributor's local render and this pass cannot
# disagree. Read its header for the two decisions it encodes (kustomization root vs plain
# root; and the plain-root synthesis being STRICTER than Flux on purpose, so a
# non-manifest *.yaml fails loudly instead of being dropped silently).
#
# On failure the stderr is kept as NNN__...yaml.buildfail and the output file removed so
# the kubeconform pass never sees a partial render. Runs in a background subshell, one per
# root, batched to $JOBS.
render_root() { # $1=index $2=root path
    local idx="$1" dir="$2" out rc=0
    out="$RDIR/$(printf '%03d' "$idx")__${dir//\//__}.yaml"
    bash scripts/render-root.sh "$dir" >"$out" 2>"$out.err" || rc=$?
    save_render "$out" "$rc"
}

idx=0
echo ":: rendering ${#roots[@]} build roots on $JOBS workers"
for r in ${roots[@]+"${roots[@]}"}; do # 同上：空数组在 bash 3.2 + set -u 下会报错
    render_root "$idx" "$r" &
    if (( (idx + 1) % JOBS == 0 )); then wait; fi
    idx=$((idx + 1))
done
wait

fails=0

# ---------------------------------------------------------------------------
# ResourceSet render (clusters/home/*.yaml)
# ---------------------------------------------------------------------------
# The three ResourceSets are the ONE place where a row of data becomes real
# objects, and kustomize cannot see inside them: it renders the ResourceSet CR
# itself, never the `<< ... >>` template. So a bad sprig filter or a missing
# input field was previously unrepresentable here and first executed in-cluster,
# where the operator's error is the first anyone hears of it. Rendering the
# templates offline turns that interface into part of the test surface — the
# same treatment kustomize output already gets.
#
# Offline by construction: `build resourceset` reads the manifest and evaluates
# the templates in-process (no cluster, no kubeconfig read). It writes to
# stdout, so each render lands beside the kustomize renders and rides the same
# kubeconform pass below — schema sources, cache and -n workers included.
#
# Inputs are the ResourceSet's OWN `spec.inputs`; the operator runs templates
# with missingkey=error, so a row that omits a field the template reads fails
# here exactly as it would in-cluster.
#
# This MUST run before the .buildfail scan and the kubeconform pass below, so
# its failures are reported and its objects validated like any other render.
# Sequential, not batched: three files is ~40ms total, and it keeps idx
# monotonic with the sorted kustomize renders.
#
# The `kind:` match is deliberately loose — `[[:space:]]*"?ResourceSet"?[[:space:]]*$`
# — after a CRLF copy of a ResourceSet with a BROKEN template passed this whole
# pass GREEN: `grep -q '^kind: ResourceSet$'` did not match `kind: ResourceSet\r`,
# the file was skipped instead of rendered, and nothing said so. A silent skip is
# the exact failure this section exists to prevent, so skipping silently is not an
# option: the matched count is asserted non-zero below and printed, and a file
# that is skipped for any other reason is reported rather than passed over.
rset_files=()
shopt -s nullglob
for rset in clusters/home/*.yaml; do
    grep -qE '^kind:[[:space:]]*"?ResourceSet"?[[:space:]]*$' "$rset" || continue
    rset_files+=("$rset")
done
# Zero matches means the selector itself broke (regex edited, files moved) —
# fail loudly rather than sail through having rendered nothing.
if [ "${#rset_files[@]}" -eq 0 ]; then
    echo ":: no ResourceSets matched in clusters/home — refine this selector's regex" >&2
    fails=$((fails + 1))
fi
echo ":: ResourceSet render: ${#rset_files[@]} file(s)"
for rset in ${rset_files[@]+"${rset_files[@]}"}; do
    name="$(basename "$rset" .yaml)"
    out="$RDIR/$(printf '%03d' "$idx")__rset__${name}.yaml"
    rc=0
    "$FLUX_OPERATOR" build resourceset -f "$rset" >"$out" 2>"$out.err" || rc=$?
    save_render "$out" "$rc"
    idx=$((idx + 1))
done

# Report render failures (stderr captured above) in root order, and attribute
# each to the renderer that produced it.
shopt -s nullglob
for bf in "$RDIR"/*.buildfail; do
    label=${bf##*/}
    label=${label#*__}
    label=${label%.buildfail}
    label=${label%.yaml}
    label=${label//__//}
    case "$label" in
        rset/*) echo ":: ${label#rset/} — ResourceSet render FAILED" >&2 ;;
        *) echo ":: $label — kustomize build FAILED" >&2 ;;
    esac
    sed 's/^/    /' "$bf" >&2
    fails=$((fails + 1))
done

# One kubeconform pass over every render (internal -workers = $JOBS). Output
# lines carry the NNN__<root>.yaml filename, so | sort regroups each root's
# details before its Summary deterministically.
renders=("$RDIR"/*.yaml)
if [ "${#renders[@]}" -gt 0 ]; then
    if ! (cd "$RDIR" && "$KUBECONFORM" -summary -ignore-missing-schemas \
        -schema-location "$CORE_SCHEMAS" \
        -schema-location "$LOCAL_CRD_SCHEMAS" \
        -schema-location "$CRD_SCHEMAS" \
        -cache "$CACHE" -n "$JOBS" ./*.yaml | sort); then
        fails=$((fails + 1))
    fi
fi

# Every rendered object that lives in a namespace must name one (sorting.instructions.md).
# kustomize renders without it and kubeconform accepts it (namespace is optional in every
# schema), so the first object to notice used to be Flux's server-side apply — 2026-11-17,
# a configMapGenerator without `namespace:`. Reads these renders rather than the sources
# because a plain app directory is a Flux-synthesised root whose render is the only place
# the field's presence is visible.
if ! uv run --quiet --script scripts/render-namespace-check.py "$RDIR"; then
    fails=$((fails + 1))
fi

# ---------------------------------------------------------------------------
# The contract suites, the lint and the shell lint — from ONE stage list
# ---------------------------------------------------------------------------
# These checks used to be spelled out here, one `if ! uv run --script ...` block each, and
# three of them were spelled out AGAIN in .mise/config.toml as `[tasks.*-test]` rows. Two
# hand-written lists that already disagreed: test_render_namespace_check.py had no task at
# all, so "run what the gate runs" was not something a contributor could type. And the one
# ordering that matters — the lint's own suite BEFORE the lint, so a regression in a check
# module reads as a test failure rather than as a pile of findings on the real tree —
# existed only as this file's line order, invisible to anyone editing either list.
#
# So the list is data now, in .mise/config.toml: `[tasks."validate:checks"]` names each
# stage once, and MISE IS THE SEQUENCER — the precedence is a property of the row that has
# it (`[tasks."validate:lint"]` carries `depends = ["validate:test-lint"]`), and mise runs
# the list in an order that honours every such edge. Nothing here restates that order, and
# nothing here names a suite: `mise run validate:checks` is exactly what this pass runs, so
# a contributor can run the same thing by hand (and one stage at a time while iterating).
#
# `--jobs 1` because this is roughly a minute of CPU-bound tests and linting over the
# same tree: running them concurrently buys noise (interleaved reports, cache contention in
# uv) and no wall clock worth having. `--continue-on-error` because one failing suite must
# not hide the verdict of the other eight — before this, the shell-lint block sat BELOW the
# lint, so a lint failure (bare under `set -e`) took the shellcheck pass and every contract
# suite with it, unreported.
#
# mise's own failure report names each failed stage and its status, which is the attribution
# this block's predecessor got from its per-check `if !`. The counter below still counts the
# block once: what the summary answers is "how many KINDS of check failed", and which stage
# it was is in the report directly above it.
if ! mise run --continue-on-error --jobs 1 validate:checks; then
    fails=$((fails + 1))
fi

if [ "$fails" -ne 0 ]; then
    # "check(s)", not "build root(s)": the counter carries the namespace guardrail, the
    # contract suites and the render/conform pass alike, so the old wording under-reported
    # which kind of failure a reader was looking at. Each contributing block prints its own
    # attribution above this line (a .buildfail per root, mise's per-stage report for the
    # stage list), so the counter only has to say HOW MANY kinds failed.
    echo "VALIDATE: $fails check(s) failed" >&2
    exit 1
fi
echo "VALIDATE: all kustomizations render + conform, every stage of validate:checks green"
