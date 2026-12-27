#!/usr/bin/env python3
"""Minimal standalone repro demonstrating sentry-sdk==3.1.0 + mcp==2.4.1
green-washing CallToolResult(isError=True) over real Streamable HTTP as
status="ok" with mcp.tool.result.is_error unset.

Run:
    python upstream/sentry-python-mcp-iserror/repro_mcp_iserror.py
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import sentry_sdk
from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult, TextContent
from sentry_sdk.consts import SPANDATA
from sentry_sdk.integrations.mcp import MCPIntegration
from sentry_sdk.integrations.starlette import StarletteIntegration
from sentry_sdk.transport import Transport


class CaptureTransport(Transport):
    def __init__(self) -> None:
        super().__init__({"dsn": "https://local@local.invalid/1"})
        self.spans: list[dict[str, Any]] = []

    def capture_envelope(self, envelope: Any) -> None:
        for item in envelope.items:
            if item.headers.get("type") == "span":
                payload = json.loads(item.get_bytes().decode("utf-8"))
                self.spans.extend(payload.get("items", [payload]))


def _extract_attr(attrs: dict[str, Any], key: str) -> Any:
    if key not in attrs:
        return None
    val = attrs[key]
    return val["value"] if isinstance(val, dict) and "value" in val else val


async def run_case(*, apply_fix: bool) -> dict[str, Any]:
    transport = CaptureTransport()
    sentry_sdk.init(
        dsn="https://local@local.invalid/1",
        traces_sample_rate=1.0,
        data_collection={"mcp": {"inputs": True, "outputs": True}},
        integrations=[MCPIntegration(), StarletteIntegration()],
        transport=transport,
        auto_enabling_integrations=False,
    )

    server = MCPServer("repro-mcp-iserror")

    @server.tool()
    def failing_tool(ref: str) -> CallToolResult:
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps({"error": "INVALID_REF", "ref": ref}))],
            isError=True,
        )

    if apply_fix:
        async def fix_middleware(ctx: Any, call_next: Any) -> Any:
            result = await call_next(ctx)
            if getattr(ctx, "method", None) == "tools/call":
                is_err = (
                    result.get("isError", False)
                    if isinstance(result, dict)
                    else bool(getattr(result, "isError", False))
                )
                span = sentry_sdk.get_current_span()
                if span is not None:
                    span.set_attribute(SPANDATA.MCP_TOOL_RESULT_IS_ERROR, is_err)
                    if is_err:
                        span.status = "error"
            return result

        server._lowlevel_server.middleware.append(fix_middleware)

    app = server.streamable_http_app(
        streamable_http_path="/mcp",
        json_response=True,
        stateless_http=True,
    )

    rpc_body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "failing_tool", "arguments": {"ref": "bad-sha-000"}},
    }

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:8000",
        ) as client:
            resp = await client.post(
                "/mcp",
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                },
                json=rpc_body,
            )
            resp.raise_for_status()
            rpc_resp = resp.json()

    sentry_sdk.flush(timeout=2.0)
    sentry_sdk.get_client().close()

    mcp_spans = [
        s for s in transport.spans
        if _extract_attr(s.get("attributes", {}), "sentry.op") == "mcp.server"
    ]
    assert mcp_spans, f"Expected an mcp.server span, got {len(transport.spans)} spans"
    sp = mcp_spans[0]
    attrs = sp.get("attributes", {})
    return {
        "apply_fix": apply_fix,
        "rpc_result_isError": rpc_resp.get("result", {}).get("isError"),
        "span_status": sp.get("status"),
        "mcp.tool.result.is_error": _extract_attr(attrs, "mcp.tool.result.is_error"),
        "gen_ai.tool.name": _extract_attr(attrs, "gen_ai.tool.name"),
        "gen_ai.tool.call.result": _extract_attr(attrs, "gen_ai.tool.call.result"),
    }


async def main() -> int:
    before = await run_case(apply_fix=False)
    after = await run_case(apply_fix=True)
    print("BEFORE (stock sentry-sdk 3.1.0):", json.dumps(before, indent=2))
    print("AFTER  (with isError middleware):", json.dumps(after, indent=2))
    assert before["rpc_result_isError"] is True
    assert before["span_status"] == "ok"
    assert before["mcp.tool.result.is_error"] is None
    assert after["rpc_result_isError"] is True
    assert after["span_status"] == "error"
    assert after["mcp.tool.result.is_error"] is True
    print("PASS: Reproduced stock green-washing and verified middleware fix.")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
