#!/usr/bin/env bash
# Thin CLI adapter for `scripts/tfgate.py apply` (ADR-0011).
#
# Usage: bash scripts/tf-apply.sh terraform
#        bash scripts/tf-apply.sh terraform/cloudflare
set -euo pipefail

REPO_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
exec python3 "$REPO_ROOT/scripts/tfgate.py" apply "${1:-}"
