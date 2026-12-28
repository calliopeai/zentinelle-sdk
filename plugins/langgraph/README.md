# zentinelle-langgraph

Zentinelle governance wrapper and deterministic functional assertion guard for [LangGraph](https://github.com/langchain-ai/langgraph).

`agent_type`: `langgraph`

## What it covers

| Piece | Covers | Enforcing |
|---|---|---|
| `wrap_node` | `agent.node` policy evaluation, turn count & duration tracking | yes, before each node runs |
| `wrap_tool` | `tool.call` policy evaluation, tool call & error counters | yes, before each tool runs |
| `run_session` | sync/async context manager & callable wrapper calling `client.assert_outcome(...)` | evaluates functional contract on completion or failure |

Zero extra hard dependencies — duck-typed so it works with LangGraph `StateGraph` nodes and tools or plain Python functions.

## Install

```bash
pip install zentinelle-langgraph
```

## Use

```python
from zentinelle import ZentinelleClient
from zentinelle_langgraph import ZentinelleLangGraphGuard

client = ZentinelleClient(api_key="sk_agent_...", agent_type="langgraph")
client.register(capabilities=["graph", "tools"])

guard = ZentinelleLangGraphGuard(client, user_id="user-123")

search_tool = guard.wrap_tool("web_search", raw_search)
planner_node = guard.wrap_node("planner", raw_planner)

# Context manager form
with guard.run_session(
    "task-42",
    max_turns=10,
    max_cost_usd=0.25,
    must_call_tools=["web_search"],
    must_not_error=True,
) as session:
    state = planner_node({"query": "latest release notes"})

print(session.turns, session.tool_calls, session.assertion_result)

# Or wrapper form
result = guard.run_session(
    "task-43",
    lambda: planner_node({"query": "status"}),
    max_turns=5,
)
```

## Defaults

- **Fail-closed:** If Zentinelle cannot be reached during `evaluate`, the node or tool call raises `LangGraphPolicyDeniedError`. Pass `fail_open=True` to prefer availability.
- **Session isolation:** Active session state is tracked via `contextvars.ContextVar`, so concurrent async graph runs do not bleed turn or tool metrics into each other.
