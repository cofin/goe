# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for OrchestrationController endpoints, security, and Vertebra AgentPlugin MCP contracts."""

from __future__ import annotations

import hashlib
import hmac
import inspect
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch
from urllib.parse import urlencode
from uuid import UUID

import msgspec
import pytest
from vertebra import HTTPException, ProblemDetailsPlugin, Provider, Vertebra
from vertebra._vertebra import Request, Response
from vertebra.agent import (
    AgentContext,
    AgentPlugin,
    AgentPluginConfig,
    CallerIdentity,
    current_agent_context,
)
from vertebra.agent.core.context import bind_agent_context, reset_agent_context
from vertebra.agent.mcp import (
    MCPConfig,
    MCPCore,
    ResourceLinkContent,
    ToolCallOutput,
    ToolRegistry,
)
from vertebra.agent.mcp.mrtr import (
    CONTINUATION_CONTEXT_KEY,
    MCPInputRequest,
    MCPInputRequired,
    MCPStepContinuation,
    MRTRManager,
)
from vertebra.agent.tools import Tool
from vertebra.server._dispatch import compile_handler_spec
from vertebra.server._exception_policy import (
    ExceptionDispatchContext,
    apply_before_send_async,
    handle_exception_async,
)
from vertebra.server._routing import RouterTable

from goe.listener import schemas
from goe.listener.cache import ListenerCache
from goe.listener.config import settings
from goe.listener.controllers.orchestration import OrchestrationController
from goe.listener.exceptions import generic_exception_handler, http_exception_handler
from goe.listener.security import API_KEY_HEADER, build_security_plugin
from goe.platform.locking import OrchestrationLockTimeout
from goe.serializers import decode_json, encode_json_bytes
from tests.unit.listener.conftest import make_fake_oracle_job_store

_CONTROLLERS_DIR = Path(__file__).resolve().parents[3] / "src" / "goe" / "listener" / "controllers"


class _TestConfirmationGate:
    """In-memory HMAC + MRTR confirmation gate double for OrchestrationController tests."""

    def __init__(self, *, secret: str = "test-orch-secret", ttl_seconds: int = 300) -> None:
        self._secret_bytes = secret.encode("utf-8")
        self._ttl_seconds = ttl_seconds

    def issue_challenge(
        self,
        *,
        tool_name: str,
        owner_table: str,
        payload: Mapping[str, Any],
        now_epoch: int | None = None,
    ) -> schemas.ConfirmationChallenge:
        """Issue a signed ConfirmationChallenge bound to tool_name, owner_table, and payload."""
        issued_at = int(time.time()) if now_epoch is None else now_epoch
        expires_at = issued_at + self._ttl_seconds
        normalized = owner_table.strip().upper()
        sig = self._sign(tool_name=tool_name, owner_table=normalized, payload=payload, expires_at=expires_at)
        token = f"{expires_at}.{sig}"
        return schemas.ConfirmationChallenge(
            tool_name=tool_name,
            owner_table=normalized,
            confirmation_token=token,
            expires_at_epoch=expires_at,
            expires_in_seconds=self._ttl_seconds,
            instructions=f"Confirm {tool_name} on {normalized}.",
        )

    def verify_token(
        self,
        *,
        token: str,
        tool_name: str,
        owner_table: str,
        payload: Mapping[str, Any],
        now_epoch: int | None = None,
    ) -> bool:
        """Verify HMAC signature and expiry for a signed confirmation_token."""
        if "." not in token:
            return False
        raw_expiry, provided_sig = token.split(".", 1)
        try:
            expires_at = int(raw_expiry)
        except ValueError:
            return False
        now = int(time.time()) if now_epoch is None else now_epoch
        if now >= expires_at:
            return False
        expected = self._sign(
            tool_name=tool_name,
            owner_table=owner_table.strip().upper(),
            payload=payload,
            expires_at=expires_at,
        )
        return hmac.compare_digest(provided_sig, expected)

    def require_mcp_confirmation(
        self,
        *,
        tool_name: str,
        owner_table: str,
        payload: Mapping[str, Any],
        confirmation_token: str | None = None,
        now_epoch: int | None = None,
    ) -> MCPInputRequired | None:
        """Return None when authorized via signed token or MRTR continuation, otherwise MCPInputRequired."""
        ctx = current_agent_context()
        if ctx is None:
            return None
        normalized = owner_table.strip().upper()
        candidate = (confirmation_token or "").strip()
        if candidate and self.verify_token(
            token=candidate,
            tool_name=tool_name,
            owner_table=normalized,
            payload=payload,
            now_epoch=now_epoch,
        ):
            return None

        continuation = ctx.metadata.get(CONTINUATION_CONTEXT_KEY)
        if isinstance(continuation, MCPStepContinuation):
            confirm_resp = continuation.input_responses.get("confirm", {})
            state_token = str((continuation.state or {}).get("confirmation_token") or "")
            if (
                confirm_resp.get("action") == "accept"
                and isinstance(confirm_resp.get("content"), Mapping)
                and confirm_resp["content"].get("confirm") is True
                and state_token
                and self.verify_token(
                    token=state_token,
                    tool_name=tool_name,
                    owner_table=normalized,
                    payload=payload,
                    now_epoch=now_epoch,
                )
            ):
                return None

        challenge = self.issue_challenge(
            tool_name=tool_name,
            owner_table=normalized,
            payload=payload,
            now_epoch=now_epoch,
        )
        return MCPInputRequired(
            input_requests={
                "confirm": MCPInputRequest(
                    method="elicitation/create",
                    params={
                        "mode": "form",
                        "message": f"Confirm executing {tool_name} on {normalized}.",
                        "requestedSchema": {
                            "type": "object",
                            "properties": {
                                "confirm": {"type": "boolean"},
                            },
                            "required": ["confirm"],
                        },
                    },
                ),
            },
            state={"confirmation_token": challenge.confirmation_token},
        )

    def _sign(
        self,
        *,
        tool_name: str,
        owner_table: str,
        payload: Mapping[str, Any],
        expires_at: int,
    ) -> str:
        filtered = {k: v for k, v in sorted(payload.items()) if k != "confirmation_token" and v is not None}
        digest = hashlib.sha256(encode_json_bytes(filtered)).hexdigest()
        message = f"{tool_name}:{owner_table.strip().upper()}:{expires_at}:{digest}".encode()
        return hmac.new(self._secret_bytes, message, hashlib.sha256).hexdigest()


@pytest.mark.anyio
async def test_orchestration_executions_and_caching() -> None:
    """Verify GET /api/orchestration/executions/ normalizes bytes UUIDs, groups steps, and caches results."""
    mock_service = _make_mock_system_service()
    app, _agent, cache = _build_orchestration_app(system_service=mock_service)
    try:
        resp1 = await _dispatch_async(app, "GET", "/api/orchestration/executions/", query={"include_steps": "true"})
        assert resp1.status == 200
        data = decode_json(resp1.body)
        assert data["count"] == 1
        assert data["results"][0]["execution_id"] == "00000000-0000-0000-0000-000000000001"
        assert data["results"][0]["steps"][0]["execution_id"] == "00000000-0000-0000-0000-000000000001"

        resp2 = await _dispatch_async(app, "GET", "/api/orchestration/executions/", query={"include_steps": "true"})
        assert resp2.status == 200
        assert mock_service.get_command_executions.call_count == 1
    finally:
        await cache.aclose()


@pytest.mark.anyio
async def test_orchestration_execution_by_id_found_and_not_found() -> None:
    """Verify GET /api/orchestration/executions/{id}/ returns 200 when present and 404 when missing."""
    mock_service = _make_mock_system_service()
    app, _agent, cache = _build_orchestration_app(system_service=mock_service)
    try:
        found = await _dispatch_async(
            app,
            "GET",
            "/api/orchestration/executions/00000000-0000-0000-0000-000000000001/",
            query={"include_steps": "true"},
        )
        assert found.status == 200
        found_body = decode_json(found.body)
        assert found_body["execution_id"] == "00000000-0000-0000-0000-000000000001"
        assert len(found_body["steps"]) == 1

        mock_service.get_command_execution.return_value = None
        missing = await _dispatch_async(
            app,
            "GET",
            "/api/orchestration/executions/00000000-0000-0000-0000-000000000002/",
        )
        assert missing.status == 404
        assert "not found" in decode_json(missing.body)["detail"].lower()
    finally:
        await cache.aclose()


@pytest.mark.anyio
async def test_orchestration_execution_log_and_resource_link_content(tmp_path: Path) -> None:
    """Verify execution log reads and ResourceLinkContent responses plus 400 on invalid UUIDs."""
    exec_id = "00000000-0000-0000-0000-000000000001"
    log_file = tmp_path / "exec-1.log"
    log_file.write_text("line1\nline2\n", encoding="utf-8")

    mock_service = _make_mock_system_service()
    mock_service.get_command_execution.return_value = {
        "execution_id": exec_id,
        "command_log_path": None,
    }
    app, agent_plugin, cache = _build_orchestration_app(system_service=mock_service)
    try:
        empty_log = await _dispatch_async(app, "GET", f"/api/orchestration/executions/{exec_id}/execution-log/")
        assert empty_log.status == 200
        empty_body = decode_json(empty_log.body)
        assert empty_body["name"] == ""
        assert empty_body["is_file"] is False
        assert empty_body["log_resource_uri"] == f"goe://executions/{exec_id}/log"
        assert "not found" in empty_body["message"].lower()

        mock_service.get_command_execution.return_value = {
            "execution_id": exec_id,
            "command_log_path": str(log_file),
        }
        with patch.dict("os.environ", {"OFFLOAD_LOGDIR": str(tmp_path)}):
            file_log = await _dispatch_async(app, "GET", f"/api/orchestration/executions/{exec_id}/execution-log/")
            assert file_log.status == 200
            file_body = decode_json(file_log.body)
            assert file_body["is_file"] is True
            assert "line2" in file_body["message"]

        link_resp = await _dispatch_async(app, "GET", f"/api/orchestration/executions/{exec_id}/execution-log/link/")
        assert link_resp.status == 200
        link_dto = decode_json(link_resp.body, target_type=ResourceLinkContent)
        assert link_dto.type == "resource_link"
        assert link_dto.uri == f"goe://executions/{exec_id}/log"
        assert link_dto.name == f"execution-{exec_id}.log"

        assert agent_plugin.mcp_service is not None
        mcp_link = await agent_plugin.mcp_service.handle_tool_call(
            {"name": "get_execution_log_link", "arguments": {"execution_id": exec_id}},
        )
        assert mcp_link["isError"] is False
        assert mcp_link["content"][0]["type"] == "resource_link"
        assert mcp_link["content"][0]["uri"] == f"goe://executions/{exec_id}/log"

        mcp_bad_link = await agent_plugin.mcp_service.handle_tool_call(
            {"name": "get_execution_log_link", "arguments": {"execution_id": "not-a-uuid"}},
        )
        assert mcp_bad_link["isError"] is True
        assert "Invalid execution_id UUID" in mcp_bad_link["content"][0]["text"]
    finally:
        await cache.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/orchestration/executions/not-a-uuid/"),
        ("GET", "/api/orchestration/executions/not-a-uuid/execution-log/"),
        ("GET", "/api/orchestration/executions/not-a-uuid/execution-log/link/"),
        ("GET", "/api/orchestration/jobs/not-a-uuid/"),
        ("POST", "/api/orchestration/executions/not-a-uuid/cancel/"),
    ],
)
async def test_orchestration_malformed_uuid_returns_400(method: str, path: str) -> None:
    """Verify every execution_id route rejects malformed UUID syntax with HTTP 400."""
    app, _agent, cache = _build_orchestration_app()
    try:
        resp = await _dispatch_async(app, method, path)
        assert resp.status == 400
        assert "Invalid execution_id UUID" in decode_json(resp.body)["detail"]
    finally:
        await cache.aclose()


@pytest.mark.anyio
@patch("goe.listener.utils.orchestrate.check_for_running_command")
async def test_orchestration_post_offload_and_present_enqueue_and_duplicate_409(mock_check: MagicMock) -> None:
    """Verify POST /offload/ and /present/ enqueue jobs, return CommandScheduled, and reject duplicates with 409."""
    store = make_fake_oracle_job_store()
    app, _agent, cache = _build_orchestration_app(job_store=store)
    try:
        offload_resp = await _dispatch_async(
            app,
            "POST",
            "/api/orchestration/offload/",
            json_body={"owner_table": "SH.SALES", "execute": True},
        )
        assert offload_resp.status == 200
        offload_sched = decode_json(offload_resp.body, target_type=schemas.CommandScheduled)
        assert offload_sched.status == "QUEUED"
        assert store.get_job_by_execution_id(offload_sched.execution_id) is not None

        dup_offload = await _dispatch_async(
            app,
            "POST",
            "/api/orchestration/offload/",
            json_body={"owner_table": "sh.sales", "execute": True},
        )
        assert dup_offload.status == 409
        assert offload_sched.execution_id in decode_json(dup_offload.body)["detail"]

        dup_present_on_offload = await _dispatch_async(
            app,
            "POST",
            "/api/orchestration/present/",
            json_body={"owner_table": "sh.sales", "execute": True},
        )
        assert dup_present_on_offload.status == 409
        assert offload_sched.execution_id in decode_json(dup_present_on_offload.body)["detail"]

        present_resp = await _dispatch_async(
            app,
            "POST",
            "/api/orchestration/present/",
            json_body={"owner_table": "sh.customers", "execute": True},
        )
        assert present_resp.status == 200
        present_sched = decode_json(present_resp.body, target_type=schemas.CommandScheduled)
        assert present_sched.status == "QUEUED"
        present_job = store.get_job_by_execution_id(present_sched.execution_id)
        assert present_job is not None
        assert present_job.table_key == "SH.CUSTOMERS"
        assert present_job.decode_payload() == {
            "command_type": "present",
            "owner_table": "SH.CUSTOMERS",
            "execute": True,
        }

        dup_present = await _dispatch_async(
            app,
            "POST",
            "/api/orchestration/present/",
            json_body={"owner_table": "SH.CUSTOMERS", "execute": True},
        )
        assert dup_present.status == 409
        assert present_sched.execution_id in decode_json(dup_present.body)["detail"]
    finally:
        await cache.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize("path", ["/api/orchestration/offload/", "/api/orchestration/present/"])
@patch("goe.listener.utils.orchestrate.orchestration_lock_for_table")
async def test_orchestration_lock_timeout_and_invalid_owner_table(
    mock_lock_factory: MagicMock,
    path: str,
) -> None:
    """Verify /offload/ and /present/ return 409 on lock timeout and 400 on malformed owner_table."""
    mock_lock = MagicMock()
    mock_lock.acquire.side_effect = OrchestrationLockTimeout("locked")
    mock_lock_factory.return_value = mock_lock

    app, _agent, cache = _build_orchestration_app()
    try:
        locked = await _dispatch_async(app, "POST", path, json_body={"owner_table": "SH.SALES", "execute": True})
        assert locked.status == 409
        assert "Another job has locked the table SH.SALES" in decode_json(locked.body)["detail"]

        invalid = await _dispatch_async(app, "POST", path, json_body={"owner_table": "MALFORMED", "execute": True})
        assert invalid.status == 400
        assert "Could not determine owner and table" in decode_json(invalid.body)["detail"]
    finally:
        await cache.aclose()


@pytest.mark.anyio
async def test_orchestration_jobs_inspection_and_cancel() -> None:
    """Verify /jobs/, /jobs/{id}/, and /executions/{id}/cancel/ lifecycle transitions and error codes."""
    store = make_fake_oracle_job_store()
    exec_id = "00000000-0000-0000-0000-000000000010"
    store.enqueue(execution_id=exec_id, owner_table="SH.SALES", payload={"owner_table": "SH.SALES", "execute": True})
    app, _agent, cache = _build_orchestration_app(job_store=store)
    try:
        jobs_resp = await _dispatch_async(
            app,
            "GET",
            "/api/orchestration/jobs/",
            query={"status": "PENDING", "limit": "10"},
        )
        assert jobs_resp.status == 200
        jobs_body = decode_json(jobs_resp.body)
        assert jobs_body["count"] == 1
        assert jobs_body["results"][0]["execution_id"] == exec_id
        assert jobs_body["results"][0]["table_key"] == "SH.SALES"
        assert jobs_body["results"][0]["status"] == "PENDING"

        bad_status = await _dispatch_async(app, "GET", "/api/orchestration/jobs/", query={"status": "INVALID_STATE"})
        assert bad_status.status == 400

        job_detail = await _dispatch_async(app, "GET", f"/api/orchestration/jobs/{exec_id}/")
        assert job_detail.status == 200
        assert decode_json(job_detail.body)["execution_id"] == exec_id

        missing_job = await _dispatch_async(app, "GET", "/api/orchestration/jobs/00000000-0000-0000-0000-000000000099/")
        assert missing_job.status == 404

        cancel_resp = await _dispatch_async(app, "POST", f"/api/orchestration/executions/{exec_id}/cancel/")
        assert cancel_resp.status == 200
        assert decode_json(cancel_resp.body)["status"] == "CANCELLED"

        missing_cancel = await _dispatch_async(
            app,
            "POST",
            "/api/orchestration/executions/00000000-0000-0000-0000-000000000099/cancel/",
        )
        assert missing_cancel.status == 404
    finally:
        await cache.aclose()


@pytest.mark.anyio
async def test_orchestration_preview_sync_cache_invalidation_and_validate() -> None:
    """Verify REST /offload/preview/, /sync/ (with ListenerCache prefix eviction), and /validate/."""
    mock_ops = _make_mock_operations_service()
    app, _agent, cache = _build_orchestration_app(operations_service=mock_ops)
    try:
        preview_resp = await _dispatch_async(
            app,
            "POST",
            "/api/orchestration/offload/preview/",
            json_body={"owner_table": "SH.CHANNELS", "execute": False},
        )
        assert preview_resp.status == 200
        assert decode_json(preview_resp.body)["target_table"] == "channels"

        await cache.get_or_load("tables:SH:SALES:columns", lambda: _async_val(["ID"]))
        await cache.get_or_load("schemas:SH:tables", lambda: _async_val(["SALES"]))
        await cache.get_or_load("tables:HR:EMPLOYEES:columns", lambda: _async_val(["EMP_ID"]))

        sync_resp = await _dispatch_async(
            app,
            "POST",
            "/api/orchestration/sync/",
            json_body={"owner_table": "SH.SALES", "execute": True},
        )
        assert sync_resp.status == 200
        assert decode_json(sync_resp.body)["applied"] is True

        reloaded_sales = False

        async def _reload_sales() -> list[str]:
            nonlocal reloaded_sales
            reloaded_sales = True
            return ["ID", "PROMO_CODE"]

        await cache.get_or_load("tables:SH:SALES:columns", _reload_sales)
        assert reloaded_sales is True

        reloaded_hr = False

        async def _reload_hr() -> list[str]:
            nonlocal reloaded_hr
            reloaded_hr = True
            return ["EMP_ID"]

        await cache.get_or_load("tables:HR:EMPLOYEES:columns", _reload_hr)
        assert reloaded_hr is False

        val_resp = await _dispatch_async(
            app,
            "POST",
            "/api/orchestration/validate/",
            json_body={"owner_table": "SH.SALES", "execute": True, "filters": "ID > 0"},
        )
        assert val_resp.status == 200
        assert decode_json(val_resp.body)["passed"] is True
    finally:
        await cache.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", "/api/orchestration/executions/", None),
        ("GET", "/api/orchestration/jobs/", None),
        ("POST", "/api/orchestration/offload/", {"owner_table": "SH.SALES", "execute": True}),
        ("POST", "/api/orchestration/present/", {"owner_table": "SH.SALES", "execute": True}),
        ("POST", "/api/orchestration/sync/", {"owner_table": "SH.SALES", "execute": True}),
        ("POST", "/api/orchestration/validate/", {"owner_table": "SH.SALES", "execute": True}),
    ],
)
@patch("goe.listener.utils.orchestrate.check_for_running_command")
async def test_orchestration_routes_enforce_console_key_and_bearer_auth(
    mock_check: MagicMock,
    method: str,
    path: str,
    body: dict[str, Any] | None,
) -> None:
    """Verify SecurityPlugin protects orchestration routes with x-goe-console-key and Authorization: Bearer."""
    secured_settings = msgspec.structs.replace(settings, shared_token="orch-secret-key")
    app, _agent, cache = _build_orchestration_app()
    try:
        with patch("goe.listener.security.settings", secured_settings):
            unauth = await _dispatch_async(app, method, path, json_body=body)
            assert unauth.status == 401

            wrong = await _dispatch_async(
                app,
                method,
                path,
                headers=[(API_KEY_HEADER, "wrong-key")],
                json_body=body,
            )
            assert wrong.status == 401

            valid_key = await _dispatch_async(
                app,
                method,
                path,
                headers=[(API_KEY_HEADER, "orch-secret-key")],
                json_body=body,
            )
            assert valid_key.status == 200

            second_body = dict(body) if body is not None else None
            if second_body is not None and "owner_table" in second_body:
                second_body["owner_table"] = "SH.COSTS"
            valid_bearer = await _dispatch_async(
                app,
                method,
                path,
                headers=[("Authorization", "Bearer orch-secret-key")],
                json_body=second_body,
            )
            assert valid_bearer.status == 200
    finally:
        await cache.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "tool_name",
    [
        "get_command_executions",
        "get_command_execution",
        "get_command_execution_log",
        "get_execution_log_link",
        "list_offload_jobs",
        "get_offload_job",
        "preview_offload_plan",
        "validate_table",
    ],
)
async def test_mcp_read_only_orchestration_tools_metadata(tool_name: str) -> None:
    """Verify read-only orchestration @mcp_tool entries declare requires_confirmation=False and readOnlyHint=True."""
    _app, agent_plugin, cache = _build_orchestration_app()
    try:
        tool = agent_plugin.mcp_registry.get_tool(tool_name)
        assert tool is not None
        assert tool.requires_confirmation is False
        assert tool.annotations["readOnlyHint"] is True
    finally:
        await cache.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("tool_name", "expected_destructive", "expected_idempotent"),
    [
        ("execute_offload", True, False),
        ("present_table", True, False),
        ("apply_schema_sync", True, False),
        ("cancel_offload_job", False, True),
    ],
)
async def test_mcp_mutating_orchestration_tools_use_mrtr_annotations_and_reference_goe_queue_jobs(
    tool_name: str,
    expected_destructive: bool,
    expected_idempotent: bool,
) -> None:
    """Verify all four mutating tools avoid double-gate requires_confirmation, carry mutation hints, and cite GOE_QUEUE_JOBS."""
    _app, agent_plugin, cache = _build_orchestration_app()
    try:
        tool = agent_plugin.mcp_registry.get_tool(tool_name)
        assert tool is not None
        assert tool.requires_confirmation is False
        assert tool.annotations["readOnlyHint"] is False
        assert tool.annotations["destructiveHint"] is expected_destructive
        assert tool.annotations["idempotentHint"] is expected_idempotent
        instructions = str((tool.meta or {}).get("agent_instructions") or "")
        combined_text = f"{tool.description} {instructions}"
        assert "GOE_QUEUE_JOBS" in combined_text
        assert "GOE_LISTENER_JOBS" not in combined_text

        source_text = (_CONTROLLERS_DIR / "orchestration.py").read_text(encoding="utf-8")
        assert "GOE_LISTENER_JOBS" not in source_text
        assert "litestar" not in source_text
    finally:
        await cache.aclose()


@pytest.mark.anyio
@patch("goe.listener.utils.orchestrate.check_for_running_command")
async def test_mcp_mutating_handlers_confirmation_token_mrtr_and_resource_links(mock_check: MagicMock) -> None:
    """Verify execute_offload, present_table, apply_schema_sync, and cancel_offload_job honor single-round MRTR and tokens."""
    store = make_fake_oracle_job_store()
    ops_service = _make_mock_operations_service()
    gate = _TestConfirmationGate(secret="mcp-orch-secret", ttl_seconds=300)
    ctrl = OrchestrationController()
    cache = ListenerCache(cache_url="memory://")
    mrtr_manager = MRTRManager()
    registry = ToolRegistry()

    async def _bound_execute_offload(data: schemas.OffloadOptions) -> schemas.CommandScheduled:
        return await ctrl.execute_offload_command(data=data, job_store=store, confirmation_gate=gate)

    async def _bound_present_table(data: schemas.PresentTableRequest) -> schemas.CommandScheduled:
        return await ctrl.present_table(data=data, job_store=store, confirmation_gate=gate)

    async def _bound_apply_sync(data: schemas.SchemaSyncRequest) -> schemas.SchemaSyncExecutionResult:
        return await ctrl.apply_schema_sync(
            data=data,
            operations_service=ops_service,
            listener_cache=cache,
            confirmation_gate=gate,
        )

    async def _bound_cancel_job(
        execution_id: str,
        confirmation_token: str | None = None,
    ) -> schemas.JobStatusResponse:
        return await ctrl.cancel_offload_job(
            job_store=store,
            confirmation_gate=gate,
            execution_id=execution_id,
            confirmation_token=confirmation_token,
        )

    registry.register_tool(Tool(_bound_execute_offload, name="execute_offload"))
    registry.register_tool(Tool(_bound_present_table, name="present_table"))
    registry.register_tool(Tool(_bound_apply_sync, name="apply_schema_sync"))
    registry.register_tool(Tool(_bound_cancel_job, name="cancel_offload_job"))

    core = MCPCore(
        registry=registry,
        config=MCPConfig(server_name="goe-listener", path="/mcp", continuation=mrtr_manager),
    )
    caller = AgentContext(
        identity=CallerIdentity(user_id="dba-1", auth_scheme="connection"),
        metadata={
            "mcp_stateless_mode": True,
            "mcp_protocol_version": "2026-07-28",
            "mcp_client_capabilities": {"elicitation": {"form": {}}},
        },
    )

    try:
        token = bind_agent_context(caller)
        try:
            unconfirmed_present = await ctrl.present_table(
                data=schemas.PresentTableRequest(owner_table="SH.SALES", execute=True),
                job_store=store,
                confirmation_gate=gate,
            )
            assert isinstance(unconfirmed_present, MCPInputRequired)
            assert store.get_active_job_for_table("SH.SALES") is None

            bad_token_offload = await ctrl.execute_offload_command(
                data=schemas.OffloadOptions(owner_table="SH.SALES", execute=True, confirmation_token="0.bad"),
                job_store=store,
                confirmation_gate=gate,
            )
            assert isinstance(bad_token_offload, MCPInputRequired)
            assert store.get_active_job_for_table("SH.SALES") is None

            dry_run_present = await ctrl.present_table(
                data=schemas.PresentTableRequest(owner_table="SH.DRYRUN", execute=False),
                job_store=store,
                confirmation_gate=gate,
            )
            assert isinstance(dry_run_present, ToolCallOutput)
            assert dry_run_present.structuredContent is not None
            dry_id = dry_run_present.structuredContent["execution_id"]
            assert store.get_job_by_execution_id(dry_id) is not None
            assert {block.uri for block in dry_run_present.content if isinstance(block, ResourceLinkContent)} == {
                f"goe://jobs/{dry_id}",
                f"goe://executions/{dry_id}/log",
            }
        finally:
            reset_agent_context(token)

        offload_args = {"data": {"owner_table": "SH.SALES", "execute": True}}
        round1_resp = await _call_mcp_jsonrpc(
            core,
            caller,
            req_id=1,
            name="execute_offload",
            arguments=offload_args,
        )
        round1 = round1_resp["result"]
        assert round1["resultType"] == "input_required"
        assert "confirm" in round1["inputRequests"]
        assert store.get_active_job_for_table("SH.SALES") is None

        round2_resp = await _call_mcp_jsonrpc(
            core,
            caller,
            req_id=2,
            name="execute_offload",
            arguments=offload_args,
            request_state=round1["requestState"],
            input_responses={"confirm": {"action": "accept", "content": {"confirm": True}}},
        )
        round2 = round2_resp["result"]
        assert round2["isError"] is False
        scheduled_id = round2["structuredContent"]["execution_id"]
        assert store.get_job_by_execution_id(scheduled_id) is not None
        link_uris = {item["uri"] for item in round2["content"] if item.get("type") == "resource_link"}
        assert f"goe://jobs/{scheduled_id}" in link_uris
        assert f"goe://executions/{scheduled_id}/log" in link_uris

        present_challenge = gate.issue_challenge(
            tool_name="present_table",
            owner_table="SH.CHANNELS",
            payload={"command_type": "present", "owner_table": "SH.CHANNELS", "execute": True},
        )
        present_args = {
            "data": {
                "owner_table": "SH.CHANNELS",
                "execute": True,
                "confirmation_token": present_challenge.confirmation_token,
            }
        }
        present_out = (
            await _call_mcp_jsonrpc(
                core,
                caller,
                req_id=3,
                name="present_table",
                arguments=present_args,
            )
        )["result"]
        assert present_out["isError"] is False
        present_exec_id = present_out["structuredContent"]["execution_id"]
        present_uris = {item["uri"] for item in present_out["content"] if item.get("type") == "resource_link"}
        assert f"goe://jobs/{present_exec_id}" in present_uris
        assert f"goe://executions/{present_exec_id}/log" in present_uris

        sync_challenge = gate.issue_challenge(
            tool_name="apply_schema_sync",
            owner_table="SH.SALES",
            payload={"owner_table": "SH.SALES", "execute": True},
        )
        sync_args = {
            "data": {
                "owner_table": "SH.SALES",
                "execute": True,
                "confirmation_token": sync_challenge.confirmation_token,
            }
        }
        sync_out = (
            await _call_mcp_jsonrpc(
                core,
                caller,
                req_id=4,
                name="apply_schema_sync",
                arguments=sync_args,
            )
        )["result"]
        assert sync_out["isError"] is False
        assert sync_out["structuredContent"]["applied"] is True

        cancel_challenge = gate.issue_challenge(
            tool_name="cancel_offload_job",
            owner_table=scheduled_id,
            payload={"execution_id": scheduled_id},
        )
        cancel_args = {
            "execution_id": scheduled_id,
            "confirmation_token": cancel_challenge.confirmation_token,
        }
        cancel_out = (
            await _call_mcp_jsonrpc(
                core,
                caller,
                req_id=5,
                name="cancel_offload_job",
                arguments=cancel_args,
            )
        )["result"]
        assert cancel_out["isError"] is False
        assert cancel_out["structuredContent"]["status"] == "CANCELLED"
        assert mock_check.call_count >= 3
    finally:
        await cache.aclose()


async def _async_val(value: Any) -> Any:
    """Return value asynchronously for ListenerCache.get_or_load test loaders."""
    return value


async def _call_mcp_jsonrpc(
    core: MCPCore,
    caller: AgentContext,
    *,
    req_id: int,
    name: str,
    arguments: dict[str, Any],
    meta: dict[str, Any] | None = None,
    request_state: str | None = None,
    input_responses: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Dispatch one JSON-RPC 2.0 tools/call payload through MCPCore.handle_payload with bound caller context."""
    params: dict[str, Any] = {"name": name, "arguments": arguments}
    if meta is not None:
        params["_meta"] = meta
    if request_state is not None:
        params["requestState"] = request_state
    if input_responses is not None:
        params["inputResponses"] = input_responses
    raw_resp = await core.handle_payload(
        encode_json_bytes({"jsonrpc": "2.0", "id": req_id, "method": "tools/call", "params": params}),
        context=caller,
    )
    assert raw_resp is not None
    decoded: dict[str, Any] = decode_json(raw_resp)
    return decoded


def _make_mock_system_service() -> MagicMock:
    """Build a MagicMock standing in for SystemService across orchestration controller tests."""
    mock_service = MagicMock()
    raw_uuid = UUID("00000000-0000-0000-0000-000000000001").bytes
    mock_service.get_command_executions.return_value = [
        {
            "execution_id": raw_uuid,
            "command_type_code": "OFFLOAD",
            "command_type": "offload",
            "status_code": "SUCCESS",
            "status": "SUCCESS",
        }
    ]
    mock_service.get_command_execution.return_value = {
        "execution_id": raw_uuid,
        "command_type_code": "OFFLOAD",
        "status_code": "SUCCESS",
        "status": "SUCCESS",
        "command_log_path": None,
    }
    mock_service.get_command_execution_steps.return_value = [
        {
            "execution_id": raw_uuid,
            "step_id": 1,
            "step_code": "VERIFY",
            "step_title": "Verify",
            "status_code": "SUCCESS",
            "status": "SUCCESS",
        }
    ]
    mock_service.get_dfs_client.return_value = None
    return mock_service


def _make_mock_operations_service() -> MagicMock:
    """Build a MagicMock standing in for ListenerOperationsService across orchestration tests."""
    mock_ops = MagicMock()
    mock_ops.preview_offload.return_value = schemas.OffloadPlanPreview(
        owner_table="SH.CHANNELS",
        target_owner="sh",
        target_table="channels",
        offload_mode="FULL",
        offload_type="FULL",
        nothing_to_offload=False,
        partition_names=[],
        chunk_count=1,
        estimated_row_count=5,
        estimated_size_bytes=1024,
        transport_method="DUCKDB",
        staging_format="PARQUET",
        ingest_strategy="DIRECT_LOAD",
        create_backend_table=True,
        create_table_ddl=["CREATE TABLE sh.channels (CHANNEL_ID INT64);"],
        alter_table_ddl=[],
        frontend_where_clause=None,
        notices=["Dry-run preview"],
        confirmation_challenge=None,
    )
    mock_ops.synchronize_schema.side_effect = lambda req: schemas.SchemaSyncExecutionResult(
        owner_table=req.owner_table.upper(),
        backend="BIGQUERY",
        has_drift=True,
        applied=req.execute,
        added_columns=["PROMO_CODE"],
        widened_columns=[],
        ddl_statements=["ALTER TABLE sh.sales ADD COLUMN PROMO_CODE STRING"],
        warnings=[],
    )
    mock_ops.validate_table.side_effect = lambda req: schemas.ValidationResultSummary(
        owner_table=req.owner_table.upper(),
        passed=True,
        execute=req.execute,
        aggregate_functions=req.aggregate_functions or ["COUNT", "MIN", "MAX"],
        safe_boundary_applied=not req.skip_boundary_check,
        summary_message="Compared aggregations of columns: ID",
        differing_rows=[],
    )
    return mock_ops


def _build_orchestration_app(
    *,
    system_service: Any | None = None,
    operations_service: Any | None = None,
    listener_cache: ListenerCache | None = None,
    job_store: Any | None = None,
    confirmation_gate: Any | None = None,
) -> tuple[Vertebra, AgentPlugin, ListenerCache]:
    """Assemble a native Vertebra app mounting OrchestrationController with security and AgentPlugin."""
    svc = system_service if system_service is not None else _make_mock_system_service()
    ops = operations_service if operations_service is not None else _make_mock_operations_service()
    cache = listener_cache if listener_cache is not None else ListenerCache(cache_url="memory://")
    store = job_store if job_store is not None else make_fake_oracle_job_store()
    gate = confirmation_gate if confirmation_gate is not None else _TestConfirmationGate()

    agent_plugin = AgentPlugin(
        AgentPluginConfig(
            mcp=MCPConfig(server_name="goe-listener", path="/mcp"),
        )
    )
    app = Vertebra(
        plugins=[
            build_security_plugin(),
            ProblemDetailsPlugin(),
            agent_plugin,
        ],
        dependencies={
            "system_service": Provider.value(svc, key="system_service", scope="app"),
            "operations_service": Provider.value(ops, key="operations_service", scope="app"),
            "listener_cache": Provider.value(cache, key="listener_cache", scope="app"),
            "job_store": Provider.value(store, key="job_store", scope="app"),
            "confirmation_gate": Provider.value(gate, key="confirmation_gate", scope="app"),
        },
        exception_handlers={
            HTTPException: http_exception_handler,
            Exception: generic_exception_handler,
        },
    )
    app.register(OrchestrationController)
    for hook in app._startup_hooks:
        hook()
    return app, agent_plugin, cache


async def _dispatch_async(
    app: Vertebra,
    method: str,
    path: str,
    *,
    headers: list[tuple[str, str]] | None = None,
    query: dict[str, str] | None = None,
    json_body: dict[str, Any] | None = None,
) -> Response:
    """Execute one native Vertebra HTTP request through RouterTable, guards, DI, and exception handlers."""
    normalized_path = path.rstrip("/") or "/"
    table = RouterTable()
    route_by_key: dict[tuple[str, str], Any] = {}
    for route in app.routes:
        table.add_route(route.method, route.path, route.handler)
        route_by_key[(route.method.upper(), route.path)] = route

    match = table.match_with_params(method.upper(), normalized_path)
    if match is None:
        raise AssertionError(f"No route matched {method} {path}")
    extracted, path_params = match
    matched_route = route_by_key[(extracted.method, extracted.path_template)]

    request_path = f"{path}?{urlencode(query)}" if query else path
    req_headers: list[tuple[str, str]] = list(headers or [])
    body_bytes = b""
    if json_body is not None:
        body_bytes = encode_json_bytes(json_body)
        if not any(name.lower() == "content-type" for name, _ in req_headers):
            req_headers.append(("content-type", "application/json"))

    req = Request.from_parts(
        method.upper(),
        request_path,
        body=body_bytes,
        headers=req_headers,
        path_params={k: str(v) for k, v in path_params.items()},
    )
    exc_ctx = ExceptionDispatchContext(
        exception_handlers=app.exception_handlers,
        after_exception=app.after_exception,
        before_send=app.before_send,
    )
    spec = compile_handler_spec(
        matched_route.handler,
        route=matched_route,
        di_registry=app.di_registry,
        app_di_context=app.app_di_context,
    )
    try:
        raw = spec.invoker(req)
        if inspect.isawaitable(raw):
            raw = await raw
        if isinstance(raw, Response):
            response = raw
        elif raw is None or method.upper() == "HEAD":
            response = Response(
                status=matched_route.status_code,
                body=b"",
                headers=[],
                request_id=req.request_id,
            )
        else:
            response = Response(
                status=matched_route.status_code,
                body=encode_json_bytes(raw),
                headers=[("content-type", "application/json")],
                request_id=req.request_id,
            )
        return await apply_before_send_async(response, req, app.before_send)
    except Exception as exc:
        handled: Response = await handle_exception_async(exc, req, exc_ctx)
        return handled
