# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""End-to-end integration tests for native Vertebra Listener lifespan, OpenAPI, CORS, HEAD, and 64-way concurrency."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import pytest
from vertebra import MethodNotAllowedException, NotFoundException, Provider, Vertebra
from vertebra._vertebra import Request, Response
from vertebra.agent import AgentPlugin
from vertebra.agent.mcp.tasks import CacheMCPTaskStore
from vertebra.cache import AsyncCacheStore
from vertebra.framework.autowire import AutowirePlugin
from vertebra.framework.openapi import OpenAPIPlugin
from vertebra.framework.problem_details import ProblemDetailsPlugin
from vertebra.framework.queues import QueuePlugin
from vertebra.framework.security import SecurityPlugin
from vertebra.server._dispatch import compile_handler_spec
from vertebra.server._exception_policy import (
    ExceptionDispatchContext,
    apply_before_send_async,
    handle_exception_async,
)
from vertebra.server._routing import RouterTable
from vertebra.server.platform import ZPagesPlugin
from vertebra.telemetry import TelemetryPlugin

from goe.listener.app import create_app
from goe.listener.cache import ListenerCache
from goe.listener.config.application import ListenerSettings
from goe.listener.services.system import SystemService
from goe.observability.config import ObservabilitySettings
from goe.observability.runtime import NoOpMeterProvider, NoOpTracerProvider, ObservabilityRuntime
from goe.serializers import decode_json, encode_json_bytes
from goe.util import goe_version
from tests.unit.listener.conftest import make_fake_oracle_job_store


def test_listener_settings_to_server_env_preserves_caller_vars(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify ListenerSettings.to_server_env exports defaults while preserving caller-supplied VERTEBRA_* keys."""
    monkeypatch.setenv("OFFLOAD_LISTENER_TOPOLOGY", "embedded")
    monkeypatch.setenv("OFFLOAD_LISTENER_THREADS", "4")
    monkeypatch.setenv("OFFLOAD_LISTENER_DRAIN_TIMEOUT", "45")

    cfg = ListenerSettings(global_config=None, host="127.0.0.1", port=8000, http_workers=3)
    assert cfg.topology == "embedded"
    assert cfg.threads == 4
    assert cfg.drain_timeout_seconds == 45
    assert cfg.shutdown_timeout_seconds == 50

    env = cfg.to_server_env({"VERTEBRA_PORT": "9999", "VERTEBRA_WORKERS": "8", "CUSTOM_VAR": "1"})
    assert env["VERTEBRA_HOST"] == "127.0.0.1"
    assert env["VERTEBRA_PORT"] == "9999"
    assert env["VERTEBRA_WORKERS"] == "8"
    assert env["VERTEBRA_TOPOLOGY"] == "embedded"
    assert env["VERTEBRA_THREADS"] == "4"
    assert env["VERTEBRA_DRAIN_TIMEOUT"] == "45"
    assert env["VERTEBRA_SHUTDOWN_TIMEOUT"] == "50"
    assert env["VERTEBRA_WITH_WORKERS"] == "1"
    assert env["OFFLOAD_LISTENER_CACHE_URL"] == cfg.cache_url
    assert env["OFFLOAD_LISTENER_MCP_TASK_CACHE_URL"] == cfg.mcp_task_cache_url
    assert env["CUSTOM_VAR"] == "1"


@pytest.mark.anyio
async def test_vertebra_lifespan_plugins_stores_zero_worker_loops_and_failure_refusal() -> None:
    """Verify create_app wires Vertebra plugins, stores, state without worker loops, and propagates startup errors."""
    store = make_fake_oracle_job_store()
    cache = ListenerCache(cache_url="memory://")
    with patch("goe.listener.app._default_job_store", store):
        app = create_app(
            dependencies={"listener_cache": Provider.value(cache, key="listener_cache", scope="app")},
        )
        assert isinstance(app, Vertebra)
        assert any(isinstance(p, SecurityPlugin) for p in app.plugins)
        assert any(isinstance(p, ProblemDetailsPlugin) for p in app.plugins)
        assert any(isinstance(p, ZPagesPlugin) for p in app.plugins)
        assert any(isinstance(p, AutowirePlugin) for p in app.plugins)
        assert any(isinstance(p, QueuePlugin) for p in app.plugins)
        assert any(isinstance(p, AgentPlugin) for p in app.plugins)
        assert any(isinstance(p, OpenAPIPlugin) for p in app.plugins)
        assert isinstance(app.stores["listener_cache"], AsyncCacheStore)
        assert app.stores["listener_cache"] is cache.store
        assert isinstance(app.stores["mcp_tasks"], CacheMCPTaskStore)

        tasks_before = set(asyncio.all_tasks())
        async with _NativeAppClient(app) as client:
            tasks_after = set(asyncio.all_tasks())
            assert tasks_after - tasks_before == set()

            resp = await client.get("/api/system/status/")
            assert resp.status == 200
            assert app.state.listener_cache is cache
            assert app.state["listener_cache"] is cache
            assert app.state.job_store is store
            assert app.state["job_store"] is store
            assert "job_worker" not in app.state
            assert not hasattr(app.state, "job_worker")

    enabled_runtime = ObservabilityRuntime(
        settings=ObservabilitySettings(enabled=True, exporter="memory", service_name="goe-listener-test"),
        tracer_provider=NoOpTracerProvider(),
        meter_provider=NoOpMeterProvider(),
    )
    with (
        patch("goe.listener.app._default_job_store", store),
        patch("goe.listener.app.ensure_observability", return_value=enabled_runtime),
    ):
        otel_app = create_app(
            dependencies={"listener_cache": Provider.value(ListenerCache(cache_url="memory://"), scope="app")},
        )
        assert any(isinstance(p, TelemetryPlugin) for p in otel_app.plugins)
        await otel_app.shutdown()

    def failing_hook(_app: Vertebra) -> None:
        raise RuntimeError("simulated startup failure")

    with patch("goe.listener.app._default_job_store", store):
        bad_app = create_app(
            dependencies={"listener_cache": Provider.value(ListenerCache(cache_url="memory://"), scope="app")},
            startup_hooks=(failing_hook,),
        )
        try:
            with pytest.raises(RuntimeError, match="simulated startup failure"):
                async with _NativeAppClient(bad_app) as client:
                    await client.get("/api/system/status/")
        finally:
            await bad_app.shutdown()


@pytest.mark.anyio
async def test_openapi_portals_cors_options_preflight_and_head_status_probe() -> None:
    """Verify Scalar (/docs, /schema), Swagger (/schema/swagger), OpenAPI 3.1 JSON, CORS OPTIONS, and HEAD status."""
    store = make_fake_oracle_job_store()
    cache = ListenerCache(cache_url="memory://")
    app = create_app(
        dependencies={
            "job_store": Provider.value(store, key="job_store", scope="app"),
            "listener_cache": Provider.value(cache, key="listener_cache", scope="app"),
        },
    )
    async with _NativeAppClient(app) as client:
        for scalar_path in ("/docs", "/schema"):
            scalar_resp = await client.get(scalar_path)
            assert scalar_resp.status == 200
            scalar_html = scalar_resp.body.decode("utf-8")
            assert "/schema/openapi.json" in scalar_html
            assert "/mcp" in scalar_html

        swagger_resp = await client.get("/schema/swagger")
        assert swagger_resp.status == 200
        swagger_html = swagger_resp.body.decode("utf-8")
        assert "/schema/openapi.json" in swagger_html
        assert "swagger" in swagger_html.lower()

        openapi_resp = await client.get("/schema/openapi.json")
        assert openapi_resp.status == 200
        spec = decode_json(openapi_resp.body)
        assert spec["openapi"] == "3.1.0"
        assert spec["info"]["title"] == "GOE Listener REST API"
        assert spec["info"]["version"] == goe_version()
        paths = spec["paths"]
        assert "/api/system/status" in paths
        assert "/api/orchestration/offload" in paths
        assert "/mcp" not in paths
        assert "/schema" not in paths
        assert "/docs" not in paths
        assert "/schema/swagger" not in paths
        assert not any(path.startswith("/api/_mcp/resources") for path in paths)

        options_resp = await client.options(
            "/api/orchestration/offload/",
            headers={
                "Origin": "https://console.example.com",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type,x-goe-console-key",
            },
        )
        assert options_resp.status in (200, 204)
        lower_headers = _headers_dict(options_resp)
        assert "access-control-allow-origin" in lower_headers
        assert "access-control-allow-methods" in lower_headers
        assert "access-control-allow-headers" in lower_headers

        cors_get = await client.get(
            "/api/system/status/",
            headers={"Origin": "https://console.example.com"},
        )
        assert cors_get.status == 200
        assert _headers_dict(cors_get).get("access-control-allow-origin") == "*"

        head_resp = await client.head("/api/system/status/")
        assert head_resp.status == 200
        assert head_resp.body == b""


@pytest.mark.anyio
async def test_bounded_log_response_and_64_way_concurrent_requests(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify bounded log responses and 64 concurrent requests across Listener routes complete within 5s with zero 500s."""
    store = make_fake_oracle_job_store()
    cache = ListenerCache(cache_url="memory://")
    log_dir = tmp_path / "logs"
    log_dir.mkdir(parents=True)
    monkeypatch.setenv("OFFLOAD_LOGDIR", str(log_dir))
    log_file = log_dir / "offload_sh_sales.log"
    log_file.write_bytes(b"A" * 2048 + b"\nFINAL_MARKER_LINE\n")

    exec_id = str(uuid4())
    store.enqueue(
        execution_id=exec_id,
        owner_table="SH.SALES",
        payload={"owner_table": "SH.SALES"},
    )

    class _FastSystemService(SystemService):
        def get_schemas(self) -> list[dict[str, Any]]:
            return [{"schema_name": "SH"}, {"schema_name": "HR"}]

        def get_command_executions(self) -> list[dict[str, Any]]:
            return [{"execution_id": exec_id, "command_type": "OFFLOAD", "status": "SUCCESS"}]

        def get_command_execution(self, execution_id: Any) -> dict[str, Any]:
            return {
                "execution_id": str(execution_id),
                "command_type": "OFFLOAD",
                "status": "SUCCESS",
                "command_log_path": str(log_file),
            }

    fast_service = _FastSystemService()
    app = create_app(
        dependencies={
            "job_store": Provider.value(store, key="job_store", scope="app"),
            "listener_cache": Provider.value(cache, key="listener_cache", scope="app"),
            "system_service": Provider.value(fast_service, key="system_service", scope="app"),
        },
    )

    async with _NativeAppClient(app) as client:
        log_resp = await client.get(f"/api/orchestration/executions/{exec_id}/execution-log/")
        assert log_resp.status == 200
        body = decode_json(log_resp.body)
        assert body["is_file"] is True
        assert body["message"].endswith("FINAL_MARKER_LINE\n")

        async def _fire(idx: int) -> int:
            mod = idx % 4
            if mod == 0:
                r = await client.get("/api/system/status/")
                return r.status
            if mod == 1:
                r = await client.get("/api/system/schemas/")
                return r.status
            if mod == 2:
                r = await client.get("/api/orchestration/executions/")
                return r.status
            r = await client.post(
                "/mcp",
                headers={
                    "Accept": "application/json, text/event-stream",
                    "MCP-Protocol-Version": "2026-07-28",
                    "Mcp-Method": "tools/list",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": idx,
                    "method": "tools/list",
                    "params": {
                        "_meta": {
                            "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                            "io.modelcontextprotocol/clientCapabilities": {},
                        }
                    },
                },
            )
            return r.status

        statuses = await asyncio.wait_for(
            asyncio.gather(*(_fire(i) for i in range(64))),
            timeout=5.0,
        )
        assert len(statuses) == 64
        assert all(code < 500 for code in statuses)
        assert statuses.count(200) == 64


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

    async def get(self, path: str, *, headers: Mapping[str, str] | None = None) -> Response:
        """Dispatch an HTTP GET request."""
        return await self.request("GET", path, headers=headers)

    async def head(self, path: str, *, headers: Mapping[str, str] | None = None) -> Response:
        """Dispatch an HTTP HEAD request."""
        return await self.request("HEAD", path, headers=headers)

    async def options(self, path: str, *, headers: Mapping[str, str] | None = None) -> Response:
        """Dispatch an HTTP OPTIONS request."""
        return await self.request("OPTIONS", path, headers=headers)

    async def post(
        self,
        path: str,
        *,
        headers: Mapping[str, str] | None = None,
        json: Any | None = None,
    ) -> Response:
        """Dispatch an HTTP POST request."""
        return await self.request("POST", path, headers=headers, json=json)

    async def request(
        self,
        method: str,
        path: str,
        *,
        headers: Mapping[str, str] | None = None,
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
        exc_ctx = ExceptionDispatchContext(
            exception_handlers=self._app.exception_handlers,
            after_exception=self._app.after_exception,
            before_send=self._app.before_send,
        )

        match = self._table.match_with_params(method_upper, normalized_path)
        if match is None:
            req = Request.from_parts(method_upper, path, body=body_bytes, headers=req_headers)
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
            path,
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


def _headers_dict(response: Response) -> dict[str, str]:
    """Decode Response.headers byte/str tuples into a lowercase string dictionary."""
    result: dict[str, str] = {}
    for raw_key, raw_val in response.headers:
        key = raw_key.decode("latin-1") if isinstance(raw_key, bytes) else str(raw_key)
        val = raw_val.decode("latin-1") if isinstance(raw_val, bytes) else str(raw_val)
        result[key.lower()] = val
    return result
