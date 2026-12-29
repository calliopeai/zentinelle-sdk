"""
Zentinelle AWS Strands Agents Governance Plugin.

agent_type: ``strands``
"""

from .hooks import (
    AGENT_TYPE,
    StrandsPolicyDeniedError,
    ZentinelleStrandsHook,
)

__version__ = "0.1.0"

__all__ = [
    "AGENT_TYPE",
    "StrandsPolicyDeniedError",
    "ZentinelleStrandsHook",
]
