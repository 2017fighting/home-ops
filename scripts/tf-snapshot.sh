#!/usr/bin/env bash
# Thin CLI adapter for `scripts/tfgate.py snapshot` (ADR-0011).
#
# The interpreter comes from the repository's ONE project environment (pyproject.toml +
# uv.lock, #537); `--project` keeps it independent of the caller's cwd.
#
# Usage: bash scripts/tf-snapshot.sh [terraform|terraform/cloudflare]
set -euo pipefail

REPO_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
# A missing runner is a refusal, not a crash: same words and same exit code as tfgate's
# own `GateError` (see scripts/tf-apply.sh).
command -v uv >/dev/null || {
    printf 'tf-snapshot: uv not found in PATH (mise install)\n' >&2
    exit 1
}
exec uv run --quiet --locked --project "$REPO_ROOT" "$REPO_ROOT/scripts/tfgate.py" snapshot "${1:-terraform}"
