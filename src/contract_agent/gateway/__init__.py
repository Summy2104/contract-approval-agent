"""Controlled server / MCP trust boundary exports."""

from contract_agent.gateway.auth import (
    FORBIDDEN_IDENTITY_KEYS,
    AuthenticatedActor,
    AuthenticationError,
    AuthorizationError,
    Role,
    SessionTokenAuthenticator,
    ToolInputRejectedError,
)
from contract_agent.gateway.mcp_tools import (
    MCP_TOOL_SPECS,
    MCPToolRegistry,
    MCPToolSpec,
    build_fastmcp_server,
)
from contract_agent.gateway.service import (
    HIGH_RISK_IDEMPOTENCY_REQUIRED,
    RBAC_POLICY,
    ControlledGateway,
)

__all__ = [
    "AuthenticatedActor",
    "AuthenticationError",
    "AuthorizationError",
    "ControlledGateway",
    "FORBIDDEN_IDENTITY_KEYS",
    "HIGH_RISK_IDEMPOTENCY_REQUIRED",
    "MCPToolRegistry",
    "MCPToolSpec",
    "MCP_TOOL_SPECS",
    "RBAC_POLICY",
    "Role",
    "SessionTokenAuthenticator",
    "ToolInputRejectedError",
    "build_fastmcp_server",
]
