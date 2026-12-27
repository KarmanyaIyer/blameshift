#!/usr/bin/env bash
set -euo pipefail

# Stream 12 curated hero runs (2 local MLX models x v1/v2/v3 x 2 showcase repos)
# live into Sentry Cloud (~2-3 minutes on Apple Silicon, $0.00 spend).

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

if [[ -f .env ]]; then
  set -a
  # shellcheck disable=SC1091
  source .env
  set +a
fi

if [[ -z "${SENTRY_DSN:-}" ]]; then
  echo "ERROR: SENTRY_DSN is not set. Put SENTRY_DSN=... in .env (or pass via environment) first." >&2
  exit 1
fi

echo "Streaming 12 live hero runs to Sentry Cloud (release blameshift@v1, @v2, @v3)..."
.venv/bin/python scripts/run_benchmark.py --live-hero --out runs/live_sentry
echo "Done! Open Sentry -> Dashboards -> AI Agents, Traces (AI Spans), Conversations, and MCP Server."
