# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for native Vertebra AgentPlugin MCP 2026-07-28, resources, prompts, tasks, and ConfirmationGate."""

from __future__ import annotations

import asyncio
import importlib.resources
import inspect
import logging
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch
from uuid import UUID

import msgspec
import pytest
from vertebra import HTTPException, ProblemDetailsPlugin, Provider, Vertebra
from vertebra._vertebra import Request, Response
from vertebra.agent import AgentContext, AgentPlugin, CallerIdentity
from vertebra.agent.core.context import bind_agent_context, reset_agent_context
from vertebra.agent.mcp import (
    MCPConfig,
    MCPInputRequired,
    MCPStepContinuation,
    MRTRManager,
)
from vertebra.agent.mcp.mrtr import CONTINUATION_CONTEXT_KEY
from vertebra.agent.mcp.tasks import CacheMCPTaskStore
from vertebra.cache import AsyncCacheStore
from vertebra.server._dispatch import compile_handler_spec
from vertebra.server._exception_policy import (
    ExceptionDispatchContext,
    apply_before_send_async,
    handle_exception_async,
)
from vertebra.server._routing import RouterTable

import goe.listener.mcp as mcp_module
from goe.connect.models import CheckResult, ConnectivityReport
from goe.listener.cache import ListenerCache
from goe.listener.config import ListenerSettings, settings
from goe.listener.controllers import (
    GOEPromptController,
    GOEResourcesController,
    OrchestrationController,
    SchemasController,
    SystemController,
    TablesController,
)
from goe.listener.exceptions import generic_exception_handler, http_exception_handler
from goe.listener.jobs.models import NodeHeartbeat
from goe.listener.mcp import (
    CONFIRMATION_HEADER,
    DESTRUCTIVE_TOOL_ANNOTATIONS,
    IDEMPOTENT_MUTATION_ANNOTATIONS,
    READ_ONLY_TOOL_ANNOTATIONS,
    SKILLS_DIR,
    ConfirmationGate,
    GOEAgentPlugin,
    build_agent_plugin,
    build_mcp_config,
    build_mcp_task_store,
)
from goe.listener.schemas import ConfirmationChallenge, OffloadOptions
from goe.listener.security import API_KEY_HEADER, ListenerIdentitySource, build_security_plugin
from goe.listener.telemetry import after_mcp_tool_call, before_mcp_tool_call
from goe.observability.runtime import ensure_observability
from goe.persistence.models import OffloadMetadata
from goe.report.models import StatusReportEnvelope, TableStatusReport
from goe.serializers import decode_json, encode_json_bytes
from goe.sync.differ import ColumnAddition, SchemaDiff
from tests.unit.listener.conftest import make_fake_oracle_job_store

MCP_PROTOCOL_VERSION = "2026-07-28"
_SAMPLE_EXECUTION_ID = "00000000-0000-0000-0000-000000000001"
_MCP_BASE_HEADERS: list[tuple[str, str]] = [
    ("accept", "application/json, text/event-stream"),
    ("content-type", "application/json"),
    ("mcp-protocol-version", MCP_PROTOCOL_VERSION),
]


@pytest.mark.anyio
async def test_build_mcp_config_and_well_known_discovery() -> None:
    """Verify build_mcp_config, build_agent_plugin, /.well-known/mcp.json, and 2026-07-28 server/discover."""
    custom_settings = ListenerSettings(
        global_config=None,
        max_log_bytes=2_097_152,
        mcp_task_cache_url="memory://",
    )
    cfg = build_mcp_config(custom_settings)
    assert type(cfg) is MCPConfig
    assert cfg.server_name == "goe-listener"
    assert cfg.path == "/mcp"
    assert cfg.expose_well_known is True
    assert cfg.well_known_path == "/.well-known/mcp.json"
    assert cfg.instructions and "offload" in cfg.instructions.lower()
    assert cfg.max_blob_bytes == 4_194_304
    assert isinstance(cfg.task_store, CacheMCPTaskStore)
    assert isinstance(cfg.continuation, MRTRManager)
    assert isinstance(cfg.identity_source, ListenerIdentitySource)
    assert READ_ONLY_TOOL_ANNOTATIONS["readOnlyHint"] is True
    assert DESTRUCTIVE_TOOL_ANNOTATIONS["destructiveHint"] is True
    assert IDEMPOTENT_MUTATION_ANNOTATIONS["idempotentHint"] is True

    app, plugin, cache, _store, _gate = _build_mcp_app(active_settings=custom_settings)
    try:
        assert isinstance(plugin, AgentPlugin)
        assert isinstance(plugin, GOEAgentPlugin)

        well_known_resp = await _dispatch_http(app, "GET", "/.well-known/mcp.json")
        assert well_known_resp.status == 200
        well_known = decode_json(well_known_resp.body)
        assert well_known["protocolVersion"] == MCP_PROTOCOL_VERSION
        assert well_known["server"] == "goe-listener"
        assert well_known["endpoint"] == "/mcp"
        assert "goe-offload-operations" in well_known["skills"]

        discover_resp = await _post_mcp(app, "server/discover", req_id=1)
        assert discover_resp.status == 200
        discover_data = decode_json(discover_resp.body)["result"]
        assert MCP_PROTOCOL_VERSION in discover_data["supportedVersions"]
        assert discover_data["instructions"]
        caps = discover_data["capabilities"]
        assert "tools" in caps
        assert "resources" in caps
        assert "prompts" in caps
        assert "io.modelcontextprotocol/tasks" in caps["extensions"]
        assert caps["extensions"]["io.modelcontextprotocol/skills"] == {"directoryRead": True}

        list_resp = await _post_mcp(app, "tools/list", req_id=2)
        assert list_resp.status == 200
        tools = decode_json(list_resp.body)["result"]["tools"]
        tool_by_name = {tool["name"]: tool for tool in tools}
        assert {
            "check_connectivity",
            "get_listener_config",
            "generate_status_report",
            "invalidate_listener_cache",
            "get_offloadable_schemas",
            "get_offloadable_tables",
            "get_table_columns",
            "get_table_partitions",
            "get_table_offload_status",
            "preview_schema_drift",
            "get_table_offload_metadata",
            "get_command_executions",
            "get_command_execution",
            "get_command_execution_log",
            "get_execution_log_link",
            "list_offload_jobs",
            "get_offload_job",
            "preview_offload_plan",
            "execute_offload",
            "present_table",
            "apply_schema_sync",
            "validate_table",
            "cancel_offload_job",
        }.issubset(tool_by_name)
        assert "system_service" not in tool_by_name["check_connectivity"]["inputSchema"].get("properties", {})
        assert "listener_cache" not in tool_by_name["get_offloadable_schemas"]["inputSchema"].get("properties", {})
    finally:
        await _close_app_resources(app, plugin, cache)


@pytest.mark.anyio
async def test_build_mcp_task_store_shm_fallback_to_memory() -> None:
    """Verify build_mcp_task_store falls back to memory:// on SHM error and deduplicates key_prefix natively."""
    assert not hasattr(mcp_module, "_ShmChunkingCacheAdapter")
    shm_settings = ListenerSettings(
        global_config=None,
        mcp_task_cache_url="shm://goe-mcp-tasks-fallback-test",
        mcp_task_ttl_seconds=1800,
    )
    real_async_cache = AsyncCacheStore

    def _fail_shm(url: str = "memory://", **kwargs: Any) -> AsyncCacheStore:
        if url.startswith("shm://"):
            raise OSError("Simulated POSIX SHM permission error")
        return real_async_cache(url, **kwargs)

    with patch("vertebra.agent.mcp.tasks.AsyncCacheStore", side_effect=_fail_shm):
        task_store = build_mcp_task_store(shm_settings)
    try:
        assert isinstance(task_store, CacheMCPTaskStore)
        assert task_store._owns_store is True
        assert task_store._store.scheme == "memory"
        assert task_store.key_prefix == "goe:mcp:task:"
        assert task_store._relative_prefix == ""
        assert task_store._store._key_prefix == "goe:mcp:task:"
        assert task_store.config.default_ttl_ms == 1_800_000
    finally:
        await task_store.aclose()

    matching_store = AsyncCacheStore("memory://", key_prefix="goe:mcp:task:")
    injected_matching = build_mcp_task_store(shm_settings, store=matching_store)
    assert injected_matching._owns_store is False
    assert injected_matching._relative_prefix == ""
    await matching_store.aclose()

    shared_store = AsyncCacheStore("memory://", key_prefix="shared:")
    injected_shared = build_mcp_task_store(shm_settings, store=shared_store)
    assert injected_shared._owns_store is False
    assert injected_shared._relative_prefix == "goe:mcp:task:"
    await shared_store.aclose()


@pytest.mark.anyio
async def test_build_mcp_task_store_large_shm_payload_roundtrip() -> None:
    """Verify CacheMCPTaskStore persists a ~32 KiB task payload directly on native shm:// overflow arena."""
    segment = f"goe-mcp-tasks-large-{secrets.token_hex(6)}"
    url = f"shm://{segment}"
    task_settings = ListenerSettings(global_config=None, mcp_task_cache_url=url)
    task_store = build_mcp_task_store(task_settings)
    try:
        assert task_store._store.scheme == "shm"
        assert task_store._relative_prefix == ""
        created = await task_store.create("generate_status_report", "owner-large")
        large_result = {"rows": [f"row-{idx:04d}-" + ("v" * 180) for idx in range(160)]}
        await task_store.complete(created.task_id, large_result)
        loaded = await task_store.get(created.task_id, "owner-large")
        assert loaded.status == "completed"
        assert loaded.result == large_result
    finally:
        await task_store.aclose()
        (Path("/dev/shm") / segment).unlink(missing_ok=True)


@pytest.mark.anyio
@pytest.mark.parametrize("scheme", ["memory", "shm"])
async def test_cache_mcp_task_store_continuity_across_instances(scheme: str) -> None:
    """Verify async tools/call created on instance A can be polled via tasks/get on instance B sharing AsyncCacheStore."""
    url = "memory://" if scheme == "memory" else f"shm://goe-mcp-tasks-{secrets.token_hex(6)}"
    shared_cache = AsyncCacheStore(url)
    task_settings = ListenerSettings(global_config=None, shared_token="task-secret", mcp_task_cache_url=url)
    store_a = build_mcp_task_store(task_settings, store=shared_cache)
    store_b = build_mcp_task_store(task_settings, store=shared_cache)

    app_a, plugin_a, cache_a, _jobs_a, _gate_a = _build_mcp_app(
        active_settings=task_settings,
        task_store=store_a,
    )
    app_b, plugin_b, cache_b, _jobs_b, _gate_b = _build_mcp_app(
        active_settings=task_settings,
        task_store=store_b,
    )
    auth_headers = [(API_KEY_HEADER, "task-secret")]
    try:
        with patch("goe.listener.security.settings", task_settings):
            call_resp = await _post_mcp(
                app_a,
                "tools/call",
                req_id=10,
                mcp_name="generate_status_report",
                extra_headers=auth_headers,
                client_capabilities={"extensions": {"io.modelcontextprotocol/tasks": {}}},
                extra_params={
                    "name": "generate_status_report",
                    "arguments": {"demo": True},
                },
            )
            assert call_resp.status == 200
            created = decode_json(call_resp.body)["result"]
            assert created["resultType"] == "task"
            task_id = created["taskId"]

            completed_payload: dict[str, Any] | None = None
            for attempt in range(50):
                poll_resp = await _post_mcp(
                    app_b,
                    "tasks/get",
                    req_id=20 + attempt,
                    mcp_name=task_id,
                    extra_headers=auth_headers,
                    client_capabilities={"extensions": {"io.modelcontextprotocol/tasks": {}}},
                    extra_params={"taskId": task_id},
                )
                assert poll_resp.status == 200
                body = decode_json(poll_resp.body)
                assert "result" in body, body
                if body["result"]["status"] == "completed":
                    completed_payload = body["result"]
                    break
                await asyncio.sleep(0.02)

            assert completed_payload is not None
            assert completed_payload["taskId"] == task_id
            assert completed_payload["status"] == "completed"
            assert completed_payload["result"]["isError"] is False
            assert completed_payload["result"]["structuredContent"]["database_name"] == "ORCL"
    finally:
        await _close_app_resources(app_a, plugin_a, cache_a)
        await _close_app_resources(app_b, plugin_b, cache_b)
        await shared_cache.aclose()


@pytest.mark.anyio
async def test_mcp_resources_prompts_and_skills_catalog() -> None:
    """Verify goe:// resources/templates, four DBA prompts, and packaged skill:// catalog with SHA-256 verification."""
    assert GOEResourcesController.include_in_schema is False
    assert issubclass(GOEPromptController, mcp_module.PromptController)

    disabled_settings = ListenerSettings(global_config=None, mcp_skills_enabled=False, mcp_task_cache_url="memory://")
    disabled_plugin = build_agent_plugin(disabled_settings)
    try:
        assert disabled_plugin.skill_catalog is None
        assert disabled_plugin.config.mcp is not None
        assert disabled_plugin.config.mcp.skills_enabled is False
    finally:
        if disabled_plugin.mcp_service is not None:
            await disabled_plugin.mcp_service.aclose()
        await disabled_plugin.task_store.aclose()

    app, plugin, cache, store, _gate = _build_mcp_app()
    store.enqueue(execution_id=_SAMPLE_EXECUTION_ID, owner_table="SH.SALES", payload={"owner_table": "SH.SALES"})
    try:
        res_list_resp = await _post_mcp(app, "resources/list", req_id=1)
        assert res_list_resp.status == 200
        res_uris = {entry["uri"] for entry in decode_json(res_list_resp.body)["result"]["resources"]}
        assert {
            "goe://system/status",
            "goe://system/connectivity",
            "goe://system/config",
            "goe://reports/status",
            "goe://schemas",
            "goe://executions",
            "goe://jobs",
            "skill://goe-offload-operations/SKILL.md",
            "skill://goe-diagnostics-and-recovery/SKILL.md",
            "skill://goe-schema-drift-and-validation/SKILL.md",
        }.issubset(res_uris)

        tmpl_resp = await _post_mcp(app, "resources/templates/list", req_id=2)
        assert tmpl_resp.status == 200
        template_uris = {entry["uriTemplate"] for entry in decode_json(tmpl_resp.body)["result"]["resourceTemplates"]}
        assert {
            "goe://reports/status/{schema_filter}",
            "goe://schemas/{schema_name}/tables",
            "goe://schemas/{schema_name}/{table_name}/columns",
            "goe://schemas/{schema_name}/{table_name}/partitions",
            "goe://schemas/{schema_name}/{table_name}/status",
            "goe://schemas/{schema_name}/{table_name}/drift",
            "goe://schemas/{schema_name}/{table_name}/metadata",
            "goe://executions/{execution_id}",
            "goe://executions/{execution_id}/log",
            "goe://jobs/{execution_id}",
        }.issubset(template_uris)

        status_read = await _post_mcp(
            app,
            "resources/read",
            req_id=3,
            mcp_name="goe://system/status",
            extra_params={"uri": "goe://system/status"},
        )
        assert status_read.status == 200
        status_item = decode_json(status_read.body)["result"]["contents"][0]
        assert status_item["mimeType"] == "application/json"
        assert decode_json(status_item["text"]) == {"status": "OK"}

        tables_read = await _post_mcp(
            app,
            "resources/read",
            req_id=4,
            mcp_name="goe://schemas/SH/tables",
            extra_params={"uri": "goe://schemas/SH/tables"},
        )
        assert tables_read.status == 200
        tables_payload = decode_json(decode_json(tables_read.body)["result"]["contents"][0]["text"])
        assert tables_payload["count"] == 1
        assert tables_payload["results"][0]["table_name"] == "SALES"

        job_read = await _post_mcp(
            app,
            "resources/read",
            req_id=5,
            mcp_name=f"goe://jobs/{_SAMPLE_EXECUTION_ID}",
            extra_params={"uri": f"goe://jobs/{_SAMPLE_EXECUTION_ID}"},
        )
        assert job_read.status == 200
        job_payload = decode_json(decode_json(job_read.body)["result"]["contents"][0]["text"])
        assert job_payload["execution_id"] == _SAMPLE_EXECUTION_ID

        prompts_resp = await _post_mcp(app, "prompts/list", req_id=6)
        assert prompts_resp.status == 200
        prompts_by_name = {entry["name"]: entry for entry in decode_json(prompts_resp.body)["result"]["prompts"]}
        assert {
            "plan_table_offload",
            "diagnose_failed_execution",
            "reconcile_schema_drift",
            "audit_schema_readiness",
        } == set(prompts_by_name)

        plan_args = {arg["name"]: arg for arg in prompts_by_name["plan_table_offload"]["arguments"]}
        assert plan_args["schema_name"]["required"] is True
        assert plan_args["table_name"]["required"] is True
        assert plan_args["offload_goal"]["required"] is False

        skills_resp = await _post_mcp(app, "skills/list", req_id=7)
        assert skills_resp.status == 200
        skills = decode_json(skills_resp.body)["result"]["skills"]
        assert {entry["uri"] for entry in skills} == {
            "skill://goe-offload-operations/SKILL.md",
            "skill://goe-diagnostics-and-recovery/SKILL.md",
            "skill://goe-schema-drift-and-validation/SKILL.md",
        }
        assert all(entry["frontmatter"]["name"] and entry["frontmatter"]["description"] for entry in skills)
        assert all(entry["resources"][0]["digest"].startswith("sha256:") for entry in skills)

        dir_resp = await _post_mcp(
            app,
            "resources/directory/read",
            req_id=8,
            mcp_name="skill://goe-offload-operations",
            extra_params={"uri": "skill://goe-offload-operations"},
        )
        assert dir_resp.status == 200
        dir_entries = decode_json(dir_resp.body)["result"]["resources"]
        assert any(item["uri"] == "skill://goe-offload-operations/SKILL.md" for item in dir_entries)
    finally:
        await _close_app_resources(app, plugin, cache)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("prompt_name", "arguments", "expected_snippets"),
    [
        (
            "plan_table_offload",
            {"schema_name": "SH", "table_name": "SALES", "offload_goal": "incremental"},
            (
                "operational safety protocols",
                "goe://system/connectivity",
                "check_connectivity",
                "preview_offload_plan",
                "execute_offload",
                "validate_table",
            ),
        ),
        (
            "diagnose_failed_execution",
            {"execution_id": "exec-42"},
            (
                "goe://executions/exec-42",
                "goe://jobs/exec-42",
                "cancel_offload_job",
            ),
        ),
        (
            "reconcile_schema_drift",
            {"schema_name": "SH", "table_name": "SALES"},
            (
                "goe://schemas/SH/SALES/drift",
                "preview_schema_drift",
                "apply_schema_sync",
            ),
        ),
        (
            "audit_schema_readiness",
            {"schema_name": "SH"},
            (
                "get_offloadable_schemas",
                "get_offloadable_tables",
                "goe://reports/status/SH",
            ),
        ),
    ],
)
async def test_mcp_prompts_get_renders_guided_dba_workflows(
    prompt_name: str,
    arguments: dict[str, str],
    expected_snippets: tuple[str, ...],
) -> None:
    """Verify prompts/get renders each guided DBA prompt with shared safety instructions."""
    app, plugin, cache, _store, _gate = _build_mcp_app()
    try:
        resp = await _post_mcp(
            app,
            "prompts/get",
            req_id=1,
            mcp_name=prompt_name,
            extra_params={"name": prompt_name, "arguments": arguments},
        )
        assert resp.status == 200
        text = decode_json(resp.body)["result"]["messages"][0]["content"]["text"]
        assert all(snippet in text for snippet in expected_snippets)
    finally:
        await _close_app_resources(app, plugin, cache)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "skill_slug",
    [
        "goe-offload-operations",
        "goe-diagnostics-and-recovery",
        "goe-schema-drift-and-validation",
    ],
)
async def test_mcp_skills_read_and_get_verify_sha256(skill_slug: str) -> None:
    """Verify each packaged GOE skill exists on disk, returns SHA-256 manifest via skills/get, and reads markdown."""
    skills_root = Path(str(importlib.resources.files("goe.listener").joinpath("skills")))
    assert SKILLS_DIR == skills_root
    assert (skills_root / skill_slug / "SKILL.md").is_file()

    uri = f"skill://{skill_slug}/SKILL.md"
    app, plugin, cache, _store, _gate = _build_mcp_app()
    try:
        get_resp = await _post_mcp(app, "skills/get", req_id=1, mcp_name=uri, extra_params={"uri": uri})
        assert get_resp.status == 200
        skill_manifest = decode_json(get_resp.body)["result"]["skill"]
        assert skill_manifest["uri"] == uri
        assert skill_manifest["resources"][0]["digest"].startswith("sha256:")

        read_resp = await _post_mcp(app, "resources/read", req_id=2, mcp_name=uri, extra_params={"uri": uri})
        assert read_resp.status == 200
        content = decode_json(read_resp.body)["result"]["contents"][0]
        assert content["uri"] == uri
        assert content["mimeType"] == "text/markdown"
        assert "---" in content["text"]
    finally:
        await _close_app_resources(app, plugin, cache)


def test_confirmation_gate_ephemeral_secret_and_hmac_binding(caplog: pytest.LogCaptureFixture) -> None:
    """Verify ConfirmationGate secret precedence, multi-worker warning, removal of issue_token alias, and HMAC binding."""
    assert not hasattr(ConfirmationGate, "issue_token")

    multi_worker_unconfigured = ListenerSettings(
        global_config=None,
        http_workers=2,
        shared_token=None,
        confirmation_secret=None,
        confirmation_ttl_seconds=300,
    )
    with caplog.at_level(logging.WARNING, logger="goe.listener.mcp"):
        gate = ConfirmationGate(multi_worker_unconfigured)
    assert any("OFFLOAD_LISTENER_CONFIRMATION_SECRET" in record.message for record in caplog.records)
    assert len(mcp_module._EPHEMERAL_CONFIRMATION_SECRET) == 64
    assert mcp_module._EPHEMERAL_CONFIRMATION_SECRET != "goe-local-mcp-confirmation-key"

    dedicated_cfg = ListenerSettings(
        global_config=None,
        http_workers=2,
        shared_token="shared-tok",
        confirmation_secret="dedicated-hmac-secret",
    )
    gate_from_dedicated = ConfirmationGate(dedicated_cfg)
    gate_from_explicit = ConfirmationGate(secret="dedicated-hmac-secret")
    dedicated_challenge = gate_from_dedicated.issue_challenge(
        tool_name="execute_offload",
        owner_table="SH.SALES",
        payload={"owner_table": "SH.SALES", "execute": True},
        now_epoch=1_700_000_000,
    )
    assert (
        gate_from_explicit.verify_token(
            token=dedicated_challenge.confirmation_token,
            tool_name="execute_offload",
            owner_table="SH.SALES",
            payload={"owner_table": "SH.SALES", "execute": True},
            now_epoch=1_700_000_010,
        )
        is True
    )

    payload = {"owner_table": "SH.SALES", "execute": True, "reset_backend_table": False}
    challenge = gate.issue_challenge(
        tool_name="execute_offload",
        owner_table="sh.sales",
        payload=payload,
        now_epoch=1_700_000_000,
    )
    assert isinstance(challenge, ConfirmationChallenge)
    assert challenge.tool_name == "execute_offload"
    assert challenge.owner_table == "SH.SALES"
    assert challenge.expires_at_epoch == 1_700_000_300
    assert challenge.expires_in_seconds == 300
    assert challenge.instructions

    assert (
        gate.verify_token(
            token=challenge.confirmation_token,
            tool_name="execute_offload",
            owner_table="SH.SALES",
            payload=payload,
            now_epoch=1_700_000_299,
        )
        is True
    )
    assert (
        gate.verify_token(
            token=challenge.confirmation_token,
            tool_name="execute_offload",
            owner_table="SH.SALES",
            payload=payload,
            now_epoch=1_700_000_300,
        )
        is False
    )
    assert (
        gate.verify_token(
            token=challenge.confirmation_token,
            tool_name="execute_offload",
            owner_table="SH.CUSTOMERS",
            payload=payload,
            now_epoch=1_700_000_100,
        )
        is False
    )
    assert (
        gate.verify_token(
            token=challenge.confirmation_token,
            tool_name="execute_offload",
            owner_table="SH.SALES",
            payload={**payload, "reset_backend_table": True},
            now_epoch=1_700_000_100,
        )
        is False
    )


def test_confirmation_gate_require_mcp_confirmation_mrtr_and_token_paths() -> None:
    """Verify require_mcp_confirmation bypasses non-MCP callers and enforces caller-scoped MRTR or signed tokens."""
    gate = ConfirmationGate(secret="unit-test-hmac-secret", ttl_seconds=300)
    payload = {"owner_table": "SH.SALES", "execute": True, "reset_backend_table": False}

    assert (
        gate.require_mcp_confirmation(
            tool_name="execute_offload",
            owner_table="SH.SALES",
            payload=payload,
        )
        is None
    )

    caller_a = AgentContext(identity=CallerIdentity(user_id="dba-a", auth_scheme="connection"))
    token_a = bind_agent_context(caller_a)
    try:
        challenge_res = gate.require_mcp_confirmation(
            tool_name="execute_offload",
            owner_table="sh.sales",
            payload=payload,
            now_epoch=1_700_000_000,
        )
    finally:
        reset_agent_context(token_a)

    assert isinstance(challenge_res, MCPInputRequired)
    assert "confirm" in challenge_res.input_requests
    assert challenge_res.input_requests["confirm"].method == "elicitation/create"
    assert challenge_res.state is not None
    issued_token = challenge_res.state["confirmation_token"]
    assert isinstance(issued_token, str)

    caller_b = AgentContext(
        identity=CallerIdentity(user_id="dba-b", auth_scheme="connection"),
        metadata={
            CONTINUATION_CONTEXT_KEY: MCPStepContinuation(
                state=challenge_res.state,
                input_responses={"confirm": {"action": "accept", "content": {"confirm": True}}},
            )
        },
    )
    token_b = bind_agent_context(caller_b)
    try:
        cross_caller_res = gate.require_mcp_confirmation(
            tool_name="execute_offload",
            owner_table="SH.SALES",
            payload=payload,
            now_epoch=1_700_000_100,
        )
    finally:
        reset_agent_context(token_b)
    assert isinstance(cross_caller_res, MCPInputRequired)
    assert cross_caller_res.state is not None
    assert "different caller" in str(cross_caller_res.state.get("rejection_reason") or "").lower()

    resumed_a = AgentContext(
        identity=CallerIdentity(user_id="dba-a", auth_scheme="connection"),
        metadata={
            CONTINUATION_CONTEXT_KEY: MCPStepContinuation(
                state=challenge_res.state,
                input_responses={"confirm": {"action": "accept", "content": {"confirm": True}}},
            )
        },
    )
    token_resumed = bind_agent_context(resumed_a)
    try:
        assert (
            gate.require_mcp_confirmation(
                tool_name="execute_offload",
                owner_table="SH.SALES",
                payload=payload,
                now_epoch=1_700_000_100,
            )
            is None
        )
    finally:
        reset_agent_context(token_resumed)

    header_ctx = AgentContext(
        identity=CallerIdentity(user_id="dba-a", auth_scheme="connection"),
        metadata={CONFIRMATION_HEADER: issued_token},
    )
    token_hdr = bind_agent_context(header_ctx)
    try:
        assert (
            gate.require_mcp_confirmation(
                tool_name="execute_offload",
                owner_table="SH.SALES",
                payload=payload,
                now_epoch=1_700_000_100,
            )
            is None
        )
    finally:
        reset_agent_context(token_hdr)

    token_tampered = bind_agent_context(caller_a)
    try:
        rejected_res = gate.require_mcp_confirmation(
            tool_name="execute_offload",
            owner_table="SH.CUSTOMERS",
            payload={"owner_table": "SH.CUSTOMERS", "execute": True, "reset_backend_table": False},
            confirmation_token=issued_token,
            now_epoch=1_700_000_100,
        )
    finally:
        reset_agent_context(token_tampered)
    assert isinstance(rejected_res, MCPInputRequired)
    assert rejected_res.state is not None
    assert rejected_res.state.get("rejection_reason")


@pytest.mark.anyio
async def test_confirmation_gate_and_mrtr_end_to_end_mutating_tool_enforcement() -> None:
    """Verify single-round-trip MRTR confirmation, dry-run bypass, cache invalidation gating, and HMAC tokens."""
    gate = ConfirmationGate(secret="e2e-mcp-secret", ttl_seconds=300)
    app, plugin, cache, store, _ = _build_mcp_app(confirmation_gate=gate)
    assert plugin.mcp_service is not None
    core = plugin.mcp_service

    caller_a = AgentContext(
        identity=CallerIdentity(user_id="dba-alpha", auth_scheme="connection"),
        metadata={
            "mcp_stateless_mode": True,
            "mcp_protocol_version": MCP_PROTOCOL_VERSION,
            "mcp_client_capabilities": {"elicitation": {"form": {}}},
        },
    )
    caller_b = AgentContext(
        identity=CallerIdentity(user_id="dba-beta", auth_scheme="connection"),
        metadata={
            "mcp_stateless_mode": True,
            "mcp_protocol_version": MCP_PROTOCOL_VERSION,
            "mcp_client_capabilities": {"elicitation": {"form": {}}},
        },
    )
    offload_args = {"data": {"owner_table": "SH.SALES", "execute": True}}

    try:
        mrtr_challenge = await _call_mcp_core(
            core,
            caller_a,
            req_id=1,
            name="execute_offload",
            arguments=offload_args,
        )
        assert mrtr_challenge["result"]["resultType"] == "input_required"
        request_state = mrtr_challenge["result"]["requestState"]
        assert "confirm" in mrtr_challenge["result"]["inputRequests"]
        assert store.get_active_job_for_table("SH.SALES") is None

        cross_caller_replay = await _call_mcp_core(
            core,
            caller_b,
            req_id=2,
            name="execute_offload",
            arguments=offload_args,
            request_state=request_state,
            input_responses={"confirm": {"action": "accept", "content": {"confirm": True}}},
        )
        assert "error" in cross_caller_replay
        assert store.get_active_job_for_table("SH.SALES") is None

        mrtr_confirmed = await _call_mcp_core(
            core,
            caller_a,
            req_id=3,
            name="execute_offload",
            arguments=offload_args,
            request_state=request_state,
            input_responses={"confirm": {"action": "accept", "content": {"confirm": True}}},
        )
        assert mrtr_confirmed["result"]["isError"] is False
        exec_id_1 = mrtr_confirmed["result"]["structuredContent"]["execution_id"]
        assert store.get_job_by_execution_id(exec_id_1) is not None

        dry_run_resp = await _call_mcp_core(
            core,
            caller_a,
            req_id=4,
            name="execute_offload",
            arguments={"data": {"owner_table": "SH.DRYRUN", "execute": False}},
        )
        assert dry_run_resp["result"]["isError"] is False
        assert store.get_job_by_execution_id(dry_run_resp["result"]["structuredContent"]["execution_id"]) is not None

        tampered = await _call_mcp_core(
            core,
            caller_a,
            req_id=5,
            name="execute_offload",
            arguments={"data": {"owner_table": "SH.CHANNELS", "execute": True, "confirmation_token": "9999999999.bad"}},
        )
        assert tampered["result"]["resultType"] == "input_required"
        assert store.get_active_job_for_table("SH.CHANNELS") is None

        preview_opts = OffloadOptions(owner_table="SH.CHANNELS", execute=True)
        signed_challenge = gate.issue_challenge(
            tool_name="execute_offload",
            owner_table="SH.CHANNELS",
            payload=preview_opts.to_params_dict(),
        )
        signed_resp = await _call_mcp_core(
            core,
            caller_a,
            req_id=6,
            name="execute_offload",
            arguments={
                "data": {
                    "owner_table": "SH.CHANNELS",
                    "execute": True,
                    "confirmation_token": signed_challenge.confirmation_token,
                }
            },
        )
        assert signed_resp["result"]["isError"] is False
        exec_id_2 = signed_resp["result"]["structuredContent"]["execution_id"]
        assert store.get_job_by_execution_id(exec_id_2) is not None

        await cache.set("tables:SH:SALES:columns", ["PROD_ID"])
        inv_challenge = await _call_mcp_core(
            core,
            caller_a,
            req_id=7,
            name="invalidate_listener_cache",
            arguments={"data": {"prefix": "tables:SH:SALES"}},
        )
        assert inv_challenge["result"]["resultType"] == "input_required"
        assert await cache.get("tables:SH:SALES:columns") == ["PROD_ID"]

        inv_confirmed = await _call_mcp_core(
            core,
            caller_a,
            req_id=8,
            name="invalidate_listener_cache",
            arguments={"data": {"prefix": "tables:SH:SALES"}},
            request_state=inv_challenge["result"]["requestState"],
            input_responses={"confirm": {"action": "accept", "content": {"confirm": True}}},
        )
        assert inv_confirmed["result"]["isError"] is False
        assert await cache.get("tables:SH:SALES:columns") is None

        await cache.set("tables:SH:SALES:columns", ["PROD_ID"])
        rest_inv = await _dispatch_http(
            app,
            "POST",
            "/api/system/cache/invalidate/",
            headers=[("content-type", "application/json")],
            body_bytes=encode_json_bytes({"prefix": "tables:SH:SALES"}),
        )
        assert rest_inv.status == 200
        assert await cache.get("tables:SH:SALES:columns") is None
    finally:
        await _close_app_resources(app, plugin, cache)


@pytest.mark.anyio
async def test_mcp_console_key_authentication_enforcement() -> None:
    """Verify POST /mcp enforces x-goe-console-key and Bearer auth while /.well-known/mcp.json stays public."""
    secured_settings = msgspec.structs.replace(
        settings, shared_token="mcp-secret-token", mcp_task_cache_url="memory://"
    )
    app, plugin, cache, _store, _gate = _build_mcp_app(active_settings=secured_settings)
    try:
        with patch("goe.listener.security.settings", secured_settings):
            well_known = await _dispatch_http(app, "GET", "/.well-known/mcp.json")
            assert well_known.status == 200

            unauth = await _post_mcp(app, "tools/list", req_id=1)
            assert unauth.status == 401

            wrong = await _post_mcp(app, "tools/list", req_id=2, extra_headers=[(API_KEY_HEADER, "wrong-key")])
            assert wrong.status == 401

            valid_key = await _post_mcp(
                app,
                "tools/list",
                req_id=3,
                extra_headers=[(API_KEY_HEADER, "mcp-secret-token")],
            )
            assert valid_key.status == 200
            assert "tools" in decode_json(valid_key.body)["result"]

            valid_bearer = await _post_mcp(
                app,
                "tools/list",
                req_id=4,
                extra_headers=[("authorization", "Bearer mcp-secret-token")],
            )
            assert valid_bearer.status == 200
            assert "tools" in decode_json(valid_bearer.body)["result"]
    finally:
        await _close_app_resources(app, plugin, cache)


def test_offload_options_strips_confirmation_token_from_params_dict() -> None:
    """Verify OffloadOptions.to_params_dict strips confirmation_token before EXPECTED_OFFLOAD_ARGS validation."""
    opts = OffloadOptions(owner_table="SH.SALES", execute=True, confirmation_token="1700000300.deadbeef")
    params = opts.to_params_dict()
    assert "confirmation_token" not in params
    assert params["owner_table"] == "SH.SALES"


def test_otel_hooks_are_purely_observational() -> None:
    """Verify before_mcp_tool_call and after_mcp_tool_call record spans cleanly without enforcing confirmation."""
    ensure_observability()
    request = SimpleNamespace(state=SimpleNamespace(), headers={})
    before_mcp_tool_call("execute_offload", {"data": {"owner_table": "SH.SALES", "execute": True}}, request)
    after_mcp_tool_call(
        "execute_offload",
        {"data": {"owner_table": "SH.SALES", "execute": True}},
        request,
        result={"status": "QUEUED"},
        exception=None,
        duration=0.01,
    )


def _make_mock_system_service() -> MagicMock:
    """Build a deterministic SystemService mock for MCP tools and goe:// resources."""
    mock_service = MagicMock()
    raw_uuid = UUID(_SAMPLE_EXECUTION_ID).bytes
    sample_table_status = TableStatusReport(
        schema_name="SH",
        table_name="SALES",
        target_schema="sh_bq",
        target_table="sales",
        offload_type="INCREMENTAL",
        source_rows=100,
        source_bytes=2048,
        offloaded_rows=50,
        offloaded_bytes=1024,
        reclaimable_bytes=1024,
    )
    sample_meta = OffloadMetadata(
        offloaded_owner="SH",
        offloaded_table="SALES",
        backend_owner="sh_bq",
        backend_table="sales",
        offload_type="INCREMENTAL",
    )

    mock_service.check_connectivity.return_value = ConnectivityReport(
        environment_summary="ORACLE -> BIGQUERY",
        results=(CheckResult(name="frontend", category="frontend", status="passed", duration_ms=1.5),),
    )
    mock_service.generate_listener_endpoint_id.return_value = _SAMPLE_EXECUTION_ID
    mock_service.generate_listener_group_id.return_value = "00000000-0000-0000-0000-000000000002"
    mock_service.get_db_unique_name.return_value = "ORCL"
    mock_service.get_version.return_value = "2.4.0"
    mock_service.get_frontend_type.return_value = "ORACLE"
    mock_service.get_backend_type.return_value = "BIGQUERY"

    async def _empty_endpoints() -> list[str]:
        return []

    mock_service.get_active_listener_endpoints = _empty_endpoints
    mock_service.get_status_report.return_value = StatusReportEnvelope(
        generated_at="2026-12-01T00:00:00+00:00",
        database_name="ORCL",
        total_tables=1,
        total_source_bytes=2048,
        total_offloaded_bytes=1024,
        total_reclaimable_bytes=1024,
        tables=(sample_table_status,),
    )
    mock_service.get_schemas.return_value = [
        {"schema_name": "SH", "hybrid_schema_exists": True, "table_count": 1, "schema_size_in_bytes": 2048.0}
    ]
    mock_service.get_schema_tables.return_value = [
        {"table_name": "SALES", "offload_status": "OFFLOADED", "table_size_in_bytes": 2048.0}
    ]
    mock_service.get_table_columns.return_value = [
        {"column_name": "PROD_ID", "data_type": "NUMBER", "data_precision": 10, "data_scale": 0, "is_nullable": False}
    ]
    mock_service.get_table_partitions.return_value = [
        {"partition_name": "P_2026_01", "partition_position": 1, "high_value": "2026-02-01"}
    ]
    mock_service.get_table_subpartitions.return_value = []
    mock_service.get_table_offload_status.return_value = sample_table_status
    mock_service.preview_schema_drift.return_value = SchemaDiff(
        schema_name="SH",
        table_name="SALES",
        target_schema="sh_bq",
        target_table="sales",
        additions=(ColumnAddition(column_name="PROMO_CODE", source_type="VARCHAR2(30)", target_type="STRING"),),
        ddl_statements=("ALTER TABLE `sh_bq`.`sales` ADD COLUMN `promo_code` STRING",),
    )
    mock_service.get_table_offload_metadata.return_value = sample_meta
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
    mock_service.get_command_execution_steps.return_value = []
    mock_service.get_dfs_client.return_value = None
    return mock_service


def _build_mcp_app(
    *,
    active_settings: ListenerSettings | None = None,
    task_store: CacheMCPTaskStore | None = None,
    confirmation_gate: ConfirmationGate | None = None,
) -> tuple[Vertebra, GOEAgentPlugin, ListenerCache, Any, ConfirmationGate]:
    """Assemble a native Vertebra app mounting all Listener controllers, SecurityPlugin, and GOEAgentPlugin."""
    cfg = (
        active_settings
        if active_settings is not None
        else ListenerSettings(global_config=None, mcp_task_cache_url="memory://")
    )
    svc = _make_mock_system_service()
    ops = MagicMock()
    cache = ListenerCache(cache_url="memory://")
    store = make_fake_oracle_job_store()
    now = datetime.now(UTC)
    store.upsert_heartbeat(
        NodeHeartbeat(
            endpoint_id=_SAMPLE_EXECUTION_ID,
            listener_group_id="00000000-0000-0000-0000-000000000002",
            host_url="https://listener-1.internal:8000",
            worker_role="listener",
            updated_at=now,
            expires_at=now + timedelta(seconds=60),
            version="2.4.0",
        )
    )
    gate = confirmation_gate if confirmation_gate is not None else ConfirmationGate(cfg)
    plugin = build_agent_plugin(
        cfg,
        task_store=task_store,
        confirmation_gate=gate,
    )
    app = Vertebra(
        route_handlers=[
            SystemController,
            SchemasController,
            TablesController,
            OrchestrationController,
            GOEResourcesController,
        ],
        plugins=[
            build_security_plugin(cfg),
            ProblemDetailsPlugin(),
            plugin,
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
    for hook in app._startup_hooks:
        hook()
    return app, plugin, cache, store, gate


async def _close_app_resources(app: Vertebra, plugin: GOEAgentPlugin, cache: ListenerCache) -> None:
    """Cleanly release MCPCore, CacheMCPTaskStore, and ListenerCache handles after a test."""
    if plugin.mcp_service is not None:
        await plugin.mcp_service.aclose()
    await plugin.task_store.aclose()
    await cache.aclose()
    if app.app_di_context is not None:
        await app.app_di_context.aclose()


async def _dispatch_http(
    app: Vertebra,
    method: str,
    path: str,
    *,
    headers: list[tuple[str, str]] | None = None,
    body_bytes: bytes = b"",
) -> Response:
    """Dispatch one native Vertebra HTTP request through RouterTable, guards, DI, and before_send hooks."""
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

    req = Request.from_parts(
        method.upper(),
        path,
        body=body_bytes,
        headers=list(headers or []),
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
        elif isinstance(raw, tuple) and len(raw) == 3:
            status_code, resp_headers, resp_body = raw
            hdr_list = list(resp_headers.items()) if isinstance(resp_headers, dict) else list(resp_headers)
            response = Response(
                status=int(status_code),
                body=bytes(resp_body),
                headers=hdr_list,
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


async def _post_mcp(
    app: Vertebra,
    method: str,
    *,
    req_id: int = 1,
    mcp_name: str | None = None,
    extra_headers: list[tuple[str, str]] | None = None,
    client_capabilities: dict[str, Any] | None = None,
    extra_params: dict[str, Any] | None = None,
) -> Response:
    """Send one MCP 2026-07-28 JSON-RPC request over POST /mcp through native Vertebra dispatch."""
    params: dict[str, Any] = {
        "_meta": {
            "io.modelcontextprotocol/protocolVersion": MCP_PROTOCOL_VERSION,
            "io.modelcontextprotocol/clientCapabilities": client_capabilities or {},
        }
    }
    if extra_params:
        params.update(extra_params)
    headers: list[tuple[str, str]] = [
        *_MCP_BASE_HEADERS,
        ("mcp-method", method),
    ]
    if mcp_name is not None:
        headers.append(("mcp-name", mcp_name))
    if extra_headers:
        headers.extend(extra_headers)
    payload = {
        "jsonrpc": "2.0",
        "id": req_id,
        "method": method,
        "params": params,
    }
    return await _dispatch_http(app, "POST", "/mcp", headers=headers, body_bytes=encode_json_bytes(payload))


async def _call_mcp_core(
    core: Any,
    caller: AgentContext,
    *,
    req_id: int,
    name: str,
    arguments: dict[str, Any],
    meta: dict[str, Any] | None = None,
    request_state: str | None = None,
    input_responses: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Dispatch one JSON-RPC tools/call request directly through MCPCore.handle_payload."""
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
