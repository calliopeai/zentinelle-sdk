"""
Zentinelle Anthropic Agent SDK Governance Plugin.

agent_type: ``anthropic_agents``
"""

from .hooks import (
    AGENT_TYPE,
    AnthropicAgentPolicyDeniedError,
    ZentinelleAnthropicAgentGuard,
)

__version__ = "0.1.0"

__all__ = [
    "AGENT_TYPE",
    "AnthropicAgentPolicyDeniedError",
    "ZentinelleAnthropicAgentGuard",
]
