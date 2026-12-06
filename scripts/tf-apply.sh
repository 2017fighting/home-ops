#!/usr/bin/env bash
# Thin CLI adapter for `scripts/tfgate.py apply` (ADR-0011).
#
# The interpreter comes from the repository's ONE project environment (pyproject.toml +
# uv.lock, #537). `--project` is what makes the answer independent of the caller's cwd.
#
# Usage: bash scripts/tf-apply.sh terraform
#        bash scripts/tf-apply.sh terraform/cloudflare
set -euo pipefail

REPO_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
# A missing runner is a refusal in tfgate's own vocabulary — `GateError` prints
# `<label>: <reason>` and answers 1 — so this is not a 127 eight seconds into a plan.
command -v uv >/dev/null || {
    printf 'tf-apply: uv not found in PATH (mise install)\n' >&2
    exit 1
}
exec uv run --quiet --locked --project "$REPO_ROOT" "$REPO_ROOT/scripts/tfgate.py" apply "${1:-}"
