# zentinelle-mcp

Zentinelle governance middleware for [Model Context Protocol (MCP)](https://modelcontextprotocol.io/) servers and clients.

`agent_type`: `mcp`

## What it covers

| Piece | Covers | Enforcing |
|---|---|---|
| `before_tool_call` / `abefore_tool_call` | `mcp.tool_call` policy evaluation & AHP approval polling | yes, before the tool runs |
| `verify_tools_manifest` | canonical SHA-256 `tools/list` digest pinning & rug-pull drift detection | optional strict pinning (`strict_digest_pin=True`) |
| `after_tool_call` / `aafter_tool_call` | `mcp.tool_output` policy evaluation | yes, when `check_output=True` |
| `wrap_tool` | decorator for sync and async MCP tool handlers | yes, wraps pre/post checks |

Zero extra hard dependencies — duck-typed so it works with the official `mcp` Python SDK, FastMCP, or custom MCP tool handlers.

## Install

```bash
pip install zentinelle-mcp
```

## Use

```python
from zentinelle import ZentinelleClient
from zentinelle_mcp import ZentinelleMCPMiddleware

client = ZentinelleClient(api_key="sk_agent_...", agent_type="mcp")
client.register(capabilities=["mcp_tools"])

middleware = ZentinelleMCPMiddleware(
    client,
    poll_approval=True,
    strict_digest_pin=True,
    check_output=True,
)

# Pin and verify an MCP server's tools/list manifest
verification = middleware.verify_tools_manifest("filesystem", tools)

# Wrap sync or async MCP tool functions
@middleware.wrap_tool(server_name="filesystem")
async def read_file(path: str) -> str:
    with open(path) as f:
        return f.read()
```

## Defaults

- **Fail-closed:** If Zentinelle cannot be reached during evaluation, tool calls are denied with `MCPPolicyDeniedError`. Pass `fail_open=True` to prefer availability.
- **Non-blocking async helpers:** `abefore_tool_call`, `aafter_tool_call`, and async functions decorated with `wrap_tool` offload synchronous client calls with `asyncio.to_thread`.
