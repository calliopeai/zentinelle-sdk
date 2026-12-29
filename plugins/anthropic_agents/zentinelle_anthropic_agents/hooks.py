"""
Zentinelle governance hooks and functional contract assertions for the Anthropic Agent SDK.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from zentinelle.types import ApprovalStatus, AssertionResult, EvaluateResult

logger = logging.getLogger(__name__)

AGENT_TYPE = "anthropic_agents"


class AnthropicAgentPolicyDeniedError(Exception):
    """Raised when an Anthropic Agent SDK tool call or output is denied by policy."""

    def __init__(
        self,
        message: str,
        *,
        tool_name: str = "",
        tool_use_id: Optional[str] = None,
        reason: Optional[str] = None,
        result: Optional[EvaluateResult] = None,
        approval_status: Optional[ApprovalStatus] = None,
    ) -> None:
        super().__init__(message)
        self.tool_name = tool_name
        self.tool_use_id = tool_use_id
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


def _extract_hook_fields(hook_input: Any) -> Tuple[str, Dict[str, Any]]:
    """Extract ``(tool_name, tool_input)`` from an Anthropic Agent SDK hook payload."""
    if isinstance(hook_input, dict):
        tool_name = str(hook_input.get("tool_name", ""))
        raw_input = hook_input.get("tool_input")
        if isinstance(raw_input, dict):
            tool_input = dict(raw_input)
        elif raw_input is None:
            tool_input = {}
        else:
            tool_input = {"input": raw_input}
        return tool_name, tool_input

    tool_name = str(getattr(hook_input, "tool_name", ""))
    raw_input = getattr(hook_input, "tool_input", None)
    if isinstance(raw_input, dict):
        tool_input = dict(raw_input)
    elif raw_input is None:
        tool_input = {}
    else:
        tool_input = {"input": raw_input}
    return tool_name, tool_input


def _extract_post_fields(hook_input: Any) -> Tuple[str, Any, Optional[Any]]:
    """Extract ``(tool_name, output, error)`` from a PostToolUse hook payload."""
    if isinstance(hook_input, dict):
        tool_name = str(hook_input.get("tool_name", ""))
        output = hook_input.get("tool_response", hook_input.get("output"))
        error = hook_input.get("error")
        if error is None and hook_input.get("is_error"):
            error = output if output is not None else "tool_error"
        return tool_name, output, error

    tool_name = str(getattr(hook_input, "tool_name", ""))
    output = getattr(hook_input, "tool_response", getattr(hook_input, "output", None))
    error = getattr(hook_input, "error", None)
    if error is None and getattr(hook_input, "is_error", False):
        error = output if output is not None else "tool_error"
    return tool_name, output, error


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


class ZentinelleAnthropicAgentGuard:
    """
    Governance hook guard for the Anthropic Agent SDK.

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

    def _resolve_user_id(self, context: Any) -> Optional[str]:
        if isinstance(context, dict) and context.get("user_id") is not None:
            return str(context["user_id"])
        ctx_user = getattr(context, "user_id", None)
        if ctx_user is not None:
            return str(ctx_user)
        return self.user_id

    def _build_eval_context(
        self,
        *,
        base: Dict[str, Any],
        tool_use_id: Optional[str],
        context: Any,
    ) -> Dict[str, Any]:
        eval_context: Dict[str, Any] = dict(context) if isinstance(context, dict) else {}
        eval_context.update(base)
        if tool_use_id is not None:
            eval_context["tool_use_id"] = tool_use_id
        return eval_context

    def _evaluate_sync(
        self,
        action: str,
        *,
        tool_name: str,
        user_id: Optional[str],
        context: Dict[str, Any],
    ) -> EvaluateResult:
        try:
            return self.client.evaluate(
                action=action,
                user_id=user_id,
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

    def _deny(
        self,
        *,
        tool_name: str,
        tool_use_id: Optional[str],
        reason: str,
        result: EvaluateResult,
        approval_status: Optional[ApprovalStatus] = None,
    ) -> Dict[str, Any]:
        if self.raise_on_deny:
            raise AnthropicAgentPolicyDeniedError(
                f"Anthropic Agent tool '{tool_name}' denied by policy: {reason}",
                tool_name=tool_name,
                tool_use_id=tool_use_id,
                reason=reason,
                result=result,
                approval_status=approval_status,
            )
        return {"decision": "block", "reason": reason}

    def _wait_for_approval_sync(
        self,
        result: EvaluateResult,
        *,
        tool_name: str,
        tool_use_id: Optional[str],
    ) -> Dict[str, Any]:
        request_id = getattr(result, "approval_request_id", None)
        if not request_id:
            reason = result.reason or "Human approval required (missing approval_request_id)"
            return self._deny(
                tool_name=tool_name,
                tool_use_id=tool_use_id,
                reason=reason,
                result=result,
            )

        deadline = time.monotonic() + self.approval_timeout
        last_status: Optional[ApprovalStatus] = None
        while True:
            status = self.client.poll_approval(request_id)
            last_status = status
            if getattr(status, "is_approved", False) or getattr(status, "status", None) == "approved":
                return {"decision": "allow"}

            is_pending = getattr(status, "is_pending", None)
            if is_pending is None:
                is_pending = getattr(status, "status", None) == "pending"

            if not is_pending:
                reason = getattr(status, "reason", None) or f"approval {getattr(status, 'status', 'denied')}"
                return self._deny(
                    tool_name=tool_name,
                    tool_use_id=tool_use_id,
                    reason=reason,
                    result=result,
                    approval_status=status,
                )

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return self._deny(
                    tool_name=tool_name,
                    tool_use_id=tool_use_id,
                    reason="approval_timeout",
                    result=result,
                    approval_status=last_status,
                )
            time.sleep(min(self.approval_poll_interval, remaining))

    async def _wait_for_approval_async(
        self,
        result: EvaluateResult,
        *,
        tool_name: str,
        tool_use_id: Optional[str],
    ) -> Dict[str, Any]:
        request_id = getattr(result, "approval_request_id", None)
        if not request_id:
            reason = result.reason or "Human approval required (missing approval_request_id)"
            return self._deny(
                tool_name=tool_name,
                tool_use_id=tool_use_id,
                reason=reason,
                result=result,
            )

        deadline = time.monotonic() + self.approval_timeout
        last_status: Optional[ApprovalStatus] = None
        while True:
            status = await asyncio.to_thread(self.client.poll_approval, request_id)
            last_status = status
            if getattr(status, "is_approved", False) or getattr(status, "status", None) == "approved":
                return {"decision": "allow"}

            is_pending = getattr(status, "is_pending", None)
            if is_pending is None:
                is_pending = getattr(status, "status", None) == "pending"

            if not is_pending:
                reason = getattr(status, "reason", None) or f"approval {getattr(status, 'status', 'denied')}"
                return self._deny(
                    tool_name=tool_name,
                    tool_use_id=tool_use_id,
                    reason=reason,
                    result=result,
                    approval_status=status,
                )

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return self._deny(
                    tool_name=tool_name,
                    tool_use_id=tool_use_id,
                    reason="approval_timeout",
                    result=result,
                    approval_status=last_status,
                )
            await asyncio.sleep(min(self.approval_poll_interval, remaining))

    def pre_tool_use(
        self,
        hook_input: Any,
        tool_use_id: Optional[str] = None,
        context: Any = None,
    ) -> Dict[str, Any]:
        """
        Synchronous ``PreToolUse`` hook evaluating ``action="tool.call"``.

        Returns ``{"decision": "allow"}`` or ``{"decision": "block", "reason": ...}``
        (or raises :class:`AnthropicAgentPolicyDeniedError` when ``raise_on_deny=True``).
        """
        self._ensure_session_started()
        tool_name, tool_input = _extract_hook_fields(hook_input)
        eval_context = self._build_eval_context(
            base={
                "tool": tool_name,
                "tool_name": tool_name,
                "tool_input": tool_input,
                "arguments": tool_input,
            },
            tool_use_id=tool_use_id,
            context=context,
        )
        result = self._evaluate_sync(
            "tool.call",
            tool_name=tool_name,
            user_id=self._resolve_user_id(context),
            context=eval_context,
        )

        if _is_approval_required(result):
            if self.poll_approval:
                return self._wait_for_approval_sync(
                    result,
                    tool_name=tool_name,
                    tool_use_id=tool_use_id,
                )
            reason = result.reason or "Human approval required"
            return self._deny(
                tool_name=tool_name,
                tool_use_id=tool_use_id,
                reason=reason,
                result=result,
            )

        if _is_denied(result):
            reason = result.reason or "Policy denied tool call"
            return self._deny(
                tool_name=tool_name,
                tool_use_id=tool_use_id,
                reason=reason,
                result=result,
            )

        return {"decision": "allow"}

    async def apre_tool_use(
        self,
        hook_input: Any,
        tool_use_id: Optional[str] = None,
        context: Any = None,
    ) -> Dict[str, Any]:
        """Async version of :meth:`pre_tool_use`."""
        self._ensure_session_started()
        tool_name, tool_input = _extract_hook_fields(hook_input)
        eval_context = self._build_eval_context(
            base={
                "tool": tool_name,
                "tool_name": tool_name,
                "tool_input": tool_input,
                "arguments": tool_input,
            },
            tool_use_id=tool_use_id,
            context=context,
        )
        result = await asyncio.to_thread(
            self._evaluate_sync,
            "tool.call",
            tool_name=tool_name,
            user_id=self._resolve_user_id(context),
            context=eval_context,
        )

        if _is_approval_required(result):
            if self.poll_approval:
                return await self._wait_for_approval_async(
                    result,
                    tool_name=tool_name,
                    tool_use_id=tool_use_id,
                )
            reason = result.reason or "Human approval required"
            return self._deny(
                tool_name=tool_name,
                tool_use_id=tool_use_id,
                reason=reason,
                result=result,
            )

        if _is_denied(result):
            reason = result.reason or "Policy denied tool call"
            return self._deny(
                tool_name=tool_name,
                tool_use_id=tool_use_id,
                reason=reason,
                result=result,
            )

        return {"decision": "allow"}

    def post_tool_use(
        self,
        hook_input: Any,
        tool_use_id: Optional[str] = None,
        context: Any = None,
    ) -> Dict[str, Any]:
        """
        Synchronous ``PostToolUse`` hook recording tool execution/error metrics
        and optionally evaluating ``action="tool.output"`` when ``check_output=True``.
        """
        self._ensure_session_started()
        tool_name, output, error = _extract_post_fields(hook_input)

        self._turns += 1
        self._tool_calls.append(tool_name)
        if error is not None:
            self._tool_errors += 1
            self._errors.append(f"tool:{tool_name}: {error}")
            return {"decision": "allow"}

        if not self.check_output:
            return {"decision": "allow"}

        eval_context = self._build_eval_context(
            base={
                "tool": tool_name,
                "tool_name": tool_name,
                "output": output,
            },
            tool_use_id=tool_use_id,
            context=context,
        )
        result = self._evaluate_sync(
            "tool.output",
            tool_name=tool_name,
            user_id=self._resolve_user_id(context),
            context=eval_context,
        )
        if _is_denied(result):
            reason = result.reason or "Policy denied tool output"
            return self._deny(
                tool_name=tool_name,
                tool_use_id=tool_use_id,
                reason=reason,
                result=result,
            )

        return {"decision": "allow"}

    async def apost_tool_use(
        self,
        hook_input: Any,
        tool_use_id: Optional[str] = None,
        context: Any = None,
    ) -> Dict[str, Any]:
        """Async version of :meth:`post_tool_use`."""
        self._ensure_session_started()
        tool_name, output, error = _extract_post_fields(hook_input)

        self._turns += 1
        self._tool_calls.append(tool_name)
        if error is not None:
            self._tool_errors += 1
            self._errors.append(f"tool:{tool_name}: {error}")
            return {"decision": "allow"}

        if not self.check_output:
            return {"decision": "allow"}

        eval_context = self._build_eval_context(
            base={
                "tool": tool_name,
                "tool_name": tool_name,
                "output": output,
            },
            tool_use_id=tool_use_id,
            context=context,
        )
        result = await asyncio.to_thread(
            self._evaluate_sync,
            "tool.output",
            tool_name=tool_name,
            user_id=self._resolve_user_id(context),
            context=eval_context,
        )
        if _is_denied(result):
            reason = result.reason or "Policy denied tool output"
            return self._deny(
                tool_name=tool_name,
                tool_use_id=tool_use_id,
                reason=reason,
                result=result,
            )

        return {"decision": "allow"}

    def finish_session(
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
        using observed session metrics, then reset session counters.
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
                            "anthropic_agents.session_complete",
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
                        logger.debug(
                            "Failed to emit anthropic_agents.session_complete: %s",
                            emit_exc,
                        )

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

    def as_hooks_dict(self) -> Dict[str, List[Callable[..., Any]]]:
        """Return a drop-in Anthropic Agent SDK hooks dictionary."""
        return {
            "PreToolUse": [self.apre_tool_use],
            "PostToolUse": [self.apost_tool_use],
        }
