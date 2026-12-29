"""
Zentinelle governance hooks and functional contract assertions for AWS Strands Agents.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Dict, List, Optional, Tuple

from zentinelle.types import ApprovalStatus, AssertionResult, EvaluateResult

logger = logging.getLogger(__name__)

AGENT_TYPE = "strands"


class StrandsPolicyDeniedError(Exception):
    """Raised when a Strands tool call or output is denied by Zentinelle policy."""

    def __init__(
        self,
        message: str,
        *,
        tool_name: str = "",
        reason: Optional[str] = None,
        result: Optional[EvaluateResult] = None,
        approval_status: Optional[ApprovalStatus] = None,
    ) -> None:
        super().__init__(message)
        self.tool_name = tool_name
        self.reason = reason or message
        self.result = result
        self.approval_status = approval_status


def _is_approval_required(result: EvaluateResult) -> bool:
    """Return True if the evaluation result requires human approval."""
    if getattr(result, "action", None) == "require_approval":
        return True
    req_fn = getattr(result, "require_human_approval", None)
    if callable(req_fn) and not getattr(result, "allowed", False):
        return bool(req_fn())
    return False


def _is_denied(result: EvaluateResult) -> bool:
    """Return True if the evaluation result denies or blocks the action."""
    return (not getattr(result, "allowed", False)) or getattr(result, "action", None) == "block"


def _extract_tool_use(
    event_or_name: Any,
    tool_input: Optional[Dict[str, Any]],
) -> Tuple[str, Dict[str, Any], Optional[Any]]:
    """
    Extract ``(tool_name, tool_input, event_obj)`` from either a Strands
    ``BeforeToolCallEvent``/``AfterToolCallEvent``-like object or an explicit
    ``(tool_name, tool_input)`` pair.
    """
    if isinstance(event_or_name, str):
        resolved_input: Dict[str, Any] = (
            dict(tool_input) if isinstance(tool_input, dict) else {}
        )
        return event_or_name, resolved_input, None

    event = event_or_name
    tool_use = getattr(event, "tool_use", None)
    tool_name = ""
    extracted_input: Dict[str, Any] = {}

    if isinstance(tool_use, dict):
        tool_name = str(tool_use.get("name", ""))
        raw_input = tool_use.get("input")
        if isinstance(raw_input, dict):
            extracted_input = dict(raw_input)
        elif raw_input is not None:
            extracted_input = {"input": raw_input}
    elif tool_use is not None:
        tool_name = str(getattr(tool_use, "name", ""))
        raw_input = getattr(tool_use, "input", None)
        if isinstance(raw_input, dict):
            extracted_input = dict(raw_input)
        elif raw_input is not None:
            extracted_input = {"input": raw_input}
    else:
        tool_name = str(getattr(event, "tool_name", ""))
        raw_input = getattr(event, "tool_input", None)
        if isinstance(raw_input, dict):
            extracted_input = dict(raw_input)

    if tool_input is not None:
        extracted_input = dict(tool_input)

    return tool_name, extracted_input, event


def _build_contract(
    *,
    max_turns: Optional[int] = None,
    max_cost_usd: Optional[float] = None,
    must_call_tools: Optional[List[str]] = None,
    must_not_error: bool = False,
) -> Optional[Dict[str, Any]]:
    contract: Dict[str, Any] = {}
    if max_turns is not None:
        contract["max_turns"] = max_turns
    if max_cost_usd is not None:
        contract["max_cost_usd"] = max_cost_usd
    if must_call_tools is not None:
        contract["must_call_tools"] = list(must_call_tools)
    if must_not_error:
        contract["must_not_error"] = True
    return contract or None


class ZentinelleStrandsHook:
    """
    Governance hook provider for AWS Strands Agents.

    Works with any duck-typed Zentinelle client exposing ``evaluate(...)``,
    ``assert_outcome(...)``, and optionally ``poll_approval(...)`` and ``emit(...)``.
    """

    def __init__(
        self,
        client: Any,
        *,
        user_id: Optional[str] = None,
        session_id: Optional[str] = None,
        poll_approval: bool = False,
        approval_poll_interval: float = 1.0,
        approval_timeout: float = 300.0,
        check_output: bool = False,
        raise_on_deny: bool = False,
        fail_open: bool = False,
        emit_events: bool = True,
    ) -> None:
        self.client = client
        self.user_id = user_id
        self.session_id = session_id
        self.poll_approval = poll_approval
        self.approval_poll_interval = approval_poll_interval
        self.approval_timeout = approval_timeout
        self.check_output = check_output
        self.raise_on_deny = raise_on_deny
        self.fail_open = fail_open
        self.emit_events = emit_events

        self._turns: int = 0
        self._tool_calls: List[str] = []
        self._tool_errors: int = 0
        self._errors: List[str] = []
        self._session_start: Optional[float] = None

    @property
    def turns(self) -> int:
        return self._turns

    @property
    def tool_calls(self) -> List[str]:
        return list(self._tool_calls)

    @property
    def tool_errors(self) -> int:
        return self._tool_errors

    @property
    def errors(self) -> List[str]:
        return list(self._errors)

    def reset(self) -> None:
        """Reset observed session counters."""
        self._turns = 0
        self._tool_calls = []
        self._tool_errors = 0
        self._errors = []
        self._session_start = None

    def _ensure_session_started(self) -> None:
        if self._session_start is None:
            self._session_start = time.monotonic()

    def _handle_denial(
        self,
        *,
        tool_name: str,
        reason: str,
        result: EvaluateResult,
        event: Optional[Any] = None,
        approval_status: Optional[ApprovalStatus] = None,
    ) -> EvaluateResult:
        if event is not None and hasattr(event, "cancel_tool"):
            event.cancel_tool = reason
            if not self.raise_on_deny:
                return result

        if self.raise_on_deny:
            raise StrandsPolicyDeniedError(
                f"Strands tool '{tool_name}' denied by policy: {reason}",
                tool_name=tool_name,
                reason=reason,
                result=result,
                approval_status=approval_status,
            )

        return result

    def _wait_for_approval(
        self,
        result: EvaluateResult,
        *,
        tool_name: str,
        event: Optional[Any],
    ) -> EvaluateResult:
        request_id = getattr(result, "approval_request_id", None)
        if not request_id:
            reason = result.reason or "Human approval required (missing approval_request_id)"
            return self._handle_denial(
                tool_name=tool_name,
                reason=reason,
                result=result,
                event=event,
            )

        deadline = time.monotonic() + self.approval_timeout
        last_status: Optional[ApprovalStatus] = None
        while True:
            status = self.client.poll_approval(request_id)
            last_status = status
            if getattr(status, "is_approved", False) or getattr(status, "status", None) == "approved":
                return result

            is_pending = getattr(status, "is_pending", None)
            if is_pending is None:
                is_pending = getattr(status, "status", None) == "pending"

            if not is_pending:
                reason = getattr(status, "reason", None) or f"approval {getattr(status, 'status', 'denied')}"
                return self._handle_denial(
                    tool_name=tool_name,
                    reason=reason,
                    result=result,
                    event=event,
                    approval_status=status,
                )

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return self._handle_denial(
                    tool_name=tool_name,
                    reason="approval_timeout",
                    result=result,
                    event=event,
                    approval_status=last_status,
                )
            time.sleep(min(self.approval_poll_interval, remaining))

    def _evaluate(
        self,
        action: str,
        *,
        tool_name: str,
        user_id: Optional[str],
        context: Dict[str, Any],
    ) -> EvaluateResult:
        resolved_user = user_id if user_id is not None else self.user_id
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
                    tool_name,
                    exc,
                )
                return EvaluateResult(allowed=True, reason="fail_open", fail_open=True)
            return EvaluateResult(
                allowed=False,
                action="block",
                reason=f"Policy evaluation failed: {exc}",
            )

    def before_tool_call(
        self,
        event_or_name: Any,
        tool_input: Optional[Dict[str, Any]] = None,
        *,
        user_id: Optional[str] = None,
        context: Optional[Dict[str, Any]] = None,
    ) -> EvaluateResult:
        """
        Evaluate ``action="tool.call"`` before a Strands tool executes.

        Accepts either a Strands ``BeforeToolCallEvent``-like object
        (``.tool_use["name"]``, ``.tool_use["input"]``, ``.cancel_tool``) or
        explicit ``(tool_name, tool_input)`` arguments.
        """
        self._ensure_session_started()
        tool_name, resolved_input, event = _extract_tool_use(event_or_name, tool_input)

        eval_context: Dict[str, Any] = dict(context) if context else {}
        eval_context.update(
            {
                "tool": tool_name,
                "tool_name": tool_name,
                "tool_input": resolved_input,
                "arguments": resolved_input,
            }
        )

        result = self._evaluate(
            "tool.call",
            tool_name=tool_name,
            user_id=user_id,
            context=eval_context,
        )

        if _is_approval_required(result):
            if self.poll_approval:
                return self._wait_for_approval(result, tool_name=tool_name, event=event)
            reason = result.reason or "Human approval required"
            return self._handle_denial(
                tool_name=tool_name,
                reason=reason,
                result=result,
                event=event,
            )

        if _is_denied(result):
            reason = result.reason or "Policy denied tool call"
            return self._handle_denial(
                tool_name=tool_name,
                reason=reason,
                result=result,
                event=event,
            )

        return result

    def after_tool_call(
        self,
        event_or_name: Any,
        output: Any = None,
        *,
        error: Optional[Any] = None,
        user_id: Optional[str] = None,
    ) -> Optional[EvaluateResult]:
        """
        Record tool execution/error metrics after a Strands tool runs and
        optionally evaluate ``action="tool.output"`` when ``check_output=True``.
        """
        self._ensure_session_started()
        tool_name, _, event = _extract_tool_use(event_or_name, None)

        resolved_output = output
        resolved_error = error
        if event is not None:
            if resolved_output is None:
                resolved_output = getattr(event, "result", None)
            if resolved_error is None:
                resolved_error = getattr(event, "exception", None)
            if resolved_error is None:
                resolved_error = getattr(event, "error", None)

        self._turns += 1
        self._tool_calls.append(tool_name)
        if resolved_error is not None:
            self._tool_errors += 1
            self._errors.append(f"tool:{tool_name}: {resolved_error}")
            return None

        if not self.check_output:
            return None

        eval_context: Dict[str, Any] = {
            "tool": tool_name,
            "tool_name": tool_name,
            "output": resolved_output,
        }
        result = self._evaluate(
            "tool.output",
            tool_name=tool_name,
            user_id=user_id,
            context=eval_context,
        )
        if _is_denied(result):
            reason = result.reason or "Policy denied tool output"
            return self._handle_denial(
                tool_name=tool_name,
                reason=reason,
                result=result,
                event=event,
            )
        return result

    def on_agent_complete(
        self,
        task_id: str,
        *,
        status: str = "completed",
        cost_usd: float = 0.0,
        max_turns: Optional[int] = None,
        max_cost_usd: Optional[float] = None,
        must_call_tools: Optional[List[str]] = None,
        must_not_error: bool = False,
    ) -> AssertionResult:
        """
        Submit deterministic functional assertions via ``client.assert_outcome(...)``
        using observed turns, tool calls, tool errors, and duration, then reset
        session counters.
        """
        duration_ms = (
            int((time.monotonic() - self._session_start) * 1000)
            if self._session_start is not None
            else 0
        )
        turns = self._turns
        tool_calls = list(self._tool_calls)
        tool_errors = self._tool_errors
        errors = list(self._errors)

        contract = _build_contract(
            max_turns=max_turns,
            max_cost_usd=max_cost_usd,
            must_call_tools=must_call_tools,
            must_not_error=must_not_error,
        )

        try:
            if self.emit_events:
                emit_fn = getattr(self.client, "emit", None)
                if callable(emit_fn):
                    try:
                        emit_fn(
                            "strands.session_complete",
                            {
                                "task_id": task_id,
                                "status": status,
                                "turns": turns,
                                "tool_calls": tool_calls,
                                "tool_errors": tool_errors,
                                "duration_ms": duration_ms,
                                "cost_usd": cost_usd,
                            },
                            category="telemetry",
                            user_id=self.user_id,
                        )
                    except Exception as emit_exc:
                        logger.debug("Failed to emit strands.session_complete: %s", emit_exc)

            return self.client.assert_outcome(
                status=status,
                contract=contract,
                turns=turns,
                cost_usd=cost_usd,
                tools_called=tool_calls,
                errors=errors if errors else None,
                task_id=task_id,
                session_id=self.session_id,
                user_id=self.user_id,
            )
        finally:
            self.reset()
