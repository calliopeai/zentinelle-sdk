"""Unit tests for zentinelle-langgraph governance wrapper."""

import asyncio
from unittest.mock import MagicMock

import pytest

from zentinelle.client import ZentinelleClient
from zentinelle.types import AssertionResult, EvaluateResult
from zentinelle_langgraph import (
    LangGraphPolicyDeniedError,
    ZentinelleLangGraphGuard,
)


def _mock_client(eval_result=None, assertion_result=None):
    client = MagicMock(spec=ZentinelleClient)
    if eval_result is not None:
        if isinstance(eval_result, list):
            client.evaluate.side_effect = eval_result
        else:
            client.evaluate.return_value = eval_result
    else:
        client.evaluate.return_value = EvaluateResult(allowed=True)

    client.assert_outcome.return_value = assertion_result or AssertionResult(
        event_id="evt-1",
        agent_id="agent-1",
        status="completed",
        passed=True,
        evaluated=2,
        passed_count=2,
        failed_count=0,
    )
    return client


def test_wrap_node_sync_evaluates_and_tracks_turns():
    client = _mock_client()
    guard = ZentinelleLangGraphGuard(client, user_id="u-1")

    def planner(state):
        return {**state, "step": state.get("step", 0) + 1}

    wrapped = guard.wrap_node("planner", planner)

    with guard.run_session("task-1", max_turns=5) as session:
        out = wrapped({"step": 0})
        out = wrapped(out)

    assert out == {"step": 2}
    assert session.turns == 2
    assert session.status == "completed"
    assert session.duration_ms >= 0
    assert client.evaluate.call_count == 2
    assert client.evaluate.call_args_list[0].kwargs["action"] == "agent.node"
    assert client.evaluate.call_args_list[0].kwargs["context"]["node_name"] == "planner"
    assert client.evaluate.call_args_list[0].kwargs["context"]["turn"] == 1
    assert client.evaluate.call_args_list[1].kwargs["context"]["turn"] == 2


def test_wrap_node_denies_when_policy_blocks():
    client = _mock_client(
        EvaluateResult(allowed=False, action="block", reason="Node disabled")
    )
    guard = ZentinelleLangGraphGuard(client)
    executed = False

    def dangerous_node(state):
        nonlocal executed
        executed = True
        return state

    wrapped = guard.wrap_node("dangerous", dangerous_node)

    with pytest.raises(LangGraphPolicyDeniedError) as exc_info:
        wrapped({})

    assert executed is False
    assert exc_info.value.action == "agent.node"
    assert exc_info.value.target_name == "dangerous"
    assert "Node disabled" in str(exc_info.value)


def test_wrap_tool_sync_counts_calls_and_errors():
    client = _mock_client()
    guard = ZentinelleLangGraphGuard(client)

    def ok_tool(q: str) -> str:
        return f"result:{q}"

    def bad_tool(q: str) -> str:
        raise ValueError("upstream 500")

    wrapped_ok = guard.wrap_tool("search", ok_tool)
    wrapped_bad = guard.wrap_tool("broken", bad_tool)

    with pytest.raises(ValueError, match="upstream 500"):
        with guard.run_session(
            "task-err",
            must_call_tools=["search"],
            must_not_error=True,
        ) as session:
            assert wrapped_ok("docs") == "result:docs"
            wrapped_bad("docs")

    assert session.status == "failed"
    assert session.tool_calls == ["search", "broken"]
    assert session.tool_errors == 1
    assert len(session.errors) == 1
    assert "tool:broken: upstream 500" in session.errors[0]

    # assert_outcome must still have been called on exception
    client.assert_outcome.assert_called_once()
    kwargs = client.assert_outcome.call_args.kwargs
    assert kwargs["status"] == "failed"
    assert kwargs["task_id"] == "task-err"
    assert kwargs["tools_called"] == ["search", "broken"]
    assert kwargs["contract"] == {
        "must_call_tools": ["search"],
        "must_not_error": True,
    }


def test_wrap_tool_denies_when_policy_blocks():
    client = _mock_client(
        EvaluateResult(allowed=False, action="block", reason="Tool forbidden")
    )
    guard = ZentinelleLangGraphGuard(client)
    wrapped = guard.wrap_tool("shell", lambda cmd: cmd)

    with pytest.raises(LangGraphPolicyDeniedError) as exc_info:
        wrapped("rm -rf /")

    assert exc_info.value.action == "tool.call"
    assert exc_info.value.target_name == "shell"


def test_run_session_wrapper_sync_calls_assert_outcome():
    client = _mock_client()
    guard = ZentinelleLangGraphGuard(client, user_id="u-2", session_id="sess-9")

    tool = guard.wrap_tool("lookup", lambda x: x * 2)
    node = guard.wrap_node("compute", lambda s: {"val": tool(s["x"])})

    result = guard.run_session(
        "task-wrap",
        lambda: node({"x": 21}),
        max_turns=3,
        max_cost_usd=0.50,
        must_call_tools=["lookup"],
        must_not_error=True,
    )

    assert result == {"val": 42}
    assert guard.last_session is not None
    assert guard.last_session.turns == 1
    assert guard.last_session.tool_calls == ["lookup"]
    assert guard.last_session.tool_errors == 0
    assert guard.last_session.assertion_result.passed is True

    client.assert_outcome.assert_called_once()
    kwargs = client.assert_outcome.call_args.kwargs
    assert kwargs["status"] == "completed"
    assert kwargs["turns"] == 1
    assert kwargs["tools_called"] == ["lookup"]
    assert kwargs["task_id"] == "task-wrap"
    assert kwargs["session_id"] == "sess-9"
    assert kwargs["user_id"] == "u-2"
    assert kwargs["contract"] == {
        "max_turns": 3,
        "max_cost_usd": 0.50,
        "must_call_tools": ["lookup"],
        "must_not_error": True,
    }


def test_async_nodes_tools_and_session():
    client = _mock_client()
    guard = ZentinelleLangGraphGuard(client, user_id="async-user")

    async def async_tool(query: str) -> str:
        await asyncio.sleep(0)
        return f"ans:{query}"

    async def async_node(state: dict) -> dict:
        await asyncio.sleep(0)
        ans = await wrapped_tool(state["q"])
        return {"answer": ans}

    wrapped_tool = guard.wrap_tool("async_search", async_tool)
    wrapped_node = guard.wrap_node("async_agent", async_node)

    async def _run():
        async def entry():
            return await wrapped_node({"q": "hello"})

        return await guard.run_session(
            "task-async",
            entry,
            max_turns=2,
            must_call_tools=["async_search"],
        )

    output = asyncio.run(_run())
    assert output == {"answer": "ans:hello"}
    assert guard.last_session.turns == 1
    assert guard.last_session.tool_calls == ["async_search"]
    assert client.assert_outcome.call_count == 1
    assert client.assert_outcome.call_args.kwargs["status"] == "completed"


def test_async_context_manager_session_and_cost_recording():
    client = _mock_client()
    guard = ZentinelleLangGraphGuard(client)

    async def step(state: dict) -> dict:
        await asyncio.sleep(0)
        return state

    wrapped_step = guard.wrap_node("step", step)

    async def _run():
        async with guard.run_session(
            "task-acm",
            max_turns=4,
            max_cost_usd=1.0,
        ) as session:
            await wrapped_step({})
            session.record_cost(0.12)
            session.record_artifact("report.md")
        return session

    session = asyncio.run(_run())
    assert session.turns == 1
    assert session.cost_usd == pytest.approx(0.12)
    assert session.artifacts == ["report.md"]
    kwargs = client.assert_outcome.call_args.kwargs
    assert kwargs["cost_usd"] == pytest.approx(0.12)
    assert kwargs["artifacts"] == ["report.md"]


def test_fail_closed_and_fail_open():
    client = MagicMock()
    client.evaluate.side_effect = RuntimeError("network down")

    guard_closed = ZentinelleLangGraphGuard(client, fail_open=False)
    node_closed = guard_closed.wrap_node("n", lambda s: s)
    with pytest.raises(LangGraphPolicyDeniedError):
        node_closed({})

    guard_open = ZentinelleLangGraphGuard(client, fail_open=True)
    node_open = guard_open.wrap_node("n", lambda s: {"ok": True})
    assert node_open({}) == {"ok": True}
