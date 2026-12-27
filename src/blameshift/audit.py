"""Sentry 3.1.0 envelope JSONL auditor for BlameShift distributed two-process traces."""

from __future__ import annotations

import json
import os
import re
import socket
from pathlib import Path
from typing import Any


def _unwrap_attr(val: Any) -> tuple[Any, str]:
    """Handle both raw attribute values and Sentry 3.1.0 typed wrappers ({value, type})."""
    if isinstance(val, dict) and "value" in val and "type" in val and len(val) == 2:
        return val["value"], str(val["type"])
    if isinstance(val, bool):
        return val, "boolean"
    if isinstance(val, int):
        return val, "integer"
    if isinstance(val, float):
        return val, "double"
    if isinstance(val, str):
        return val, "string"
    return val, type(val).__name__


def _extract_spans_from_record(rec: dict[str, Any]) -> list[dict[str, Any]]:
    item_type = rec.get("item_type")
    payload = rec.get("payload") or {}
    role = rec.get("process_role", "unknown")
    spans: list[dict[str, Any]] = []

    if item_type == "span" and isinstance(payload, dict):
        # Sentry 3.1.0 standalone span batch item: {"items": [...]} or single span dict
        if isinstance(payload.get("items"), list):
            for s in payload["items"]:
                if isinstance(s, dict):
                    s_copy = dict(s)
                    s_copy["_process_role"] = role
                    spans.append(s_copy)
        elif "span_id" in payload:
            s_copy = dict(payload)
            s_copy["_process_role"] = role
            spans.append(s_copy)
    elif item_type == "transaction" and isinstance(payload, dict):
        # Classic transaction envelope format (root + child spans)
        contexts = payload.get("contexts") or {}
        trace_ctx = contexts.get("trace") or {}
        if trace_ctx.get("span_id"):
            root = {
                "trace_id": trace_ctx.get("trace_id"),
                "span_id": trace_ctx.get("span_id"),
                "parent_span_id": trace_ctx.get("parent_span_id"),
                "op": trace_ctx.get("op"),
                "description": payload.get("transaction"),
                "status": trace_ctx.get("status", "ok"),
                "start_timestamp": payload.get("start_timestamp"),
                "timestamp": payload.get("timestamp"),
                "attributes": trace_ctx.get("data") or {},
                "_process_role": role,
            }
            spans.append(root)
        for child in payload.get("spans") or []:
            if isinstance(child, dict):
                c_copy = dict(child)
                c_copy.setdefault("attributes", c_copy.get("data") or {})
                c_copy["_process_role"] = role
                spans.append(c_copy)
    return spans


def load_spans_from_jsonl(jsonl_path: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    records: list[dict[str, Any]] = []
    spans: list[dict[str, Any]] = []
    if not jsonl_path.exists():
        return records, spans
    with jsonl_path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            rec = json.loads(line)
            records.append(rec)
            spans.extend(_extract_spans_from_record(rec))
    return records, spans


def audit_envelope_files(jsonl_paths: list[Path]) -> dict[str, Any]:
    all_records: list[dict[str, Any]] = []
    all_spans: list[dict[str, Any]] = []
    for p in jsonl_paths:
        recs, sp = load_spans_from_jsonl(p)
        all_records.extend(recs)
        all_spans.extend(sp)

    spans_by_trace: dict[str, list[dict[str, Any]]] = {}
    span_ids_by_trace: dict[str, set[str]] = {}
    for s in all_spans:
        tid = s.get("trace_id") or ""
        spans_by_trace.setdefault(tid, []).append(s)
        if s.get("span_id"):
            span_ids_by_trace.setdefault(tid, set()).add(s["span_id"])

    agent_traces = 0
    stray_non_agent_traces = 0
    distributed_two_process_traces = 0
    broken_parent_links = 0
    corrupted_shadow_cost_spans = 0
    chat_spans_total = 0
    mcp_spans_total = 0
    mcp_spans_missing_conversation_id = 0
    manual_genai_missing_operation_name = 0
    session_finish_mcp_spans = 0
    agent_starlette_sdk_bleed = 0
    mcp_green_washed_errors_v1 = 0
    mcp_properly_red_errors_v2_v3 = 0

    for tid, t_spans in spans_by_trace.items():
        if not tid:
            stray_non_agent_traces += 1
            continue
        ops = set()
        roles = set()
        for s in t_spans:
            attrs = s.get("attributes") or {}
            op_val, _ = _unwrap_attr(attrs.get("sentry.op", s.get("op")))
            ops.add(op_val)
            roles.add(s.get("_process_role"))
        if "gen_ai.invoke_agent" in ops:
            agent_traces += 1
            if "agent" in roles and "mcp" in roles:
                distributed_two_process_traces += 1
        else:
            stray_non_agent_traces += 1

        known_ids = span_ids_by_trace.get(tid, set())
        for s in t_spans:
            pid = s.get("parent_span_id")
            if pid and pid not in known_ids:
                broken_parent_links += 1

    # Inspect per-span invariants
    for s in all_spans:
        attrs = s.get("attributes") or {}
        op_val, _ = _unwrap_attr(attrs.get("sentry.op", s.get("op")))
        role = s.get("_process_role")
        ver, _ = _unwrap_attr(attrs.get("blameshift.version"))
        desc = str(s.get("description") or s.get("name") or "")
        status = str(s.get("status") or "ok")

        if role == "agent" and op_val and str(op_val).startswith("http.server"):
            agent_starlette_sdk_bleed += 1

        if op_val == "gen_ai.chat":
            chat_spans_total += 1
            if "blameshift.shadow_cost_usd" not in attrs:
                corrupted_shadow_cost_spans += 1
            else:
                val, ty = _unwrap_attr(attrs["blameshift.shadow_cost_usd"])
                if ty not in ("double", "float", "integer") or not isinstance(val, (int, float)):
                    corrupted_shadow_cost_spans += 1

        if op_val in ("gen_ai.invoke_agent", "gen_ai.chat", "gen_ai.decide", "gen_ai.execute_tool"):
            op_name, _ = _unwrap_attr(attrs.get("gen_ai.operation.name"))
            if not op_name:
                manual_genai_missing_operation_name += 1

        if op_val == "mcp.server":
            mcp_spans_total += 1
            conv_id, _ = _unwrap_attr(attrs.get("gen_ai.conversation.id"))
            if not conv_id:
                mcp_spans_missing_conversation_id += 1
            tool_name, _ = _unwrap_attr(attrs.get("gen_ai.tool.name"))
            if tool_name == "session_finish" or "session_finish" in desc:
                session_finish_mcp_spans += 1

            is_err_attr, _ = _unwrap_attr(attrs.get("mcp.tool.result.is_error"))
            result_text, _ = _unwrap_attr(attrs.get("gen_ai.tool.call.result"))
            looks_like_error = (
                isinstance(result_text, str)
                and ('"error":' in result_text or "PROOF_REQUIRED" in result_text or "INVALID_REF" in result_text)
            )
            if ver == "v1":
                if status == "ok" and is_err_attr is None and looks_like_error:
                    mcp_green_washed_errors_v1 += 1
            elif ver in ("v2", "v3"):
                if status == "error" and is_err_attr is True:
                    mcp_properly_red_errors_v2_v3 += 1

    # Host / username / path OpSec check across raw serialized files
    leak_patterns = [
        re.compile(r"/Users/[^/\s\"']+"),
        re.compile(r"/home/[^/\s\"']+"),
        re.compile(r"/private/var/folders/"),
    ]
    user = os.environ.get("USER") or ""
    host = socket.gethostname().split(".")[0]
    for ident in (user, host):
        if ident and len(ident) >= 3:
            leak_patterns.append(re.compile(rf"\b{re.escape(ident)}\b", re.IGNORECASE))

    host_path_leaks = 0
    for p in jsonl_paths:
        if not p.exists():
            continue
        raw_text = p.read_text(encoding="utf-8", errors="replace")
        for pat in leak_patterns:
            if pat.search(raw_text):
                host_path_leaks += 1

    return {
        "total_spans": len(all_spans),
        "total_envelope_items": len(all_records),
        "agent_traces": agent_traces,
        "stray_non_agent_traces": stray_non_agent_traces,
        "distributed_two_process_traces": distributed_two_process_traces,
        "broken_parent_links": broken_parent_links,
        "chat_spans_total": chat_spans_total,
        "corrupted_shadow_cost_spans": corrupted_shadow_cost_spans,
        "mcp_spans_total": mcp_spans_total,
        "mcp_spans_missing_conversation_id": mcp_spans_missing_conversation_id,
        "manual_genai_missing_operation_name": manual_genai_missing_operation_name,
        "session_finish_mcp_spans": session_finish_mcp_spans,
        "agent_starlette_sdk_bleed": agent_starlette_sdk_bleed,
        "host_path_leaks": host_path_leaks,
        "mcp_green_washed_errors_in_v1": mcp_green_washed_errors_v1,
        "mcp_properly_red_errors_in_v2_v3": mcp_properly_red_errors_v2_v3,
    }
