"""Sentry 3.1.0 telemetry helpers, scrubbed DualTransport, shadow-cost pricing, and MCP isError fix."""

from __future__ import annotations

import contextvars
import json
import os
import re
import socket
import threading
from pathlib import Path
from typing import Any, Callable, Optional

import sentry_sdk
from sentry_sdk.consts import SPANDATA
from sentry_sdk.envelope import Envelope
from sentry_sdk.integrations.httpx import HttpxIntegration
from sentry_sdk.integrations.mcp import MCPIntegration
from sentry_sdk.integrations.openai import OpenAIIntegration
from sentry_sdk.integrations.starlette import StarletteIntegration
from sentry_sdk.transport import HttpTransport, Transport

# Active conversation ID contextvar for stamping spans across async boundaries
CURRENT_CONVERSATION_ID: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "blameshift_conversation_id", default=None
)
CURRENT_MODEL_KEY: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "blameshift_model_key", default=None
)

# Published cloud-equivalent shadow pricing (USD per 1M tokens) for local open-weight runs
# Used strictly to quantify API-equivalent cost burn alongside $0.00 actual local hardware spend.
SHADOW_PRICE_PER_1M: dict[str, tuple[float, float]] = {
    "qwen3.5-4b": (0.10, 0.30),
    "lfm3-1.7b": (0.05, 0.15),
    "default": (0.10, 0.30),
}

_LOCAL_PATH_PATTERNS = [
    re.compile(r"/Users/[^/\s\"']+(?:/[^\s\"',;)\]}]+)*"),
    re.compile(r"/home/[^/\s\"']+(?:/[^\s\"',;)\]}]+)*"),
    re.compile(r"/private/var/folders/[^\s\"',;)\]}]+"),
    re.compile(r"/var/folders/[^\s\"',;)\]}]+"),
]

_SENSITIVE_IDENTIFIERS: list[str] = []


def _refresh_sensitive_identifiers() -> list[str]:
    if _SENSITIVE_IDENTIFIERS:
        return _SENSITIVE_IDENTIFIERS
    candidates = set()
    for val in (os.environ.get("USER"), os.environ.get("LOGNAME"), socket.gethostname()):
        if val and len(val) >= 3:
            candidates.add(val)
            if "." in val:
                candidates.add(val.split(".")[0])
    _SENSITIVE_IDENTIFIERS.extend(sorted(candidates, key=len, reverse=True))
    return _SENSITIVE_IDENTIFIERS


def scrub_text(text: str) -> str:
    """Remove local host paths, usernames, and hostnames before telemetry leaves the process."""
    out = text
    for pat in _LOCAL_PATH_PATTERNS:
        out = pat.sub("<WORKSPACE>", out)
    for ident in _refresh_sensitive_identifiers():
        out = re.sub(rf"\b{re.escape(ident)}\b", "<HOST>", out, flags=re.IGNORECASE)
    return out


def scrub_obj(obj: Any) -> Any:
    if isinstance(obj, str):
        return scrub_text(obj)
    if isinstance(obj, list):
        return [scrub_obj(v) for v in obj]
    if isinstance(obj, dict):
        return {k: scrub_obj(v) for k, v in obj.items()}
    return obj


def compute_shadow_cost_usd(input_tokens: int, output_tokens: int, model_key: str) -> float:
    in_rate, out_rate = SHADOW_PRICE_PER_1M.get(model_key, SHADOW_PRICE_PER_1M["default"])
    return round((input_tokens * in_rate + output_tokens * out_rate) / 1_000_000.0, 8)


def _envelope_to_records(envelope: Envelope) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    env_headers = scrub_obj(dict(envelope.headers or {}))
    for item in envelope.items:
        item_type = item.headers.get("type", "unknown")
        payload_bytes = item.get_bytes()
        try:
            payload = json.loads(payload_bytes.decode("utf-8"))
        except Exception:
            payload = {"raw": payload_bytes.decode("utf-8", errors="replace")}
        records.append(
            {
                "envelope_headers": env_headers,
                "item_type": item_type,
                "payload": scrub_obj(payload),
            }
        )
    return records


class DualEnvelopeTransport(Transport):
    """Writes scrubbed Sentry 3.1.0 envelopes to local JSONL and optionally forwards to live SENTRY_DSN."""

    def __init__(
        self,
        jsonl_path: Optional[Path],
        live_dsn: Optional[str] = None,
        http_options: Optional[dict[str, Any]] = None,
        process_role: str = "agent",
    ) -> None:
        super().__init__({"dsn": live_dsn or "https://local@local.invalid/1"})
        self.jsonl_path = Path(jsonl_path) if jsonl_path else None
        self.process_role = process_role
        self._lock = threading.Lock()
        self._http_transport: Optional[HttpTransport] = None
        if live_dsn:
            opts = dict(http_options or {})
            opts["dsn"] = live_dsn
            self._http_transport = HttpTransport(opts)

    def capture_envelope(self, envelope: Envelope) -> None:
        if self.jsonl_path is not None:
            records = _envelope_to_records(envelope)
            self.jsonl_path.parent.mkdir(parents=True, exist_ok=True)
            with self._lock:
                with self.jsonl_path.open("a", encoding="utf-8") as fh:
                    for rec in records:
                        rec["process_role"] = self.process_role
                        fh.write(json.dumps(rec, separators=(",", ":")) + "\n")
        if self._http_transport is not None:
            self._http_transport.capture_envelope(envelope)

    def flush(self, timeout: float, callback: Optional[Callable[..., Any]] = None) -> None:
        if self._http_transport is not None:
            self._http_transport.flush(timeout, callback)

    def kill(self) -> None:
        if self._http_transport is not None:
            self._http_transport.kill()


def _make_before_send_span(process_role: str, version: str) -> Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]]:
    def before_send_span(span: dict[str, Any], _hint: dict[str, Any]) -> dict[str, Any]:
        attrs = span.get("attributes")
        if not isinstance(attrs, dict):
            return span

        # Scrub sensitive host/user/path strings in place without breaking attribute value types
        for k, v in list(attrs.items()):
            if isinstance(v, str):
                attrs[k] = scrub_text(v)
            elif isinstance(v, list) and all(isinstance(x, str) for x in v):
                attrs[k] = [scrub_text(x) for x in v]

        # Scrub host-identifying server metadata
        attrs["server.address"] = f"blameshift-{process_role}"
        attrs["blameshift.process"] = process_role
        attrs["blameshift.version"] = version

        # Stamp conversation ID when missing (ensures 100% Conversations stitching across processes)
        conv_id = CURRENT_CONVERSATION_ID.get()
        if conv_id and SPANDATA.GEN_AI_CONVERSATION_ID not in attrs:
            attrs[SPANDATA.GEN_AI_CONVERSATION_ID] = conv_id

        # Attach shadow cost as a plain float (sentry-sdk 3.1.0 serializes raw float -> {"value": ..., "type": "double"})
        op = attrs.get("sentry.op") or span.get("op")
        if op == "gen_ai.chat":
            in_tok = int(attrs.get(SPANDATA.GEN_AI_USAGE_INPUT_TOKENS, 0) or 0)
            out_tok = int(attrs.get(SPANDATA.GEN_AI_USAGE_OUTPUT_TOKENS, 0) or 0)
            model_key = CURRENT_MODEL_KEY.get() or "default"
            # Normalize local filesystem model paths to clean model IDs for Sentry's AI Agents -> Models dashboard
            if model_key != "default":
                attrs[SPANDATA.GEN_AI_REQUEST_MODEL] = model_key
                if SPANDATA.GEN_AI_RESPONSE_MODEL in attrs:
                    attrs[SPANDATA.GEN_AI_RESPONSE_MODEL] = model_key
                span["description"] = f"chat {model_key}"
            attrs["blameshift.shadow_cost_usd"] = float(
                compute_shadow_cost_usd(in_tok, out_tok, model_key)
            )
            attrs["blameshift.actual_cost_usd"] = 0.0
            if SPANDATA.GEN_AI_OPERATION_NAME not in attrs:
                attrs[SPANDATA.GEN_AI_OPERATION_NAME] = "chat"

        if "description" in span and isinstance(span["description"], str):
            span["description"] = scrub_text(span["description"])
        return span

    return before_send_span


def _make_before_send(process_role: str) -> Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]]:
    def before_send(event: dict[str, Any], _hint: dict[str, Any]) -> dict[str, Any]:
        event = scrub_obj(event)
        event["server_name"] = f"blameshift-{process_role}"
        return event

    return before_send


def init_sentry(
    *,
    process_role: str,
    version: str,
    jsonl_path: Optional[Path],
    live_dsn: Optional[str] = None,
    enable_mcp: bool = False,
    enable_starlette: bool = False,
    enable_openai: bool = False,
    enable_httpx: bool = False,
) -> DualEnvelopeTransport:
    """Initialize sentry-sdk 3.1.0 with strict integration scoping and scrubbed DualEnvelopeTransport."""
    integrations: list[Any] = []
    disabled: list[Any] = []
    if enable_openai:
        integrations.append(OpenAIIntegration())
    if enable_httpx:
        integrations.append(HttpxIntegration())
    if enable_mcp:
        integrations.append(MCPIntegration())
    if enable_starlette:
        integrations.append(StarletteIntegration())
    else:
        disabled.append(StarletteIntegration())

    http_opts = sentry_sdk.client.get_options(
        dsn=live_dsn or "https://local@local.invalid/1",
        release=f"blameshift@{version}",
        environment=os.environ.get("SENTRY_ENVIRONMENT", "devto-challenge"),
        keep_alive=False,
    )
    transport = DualEnvelopeTransport(
        jsonl_path=jsonl_path,
        live_dsn=live_dsn,
        http_options=http_opts,
        process_role=process_role,
    )

    sentry_sdk.init(
        dsn=live_dsn or "https://local@local.invalid/1",
        release=f"blameshift@{version}",
        environment=os.environ.get("SENTRY_ENVIRONMENT", "devto-challenge"),
        server_name=f"blameshift-{process_role}",
        traces_sample_rate=1.0,
        data_collection={
            "gen_ai": {"inputs": True, "outputs": True},
            "mcp": {"inputs": True, "outputs": True},
        },
        integrations=integrations,
        disabled_integrations=disabled,
        transport=transport,
        before_send_span=_make_before_send_span(process_role, version),
        before_send=_make_before_send(process_role),
        auto_enabling_integrations=False,
    )
    return transport


def extract_is_error(result: Any) -> bool:
    """Detect MCP CallToolResult(isError=True) across Pydantic objects and serialized dicts."""
    if result is None:
        return False
    if isinstance(result, dict):
        return bool(result.get("isError", False))
    return bool(getattr(result, "isError", False))


def extract_tool_result_text(result: Any) -> str:
    if result is None:
        return ""
    if isinstance(result, dict):
        content = result.get("content", [])
    else:
        content = getattr(result, "content", [])
    parts: list[str] = []
    if isinstance(content, list):
        for item in content:
            if isinstance(item, dict) and "text" in item:
                parts.append(str(item["text"]))
            elif hasattr(item, "text"):
                parts.append(str(item.text))
    return "\n".join(parts) if parts else str(result)


async def mcp_iserror_fix_middleware(ctx: Any, call_next: Any) -> Any:
    """
    Fix for sentry-sdk==3.1.0 MCPIntegration green-washing CallToolResult(isError=True).

    Must be appended AFTER sentry-sdk's _sentry_middleware so it executes inside the
    active `mcp.server` span created by MCPIntegration.
    """
    result = await call_next(ctx)
    if getattr(ctx, "method", None) == "tools/call":
        span = sentry_sdk.get_current_span()
        is_err = extract_is_error(result)
        if span is not None:
            conv_id = CURRENT_CONVERSATION_ID.get()
            if conv_id:
                span.set_attribute(SPANDATA.GEN_AI_CONVERSATION_ID, conv_id)
            span.set_attribute(SPANDATA.MCP_TOOL_RESULT_IS_ERROR, is_err)
            if is_err:
                span.status = "error"
                err_text = scrub_text(extract_tool_result_text(result))[:500]
                span.set_attribute("mcp.tool.error_summary", err_text)
                if SPANDATA.GEN_AI_TOOL_CALL_RESULT not in span.get_attributes():
                    span.set_attribute(SPANDATA.GEN_AI_TOOL_CALL_RESULT, err_text)
    return result
