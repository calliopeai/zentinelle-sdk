"""
Zentinelle governance wrapper and functional contract session guard for LangGraph.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import inspect
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, TypeVar

from zentinelle.types import AssertionResult, EvaluateResult

logger = logging.getLogger(__name__)

AGENT_TYPE = "langgraph"

F = TypeVar("F", bound=Callable[..., Any])

_active_session: contextvars.ContextVar[Optional["LangGraphSession"]] = (
    contextvars.ContextVar("zentinelle_langgraph_active_session", default=None)
)


class LangGraphPolicyDeniedError(Exception):
    """Raised when a LangGraph node or tool invocation is denied by Zentinelle policy."""

    def __init__(
        self,
        message: str,
        *,
        action: str = "",
        target_name: str = "",
        reason: Optional[str] = None,
        result: Optional[EvaluateResult] = None,
    ) -> None:
        super().__init__(message)
        self.action = action
        self.target_name = target_name
        self.reason = reason or message
        self.result = result


@dataclass
class LangGraphSession:
    """Observed metrics and assertion outcome for a governed LangGraph run."""

    task_id: str
    session_id: Optional[str] = None
    user_id: Optional[str] = None
    status: str = "running"
    turns: int = 0
    tool_calls: List[str] = field(default_factory=list)
    tool_errors: int = 0
    errors: List[str] = field(default_factory=list)
    duration_ms: int = 0
    node_durations_ms: Dict[str, int] = field(default_factory=dict)
    cost_usd: Optional[float] = None
    artifacts: List[str] = field(default_factory=list)
    assertion_result: Optional[AssertionResult] = None

    @property
    def tool_call_count(self) -> int:
        return len(self.tool_calls)

    def record_cost(self, amount_usd: float) -> None:
        """Accumulate USD cost observed during this session."""
        self.cost_usd = (self.cost_usd or 0.0) + amount_usd

    def record_artifact(self, artifact: str) -> None:
        """Record a produced artifact name or path for contract verification."""
        self.artifacts.append(artifact)


def _extract_call_arguments(
    fn: Callable[..., Any],
    args: tuple[Any, ...],
    kwargs: Dict[str, Any],
) -> Dict[str, Any]:
    """Bind positional and keyword arguments to parameter names when possible."""
    try:
        bound = inspect.signature(fn).bind_partial(*args, **kwargs)
        return dict(bound.arguments)
    except (TypeError, ValueError):
        extracted: Dict[str, Any] = dict(kwargs)
        if args:
            extracted["args"] = list(args)
        return extracted


def _is_denied(result: EvaluateResult) -> bool:
    """Return True if the evaluation result denies or blocks the action."""
    return (not getattr(result, "allowed", False)) or getattr(result, "action", None) == "block"


def _build_contract(
    *,
    max_turns: Optional[int] = None,
    max_cost_usd: Optional[float] = None,
    must_call_tools: Optional[List[str]] = None,
    must_not_error: bool = False,
    expected_status: Optional[str] = None,
    required_artifacts: Optional[List[str]] = None,
) -> Optional[Dict[str, Any]]:
    contract: Dict[str, Any] = {}
    if expected_status is not None:
        contract["expected_status"] = expected_status
    if max_turns is not None:
        contract["max_turns"] = max_turns
    if max_cost_usd is not None:
        contract["max_cost_usd"] = max_cost_usd
    if must_call_tools is not None:
        contract["must_call_tools"] = list(must_call_tools)
    if must_not_error:
        contract["must_not_error"] = True
    if required_artifacts is not None:
        contract["required_artifacts"] = list(required_artifacts)
    return contract or None


class _SessionContextManager:
    """Dual sync/async context manager returned by ``run_session`` when ``fn`` is omitted."""

    def __init__(
        self,
        guard: "ZentinelleLangGraphGuard",
        session: LangGraphSession,
        contract: Optional[Dict[str, Any]],
    ) -> None:
        self._guard = guard
        self._session = session
        self._contract = contract
        self._start_time: float = 0.0
        self._token: Optional[contextvars.Token[Optional[LangGraphSession]]] = None

    def __enter__(self) -> LangGraphSession:
        self._start_time = time.monotonic()
        self._token = _active_session.set(self._session)
        return self._session

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> bool:
        try:
            self._guard._finalize_session_sync(
                self._session,
                self._contract,
                self._start_time,
                exc_val,
            )
        finally:
            if self._token is not None:
                _active_session.reset(self._token)
        return False

    async def __aenter__(self) -> LangGraphSession:
        self._start_time = time.monotonic()
        self._token = _active_session.set(self._session)
        return self._session

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> bool:
        try:
            await self._guard._finalize_session_async(
                self._session,
                self._contract,
                self._start_time,
                exc_val,
            )
        finally:
            if self._token is not None:
                _active_session.reset(self._token)
        return False


class ZentinelleLangGraphGuard:
    """
    Governance wrapper for LangGraph nodes, tools, and graph execution sessions.

    Works with any duck-typed Zentinelle client exposing ``evaluate(...)`` and
    ``assert_outcome(...)`` (and optionally ``emit(...)``).
    """

    def __init__(
        self,
        client: Any,
        *,
        user_id: Optional[str] = None,
        session_id: Optional[str] = None,
        fail_open: bool = False,
        emit_events: bool = True,
    ) -> None:
        self.client = client
        self.user_id = user_id
        self.session_id = session_id
        self.fail_open = fail_open
        self.emit_events = emit_events

        self.last_session: Optional[LangGraphSession] = None
        # Standalone counters when wrap_node / wrap_tool are used outside run_session
        self._standalone_session = LangGraphSession(
            task_id="standalone",
            session_id=session_id,
            user_id=user_id,
        )

    def _current_session(self) -> LangGraphSession:
        active = _active_session.get()
        return active if active is not None else self._standalone_session

    def _evaluate_sync(
        self,
        action: str,
        *,
        target_name: str,
        context: Dict[str, Any],
        user_id: Optional[str] = None,
    ) -> EvaluateResult:
        session = self._current_session()
        resolved_user = user_id if user_id is not None else (session.user_id or self.user_id)
        try:
            return self.client.evaluate(
                action=action,
                user_id=resolved_user,
                context=context,
            )
        except Exception as exc:
            if self.fail_open:
                logger.warning(
                    "Zentinelle evaluation failed for %s (%s), failing open: %s",
                    action,
                    target_name,
                    exc,
                )
                return EvaluateResult(allowed=True, reason="fail_open", fail_open=True)
            raise LangGraphPolicyDeniedError(
                f"Policy evaluation failed for {action} '{target_name}': {exc}",
                action=action,
                target_name=target_name,
                reason=str(exc),
            ) from exc

    def _enforce_result(
        self,
        result: EvaluateResult,
        *,
        action: str,
        target_name: str,
    ) -> None:
        if _is_denied(result):
            reason = result.reason or f"Policy denied {action} '{target_name}'"
            raise LangGraphPolicyDeniedError(
                f"{action} '{target_name}' denied by policy: {reason}",
                action=action,
                target_name=target_name,
                reason=reason,
                result=result,
            )

    def wrap_node(self, node_name: str, fn: F) -> F:
        """
        Wrap a sync or async LangGraph node function with ``action="agent.node"``
        policy enforcement, turn counting, and duration/error tracking.
        """
        if inspect.iscoroutinefunction(fn):

            @functools.wraps(fn)
            async def async_node_wrapper(*args: Any, **kwargs: Any) -> Any:
                session = self._current_session()
                eval_ctx: Dict[str, Any] = {
                    "node": node_name,
                    "node_name": node_name,
                    "task_id": session.task_id,
                    "turn": session.turns + 1,
                }
                result = await asyncio.to_thread(
                    self._evaluate_sync,
                    "agent.node",
                    target_name=node_name,
                    context=eval_ctx,
                )
                self._enforce_result(result, action="agent.node", target_name=node_name)

                session.turns += 1
                start = time.monotonic()
                try:
                    return await fn(*args, **kwargs)
                except Exception as exc:
                    session.errors.append(f"node:{node_name}: {exc}")
                    raise
                finally:
                    elapsed_ms = int((time.monotonic() - start) * 1000)
                    session.node_durations_ms[node_name] = (
                        session.node_durations_ms.get(node_name, 0) + elapsed_ms
                    )
                    session.duration_ms += elapsed_ms

            return async_node_wrapper  # type: ignore[return-value]

        @functools.wraps(fn)
        def sync_node_wrapper(*args: Any, **kwargs: Any) -> Any:
            session = self._current_session()
            eval_ctx: Dict[str, Any] = {
                "node": node_name,
                "node_name": node_name,
                "task_id": session.task_id,
                "turn": session.turns + 1,
            }
            result = self._evaluate_sync(
                "agent.node",
                target_name=node_name,
                context=eval_ctx,
            )
            self._enforce_result(result, action="agent.node", target_name=node_name)

            session.turns += 1
            start = time.monotonic()
            try:
                return fn(*args, **kwargs)
            except Exception as exc:
                session.errors.append(f"node:{node_name}: {exc}")
                raise
            finally:
                elapsed_ms = int((time.monotonic() - start) * 1000)
                session.node_durations_ms[node_name] = (
                    session.node_durations_ms.get(node_name, 0) + elapsed_ms
                )
                session.duration_ms += elapsed_ms

        return sync_node_wrapper  # type: ignore[return-value]

    def wrap_tool(self, tool_name: str, fn: F) -> F:
        """
        Wrap a sync or async LangGraph tool function with ``action="tool.call"``
        policy enforcement and tool call / error tracking.
        """
        if inspect.iscoroutinefunction(fn):

            @functools.wraps(fn)
            async def async_tool_wrapper(*args: Any, **kwargs: Any) -> Any:
                session = self._current_session()
                eval_ctx: Dict[str, Any] = {
                    "tool": tool_name,
                    "tool_name": tool_name,
                    "arguments": _extract_call_arguments(fn, args, kwargs),
                    "task_id": session.task_id,
                }
                result = await asyncio.to_thread(
                    self._evaluate_sync,
                    "tool.call",
                    target_name=tool_name,
                    context=eval_ctx,
                )
                self._enforce_result(result, action="tool.call", target_name=tool_name)

                session.tool_calls.append(tool_name)
                try:
                    return await fn(*args, **kwargs)
                except Exception as exc:
                    session.tool_errors += 1
                    session.errors.append(f"tool:{tool_name}: {exc}")
                    raise

            return async_tool_wrapper  # type: ignore[return-value]

        @functools.wraps(fn)
        def sync_tool_wrapper(*args: Any, **kwargs: Any) -> Any:
            session = self._current_session()
            eval_ctx: Dict[str, Any] = {
                "tool": tool_name,
                "tool_name": tool_name,
                "arguments": _extract_call_arguments(fn, args, kwargs),
                "task_id": session.task_id,
            }
            result = self._evaluate_sync(
                "tool.call",
                target_name=tool_name,
                context=eval_ctx,
            )
            self._enforce_result(result, action="tool.call", target_name=tool_name)

            session.tool_calls.append(tool_name)
            try:
                return fn(*args, **kwargs)
            except Exception as exc:
                session.tool_errors += 1
                session.errors.append(f"tool:{tool_name}: {exc}")
                raise

        return sync_tool_wrapper  # type: ignore[return-value]

    def _finalize_session_sync(
        self,
        session: LangGraphSession,
        contract: Optional[Dict[str, Any]],
        start_time: float,
        exc: Optional[BaseException],
    ) -> None:
        session.duration_ms = int((time.monotonic() - start_time) * 1000)
        if exc is not None:
            session.status = "failed"
            err_msg = str(exc)
            if not any(err_msg in existing for existing in session.errors):
                session.errors.append(err_msg)
        else:
            session.status = "completed"

        self.last_session = session

        if self.emit_events:
            emit_fn = getattr(self.client, "emit", None)
            if callable(emit_fn):
                try:
                    emit_fn(
                        "langgraph.session_complete",
                        {
                            "task_id": session.task_id,
                            "status": session.status,
                            "turns": session.turns,
                            "tool_calls": list(session.tool_calls),
                            "tool_errors": session.tool_errors,
                            "duration_ms": session.duration_ms,
                        },
                        category="telemetry",
                        user_id=session.user_id,
                    )
                except Exception as emit_exc:
                    logger.debug("Failed to emit langgraph.session_complete: %s", emit_exc)

        try:
            session.assertion_result = self.client.assert_outcome(
                status=session.status,
                contract=contract,
                turns=session.turns,
                cost_usd=session.cost_usd,
                tools_called=list(session.tool_calls),
                errors=list(session.errors) if session.errors else None,
                artifacts=list(session.artifacts) if session.artifacts else None,
                task_id=session.task_id,
                session_id=session.session_id,
                user_id=session.user_id,
            )
        except Exception as assert_exc:
            if exc is not None:
                logger.warning(
                    "assert_outcome failed while handling session error for task '%s': %s",
                    session.task_id,
                    assert_exc,
                )
            else:
                raise

    async def _finalize_session_async(
        self,
        session: LangGraphSession,
        contract: Optional[Dict[str, Any]],
        start_time: float,
        exc: Optional[BaseException],
    ) -> None:
        await asyncio.to_thread(
            self._finalize_session_sync,
            session,
            contract,
            start_time,
            exc,
        )

    def run_session(
        self,
        task_id: str,
        fn: Optional[Callable[[], Any]] = None,
        *,
        max_turns: Optional[int] = None,
        max_cost_usd: Optional[float] = None,
        must_call_tools: Optional[List[str]] = None,
        must_not_error: bool = False,
        expected_status: Optional[str] = None,
        required_artifacts: Optional[List[str]] = None,
        user_id: Optional[str] = None,
        session_id: Optional[str] = None,
        cost_usd: Optional[float] = None,
    ) -> Any:
        """
        Run a governed LangGraph session and automatically submit functional
        contract assertions via ``client.assert_outcome(...)`` when the run
        completes or raises.

        Can be used either as a context manager (sync ``with`` or async
        ``async with``) when ``fn`` is omitted, or as a direct wrapper when
        ``fn`` (sync or async callable) is supplied.
        """
        session = LangGraphSession(
            task_id=task_id,
            session_id=session_id if session_id is not None else self.session_id,
            user_id=user_id if user_id is not None else self.user_id,
            cost_usd=cost_usd,
        )
        contract = _build_contract(
            max_turns=max_turns,
            max_cost_usd=max_cost_usd,
            must_call_tools=must_call_tools,
            must_not_error=must_not_error,
            expected_status=expected_status,
            required_artifacts=required_artifacts,
        )

        cm = _SessionContextManager(self, session, contract)
        if fn is None:
            return cm

        if inspect.iscoroutinefunction(fn):

            async def _run_async() -> Any:
                async with cm:
                    return await fn()

            return _run_async()

        with cm:
            return fn()
