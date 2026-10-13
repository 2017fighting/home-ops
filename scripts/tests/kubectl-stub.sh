#!/usr/bin/env bash
# A `kubectl` that answers from JSON fixtures instead of a cluster.
#
# This is the seam the audit tests sit on: scripts/*-audit.py reach the cluster only
# through `kubectl ... -o json`, so a stub on PATH lets the whole CLI contract — exit
# code, the OK line, what a finding says — be asserted offline. That is what makes
# these tests belong in scripts/validate.sh, whose contract is "never touches a
# cluster" (see its header), and it is also why the family's own bugs are catchable
# here: the exit-code split (a failed read must be 2, not a finding), a derivation that
# silently yields an empty set, stdout that leaks something other than the OK line.
#
# Deliberately NOT forgiving: a resource with no fixture is an error, not an empty
# list. An audit that grows a new cluster dependency should fail loudly here so the
# fixture gets added on purpose — a silent empty list would let a typo or an
# unintended call pass as "nothing found", which is the failure shape every comment in
# this family warns about.
#
# Reads:   $STUB_FIXTURES  directory holding <resource>.json
#          $STUB_FAIL       comma-separated resources whose call should fail (exit 1,
#                           to exercise the audits' "cannot run" path)
# Prints:  the fixture verbatim on stdout, so `-o json` parses.
set -uo pipefail

resource=""
skip_next=0
for a in "$@"; do
    if [ "$skip_next" = 1 ]; then
        skip_next=0
        continue
    fi
    case "$a" in
        -o | --output)
            skip_next=1
            continue
            ;;
        -*)
            continue
            ;;
        get | json)
            continue
            ;;
        *)
            [ -z "$resource" ] && resource="$a"
            ;;
    esac
done

if [ -z "$resource" ]; then
    printf "kubectl-stub: could not find a resource in: %s\n" "$*" >&2
    exit 1
fi

IFS=','
for f in ${STUB_FAIL:-}; do
    if [ "$f" = "$resource" ]; then
        printf 'kubectl-stub: simulated failure for %s\n' "$resource" >&2
        exit 1
    fi
done

: "${STUB_FIXTURES:?kubectl-stub: STUB_FIXTURES must point at a fixture directory}"
file="$STUB_FIXTURES/$resource.json"
if [ ! -f "$file" ]; then
    printf "kubectl-stub: no fixture for %s (expected %s)\n" "$resource" "$file" >&2
    exit 1
fi
cat "$file"
