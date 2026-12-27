"""Comprehensive test suite for BlameShift: repos, Sentry 3.1.0 telemetry, MCP isError fix, live DSN HTTP POST, and two-process distributed traces."""

from __future__ import annotations

import asyncio
import gzip
import http.server
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
import sentry_sdk

from blameshift.agent import parse_tool_call_json
from blameshift.audit import audit_envelope_files, load_spans_from_jsonl
from blameshift.mcp_server import BisectSession
from blameshift.repos import REPO_SPECS, materialize_repo
from blameshift.runner import find_free_port, run_single_cell
from blameshift.telemetry import compute_shadow_cost_usd, init_sentry, scrub_text


def test_all_12_repos_are_strictly_monotonic(tmp_path: Path) -> None:
    """Every repo must PASS at c00 and bug_idx-1, and FAIL at bug_idx and HEAD (c17)."""
    for spec in REPO_SPECS:
        repo_dir = tmp_path / spec.name
        meta = materialize_repo(spec, repo_dir)
        sess = BisectSession(repo_dir=repo_dir, version="v3")
        assert len(sess.commits) == 18

        base_status, _ = sess.run_pytest_at(meta["base_sha"])
        parent_status, _ = sess.run_pytest_at(meta["parent_sha"])
        bug_status, _ = sess.run_pytest_at(meta["bug_sha"])
        head_status, _ = sess.run_pytest_at(meta["head_sha"])

        assert base_status == "PASS", f"{spec.name} base failed"
        assert parent_status == "PASS", f"{spec.name} parent failed"
        assert bug_status == "FAIL", f"{spec.name} bug commit passed!"
        assert head_status == "FAIL", f"{spec.name} HEAD passed!"


def test_parse_tool_call_json_sanitizes_think_and_fences() -> None:
    raw = '<think>let me check HEAD</think>\n```json\n{"tool": "run_tests", "args": {"ref": "HEAD"}}\n```'
    parsed, err = parse_tool_call_json(raw)
    assert err is None
    assert parsed == {"tool": "run_tests", "args": {"ref": "HEAD"}}

    bad, err2 = parse_tool_call_json('{"tool": "run_tests", "args": {"ref": "HE')
    assert bad is None
    assert err2 is not None


def test_scrub_text_removes_user_host_and_paths() -> None:
    user = os.environ.get("USER", "localuser")
    s = f"Error in /Users/{user}/secret/repo.py for {user}"
    cleaned = scrub_text(s)
    assert "/Users/" not in cleaned
    if len(user) >= 3:
        assert user not in cleaned


def test_shadow_cost_is_plain_float_and_serializes_as_double(tmp_path: Path) -> None:
    jsonl = tmp_path / "cost.jsonl"
    init_sentry(
        process_role="agent",
        version="v3",
        jsonl_path=jsonl,
        enable_openai=False,
        enable_httpx=False,
    )
    with sentry_sdk.start_span(
        name="chat qwen3.5-4b",
        attributes={
            "sentry.op": "gen_ai.chat",
            "gen_ai.operation.name": "chat",
            "gen_ai.usage.input_tokens": 1000,
            "gen_ai.usage.output_tokens": 200,
        },
    ):
        pass
    sentry_sdk.flush(timeout=2.0)
    sentry_sdk.get_client().close()

    _, spans = load_spans_from_jsonl(jsonl)
    chat_spans = [s for s in spans if (s.get("attributes") or {}).get("sentry.op") in ("gen_ai.chat", {"value": "gen_ai.chat", "type": "string"})]
    assert len(chat_spans) == 1
    cost_attr = chat_spans[0]["attributes"]["blameshift.shadow_cost_usd"]
    if isinstance(cost_attr, dict):
        assert cost_attr["type"] == "double"
        assert isinstance(cost_attr["value"], float)
        assert cost_attr["value"] > 0
    else:
        assert isinstance(cost_attr, float)
        assert cost_attr > 0
    assert compute_shadow_cost_usd(1000, 200, "qwen3.5-4b") == pytest.approx(0.00016)


def test_live_sentry_dsn_http_post_envelope(tmp_path: Path) -> None:
    """Verify DualEnvelopeTransport forwards real Sentry envelopes to /api/<proj>/envelope/."""
    received: list[tuple[str, bytes]] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            if self.headers.get("Content-Encoding") == "gzip":
                body = gzip.decompress(body)
            received.append((self.path, body))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"id":"ok"}')

        def log_message(self, *_args: Any) -> None:
            pass

    port = find_free_port()
    srv = http.server.HTTPServer(("127.0.0.1", port), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        jsonl = tmp_path / "live_dsn.jsonl"
        dsn = f"http://pub123@127.0.0.1:{port}/42"
        init_sentry(
            process_role="agent",
            version="v3",
            jsonl_path=jsonl,
            live_dsn=dsn,
        )
        with sentry_sdk.start_span(
            name="live_dsn_probe",
            attributes={"sentry.op": "gen_ai.invoke_agent", "gen_ai.operation.name": "invoke_agent"},
        ):
            pass
        sentry_sdk.flush(timeout=3.0)
        sentry_sdk.get_client().close()
    finally:
        srv.shutdown()
        t.join(timeout=3.0)

    assert received, "Expected live HTTP POST to /api/42/envelope/"
    assert any(path.startswith("/api/42/envelope") for path, _ in received)
    assert any(b"live_dsn_probe" in body for _, body in received)


def test_upstream_mcp_iserror_repro_passes() -> None:
    repro = Path(__file__).resolve().parents[1] / "upstream" / "sentry-python-mcp-iserror" / "repro_mcp_iserror.py"
    proc = subprocess.run([sys.executable, str(repro)], capture_output=True, text=True, check=True)
    assert "PASS: Reproduced stock green-washing and verified middleware fix." in proc.stdout


def test_two_process_distributed_trace_and_mcp_iserror_v1_vs_v2(tmp_path: Path) -> None:
    """Spin up a mock OpenAI server + real Process B MCP server + real Process A agent
    for v1 (green-washed error) and v2 (red error + conversation_id + 0 broken parent links)."""
    spec = REPO_SPECS[0]
    script_v1 = [
        {"tool": "run_tests", "args": {"ref": "not-a-real-sha"}},
        {"tool": "list_commits", "args": {"limit": 20}},
        {"tool": "submit_blame", "args": {"sha": "HEAD", "explanation": "guess head"}},
    ]
    script_v2 = [
        {"tool": "submit_blame", "args": {"sha": "HEAD", "explanation": "unproven guess"}},
        {"tool": "run_tests", "args": {"ref": "HEAD"}},
        {"tool": "run_tests", "args": {"ref": "0"}},
        {"tool": "run_tests", "args": {"ref": str(spec.bug_idx)}},
        {"tool": "run_tests", "args": {"ref": str(spec.bug_idx - 1)}},
        {"tool": "submit_blame", "args": {"sha": str(spec.bug_idx), "explanation": "proven bracket"}},
    ]

    state = {"idx": 0, "script": script_v1}

    class MockOAIHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            i = state["idx"]
            state["idx"] += 1
            step_obj = state["script"][min(i, len(state["script"]) - 1)]
            payload = {
                "id": f"chatcmpl-{i}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": "mock-model",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": json.dumps(step_obj)},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 120 + i * 30, "completion_tokens": 25, "total_tokens": 145 + i * 30},
            }
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *_args: Any) -> None:
            pass

    oai_port = find_free_port()
    oai_srv = http.server.HTTPServer(("127.0.0.1", oai_port), MockOAIHandler)
    oai_t = threading.Thread(target=oai_srv.serve_forever, daemon=True)
    oai_t.start()

    try:
        r1 = run_single_cell(
            spec=spec,
            version="v1",
            model_key="qwen3.5-4b",
            model_id="mock-model",
            llm_base_url=f"http://127.0.0.1:{oai_port}/v1",
            llm_api_key="test",
            out_dir=tmp_path,
            max_steps=6,
        )
        assert r1["outcome"] == "WRONG_OTHER"
        assert r1["invalid_refs"] == 1

        state["idx"] = 0
        state["script"] = script_v2
        r2 = run_single_cell(
            spec=spec,
            version="v2",
            model_key="qwen3.5-4b",
            model_id="mock-model",
            llm_base_url=f"http://127.0.0.1:{oai_port}/v1",
            llm_api_key="test",
            out_dir=tmp_path,
            max_steps=8,
        )
        assert r2["outcome"] == "PROVEN_OK"
        assert r2["blocked_submits"] == 1
    finally:
        oai_srv.shutdown()
        oai_t.join(timeout=3.0)

    audit = audit_envelope_files(sorted((tmp_path / "traces").glob("*_envelopes.jsonl")))
    assert audit["agent_traces"] == 2
    assert audit["distributed_two_process_traces"] == 2
    assert audit["stray_non_agent_traces"] == 0
    assert audit["broken_parent_links"] == 0
    assert audit["corrupted_shadow_cost_spans"] == 0
    assert audit["mcp_spans_missing_conversation_id"] == 0
    assert audit["manual_genai_missing_operation_name"] == 0
    assert audit["session_finish_mcp_spans"] == 0
    assert audit["agent_starlette_sdk_bleed"] == 0
    assert audit["host_path_leaks"] == 0
    assert audit["mcp_green_washed_errors_in_v1"] == 1
    assert audit["mcp_properly_red_errors_in_v2_v3"] == 1
