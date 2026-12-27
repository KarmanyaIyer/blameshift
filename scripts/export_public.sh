#!/usr/bin/env bash
set -euo pipefail

# Export ONLY clean public repo files (excludes STATUS.md, official/, .env, .venv, workspaces)
# and run a strict OpSec scan before any manual git push.

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT_DIR="${1:-/tmp/blameshift-public-export}"

rm -rf "$OUT_DIR"
mkdir -p "$OUT_DIR"

for item in pyproject.toml .gitignore .env.example README.md SENTRY_SETUP.md demo.html src scripts tests upstream assets screenshots replay drafts; do
  if [[ -e "$ROOT_DIR/$item" ]]; then
    cp -R "$ROOT_DIR/$item" "$OUT_DIR/$item"
  fi
done

# Serve standalone replay explorer directly at GitHub Pages root (/) as well as /replay/
if [[ -f "$OUT_DIR/replay/index.html" ]]; then
  cp "$OUT_DIR/replay/index.html" "$OUT_DIR/index.html"
fi
touch "$OUT_DIR/.nojekyll"

mkdir -p "$OUT_DIR/runs/benchmark"
for f in all_runs.json summary.json; do
  if [[ -f "$ROOT_DIR/runs/benchmark/$f" ]]; then
    cp "$ROOT_DIR/runs/benchmark/$f" "$OUT_DIR/runs/benchmark/$f"
  fi
done

# Strip any pycache
find "$OUT_DIR" -name "__pycache__" -type d -exec rm -rf {} + 2>/dev/null || true

# Strict OpSec scan for concrete local paths, usernames, hostnames, or live DSNs
echo "Running OpSec scan on $OUT_DIR..."
HOST_SHORT="$(hostname -s)"
if grep -rnE "(/Users/[A-Za-z0-9._-]+|/home/[A-Za-z0-9._-]+|${USER}|${HOST_SHORT}|https://[0-9a-f]{16,}@[a-z0-9.-]*sentry\.io)" "$OUT_DIR" --exclude="*.png" --exclude="*.mp4"; then
  echo "OPSEC_FAIL: Sensitive string detected in export!" >&2
  exit 1
fi
echo "OPSEC_CLEAN: 0 matches in $OUT_DIR"
