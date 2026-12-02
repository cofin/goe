# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""OpenTelemetry wiring for the GOE Listener: native Vertebra TelemetryPlugin and MCP tool spans."""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any

from opentelemetry import context, trace
from opentelemetry.trace import SpanKind, Status, StatusCode
from vertebra.telemetry import TelemetryConfig, TelemetryPlugin, TraceContext

from goe.observability.context import extract_carrier
from goe.observability.runtime import ObservabilityRuntime, get_observability_runtime, get_tracer

if TYPE_CHECKING:
    from opentelemetry.metrics import MeterProvider
    from opentelemetry.trace import TracerProvider
    from vertebra import AppConfig
    from vertebra._vertebra import Request

__all__ = (
    "LISTENER_EXCLUDED_PATHS",
    "ListenerTelemetryPlugin",
    "after_mcp_tool_call",
    "before_mcp_tool_call",
    "build_listener_otel_plugin",
)

LISTENER_EXCLUDED_PATHS: tuple[str, ...] = ("/api/system/status", "/api/system/status/")
_MCP_SPAN_ATTR = "goe_mcp_tool_span"
_MCP_TOKEN_ATTR = "goe_mcp_tool_token"
_ACTIVE_MCP_SPANS: dict[int, tuple[Any, Any]] = {}
_ACTIVE_MCP_SPANS_LOCK = threading.Lock()


class ListenerTelemetryPlugin(TelemetryPlugin):
    """Vertebra TelemetryPlugin bridged to ObservabilityRuntime tracer and meter providers."""

    __slots__ = (
        "_active",
        "_exclude_paths",
        "_http_duration_histogram",
        "_meter_provider",
        "_open_otel_lock",
        "_open_otel_spans",
        "_otel_tracer",
        "_tracer_provider",
    )

    def __init__(
        self,
        active: ObservabilityRuntime,
        *,
        exclude_paths: Sequence[str] = LISTENER_EXCLUDED_PATHS,
        config: TelemetryConfig | None = None,
    ) -> None:
        """Initialize native TelemetryPlugin and bind GOE OpenTelemetry tracer, meter, and path exclusions."""
        resolved_config = config or TelemetryConfig(service_name=active.settings.service_name)
        super().__init__(resolved_config)
        self._active = active
        self._tracer_provider = active.tracer_provider
        self._meter_provider = active.meter_provider
        self._exclude_paths = tuple(exclude_paths)
        self._otel_tracer = active.get_tracer("goe.listener")
        self._http_duration_histogram = active.get_meter("goe.listener").create_histogram(
            "http.server.request.duration",
            unit="s",
            description="Inbound GOE Listener HTTP request duration in seconds",
        )
        self._open_otel_spans: OrderedDict[int, tuple[int, Any, Any, int]] = OrderedDict()
        self._open_otel_lock = threading.Lock()

    @property
    def tracer_provider(self) -> TracerProvider:
        """Return the active OpenTelemetry TracerProvider bridged to this plugin."""
        return self._tracer_provider

    @property
    def meter_provider(self) -> MeterProvider:
        """Return the active OpenTelemetry MeterProvider bridged to this plugin."""
        return self._meter_provider

    @property
    def exclude_paths(self) -> tuple[str, ...]:
        """Return HTTP route paths excluded from request span recording."""
        return self._exclude_paths

    def is_excluded_path(self, path: str) -> bool:
        """Return True when path is excluded from HTTP request telemetry."""
        return _is_excluded_path(path, self._exclude_paths)

    def on_app_init(self, app_config: AppConfig) -> AppConfig:
        """Register native Vertebra telemetry hooks alongside OpenTelemetry SERVER span lifecycle hooks."""
        updated = super().on_app_init(app_config)
        updated.state["observability_runtime"] = self._active
        if self._config.record_http_spans or self._config.propagate_trace_headers:
            updated.after_exception.append(self._record_request_exception)
        return updated

    def _open_request_span(self, request: Request) -> bool:
        """Start aligned native and OpenTelemetry SERVER spans for non-excluded HTTP requests."""
        if self.is_excluded_path(request.path):
            return True

        key = id(request)
        capacity = max(1, self._config.open_span_capacity)
        evicted: tuple[int, Any, Any, int] | None = None
        replaced: tuple[int, Any, Any, int] | None = None
        with self._open_otel_lock:
            replaced = self._open_otel_spans.pop(key, None)
            if len(self._open_otel_spans) >= capacity:
                _, evicted = self._open_otel_spans.popitem(last=False)

        for stale in (replaced, evicted):
            if stale is not None:
                try:
                    context.detach(stale[2])
                except ValueError:
                    pass
                stale[1].end()

        headers = request.headers_dict()
        parent_ctx = extract_carrier(headers)
        span_name = self._route_labels.label_for(request) or f"{request.method} {request.path}"
        otel_span = self._otel_tracer.start_span(
            span_name,
            context=parent_ctx,
            kind=SpanKind.SERVER,
            attributes={
                "http.request.method": request.method,
                "url.path": request.path,
            },
        )
        token = context.attach(trace.set_span_in_context(otel_span, parent_ctx))

        super()._open_request_span(request)
        self._sync_native_span_context(request, otel_span)

        with self._open_otel_lock:
            self._open_otel_spans[key] = (request.request_id, otel_span, token, time.monotonic_ns())
        return True

    def _sync_native_span_context(self, request: Request, otel_span: Any) -> None:
        """Align native Vertebra TraceContext with the active OpenTelemetry SERVER span identity."""
        span_ctx = otel_span.get_span_context()
        if not getattr(span_ctx, "is_valid", False):
            return
        aligned = TraceContext(
            trace_id=format(span_ctx.trace_id, "032x"),
            span_id=format(span_ctx.span_id, "016x"),
            trace_flags=int(span_ctx.trace_flags),
        )
        key = id(request)
        with self._open_spans_lock:
            existing = self._open_spans.get(key)
            if existing is not None and existing[0] == request.request_id:
                self._open_spans[key] = (existing[0], aligned, existing[2], existing[3])

    def _record_request_exception(self, exc: Exception, request: Any) -> None:
        """Record an unhandled exception on the open OpenTelemetry SERVER span before response emission."""
        if request is None:
            return
        req_id = int(getattr(request, "request_id", 0) or 0)
        with self._open_otel_lock:
            entry = self._open_otel_spans.get(id(request))
        if entry is None or entry[0] != req_id:
            return
        otel_span = entry[1]
        otel_span.record_exception(exc)
        status_code = int(getattr(exc, "status_code", 500) or 500)
        if status_code >= 500:
            otel_span.set_status(Status(StatusCode.ERROR, str(exc)))

    def _make_before_send_hook(self) -> Callable[[Any, Any], None]:
        """Build a before_send hook that skips excluded paths and closes both native and OTel SERVER spans."""
        base_hook = super()._make_before_send_hook()
        open_otel_spans = self._open_otel_spans
        open_otel_lock = self._open_otel_lock
        record_spans = self._config.record_http_spans
        propagate_headers = self._config.propagate_trace_headers
        duration_histogram = self._http_duration_histogram
        tracer = self._otel_tracer
        is_excluded = self.is_excluded_path
        label_for = self._route_labels.label_for
        append_trace_header = self._append_trace_header

        def close_request_span(response: Any, request: Any) -> None:
            """Finalize native and OpenTelemetry HTTP SERVER spans unless request path is excluded."""
            path = str(getattr(request, "path", "") or "") if request is not None else ""
            if request is not None and is_excluded(path):
                return

            if request is None:
                base_hook(response, request)
                return

            req_id = int(getattr(request, "request_id", 0) or 0)
            with open_otel_lock:
                entry = open_otel_spans.pop(id(request), None)
            if entry is not None and entry[0] != req_id:
                entry = None

            if entry is not None and propagate_headers:
                span_ctx = entry[1].get_span_context()
                if getattr(span_ctx, "is_valid", False):
                    traceparent = TraceContext(
                        trace_id=format(span_ctx.trace_id, "032x"),
                        span_id=format(span_ctx.span_id, "016x"),
                        trace_flags=int(span_ctx.trace_flags),
                    ).format()
                    set_if_absent = getattr(response, "set_header_if_absent", None)
                    if callable(set_if_absent):
                        set_if_absent("traceparent", traceparent)
                    else:
                        append_trace_header(response, traceparent)

            base_hook(response, request)

            status_code = int(getattr(response, "status", 200) or 200)
            method = str(getattr(request, "method", "") or "")

            if entry is not None:
                _entry_req_id, otel_span, token, start_ns = entry
                duration_s = max(0.0, (time.monotonic_ns() - start_ns) / 1_000_000_000.0)
                otel_span.set_attribute("http.response.status_code", status_code)
                if status_code >= 500:
                    otel_span.set_status(Status(StatusCode.ERROR))
                duration_histogram.record(
                    duration_s,
                    attributes={"http.request.method": method, "http.response.status_code": status_code},
                )
                try:
                    context.detach(token)
                except ValueError:
                    pass
                otel_span.end()
                return

            if record_spans:
                fallback_name = label_for(request) or f"{method} {path}".strip() or "HTTP"
                fallback_span = tracer.start_span(
                    fallback_name,
                    kind=SpanKind.SERVER,
                    attributes={
                        "http.request.method": method,
                        "url.path": path,
                        "http.response.status_code": status_code,
                    },
                )
                if status_code >= 500:
                    fallback_span.set_status(Status(StatusCode.ERROR))
                fallback_span.end()

        return close_request_span


def build_listener_otel_plugin(active: ObservabilityRuntime) -> ListenerTelemetryPlugin | None:
    """Return a Vertebra TelemetryPlugin bridged to GOE providers, or None when telemetry is disabled."""
    if not active.enabled:
        return None
    return ListenerTelemetryPlugin(active)


def before_mcp_tool_call(tool_name: str, arguments: dict[str, Any], request: Any, /) -> None:
    """Start ``goe.mcp.tool.<tool_name>`` as the current span and attach it to request state."""
    if request is None or not get_observability_runtime().enabled:
        return
    span = get_tracer().start_span(
        f"goe.mcp.tool.{tool_name}",
        kind=SpanKind.INTERNAL,
        attributes={"goe.mcp.tool_name": tool_name},
    )
    token = context.attach(trace.set_span_in_context(span))
    _store_mcp_span(request, span, token)


def after_mcp_tool_call(
    tool_name: str,
    arguments: dict[str, Any],
    request: Any,
    /,
    *,
    result: Any,
    exception: Exception | None,
    duration: float,
) -> None:
    """End the tool span started by ``before_mcp_tool_call``, recording failure and dispatch duration."""
    if request is None:
        return
    span, token = _pop_mcp_span(request)
    if span is None:
        return
    span.set_attribute("goe.mcp.duration_s", duration)
    if exception is not None:
        span.record_exception(exception)
        span.set_status(Status(StatusCode.ERROR, str(exception)))
    else:
        span.set_status(Status(StatusCode.OK))
    if token is not None:
        try:
            context.detach(token)
        except ValueError:
            pass
    span.end()


def _is_excluded_path(path: str, exclude_paths: tuple[str, ...]) -> bool:
    """Return True when path matches an exclusion pattern, ignoring trailing slashes."""
    if not path or not exclude_paths:
        return False
    normalized = path.rstrip("/") or "/"
    for pattern in exclude_paths:
        if pattern.endswith("*"):
            if path.startswith(pattern[:-1]):
                return True
        elif path == pattern or normalized == (pattern.rstrip("/") or "/"):
            return True
    return False


def _store_mcp_span(request: Any, span: Any, token: Any) -> None:
    """Attach the active MCP tool span and context token to request.state or fallback request table."""
    state = getattr(request, "state", None)
    if state is not None:
        try:
            setattr(state, _MCP_SPAN_ATTR, span)
            setattr(state, _MCP_TOKEN_ATTR, token)
            return
        except AttributeError:
            pass
    with _ACTIVE_MCP_SPANS_LOCK:
        _ACTIVE_MCP_SPANS[id(request)] = (span, token)


def _pop_mcp_span(request: Any) -> tuple[Any | None, Any | None]:
    """Retrieve and clear the active MCP tool span and context token from request state."""
    state = getattr(request, "state", None)
    if state is not None:
        span = getattr(state, _MCP_SPAN_ATTR, None)
        if span is not None:
            token = getattr(state, _MCP_TOKEN_ATTR, None)
            setattr(state, _MCP_SPAN_ATTR, None)
            setattr(state, _MCP_TOKEN_ATTR, None)
            return span, token
    with _ACTIVE_MCP_SPANS_LOCK:
        entry = _ACTIVE_MCP_SPANS.pop(id(request), None)
    if entry is None:
        return None, None
    return entry
