# zentinelle-anthropic-agents

Zentinelle governance hooks and deterministic functional assertion guard for the [Anthropic Agent SDK](https://docs.anthropic.com/en/docs/claude-code/sdk).

`agent_type`: `anthropic_agents`

## What it covers

| Piece | Covers | Enforcing |
|---|---|---|
| `pre_tool_use` / `apre_tool_use` | `tool.call` policy evaluation, AHP approval polling, and `{"decision": "allow"}` / `{"decision": "block", "reason": ...}` hook output | yes, before each tool runs |
| `post_tool_use` / `apost_tool_use` | tool execution & error metrics plus optional `tool.output` evaluation | yes, when `check_output=True` |
| `finish_session` | `client.assert_outcome(...)` with observed turns, tool calls, errors, and duration, then counter reset | evaluates functional contract on completion |
| `as_hooks_dict` | drop-in `{"PreToolUse": [self.apre_tool_use], "PostToolUse": [self.apost_tool_use]}` registration dict | yes |

Zero extra hard dependencies — duck-typed to match the Anthropic Agent SDK hook contract without requiring the SDK at import time.

## Install

```bash
pip install zentinelle-anthropic-agents
```

## Use

```python
from zentinelle import ZentinelleClient
from zentinelle_anthropic_agents import ZentinelleAnthropicAgentGuard

client = ZentinelleClient(api_key="sk_agent_...", agent_type="anthropic_agents")
client.register(capabilities=["anthropic_agents", "tools"])

guard = ZentinelleAnthropicAgentGuard(
    client,
    user_id="user-123",
    poll_approval=True,
    check_output=True,
)

# Pass directly into Anthropic Agent SDK options.hooks
hooks = guard.as_hooks_dict()

# After the agent session completes, submit deterministic functional assertions
assertion = guard.finish_session(
    "task-99",
    status="completed",
    cost_usd=0.07,
    max_turns=12,
    max_cost_usd=0.50,
    must_call_tools=["Bash"],
    must_not_error=True,
)
```

## Defaults

- **Fail-closed:** If Zentinelle cannot be reached during `evaluate`, hooks return `{"decision": "block", "reason": ...}` (or raise `AnthropicAgentPolicyDeniedError` when `raise_on_deny=True`). Pass `fail_open=True` to prefer availability.
- **Non-blocking async hooks:** `apre_tool_use` and `apost_tool_use` offload synchronous client calls with `asyncio.to_thread`.
