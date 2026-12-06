#!/usr/bin/env bash
# Read-only lookups for debugging this cluster from the outside — the CLI adapter.
#
# WHY IT EXISTS. A debugging session reaches for the same three surfaces over and over — the
# metrics store, the log store, the hypervisor — and every one of them used to cost a
# hand-rolled `kubectl port-forward` + `curl` + `python -c` incantation (16, 16 and 12 times in
# the 2026-11-17 freeze session alone). The incantations were never quite alike: a forgotten
# port, a mangled URL encoding, a token header typed from memory. One place each is also one
# place to fix when the Service, the port or the credential moves.
#
# WHAT LIVES WHERE. This file is an ADAPTER and nothing else: it finds `uv` and execs
# scripts/lookups.py through the repository's project environment, where the three surfaces,
# their Service names and ports, the percent-encoding, the jq filter and the exit contract
# live — and where they are testable offline through three recorded ports
# (scripts/tests/test_lookups.py). Before #473 those facts
# were spread over this bash script, whose `${1:?usage}` exited 1 where the header promised 2
# and whose untrapped `jq` handed jq's own 2–5 out of the assignment; a contract with three
# exits from it does not stay true, so it moved to the one seam audit_common.run_cli is.
#
# Everything here is a GET. There is no apply, no import, no write: this is the tool you reach
# for to find out what is true, and it stays safe to run while an incident is live.
#
# Usage:
#   scripts/query.sh prom '<promql>'        → /api/v1/query on VMSingle (instant vector)
#   scripts/query.sh logs '<logsql>'        → /select/logsql/query on VLSingle
#   scripts/query.sh pve '<api-path>' [jq]  → read-only GET on the PVE API (.data by default)
# Exit: 0 answered, 2 could not look (missing tool, unset credential, unreachable store).
#       Exit 2 is not 1: "the answer is empty" and "nothing answered" must not look alike
#       (the same distinction scripts/audit_common.py argues for, and the seam it enforces).
set -euo pipefail

# The runner is a tool like kubectl: its absence is "could not look", not a 127. Since #537
# the interpreter itself comes from the repository's one project environment (pyproject.toml
# + uv.lock), so `uv` is what has to be on PATH — not `python3` — and `--project` keeps the
# answer independent of the caller's cwd.
REPO_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
command -v uv >/dev/null || {
    printf 'query: uv not found in PATH (mise install)\n' >&2
    exit 2
}
exec uv run --quiet --locked --project "$REPO_ROOT" "$REPO_ROOT/scripts/lookups.py" "$@"
