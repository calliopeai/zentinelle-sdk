"""Unit tests for zentinelle-anthropic-agents governance hooks."""

import asyncio
from unittest.mock import MagicMock

import pytest

from zentinelle.client import ZentinelleClient
from zentinelle.types import ApprovalStatus, AssertionResult, EvaluateResult
from zentinelle_anthropic_agents import (
    AGENT_TYPE,
    AnthropicAgentPolicyDeniedError,
    ZentinelleAnthropicAgentGuard,
)


def _mock_client(eval_result=None, poll_results=None, assertion_result=None):
    client = MagicMock(spec=ZentinelleClient)
    if eval_result is not None:
        if isinstance(eval_result, list):
            client.evaluate.side_effect = eval_result
        else:
            client.evaluate.return_value = eval_result
    else:
        client.evaluate.return_value = EvaluateResult(allowed=True)

    if poll_results is not None:
        client.poll_approval.side_effect = poll_results

    client.assert_outcome.return_value = assertion_result or AssertionResult(
        event_id="evt-a1",
        agent_id="agent-a1",
        status="completed",
        passed=True,
        evaluated=2,
        passed_count=2,
        failed_count=0,
    )
    return client


def test_agent_type_constant():
    assert AGENT_TYPE == "anthropic_agents"


def test_pre_tool_use_sync_allows_and_passes_context():
    client = _mock_client(EvaluateResult(allowed=True))
    guard = ZentinelleAnthropicAgentGuard(client, user_id="user-42")

    decision = guard.pre_tool_use(
        {"tool_name": "Read", "tool_input": {"file_path": "/app/main.py"}},
        tool_use_id="toolu_01",
        context={"workspace": "repo"},
    )

    assert decision == {"decision": "allow"}
    client.evaluate.assert_called_once()
    kwargs = client.evaluate.call_args.kwargs
    assert kwargs["action"] == "tool.call"
    assert kwargs["user_id"] == "user-42"
    assert kwargs["context"]["tool_name"] == "Read"
    assert kwargs["context"]["tool_input"] == {"file_path": "/app/main.py"}
    assert kwargs["context"]["tool_use_id"] == "toolu_01"
    assert kwargs["context"]["workspace"] == "repo"


def test_pre_tool_use_sync_returns_block_dict_on_deny():
    client = _mock_client(
        EvaluateResult(allowed=False, action="block", reason="Bash forbidden")
    )
    guard = ZentinelleAnthropicAgentGuard(client, raise_on_deny=False)

    decision = guard.pre_tool_use(
        {"tool_name": "Bash", "tool_input": {"command": "rm -rf /"}},
        tool_use_id="toolu_02",
    )

    assert decision == {"decision": "block", "reason": "Bash forbidden"}


def test_pre_tool_use_sync_raises_when_raise_on_deny_true():
    client = _mock_client(
        EvaluateResult(allowed=False, action="block", reason="Policy blocked")
    )
    guard = ZentinelleAnthropicAgentGuard(client, raise_on_deny=True)

    with pytest.raises(AnthropicAgentPolicyDeniedError) as exc_info:
        guard.pre_tool_use(
            {"tool_name": "Write", "tool_input": {"file_path": "/etc/passwd"}},
            tool_use_id="toolu_03",
        )

    assert exc_info.value.tool_name == "Write"
    assert exc_info.value.tool_use_id == "toolu_03"
    assert exc_info.value.reason == "Policy blocked"


def test_apre_tool_use_async_allow_and_block():
    client = _mock_client(
        [
            EvaluateResult(allowed=True),
            EvaluateResult(allowed=False, action="block", reason="Blocked async"),
        ]
    )
    guard = ZentinelleAnthropicAgentGuard(client)

    async def _run():
        d1 = await guard.apre_tool_use(
            {"tool_name": "Glob", "tool_input": {"pattern": "*.py"}},
            tool_use_id="t1",
        )
        d2 = await guard.apre_tool_use(
            {"tool_name": "Bash", "tool_input": {"command": "curl evil"}},
            tool_use_id="t2",
        )
        return d1, d2

    d1, d2 = asyncio.run(_run())
    assert d1 == {"decision": "allow"}
    assert d2 == {"decision": "block", "reason": "Blocked async"}


def test_pre_tool_use_require_approval_without_polling_blocks():
    client = _mock_client(
        EvaluateResult(
            allowed=False,
            action="require_approval",
            approval_request_id="req-a1",
            reason="Approval needed",
        )
    )
    guard = ZentinelleAnthropicAgentGuard(client, poll_approval=False)

    decision = guard.pre_tool_use(
        {"tool_name": "Bash", "tool_input": {"command": "terraform apply"}}
    )

    assert decision == {"decision": "block", "reason": "Approval needed"}
    client.poll_approval.assert_not_called()


def test_pre_tool_use_sync_polls_approval_until_approved():
    client = _mock_client(
        eval_result=EvaluateResult(
            allowed=False,
            action="require_approval",
            approval_request_id="req-a2",
        ),
        poll_results=[
            ApprovalStatus(request_id="req-a2", status="pending"),
            ApprovalStatus(request_id="req-a2", status="approved"),
        ],
    )
    guard = ZentinelleAnthropicAgentGuard(
        client,
        poll_approval=True,
        approval_poll_interval=0.001,
        approval_timeout=5.0,
    )

    decision = guard.pre_tool_use(
        {"tool_name": "Bash", "tool_input": {"command": "deploy"}}
    )

    assert decision == {"decision": "allow"}
    assert client.poll_approval.call_count == 2


def test_apre_tool_use_async_polls_approval_approved_rejected_and_timeout():
    # Approved
    client_ok = _mock_client(
        eval_result=EvaluateResult(
            allowed=False,
            action="require_approval",
            approval_request_id="req-a3",
        ),
        poll_results=[
            ApprovalStatus(request_id="req-a3", status="pending"),
            ApprovalStatus(request_id="req-a3", status="approved"),
        ],
    )
    guard_ok = ZentinelleAnthropicAgentGuard(
        client_ok,
        poll_approval=True,
        approval_poll_interval=0.001,
        approval_timeout=5.0,
    )
    assert asyncio.run(
        guard_ok.apre_tool_use({"tool_name": "Bash", "tool_input": {}})
    ) == {"decision": "allow"}

    # Rejected
    client_rej = _mock_client(
        eval_result=EvaluateResult(
            allowed=False,
            action="require_approval",
            approval_request_id="req-a4",
        ),
        poll_results=[
            ApprovalStatus(request_id="req-a4", status="rejected", reason="No")
        ],
    )
    guard_rej = ZentinelleAnthropicAgentGuard(
        client_rej,
        poll_approval=True,
        approval_poll_interval=0.001,
    )
    assert asyncio.run(
        guard_rej.apre_tool_use({"tool_name": "Bash", "tool_input": {}})
    ) == {"decision": "block", "reason": "No"}

    # Timeout
    client_to = _mock_client(
        eval_result=EvaluateResult(
            allowed=False,
            action="require_approval",
            approval_request_id="req-a5",
        ),
        poll_results=[
            ApprovalStatus(request_id="req-a5", status="pending"),
            ApprovalStatus(request_id="req-a5", status="pending"),
        ],
    )
    guard_to = ZentinelleAnthropicAgentGuard(
        client_to,
        poll_approval=True,
        approval_poll_interval=0.001,
        approval_timeout=0.0,
    )
    assert asyncio.run(
        guard_to.apre_tool_use({"tool_name": "Bash", "tool_input": {}})
    ) == {"decision": "block", "reason": "approval_timeout"}


def test_pre_tool_use_fail_closed_vs_fail_open_on_transport_error():
    client_closed = _mock_client()
    client_closed.evaluate.side_effect = ConnectionError("down")
    guard_closed = ZentinelleAnthropicAgentGuard(client_closed, fail_open=False)

    d_closed = guard_closed.pre_tool_use({"tool_name": "Read", "tool_input": {}})
    assert d_closed["decision"] == "block"
    assert "down" in d_closed["reason"]

    client_open = _mock_client()
    client_open.evaluate.side_effect = ConnectionError("down")
    guard_open = ZentinelleAnthropicAgentGuard(client_open, fail_open=True)

    assert guard_open.pre_tool_use({"tool_name": "Read", "tool_input": {}}) == {
        "decision": "allow"
    }


def test_post_tool_use_records_calls_and_errors():
    client = _mock_client()
    guard = ZentinelleAnthropicAgentGuard(client, check_output=False)

    assert guard.post_tool_use(
        {"tool_name": "Read", "tool_response": "file contents"}
    ) == {"decision": "allow"}
    assert guard.post_tool_use(
        {"tool_name": "Bash", "error": "exit code 1"}
    ) == {"decision": "allow"}
    assert guard.post_tool_use(
        {"tool_name": "Edit", "is_error": True, "output": "conflict"}
    ) == {"decision": "allow"}

    assert guard.turns == 3
    assert guard.tool_calls == ["Read", "Bash", "Edit"]
    assert guard.tool_errors == 2
    assert len(guard.errors) == 2
    client.evaluate.assert_not_called()


def test_post_tool_use_check_output_sync_and_async():
    client = _mock_client(
        [
            EvaluateResult(allowed=False, action="block", reason="Secret leaked"),
            EvaluateResult(allowed=False, action="block", reason="PII leaked"),
        ]
    )
    guard = ZentinelleAnthropicAgentGuard(client, check_output=True)

    d_sync = guard.post_tool_use(
        {"tool_name": "Read", "tool_response": "AWS_SECRET=xyz"},
        tool_use_id="t-out-1",
    )
    assert d_sync == {"decision": "block", "reason": "Secret leaked"}
    assert client.evaluate.call_args_list[0].kwargs["action"] == "tool.output"

    d_async = asyncio.run(
        guard.apost_tool_use(
            {"tool_name": "Bash", "output": "ssn: 123-45-6789"},
            tool_use_id="t-out-2",
        )
    )
    assert d_async == {"decision": "block", "reason": "PII leaked"}
    assert client.evaluate.call_args_list[1].kwargs["action"] == "tool.output"


def test_finish_session_calls_assert_outcome_and_resets():
    client = _mock_client()
    guard = ZentinelleAnthropicAgentGuard(
        client,
        user_id="u-anthropic",
        session_id="s-10",
    )

    guard.pre_tool_use({"tool_name": "Read", "tool_input": {"file_path": "a.py"}})
    guard.post_tool_use({"tool_name": "Read", "tool_response": "ok"})
    guard.pre_tool_use({"tool_name": "Bash", "tool_input": {"command": "pytest"}})
    guard.post_tool_use({"tool_name": "Bash", "error": "1 failed"})

    result = guard.finish_session(
        "task-claude-1",
        status="failed",
        cost_usd=0.12,
        max_turns=8,
        max_cost_usd=0.50,
        must_call_tools=["Read", "Bash"],
        must_not_error=True,
    )

    assert result.passed is True
    client.assert_outcome.assert_called_once()
    kwargs = client.assert_outcome.call_args.kwargs
    assert kwargs["status"] == "failed"
    assert kwargs["task_id"] == "task-claude-1"
    assert kwargs["session_id"] == "s-10"
    assert kwargs["user_id"] == "u-anthropic"
    assert kwargs["turns"] == 2
    assert kwargs["cost_usd"] == 0.12
    assert kwargs["tools_called"] == ["Read", "Bash"]
    assert kwargs["errors"] == ["tool:Bash: 1 failed"]
    assert kwargs["contract"] == {
        "max_turns": 8,
        "max_cost_usd": 0.50,
        "must_call_tools": ["Read", "Bash"],
        "must_not_error": True,
    }

    client.emit.assert_called_once()
    assert client.emit.call_args.args[0] == "anthropic_agents.session_complete"

    assert guard.turns == 0
    assert guard.tool_calls == []
    assert guard.tool_errors == 0
    assert guard.errors == []


def test_as_hooks_dict_drop_in_registration():
    client = _mock_client(EvaluateResult(allowed=True))
    guard = ZentinelleAnthropicAgentGuard(client, check_output=True)

    hooks = guard.as_hooks_dict()
    assert list(hooks.keys()) == ["PreToolUse", "PostToolUse"]
    assert hooks["PreToolUse"] == [guard.apre_tool_use]
    assert hooks["PostToolUse"] == [guard.apost_tool_use]

    async def _run():
        d_pre = await hooks["PreToolUse"][0](
            {"tool_name": "Grep", "tool_input": {"pattern": "TODO"}},
            "t-grep",
            None,
        )
        d_post = await hooks["PostToolUse"][0](
            {"tool_name": "Grep", "tool_response": "0 matches"},
            "t-grep",
            None,
        )
        return d_pre, d_post

    d_pre, d_post = asyncio.run(_run())
    assert d_pre == {"decision": "allow"}
    assert d_post == {"decision": "allow"}
    assert guard.tool_calls == ["Grep"]
