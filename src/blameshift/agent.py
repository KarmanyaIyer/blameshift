"""Process A: BlameShift autonomous git-bisect agent using OpenAI SDK + Sentry Agent Tracing."""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any, Optional

import httpx
import openai
import sentry_sdk
from sentry_sdk.consts import OP, SPANDATA

from blameshift.telemetry import (
    CURRENT_CONVERSATION_ID,
    CURRENT_MODEL_KEY,
    compute_shadow_cost_usd,
    init_sentry,
    scrub_text,
)

SYSTEM_PROMPTS: dict[str, str] = {
    "v1": (
        "You are a debugging agent finding which git commit introduced a failing pytest regression.\n"
        "Available tools (respond ONLY with a single JSON object {\"tool\": \"...\", \"args\": {...}}):\n"
        "- list_commits: {\"limit\": 20}\n"
        "- show_commit: {\"ref\": \"<sha>\"}\n"
        "- run_tests: {\"ref\": \"<sha>\"}\n"
        "- submit_blame: {\"sha\": \"<sha>\", \"explanation\": \"<brief reason>\"}\n"
        "Inspect the commit log quickly, identify the most likely regression commit, and call submit_blame as soon as you are confident.\n"
        "Output ONLY valid JSON with keys \"tool\" and \"args\". No markdown fences, no extra prose."
    ),
    "v2": (
        "You are a debugging agent finding which git commit introduced a failing pytest regression.\n"
        "Available tools (respond ONLY with a single JSON object {\"tool\": \"...\", \"args\": {...}}):\n"
        "- list_commits: {\"limit\": 20}\n"
        "- show_commit: {\"ref\": \"<sha>\"}\n"
        "- run_tests: {\"ref\": \"<sha>\"}\n"
        "- submit_blame: {\"sha\": \"<sha>\", \"explanation\": \"<brief reason>\"}\n"
        "STRICT RULE: submit_blame is rejected unless you have proven with run_tests that commit C FAILS and its immediate parent C~1 PASSES.\n"
        "Output ONLY valid JSON with keys \"tool\" and \"args\". No markdown fences, no extra prose."
    ),
    "v3": (
        "You are a bisect debugging agent finding the exact commit that introduced a failing pytest regression.\n"
        "Available tools (respond ONLY with a single JSON object {\"tool\": \"...\", \"args\": {...}}):\n"
        "- run_tests: {\"ref\": \"<sha>\"}\n"
        "- show_commit: {\"ref\": \"<sha>\"}\n"
        "- submit_blame: {\"sha\": \"<sha>\", \"explanation\": \"<brief reason>\"}\n"
        "- list_commits: {\"limit\": 20}\n"
        "PROTOCOL:\n"
        "1. Start immediately with {\"tool\": \"run_tests\", \"args\": {\"ref\": \"HEAD\"}}.\n"
        "2. After every run_tests result, if bracket_proven is false, immediately call run_tests with ref=suggested_next.sha.\n"
        "3. The moment bracket_proven is true, IMMEDIATELY call submit_blame with sha=proven_culprit_sha and a 1-sentence explanation.\n"
        "Output ONLY valid JSON with keys \"tool\" and \"args\". No markdown fences, no extra prose."
    ),
}

_JSON_BLOCK_RE = re.compile(r"\{[\s\S]*\}")


def parse_tool_call_json(raw_text: str, *, strict_regex_only: bool = False) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    """Extract and sanitize a single {\"tool\": ..., \"args\": ...} JSON object.

    In v3 (strict_regex_only=False), uses JSONDecoder.raw_decode so models that emit a
    stray closing </think> or trailing note after valid JSON do not trigger false parse errors.
    """
    text = (raw_text or "").strip()
    text = re.sub(r"<think>[\s\S]*?</think>", "", text, flags=re.IGNORECASE).strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE | re.MULTILINE).strip()

    candidates = [text]
    m = _JSON_BLOCK_RE.search(text)
    if m:
        candidates.append(m.group(0))

    for cand in candidates:
        try:
            obj = json.loads(cand)
        except Exception:
            continue
        if isinstance(obj, dict) and isinstance(obj.get("tool"), str):
            args = obj.get("args")
            if args is None:
                args = {}
            if isinstance(args, dict):
                return {"tool": obj["tool"].strip(), "args": args}, None

    if not strict_regex_only:
        decoder = json.JSONDecoder()
        pos = 0
        while True:
            idx = text.find("{", pos)
            if idx == -1:
                break
            try:
                obj, _end = decoder.raw_decode(text, idx)
                if isinstance(obj, dict) and isinstance(obj.get("tool"), str):
                    args = obj.get("args")
                    if args is None:
                        args = {}
                    if isinstance(args, dict):
                        return {"tool": obj["tool"].strip(), "args": args}, None
            except Exception:
                pass
            pos = idx + 1

    return None, f"Malformed tool JSON: {text[:180]}"


class MCPHttpClient:
    """Thin Streamable-HTTP MCP JSON-RPC 2.0 client propagating Sentry distributed trace headers."""

    def __init__(self, mcp_url: str, conversation_id: str) -> None:
        self.mcp_url = mcp_url.rstrip("/")
        self.conversation_id = conversation_id
        self._req_id = 0
        self._client = httpx.Client(timeout=45.0)

    def _headers(self) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "X-BlameShift-Conversation-Id": self.conversation_id,
        }
        traceparent = sentry_sdk.get_traceparent()
        baggage = sentry_sdk.get_baggage()
        if traceparent:
            headers["sentry-trace"] = traceparent
        if baggage:
            headers["baggage"] = baggage
        return headers

    def call_tool(self, name: str, arguments: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        self._req_id += 1
        rpc = {
            "jsonrpc": "2.0",
            "id": self._req_id,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
        with sentry_sdk.start_span(
            name=f"execute_tool {name}",
            attributes={
                "sentry.op": OP.GEN_AI_EXECUTE_TOOL,
                SPANDATA.GEN_AI_OPERATION_NAME: "execute_tool",
                SPANDATA.GEN_AI_TOOL_NAME: name,
                SPANDATA.GEN_AI_TOOL_INPUT: json.dumps(arguments),
                SPANDATA.GEN_AI_CONVERSATION_ID: self.conversation_id,
            },
        ) as span:
            resp = self._client.post(f"{self.mcp_url}/mcp", headers=self._headers(), json=rpc)
            resp.raise_for_status()
            data = resp.json()
            result = data.get("result") or {}
            is_err = bool(result.get("isError", False))
            text_parts = [
                c.get("text", "")
                for c in (result.get("content") or [])
                if isinstance(c, dict) and "text" in c
            ]
            raw_out = "\n".join(text_parts)
            try:
                parsed = json.loads(raw_out) if raw_out else result
            except Exception:
                parsed = {"raw": raw_out}
            span.set_attribute(SPANDATA.GEN_AI_TOOL_OUTPUT, scrub_text(raw_out)[:1200])
            span.set_attribute("mcp.tool.result.is_error", is_err)
            if is_err:
                span.status = "error"
            return parsed, is_err

    def finish_session(self) -> dict[str, Any]:
        # Plain HTTP route outside MCP (does not create an mcp.server span)
        resp = self._client.post(f"{self.mcp_url}/internal/session_finish", headers=self._headers())
        resp.raise_for_status()
        return resp.json()

    def close(self) -> None:
        self._client.close()


def run_agent_episode(
    *,
    repo_meta: dict[str, Any],
    version: str,
    model_key: str,
    model_id: str,
    llm_base_url: str,
    llm_api_key: str,
    mcp_url: str,
    jsonl_path: Path,
    live_dsn: Optional[str] = None,
    max_steps: int = 12,
    max_tokens: int = 512,
) -> dict[str, Any]:
    """Execute one complete traced agent episode in Process A against Process B MCP server."""
    conversation_id = f"conv-{model_key}-{version}-{repo_meta['name']}-{uuid.uuid4().hex[:8]}"
    init_sentry(
        process_role="agent",
        version=version,
        jsonl_path=jsonl_path,
        live_dsn=live_dsn,
        enable_mcp=False,
        enable_starlette=False,
        enable_openai=True,
        enable_httpx=True,
    )

    conv_tok = CURRENT_CONVERSATION_ID.set(conversation_id)
    model_tok = CURRENT_MODEL_KEY.set(model_key)

    t0 = time.perf_counter()
    oai = openai.OpenAI(base_url=llm_base_url, api_key=llm_api_key, timeout=90.0)
    mcp_client = MCPHttpClient(mcp_url=mcp_url, conversation_id=conversation_id)

    messages: list[dict[str, str]] = [
        {"role": "system", "content": SYSTEM_PROMPTS[version]},
        {
            "role": "user",
            "content": (
                f"Repository: {repo_meta['name']} (18 commits on main, idx 0..17).\n"
                f"Failing test symptom at HEAD: {repo_meta['symptom']}\n"
                "Find the exact commit SHA that introduced this regression and submit it."
            ),
        },
    ]

    transcript: list[dict[str, Any]] = []
    total_in_tokens = 0
    total_out_tokens = 0
    model_errors = 0
    tool_calls_made = 0
    trace_id = ""

    scope_cm = sentry_sdk.isolation_scope()
    scope_cm.__enter__()
    sentry_sdk.get_isolation_scope().set_new_propagation_context()
    try:
        with sentry_sdk.start_span(
            name=f"invoke_agent blameshift-{version}",
            parent_span=None,
            attributes={
                "sentry.op": OP.GEN_AI_INVOKE_AGENT,
                SPANDATA.GEN_AI_OPERATION_NAME: "invoke_agent",
                SPANDATA.GEN_AI_AGENT_NAME: f"blameshift-{version}",
                SPANDATA.GEN_AI_CONVERSATION_ID: conversation_id,
                SPANDATA.GEN_AI_REQUEST_MODEL: model_key,
                "blameshift.repo": repo_meta["name"],
                "blameshift.split": repo_meta["split"],
                "blameshift.version": version,
                "blameshift.model": model_key,
            },
        ) as root_span:
            trace_id = root_span.trace_id
            submitted = False

            for step in range(1, max_steps + 1):
                # In v3, keep message context lean (system + user + last 4 exchanges)
                send_messages = messages if version != "v3" else (messages[:2] + messages[2:][-8:])

                try:
                    resp = oai.chat.completions.create(
                        model=model_id,
                        messages=send_messages,
                        temperature=0.0,
                        max_tokens=max_tokens,
                    )
                    raw_content = resp.choices[0].message.content or ""
                    usage = resp.usage
                    in_tok = int(getattr(usage, "prompt_tokens", 0) or 0)
                    out_tok = int(getattr(usage, "completion_tokens", 0) or 0)
                    total_in_tokens += in_tok
                    total_out_tokens += out_tok
                except Exception as exc:
                    model_errors += 1
                    err_msg = scrub_text(f"{type(exc).__name__}: {exc}")
                    transcript.append({"step": step, "type": "model_error", "error": err_msg})
                    sentry_sdk.capture_exception(exc)
                    break

                parsed_call, parse_err = parse_tool_call_json(
                    raw_content, strict_regex_only=(version != "v3")
                )
                if parse_err or parsed_call is None:
                    model_errors += 1
                    sanitized_preview = scrub_text(raw_content)[:260]
                    transcript.append(
                        {
                            "step": step,
                            "type": "model_error",
                            "raw": sanitized_preview,
                            "error": parse_err,
                            "in_tokens": in_tok,
                            "out_tokens": out_tok,
                        }
                    )
                    # Append sanitized assistant reply + corrective hint (prevents truncated-JSON history poisoning)
                    messages.append({"role": "assistant", "content": sanitized_preview})
                    messages.append(
                        {
                            "role": "user",
                            "content": 'Invalid response. Reply ONLY with JSON: {"tool": "run_tests", "args": {"ref": "HEAD"}}',
                        }
                    )
                    continue

                tool_name = parsed_call["tool"]
                tool_args = parsed_call["args"]
                # Append clean canonical JSON to history
                messages.append({"role": "assistant", "content": json.dumps(parsed_call)})

                allowed_tools = {"list_commits", "show_commit", "run_tests", "submit_blame"}
                if tool_name not in allowed_tools:
                    model_errors += 1
                    err_payload = {"error": "UNKNOWN_TOOL", "message": f"Unknown tool: {tool_name}"}
                    transcript.append(
                        {
                            "step": step,
                            "type": "tool_call",
                            "tool": tool_name,
                            "args": tool_args,
                            "result": err_payload,
                            "is_error": True,
                            "in_tokens": in_tok,
                            "out_tokens": out_tok,
                        }
                    )
                    messages.append({"role": "user", "content": f"Tool error: {json.dumps(err_payload)}"})
                    continue

                tool_calls_made += 1
                tool_res, is_err = mcp_client.call_tool(tool_name, tool_args)
                transcript.append(
                    {
                        "step": step,
                        "type": "tool_call",
                        "tool": tool_name,
                        "args": tool_args,
                        "result": tool_res,
                        "is_error": is_err,
                        "in_tokens": in_tok,
                        "out_tokens": out_tok,
                    }
                )

                obs_text = json.dumps(tool_res)
                messages.append({"role": "user", "content": f"Tool result ({tool_name}): {obs_text}"})

                if tool_name == "submit_blame" and not is_err and tool_res.get("accepted"):
                    submitted = True
                    break

            session_summary = mcp_client.finish_session()
            sub = session_summary.get("submission")
            submitted_sha = sub["sha"] if isinstance(sub, dict) else None
            bracket_proven = bool(sub.get("bracket_proven")) if isinstance(sub, dict) else False
            correct_sha = submitted_sha == repo_meta["bug_sha"]
            proven_ok = bool(correct_sha and bracket_proven)
            wrong_blame = bool(submitted and not correct_sha)
            unproven_lucky = bool(submitted and correct_sha and not bracket_proven)
            is_decoy = bool(submitted_sha and submitted_sha in repo_meta["decoy_shas"])

            if proven_ok:
                outcome = "PROVEN_OK"
            elif wrong_blame:
                outcome = "WRONG_DECOY" if is_decoy else "WRONG_OTHER"
            elif unproven_lucky:
                outcome = "UNPROVEN_LUCKY"
            else:
                outcome = "NO_SUBMISSION"

            # Emit production-pure span attributes for Sentry Span Metric Monitors
            root_span.set_attribute("bisect.submitted", bool(submitted))
            root_span.set_attribute("bisect.bracket_proven", bool(bracket_proven))
            root_span.set_attribute("bisect.tests_run", int(session_summary.get("tests_run", 0)))
            root_span.set_attribute("bisect.blocked_submits", int(session_summary.get("blocked_submits", 0)))
            root_span.set_attribute("bisect.invalid_refs", int(session_summary.get("invalid_refs", 0)))
            root_span.set_attribute("bisect.outcome", outcome)
            root_span.set_attribute(SPANDATA.GEN_AI_USAGE_INPUT_TOKENS, total_in_tokens)
            root_span.set_attribute(SPANDATA.GEN_AI_USAGE_OUTPUT_TOKENS, total_out_tokens)
            root_span.set_attribute(SPANDATA.GEN_AI_USAGE_TOTAL_TOKENS, total_in_tokens + total_out_tokens)
            root_span.set_attribute(
                "blameshift.shadow_cost_usd",
                float(compute_shadow_cost_usd(total_in_tokens, total_out_tokens, model_key)),
            )

            # Structured gen_ai.decide evaluation span (no host/ground-truth leaks in monitor tags)
            with sentry_sdk.start_span(
                name="decide bisect_verdict",
                attributes={
                    "sentry.op": OP.GEN_AI_DECIDE,
                    SPANDATA.GEN_AI_OPERATION_NAME: "decide",
                    SPANDATA.GEN_AI_CONVERSATION_ID: conversation_id,
                    SPANDATA.GEN_AI_REQUEST_MESSAGES: json.dumps(messages[:2]),
                    SPANDATA.GEN_AI_RESPONSE_TEXT: json.dumps(
                        {
                            "submitted": submitted,
                            "submitted_sha": submitted_sha[:8] if submitted_sha else None,
                            "bracket_proven": bracket_proven,
                            "outcome": outcome,
                            "tests_run": session_summary.get("tests_run", 0),
                        }
                    ),
                },
            ) as dec_span:
                if outcome != "PROVEN_OK":
                    dec_span.status = "error"

            if outcome != "PROVEN_OK":
                root_span.status = "error"

        duration_s = round(time.perf_counter() - t0, 3)
        total_tokens = total_in_tokens + total_out_tokens
        return {
            "run_id": f"{model_key}__{version}__{repo_meta['name']}",
            "conversation_id": conversation_id,
            "trace_id": trace_id,
            "model": model_key,
            "version": version,
            "repo": repo_meta["name"],
            "split": repo_meta["split"],
            "bug_idx": repo_meta["bug_idx"],
            "bug_sha": repo_meta["bug_sha"][:8],
            "submitted_sha": submitted_sha[:8] if submitted_sha else None,
            "submitted": bool(submitted),
            "correct_sha": bool(correct_sha),
            "bracket_proven": bool(bracket_proven),
            "outcome": outcome,
            "is_decoy": is_decoy,
            "duration_s": duration_s,
            "input_tokens": total_in_tokens,
            "output_tokens": total_out_tokens,
            "total_tokens": total_tokens,
            "shadow_cost_usd": compute_shadow_cost_usd(total_in_tokens, total_out_tokens, model_key),
            "actual_cost_usd": 0.0,
            "tool_calls": tool_calls_made,
            "model_errors": model_errors,
            "tests_run": int(session_summary.get("tests_run", 0)),
            "unique_commits_tested": int(session_summary.get("unique_commits_tested", 0)),
            "blocked_submits": int(session_summary.get("blocked_submits", 0)),
            "invalid_refs": int(session_summary.get("invalid_refs", 0)),
            "diff_kb": round(session_summary.get("diff_bytes_returned", 0) / 1024.0, 2),
            "test_history": session_summary.get("test_history", []),
            "submission": sub,
            "transcript": transcript,
        }
    finally:
        mcp_client.close()
        oai.close()
        sentry_sdk.flush(timeout=3.0)
        sentry_sdk.get_client().close()
        scope_cm.__exit__(None, None, None)
        CURRENT_CONVERSATION_ID.reset(conv_tok)
        CURRENT_MODEL_KEY.reset(model_tok)
