#!/usr/bin/env bash
# Render + schema-validate every kustomization in the repo, then run the
# consistency lint. This is the repo's test surface (architecture review
# 2026-08-31, candidate D): kustomize builds exactly what Flux would apply —
# minus in-cluster SOPS decryption and ResourceSet template expansion, both
# of which are structure-neutral — and kubeconform checks the rendered
# objects against Kubernetes core schemas plus the datree CRDs catalog
# (the same catalog the repo's yaml-language-server $schema comments use).
#
# Local:   bash scripts/validate.sh            (needs kustomize + kubeconform + pyyaml)
# Override kubeconform path: KUBECONFORM=/tmp/kubeconform bash scripts/validate.sh
set -euo pipefail
cd "$(dirname "$0")/.."

KUBECONFORM="${KUBECONFORM:-kubeconform}"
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

fails=0
while IFS= read -r kf; do
    dir="$(dirname "$kf")"
    # Component kustomizations are includes, not build roots — kustomize build refuses them.
    if grep -q '^kind: Component' "$kf"; then
        continue
    fi
    echo ":: $dir"
    if ! kustomize build "$dir" | "$KUBECONFORM" \
        -summary \
        -ignore-missing-schemas \
        -schema-location 'default' \
        -schema-location 'https://raw.githubusercontent.com/datreeio/CRDs-catalog/main/{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json' \
        -cache "$CACHE"; then
        fails=$((fails + 1))
    fi
done < <(find apps infrastructure clusters -name kustomization.yaml | sort)

# Flux kustomize-controller also builds PLAIN directories: with no
# kustomization.yaml it synthesizes one from the directory's YAML files
# (non-recursive). The infra pivot relies on this for sources/, cilium/,
# cert-manager/, cluster-issuers/, traefik/, traefik-config/ — and the Flux
# sync.path (clusters/home) for the ResourceSets + infra pivot list.
# Replicate so those build roots get the same render + schema check.
for d in infrastructure/*/ clusters/home/; do
    [ -f "${d}kustomization.yaml" ] && continue
    compgen -G "${d}*.yaml" >/dev/null || continue
    echo ":: $d (plain dir, Flux-style synthesized kustomization)"
    tmp=$(mktemp -d)
    {
        printf 'apiVersion: kustomize.config.k8s.io/v1beta1\nkind: Kustomization\nresources:\n'
        for f in "$d"*.yaml; do printf '  - %s\n' "$(realpath "$f")"; done
    } >"$tmp/kustomization.yaml"
    if ! kustomize build --load-restrictor LoadRestrictionsNone "$tmp" | "$KUBECONFORM" \
        -summary \
        -ignore-missing-schemas \
        -schema-location 'default' \
        -schema-location 'https://raw.githubusercontent.com/datreeio/CRDs-catalog/main/{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json' \
        -cache "$CACHE"; then
        fails=$((fails + 1))
    fi
    rm -rf "$tmp"
done

python3 scripts/lint.py

if [ "$fails" -ne 0 ]; then
    echo "VALIDATE: $fails kustomization dir(s) failed to render or conform" >&2
    exit 1
fi
echo "VALIDATE: all kustomizations render + conform, consistency lint green"
