"""Tests for ControlledGateway HMAC auth, server-side actor_id injection, RBAC, and MCP schemas."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from contract_agent.diff import DraftableDiffAdapter
from contract_agent.gateway import (
    FORBIDDEN_IDENTITY_KEYS,
    AuthenticationError,
    AuthorizationError,
    ControlledGateway,
    MCPToolRegistry,
    Role,
    SessionTokenAuthenticator,
    ToolInputRejectedError,
)
from contract_agent.orchestrator import CodeFirstOrchestrator
from contract_agent.ports import (
    DeterministicMockLLMProvider,
    MockArchiveAdapter,
    MockContractSystemAdapter,
    MockESignAdapter,
)
from contract_agent.state_machine import StateMachineEngine


class TestControlledGatewayAndMCP(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name)
        self.doc_store = self.root / "staged"
        self.diff_out = self.root / "diff_out"
        self.doc_store.mkdir(parents=True, exist_ok=True)

        self.sm = StateMachineEngine(self.root / "gateway.db")
        self.diff = DraftableDiffAdapter(
            allowed_root=self.doc_store,
            output_root=self.diff_out,
            mode="local",
        )
        self.orch = CodeFirstOrchestrator(
            state_machine=self.sm,
            diff_engine=self.diff,
            llm_provider=DeterministicMockLLMProvider(),
            contract_system=MockContractSystemAdapter(),
            esign_port=MockESignAdapter(),
            archive_port=MockArchiveAdapter(),
            document_store_dir=self.doc_store,
        )
        self.auth = SessionTokenAuthenticator("test-gateway-secret-key-2026-xyz")
        self.gateway = ControlledGateway(
            orchestrator=self.orch,
            authenticator=self.auth,
            diff_adapter=self.diff,
        )

        self.agent_token = self.auth.issue_token(
            actor_id="agent_runtime_01", role=Role.AGENT_ASSISTANT
        )
        self.submitter_token = self.auth.issue_token(
            actor_id="alice_submitter", role=Role.SUBMITTER
        )
        self.legal_token = self.auth.issue_token(
            actor_id="bob_legal", role=Role.LEGAL_REVIEWER
        )
        self.approver_token = self.auth.issue_token(
            actor_id="carol_approver", role=Role.APPROVER
        )

    def tearDown(self) -> None:
        self.sm.close()
        self._tmpdir.cleanup()

    def test_mcp_tool_schemas_never_expose_identity_fields(self) -> None:
        registry = MCPToolRegistry(self.gateway, self.agent_token)
        tools = registry.list_tools()
        self.assertGreaterEqual(len(tools), 5)

        for tool in tools:
            schema = tool["inputSchema"]
            self.assertFalse(
                schema.get("additionalProperties", True),
                f"Tool {tool['name']} must disallow additionalProperties",
            )
            props = set(schema.get("properties", {}).keys())
            overlap = props.intersection(FORBIDDEN_IDENTITY_KEYS)
            self.assertEqual(
                overlap,
                set(),
                f"Tool {tool['name']} leaked forbidden identity keys: {overlap}",
            )

    def test_token_authentication_rejects_tampered_and_expired_tokens(self) -> None:
        with self.assertRaises(AuthenticationError):
            self.gateway.invoke_tool(
                token="not.a.valid.token",
                tool_name="case_get_status",
                arguments={"case_id": "case_123"},
            )

        # Tamper with signature
        tampered = self.agent_token[:-2] + ("AA" if not self.agent_token.endswith("AA") else "BB")
        with self.assertRaises(AuthenticationError):
            self.gateway.invoke_tool(
                token=tampered,
                tool_name="case_get_status",
                arguments={"case_id": "case_123"},
            )

        # Expired token
        expired = self.auth.issue_token(
            actor_id="expired_user", role=Role.APPROVER, ttl_seconds=-10
        )
        with self.assertRaises(AuthenticationError):
            self.gateway.invoke_tool(
                token=expired,
                tool_name="case_get_status",
                arguments={"case_id": "case_123"},
            )

    def test_identity_spoofing_in_arguments_blocked_even_for_nested_payloads(self) -> None:
        registry = MCPToolRegistry(self.gateway, self.agent_token)

        # Direct spoofing attempt by LLM tool call
        with self.assertRaises(ToolInputRejectedError):
            registry.call_tool(
                "case_approve",
                {
                    "case_id": "case_123",
                    "actor_id": "bob_legal",
                    "role": "APPROVER",
                    "idempotency_key": "spoof-1",
                },
            )

        # Nested spoofing attempt inside metadata
        with self.assertRaises(ToolInputRejectedError):
            self.gateway.invoke_tool(
                token=self.submitter_token,
                tool_name="case_create",
                arguments={
                    "title": "Sneaky Deal",
                    "metadata": {"approved_by": "ceo_override"},
                },
            )

        spoof_events = [
            e
            for e in self.gateway.security_audit_log
            if e["outcome"] == "DENIED_SPOOFING"
        ]
        self.assertEqual(len(spoof_events), 2)

    def test_end_to_end_rbac_and_server_injected_actor_id(self) -> None:
        # 1) Submitter creates case & registers baseline + revised docs.
        created = self.gateway.invoke_tool(
            token=self.submitter_token,
            tool_name="case_create",
            arguments={"title": "Gateway RBAC Deal"},
        )
        case_id = created["case"]["case_id"]
        self.assertEqual(created["case"]["created_by"], "alice_submitter")

        self.gateway.invoke_tool(
            token=self.submitter_token,
            tool_name="case_register_document",
            arguments={
                "case_id": case_id,
                "doc_role": "baseline_template",
                "filename": "base.txt",
                "content": "Payment within 30 days.",
            },
        )
        self.gateway.invoke_tool(
            token=self.submitter_token,
            tool_name="case_register_document",
            arguments={
                "case_id": case_id,
                "doc_role": "main_contract",
                "filename": "revised.txt",
                "content": "Payment within 60 days.",
            },
        )

        # 2) Agent Assistant runs verification & reads diff hunks/context via MCP registry.
        agent_mcp = MCPToolRegistry(self.gateway, self.agent_token)
        run = agent_mcp.call_tool("case_run_verification", {"case_id": case_id})
        self.assertEqual(run["case"]["state"], "REVIEW_PENDING")
        diff_job_id = run["diff_result"]["job_id"]
        hunks = agent_mcp.call_tool("diff_list_hunks", {"job_id": diff_job_id})
        self.assertEqual(len(hunks["hunks"]), 1)
        ctx = agent_mcp.call_tool(
            "diff_read_context",
            {"job_id": diff_job_id, "hunk_id": hunks["hunks"][0]["id"], "side": "right"},
        )
        self.assertIn("60 days", ctx["text"])

        # 3) Agent Assistant and Submitter are STRICTLY BLOCKED from approving!
        with self.assertRaises(AuthorizationError):
            agent_mcp.call_tool(
                "case_approve",
                {"case_id": case_id, "idempotency_key": "agent-try-approve"},
            )
        with self.assertRaises(AuthorizationError):
            self.gateway.invoke_tool(
                token=self.submitter_token,
                tool_name="case_approve",
                arguments={"case_id": case_id, "idempotency_key": "sub-try-approve"},
            )

        # 4) Legal Reviewer cannot approve WITHOUT idempotency_key.
        with self.assertRaises(ToolInputRejectedError):
            self.gateway.invoke_tool(
                token=self.legal_token,
                tool_name="case_approve",
                arguments={"case_id": case_id},
            )

        # 5) Legal Reviewer approves with valid idempotency_key -> server injects bob_legal!
        approved = self.gateway.invoke_tool(
            token=self.legal_token,
            tool_name="case_approve",
            arguments={
                "case_id": case_id,
                "comment": "Payment change acceptable after CFO email.",
                "idempotency_key": "legal-approve-001",
            },
        )
        self.assertEqual(approved["case"]["state"], "APPROVED")
        self.assertEqual(approved["case"]["approved_by"], "bob_legal")

        # 6) Separation of duties: Legal Reviewer cannot initiate e-sign; Approver can!
        with self.assertRaises(AuthorizationError):
            self.gateway.invoke_tool(
                token=self.legal_token,
                tool_name="case_start_signing",
                arguments={
                    "case_id": case_id,
                    "signers": ["cfo@example.com"],
                    "idempotency_key": "sign-001",
                },
            )

        signed = self.gateway.invoke_tool(
            token=self.approver_token,
            tool_name="case_start_signing",
            arguments={
                "case_id": case_id,
                "signers": ["cfo@example.com"],
                "idempotency_key": "sign-001",
            },
        )
        self.assertEqual(signed["case"]["state"], "SIGNING")
        self.assertEqual(signed["case"]["updated_by"], "carol_approver")

        archived = self.gateway.invoke_tool(
            token=self.approver_token,
            tool_name="case_archive",
            arguments={"case_id": case_id, "idempotency_key": "archive-001"},
        )
        self.assertEqual(archived["case"]["state"], "ARCHIVED")


if __name__ == "__main__":
    unittest.main()
