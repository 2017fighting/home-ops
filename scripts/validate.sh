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
# The cluster-side audits' CLI contracts (scripts/tests/test_audits.py) run here too.
# They belong in this offline pass *because* kubectl is stubbed: the audits' exit codes,
# their single OK line on stdout and what a finding says are all observable without a
# cluster, and every regression this family has had was in exactly that surface (see
# that file's header). What they cannot check is anything about the live cluster — that
# is what `mise run ns-audit|pv-audit|va-audit|pvc-audit` are for.
#
# The shellcheck pass runs here over EVERY *.sh (2026-11-02, #166). The pre-commit
# hook only lints the staged files, so a script added in a commit that touched no shell file,
# or edited on GitHub, had never been linted anywhere — CI ran no shell lint at all.
# Put beside the audit contracts above for the same reason: it is an offline check
# that belongs to the repository, not to how a file reached it.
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
#                                              + flux-operator + shellcheck)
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
command -v python3 >/dev/null || {
    echo "python3 not found in PATH" >&2
    exit 2
}
# The pass below lints every *.sh in the tree (the pre-commit hook only sees the
# staged ones). Pinned in .mise/config.toml, so a fresh clone has it.
command -v shellcheck >/dev/null || {
    echo "shellcheck not found in PATH (mise install)" >&2
    exit 2
}
# lint.py carries its own pyyaml (PEP 723 header); uv resolves + caches it on
# first run, so unlike python3 there is no manual install step to forget.
command -v uv >/dev/null || {
    echo "uv not found in PATH (mise install)" >&2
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

# Collect build roots in deterministic order: every kustomization.yaml except
# Components (those are includes, not build roots — kustomize build refuses
# them), then Flux-style plain dirs (below).
roots=()
while IFS= read -r kf; do
    if grep -q '^kind: Component' "$kf"; then
        continue
    fi
    roots+=("k|$(dirname "$kf")")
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
# The synthesised list is flat and non-recursive, which matches Flux here: no app
# dir has a subdirectory, and a nested kustomization would be its own root anyway
# (flux-system/ under clusters/home is exactly that case, and is listed above).
for d in apps/*/ infrastructure/*/ clusters/home/; do
    [ -f "${d}kustomization.yaml" ] && continue
    compgen -G "${d}*.yaml" >/dev/null || continue
    roots+=("p|${d%/}")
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

# Render one root: kustomize build -> $RDIR/NNN__<root-path>.yaml. On failure
# the stderr is kept as NNN__...yaml.buildfail and the output file removed so
# the kubeconform pass never sees a partial render. Runs in a background
# subshell, one per root, batched to $JOBS.
render_root() { # $1=index $2=k|p (kustomization dir | plain dir) $3=root path
    local idx="$1" kind="$2" dir="$3" out build_dir rc=0
    local -a extra=()
    out="$RDIR/$(printf '%03d' "$idx")__${dir//\//__}.yaml"
    build_dir="$dir"
    if [ "$kind" = p ]; then
        build_dir=$(mktemp -d "$WORK/plain.XXXXXX")
        extra=(--load-restrictor LoadRestrictionsNone)
        {
            printf 'apiVersion: kustomize.config.k8s.io/v1beta1\nkind: Kustomization\nresources:\n'
            for f in "$dir"/*.yaml; do printf '  - %s\n' "$(realpath "$f")"; done
        } >"$build_dir/kustomization.yaml"
    fi
    # ⚠️ `${extra[@]+"${extra[@]}"}` 不是啰嗦：bash 3.2（macOS 自带）在 `set -u` 下
    # 把**空数组**的 `"${extra[@]}"` 当成未绑定变量（每个 build root 报一次
    # "extra[@]: unbound variable"，而结论照旧 —— 噪声掩盖真问题）。
    # 别“简化”回 `"${extra[@]}"`。
    kustomize build ${extra[@]+"${extra[@]}"} "$build_dir" >"$out" 2>"$out.err" || rc=$?
    save_render "$out" "$rc"
    [ "$kind" = p ] && rm -rf "$build_dir"
}

idx=0
echo ":: rendering ${#roots[@]} build roots on $JOBS workers"
for r in ${roots[@]+"${roots[@]}"}; do # 同上：空数组在 bash 3.2 + set -u 下会报错
    render_root "$idx" "${r%%|*}" "${r#*|}" &
    if (( (idx + 1) % JOBS == 0 )); then wait; fi
    idx=$((idx + 1))
done
wait

fails=0

# ---------------------------------------------------------------------------
# ResourceSet render (clusters/home/*.yaml)
# ---------------------------------------------------------------------------
# The four ResourceSets are the ONE place where a row of data becomes real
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
# Sequential, not batched: four files is ~40ms total, and it keeps idx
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

uv run --script scripts/lint.py

# ---------------------------------------------------------------------------
# Shell lint (shellcheck, whole tree)
# ---------------------------------------------------------------------------
# lefthook's pre-commit hook already runs shellcheck — but only on STAGED *.sh, so a
# script edited on GitHub, or one added in a commit that touched no shell file, had
# never been linted anywhere: CI ran no shellcheck at all. This is the same defect
# floor over every script in the tree, which makes the gate independent of how a
# file got here (the same reasoning that put the audits' contract tests below).
#
# nullglob is already on from the render section above, so a missing
# scripts/tests/*.sh simply drops out instead of matching itself literally.
# scripts/bin/terraform is extensionless (it shadows the binary on PATH, ADR-0011),
# so the *.sh glob never sees it — name it explicitly.
shell_scripts=(scripts/*.sh scripts/tests/*.sh scripts/bin/terraform)
if [ "${#shell_scripts[@]}" -eq 0 ]; then
    echo ":: no shell scripts matched — refine this selector's glob" >&2
    fails=$((fails + 1))
else
    echo ":: shellcheck ${#shell_scripts[@]} script(s)"
    if ! shellcheck "${shell_scripts[@]}"; then
        fails=$((fails + 1))
    fi
fi

# The cluster-side audits' CLI contracts, against a stubbed kubectl — offline by
# construction (see this script's header, and scripts/tests/test_audits.py).
if ! uv run --quiet --script scripts/tests/test_audits.py; then
    fails=$((fails + 1))
fi

# The PVE freeze-shape watchdog's contracts, against a stubbed PVE API — same
# offline posture as the audit contracts above, and in this pass for the same
# reason: the shape judgement is pure logic over #175's recorded numbers, and
# the CLI surface (exit codes, single OK line, finding wording, evidence
# snapshot, push payload) is fully observable without a hypervisor.
if ! uv run --quiet --script scripts/tests/test_pve_freeze_watchdog.py; then
    fails=$((fails + 1))
fi

# The GPU mode's contracts (#285; verdict #286, writer #288), against a stubbed apiserver —
# same offline posture, in this pass for the same reason. Decision 1 is ONE sentence
# with four conjuncts and each fails differently (a freeze keeps allocatable at 4, a
# dead device keeps the plugin reporting healthy), so the judgement is worth pinning
# as pure logic over recorded node/canary shapes; decision 2's debounce is arithmetic
# over a ledger; and the write path's whole contract (present-but-empty CPU form, four
# annotations, idempotent, drift converged, manual lock, force-delete once) plus the
# CLI surface (0/1/2, the single OK line, a blind run that publishes no verdict AND
# writes nothing) is fully observable without a cluster.
if ! uv run --quiet --script scripts/tests/test_gpu_mode.py; then
    fails=$((fails + 1))
fi

# The namespace guardrail's own contracts, beside the audits' and the watchdog's for
# the same reason: the codes and the single OK line are its interface.
if ! uv run --quiet --script scripts/tests/test_render_namespace_check.py; then
    fails=$((fails + 1))
fi

# The lancache zone list is a regenerated artifact (ADR-0005) and is scoped to
# the services this cache actually serves (Steam — see ENABLED_SERVICES in the
# script), so it can silently fall behind uklans/cache-domains — which it did for
# ~2 weeks. Only run when the upstream clone is present (it is external to this
# repo); a missing clone prints SKIP and is not a failure.
if ! python3 scripts/lancache-zones.py; then
    fails=$((fails + 1))
fi

if [ "$fails" -ne 0 ]; then
    # "check(s)", not "build root(s)": the counter carries the lancache zone list and the
    # audit contract tests as well as render/conform failures, so the old wording
    # under-reported which kind of failure a reader was looking at. (lint.py is NOT in
    # the counter — it runs bare under `set -e`, so its failure exits with lint's own
    # status and the counter is never reached.)
    echo "VALIDATE: $fails check(s) failed" >&2
    exit 1
fi
echo "VALIDATE: all kustomizations render + conform, consistency lint green, audit + watchdog + gpu-mode contracts hold"
