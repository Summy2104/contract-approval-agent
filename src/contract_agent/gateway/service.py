"""Controlled Server / MCP Trust Boundary Gateway (v0.2).

Enforces three non-negotiable security invariants:
1. Server-side identity injection: ``actor_id`` and ``role`` come ONLY from
   cryptographically verified session tokens, never from model/client parameters.
2. Anti-spoofing payload rejection: any tool payload containing forbidden identity
   keys (``actor_id``, ``role``, ``approved_by``, ``is_admin``, etc.) is rejected
   immediately and recorded in the security audit log.
3. RBAC + Idempotency gating: ``AGENT_ASSISTANT`` can inspect cases, inspect diffs,
   and run verification, but can NEVER approve, reject, start signing, archive, or
   force-cancel; high-risk writes mandate a non-empty ``idempotency_key``.
"""

from __future__ import annotations

import threading
from datetime import datetime, timezone
from typing import Any

from contract_agent.diff.adapter import DraftableDiffAdapter
from contract_agent.gateway.auth import (
    FORBIDDEN_IDENTITY_KEYS,
    AuthenticatedActor,
    AuthenticationError,
    AuthorizationError,
    Role,
    SessionTokenAuthenticator,
    ToolInputRejectedError,
)
from contract_agent.orchestrator.hybrid import CodeFirstOrchestrator
from contract_agent.orchestrator.models import DocumentInput

_ALL_ROLES: frozenset[Role] = frozenset(Role)

RBAC_POLICY: dict[str, frozenset[Role]] = {
    "case_get_status": _ALL_ROLES,
    "case_get_audit_log": _ALL_ROLES,
    "diff_list_hunks": _ALL_ROLES,
    "diff_read_context": _ALL_ROLES,
    "case_run_verification": _ALL_ROLES,
    "case_handle_message": _ALL_ROLES,
    "case_create": frozenset(
        {Role.SUBMITTER, Role.LEGAL_REVIEWER, Role.APPROVER, Role.OPS_ADMIN}
    ),
    "case_register_document": frozenset(
        {Role.SUBMITTER, Role.LEGAL_REVIEWER, Role.APPROVER, Role.OPS_ADMIN}
    ),
    "case_pause": frozenset(
        {Role.SUBMITTER, Role.LEGAL_REVIEWER, Role.APPROVER, Role.OPS_ADMIN}
    ),
    "case_resume": frozenset(
        {Role.SUBMITTER, Role.LEGAL_REVIEWER, Role.APPROVER, Role.OPS_ADMIN}
    ),
    "case_request_cancel": frozenset(
        {Role.SUBMITTER, Role.LEGAL_REVIEWER, Role.APPROVER, Role.OPS_ADMIN}
    ),
    "case_approve": frozenset({Role.LEGAL_REVIEWER, Role.APPROVER, Role.OPS_ADMIN}),
    "case_reject": frozenset({Role.LEGAL_REVIEWER, Role.APPROVER, Role.OPS_ADMIN}),
    "case_start_signing": frozenset({Role.APPROVER, Role.OPS_ADMIN}),
    "case_archive": frozenset({Role.APPROVER, Role.OPS_ADMIN}),
    "case_finalize_cancel": frozenset({Role.APPROVER, Role.OPS_ADMIN}),
}

HIGH_RISK_IDEMPOTENCY_REQUIRED: frozenset[str] = frozenset(
    {
        "case_approve",
        "case_start_signing",
        "case_archive",
        "case_finalize_cancel",
    }
)


def _find_forbidden_keys(obj: Any, prefix: str = "") -> list[str]:
    found: list[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            key_str = str(k)
            path = f"{prefix}.{key_str}" if prefix else key_str
            if key_str in FORBIDDEN_IDENTITY_KEYS:
                found.append(path)
            found.extend(_find_forbidden_keys(v, path))
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            found.extend(_find_forbidden_keys(item, f"{prefix}[{idx}]"))
    return found


class ControlledGateway:
    """Trusted server-side facade enforcing AuthN, AuthZ, anti-spoofing, and idempotency."""

    def __init__(
        self,
        *,
        orchestrator: CodeFirstOrchestrator,
        authenticator: SessionTokenAuthenticator,
        diff_adapter: DraftableDiffAdapter | None = None,
    ) -> None:
        self.orchestrator = orchestrator
        self.authenticator = authenticator
        self.diff_adapter = diff_adapter
        self._sec_lock = threading.Lock()
        self._security_log: list[dict[str, Any]] = []

    @property
    def security_audit_log(self) -> list[dict[str, Any]]:
        with self._sec_lock:
            return list(self._security_log)

    def _log_security_event(
        self,
        *,
        outcome: str,
        action: str,
        actor_id: str | None,
        role: str | None,
        reason: str,
    ) -> None:
        with self._sec_lock:
            self._security_log.append(
                {
                    "timestamp": datetime.now(timezone.utc).isoformat(
                        timespec="microseconds"
                    ),
                    "outcome": outcome,
                    "action": action,
                    "actor_id": actor_id,
                    "role": role,
                    "reason": reason,
                }
            )

    def authenticate(self, token: str, *, action: str) -> AuthenticatedActor:
        try:
            return self.authenticator.verify_token(token)
        except AuthenticationError as exc:
            self._log_security_event(
                outcome="DENIED_AUTHN",
                action=action,
                actor_id=None,
                role=None,
                reason=str(exc),
            )
            raise

    def authorize(self, actor: AuthenticatedActor, action: str) -> None:
        allowed = RBAC_POLICY.get(action)
        if allowed is None:
            self._log_security_event(
                outcome="DENIED_UNKNOWN_ACTION",
                action=action,
                actor_id=actor.actor_id,
                role=actor.role.value,
                reason=f"unknown gateway action '{action}'",
            )
            raise ToolInputRejectedError(action, f"unknown tool/action '{action}'")
        if actor.role not in allowed:
            self._log_security_event(
                outcome="DENIED_RBAC",
                action=action,
                actor_id=actor.actor_id,
                role=actor.role.value,
                reason=f"role {actor.role.value} not in allowed set",
            )
            raise AuthorizationError(actor.actor_id, actor.role, action)

    def invoke_tool(
        self,
        *,
        token: str,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        """Single trusted entry point for HTTP, CLI, and MCP tool invocations."""
        actor = self.authenticate(token, action=tool_name)

        # 1. Anti-spoofing check: reject any attempt by caller/LLM to inject identity fields!
        forbidden = _find_forbidden_keys(arguments)
        if forbidden:
            reason = (
                "forbidden identity-spoofing field(s) present in tool arguments: "
                f"{', '.join(forbidden)}"
            )
            self._log_security_event(
                outcome="DENIED_SPOOFING",
                action=tool_name,
                actor_id=actor.actor_id,
                role=actor.role.value,
                reason=reason,
            )
            raise ToolInputRejectedError(tool_name, reason)

        # 2. Enforce RBAC
        self.authorize(actor, tool_name)

        # 3. Enforce mandatory idempotency_key on high-risk writes
        if tool_name in HIGH_RISK_IDEMPOTENCY_REQUIRED:
            idem = arguments.get("idempotency_key")
            if not isinstance(idem, str) or not idem.strip():
                reason = f"'{tool_name}' requires a non-empty idempotency_key"
                self._log_security_event(
                    outcome="DENIED_MISSING_IDEMPOTENCY",
                    action=tool_name,
                    actor_id=actor.actor_id,
                    role=actor.role.value,
                    reason=reason,
                )
                raise ToolInputRejectedError(tool_name, reason)

        # 4. Dispatch with server-injected actor.actor_id
        result = self._dispatch(actor, tool_name, arguments)
        self._log_security_event(
            outcome="ALLOWED",
            action=tool_name,
            actor_id=actor.actor_id,
            role=actor.role.value,
            reason="executed with server-injected identity",
        )
        return result

    def _dispatch(
        self,
        actor: AuthenticatedActor,
        tool_name: str,
        args: dict[str, Any],
    ) -> dict[str, Any]:
        sm = self.orchestrator.sm

        if tool_name == "case_create":
            res = sm.create_case(
                title=str(args["title"]),
                actor_id=actor.actor_id,
                case_id=args.get("case_id"),
                metadata=args.get("metadata"),
                idempotency_key=args.get("idempotency_key"),
            )
            return {"case": res.case.to_dict(), "idempotent_replay": res.idempotent_replay}

        if tool_name == "case_register_document":
            content_raw = args["content"]
            content_bytes = (
                content_raw.encode("utf-8")
                if isinstance(content_raw, str)
                else bytes(content_raw)
            )
            self.orchestrator._stage_document(
                str(args["case_id"]),
                str(args["doc_role"]),
                str(args["filename"]),
                content_bytes,
            )
            res = sm.register_document(
                case_id=str(args["case_id"]),
                doc_role=str(args["doc_role"]),
                filename=str(args["filename"]),
                content=content_bytes,
                actor_id=actor.actor_id,
                expected_epoch=args.get("expected_epoch"),
                idempotency_key=args.get("idempotency_key"),
            )
            return {**res.to_dict(), "idempotent_replay": res.idempotent_replay}

        if tool_name == "case_get_status":
            case = sm.get_case(str(args["case_id"]))
            docs = sm.list_documents(case.case_id, active_only=True)
            subtasks = sm.list_subtasks(case.case_id)
            return {
                "case": case.to_dict(),
                "active_documents": [d.to_dict() for d in docs],
                "subtasks": [s.to_dict() for s in subtasks],
            }

        if tool_name == "case_get_audit_log":
            events = sm.list_audit_events(str(args["case_id"]))
            return {
                "case_id": str(args["case_id"]),
                "events": [
                    {
                        "event_id": e.event_id,
                        "event_type": e.event_type.value,
                        "actor_id": e.actor_id,
                        "epoch": e.epoch,
                        "from_state": e.from_state.value if e.from_state else None,
                        "to_state": e.to_state.value if e.to_state else None,
                        "detail": e.detail,
                        "created_at": e.created_at,
                    }
                    for e in events
                ],
            }

        if tool_name == "case_run_verification":
            docs_input: list[DocumentInput] = []
            for d in args.get("documents", []):
                raw_c = d["content"]
                c_bytes = raw_c.encode("utf-8") if isinstance(raw_c, str) else bytes(raw_c)
                docs_input.append(
                    DocumentInput(
                        doc_role=str(d["doc_role"]),
                        filename=str(d["filename"]),
                        content=c_bytes,
                    )
                )
            run = self.orchestrator.run_verification(
                case_id=str(args["case_id"]),
                actor_id=actor.actor_id,
                documents=docs_input,
                baseline_role=str(args.get("baseline_role", "baseline_template")),
                main_role=str(args.get("main_role", "main_contract")),
                idempotency_key=args.get("idempotency_key"),
            )
            return run.to_dict()

        if tool_name == "case_handle_message":
            dispatched = self.orchestrator.handle_user_message(
                user_message=str(args["user_message"]),
                actor_id=actor.actor_id,
                case_id=args.get("case_id"),
            )
            return {
                "intent": dispatched.intent.intent,
                "action_taken": dispatched.action_taken,
                "requires_explicit_approval": dispatched.requires_explicit_approval,
                "payload": dispatched.payload,
            }

        if tool_name == "case_pause":
            res = sm.pause_case(
                case_id=str(args["case_id"]),
                actor_id=actor.actor_id,
                reason=str(args.get("reason", "")),
                expected_epoch=args.get("expected_epoch"),
                idempotency_key=args.get("idempotency_key"),
            )
            return {"case": res.case.to_dict(), "idempotent_replay": res.idempotent_replay}

        if tool_name == "case_resume":
            res = sm.resume_case(
                case_id=str(args["case_id"]),
                actor_id=actor.actor_id,
                expected_epoch=args.get("expected_epoch"),
                idempotency_key=args.get("idempotency_key"),
            )
            return {"case": res.case.to_dict(), "idempotent_replay": res.idempotent_replay}

        if tool_name == "case_request_cancel":
            res = sm.request_cancel(
                case_id=str(args["case_id"]),
                actor_id=actor.actor_id,
                reason=str(args.get("reason", "")),
                expected_epoch=args.get("expected_epoch"),
                auto_finalize_if_drained=bool(args.get("auto_finalize_if_drained", False)),
                idempotency_key=args.get("idempotency_key"),
            )
            return {"case": res.case.to_dict(), "idempotent_replay": res.idempotent_replay}

        if tool_name == "case_finalize_cancel":
            res = self.orchestrator.cancel_case_safely(
                case_id=str(args["case_id"]),
                actor_id=actor.actor_id,
                reason=str(args.get("reason", "")),
                force=bool(args.get("force", False)),
                idempotency_key=str(args["idempotency_key"]),
            )
            return {"case": res.case.to_dict(), "idempotent_replay": res.idempotent_replay}

        if tool_name == "case_approve":
            res = sm.approve_case(
                case_id=str(args["case_id"]),
                actor_id=actor.actor_id,
                comment=str(args.get("comment", "")),
                expected_epoch=args.get("expected_epoch"),
                idempotency_key=str(args["idempotency_key"]),
            )
            return {"case": res.case.to_dict(), "idempotent_replay": res.idempotent_replay}

        if tool_name == "case_reject":
            res = sm.reject_case(
                case_id=str(args["case_id"]),
                actor_id=actor.actor_id,
                reason=str(args["reason"]),
                expected_epoch=args.get("expected_epoch"),
                idempotency_key=args.get("idempotency_key"),
            )
            return {"case": res.case.to_dict(), "idempotent_replay": res.idempotent_replay}

        if tool_name == "case_start_signing":
            res, env = self.orchestrator.start_signing_with_esign(
                case_id=str(args["case_id"]),
                actor_id=actor.actor_id,
                signers=tuple(args.get("signers") or ()),
                expected_epoch=args.get("expected_epoch"),
                idempotency_key=str(args["idempotency_key"]),
            )
            return {
                "case": res.case.to_dict(),
                "envelope": {
                    "envelope_id": env.envelope_id,
                    "status": env.status,
                    "signers": list(env.signers),
                },
                "idempotent_replay": res.idempotent_replay,
            }

        if tool_name == "case_archive":
            res, receipt = self.orchestrator.archive_signed_case(
                case_id=str(args["case_id"]),
                actor_id=actor.actor_id,
                expected_epoch=args.get("expected_epoch"),
                idempotency_key=str(args["idempotency_key"]),
            )
            return {
                "case": res.case.to_dict(),
                "receipt": {
                    "archive_ref": receipt.archive_ref,
                    "signed_ref": receipt.signed_ref,
                },
                "idempotent_replay": res.idempotent_replay,
            }

        if tool_name == "diff_list_hunks":
            if self.diff_adapter is None:
                raise ToolInputRejectedError(tool_name, "diff_adapter not configured")
            return self.diff_adapter.list_hunks(
                str(args["job_id"]),
                offset=int(args.get("offset", 0)),
                limit=int(args.get("limit", 5)),
            )

        if tool_name == "diff_read_context":
            if self.diff_adapter is None:
                raise ToolInputRejectedError(tool_name, "diff_adapter not configured")
            return self.diff_adapter.read_hunk_context(
                str(args["job_id"]),
                str(args["hunk_id"]),
                side=str(args.get("side", "left")),
                scope=str(args.get("scope", "paragraph")),
                offset=int(args.get("offset", 0)),
                limit=int(args.get("limit", 4000)),
            )

        raise ToolInputRejectedError(tool_name, f"unhandled tool '{tool_name}'")
