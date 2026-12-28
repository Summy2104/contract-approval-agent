"""Authentication, RBAC roles, and trust-boundary exceptions for ControlledGateway."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from dataclasses import dataclass
from enum import Enum
from typing import Any

from contract_agent.domain.errors import ContractAgentError


class Role(str, Enum):
    """Server-enforced RBAC roles (never self-asserted by model/client payloads)."""

    AGENT_ASSISTANT = "AGENT_ASSISTANT"
    SUBMITTER = "SUBMITTER"
    LEGAL_REVIEWER = "LEGAL_REVIEWER"
    APPROVER = "APPROVER"
    OPS_ADMIN = "OPS_ADMIN"


FORBIDDEN_IDENTITY_KEYS: frozenset[str] = frozenset(
    {
        "actor_id",
        "role",
        "approved_by",
        "created_by",
        "updated_by",
        "tenant_id",
        "is_admin",
    }
)


class AuthenticationError(ContractAgentError):
    """Raised when a session token is missing, malformed, tampered, or expired."""


class AuthorizationError(ContractAgentError):
    """Raised when an authenticated actor's role lacks permission for an operation."""

    def __init__(self, actor_id: str, role: Role, action: str) -> None:
        self.actor_id = actor_id
        self.role = role
        self.action = action
        super().__init__(
            f"Access denied: actor '{actor_id}' with role '{role.value}' "
            f"is not authorized to execute '{action}'"
        )


class ToolInputRejectedError(ContractAgentError):
    """Raised when a client/LLM payload violates schema or attempts identity spoofing."""

    def __init__(self, tool_name: str, reason: str) -> None:
        self.tool_name = tool_name
        self.reason = reason
        super().__init__(f"Tool input rejected for '{tool_name}': {reason}")


@dataclass(frozen=True)
class AuthenticatedActor:
    """Verified server-side identity injected by the gateway into downstream calls."""

    actor_id: str
    role: Role
    tenant_id: str = "default"
    auth_method: str = "hmac_session_token"


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(encoded: str) -> bytes:
    pad = "=" * (-len(encoded) % 4)
    return base64.urlsafe_b64decode((encoded + pad).encode("ascii"))


class SessionTokenAuthenticator:
    """Stateless HMAC-SHA256 signed session token issuer and verifier (stdlib only)."""

    def __init__(self, secret: str) -> None:
        if not secret or len(secret) < 16:
            raise ValueError("Gateway HMAC secret must be at least 16 characters")
        self._secret = secret.encode("utf-8")

    def issue_token(
        self,
        *,
        actor_id: str,
        role: Role,
        tenant_id: str = "default",
        ttl_seconds: int = 3600,
    ) -> str:
        if not actor_id or not actor_id.strip():
            raise ValueError("actor_id must be non-empty")
        now = int(time.time())
        payload = {
            "sub": actor_id,
            "role": role.value,
            "tenant": tenant_id,
            "iat": now,
            "exp": now + int(ttl_seconds),
        }
        body = _b64url_encode(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        )
        sig = _b64url_encode(
            hmac.new(self._secret, body.encode("ascii"), hashlib.sha256).digest()
        )
        return f"{body}.{sig}"

    def verify_token(self, token: str) -> AuthenticatedActor:
        if not token or "." not in token:
            raise AuthenticationError("Malformed or missing session token")
        parts = token.split(".")
        if len(parts) != 2:
            raise AuthenticationError("Malformed session token structure")
        body, provided_sig = parts
        expected_sig = _b64url_encode(
            hmac.new(self._secret, body.encode("ascii"), hashlib.sha256).digest()
        )
        if not hmac.compare_digest(expected_sig, provided_sig):
            raise AuthenticationError("Invalid session token signature")
        try:
            payload: dict[str, Any] = json.loads(_b64url_decode(body).decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise AuthenticationError("Corrupted session token payload") from exc

        exp = int(payload.get("exp", 0))
        if int(time.time()) > exp:
            raise AuthenticationError("Session token has expired")

        try:
            role = Role(payload["role"])
            actor_id = str(payload["sub"])
            tenant_id = str(payload.get("tenant", "default"))
        except (KeyError, ValueError) as exc:
            raise AuthenticationError("Invalid identity claims in token") from exc

        return AuthenticatedActor(
            actor_id=actor_id,
            role=role,
            tenant_id=tenant_id,
            auth_method="hmac_session_token",
        )
