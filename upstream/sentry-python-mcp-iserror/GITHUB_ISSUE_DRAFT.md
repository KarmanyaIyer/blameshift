# [Bug] `MCPIntegration` leaves `mcp.server` spans `status="ok"` and omits `mcp.tool.result.is_error` when `CallToolResult(isError=True)` is returned

## Environment
- `sentry-sdk`: `3.1.0`
- `mcp`: `2.4.1` (`MCPServer` / `StreamableHTTPServerTransport`)
- `starlette`: `1.11.2`
- Python: `3.12.16`

## Description
In `sentry_sdk/integrations/mcp.py` (`_instrument_tool_call`, lines 189–266), tool-call spans only record errors when `await call_next(ctx)` raises an exception.

However, under the Model Context Protocol specification, domain and validation failures are returned as a normal JSON-RPC response carrying `CallToolResult(isError=True)` (and `mcp.server.mcpserver.MCPServer` converts handler errors into `isError=True` responses).

Although `SPANDATA.MCP_TOOL_RESULT_IS_ERROR = "mcp.tool.result.is_error"` is already defined in `sentry_sdk/consts.py`, `sentry_sdk/integrations/mcp.py` never reads `result["isError"]` / `result.isError`, never sets `SPANDATA.MCP_TOOL_RESULT_IS_ERROR`, and leaves `span.status = "ok"`.

As a result, an MCP tool server returning structured `isError=True` failures shows **100% green `ok` spans** in Sentry's Trace Waterfall and MCP Server Dashboard.

## Minimal Reproduction
See `repro_mcp_iserror.py` in this directory. Running it against real `MCPServer.streamable_http_app(json_response=True, stateless_http=True)` outputs:

```json
BEFORE (stock sentry-sdk 3.1.0): {
  "apply_fix": false,
  "rpc_result_isError": true,
  "span_status": "ok",
  "mcp.tool.result.is_error": null,
  "gen_ai.tool.name": "failing_tool",
  "gen_ai.tool.call.result": "{\"error\": \"INVALID_REF\", \"ref\": \"bad-sha-000\"}"
}
```

## Expected Behavior
In `_instrument_tool_call`:
1. Check `is_error = bool(result.get("isError", False))` (or `getattr(result, "isError", False)` for non-dict `CallToolResult` objects).
2. Always set `span.set_attribute(SPANDATA.MCP_TOOL_RESULT_IS_ERROR, is_error)`.
3. When `is_error` is `True`, set `span.status = "error"` so Sentry's Trace view and MCP Server error metrics accurately reflect failed tool invocations.
