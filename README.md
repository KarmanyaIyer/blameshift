# BlameShift

**Forensic Trace Debugging of an Autonomous Two-Process `git-bisect` MCP Agent with Sentry Agent Tracing (`sentry-sdk==3.1.0`)**

![BlameShift Cover](./assets/cover.png)

BlameShift is a reproducible Python + FastMCP + OpenAI-SDK regression-hunting agent built for the [Sentry Agent Tracing Challenge (`#sentrychallenge`)](https://dev.to/challenges/sentry-2026-12-02). It instruments two OS processes (`agent` + `mcp-server`) end-to-end with `sentry-sdk==3.1.0`, evaluates `v1 → v2 → v3` across **72 symmetric local runs** (`2` local open-weight MLX models × `3` releases × `12` deterministic 18-commit Python repositories, including `4` unseen holdouts) at **`$0.00` API spend**, and includes a standalone minimal reproduction for an upstream `sentry-sdk==3.1.0` `MCPIntegration` `isError=True` bug.

---

## Verified Benchmark Summary (`runs/benchmark/summary.json`)

| Release | Proven Correct | Wrong Blames | Unproven Guesses | No Submission | Total Tokens (24 runs) | Tokens / Proven Fix | Median Latency | Model Errors | Shadow Cost (`$0` actual) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **`blameshift@v1`** *(Naive, stock SDK)* | 0 / 24 | 1 (decoy) | 8 | 15 | 400,721 | ∞ | 12.72s | 90 | $0.032220 |
| **`blameshift@v2`** *(Proof gate + fixed SDK)* | 4 / 24 | 0 | 0 | 20 | 526,788 *(+31.5%)* | 131,697 | 15.93s | 75 | $0.045758 |
| **`blameshift@v3`** *(Bisect state + parser fix)* | **24 / 24 (100%)** | **0** | **0** | **0** | **127,700** *(-75.8%)* | **5,321** *(24.75×)* | **10.92s** | **0** | $0.010189 |

### 9,949-Span Envelope Hygiene Audit
- `agent_traces`: **72 / 72** (`0` stray non-agent traces)
- `distributed_two_process_traces`: **72 / 72** (`0` broken parent links)
- `mcp_spans_missing_conversation_id`: **0 / 510**
- `corrupted_shadow_cost_spans`: **0 / 675**
- `agent_starlette_sdk_bleed`: **0** · `session_finish_mcp_spans`: **0** · `host_path_leaks`: **0**
- `mcp_green_washed_errors_in_v1`: **11** → `mcp_properly_red_errors_in_v2_v3`: **6**

---

## Quick Start

### 1. Install & Verify Locally (`$0.00`, no LLM required)
```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/pytest -q
```

### 2. Reproduce the Upstream `sentry-sdk==3.1.0` `MCPIntegration` `isError=True` Bug
```bash
.venv/bin/python upstream/sentry-python-mcp-iserror/repro_mcp_iserror.py
```
Runs against real `MCPServer.streamable_http_app(json_response=True, stateless_http=True)` and prints the exact `BEFORE` (`status="ok"`, `mcp.tool.result.is_error=null`) vs `AFTER` (`status="error"`, `mcp.tool.result.is_error=true`) spans. See [`upstream/sentry-python-mcp-iserror/README.md`](./upstream/sentry-python-mcp-iserror/README.md).

### 3. Open the Zero-Login Interactive Trace & Conversations Replay
Open [`replay/index.html`](./replay/index.html) directly in any browser (no login or server required) to inspect all 72 distributed traces (`9,949` spans) and step-by-step model transcripts.

### 4. Stream Live Traces to Sentry Cloud
See [`SENTRY_SETUP.md`](./SENTRY_SETUP.md) for the 2-minute free Sentry Developer setup and `./scripts/run_sentry_live.sh`.

---

## Repository Layout

- `src/blameshift/telemetry.py` — `sentry-sdk==3.1.0` `DualEnvelopeTransport`, `data_collection`, `before_send_span` path scrubbing & float shadow-cost tagging, and `mcp_iserror_fix_middleware`.
- `src/blameshift/mcp_server.py` — Process B FastMCP Streamable HTTP server, `SentryContextHeaderMiddleware`, Git worktree isolation, `v2` proof gate, and `v3` server-side bisect bracket state machine.
- `src/blameshift/agent.py` — Process A OpenAI-SDK agent loop (`OpenAIIntegration` + `HttpxIntegration`), per-episode `set_new_propagation_context()`, and `v3` `JSONDecoder.raw_decode` extraction.
- `src/blameshift/repos.py` — 12 deterministic 18-commit Python Git benchmark repos (`8` eval + `4` unseen holdout) with 2 code-level decoy commits each.
- `src/blameshift/audit.py` — Automated multi-process Sentry 3.1.0 span envelope auditor.
- `src/blameshift/charts.py`, `replay_builder.py`, `video_builder.py` — Reproducible charts, standalone HTML trace/conversation explorer, and 1080p MP4 demo generator.
- `upstream/sentry-python-mcp-iserror/` — Standalone upstream bug reproducer and issue draft.
- `drafts/post.md` — DEV.to `#sentrychallenge` submission draft.
- `assets/` — Publication charts, replay screenshot, cover image, and `blameshift_demo.mp4`.
- `runs/benchmark/` — Verified 72-run `all_runs.json` and `summary.json`.
