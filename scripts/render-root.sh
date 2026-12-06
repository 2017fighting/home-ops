#!/usr/bin/env bash
# Thin CLI adapter for `scripts/buildroots.py` (#335).
#
# The interpreter comes from the repository's one project environment (pyproject.toml +
# uv.lock, #537): `--project` so the answer does not depend on the caller's cwd.
#
# Usage: bash scripts/render-root.sh --list [repo-root]
#        bash scripts/render-root.sh --render-all <out-dir> [--jobs N] [--repo ROOT]
#        bash scripts/render-root.sh <build-root-dir>
#        mise run render <build-root-dir>
set -euo pipefail

REPO_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
exec uv run --quiet --locked --project "$REPO_ROOT" "$REPO_ROOT/scripts/buildroots.py" "$@"
