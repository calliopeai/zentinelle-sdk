"""Unit tests for zentinelle-strands governance hooks."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from zentinelle.client import ZentinelleClient
from zentinelle.types import ApprovalStatus, AssertionResult, EvaluateResult
from zentinelle_strands import (
    AGENT_TYPE,
    StrandsPolicyDeniedError,
    ZentinelleStrandsHook,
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
        event_id="evt-1",
        agent_id="agent-1",
        status="completed",
        passed=True,
        evaluated=3,
        passed_count=3,
        failed_count=0,
    )
    return client


def _strands_before_event(name: str, tool_input: dict):
    return SimpleNamespace(
        tool_use={"name": name, "input": tool_input},
        cancel_tool=False,
    )


def test_agent_type_constant():
    assert AGENT_TYPE == "strands"


def test_before_tool_call_with_strands_event_allows():
    client = _mock_client(EvaluateResult(allowed=True))
    hook = ZentinelleStrandsHook(client, user_id="u-strands")
    event = _strands_before_event("search_docs", {"query": "bedrock"})

    res = hook.before_tool_call(event)

    assert res.allowed is True
    assert event.cancel_tool is False
    client.evaluate.assert_called_once()
    kwargs = client.evaluate.call_args.kwargs
    assert kwargs["action"] == "tool.call"
    assert kwargs["user_id"] == "u-strands"
    assert kwargs["context"]["tool_name"] == "search_docs"
    assert kwargs["context"]["tool_input"] == {"query": "bedrock"}


def test_before_tool_call_with_explicit_args_passes_user_and_context():
    client = _mock_client(EvaluateResult(allowed=True))
    hook = ZentinelleStrandsHook(client, user_id="default-u")

    res = hook.before_tool_call(
        "read_s3",
        {"bucket": "logs"},
        user_id="override-u",
        context={"trace_id": "t-1"},
    )

    assert res.allowed is True
    kwargs = client.evaluate.call_args.kwargs
    assert kwargs["action"] == "tool.call"
    assert kwargs["user_id"] == "override-u"
    assert kwargs["context"]["tool_name"] == "read_s3"
    assert kwargs["context"]["tool_input"] == {"bucket": "logs"}
    assert kwargs["context"]["trace_id"] == "t-1"


def test_before_tool_call_denied_sets_cancel_tool_on_event():
    client = _mock_client(
        EvaluateResult(allowed=False, action="block", reason="Destructive tool blocked")
    )
    hook = ZentinelleStrandsHook(client, raise_on_deny=False)
    event = _strands_before_event("delete_bucket", {"bucket": "prod"})

    res = hook.before_tool_call(event)

    assert res.allowed is False
    assert event.cancel_tool == "Destructive tool blocked"


def test_before_tool_call_denied_raises_when_raise_on_deny_true():
    client = _mock_client(
        EvaluateResult(allowed=False, action="block", reason="Not permitted")
    )
    hook = ZentinelleStrandsHook(client, raise_on_deny=True)
    event = _strands_before_event("run_shell", {"cmd": "rm -rf /"})

    with pytest.raises(StrandsPolicyDeniedError) as exc_info:
        hook.before_tool_call(event)

    assert exc_info.value.tool_name == "run_shell"
    assert exc_info.value.reason == "Not permitted"
    assert event.cancel_tool == "Not permitted"


def test_before_tool_call_require_approval_without_polling_denies():
    client = _mock_client(
        EvaluateResult(
            allowed=False,
            action="require_approval",
            approval_request_id="req-100",
            reason="Manager sign-off required",
        )
    )
    hook = ZentinelleStrandsHook(client, poll_approval=False, raise_on_deny=False)
    event = _strands_before_event("deploy_stack", {"stack": "prod"})

    hook.before_tool_call(event)

    assert event.cancel_tool == "Manager sign-off required"
    client.poll_approval.assert_not_called()


def test_before_tool_call_polls_approval_until_approved():
    client = _mock_client(
        eval_result=EvaluateResult(
            allowed=False,
            action="require_approval",
            approval_request_id="req-200",
        ),
        poll_results=[
            ApprovalStatus(request_id="req-200", status="pending"),
            ApprovalStatus(request_id="req-200", status="approved", approval_token="ok"),
        ],
    )
    hook = ZentinelleStrandsHook(
        client,
        poll_approval=True,
        approval_poll_interval=0.001,
        approval_timeout=5.0,
    )
    event = _strands_before_event("deploy_stack", {"stack": "prod"})

    res = hook.before_tool_call(event)

    assert res.approval_request_id == "req-200"
    assert event.cancel_tool is False
    assert client.poll_approval.call_count == 2


def test_before_tool_call_polls_approval_rejected_raises_when_configured():
    client = _mock_client(
        eval_result=EvaluateResult(
            allowed=False,
            action="require_approval",
            approval_request_id="req-201",
        ),
        poll_results=[
            ApprovalStatus(
                request_id="req-201",
                status="rejected",
                reason="Denied by reviewer",
            )
        ],
    )
    hook = ZentinelleStrandsHook(
        client,
        poll_approval=True,
        approval_poll_interval=0.001,
        raise_on_deny=True,
    )

    with pytest.raises(StrandsPolicyDeniedError) as exc_info:
        hook.before_tool_call("deploy_stack", {"stack": "prod"})

    assert exc_info.value.reason == "Denied by reviewer"
    assert exc_info.value.approval_status.status == "rejected"


def test_before_tool_call_polls_approval_timeout():
    client = _mock_client(
        eval_result=EvaluateResult(
            allowed=False,
            action="require_approval",
            approval_request_id="req-202",
        ),
        poll_results=[
            ApprovalStatus(request_id="req-202", status="pending"),
            ApprovalStatus(request_id="req-202", status="pending"),
        ],
    )
    hook = ZentinelleStrandsHook(
        client,
        poll_approval=True,
        approval_poll_interval=0.001,
        approval_timeout=0.0,
        raise_on_deny=False,
    )
    event = _strands_before_event("deploy_stack", {"stack": "prod"})

    hook.before_tool_call(event)

    assert event.cancel_tool == "approval_timeout"


def test_before_tool_call_fail_closed_vs_fail_open_on_transport_error():
    client_closed = _mock_client()
    client_closed.evaluate.side_effect = RuntimeError("network unreachable")
    hook_closed = ZentinelleStrandsHook(client_closed, fail_open=False, raise_on_deny=True)

    with pytest.raises(StrandsPolicyDeniedError, match="network unreachable"):
        hook_closed.before_tool_call("search_docs", {"q": "x"})

    client_open = _mock_client()
    client_open.evaluate.side_effect = RuntimeError("network unreachable")
    hook_open = ZentinelleStrandsHook(client_open, fail_open=True, raise_on_deny=True)

    res = hook_open.before_tool_call("search_docs", {"q": "x"})
    assert res.allowed is True
    assert res.fail_open is True


def test_after_tool_call_tracks_calls_and_errors():
    client = _mock_client()
    hook = ZentinelleStrandsHook(client, check_output=False)

    hook.after_tool_call("search_docs", output={"hits": 3})
    err_event = SimpleNamespace(
        tool_use={"name": "fetch_url", "input": {"url": "https://example.com"}},
        exception=RuntimeError("timeout"),
        result=None,
    )
    hook.after_tool_call(err_event)

    assert hook.turns == 2
    assert hook.tool_calls == ["search_docs", "fetch_url"]
    assert hook.tool_errors == 1
    assert len(hook.errors) == 1
    assert "tool:fetch_url: timeout" in hook.errors[0]
    client.evaluate.assert_not_called()


def test_after_tool_call_check_output_evaluates_and_raises_on_deny():
    client = _mock_client(
        EvaluateResult(allowed=False, action="block", reason="PII detected in output")
    )
    hook = ZentinelleStrandsHook(client, check_output=True, raise_on_deny=True)

    with pytest.raises(StrandsPolicyDeniedError) as exc_info:
        hook.after_tool_call("query_db", output="ssn=123-45-6789")

    assert exc_info.value.reason == "PII detected in output"
    kwargs = client.evaluate.call_args.kwargs
    assert kwargs["action"] == "tool.output"
    assert kwargs["context"]["tool_name"] == "query_db"
    assert kwargs["context"]["output"] == "ssn=123-45-6789"


def test_on_agent_complete_submits_assertion_and_resets_counters():
    client = _mock_client()
    hook = ZentinelleStrandsHook(client, user_id="u-1", session_id="sess-9")

    hook.before_tool_call("search_docs", {"q": "policy"})
    hook.after_tool_call("search_docs", output="ok")
    hook.before_tool_call("summarize", {"text": "ok"})
    hook.after_tool_call("summarize", error="rate limited")

    assertion = hook.on_agent_complete(
        "task-strands-1",
        status="completed",
        cost_usd=0.05,
        max_turns=5,
        max_cost_usd=0.20,
        must_call_tools=["search_docs"],
        must_not_error=True,
    )

    assert assertion.passed is True
    client.assert_outcome.assert_called_once()
    kwargs = client.assert_outcome.call_args.kwargs
    assert kwargs["status"] == "completed"
    assert kwargs["task_id"] == "task-strands-1"
    assert kwargs["session_id"] == "sess-9"
    assert kwargs["user_id"] == "u-1"
    assert kwargs["turns"] == 2
    assert kwargs["cost_usd"] == 0.05
    assert kwargs["tools_called"] == ["search_docs", "summarize"]
    assert kwargs["errors"] == ["tool:summarize: rate limited"]
    assert kwargs["contract"] == {
        "max_turns": 5,
        "max_cost_usd": 0.20,
        "must_call_tools": ["search_docs"],
        "must_not_error": True,
    }

    # Telemetry event emitted with duration_ms and tool_errors
    client.emit.assert_called_once()
    emit_args = client.emit.call_args.args
    assert emit_args[0] == "strands.session_complete"
    assert emit_args[1]["tool_errors"] == 1
    assert emit_args[1]["duration_ms"] >= 0

    # Counters must be reset
    assert hook.turns == 0
    assert hook.tool_calls == []
    assert hook.tool_errors == 0
    assert hook.errors == []
