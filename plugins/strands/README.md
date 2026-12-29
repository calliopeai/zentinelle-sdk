# zentinelle-strands

Zentinelle governance hooks and deterministic functional assertion guard for [AWS Strands Agents](https://github.com/strands-agents/sdk-python).

`agent_type`: `strands`

## What it covers

| Piece | Covers | Enforcing |
|---|---|---|
| `before_tool_call` | `tool.call` policy evaluation, AHP approval polling, and `event.cancel_tool` / exception enforcement | yes, before each tool runs |
| `after_tool_call` | tool call & error tracking plus optional `tool.output` evaluation | yes, when `check_output=True` |
| `on_agent_complete` | `client.assert_outcome(...)` with observed turns, tool calls, errors, and duration, then counter reset | evaluates functional contract on completion |

Zero extra hard dependencies — duck-typed so it works with Strands `BeforeToolCallEvent` / `AfterToolCallEvent` objects or direct `(tool_name, tool_input)` calls.

## Install

```bash
pip install zentinelle-strands
```

## Use

```python
from zentinelle import ZentinelleClient
from zentinelle_strands import ZentinelleStrandsHook

client = ZentinelleClient(api_key="sk_agent_...", agent_type="strands")
client.register(capabilities=["strands", "tools"])

hook = ZentinelleStrandsHook(
    client,
    user_id="user-123",
    poll_approval=True,
    check_output=True,
)

# Register directly on a Strands HookRegistry, or invoke with events/explicit args
# registry.add_callback(BeforeToolCallEvent, hook.before_tool_call)
# registry.add_callback(AfterToolCallEvent, hook.after_tool_call)

# After the agent run finishes, submit deterministic functional assertions
assertion = hook.on_agent_complete(
    "task-42",
    status="completed",
    cost_usd=0.04,
    max_turns=10,
    max_cost_usd=0.25,
    must_call_tools=["search_docs"],
    must_not_error=True,
)
```

## Defaults

- **Fail-closed:** If Zentinelle cannot be reached during `evaluate`, tool calls are denied (setting `event.cancel_tool` on Strands events, or raising `StrandsPolicyDeniedError` when `raise_on_deny=True`). Pass `fail_open=True` to prefer availability.
- **Event cancellation vs exception:** When passed a Strands `BeforeToolCallEvent`-like object with a `.cancel_tool` attribute, denial sets `event.cancel_tool = reason`. Pass `raise_on_deny=True` to raise `StrandsPolicyDeniedError` instead.
