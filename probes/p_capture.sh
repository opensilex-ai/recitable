#!/bin/bash
# T7 probe: capture with the real Ollama binary, the real local model, sandbox-exec and memU, in a temporary
# clone and HOME with synthetic transcripts. Writes its report to logs/capture/p_capture.out (or $1).
set -uo pipefail
REPO=$(cd "$(dirname "$0")/.." && pwd)
OUT=${1:-$REPO/logs/capture/p_capture.out}
mkdir -p "$(dirname "$OUT")"
{ echo "# $(date -u +%FT%TZ) $(hostname -s), ollama $(ollama --version 2>/dev/null | awk '{print $NF}'), repo $(git -C "$REPO" rev-parse --short HEAD)"
  "$(uv tool dir)/memu-cli/bin/python" -I -B "$REPO/probes/p_capture.py"; } 2>&1 | tee "$OUT"
grep -q '^p_capture: ALL PASS' "$OUT"
