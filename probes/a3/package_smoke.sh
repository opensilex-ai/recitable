#!/bin/bash
# A3 proof, rerunnable: build, install and check the package in a throwaway tree. Usage: package_smoke.sh [commit] [--keep]
set -euo pipefail
REPO=$(cd "$(dirname "$0")/../.." && pwd)
COMMIT=${1:-HEAD}
shift || true
exec python3 -I "$REPO/probes/a3/package_smoke.py" "$REPO" "$(git -C "$REPO" rev-parse "$COMMIT")" "$@"
