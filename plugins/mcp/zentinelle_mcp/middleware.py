"""
Zentinelle governance middleware for Model Context Protocol (MCP) tools.
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import inspect
import json
import logging
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence, TypeVar

from zentinelle.types import ApprovalStatus, EvaluateResult

logger = logging.getLogger(__name__)

AGENT_TYPE = "mcp"

F = TypeVar("F", bound=Callable[..., Any])


class MCPPolicyDeniedError(Exception):
    """Raised when an MCP tool call or output is denied by Zentinelle policy."""

    def __init__(
        self,
        message: str,
        *,
        tool_name: str = "",
        server_name: str = "",
        reason: Optional[str] = None,
        result: Optional[EvaluateResult] = None,
        approval_status: Optional[ApprovalStatus] = None,
    ) -> None:
        super().__init__(message)
        self.tool_name = tool_name
        self.server_name = server_name
        self.reason = reason or message
        self.result = result
        self.approval_status = approval_status


class MCPManifestDriftError(Exception):
    """Raised when a pinned MCP server's tools/list manifest digest changes."""

    def __init__(
        self,
        server_name: str,
        old_digest: str,
        new_digest: str,
    ) -> None:
        message = (
            f"MCP tools manifest drift detected for server '{server_name}': "
            f"pinned={old_digest}, current={new_digest}"
        )
        super().__init__(message)
        self.server_name = server_name
        self.old_digest = old_digest
        self.new_digest = new_digest


@dataclass
class ManifestVerificationResult:
    """Result of verifying an MCP server's tools/list manifest."""

    server_name: str
    digest: str
    manifest_changed: bool
    old_digest: Optional[str] = None
    new_digest: str = ""
    tool_count: int = 0


def _normalize_tool_entry(tool: Any) -> Dict[str, Any]:
    """Convert an MCP tool dict or duck-typed Tool object into a canonical dict."""
    if isinstance(tool, dict):
        return dict(tool)

    model_dump = getattr(tool, "model_dump", None)
    if callable(model_dump):
        dumped = model_dump(by_alias=True, exclude_none=True)
        if isinstance(dumped, dict):
            return dumped

    to_dict = getattr(tool, "to_dict", None)
    if callable(to_dict):
        dumped = to_dict()
        if isinstance(dumped, dict):
            return dumped

    entry: Dict[str, Any] = {
        "name": getattr(tool, "name", ""),
    }
    description = getattr(tool, "description", None)
    if description is not None:
        entry["description"] = description

    input_schema = getattr(tool, "inputSchema", None)
    if input_schema is None:
        input_schema = getattr(tool, "input_schema", None)
    if input_schema is not None:
        entry["inputSchema"] = input_schema

    return entry


def compute_manifest_digest(tools: Sequence[Any]) -> str:
    """
    Compute canonicalized SHA-256 hex digest of an MCP ``tools/list`` manifest.

    Tools are normalized to dicts, sorted ascending by ``name``, and serialized
    with sorted keys and compact separators so semantically identical manifests
    always produce the same digest regardless of server ordering.
    """
    normalized = [_normalize_tool_entry(tool) for tool in tools]
    normalized.sort(key=lambda item: str(item.get("name", "")))
    canonical_json = json.dumps(
        normalized,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        default=str,
    )
    return hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()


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


def _is_approval_required(result: EvaluateResult) -> bool:
    """Return True if the evaluation result requires human approval."""
    if getattr(result, "action", None) == "require_approval":
        return True
    req_fn = getattr(result, "require_human_approval", None)
    if callable(req_fn) and not getattr(result, "allowed", False):
        return bool(req_fn())
    return False


def _is_denied(result: EvaluateResult) -> bool:
    """Return True if the evaluation result blocks/denies the action."""
    return (not getattr(result, "allowed", False)) or getattr(result, "action", None) == "block"


class ZentinelleMCPMiddleware:
    """
    Governance middleware for Model Context Protocol (MCP) tool invocations.

    Works with any duck-typed Zentinelle client exposing ``evaluate(...)`` and
    (optionally) ``poll_approval(...)`` and ``emit(...)``.
    """

    def __init__(
        self,
        client: Any,
        *,
        poll_approval: bool = False,
        approval_poll_interval: float = 1.0,
        approval_timeout: float = 300.0,
        strict_digest_pin: bool = False,
        check_output: bool = False,
        fail_open: bool = False,
        default_user_id: Optional[str] = None,
    ) -> None:
        self.client = client
        self.poll_approval = poll_approval
        self.approval_poll_interval = approval_poll_interval
        self.approval_timeout = approval_timeout
        self.strict_digest_pin = strict_digest_pin
        self.check_output = check_output
        self.fail_open = fail_open
        self.default_user_id = default_user_id

        self._pinned_digests: Dict[str, str] = {}
        self._digest_lock = threading.Lock()

    def get_pinned_digest(self, server_name: str) -> Optional[str]:
        """Return the currently pinned manifest digest for ``server_name``, if any."""
        with self._digest_lock:
            return self._pinned_digests.get(server_name)

    def _build_tool_context(
        self,
        tool_name: str,
        arguments: Optional[Dict[str, Any]],
        server_name: str,
        context: Optional[Dict[str, Any]],
    ) -> Dict[str, Any]:
        eval_context: Dict[str, Any] = dict(context) if context else {}
        eval_context.update(
            {
                "tool": tool_name,
                "tool_name": tool_name,
                "arguments": dict(arguments) if arguments else {},
                "server_name": server_name,
            }
        )
        pinned = self.get_pinned_digest(server_name)
        if pinned:
            eval_context.setdefault("manifest_digest", pinned)
        return eval_context

    def _evaluate_sync(
        self,
        action: str,
        *,
        tool_name: str,
        server_name: str,
        user_id: Optional[str],
        context: Dict[str, Any],
    ) -> EvaluateResult:
        try:
            return self.client.evaluate(
                action=action,
                user_id=user_id if user_id is not None else self.default_user_id,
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
            raise MCPPolicyDeniedError(
                f"Policy evaluation failed for MCP tool '{tool_name}': {exc}",
                tool_name=tool_name,
                server_name=server_name,
                reason=str(exc),
            ) from exc

    def _wait_for_approval_sync(
        self,
        result: EvaluateResult,
        *,
        tool_name: str,
        server_name: str,
    ) -> EvaluateResult:
        request_id = getattr(result, "approval_request_id", None)
        if not request_id:
            raise MCPPolicyDeniedError(
                f"MCP tool '{tool_name}' requires approval but no approval_request_id was returned",
                tool_name=tool_name,
                server_name=server_name,
                reason=result.reason or "require_approval",
                result=result,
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
                raise MCPPolicyDeniedError(
                    f"Approval for MCP tool '{tool_name}' was not granted: {reason}",
                    tool_name=tool_name,
                    server_name=server_name,
                    reason=reason,
                    result=result,
                    approval_status=status,
                )

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise MCPPolicyDeniedError(
                    f"Timed out waiting for approval of MCP tool '{tool_name}' (request_id={request_id})",
                    tool_name=tool_name,
                    server_name=server_name,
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
        server_name: str,
    ) -> EvaluateResult:
        request_id = getattr(result, "approval_request_id", None)
        if not request_id:
            raise MCPPolicyDeniedError(
                f"MCP tool '{tool_name}' requires approval but no approval_request_id was returned",
                tool_name=tool_name,
                server_name=server_name,
                reason=result.reason or "require_approval",
                result=result,
            )

        deadline = time.monotonic() + self.approval_timeout
        last_status: Optional[ApprovalStatus] = None
        while True:
            status = await asyncio.to_thread(self.client.poll_approval, request_id)
            last_status = status
            if getattr(status, "is_approved", False) or getattr(status, "status", None) == "approved":
                return result

            is_pending = getattr(status, "is_pending", None)
            if is_pending is None:
                is_pending = getattr(status, "status", None) == "pending"

            if not is_pending:
                reason = getattr(status, "reason", None) or f"approval {getattr(status, 'status', 'denied')}"
                raise MCPPolicyDeniedError(
                    f"Approval for MCP tool '{tool_name}' was not granted: {reason}",
                    tool_name=tool_name,
                    server_name=server_name,
                    reason=reason,
                    result=result,
                    approval_status=status,
                )

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise MCPPolicyDeniedError(
                    f"Timed out waiting for approval of MCP tool '{tool_name}' (request_id={request_id})",
                    tool_name=tool_name,
                    server_name=server_name,
                    reason="approval_timeout",
                    result=result,
                    approval_status=last_status,
                )
            await asyncio.sleep(min(self.approval_poll_interval, remaining))

    def before_tool_call(
        self,
        tool_name: str,
        arguments: Optional[Dict[str, Any]] = None,
        server_name: str = "",
        user_id: Optional[str] = None,
        context: Optional[Dict[str, Any]] = None,
    ) -> EvaluateResult:
        """
        Evaluate ``action="mcp.tool_call"`` before invoking an MCP tool.

        If ``result.action == "require_approval"`` and ``poll_approval=True``,
        polls ``client.poll_approval`` until approved, denied, or timed out.
        Raises ``MCPPolicyDeniedError`` on deny, block, or unapproved request.
        """
        eval_context = self._build_tool_context(tool_name, arguments, server_name, context)
        result = self._evaluate_sync(
            "mcp.tool_call",
            tool_name=tool_name,
            server_name=server_name,
            user_id=user_id,
            context=eval_context,
        )

        if _is_approval_required(result):
            if self.poll_approval:
                return self._wait_for_approval_sync(
                    result,
                    tool_name=tool_name,
                    server_name=server_name,
                )
            reason = result.reason or "Human approval required"
            raise MCPPolicyDeniedError(
                f"MCP tool '{tool_name}' requires approval: {reason}",
                tool_name=tool_name,
                server_name=server_name,
                reason=reason,
                result=result,
            )

        if _is_denied(result):
            reason = result.reason or "Policy denied MCP tool call"
            raise MCPPolicyDeniedError(
                f"MCP tool '{tool_name}' denied by policy: {reason}",
                tool_name=tool_name,
                server_name=server_name,
                reason=reason,
                result=result,
            )

        return result

    async def abefore_tool_call(
        self,
        tool_name: str,
        arguments: Optional[Dict[str, Any]] = None,
        server_name: str = "",
        user_id: Optional[str] = None,
        context: Optional[Dict[str, Any]] = None,
    ) -> EvaluateResult:
        """Async version of :meth:`before_tool_call`."""
        eval_context = self._build_tool_context(tool_name, arguments, server_name, context)
        result = await asyncio.to_thread(
            self._evaluate_sync,
            "mcp.tool_call",
            tool_name=tool_name,
            server_name=server_name,
            user_id=user_id,
            context=eval_context,
        )

        if _is_approval_required(result):
            if self.poll_approval:
                return await self._wait_for_approval_async(
                    result,
                    tool_name=tool_name,
                    server_name=server_name,
                )
            reason = result.reason or "Human approval required"
            raise MCPPolicyDeniedError(
                f"MCP tool '{tool_name}' requires approval: {reason}",
                tool_name=tool_name,
                server_name=server_name,
                reason=reason,
                result=result,
            )

        if _is_denied(result):
            reason = result.reason or "Policy denied MCP tool call"
            raise MCPPolicyDeniedError(
                f"MCP tool '{tool_name}' denied by policy: {reason}",
                tool_name=tool_name,
                server_name=server_name,
                reason=reason,
                result=result,
            )

        return result

    def verify_tools_manifest(
        self,
        server_name: str,
        tools: Sequence[Any],
    ) -> ManifestVerificationResult:
        """
        Compute and verify the canonical SHA-256 digest of a server's ``tools/list`` manifest.

        Pins the digest on first observation for ``server_name``. On subsequent
        calls, flags drift (``manifest_changed=True``, ``old_digest``, ``new_digest``),
        logs a warning, emits a best-effort alert event if ``client.emit`` is available,
        and raises :class:`MCPManifestDriftError` when ``strict_digest_pin=True``.
        """
        digest = compute_manifest_digest(tools)
        tool_count = len(tools)

        with self._digest_lock:
            old_digest = self._pinned_digests.get(server_name)
            if old_digest is None:
                self._pinned_digests[server_name] = digest
                return ManifestVerificationResult(
                    server_name=server_name,
                    digest=digest,
                    manifest_changed=False,
                    old_digest=None,
                    new_digest=digest,
                    tool_count=tool_count,
                )

            if old_digest == digest:
                return ManifestVerificationResult(
                    server_name=server_name,
                    digest=digest,
                    manifest_changed=False,
                    old_digest=old_digest,
                    new_digest=digest,
                    tool_count=tool_count,
                )

            if not self.strict_digest_pin:
                self._pinned_digests[server_name] = digest

        logger.warning(
            "MCP manifest drift detected for server '%s': old_digest=%s new_digest=%s",
            server_name,
            old_digest,
            digest,
        )

        emit_fn = getattr(self.client, "emit", None)
        if callable(emit_fn):
            try:
                emit_fn(
                    "mcp.manifest_drift",
                    {
                        "server_name": server_name,
                        "old_digest": old_digest,
                        "new_digest": digest,
                        "tool_count": tool_count,
                    },
                    category="alert",
                )
            except Exception as exc:
                logger.debug("Failed to emit mcp.manifest_drift event: %s", exc)

        if self.strict_digest_pin:
            raise MCPManifestDriftError(server_name, old_digest, digest)

        return ManifestVerificationResult(
            server_name=server_name,
            digest=digest,
            manifest_changed=True,
            old_digest=old_digest,
            new_digest=digest,
            tool_count=tool_count,
        )

    def after_tool_call(
        self,
        tool_name: str,
        output: Any,
        server_name: str = "",
        user_id: Optional[str] = None,
        context: Optional[Dict[str, Any]] = None,
    ) -> Optional[EvaluateResult]:
        """
        Evaluate ``action="mcp.tool_output"`` after an MCP tool executes when
        ``check_output=True``. Returns ``None`` when output checking is disabled.
        """
        if not self.check_output:
            return None

        eval_context: Dict[str, Any] = dict(context) if context else {}
        eval_context.update(
            {
                "tool": tool_name,
                "tool_name": tool_name,
                "server_name": server_name,
                "output": output,
            }
        )
        result = self._evaluate_sync(
            "mcp.tool_output",
            tool_name=tool_name,
            server_name=server_name,
            user_id=user_id,
            context=eval_context,
        )
        if _is_denied(result):
            reason = result.reason or "Policy denied MCP tool output"
            raise MCPPolicyDeniedError(
                f"Output from MCP tool '{tool_name}' denied by policy: {reason}",
                tool_name=tool_name,
                server_name=server_name,
                reason=reason,
                result=result,
            )
        return result

    async def aafter_tool_call(
        self,
        tool_name: str,
        output: Any,
        server_name: str = "",
        user_id: Optional[str] = None,
        context: Optional[Dict[str, Any]] = None,
    ) -> Optional[EvaluateResult]:
        """Async version of :meth:`after_tool_call`."""
        if not self.check_output:
            return None

        eval_context: Dict[str, Any] = dict(context) if context else {}
        eval_context.update(
            {
                "tool": tool_name,
                "tool_name": tool_name,
                "server_name": server_name,
                "output": output,
            }
        )
        result = await asyncio.to_thread(
            self._evaluate_sync,
            "mcp.tool_output",
            tool_name=tool_name,
            server_name=server_name,
            user_id=user_id,
            context=eval_context,
        )
        if _is_denied(result):
            reason = result.reason or "Policy denied MCP tool output"
            raise MCPPolicyDeniedError(
                f"Output from MCP tool '{tool_name}' denied by policy: {reason}",
                tool_name=tool_name,
                server_name=server_name,
                reason=reason,
                result=result,
            )
        return result

    def wrap_tool(
        self,
        fn: Optional[F] = None,
        *,
        tool_name: Optional[str] = None,
        server_name: str = "",
        user_id: Optional[str] = None,
    ) -> Any:
        """
        Decorator that governs a sync or async MCP tool function with
        ``before_tool_call`` and ``after_tool_call``.

        Supports both ``@middleware.wrap_tool`` and
        ``@middleware.wrap_tool(tool_name="...", server_name="...")`` as well as
        direct invocation ``middleware.wrap_tool(fn, tool_name="...")``.
        """

        def decorator(func: F) -> F:
            resolved_name = tool_name or getattr(func, "__name__", "unknown_tool")

            if inspect.iscoroutinefunction(func):

                @functools.wraps(func)
                async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
                    call_args = _extract_call_arguments(func, args, kwargs)
                    await self.abefore_tool_call(
                        resolved_name,
                        call_args,
                        server_name=server_name,
                        user_id=user_id,
                    )
                    output = await func(*args, **kwargs)
                    await self.aafter_tool_call(
                        resolved_name,
                        output,
                        server_name=server_name,
                        user_id=user_id,
                    )
                    return output

                return async_wrapper  # type: ignore[return-value]

            @functools.wraps(func)
            def sync_wrapper(*args: Any, **kwargs: Any) -> Any:
                call_args = _extract_call_arguments(func, args, kwargs)
                self.before_tool_call(
                    resolved_name,
                    call_args,
                    server_name=server_name,
                    user_id=user_id,
                )
                output = func(*args, **kwargs)
                self.after_tool_call(
                    resolved_name,
                    output,
                    server_name=server_name,
                    user_id=user_id,
                )
                return output

            return sync_wrapper  # type: ignore[return-value]

        if fn is not None:
            return decorator(fn)
        return decorator
