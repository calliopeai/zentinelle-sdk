"""
Type definitions for Zentinelle SDK.
"""
from dataclasses import dataclass, field
from typing import List, Dict, Any, Optional
from datetime import datetime
from enum import Enum


class PolicyType(str, Enum):
    """Standard policy types."""
    RATE_LIMIT = 'rate_limit'
    COST_LIMIT = 'cost_limit'
    PII_FILTER = 'pii_filter'
    PROMPT_INJECTION = 'prompt_injection'
    SYSTEM_PROMPT = 'system_prompt'
    MODEL_RESTRICTION = 'model_restriction'
    HUMAN_OVERSIGHT = 'human_oversight'
    AGENT_CAPABILITY = 'agent_capability'
    AGENT_MEMORY = 'agent_memory'
    DATA_RETENTION = 'data_retention'
    AUDIT_LOG = 'audit_log'


class Enforcement(str, Enum):
    """Policy enforcement levels."""
    ENFORCE = 'enforce'
    WARN = 'warn'
    LOG = 'log'
    DISABLED = 'disabled'


class EventCategory(str, Enum):
    """Event categories for telemetry."""
    TELEMETRY = 'telemetry'
    AUDIT = 'audit'
    ALERT = 'alert'
    COMPLIANCE = 'compliance'


class Decision(str, Enum):
    """Policy evaluation decision."""
    ALLOW = 'allow'
    DENY = 'deny'
    ASK = 'ask'
    PENDING_APPROVAL = 'pending_approval'


class PolicyAction(str, Enum):
    """Unified 7-action policy enforcement model."""
    LOG = 'log'
    ALERT = 'alert'
    WARN = 'warn'
    STEER = 'steer'
    REDACT = 'redact'
    REQUIRE_APPROVAL = 'require_approval'
    BLOCK = 'block'


def _extract_int(obj: Any, attr: str) -> Optional[int]:
    """Safely extract an integer from an object attribute or dict key."""
    if obj is None:
        return None
    val = obj.get(attr) if isinstance(obj, dict) else getattr(obj, attr, None)
    if isinstance(val, int) and not isinstance(val, bool):
        return val
    return None


@dataclass
class PolicyConfig:
    """A policy configuration returned from Zentinelle."""
    id: str
    name: str
    type: str
    enforcement: str
    config: Dict[str, Any]
    priority: int = 100

    def is_enforced(self) -> bool:
        """Check if policy is actively enforced."""
        return self.enforcement == Enforcement.ENFORCE.value


@dataclass
class EvaluateResult:
    """Result from policy evaluation."""
    allowed: bool
    reason: Optional[str] = None
    policies_evaluated: List[Dict[str, Any]] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    context: Dict[str, Any] = field(default_factory=dict)
    fail_open: bool = False
    decision: Optional[str] = None
    action: Optional[str] = None
    block_level: Optional[str] = None
    approval_request_id: Optional[str] = None
    approval: Optional[Dict[str, Any]] = None
    enforcement: Optional[Dict[str, Any]] = None

    def is_fail_open(self) -> bool:
        """Check if this result was returned due to fail-open mode (service unavailable)."""
        return self.fail_open

    def require_human_approval(self) -> bool:
        """Check if human approval is required."""
        return bool(
            self.context.get('require_human_approval', False)
            or self.decision in ('ask', 'pending_approval')
            or self.action == 'require_approval'
            or self.approval_request_id
        )

    @property
    def blocked_policies(self) -> List[str]:
        """Get list of policies that blocked this action."""
        return [
            p['name'] for p in self.policies_evaluated
            if not p.get('passed', True)
        ]


@dataclass
class ApprovalStatus:
    """Status of a held AHP approval request."""
    request_id: str
    status: str
    expires_at: Optional[str] = None
    approval_token: Optional[str] = None
    approval_expires_at: Optional[str] = None
    reason: Optional[str] = None

    @property
    def is_approved(self) -> bool:
        """Check if the approval request was approved."""
        return self.status == 'approved'

    @property
    def is_pending(self) -> bool:
        """Check if the approval request is still pending."""
        return self.status == 'pending'


@dataclass
class AssertionResult:
    """Result from functional contract assertion evaluation."""
    event_id: str
    agent_id: str
    status: str
    passed: bool
    evaluated: int = 0
    passed_count: int = 0
    failed_count: int = 0
    results: List[Dict[str, Any]] = field(default_factory=list)
    assertions: Dict[str, Any] = field(default_factory=dict)


@dataclass
class RegisterResult:
    """Result from agent registration."""
    agent_id: str
    api_key: str  # Only available on initial registration
    config: Dict[str, Any]
    policies: List[PolicyConfig]


@dataclass
class ConfigResult:
    """Result from config fetch."""
    agent_id: str
    config: Dict[str, Any]
    policies: List[PolicyConfig]
    updated_at: datetime


@dataclass
class SecretsResult:
    """Result from secrets fetch."""
    secrets: Dict[str, str]
    providers: Dict[str, Any]
    expires_at: datetime


@dataclass
class EventsResult:
    """Result from events submission."""
    accepted: int
    batch_id: str


@dataclass
class HeartbeatResult:
    """Result from heartbeat."""
    acknowledged: bool
    config_changed: bool = False
    next_heartbeat_seconds: int = 60


@dataclass
class ModelUsage:
    """Model usage tracking for cost policies."""
    provider: str
    model: str
    input_tokens: int
    output_tokens: int
    estimated_cost: float = 0.0
    cache_read_tokens: Optional[int] = None
    cache_write_tokens: Optional[int] = None
    reasoning_tokens: Optional[int] = None

    @classmethod
    def from_openai(cls, response) -> 'ModelUsage':
        """Create from OpenAI response object."""
        usage = response.usage
        prompt_details = (
            usage.get('prompt_tokens_details')
            if isinstance(usage, dict)
            else getattr(usage, 'prompt_tokens_details', None)
        )
        completion_details = (
            usage.get('completion_tokens_details')
            if isinstance(usage, dict)
            else getattr(usage, 'completion_tokens_details', None)
        )
        return cls(
            provider='openai',
            model=response.model,
            input_tokens=usage.prompt_tokens,
            output_tokens=usage.completion_tokens,
            cache_read_tokens=_extract_int(prompt_details, 'cached_tokens'),
            reasoning_tokens=_extract_int(completion_details, 'reasoning_tokens'),
        )

    @classmethod
    def from_anthropic(cls, response) -> 'ModelUsage':
        """Create from Anthropic response object."""
        usage = response.usage
        return cls(
            provider='anthropic',
            model=response.model,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cache_read_tokens=_extract_int(usage, 'cache_read_input_tokens'),
            cache_write_tokens=_extract_int(usage, 'cache_creation_input_tokens'),
        )
