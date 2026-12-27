---
title: "BlameShift: Forensic Debugging of a git-bisect MCP Agent with Sentry Agent Tracing (and Catching an Upstream SDK Bug)"
published: false
tags: devchallenge, sentrychallenge
cover_image: ./assets/cover.png
---

*This is a submission for the [Sentry Agent Tracing Challenge](https://dev.to/challenges/sentry-2026-12-02)*

---

## What I Built

**BlameShift** is an autonomous two-process `git-bisect` regression-hunting agent built for engineers who want an agent to pinpoint the exact commit that broke a failing test suite—without trusting an LLM's guess from commit messages alone.

Most coding agents fail silently on regression triage in two expensive ways: they read a plausible-looking commit diff and blame a **decoy** without running tests, or they burn tens of thousands of tokens crawling commit history linearly when you try to constrain them. I built BlameShift specifically to put both failure modes under **Sentry Agent Tracing (`sentry-sdk==3.1.0`)**, measure what actually broke across two local open-weight models, and ship trace-driven fixes verified on unseen repositories.

### Architecture & Evaluation Setup

- **Two-process distributed runtime:**
  - **Process A (Agent):** Python `3.12` + `openai` SDK talking to a local OpenAI-compatible `mlx_lm.server`, invoking remote tools over Streamable HTTP MCP.
  - **Process B (MCP Tool Server):** Separate `uvicorn` + `Starlette` + `mcp==2.4.1` (`MCPServer.streamable_http_app`) exposing four Git/pytest tools (`list_commits`, `show_commit`, `run_tests`, `submit_blame`) over isolated `git worktree` checkouts.
- **Models & hardware (`$0.00` inference spend):** Both models ran locally on Apple Silicon via MLX at `temperature=0.0` (so every behavioral shift is attributable to instrumentation and harness engineering, not sampling noise):
  - `qwen3.5-4b` (`Qwen3.5-4B-MLX-4bit`)
  - `lfm3-1.7b` (`LFM3-1.7B-MLX-8bit`)
- **Symmetric 72-run benchmark:** `2 models × 3 releases (v1, v2, v3) × 12 deterministic 18-commit Python Git repositories` (`8` development `eval` repos + `4` unseen `holdout` repos never inspected during iteration). Every repository injects one real bug at a deterministic commit depth (`idx 3..14`) plus **two code-level decoy commits** whose commit messages and comments look suspiciously related to the failing symptom.

A run only counts as **`PROVEN_OK`** if the agent executes `pytest` on both the culprit commit (`FAIL`) and its immediate parent (`PASS`), then submits that exact SHA.

---

## Demo

- **Interactive Zero-Login Trace Waterfall & Conversations Replay (GitHub Pages):** [https://karmanyaiyer.github.io/blameshift/](https://karmanyaiyer.github.io/blameshift/) — ships every captured span and transcript from all 72 runs (`9,949` Sentry 3.1.0 spans) with direct deep links:
  - [`v1` green-washed 11-turn `INVALID_REF` death spiral](https://karmanyaiyer.github.io/blameshift/?model=qwen3.5-4b&repo=10-cron-step-bounds&mode=v1)
  - [`v1` zero-test decoy trap (`WRONG_DECOY`)](https://karmanyaiyer.github.io/blameshift/?model=qwen3.5-4b&repo=09-hmac-const-prefix&mode=v1)
  - [`v2` linear crawl + Guard Tax + red `PROOF_REQUIRED`](https://karmanyaiyer.github.io/blameshift/?model=qwen3.5-4b&repo=10-cron-step-bounds&mode=v2)
  - [`v3` `1.7B` red error recovery to `PROVEN_OK`](https://karmanyaiyer.github.io/blameshift/?model=lfm3-1.7b&repo=09-hmac-const-prefix&mode=v3)
- **1080p Captioned Walkthrough Video:** [https://karmanyaiyer.github.io/blameshift/demo.html](https://karmanyaiyer.github.io/blameshift/demo.html) (also in-repo at [`assets/blameshift_demo.mp4`](https://github.com/KarmanyaIyer/blameshift/blob/main/assets/blameshift_demo.mp4))

![BlameShift Standalone Sentry 3.1.0 Trace & Conversations Replay](./assets/replay_screenshot.png)

---

## Code

- **Public Repository:** [https://github.com/KarmanyaIyer/blameshift](https://github.com/KarmanyaIyer/blameshift)
- **Upstream `sentry-sdk==3.1.0` Minimal Reproduction:** [`upstream/sentry-python-mcp-iserror/repro_mcp_iserror.py`](https://github.com/KarmanyaIyer/blameshift/blob/main/upstream/sentry-python-mcp-iserror/repro_mcp_iserror.py) (standalone zero-LLM script reproducing the `MCPIntegration` `isError=True` bug against stock `sentry-sdk==3.1.0` + `mcp==2.4.1`)

Quick local verification (runs the full unit suite + upstream bug reproducer with `$0.00` spend):

```bash
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/pytest -q
.venv/bin/python upstream/sentry-python-mcp-iserror/repro_mcp_iserror.py
# With your free Sentry Developer DSN in .env:
./scripts/run_sentry_live.sh
```

---

## How I Traced My Agent with Sentry

BlameShift uses **`sentry-sdk==3.1.0`** with strict process-scoped integrations and a `DualEnvelopeTransport` that records scrubbed Sentry 3.1.0 envelopes locally (for deterministic CI auditing and offline replay) while forwarding identical envelopes to Sentry Cloud when `SENTRY_DSN` is set.

### 1. Distributed Two-Process Span Topology

Every agent run produces one clean distributed trace crossing the OS process boundary via W3C `sentry-trace` + `baggage` headers plus an `X-BlameShift-Conversation-Id` header:

```text
Process A (blameshift-agent)
└── gen_ai.invoke_agent  [invoke_agent blameshift-v3]  (bisect.submitted, bisect.bracket_proven)
    ├── gen_ai.chat      [chat qwen3.5-4b]             (OpenAIIntegration: input/output tokens, shadow cost)
    ├── gen_ai.execute_tool [execute_tool run_tests]
    │   └── http.client  [POST /mcp]                   (HttpxIntegration: injects sentry-trace + baggage)
    │       └── Process B (blameshift-mcp)
    │           └── http.server [/mcp]                 (StarletteIntegration + SentryContextHeaderMiddleware)
    │               └── mcp.server [tools/call run_tests] (MCPIntegration + isError middleware in v2/v3)
    │                   └── subprocess [git worktree / pytest]
    └── gen_ai.decide    [decide bisect_verdict]
```

### 2. Three Real `sentry-sdk==3.1.0` Pitfalls We Hit and Fixed

Instrumenting a real multi-process agent on `sentry-sdk==3.1.0` exposed three non-obvious SDK details that aren't obvious from toy single-turn examples:

1. **`send_default_pii` was replaced by `data_collection` in `3.1.0`:** Passing `send_default_pii=True` raises `TypeError: Unknown option 'send_default_pii'`. Enabling full AI prompt/tool payloads cleanly requires structured opt-in:
   ```python
   sentry_sdk.init(
       release=f"blameshift@{version}",
       traces_sample_rate=1.0,
       data_collection={
           "gen_ai": {"inputs": True, "outputs": True},
           "mcp": {"inputs": True, "outputs": True},
       },
       integrations=[OpenAIIntegration(), HttpxIntegration()],
       disabled_integrations=[StarletteIntegration()],  # zero server-SDK bleed into Process A
       before_send_span=before_send_span,
       auto_enabling_integrations=False,
   )
   ```
2. **Sequential episode `trace_id` bleed in worker loops:** Running multiple episodes in one Python worker process caused consecutive runs to inherit the same `propagation_context` (`trace_id`) unless you explicitly reset it per episode:
   ```python
   with sentry_sdk.isolation_scope():
       sentry_sdk.get_isolation_scope().set_new_propagation_context()
       with sentry_sdk.start_span(
           name=f"invoke_agent blameshift-{version}",
           attributes={
               "sentry.op": OP.GEN_AI_INVOKE_AGENT,
               SPANDATA.GEN_AI_OPERATION_NAME: "invoke_agent",
               SPANDATA.GEN_AI_AGENT_NAME: f"blameshift-{version}",
               SPANDATA.GEN_AI_CONVERSATION_ID: conversation_id,
           },
           parent_span=None,
       ) as root_span:
           ...
   ```
3. **Typed span attributes & local-model normalization in `before_send_span`:** In `sentry-sdk 3.1.0`, custom numeric attributes must be assigned as raw Python `float` values so they serialize cleanly as `{"type": "double"}` for Sentry dashboards and alerts. Inside `before_send_span`, we attach `blameshift.shadow_cost_usd` (cloud-equivalent API cost at `$0.10/$0.30` per 1M tokens for `qwen3.5-4b` and `$0.05/$0.15` for `lfm3-1.7b`, alongside `blameshift.actual_cost_usd = 0.0`), normalize local model filesystem paths to clean model IDs (`qwen3.5-4b`, `lfm3-1.7b`), stamp `gen_ai.conversation.id` across both processes, and scrub local host paths.

### 3. Where Every Signal Appears in Sentry

- **Dashboards → AI Agents (Overview, Models, Tools):** Compares token volume, latency, and tool error rates across releases `blameshift@v1`, `blameshift@v2`, and `blameshift@v3`, split by `qwen3.5-4b` vs `lfm3-1.7b`.
- **Traces → AI Spans:** Isolates the cross-process waterfall (`gen_ai.invoke_agent → gen_ai.chat + execute_tool → mcp.server → gen_ai.decide`) to spot loops, blocked submits, and green-washed MCP errors.
- **AI Agents → Conversations:** Stitches every Process A LLM turn and Process B MCP tool response under `gen_ai.conversation.id` (`510/510` MCP spans stitched, `0` missing).
- **Explore → Traces / Span Monitoring:** Surfaces custom `bisect.outcome` (`PROVEN_OK`, `WRONG_DECOY`, `NO_SUBMISSION`) and verifies our `MCPIntegration` error fix live in Sentry Cloud:
  ```text
  span.op:gen_ai.invoke_agent   (Group By: bisect.outcome)
  span.op:gen_ai.invoke_agent bisect.outcome:WRONG_DECOY
  span.op:mcp.server span.status:error
  ```

---

## What the Traces Showed

### 1. How the Agent Performs (Latency, Tokens, Cost)

Across all **72 symmetric runs** (`9,949` spans, `876` envelope items, `1,055,209` total tokens, `$0.088167` cloud-equivalent shadow cost at `$0.00` actual local spend), the release progression tells a sharp three-act story:

| Release | Proven Correct | Wrong Blames (Decoy) | Unproven Guesses | No Submission | Total Tokens (24 runs) | Mean Tokens / Run | Tokens / Proven Fix | Median Latency | Mean `pytest` Runs | Model JSON Errors | Shadow API Cost (`$0` actual) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **`blameshift@v1`** *(Naive, stock SDK)* | **0 / 24** | 1 (1 decoy) | 8 | 15 | 400,721 | 16,697 | ∞ | 12.72s | 1.42 | 90 | $0.032220 |
| **`blameshift@v2`** *(Proof gate, fixed SDK)* | **4 / 24** | 0 | 0 | 20 | **526,788** *(+31.5%)* | **21,950** | **131,697** | **15.93s** | 6.75 | 75 | $0.045758 |
| **`blameshift@v3`** *(Bisect state + parser fix)* | **24 / 24 (100%)** | **0** | **0** | **0** | **127,700** *(-75.8% vs v2)* | **5,321** | **5,321** *(24.75× lower)* | **10.92s** | 6.04 | **0** | $0.010189 |

Breaking it down by model and unseen holdout split confirms the gains generalize with zero overfitting:

| Model & Split | `v1` Proven | `v1` Mean Tok | `v2` Proven | `v2` Mean Tok | `v3` Proven | `v3` Mean Tok | `v3` Median Latency |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `qwen3.5-4b` · `eval` (8 repos) | 0/8 *(6 lucky)* | 17,425 | 2/8 | **31,226** | **8/8** | **5,129** | 11.83s |
| `qwen3.5-4b` · `holdout` (4 unseen) | 0/4 *(1 decoy)* | 15,291 | 2/4 | **26,538** | **4/4** | **5,095** | 12.56s |
| `lfm3-1.7b` · `eval` (8 repos) | 0/8 | 17,195 | 0/8 | 14,587 | **8/8** | **5,325** | 9.10s |
| `lfm3-1.7b` · `holdout` (4 unseen) | 0/4 | 15,649 | 0/4 | 13,534 | **4/4** | **5,923** | 11.03s |

![BlameShift Outcomes Across Models, Splits, and Versions](./assets/01_scorecard_outcomes.png)

![BlameShift Token Burn and Median Wall Latency](./assets/02_tokens_and_latency.png)

---

### 2. What Went Wrong (Four Failure Modes Exposed by Sentry Traces)

#### Failure Mode A: Zero-Test Diff Guessing & Decoy Traps (`v1`)
Looking only at final accuracy without traces, `qwen3.5-4b` in `v1` might fool a naive evaluator—it happened to name the right SHA on 8 of 12 repos. **Sentry AI Spans exposed the illusion immediately:** across all 12 `v1` runs, `qwen3.5-4b` executed **`0` `run_tests` calls (`mean_tests: 0.0`)**. It was reading `show_commit` diffs (`mean_diff_kb: 3.09 KB` on eval) and guessing!

On unseen holdout `09-hmac-const-prefix` (`trace=eb8b050723b1`, `conv-qwen3.5-4b-v1-09-hmac-const-prefix-e89deaa8`), that shortcut backfired spectacularly: after burning **24,013 tokens** and **21.7s** inspecting diffs without running a single test, it confidently blamed decoy commit `6b522996` instead of true culprit `cee6f09d`:

```json
{"tool": "submit_blame", "args": {
  "sha": "6b5229968aa2982b329af079b04ecbc7747f2269",
  "explanation": "This commit changed header.removeprefix(\"sha256=\") to header.lstrip(\"sha256=\") which greedily strips all hex characters after the prefix..."
}}
```

#### Failure Mode B: The 11-Turn Green-Washed MCP Death Spiral (`v1`)
On unseen holdout `10-cron-step-bounds` (`trace=eae630dd0f2e`, `conv-qwen3.5-4b-v1-10-cron-step-bounds-067ebdf6`), `qwen3.5-4b` called `list_commits` on step 1, then got stuck calling `show_commit` with the **repository name instead of a commit SHA** for **11 consecutive turns**:

```json
{"step": 2, "tool": "show_commit", "args": {"ref": "10-cron-step-bounds"},
 "result": {"error": "INVALID_REF", "message": "Unknown git ref: '10-cron-step-bounds'"}, "is_error": true}
```

It burned **21,032 tokens** (`1,552 → 2,182` input tokens growing every turn) and timed out with `NO_SUBMISSION`. Worse: when I inspected the Sentry spans captured under stock `sentry-sdk==3.1.0`, **all 11 failing `mcp.server` spans were marked `status="ok"` with `mcp.tool.result.is_error=null`**. In Sentry's MCP tool error-rate view, an 11-turn crash loop looked like 100% green `200 OK` tool health! (More on this upstream SDK bug in `## Bonus`.)

#### Failure Mode C: Parser Failures Masquerading as "Weak Model Intelligence" (`lfm3-1.7b` in `v1`/`v2`)
On the scorecard alone, `lfm3-1.7b` scored **`0/12` in `v1` and `0/12` in `v2`**. Easy assumption: a 1.7B model simply isn't smart enough for `git bisect`.

Opening **Sentry Conversations** disproved that in thirty seconds. The traces recorded **90 `model_error` turns in `v1`** and **75 in `v2`**. Inspecting the raw `gen_ai.chat` output on `09-hmac-const-prefix` (`trace=40a5d1660339`, step 12) showed the model was emitting valid tool JSON—wrapped in a stray `</think>` token and duplicated:

```text
{"tool": "show_commit", "args": {"ref": "f75e9996"}}</think>{"tool": "show_commit", "args": {"ref": "f75e9996"}}
```

Our harness's `json.loads()` choked on the trailing `</think>{...}` tail, injected an error prompt back into the conversation, and burned 15,000+ tokens per run arguing with a parser bug.

#### Failure Mode D: The `v2` "Guard Tax" — Safety Without Search Structure
My first fix (`v2`) added a strict server-side proof gate (`submit_blame` returns `CallToolResult(isError=True)` with `PROOF_REQUIRED` unless `run_tests` proved `PASS` on `idx-1` and `FAIL` on `idx`) plus our MCP `isError` telemetry middleware.

It worked on safety: wrong blames dropped `1 → 0`, unproven lucky guesses dropped `8 → 0`, and blocked submits turned bright **RED** in Sentry. **But Sentry's token dashboard immediately flagged a painful regression:**

- Total tokens **increased `+31.5%`** (`400,721 → 526,788`), and `qwen3.5-4b` mean tokens nearly **doubled** (`17,425 → 31,226` on eval; `15,291 → 26,538` on holdout).
- Median latency jumped from `12.72s → 15.93s`.
- Proven accuracy only crept to `4/24` — an awful **`131,697` tokens per proven fix**.

The `v2` trace waterfalls showed why: forced to run tests, `qwen3.5-4b` abandoned binary search and walked commits **linearly backward from `HEAD`**. On `09-hmac-const-prefix` (true bug at `idx 6`), it tested `[17, 16, 15, 14, 12, 11, 10, 9, 8, 7, 6]` — burning **34,409 tokens** across 11 tests and exhausting its 12-step budget one single commit before proving parent `idx 5`!

---

### 3. How I Fixed It (`v2 → v3`)

Armed with exact span evidence from `v1` and `v2`, `blameshift@v3` shipped three targeted fixes:

1. **Server-side bisect bracket state machine (`mcp_server.py`):** Instead of asking a 1.7B–4B model to maintain arithmetic midpoints across 30 KB of scrolling pytest logs, Process B tracks the exact `[good_idx, bad_idx]` bracket per session and returns a compact `<650B` JSON response on every `run_tests` call containing `bracket`, `bracket_proven`, and the exact `suggested_next` midpoint SHA (or `submit_blame` once `bad_idx - good_idx == 1`).
2. **Resilient tool-call extraction (`agent.py`):** Replaced brittle full-string `json.loads()` with `</think>` boundary handling + `json.JSONDecoder().raw_decode()` so duplicated/suffixed reasoning outputs parse cleanly (`model_errors: 75 → 0`).
3. **Truthful MCP error spans (`telemetry.py`):** Kept `mcp_iserror_fix_middleware` active so every `CallToolResult(isError=True)` sets `mcp.tool.result.is_error = True` and `span.status = "error"`.

The payoff in `v3` was immediate and complete across both models and unseen holdout repos:
- **Proven accuracy:** `0/24` (`v1`) → `4/24` (`v2`) → **`24/24` (`100%` in `v3`, including `8/8` unseen holdout)**.
- **Tokens per proven fix:** `131,697` (`v2`) → **`5,321` (`v3`) — a `24.75×` reduction** (`-75.8%` total token burn vs `v2`, `-68.1%` vs `v1`).
- **Exact `O(log₂ N)` convergence:** On `10-cron-step-bounds` (`bug=idx 10`), `qwen3.5-4b` jumped `[17, 0, 8, 12, 10, 9]` — 6 tests, `5,088` tokens (`4.1×` cheaper than `v1`, `5.8×` cheaper than `v2`), `PROVEN_OK`.
- **Verified real-time error recovery:** Even when `lfm3-1.7b` in `v3` tried an impatient early `submit_blame(f75e9996)` at step 3 on unseen holdout `09-hmac-const-prefix` (`trace=d2ea0e924478`), our middleware marked that `mcp.server` span **RED** (`PROOF_REQUIRED`), the model accepted the feedback, bisected `[17, 0, 16, 8, 4, 6, 5]`, and submitted the proven culprit `cee6f09d` on step 9 (`7,245` tokens).

![Real Sentry 3.1.0 Distributed Trace Waterfalls across v1, v2, and v3](./assets/03_trace_waterfall_comparison.png)

![Bisect Search Trajectories: v1 Guessing vs v2 Linear Crawl vs v3 Binary Convergence](./assets/04_bisect_search_paths.png)

---

## Traces and Screenshots

### Automated 9,949-Span Envelope Audit (`src/blameshift/audit.py`)

Before streaming to Sentry Cloud, an automated audit checks every single captured Sentry 3.1.0 envelope item across all 72 runs:

```json
{
  "total_spans": 9949,
  "agent_traces": 72,
  "distributed_two_process_traces": 72,
  "stray_non_agent_traces": 0,
  "broken_parent_links": 0,
  "chat_spans_total": 675,
  "corrupted_shadow_cost_spans": 0,
  "mcp_spans_total": 510,
  "mcp_spans_missing_conversation_id": 0,
  "session_finish_mcp_spans": 0,
  "agent_starlette_sdk_bleed": 0,
  "host_path_leaks": 0,
  "mcp_green_washed_errors_in_v1": 11,
  "mcp_properly_red_errors_in_v2_v3": 6
}
```

### Live Sentry Cloud Verification & Screenshots (100% Zero-Drop Ingestion Parity)

Streaming all **12 curated hero runs** (`qwen3.5-4b` + `lfm3-1.7b` × `blameshift@v1`, `@v2`, `@v3` × unseen holdouts `09-hmac-const-prefix` & `10-cron-step-bounds`) via `./scripts/run_sentry_live.sh` into a live Sentry Developer project (`blameshift`) matched our local envelope audit **to the exact span**:
- **LLM Calls:** `121 / 121` (`lfm3-1.7b`: `62`, `qwen3.5-4b`: `59`)
- **Tokens Used:** `192,079 / 192,079` (`qwen3.5-4b`: `119,352`, `lfm3-1.7b`: `72,727`)
- **Tool Calls:** `95 / 95` (`run_tests`: `61`, `show_commit`: `21`, `list_commits`: `7`, `submit_blame`: `6`)
- **Two-Process Distributed Traces & Stitched Conversations:** `12 / 12` (`1,782` live spans, `0` broken parent links, `0` host-path leaks)

#### 1. Dashboards → AI Agents Overview (`121` LLM calls, `192,079` tokens, `95` tool calls)
![Sentry Cloud AI Agents Overview Dashboard](./screenshots/01_ai_agents_overview.png)

#### 2. Traces → Agent Activity on `blameshift@v1` (`b6c89a78099c`, `10-cron-step-bounds`)
Shows `qwen3.5-4b` stuck repeating `show_commit(ref="10-cron-step-bounds")` 11 consecutive times (`21K` tokens, `26.42s`, `12` LLM calls, `0` `run_tests` calls):
![Sentry Cloud v1 Agent Activity Timeline](./screenshots/02_v1_agent_activity.png)

#### 3. Traces → Full Two-Process Waterfall on `blameshift@v1` (`b6c89a78099c`) — Green-Washed MCP Bug Live
Notice the exact cross-process propagation (`gen_ai.invoke_agent → gen_ai.execute_tool → http.client → http.server POST /mcp → mcp.server tools/call show_commit → subprocess git rev-parse`) and the **upstream `sentry-sdk==3.1.0` green-washing bug in action**: the Process A `gen_ai.execute_tool` bar turns **red**, while its child Process B `mcp.server — tools/call show_commit` span stays **purple/ok** despite returning `CallToolResult(isError=True)`:
![Sentry Cloud v1 Two-Process Distributed Waterfall Showing Green-Washed MCP Spans](./screenshots/02_v1_green_washed_trace.png)

#### 4. Traces → Agent Activity on `blameshift@v2` (`13aea7a861f2`, `10-cron-step-bounds`) — The Guard Tax
Forcing tests stopped wrong blames, but tokens ballooned to **`29K` (`33.18s`, `269` spans)** as per-turn input context expanded `1.5K → 1.8K → 2.0K → 2.2K → 2.4K → 2.7K → 2.9K → 3.1K` during an unguided linear commit crawl:
![Sentry Cloud v2 Agent Activity Showing Guard Tax Token Expansion](./screenshots/03_v2_red_guard_tax_trace.png)

#### 5. Traces → Agent Activity on `blameshift@v3` (`3b0af72113fa`, `10-cron-step-bounds`) — `O(log N)` Proven Fix
The entire run now fits on a single screen: **`7` LLM calls, `0` errors, `5K` tokens, `8.67s`** — exact binary search (`HEAD → 527ea6de → 60e3b6b0 → 167bb8f8 → ebde0e28 → ecd226be`) followed by `submit_blame(ebde0e28)` and `decide` (`0.02ms`):
![Sentry Cloud v3 Agent Activity Showing 6-Step Proven Bisect](./screenshots/04_v3_proven_bisect_trace.png)

#### 6. Explore → Agents → Conversations (`12` Live Stitched Two-Process Conversations)
Every Process A LLM turn and Process B MCP tool response stitches cleanly under `gen_ai.conversation.id`, contrasting `v3` (`8s–10s`, `7` messages, `0` errors) against `v1`/`v2` (`10s–47s`, `12` messages, `2` errors):
![Sentry Cloud Stitched Conversations View](./screenshots/05_conversations_replay.png)

#### 7. Explore → Traces (`span.op:gen_ai.invoke_agent`, Group By `bisect.outcome`)
Live outcome breakdown across all 12 streamed runs separating **`WRONG_DECOY`** (pink), **`NO_SUBMISSION`** (blue), and **`PROVEN_OK`** (dark purple) directly inside Sentry Explore Traces:
![Sentry Cloud Explore Traces Outcome Breakdown](./screenshots/06_span_metric_monitor.png)

---

## Bonus

All three challenge bonus areas surfaced concrete findings during this build:

### 1. Finding Broken Tool Calls — Upstream `sentry-sdk==3.1.0` `MCPIntegration` Bug

While debugging `blameshift@v1`, I noticed that `11` consecutive `INVALID_REF` tool failures in `10-cron-step-bounds` appeared **green (`status="ok"`)** in Sentry. Digging into `sentry_sdk/integrations/mcp.py` (`_instrument_tool_call`, lines 189–266) revealed a genuine upstream gap:

- `sentry_sdk/consts.py` already defines `SPANDATA.MCP_TOOL_RESULT_IS_ERROR = "mcp.tool.result.is_error"`.
- However, `_instrument_tool_call` only marks a span failed when `await call_next(ctx)` raises a Python exception. Under the MCP specification, domain/validation tool failures are returned as a valid JSON-RPC payload with `CallToolResult(isError=True)`—which `mcp.server.mcpserver.MCPServer` also emits automatically when a tool handler fails.
- Because `MCPIntegration` never checks `result.isError` / `result["isError"]`, **every MCP application-level tool error is silently green-washed**.

I packaged a standalone zero-LLM reproduction (`upstream/sentry-python-mcp-iserror/repro_mcp_iserror.py`) against real `MCPServer.streamable_http_app` + `sentry-sdk==3.1.0`:

```json
BEFORE (stock sentry-sdk 3.1.0): {
  "rpc_result_isError": true,
  "span_status": "ok",
  "mcp.tool.result.is_error": null,
  "gen_ai.tool.call.result": "{\"error\": \"INVALID_REF\", \"ref\": \"bad-sha-000\"}"
}
AFTER (with mcp_iserror_fix_middleware): {
  "rpc_result_isError": true,
  "span_status": "error",
  "mcp.tool.result.is_error": true,
  "gen_ai.tool.call.result": "{\"error\": \"INVALID_REF\", \"ref\": \"bad-sha-000\"}"
}
```

Enabling `mcp_iserror_fix_middleware` in `v2` and `v3` immediately converted all `6` structured MCP tool errors (`3` blocked submits in `v2`, `1` blocked submit recovery in `v3`, plus unit/repro checks) into properly red spans with `mcp.tool.result.is_error = true`. Even more starkly in live Sentry Cloud, querying `span.op:mcp.server span.status:error` returns **`v2`'s `tools/call submit_blame` (`PROOF_REQUIRED`) and zero of `v1`'s 11 failing `tools/call show_commit` (`INVALID_REF`) spans**—proving the stock SDK green-washing end-to-end inside Sentry's own UI.

### 2. Using Sentry Conversations Across Process Boundaries

Because BlameShift splits the LLM loop (Process A) from the Git/pytest MCP server (Process B), we propagate `gen_ai.conversation.id` via `X-BlameShift-Conversation-Id` and stamp it onto every server span inside `SentryContextHeaderMiddleware` (`510/510` MCP spans linked, `0` orphans). That single conversation view immediately revealed *why* `lfm3-1.7b` failed `24/24` runs in `v1`/`v2` (stray `</think>` JSON duplication) and how `qwen3.5-4b` looped on `"10-cron-step-bounds"` 11 times in a row.

### 3. Spotting Wasted Tokens (Quantifying the `+31.5%` Guard Tax)

Adding a safety guardrail (`v2`) looked like pure progress on error-prevention metrics, yet Sentry's token instrumentation exposed a hidden **`+31.5%` token tax** (`400,721 → 526,788` tokens; `131,697` tokens per proven fix) caused by unguided linear commit walks. Moving state management into the MCP server (`v3`) eliminated both the wrong blames *and* the guard tax simultaneously—cutting token burn by **`75.8%`** vs `v2` (`5,321` tokens/proven fix, **`24.75×`** more efficient) while hitting **`24/24` (`100%`)** proven accuracy on two tiny local open-weight models.
