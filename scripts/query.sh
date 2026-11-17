#!/usr/bin/env bash
# Read-only lookups for debugging this cluster from the outside.
#
# WHY IT EXISTS. A debugging session reaches for the same three surfaces over and over —
# the metrics store, the log store, the hypervisor — and every one of them used to cost a
# hand-rolled `kubectl port-forward` + `curl` + `python -c` incantation (16, 16 and 12 times
# in the 2026-11-17 freeze session alone). The incantations were never quite alike: a
# forgotten port, a mangled URL encoding, a token header typed from memory. One place each
# is also one place to fix when the Service, the port or the credential moves.
#
# Everything here is a GET. There is no apply, no import, no write: this is the tool you
# reach for to find out what is true, and it stays safe to run while an incident is live.
#
# The kube-apiserver's service proxy (`kubectl get --raw .../services/<svc>:<port>/proxy/...`)
# is deliberate: it needs no port-forward, no free local port and no background process to
# leak, and it works wherever kubectl works. The cost is that it is only as available as the
# apiserver — which is the same availability question the cluster is already answering.
#
# Usage:
#   scripts/query.sh prom '<promql>'        → /api/v1/query on VMSingle (instant vector)
#   scripts/query.sh logs '<logsql>'        → /select/logsql/query on VLSingle
#   scripts/query.sh pve '<api-path>' [jq]  → read-only GET on the PVE API (.data by default)
# Exit: 0 answered, 2 could not look (missing tool, unset credential, unreachable store).
#       Exit 2 is not 1: "the answer is empty" and "nothing answered" must not look alike
#       (the same distinction scripts/audit_common.py argues for).
set -euo pipefail

VMSINGLE_SVC="vmsingle-victoria-metrics-k8s-stack"
VLSINGLE_SVC="vlsingle-victoria-metrics-k8s-stack"
MONITORING_NS="monitoring"

die() {
    printf 'query: %s\n' "$1" >&2
    exit 2
}

url() { # $1=string → percent-encoded, safe for a query string
    python3 -c 'import sys, urllib.parse; print(urllib.parse.quote(sys.argv[1], safe=""))' "$1"
}

raw() { # $1=proxy path → pretty-printed JSON, or exit 2 with the reason
    local out
    if ! out=$(kubectl get --raw "$1" 2>&1); then
        die "kubectl get --raw failed: $(printf '%s' "$out" | head -1)"
    fi
    printf '%s\n' "$out" | python3 -m json.tool 2>/dev/null || printf '%s\n' "$out"
}

sync_query() { # $1=svc $2=port $3=api path with its own query string
    command -v kubectl >/dev/null || die "kubectl not found in PATH"
    command -v python3 >/dev/null || die "python3 not found in PATH"
    raw "/api/v1/namespaces/$MONITORING_NS/services/$1:$2/proxy/$3"
}

cmd="${1:-}"
shift || true
case "$cmd" in
    prom)
        expr="${1:?usage: query.sh prom <promql>}"
        sync_query "$VMSINGLE_SVC" 8428 "api/v1/query?query=$(url "$expr")"
        ;;
    logs)
        logsql="${1:?usage: query.sh logs <logsql>}"
        # limit is fixed small: these are for reading, and a broad LogsQL query can
        # return hundreds of megabytes of lines nobody asked for.
        sync_query "$VLSINGLE_SVC" 9428 "select/logsql/query?query=$(url "$logsql")&limit=20"
        ;;
    pve)
        path="${1:?usage: query.sh pve <api-path> [jq-filter]}"
        filter="${2:-.data}"
        for v in PROXMOX_VE_ENDPOINT PROXMOX_VE_API_TOKEN; do
            [ -n "${!v:-}" ] || die "$v is unset — run this from an interactive shell (chezmoi env.d, ADR-0011)"
        done
        command -v curl >/dev/null || die "curl not found in PATH"
        command -v jq >/dev/null || die "jq not found in PATH"
        # -k only when the checkout says the endpoint's certificate is self-signed;
        # the token is the credential, and silencing TLS verification by default would
        # make a misconfigured endpoint fail in a way nobody notices.
        tls=()
        [ "${PROXMOX_VE_INSECURE:-false}" = "true" ] && tls=(-k)
        out=$(curl -fsS "${tls[@]+"${tls[@]}"}" \
            -H "Authorization: PVEAPIToken=$PROXMOX_VE_API_TOKEN" \
            "${PROXMOX_VE_ENDPOINT%/}/api2/json/${path#/}") ||
            die "PVE API GET ${path} failed (endpoint ${PROXMOX_VE_ENDPOINT} unreachable, or the token expired)"
        printf '%s' "$out" | jq "$filter"
        ;;
    *)
        printf 'query: unknown surface "%s"\n' "$cmd" >&2
        printf 'usage: query.sh prom <promql> | logs <logsql> | pve <api-path> [jq-filter]\n' >&2
        exit 2
        ;;
esac
