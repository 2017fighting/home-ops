#!/usr/bin/env bash
# Render ONE build root the way Flux will — the single implementation of
# "decide the root's kind, then build it" (#335).
#
# WHY THIS FILE EXISTS. Two entry points answer "render this root as Flux would":
# `scripts/validate.sh` for every root in the tree, and `mise run render <root>` for the
# one a contributor is iterating on. Until #335 the plain-root half of that answer was
# copied byte for byte between the two, with a comment in one pointing at the other. The
# duplication was not a tidiness complaint: the synthesis below encodes a DECISION, and
# the day one copy learned something the other did not, a local render stopped predicting
# the gate — the exact drift `scripts/lint.py` check 10b and the registry checks exist to
# prevent elsewhere. So the answer lives here once, and both callers exec it.
#
# THE DECISION, in two halves.
#
#   1. ROOT KIND. A `kustomization.yaml` means kustomize decides what applies: build the
#      directory as it stands. No `kustomization.yaml` means the directory is a PLAIN
#      root (app dirs since #72, and the infra ones like sources/, cilium/, clusters/home)
#      and Flux's kustomize-controller synthesises a kustomization from the directory's
#      YAML files. Only `kustomization.yaml` counts — that is the file Flux autodetects,
#      and an app dir carrying `kustomization.yml` instead is a lint finding (check 10b),
#      not something to accommodate silently here.
#
#   2. STRICTER THAN FLUX, ON PURPOSE. Flux's autodetection SKIPS a `*.yaml` that is not a
#      Kubernetes manifest (verified: `kustomize create --autodetect` excludes any file
#      without apiVersion/kind), so such a file is neither applied nor reported — silent
#      in both directions. The synthesis instead lists every `*.yaml` by absolute path,
#      which makes kustomize REFUSE the whole build and name the file. A stray note in a
#      build root is then loud locally instead of invisible in the cluster. Keep it
#      stricter: `--autodetect`, or "copy Flux's behaviour for compatibility", keeps every
#      happy case green and quietly deletes the guard. `scripts/tests/test_render_root.py`
#      asserts the failure through BOTH entry points, because this is the behaviour an
#      extraction loses most easily.
#
# The list is FLAT and non-recursive, which matches Flux here: no app dir has a
# subdirectory, and a nested directory carrying its own kustomization would be a build
# root in its own right (clusters/home/flux-system is that case). Both divergences from
# Flux's rules — `.yml` files, nested directories — are lint findings rather than widened
# globs (scripts/checks/roots.py, check 10b): the repo is deliberately all-`.yaml` and flat, so an
# exception should be a decision someone makes on purpose, and the renderers change in the
# same commit.
#
# PORTABILITY. bash 3.2 (macOS's /bin/bash) under `set -u`: no `nproc`, no maps, and an
# empty array expanded as `"${a[@]}"` is an unbound-variable error — hence the `nullglob`
# guard and the `${#files[@]}` test below, the same family of comments `scripts/validate.sh`
# carries. The absolute paths kustomize needs come from `cd`+`pwd` in a subshell rather
# than `realpath`: the latter is GNU coreutils, absent from a stock macOS, and this script
# is what a contributor runs while iterating on exactly such a machine.
#
# Usage: bash scripts/render-root.sh --list [repo-root]  (stdout: one build root per line)
#        bash scripts/render-root.sh <build-root-dir>     (stdout: the render)
#        bash scripts/validate.sh                        (every root in the tree)
#        mise run render <build-root-dir>                (one root, while iterating)
# Exit:  0 ok — 1 could not render (reason on stderr, naming file or dir) — 2 usage.
#        A render failure never leaves a partial build on stdout.
set -euo pipefail

die() {
    printf 'render-root: %s\n' "$1" >&2
    exit "${2:-1}"
}

list_roots() {
    local base="${1:-.}" top kf d
    [ -d "$base" ] || die "no such directory: $base"
    (
        cd "$base" || die "cannot enter $base"
        while IFS= read -r kf; do
            if grep -q '^kind: Component' "$kf"; then
                continue
            fi
            printf '%s\n' "$(dirname "$kf")"
        done < <(
            for top in apps infrastructure clusters; do
                [ -d "$top" ] || continue
                find "$top" -name kustomization.yaml
            done | sort
        )

        # Flux kustomize-controller also builds PLAIN directories: with no
        # kustomization.yaml it synthesizes one from the directory's YAML files
        # (non-recursive).
        shopt -s nullglob
        for d in apps/*/ infrastructure/*/ clusters/home/; do
            [ -d "$d" ] || continue
            [ -f "${d}kustomization.yaml" ] && continue
            local yaml_files=("${d}"*.yaml)
            [ "${#yaml_files[@]}" -gt 0 ] || continue
            printf '%s\n' "${d%/}"
        done
        shopt -u nullglob
    )
}

[ "$#" -ge 1 ] || die "usage: bash scripts/render-root.sh [--list [root] | <build-root-dir>]" 2
if [ "$1" = "--list" ]; then
    list_roots "${2:-.}"
    exit 0
fi

dir="$1"
# `apps/homarr/` and `apps/homarr` are the same root; a bare "/" stays "/".
dir="${dir%/}"
[ -n "$dir" ] || dir="/"

[ -d "$dir" ] || die "no such directory: $dir"

# ---- kind 1: kustomize decides what applies in this directory -----------------
if [ -f "$dir/kustomization.yaml" ]; then
    exec kustomize build "$dir"
fi

# ---- kind 2: a plain root — synthesise the list Flux derives -------------------
# nullglob so a directory with no *.yaml yields an empty array rather than the
# unexpanded pattern; the explicit length test then reports it as "not a build root"
# instead of handing kustomize a glob that cannot be absolute.
abs=$(cd "$dir" && pwd) || die "cannot enter $dir"
shopt -s nullglob
files=("$abs"/*.yaml)
shopt -u nullglob
if [ "${#files[@]}" -eq 0 ]; then
    die "$dir has no kustomization.yaml and no *.yaml — not a build root"
fi

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
{
    printf 'apiVersion: kustomize.config.k8s.io/v1beta1\nkind: Kustomization\nresources:\n'
    for f in "${files[@]}"; do printf '  - %s\n' "$f"; done
} >"$tmp/kustomization.yaml"

# LoadRestrictionsNone: the resources live outside the synthetic kustomization's own
# directory, which kustomize refuses by default ("security; file ... is not in or below").
# Not `exec`: this process still owns `$tmp`, and an exec would leave the trap unrun and
# the directory behind in TMPDIR on every render.
rc=0
kustomize build --load-restrictor LoadRestrictionsNone "$tmp" || rc=$?
exit "$rc"
