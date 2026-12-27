# Upstream Repro: `sentry-sdk==3.1.0` `MCPIntegration` Green-Washes `CallToolResult(isError=True)`

## Summary
In `sentry-sdk==3.1.0` with `mcp==2.4.1`, `sentry_sdk/integrations/mcp.py` (`_instrument_tool_call`) only marks an `mcp.server` span as failed if the tool handler raises an unhandled Python exception.

In MCP (Model Context Protocol), structured tool failures are returned cleanly inside `CallToolResult(content=[...], isError=True)` (and `FastMCP` / `MCPServer` catches tool exceptions and converts them to `isError=True`). Because `_instrument_tool_call` never inspects `isError`, Sentry:
1. Marks the `mcp.server` span **`status = "ok"`** (green in Traces and MCP Server Dashboard).
2. Leaves `SPANDATA.MCP_TOOL_RESULT_IS_ERROR` (`mcp.tool.result.is_error`) completely unset (`None`) — even though the constant already exists in `sentry_sdk/consts.py`.

## Reproduce Locally

```bash
python upstream/sentry-python-mcp-iserror/repro_mcp_iserror.py
```

Verified output (`sentry-sdk==3.1.0`, `mcp==2.4.1`, Starlette Streamable HTTP):
- **Stock SDK (`apply_fix=False`):** `rpc_result_isError: true`, `span_status: "ok"`, `mcp.tool.result.is_error: null`.
- **With middleware fix (`apply_fix=True`):** `rpc_result_isError: true`, `span_status: "error"`, `mcp.tool.result.is_error: true`.
