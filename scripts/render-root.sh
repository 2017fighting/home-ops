#!/usr/bin/env bash
# Thin CLI adapter for `scripts/buildroots.py` (#335).
#
# Usage: bash scripts/render-root.sh --list [repo-root]
#        bash scripts/render-root.sh --render-all <out-dir> [--jobs N] [--repo ROOT]
#        bash scripts/render-root.sh <build-root-dir>
#        mise run render <build-root-dir>
set -euo pipefail

REPO_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
exec uv run --quiet --script "$REPO_ROOT/scripts/buildroots.py" "$@"
