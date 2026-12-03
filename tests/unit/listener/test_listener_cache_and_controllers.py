# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for ListenerCache, ListenerCacheSink, and refactored native Vertebra Listener controllers."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch
from urllib.parse import urlencode

import pytest
from vertebra import MethodNotAllowedException, NotFoundException, Provider, Vertebra
from vertebra._vertebra import Request, Response
from vertebra.server._dispatch import compile_handler_spec
from vertebra.server._exception_policy import (
    ExceptionDispatchContext,
    apply_before_send_async,
    handle_exception_async,
)
from vertebra.server._routing import RouterTable

from goe.listener.app import create_app
from goe.listener.cache import ListenerCache, ListenerCacheSink
from goe.listener.services.system import SystemService
from goe.platform.locking import OrchestrationLockTimeout
from goe.serializers import decode_json, encode_json_bytes
from tests.unit.listener.conftest import make_fake_oracle_job_store


@pytest.mark.anyio
async def test_listener_cache_lru_ttl_singleflight_and_sink_invalidation() -> None:
    """Verify ListenerCache LRU eviction, monotonic TTL, singleflight coalescing, and sink prefix invalidation."""
    cache = ListenerCache(max_entries=2, default_ttl_seconds=60.0, cache_url="memory://")
    invalidation_cache = ListenerCache(max_entries=16, default_ttl_seconds=60.0, cache_url="memory://")
    try:
        await cache.set("k1", "v1")
        await cache.set("k2", "v2")
        assert await cache.get("k1") == "v1"
        await cache.set("k3", "v3")
        assert await cache.get("k2") is None
        assert await cache.get("k1") == "v1"
        assert await cache.get("k3") == "v3"

        await cache.set("short", "ephemeral", ttl_seconds=0.0)
        assert await cache.get("short") is None

        call_count = 0

        async def slow_loader() -> dict[str, int]:
            nonlocal call_count
            call_count += 1
            await asyncio.sleep(0.03)
            return {"loaded": call_count}

        concurrent_results = await asyncio.gather(*(cache.get_or_load("schemas:all", slow_loader) for _ in range(10)))
        assert call_count == 1
        assert all(item == {"loaded": 1} for item in concurrent_results)

        await invalidation_cache.set("executions:list:steps=0", ["exec-1"])
        await invalidation_cache.set("schemas:SH:tables", ["SALES"])
        await invalidation_cache.set("tables:SH:SALES:columns", ["PROD_ID"])
        await invalidation_cache.set("tables:HR:EMPLOYEES:columns", ["EMP_ID"])

        sink = ListenerCacheSink(invalidation_cache, owner_table="sh.sales")
        sink.emit(SimpleNamespace(kind="step_finished"))

        assert await invalidation_cache.get("executions:list:steps=0") is None
        assert await invalidation_cache.get("schemas:SH:tables") is None
        assert await invalidation_cache.get("tables:SH:SALES:columns") is None
        assert await invalidation_cache.get("tables:HR:EMPLOYEES:columns") == ["EMP_ID"]
        sink.close()
    finally:
        await cache.aclose()
        await invalidation_cache.aclose()


@pytest.mark.anyio
async def test_post_offload_enqueues_durable_job_and_returns_409_on_conflict() -> None:
    """Verify POST /api/orchestration/offload/ enqueues into JobStore and returns 409 on lock or duplicate job."""
    store = make_fake_oracle_job_store()
    cache = ListenerCache(cache_url="memory://")
    app = create_app(
        dependencies={
            "job_store": Provider.value(store, key="job_store", scope="app"),
            "listener_cache": Provider.value(cache, key="listener_cache", scope="app"),
        },
    )

    async with _NativeAppClient(app) as client:
        with patch("goe.listener.utils.orchestrate.check_for_running_command", return_value=False):
            first = await client.post("/api/orchestration/offload/", json={"owner_table": "SH.SALES", "execute": True})
            assert first.status in (200, 201)
            exec_id = decode_json(first.body)["execution_id"]
            assert store.get_job_by_execution_id(exec_id) is not None

            dup = await client.post("/api/orchestration/offload/", json={"owner_table": "sh.sales", "execute": True})
            assert dup.status == 409
            assert "SH.SALES" in decode_json(dup.body)["detail"]

        mock_lock = MagicMock()
        mock_lock.acquire.side_effect = OrchestrationLockTimeout("locked")
        with patch("goe.listener.utils.orchestrate.orchestration_lock_for_table", return_value=mock_lock):
            locked = await client.post(
                "/api/orchestration/offload/",
                json={"owner_table": "SH.CUSTOMERS", "execute": True},
            )
            assert locked.status == 409
            assert "SH.CUSTOMERS" in decode_json(locked.body)["detail"]


@pytest.mark.anyio
async def test_execution_log_path_containment_bounded_read_and_gcs_support(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify execution-log endpoint enforces OFFLOAD_LOGDIR containment, is_file=False when missing, and gs:// reads."""
    log_dir = tmp_path / "logs"
    log_dir.mkdir(parents=True)
    monkeypatch.setenv("OFFLOAD_LOGDIR", str(log_dir))

    mock_service = MagicMock(spec=SystemService)
    mock_dfs = MagicMock()
    mock_service.get_dfs_client.return_value = mock_dfs
    cache = ListenerCache(cache_url="memory://")
    store = make_fake_oracle_job_store()

    app = create_app(
        dependencies={
            "system_service": Provider.value(mock_service, key="system_service", scope="app"),
            "listener_cache": Provider.value(cache, key="listener_cache", scope="app"),
            "job_store": Provider.value(store, key="job_store", scope="app"),
        },
    )

    exec_id = "00000000-0000-0000-0000-000000000001"
    async with _NativeAppClient(app) as client:
        mock_service.get_command_execution.return_value = {
            "execution_id": exec_id,
            "command_log_path": str(log_dir / "missing_offload.log"),
        }
        missing_resp = await client.get(f"/api/orchestration/executions/{exec_id}/execution-log/")
        assert missing_resp.status == 200
        assert decode_json(missing_resp.body)["is_file"] is False

        outside_file = tmp_path / "secret.txt"
        outside_file.write_text("top-secret", encoding="utf-8")
        mock_service.get_command_execution.return_value = {
            "execution_id": exec_id,
            "command_log_path": str(outside_file),
        }
        traversal_resp = await client.get(f"/api/orchestration/executions/{exec_id}/execution-log/")
        assert traversal_resp.status == 403

        valid_log = log_dir / "offload_sh_sales.log"
        valid_log.write_text("line-1\nline-2\n", encoding="utf-8")
        mock_service.get_command_execution.return_value = {
            "execution_id": exec_id,
            "command_log_path": str(valid_log),
        }
        valid_resp = await client.get(f"/api/orchestration/executions/{exec_id}/execution-log/")
        assert valid_resp.status == 200
        body = decode_json(valid_resp.body)
        assert body["is_file"] is True
        assert body["name"] == "offload_sh_sales"
        assert "line-2" in body["message"]

        mock_dfs.read.return_value = b"gcs-log-output"
        mock_service.get_command_execution.return_value = {
            "execution_id": exec_id,
            "command_log_path": "gs://goe-logs-bucket/offload_gcs.log",
        }
        gcs_resp = await client.get(f"/api/orchestration/executions/{exec_id}/execution-log/")
        assert gcs_resp.status == 200
        gcs_body = decode_json(gcs_resp.body)
        assert gcs_body["is_file"] is True
        assert gcs_body["name"] == "offload_gcs"
        assert gcs_body["message"] == "gcs-log-output"


@pytest.mark.anyio
async def test_split_system_schemas_and_tables_controllers() -> None:
    """Verify SystemController, SchemasController, and TablesController serve cached FrozenBaseStruct responses."""
    mock_service = MagicMock(spec=SystemService)
    mock_service.generate_listener_endpoint_id.return_value = "ep-1"
    mock_service.generate_listener_group_id.return_value = "grp-1"
    mock_service.get_db_unique_name.return_value = "ORCL_PROD"
    mock_service.get_version.return_value = "2.4.0"
    mock_service.get_frontend_type.return_value = "ORACLE"
    mock_service.get_backend_type.return_value = "BIGQUERY"
    mock_service.get_schemas.return_value = [
        {"schema_name": "SH", "hybrid_schema_exists": True, "table_count": 2, "schema_size_in_bytes": 2048.0}
    ]
    mock_service.get_schema_tables.return_value = [
        {"table_name": "SALES", "offload_status": "OFFLOADED", "table_size_in_bytes": 1024.0}
    ]
    mock_service.get_table_columns.return_value = [
        {"column_name": "PROD_ID", "data_type": "NUMBER", "data_precision": 10, "data_scale": 0, "is_nullable": False}
    ]
    mock_service.get_table_partitions.return_value = [
        {"partition_name": "P_2026", "partition_position": 1, "high_value": "2026-01-01"}
    ]
    mock_service.get_table_subpartitions.return_value = [
        {"partition_name": "P_2026", "subpartition_name": "SP_Q1", "subpartition_position": 1, "high_value": "Q1"}
    ]

    cache = ListenerCache(cache_url="memory://")
    store = make_fake_oracle_job_store()
    app = create_app(
        dependencies={
            "system_service": Provider.value(mock_service, key="system_service", scope="app"),
            "listener_cache": Provider.value(cache, key="listener_cache", scope="app"),
            "job_store": Provider.value(store, key="job_store", scope="app"),
        },
    )

    async with _NativeAppClient(app) as client:
        assert (await client.get("/api/system/status/")).status == 200
        cfg = decode_json((await client.get("/api/system/config/")).body)
        assert cfg["db_unique_name"] == "ORCL_PROD"

        schemas_resp = decode_json((await client.get("/api/system/schemas/")).body)
        assert schemas_resp["count"] == 1
        assert schemas_resp["results"][0]["schema_name"] == "SH"

        tables_resp = decode_json((await client.get("/api/system/schemas/SH/")).body)
        assert tables_resp["count"] == 1
        assert tables_resp["results"][0]["table_name"] == "SALES"

        cols_resp = decode_json((await client.get("/api/system/schemas/SH/SALES/columns/")).body)
        assert cols_resp["count"] == 1
        assert cols_resp["results"][0]["column_name"] == "PROD_ID"

        parts_resp = decode_json((await client.get("/api/system/schemas/SH/SALES/partitions/")).body)
        assert parts_resp["count"] == 1
        assert parts_resp["results"][0]["partition_name"] == "P_2026"
        assert parts_resp["results"][0]["subpartitions"][0]["subpartition_name"] == "SP_Q1"


class _NativeAppClient:
    """In-process native Vertebra HTTP dispatcher with full startup and shutdown lifecycle."""

    def __init__(self, app: Vertebra) -> None:
        self._app = app
        self._table = RouterTable()
        self._route_by_key: dict[tuple[str, str], Any] = {}
        self._methods_by_path: dict[str, set[str]] = {}
        self._specs: dict[tuple[str, str], Any] = {}
        for route in app.routes:
            method_upper = route.method.upper()
            self._table.add_route(method_upper, route.path, route.handler)
            key = (method_upper, route.path)
            self._route_by_key[key] = route
            self._methods_by_path.setdefault(route.path, set()).add(method_upper)

    async def __aenter__(self) -> _NativeAppClient:
        await self._app.startup()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self._app.shutdown()

    async def get(
        self,
        path: str,
        *,
        headers: Mapping[str, str] | None = None,
        query: Mapping[str, Any] | None = None,
    ) -> Response:
        """Dispatch an HTTP GET request through the native Vertebra router and hooks."""
        return await self.request("GET", path, headers=headers, query=query)

    async def post(
        self,
        path: str,
        *,
        headers: Mapping[str, str] | None = None,
        json: Any | None = None,
    ) -> Response:
        """Dispatch an HTTP POST request through the native Vertebra router and hooks."""
        return await self.request("POST", path, headers=headers, json=json)

    async def request(
        self,
        method: str,
        path: str,
        *,
        headers: Mapping[str, str] | None = None,
        query: Mapping[str, Any] | None = None,
        json: Any | None = None,
    ) -> Response:
        """Dispatch one native Vertebra HTTP request with guards, DI, exception handlers, and before_send."""
        method_upper = method.upper()
        normalized_path = path.rstrip("/") or "/"
        req_headers = list(headers.items()) if headers else []
        body_bytes = b""
        if json is not None:
            body_bytes = encode_json_bytes(json)
            if not any(name.lower() == "content-type" for name, _ in req_headers):
                req_headers.append(("content-type", "application/json"))
        request_path = f"{path}?{urlencode(query)}" if query else path
        exc_ctx = ExceptionDispatchContext(
            exception_handlers=self._app.exception_handlers,
            after_exception=self._app.after_exception,
            before_send=self._app.before_send,
        )

        match = self._table.match_with_params(method_upper, normalized_path)
        if match is None:
            req = Request.from_parts(method_upper, request_path, body=body_bytes, headers=req_headers)
            exc: Exception = (
                MethodNotAllowedException(detail=f"Method {method_upper} not allowed")
                if normalized_path in self._methods_by_path
                else NotFoundException(detail=f"Route {path} not found")
            )
            unmatched: Response = await handle_exception_async(exc, req, exc_ctx)
            return unmatched

        extracted, path_params = match
        key = (extracted.method, extracted.path_template)
        matched_route = self._route_by_key[key]
        req = Request.from_parts(
            method_upper,
            request_path,
            body=body_bytes,
            headers=req_headers,
            path_params={k: str(v) for k, v in path_params.items()},
        )
        spec = self._specs.get(key)
        if spec is None:
            spec = compile_handler_spec(
                matched_route.handler,
                route=matched_route,
                di_registry=self._app.di_registry,
                app_di_context=self._app.app_di_context,
            )
            self._specs[key] = spec

        try:
            raw = spec.invoker(req)
            if inspect.isawaitable(raw):
                raw = await raw
            if isinstance(raw, Response):
                response = raw
            elif isinstance(raw, tuple) and len(raw) == 3:
                status_code, resp_headers, resp_body = raw
                hdr_list = list(resp_headers.items()) if isinstance(resp_headers, Mapping) else list(resp_headers)
                response = Response(
                    status=int(status_code),
                    body=bytes(resp_body),
                    headers=hdr_list,
                    request_id=req.request_id,
                )
            elif raw is None or method_upper == "HEAD":
                response = Response(status=matched_route.status_code, body=b"", headers=[], request_id=req.request_id)
            else:
                response = Response(
                    status=matched_route.status_code,
                    body=encode_json_bytes(raw),
                    headers=[("content-type", "application/json")],
                    request_id=req.request_id,
                )
            final_resp: Response = await apply_before_send_async(response, req, self._app.before_send)
            return final_resp
        except Exception as exc:
            handled: Response = await handle_exception_async(exc, req, exc_ctx)
            return handled
