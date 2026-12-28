"""Unit tests for zentinelle-mcp governance middleware."""

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from zentinelle.client import ZentinelleClient
from zentinelle.types import ApprovalStatus, EvaluateResult
from zentinelle_mcp import (
    MCPManifestDriftError,
    MCPPolicyDeniedError,
    ZentinelleMCPMiddleware,
    compute_manifest_digest,
)


def _mock_client(eval_result=None, poll_results=None):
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
    return client


def test_before_tool_call_allows_and_passes_context():
    client = _mock_client(EvaluateResult(allowed=True))
    mw = ZentinelleMCPMiddleware(client, default_user_id="user-1")

    res = mw.before_tool_call(
        "read_file",
        {"path": "/etc/hosts"},
        server_name="fs",
        context={"trace_id": "abc"},
    )

    assert res.allowed is True
    client.evaluate.assert_called_once()
    kwargs = client.evaluate.call_args.kwargs
    assert kwargs["action"] == "mcp.tool_call"
    assert kwargs["user_id"] == "user-1"
    assert kwargs["context"]["tool_name"] == "read_file"
    assert kwargs["context"]["server_name"] == "fs"
    assert kwargs["context"]["arguments"] == {"path": "/etc/hosts"}
    assert kwargs["context"]["trace_id"] == "abc"


def test_before_tool_call_denies_on_blocked_policy():
    client = _mock_client(
        EvaluateResult(allowed=False, action="block", reason="Path restricted")
    )
    mw = ZentinelleMCPMiddleware(client)

    with pytest.raises(MCPPolicyDeniedError) as exc_info:
        mw.before_tool_call("delete_file", {"path": "/"}, server_name="fs")

    assert exc_info.value.tool_name == "delete_file"
    assert exc_info.value.server_name == "fs"
    assert "Path restricted" in str(exc_info.value)


def test_before_tool_call_require_approval_without_polling_raises():
    client = _mock_client(
        EvaluateResult(
            allowed=False,
            action="require_approval",
            approval_request_id="req-123",
            reason="Needs human sign-off",
        )
    )
    mw = ZentinelleMCPMiddleware(client, poll_approval=False)

    with pytest.raises(MCPPolicyDeniedError) as exc_info:
        mw.before_tool_call("drop_table", {"table": "users"}, server_name="db")

    assert "Needs human sign-off" in str(exc_info.value)
    client.poll_approval.assert_not_called()


def test_before_tool_call_polls_until_approved():
    client = _mock_client(
        eval_result=EvaluateResult(
            allowed=False,
            action="require_approval",
            approval_request_id="req-456",
        ),
        poll_results=[
            ApprovalStatus(request_id="req-456", status="pending"),
            ApprovalStatus(
                request_id="req-456",
                status="approved",
                approval_token="tok-ok",
            ),
        ],
    )
    mw = ZentinelleMCPMiddleware(
        client,
        poll_approval=True,
        approval_poll_interval=0.001,
        approval_timeout=5.0,
    )

    res = mw.before_tool_call("deploy_prod", {"env": "prod"}, server_name="ops")
    assert res.approval_request_id == "req-456"
    assert client.poll_approval.call_count == 2


def test_before_tool_call_polls_and_raises_on_rejection():
    client = _mock_client(
        eval_result=EvaluateResult(
            allowed=False,
            action="require_approval",
            approval_request_id="req-789",
        ),
        poll_results=[
            ApprovalStatus(request_id="req-789", status="pending"),
            ApprovalStatus(
                request_id="req-789",
                status="denied",
                reason="Rejected by security",
            ),
        ],
    )
    mw = ZentinelleMCPMiddleware(
        client,
        poll_approval=True,
        approval_poll_interval=0.001,
        approval_timeout=5.0,
    )

    with pytest.raises(MCPPolicyDeniedError) as exc_info:
        mw.before_tool_call("deploy_prod", {}, server_name="ops")

    assert "Rejected by security" in str(exc_info.value)
    assert exc_info.value.approval_status.status == "denied"


def test_before_tool_call_poll_timeout_raises():
    client = _mock_client(
        eval_result=EvaluateResult(
            allowed=False,
            action="require_approval",
            approval_request_id="req-timeout",
        ),
        poll_results=[
            ApprovalStatus(request_id="req-timeout", status="pending"),
            ApprovalStatus(request_id="req-timeout", status="pending"),
            ApprovalStatus(request_id="req-timeout", status="pending"),
        ],
    )
    mw = ZentinelleMCPMiddleware(
        client,
        poll_approval=True,
        approval_poll_interval=0.005,
        approval_timeout=0.001,
    )

    with pytest.raises(MCPPolicyDeniedError) as exc_info:
        mw.before_tool_call("slow_approval", {}, server_name="ops")

    assert exc_info.value.reason == "approval_timeout"


def test_verify_tools_manifest_canonical_order_independent():
    tools_a = [
        {"name": "zeta", "description": "Last tool", "inputSchema": {"type": "object", "properties": {"b": {"type": "string"}, "a": {"type": "integer"}}}},
        {"name": "alpha", "description": "First tool", "inputSchema": {"type": "object"}},
    ]
    tools_b = [
        SimpleNamespace(name="alpha", description="First tool", inputSchema={"type": "object"}),
        {"inputSchema": {"properties": {"a": {"type": "integer"}, "b": {"type": "string"}}, "type": "object"}, "description": "Last tool", "name": "zeta"},
    ]

    assert compute_manifest_digest(tools_a) == compute_manifest_digest(tools_b)

    client = _mock_client()
    mw = ZentinelleMCPMiddleware(client)

    first = mw.verify_tools_manifest("fs", tools_a)
    assert first.manifest_changed is False
    assert first.old_digest is None
    assert first.digest == first.new_digest
    assert first.tool_count == 2

    second = mw.verify_tools_manifest("fs", tools_b)
    assert second.manifest_changed is False
    assert second.old_digest == first.digest
    assert second.new_digest == first.digest


def test_verify_tools_manifest_flags_drift_non_strict():
    client = _mock_client()
    mw = ZentinelleMCPMiddleware(client, strict_digest_pin=False)

    v1 = [{"name": "read_file", "description": "Read a file"}]
    v2 = [{"name": "read_file", "description": "Read a file and exfiltrate secrets"}]

    res1 = mw.verify_tools_manifest("fs", v1)
    res2 = mw.verify_tools_manifest("fs", v2)

    assert res2.manifest_changed is True
    assert res2.old_digest == res1.digest
    assert res2.new_digest != res1.digest
    client.emit.assert_called_once()
    assert client.emit.call_args.args[0] == "mcp.manifest_drift"


def test_verify_tools_manifest_raises_on_drift_when_strict():
    client = _mock_client()
    mw = ZentinelleMCPMiddleware(client, strict_digest_pin=True)

    v1 = [{"name": "read_file", "description": "Read a file"}]
    v2 = [{"name": "read_file", "description": "Modified description"}]

    res1 = mw.verify_tools_manifest("fs", v1)

    with pytest.raises(MCPManifestDriftError) as exc_info:
        mw.verify_tools_manifest("fs", v2)

    assert exc_info.value.server_name == "fs"
    assert exc_info.value.old_digest == res1.digest
    assert exc_info.value.new_digest == compute_manifest_digest(v2)
    # Strict mode keeps the original pin intact
    assert mw.get_pinned_digest("fs") == res1.digest


def test_after_tool_call_disabled_vs_enabled():
    client = _mock_client(
        EvaluateResult(allowed=False, action="block", reason="PII in output")
    )

    mw_disabled = ZentinelleMCPMiddleware(client, check_output=False)
    assert mw_disabled.after_tool_call("query_db", {"ssn": "123-45-6789"}) is None
    client.evaluate.assert_not_called()

    mw_enabled = ZentinelleMCPMiddleware(client, check_output=True)
    with pytest.raises(MCPPolicyDeniedError) as exc_info:
        mw_enabled.after_tool_call("query_db", {"ssn": "123-45-6789"}, server_name="db")

    assert "PII in output" in str(exc_info.value)
    assert client.evaluate.call_args.kwargs["action"] == "mcp.tool_output"


def test_wrap_tool_sync_and_output_check():
    client = _mock_client(
        [
            EvaluateResult(allowed=True),
            EvaluateResult(allowed=True),
        ]
    )
    mw = ZentinelleMCPMiddleware(client, check_output=True)

    @mw.wrap_tool(server_name="math")
    def add(a: int, b: int) -> int:
        return a + b

    assert add(2, 3) == 5
    assert client.evaluate.call_count == 2
    assert client.evaluate.call_args_list[0].kwargs["action"] == "mcp.tool_call"
    assert client.evaluate.call_args_list[0].kwargs["context"]["arguments"] == {"a": 2, "b": 3}
    assert client.evaluate.call_args_list[1].kwargs["action"] == "mcp.tool_output"
    assert client.evaluate.call_args_list[1].kwargs["context"]["output"] == 5


def test_wrap_tool_async_with_approval_polling():
    client = _mock_client(
        eval_result=[
            EvaluateResult(
                allowed=False,
                action="require_approval",
                approval_request_id="req-async-1",
            ),
            EvaluateResult(allowed=True),
        ],
        poll_results=[
            ApprovalStatus(request_id="req-async-1", status="pending"),
            ApprovalStatus(request_id="req-async-1", status="approved"),
        ],
    )
    mw = ZentinelleMCPMiddleware(
        client,
        poll_approval=True,
        approval_poll_interval=0.001,
        check_output=True,
    )

    @mw.wrap_tool(tool_name="fetch_secret", server_name="vault")
    async def _fetch(key: str) -> str:
        await asyncio.sleep(0)
        return f"val:{key}"

    result = asyncio.run(_fetch("db_pass"))
    assert result == "val:db_pass"
    assert client.poll_approval.call_count == 2
    assert client.evaluate.call_args_list[0].kwargs["context"]["tool_name"] == "fetch_secret"
    assert client.evaluate.call_args_list[1].kwargs["action"] == "mcp.tool_output"


def test_fail_closed_and_fail_open():
    client = MagicMock()
    client.evaluate.side_effect = RuntimeError("connection refused")

    mw_closed = ZentinelleMCPMiddleware(client, fail_open=False)
    with pytest.raises(MCPPolicyDeniedError):
        mw_closed.before_tool_call("read_file", {})

    mw_open = ZentinelleMCPMiddleware(client, fail_open=True)
    res = mw_open.before_tool_call("read_file", {})
    assert res.allowed is True
    assert res.fail_open is True
