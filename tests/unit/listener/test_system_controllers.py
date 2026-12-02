# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for SystemController, SchemasController, and TablesController on native Vertebra."""

from __future__ import annotations

import inspect
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock, patch
from urllib.parse import urlencode

import msgspec
import pytest
from vertebra import HTTPException, ProblemDetailsPlugin, Provider, Vertebra
from vertebra._vertebra import Request, Response
from vertebra.agent import AgentContext, AgentPlugin, AgentPluginConfig, CallerIdentity
from vertebra.agent.core.context import bind_agent_context, reset_agent_context
from vertebra.agent.mcp import MCPConfig, MCPInputRequired
from vertebra.server._dispatch import compile_handler_spec
from vertebra.server._exception_policy import (
    ExceptionDispatchContext,
    apply_before_send_async,
    handle_exception_async,
)
from vertebra.server._routing import RouterTable

from goe.connect.models import CheckResult, ConnectivityReport
from goe.listener import schemas
from goe.listener.cache import ListenerCache
from goe.listener.config import settings
from goe.listener.controllers.schemas import SchemasController
from goe.listener.controllers.system import (
    CacheInvalidationRequest,
    CacheInvalidationResponse,
    SystemController,
)
from goe.listener.controllers.tables import TablesController
from goe.listener.exceptions import generic_exception_handler, http_exception_handler
from goe.listener.jobs.models import NodeHeartbeat
from goe.listener.mcp import ConfirmationGate
from goe.listener.security import API_KEY_HEADER, build_security_plugin
from goe.orchestration.execution_id import ExecutionId
from goe.persistence.models import OffloadMetadata
from goe.report.models import StatusReportEnvelope, TableStatusReport
from goe.serializers import decode_json, encode_json_bytes
from goe.sync.differ import ColumnAddition, SchemaDiff
from tests.unit.listener.conftest import make_fake_oracle_job_store


@pytest.mark.anyio
async def test_public_status_probes_get_and_head_without_auth() -> None:
    """Verify GET and HEAD /api/system/status/ remain public even when shared_token is configured."""
    secured_settings = msgspec.structs.replace(settings, shared_token="secret-token-123")
    app, _agent, cache = _build_controllers_app()
    try:
        with patch("goe.listener.security.settings", secured_settings):
            get_resp = await _dispatch_async(app, "GET", "/api/system/status/")
            assert get_resp.status == 200
            assert decode_json(get_resp.body) == {"status": "OK"}

            head_resp = await _dispatch_async(app, "HEAD", "/api/system/status/")
            assert head_resp.status == 200
            assert head_resp.body == b""
    finally:
        await cache.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", "/api/system/connectivity/", None),
        ("GET", "/api/system/config/", None),
        ("GET", "/api/system/reports/status/", None),
        ("POST", "/api/system/cache/invalidate/", {"prefix": "tables:SH:SALES"}),
        ("GET", "/api/system/schemas/", None),
        ("GET", "/api/system/schemas/SH/", None),
        ("GET", "/api/system/schemas/SH/SALES/columns/", None),
    ],
)
async def test_protected_routes_enforce_console_key_and_bearer_auth(
    method: str,
    path: str,
    body: dict[str, Any] | None,
) -> None:
    """Verify protected System, Schemas, and Tables routes reject missing/invalid tokens and accept valid tokens."""
    mock_service = _make_mock_system_service()
    secured_settings = msgspec.structs.replace(settings, shared_token="secret-token-123")
    app, _agent, cache = _build_controllers_app(system_service=mock_service)
    try:
        with patch("goe.listener.security.settings", secured_settings):
            unauth = await _dispatch_async(app, method, path, json_body=body)
            assert unauth.status == 401

            wrong = await _dispatch_async(
                app,
                method,
                path,
                headers=[(API_KEY_HEADER, "wrong-token")],
                json_body=body,
            )
            assert wrong.status == 401

            valid_key = await _dispatch_async(
                app,
                method,
                path,
                headers=[(API_KEY_HEADER, "secret-token-123")],
                json_body=body,
            )
            assert valid_key.status == 200

            valid_bearer = await _dispatch_async(
                app,
                method,
                path,
                headers=[("Authorization", "Bearer secret-token-123")],
                json_body=body,
            )
            assert valid_bearer.status == 200
    finally:
        await cache.aclose()


@pytest.mark.anyio
async def test_system_connectivity_config_and_status_report_endpoints() -> None:
    """Verify /connectivity/, /config/ with heartbeats and cached db_unique_name, and /reports/status/."""
    mock_service = _make_mock_system_service()
    store = make_fake_oracle_job_store()
    now = datetime.now(UTC)
    store.upsert_heartbeat(
        NodeHeartbeat(
            endpoint_id="00000000-0000-0000-0000-000000000001",
            listener_group_id="00000000-0000-0000-0000-000000000002",
            host_url="https://listener-1.internal:8000",
            worker_role="listener",
            updated_at=now,
            expires_at=now + timedelta(seconds=60),
            version="2.4.0",
        )
    )
    app, _agent, cache = _build_controllers_app(system_service=mock_service, job_store=store)
    try:
        conn_resp = await _dispatch_async(app, "GET", "/api/system/connectivity/")
        assert conn_resp.status == 200
        conn_body = decode_json(conn_resp.body)
        assert conn_body["environment_summary"] == "ORACLE -> BIGQUERY"
        assert conn_body["results"][0]["name"] == "frontend"
        assert conn_body["results"][0]["status"] == "passed"

        cfg_resp_1 = await _dispatch_async(app, "GET", "/api/system/config/")
        assert cfg_resp_1.status == 200
        cfg_body = decode_json(cfg_resp_1.body)
        assert cfg_body["endpoint_id"] == "00000000-0000-0000-0000-000000000001"
        assert cfg_body["listener_group_id"] == "00000000-0000-0000-0000-000000000002"
        assert cfg_body["db_unique_name"] == "ORCL"
        assert cfg_body["active_listeners"] == ["https://listener-1.internal:8000"]
        assert cfg_body["frontend_type"] == "ORACLE"
        assert cfg_body["backend_type"] == "BIGQUERY"

        cfg_resp_2 = await _dispatch_async(app, "GET", "/api/system/config/")
        assert cfg_resp_2.status == 200
        assert mock_service.get_db_unique_name.call_count == 1

        report_resp = await _dispatch_async(
            app,
            "GET",
            "/api/system/reports/status/",
            query={"schema_name": "SH", "demo": "true"},
        )
        assert report_resp.status == 200
        report_body = decode_json(report_resp.body)
        assert report_body["database_name"] == "ORCL"
        assert report_body["total_tables"] == 1
        mock_service.get_status_report.assert_called_once_with(
            schema_name="SH",
            table_name=None,
            demo=True,
        )
    finally:
        await cache.aclose()


@pytest.mark.anyio
async def test_cached_schema_and_table_routes_and_missing_metadata_404() -> None:
    """Verify schema/table endpoints populate ListenerCache, serve cache hits, and return 404 when missing."""
    mock_service = _make_mock_system_service()
    gate = MagicMock()
    app, _agent, cache = _build_controllers_app(system_service=mock_service, confirmation_gate=gate)
    try:
        schemas_1 = await _dispatch_async(app, "GET", "/api/system/schemas/")
        schemas_2 = await _dispatch_async(app, "GET", "/api/system/schemas/")
        assert schemas_1.status == 200
        assert schemas_2.status == 200
        assert decode_json(schemas_2.body)["results"][0]["schema_name"] == "SH"
        assert mock_service.get_schemas.call_count == 1

        tables_1 = await _dispatch_async(app, "GET", "/api/system/schemas/SH/")
        tables_2 = await _dispatch_async(app, "GET", "/api/system/schemas/SH/")
        assert tables_1.status == 200
        assert tables_2.status == 200
        assert decode_json(tables_2.body)["results"][0]["table_name"] == "SALES"
        assert mock_service.get_schema_tables.call_count == 1

        cols_1 = await _dispatch_async(app, "GET", "/api/system/schemas/SH/SALES/columns/")
        cols_2 = await _dispatch_async(app, "GET", "/api/system/schemas/SH/SALES/columns/")
        assert cols_1.status == 200
        assert cols_2.status == 200
        assert decode_json(cols_2.body)["results"][0]["column_name"] == "PROD_ID"
        assert mock_service.get_table_columns.call_count == 1

        parts_1 = await _dispatch_async(app, "GET", "/api/system/schemas/SH/SALES/partitions/")
        parts_2 = await _dispatch_async(app, "GET", "/api/system/schemas/SH/SALES/partitions/")
        assert parts_1.status == 200
        assert parts_2.status == 200
        parts_body = decode_json(parts_2.body)
        assert parts_body["count"] == 1
        assert parts_body["results"][0]["partition_name"] == "P_2026_01"
        assert parts_body["results"][0]["subpartitions"][0]["subpartition_name"] == "SP_2026_01_A"
        assert mock_service.get_table_partitions.call_count == 1
        assert mock_service.get_table_subpartitions.call_count == 1

        status_resp = await _dispatch_async(app, "GET", "/api/system/schemas/SH/SALES/status/")
        assert status_resp.status == 200
        assert decode_json(status_resp.body)["table_name"] == "SALES"

        drift_resp = await _dispatch_async(app, "GET", "/api/system/schemas/SH/SALES/drift/")
        assert drift_resp.status == 200
        drift_body = decode_json(drift_resp.body)
        assert drift_body["target_schema"] == "sh_bq"
        assert drift_body["additions"][0]["column_name"] == "NEW_COL"
        mock_service.preview_schema_drift.assert_called_once_with("SH", "SALES", confirmation_gate=gate)

        meta_1 = await _dispatch_async(app, "GET", "/api/system/schemas/SH/SALES/metadata/")
        meta_2 = await _dispatch_async(app, "GET", "/api/system/schemas/SH/SALES/metadata/")
        assert meta_1.status == 200
        assert meta_2.status == 200
        meta_body = decode_json(meta_2.body)
        assert meta_body["offloaded_owner"] == "SH"
        assert meta_body["offloaded_table"] == "SALES"
        assert meta_body["backend_owner"] == "sh_bq"
        assert mock_service.get_table_offload_metadata.call_count == 1

        missing_resp = await _dispatch_async(app, "GET", "/api/system/schemas/SH/UNKNOWN/metadata/")
        assert missing_resp.status == 404
        assert "SH.UNKNOWN" in decode_json(missing_resp.body)["detail"]
    finally:
        await cache.aclose()


@pytest.mark.anyio
async def test_invalidate_listener_cache_endpoint_prefix_and_full_clear() -> None:
    """Verify POST /api/system/cache/invalidate/ evicts prefix-matched entries and clears all on empty prefix."""
    mock_service = _make_mock_system_service()
    app, _agent, cache = _build_controllers_app(system_service=mock_service)
    try:
        assert (await _dispatch_async(app, "GET", "/api/system/schemas/")).status == 200
        assert (await _dispatch_async(app, "GET", "/api/system/schemas/SH/SALES/columns/")).status == 200
        assert (await _dispatch_async(app, "GET", "/api/system/schemas/SH/SALES/partitions/")).status == 200
        assert mock_service.get_schemas.call_count == 1
        assert mock_service.get_table_columns.call_count == 1

        prefix_resp = await _dispatch_async(
            app,
            "POST",
            "/api/system/cache/invalidate/",
            json_body={"prefix": "tables:SH:SALES"},
        )
        assert prefix_resp.status == 200
        prefix_payload = decode_json(prefix_resp.body, target_type=CacheInvalidationResponse)
        assert prefix_payload.prefix == "tables:SH:SALES"
        assert prefix_payload.evicted == 2

        assert (await _dispatch_async(app, "GET", "/api/system/schemas/")).status == 200
        assert mock_service.get_schemas.call_count == 1
        assert (await _dispatch_async(app, "GET", "/api/system/schemas/SH/SALES/columns/")).status == 200
        assert mock_service.get_table_columns.call_count == 2

        clear_resp = await _dispatch_async(
            app,
            "POST",
            "/api/system/cache/invalidate/",
            json_body={},
        )
        assert clear_resp.status == 200
        clear_payload = decode_json(clear_resp.body, target_type=CacheInvalidationResponse)
        assert clear_payload.prefix is None
        assert clear_payload.evicted >= 2

        assert (await _dispatch_async(app, "GET", "/api/system/schemas/")).status == 200
        assert mock_service.get_schemas.call_count == 2

        empty_body_resp = await _dispatch_async(app, "POST", "/api/system/cache/invalidate/")
        assert empty_body_resp.status == 200
        empty_payload = decode_json(empty_body_resp.body, target_type=CacheInvalidationResponse)
        assert empty_payload.prefix is None
        assert empty_payload.evicted >= 1
    finally:
        await cache.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "tool_name",
    [
        "check_connectivity",
        "get_listener_config",
        "generate_status_report",
        "get_offloadable_schemas",
        "get_offloadable_tables",
        "get_table_columns",
        "get_table_partitions",
        "get_table_offload_status",
        "preview_schema_drift",
        "get_table_offload_metadata",
    ],
)
async def test_mcp_read_only_tool_discovery_metadata(tool_name: str) -> None:
    """Verify AgentPlugin discovers every read-only controller @mcp_tool with readOnlyHint=True."""
    _app, agent_plugin, cache = _build_controllers_app()
    try:
        tool = agent_plugin.mcp_registry.get_tool(tool_name)
        assert tool is not None
        assert tool.requires_confirmation is False
        assert tool.annotations["readOnlyHint"] is True
    finally:
        await cache.aclose()


@pytest.mark.anyio
async def test_mcp_invalidate_cache_uses_handler_confirmation_and_health_excluded() -> None:
    """Verify invalidate_listener_cache uses shared schemas, single-gate MRTR confirmation, and excludes health probes."""
    assert CacheInvalidationRequest is schemas.CacheInvalidationRequest
    assert CacheInvalidationResponse is schemas.CacheInvalidationResponse
    assert not hasattr(schemas, "SchemaDriftPreview")

    _app, agent_plugin, cache = _build_controllers_app()
    try:
        registered_tools = {tool.name: tool for tool in agent_plugin.mcp_registry.list_tools()}
        assert "invalidate_listener_cache" in registered_tools
        assert "health_check" not in registered_tools
        assert "health_check_head" not in registered_tools

        inv_tool = registered_tools["invalidate_listener_cache"]
        assert inv_tool.requires_confirmation is False
        assert inv_tool.annotations["readOnlyHint"] is False
        assert inv_tool.annotations["idempotentHint"] is True

        req_dto = CacheInvalidationRequest(prefix="tables:SH:SALES", confirmation_token="tok-1")
        assert req_dto.prefix == "tables:SH:SALES"
        assert req_dto.confirmation_token == "tok-1"

        ctrl = SystemController()
        gate = ConfirmationGate(secret="sys-ctrl-secret")
        caller = AgentContext(identity=CallerIdentity(user_id="dba-sys", auth_scheme="connection"))
        token = bind_agent_context(caller)
        try:
            challenged = await ctrl.invalidate_listener_cache(
                listener_cache=cache,
                confirmation_gate=gate,
                data=CacheInvalidationRequest(prefix="tables:SH:SALES"),
            )
            assert isinstance(challenged, MCPInputRequired)
        finally:
            reset_agent_context(token)
    finally:
        await cache.aclose()


def _make_mock_system_service() -> MagicMock:
    """Build a MagicMock standing in for SystemService across controller behavior tests."""
    mock_service = MagicMock()
    exec_id = ExecutionId.from_str("00000000-0000-0000-0000-000000000042")
    sample_meta = OffloadMetadata(
        offloaded_owner="SH",
        offloaded_table="SALES",
        backend_owner="sh_bq",
        backend_table="sales",
        offload_type="INCREMENTAL",
        incremental_key="TIME_ID",
        incremental_high_value="TIMESTAMP' 2026-01-01 00:00:00'",
        incremental_range="PARTITION",
        command_execution=exec_id,
    )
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
        reclaimable_rows=50,
        reclaimable_bytes=1024,
    )
    mock_service.check_connectivity.return_value = ConnectivityReport(
        environment_summary="ORACLE -> BIGQUERY",
        results=(CheckResult(name="frontend", category="frontend", status="passed", duration_ms=1.5),),
        total_duration_ms=1.5,
    )
    mock_service.generate_listener_endpoint_id.return_value = "00000000-0000-0000-0000-000000000001"
    mock_service.generate_listener_group_id.return_value = "00000000-0000-0000-0000-000000000002"
    mock_service.get_db_unique_name.return_value = "ORCL"
    mock_service.get_version.return_value = "2.4.0"
    mock_service.get_frontend_type.return_value = "ORACLE"
    mock_service.get_backend_type.return_value = "BIGQUERY"

    async def _empty_active_endpoints() -> list[str]:
        return []

    mock_service.get_active_listener_endpoints = _empty_active_endpoints
    mock_service.get_status_report.return_value = StatusReportEnvelope(
        generated_at="2026-10-29T00:00:00+00:00",
        database_name="ORCL",
        total_tables=1,
        total_source_bytes=2048,
        total_offloaded_bytes=1024,
        total_reclaimable_bytes=1024,
        tables=(sample_table_status,),
    )
    mock_service.get_schemas.return_value = [
        {"schema_name": "SH", "hybrid_schema_exists": True, "table_count": 5, "schema_size_in_bytes": 1024.0}
    ]
    mock_service.get_schema_tables.return_value = [
        {"table_name": "SALES", "offload_status": "OFFLOADED", "table_size_in_bytes": 1024.0}
    ]
    mock_service.get_table_columns.return_value = [
        {"column_name": "PROD_ID", "data_type": "NUMBER", "data_precision": 10, "data_scale": 0, "is_nullable": False}
    ]
    mock_service.get_table_partitions.return_value = [
        {"partition_name": "P_2026_01", "partition_position": 1, "high_value": "2026-02-01"}
    ]
    mock_service.get_table_subpartitions.return_value = [
        {
            "partition_name": "P_2026_01",
            "subpartition_name": "SP_2026_01_A",
            "subpartition_position": 1,
            "high_value": "REGION_A",
        }
    ]
    mock_service.get_table_offload_status.return_value = sample_table_status
    mock_service.preview_schema_drift.return_value = SchemaDiff(
        schema_name="SH",
        table_name="SALES",
        target_schema="sh_bq",
        target_table="sales",
        additions=(ColumnAddition(column_name="NEW_COL", source_type="VARCHAR2(64)", target_type="STRING"),),
        ddl_statements=("ALTER TABLE `sh_bq`.`sales` ADD COLUMN `new_col` STRING",),
    )
    mock_service.get_table_offload_metadata.side_effect = lambda schema_name, table_name: (
        sample_meta if (schema_name.upper(), table_name.upper()) == ("SH", "SALES") else None
    )
    return mock_service


def _build_controllers_app(
    *,
    system_service: Any | None = None,
    listener_cache: ListenerCache | None = None,
    job_store: Any | None = None,
    confirmation_gate: Any | None = None,
) -> tuple[Vertebra, AgentPlugin, ListenerCache]:
    """Assemble a native Vertebra app mounting System, Schemas, and Tables controllers with security and MCP."""
    svc = system_service if system_service is not None else _make_mock_system_service()
    cache = listener_cache if listener_cache is not None else ListenerCache(cache_url="memory://")
    store = job_store if job_store is not None else make_fake_oracle_job_store()
    gate = confirmation_gate if confirmation_gate is not None else MagicMock()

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
            "listener_cache": Provider.value(cache, key="listener_cache", scope="app"),
            "job_store": Provider.value(store, key="job_store", scope="app"),
            "confirmation_gate": Provider.value(gate, key="confirmation_gate", scope="app"),
        },
        exception_handlers={
            HTTPException: http_exception_handler,
            Exception: generic_exception_handler,
        },
    )
    app.register(SystemController)
    app.register(SchemasController)
    app.register(TablesController)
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
