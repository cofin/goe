# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Behavior tests for GOE Listener security, telemetry, and exception handlers on native Vertebra."""

from __future__ import annotations

import asyncio
import inspect
import threading
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from opentelemetry import trace
from opentelemetry.trace import SpanKind, StatusCode
from vertebra import (
    FromPath,
    HTTPException,
    ProblemDetailsException,
    ProblemDetailsPlugin,
    Vertebra,
)
from vertebra._vertebra import Request, Response
from vertebra.agent import CallerIdentity
from vertebra.agent.core.identity import IAP_ASSERTION_HEADER, IapIdentitySource, IdentityRequest
from vertebra.framework.security import Principal, SecurityConfig, SecurityPlugin
from vertebra.server._dispatch import compile_handler_spec
from vertebra.server._exception_policy import (
    ExceptionDispatchContext,
    apply_before_send_async,
    handle_exception_async,
)
from vertebra.server._routing import RouterTable
from vertebra.telemetry import OpenSpanInfo, TelemetryConfig, TelemetryPlugin

from goe.listener import security as security_module
from goe.listener.config.application import ListenerSettings
from goe.listener.exceptions import (
    ApplicationError,
    CommandExecutionNotFound,
    CredentialValidationError,
    DatabaseConnectivityError,
    HybridViewMetadataNotFoundError,
    LogFileNotFoundError,
    TableMetadataNotFound,
    generic_exception_handler,
    http_exception_handler,
)
from goe.listener.schemas import ErrorMessage
from goe.listener.security import (
    API_KEY_HEADER,
    PUBLIC_EXCLUDE_PATHS,
    ListenerIdentitySource,
    build_security_config,
    build_security_plugin,
)
from goe.listener.telemetry import (
    LISTENER_EXCLUDED_PATHS,
    ListenerTelemetryPlugin,
    after_mcp_tool_call,
    before_mcp_tool_call,
    build_listener_otel_plugin,
)
from goe.observability import runtime
from goe.observability.config import ObservabilitySettings
from goe.serializers import decode_json, encode_json_bytes


class _StaticIapSource:
    """Deterministic IAP identity stub verifying a configured test assertion token and recording calls."""

    def __init__(self, valid_assertion: str, email: str = "dba@example.com") -> None:
        self._valid_assertion = valid_assertion
        self._email = email
        self.call_count = 0
        self.thread_ids: list[int] = []

    def resolve(self, request: IdentityRequest) -> CallerIdentity | None:
        self.call_count += 1
        self.thread_ids.append(threading.get_ident())
        raw = request.headers.get(IAP_ASSERTION_HEADER)
        if raw == self._valid_assertion:
            return CallerIdentity(user_id="iap-user-1", email=self._email, auth_scheme="iap")
        return None


@pytest.fixture
def memory_runtime() -> Iterator[runtime.ObservabilityRuntime]:
    """Configure an in-memory runtime for one test."""
    active = runtime.configure_observability(
        ObservabilitySettings(enabled=True, exporter="memory"),
        set_global=False,
    )
    yield active
    runtime.shutdown_observability()


def test_builders_disabled() -> None:
    """Verify build_listener_otel_plugin returns None when telemetry is disabled."""
    noop = runtime.ObservabilityRuntime.noop()
    assert build_listener_otel_plugin(noop) is None


def test_builders_enabled(memory_runtime: runtime.ObservabilityRuntime) -> None:
    """Verify build_listener_otel_plugin returns TelemetryPlugin bound to tracer, meter, and exclusions."""
    plugin = build_listener_otel_plugin(memory_runtime)
    assert isinstance(plugin, TelemetryPlugin)
    assert isinstance(plugin, ListenerTelemetryPlugin)
    assert plugin.tracer_provider is memory_runtime.tracer_provider
    assert plugin.meter_provider is memory_runtime.meter_provider
    assert "/api/system/status" in plugin.exclude_paths
    assert plugin.exclude_paths == LISTENER_EXCLUDED_PATHS


def test_http_request_emits_server_span_and_skips_excluded_status(
    memory_runtime: runtime.ObservabilityRuntime,
) -> None:
    """Verify non-excluded HTTP requests emit SERVER spans while /api/system/status is excluded."""
    plugin = build_listener_otel_plugin(memory_runtime)
    assert plugin is not None
    app = _build_test_app(plugins=[plugin])

    status_resp = _dispatch_sync(app, "GET", "/api/system/status")
    assert status_resp.status == 200
    status_slash_resp = _dispatch_sync(app, "GET", "/api/system/status/")
    assert status_slash_resp.status == 200
    assert memory_runtime.get_finished_spans() == ()
    assert plugin.span_exporter.get_spans() == []

    api_resp = _dispatch_sync(app, "POST", "/mcp")
    assert api_resp.status == 200

    finished = memory_runtime.get_finished_spans()
    server_spans = [span for span in finished if span.kind == SpanKind.SERVER]
    assert len(server_spans) == 1
    server_span = server_spans[0]
    assert server_span.attributes["http.request.method"] == "POST"
    assert server_span.attributes["url.path"] == "/mcp"
    assert server_span.attributes["http.response.status_code"] == 200

    header_map = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in api_resp.headers}
    expected_trace_id = format(server_span.get_span_context().trace_id, "032x")
    assert expected_trace_id in header_map.get("traceparent", "")

    metrics_data = memory_runtime.get_metrics_data()
    assert metrics_data is not None
    histogram_points = _collect_histogram_points(metrics_data, "http.server.request.duration")
    assert len(histogram_points) == 1
    assert histogram_points[0].count == 1
    assert histogram_points[0].attributes["http.request.method"] == "POST"
    assert histogram_points[0].attributes["http.response.status_code"] == 200


def test_http_span_uses_route_template_name_records_500_exception_and_detaches_on_eviction(
    memory_runtime: runtime.ObservabilityRuntime,
) -> None:
    """Verify low-cardinality route span names, after_exception ERROR recording, and capacity-eviction context detach."""
    evicted_events: list[tuple[int, OpenSpanInfo]] = []
    plugin = ListenerTelemetryPlugin(
        memory_runtime,
        config=TelemetryConfig(service_name="goe-listener-test", open_span_capacity=1),
        on_open_span_evicted=lambda key, info: evicted_events.append((key, info)),
    )
    app = _build_test_app(plugins=[plugin])

    item_resp = _dispatch_sync(app, "GET", "/api/items/42")
    assert item_resp.status == 200

    boom_resp = _dispatch_sync(app, "GET", "/api/boom")
    assert boom_resp.status == 500

    finished = memory_runtime.get_finished_spans()
    item_span = next(span for span in finished if span.attributes.get("url.path") == "/api/items/42")
    assert item_span.name == "GET /api/items/{item_id:str}"
    assert item_span.attributes["http.response.status_code"] == 200

    boom_span = next(span for span in finished if span.attributes.get("url.path") == "/api/boom")
    assert boom_span.name == "GET /api/boom"
    assert boom_span.status.status_code == StatusCode.ERROR
    assert any(event.name == "exception" for event in boom_span.events)
    assert boom_span.attributes["http.response.status_code"] == 500

    metrics_data = memory_runtime.get_metrics_data()
    assert metrics_data is not None
    histogram_points = _collect_histogram_points(metrics_data, "http.server.request.duration")
    status_codes = {point.attributes["http.response.status_code"] for point in histogram_points}
    assert {200, 500}.issubset(status_codes)

    req_one = Request.from_parts("GET", "/api/items/1")
    req_two = Request.from_parts("GET", "/api/items/2")
    assert req_one.request_id != req_two.request_id
    plugin._open_request_span(req_one)
    plugin._open_request_span(req_two)
    assert len(evicted_events) == 1
    assert evicted_events[0][0] == id(req_one)
    assert evicted_events[0][1].request_id == req_one.request_id
    close_hook = plugin._make_before_send_hook()
    close_hook(Response(status=200, body=b"{}", headers=[], request_id=req_two.request_id), req_two)
    assert trace.get_current_span() is trace.INVALID_SPAN


def test_mcp_hooks_wrap_tool_execution(memory_runtime: runtime.ObservabilityRuntime) -> None:
    """Verify before/after MCP hooks create a child span under the HTTP span."""
    tracer = memory_runtime.get_tracer("test")
    request = SimpleNamespace(state=SimpleNamespace())
    with tracer.start_as_current_span("http.mcp") as http_span:
        before_mcp_tool_call("get_command_execution", {}, request)
        with tracer.start_as_current_span("handler"):
            pass
        after_mcp_tool_call("get_command_execution", {}, request, result=None, exception=None, duration=0.01)
    spans = {span.name: span for span in memory_runtime.get_finished_spans()}
    tool = spans["goe.mcp.tool.get_command_execution"]
    assert tool.parent.span_id == http_span.get_span_context().span_id
    assert spans["handler"].parent.span_id == tool.get_span_context().span_id
    assert tool.attributes["goe.mcp.tool_name"] == "get_command_execution"


def test_mcp_hook_records_failure_and_supports_native_request_state(
    memory_runtime: runtime.ObservabilityRuntime,
) -> None:
    """Verify after_mcp_tool_call stores span on native Request.state dict, cleans it up, and marks ERROR."""
    native_request = Request.from_parts("POST", "/mcp")
    assert isinstance(native_request.state, dict)
    before_mcp_tool_call("execute_offload", {}, native_request)
    assert "goe_mcp_tool_span" in native_request.state
    after_mcp_tool_call(
        "execute_offload",
        {},
        native_request,
        result=None,
        exception=RuntimeError("denied"),
        duration=0.02,
    )
    assert "goe_mcp_tool_span" not in native_request.state
    tool = next(span for span in memory_runtime.get_finished_spans() if span.name == "goe.mcp.tool.execute_offload")
    assert tool.status.status_code == StatusCode.ERROR
    assert tool.attributes["goe.mcp.duration_s"] == 0.02


@pytest.mark.parametrize(
    ("headers", "expected_status"),
    [
        ([(API_KEY_HEADER, "top-secret-token")], 200),
        ([("Authorization", "Bearer top-secret-token")], 200),
        ([("authorization", "bearer top-secret-token")], 200),
        ([(API_KEY_HEADER, "wrong-token")], 401),
        ([("Authorization", "Bearer wrong-token")], 401),
        ([("Authorization", "Basic dXNlcjpwYXNz")], 401),
        ([], 401),
    ],
)
def test_security_plugin_shared_token_verification(
    headers: list[tuple[str, str]],
    expected_status: int,
) -> None:
    """Verify constant-time shared_token enforcement across x-goe-console-key and Authorization: Bearer."""
    secured = ListenerSettings(global_config=None, shared_token="top-secret-token")
    sec_plugin = build_security_plugin(secured)
    assert isinstance(sec_plugin, SecurityPlugin)
    app = _build_test_app(plugins=[sec_plugin])

    resp = _dispatch_sync(app, "POST", "/mcp", headers=headers)
    assert resp.status == expected_status
    if expected_status == 401:
        parsed = decode_json(resp.body, target_type=ErrorMessage)
        assert parsed.status_code == 401
        assert "validate credentials" in parsed.detail.lower()


@pytest.mark.parametrize("excluded_path", PUBLIC_EXCLUDE_PATHS)
def test_security_plugin_skips_public_exclude_paths(excluded_path: str) -> None:
    """Verify PUBLIC_EXCLUDE_PATHS bypass shared_token authentication."""
    secured = ListenerSettings(global_config=None, shared_token="top-secret-token")
    app = _build_test_app(plugins=[build_security_plugin(secured)], extra_public_route=excluded_path)
    resp = _dispatch_sync(app, "GET", excluded_path)
    assert resp.status == 200


def test_identity_source_local_anonymous_and_patched_settings() -> None:
    """Verify local-anonymous fallback when unconfigured and dynamic lookup when settings are patched."""
    open_cfg = ListenerSettings(global_config=None, shared_token=None, enable_iap=False)
    open_source = ListenerIdentitySource(open_cfg)
    anon = open_source.resolve(IdentityRequest(headers={}))
    assert anon == CallerIdentity(user_id="local-anonymous", auth_scheme="anonymous")

    dynamic_source = ListenerIdentitySource()
    patched = ListenerSettings(global_config=None, shared_token="dynamic-secret")
    with patch("goe.listener.security.settings", patched):
        assert dynamic_source.resolve(IdentityRequest(headers={})) is None
        resolved = dynamic_source.resolve(IdentityRequest(headers={API_KEY_HEADER: "dynamic-secret"}))
        assert resolved == CallerIdentity(user_id="console-client", auth_scheme="connection")


def test_security_config_and_plugin_iap_verification() -> None:
    """Verify Cloud Run IAP configuration and IAP assertion enforcement."""
    iap_settings = ListenerSettings(
        global_config=None,
        enable_iap=True,
        jwt_audience="/projects/123456/global/backendServices/7890",
    )
    cfg = build_security_config(iap_settings)
    assert isinstance(cfg, SecurityConfig)
    assert cfg.enable_iap is True
    assert cfg.jwt_audience == "/projects/123456/global/backendServices/7890"
    assert cfg.exclude_paths == PUBLIC_EXCLUDE_PATHS
    assert cfg.rate_limit is not None

    default_iap_plugin = build_security_plugin(iap_settings)
    assert isinstance(default_iap_plugin.iap_source, IapIdentitySource)

    stub_iap = _StaticIapSource(valid_assertion="signed-iap-jwt")
    iap_plugin = build_security_plugin(iap_settings, iap_source=stub_iap)
    app = _build_test_app(plugins=[iap_plugin])

    missing_resp = _dispatch_sync(app, "POST", "/mcp")
    assert missing_resp.status == 401

    invalid_resp = _dispatch_sync(app, "POST", "/mcp", headers=[(IAP_ASSERTION_HEADER, "forged-jwt")])
    assert invalid_resp.status == 401

    valid_resp = _dispatch_sync(app, "POST", "/mcp", headers=[(IAP_ASSERTION_HEADER, "signed-iap-jwt")])
    assert valid_resp.status == 200
    body = decode_json(valid_resp.body)
    assert body["principal"] == "iap-user-1"

    stub_once = _StaticIapSource(valid_assertion="signed-iap-jwt")
    once_plugin = build_security_plugin(iap_settings, iap_source=stub_once)
    once_app = _build_test_app(plugins=[once_plugin])
    loop_thread_id = threading.get_ident()
    once_resp = _dispatch_sync(once_app, "POST", "/mcp", headers=[(IAP_ASSERTION_HEADER, "signed-iap-jwt")])
    assert once_resp.status == 200
    assert decode_json(once_resp.body)["principal"] == "iap-user-1"
    assert stub_once.call_count == 1
    assert stub_once.thread_ids == [stub_once.thread_ids[0]]
    assert stub_once.thread_ids[0] != loop_thread_id
    assert not hasattr(security_module, "_REQUEST_IDENTITY")


@pytest.mark.parametrize(
    ("exc", "expected_status", "expected_detail"),
    [
        (
            CommandExecutionNotFound("exec-42"),
            404,
            "Command Execution exec-42 was not found",
        ),
        (
            TableMetadataNotFound("sh", "sales"),
            404,
            "Offload metadata not found for SH.SALES.",
        ),
        (
            HybridViewMetadataNotFoundError("SH.SALES_HV"),
            404,
            "No metadata found for SH.SALES_HV",
        ),
        (
            LogFileNotFoundError("offload.log"),
            404,
            "Log File offload.log not found",
        ),
        (
            CredentialValidationError(),
            401,
            "Could not validate credentials",
        ),
        (
            DatabaseConnectivityError(),
            500,
            "Could not connect to the backend database.",
        ),
        (
            ApplicationError(409, "Active job already running for SH.SALES"),
            409,
            "Active job already running for SH.SALES",
        ),
        (
            ApplicationError(),
            500,
            "An unexpected application error occurred.",
        ),
    ],
)
def test_exception_hierarchy_and_http_handler_mapping(
    exc: HTTPException,
    expected_status: int,
    expected_detail: str,
) -> None:
    """Verify all Listener HTTPException subclasses preserve exact status codes and ErrorMessage payloads."""
    assert isinstance(exc, HTTPException)
    assert exc.status_code == expected_status
    assert exc.detail == expected_detail

    req = Request.from_parts("GET", "/api/test")
    resp = http_exception_handler(req, exc)
    assert isinstance(resp, Response)
    assert resp.status == expected_status
    assert resp.request_id == req.request_id
    error_payload = decode_json(resp.body, target_type=ErrorMessage)
    assert error_payload == ErrorMessage(detail=expected_detail, status_code=expected_status)


def test_generic_and_problem_details_exception_handlers() -> None:
    """Verify generic_exception_handler and ProblemDetailsException compatibility."""
    req = Request.from_parts("POST", "/api/orchestration/offload/")

    generic_resp = generic_exception_handler(req, RuntimeError("unexpected boom"))
    assert isinstance(generic_resp, Response)
    assert generic_resp.status == 500
    parsed_generic = decode_json(generic_resp.body, target_type=ErrorMessage)
    assert parsed_generic == ErrorMessage(detail="unexpected boom", status_code=500)

    problem_exc = ProblemDetailsException(
        detail="Table SH.SALES is currently locked",
        status_code=409,
        title="Conflict",
    )
    problem_resp = http_exception_handler(req, problem_exc)
    assert isinstance(problem_resp, Response)
    assert problem_resp.status == 409
    header_map = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in problem_resp.headers}
    assert header_map["content-type"] == "application/problem+json"
    parsed_problem = decode_json(problem_resp.body)
    assert parsed_problem["status"] == 409
    assert parsed_problem["status_code"] == 409
    assert parsed_problem["detail"] == "Table SH.SALES is currently locked"


def _build_test_app(*, plugins: list[Any], extra_public_route: str | None = None) -> Vertebra:
    """Construct a minimal native Vertebra application wired with Listener exception handlers and plugins."""
    app = Vertebra(
        plugins=[*plugins, ProblemDetailsPlugin()],
        exception_handlers={
            HTTPException: http_exception_handler,
            Exception: generic_exception_handler,
        },
    )

    @app.get("/api/system/status")
    def status_no_slash() -> dict[str, str]:
        return {"status": "OK"}

    @app.get("/api/system/status/")
    def status_slash() -> dict[str, str]:
        return {"status": "OK"}

    @app.post("/mcp")
    def mcp_probe(principal: Principal | None = None) -> dict[str, str | None]:
        return {"ok": "true", "principal": principal.subject if principal is not None else None}

    @app.get("/api/items/{item_id:str}")
    def item_probe(item_id: FromPath[str]) -> dict[str, str]:
        return {"item_id": item_id}

    @app.get("/api/boom")
    def boom_probe() -> dict[str, str]:
        raise RuntimeError("boom failure")

    if extra_public_route and extra_public_route not in ("/api/system/status", "/api/system/status/"):

        @app.get(extra_public_route)
        def public_probe() -> dict[str, str]:
            return {"public": extra_public_route}

    for ready_hook in getattr(app, "_on_app_ready", ()):
        ready_hook(app)
    for hook in app._startup_hooks:
        hook()
    return app


def _dispatch_sync(
    app: Vertebra,
    method: str,
    path: str,
    *,
    headers: list[tuple[str, str]] | None = None,
) -> Response:
    """Execute one native Vertebra request through compiled async/sync guards, handlers, and hooks."""
    return asyncio.run(_dispatch_async(app, method, path, headers=headers))


async def _dispatch_async(
    app: Vertebra,
    method: str,
    path: str,
    *,
    headers: list[tuple[str, str]] | None = None,
) -> Response:
    """Execute one native Vertebra request asynchronously with route handler_id binding."""
    table = RouterTable()
    route_by_key: dict[tuple[str, str], Any] = {}
    handler_id_by_key: dict[tuple[str, str], int] = {
        (info.method.upper(), info.path): handler_id for handler_id, info in app.handler_index.items()
    }
    for route in app.routes:
        method_upper = route.method.upper()
        table.add_route(method_upper, route.path, route.handler)
        route_by_key[(method_upper, route.path)] = route

    normalized_target = path.rstrip("/") or "/"
    match = table.match_with_params(method.upper(), normalized_target)
    if match is None:
        raise AssertionError(f"No test route matched {method} {path}")
    extracted, path_params = match
    key = (extracted.method, extracted.path_template)
    matched = route_by_key[key]
    handler_id = handler_id_by_key.get(key, 0)

    req = Request.from_parts(
        method.upper(),
        path,
        headers=headers or [],
        path_params={k: str(v) for k, v in path_params.items()},
        handler_id=handler_id,
    )
    exc_ctx = ExceptionDispatchContext(
        exception_handlers=app.exception_handlers,
        after_exception=app.after_exception,
        before_send=app.before_send,
    )
    spec = compile_handler_spec(
        matched.handler,
        route=matched,
        di_registry=app.di_registry,
        app_di_context=app.app_di_context,
    )
    try:
        raw = spec.invoker(req)
        if inspect.isawaitable(raw):
            raw = await raw
        if isinstance(raw, Response):
            response = raw
        else:
            response = Response(
                status=matched.status_code,
                body=encode_json_bytes(raw),
                headers=[("content-type", "application/json")],
                request_id=req.request_id,
            )
        final_resp: Response = await apply_before_send_async(response, req, app.before_send)
        return final_resp
    except Exception as exc:
        handled: Response = await handle_exception_async(exc, req, exc_ctx)
        return handled


def _collect_histogram_points(metrics_data: Any, metric_name: str) -> list[Any]:
    """Extract all recorded histogram data points matching metric_name from OpenTelemetry MetricsData."""
    points: list[Any] = []
    for resource_metrics in metrics_data.resource_metrics:
        for scope_metrics in resource_metrics.scope_metrics:
            for metric in scope_metrics.metrics:
                if metric.name == metric_name:
                    points.extend(metric.data.data_points)
    return points
