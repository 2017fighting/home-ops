#!/usr/bin/env bash
# Render + schema-validate every kustomization in the repo, then run the
# consistency lint. This is the repo's test surface (architecture review
# 2026-08-31, candidate D): kustomize builds exactly what Flux would apply —
# minus in-cluster SOPS decryption and ResourceSet template expansion, both
# of which are structure-neutral — and kubeconform checks the rendered
# objects against Kubernetes core schemas plus the datree CRDs catalog
# (the same catalog the repo's yaml-language-server $schema comments use).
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
# Local:   bash scripts/validate.sh            (needs kustomize + kubeconform + uv)
#          JOBS=1 ... to force serial rendering while debugging
# Override kubeconform path: KUBECONFORM=/tmp/kubeconform bash scripts/validate.sh
set -euo pipefail
cd "$(dirname "$0")/.."

KUBECONFORM="${KUBECONFORM:-kubeconform}"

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
# lint.py carries its own pyyaml (PEP 723 header); uv resolves + caches it on
# first run, so unlike python3 there is no manual install step to forget.
command -v uv >/dev/null || {
    echo "uv not found in PATH (mise install)" >&2
    exit 2
}

CORE_SCHEMAS='https://raw.githubusercontent.com/yannh/kubernetes-json-schema/master/master-standalone/{{.ResourceKind}}{{.KindSuffix}}.json'
CRD_SCHEMAS='https://raw.githubusercontent.com/datreeio/CRDs-catalog/main/{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json'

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
# cert-manager/, cluster-issuers/, traefik/, traefik-config/ — and the Flux
# sync.path (clusters/home) for the ResourceSets + infra pivot list.
for d in infrastructure/*/ clusters/home/; do
    [ -f "${d}kustomization.yaml" ] && continue
    compgen -G "${d}*.yaml" >/dev/null || continue
    roots+=("p|${d%/}")
done

WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
RDIR="$WORK/rendered"
mkdir -p "$RDIR"

# Render one root: kustomize build -> $RDIR/NNN__<root-path>.yaml. On failure
# the stderr is kept as NNN__...yaml.buildfail and the output file removed so
# the kubeconform pass never sees a partial render. Runs in a background
# subshell, one per root, batched to $JOBS.
render_root() { # $1=index $2=k|p (kustomization dir | plain dir) $3=root path
    local idx="$1" kind="$2" dir="$3" out build_dir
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
    if ! kustomize build ${extra[@]+"${extra[@]}"} "$build_dir" >"$out" 2>"$out.err"; then
        rm -f "$out"
        mv "$out.err" "$out.buildfail"
    else
        rm -f "$out.err"
    fi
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

# Report render failures (stderr captured above) in root order.
shopt -s nullglob
for bf in "$RDIR"/*.buildfail; do
    label=${bf##*/}
    label=${label#*__}
    label=${label%.buildfail}
    label=${label%.yaml}
    label=${label//__//}
    echo ":: $label — kustomize build FAILED" >&2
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
        -schema-location "$CRD_SCHEMAS" \
        -cache "$CACHE" -n "$JOBS" ./*.yaml | sort); then
        fails=$((fails + 1))
    fi
fi

uv run --script scripts/lint.py

# The lancache zone list is a regenerated artifact (ADR-0005) and is scoped to
# the services this cache actually serves (Steam — see ENABLED_SERVICES in the
# script), so it can silently fall behind uklans/cache-domains — which it did for
# ~2 weeks. Only run when the upstream clone is present (it is external to this
# repo); a missing clone prints SKIP and is not a failure.
if ! python3 scripts/lancache-zones.py; then
    fails=$((fails + 1))
fi

if [ "$fails" -ne 0 ]; then
    echo "VALIDATE: $fails build root(s) failed to render or conform" >&2
    exit 1
fi
echo "VALIDATE: all kustomizations render + conform, consistency lint green"
