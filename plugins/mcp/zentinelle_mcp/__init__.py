"""
Zentinelle MCP Governance Middleware.

agent_type: ``mcp``
"""

from .middleware import (
    AGENT_TYPE,
    MCPManifestDriftError,
    MCPPolicyDeniedError,
    ManifestVerificationResult,
    ZentinelleMCPMiddleware,
    compute_manifest_digest,
)

__version__ = "0.1.0"

__all__ = [
    "AGENT_TYPE",
    "MCPManifestDriftError",
    "MCPPolicyDeniedError",
    "ManifestVerificationResult",
    "ZentinelleMCPMiddleware",
    "compute_manifest_digest",
]
