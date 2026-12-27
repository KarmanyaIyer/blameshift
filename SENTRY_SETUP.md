# Streaming BlameShift Live to Sentry Cloud

Everything in BlameShift captures scrubbed local Sentry 3.1.0 envelopes by default (`$0.00`). To stream real two-process distributed traces into your own free Sentry Developer organization:

## 1. Create a Free Sentry Python Project (~2 min)
1. Sign into [sentry.io](https://sentry.io/) (free Developer plan includes Sentry Agent Tracing with no credit card required).
2. Create a new **Python** project (e.g., `blameshift`) and copy its **Client Key (DSN)**.
3. Configure `.env`:
   ```bash
   cp .env.example .env
   # Set SENTRY_DSN=https://...@...ingest.us.sentry.io/...
   ```

## 2. Stream 12 Live Hero Runs (~2–3 min on Apple Silicon, $0.00 spend)
```bash
./scripts/run_sentry_live.sh
```
This runs both local MLX open-weight models (`qwen3.5-4b` and `lfm3-1.7b`) across `blameshift@v1`, `blameshift@v2`, and `blameshift@v3` on two unseen holdout showcase repos (`09-hmac-const-prefix` and `10-cron-step-bounds`), forwarding every Process A (`agent`) and Process B (`mcp`) envelope live to Sentry Cloud.

## 3. Capture the 6 Live Sentry Cloud Screenshots
Save screenshots into `screenshots/` (or upload directly to DEV.to):
1. **`01_ai_agents_overview.png`** — **Dashboards → AI Agents → Overview** comparing token usage, latency, and error rates across releases `blameshift@v1`, `blameshift@v2`, `blameshift@v3`.
2. **`02_v1_green_washed_trace.png`** — **Traces → AI Spans** on a `blameshift@v1` trace showing an `mcp.server` span marked green (`ok`) despite returning `isError=true` in the payload.
3. **`03_v2_red_guard_tax_trace.png`** — **Traces → AI Spans** on a `blameshift@v2` trace showing red `mcp.server` `isError=true` spans (`PROOF_REQUIRED` / `INVALID_REF`) and linear-walk token expansion.
4. **`04_v3_proven_bisect_trace.png`** — **Traces → AI Spans** on a `blameshift@v3` trace showing two-process distributed propagation (`gen_ai.invoke_agent → gen_ai.chat + execute_tool → http.client → http.server → mcp.server → gen_ai.decide`) converging in `O(log N)` steps.
5. **`05_conversations_replay.png`** — **AI Agents → Conversations** showing a stitched multi-turn conversation (`gen_ai.conversation.id`) across Process A LLM calls and Process B MCP tool responses.
6. **`06_span_metric_monitor.png`** — **Alerts / Explore Spans** query catching unverified submissions in production with zero ground-truth labels:
   ```text
   span.op:gen_ai.invoke_agent bisect.submitted:true bisect.bracket_proven:false
   ```
