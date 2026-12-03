# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""OpenTelemetry wiring for the GOE Listener: native Vertebra TelemetryPlugin and MCP tool spans."""

from __future__ import annotations

import threading
from collections.abc import Callable, MutableMapping, Sequence
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from opentelemetry import context, trace
from opentelemetry.trace import SpanKind, Status, StatusCode
from vertebra.telemetry import OpenSpanInfo, TelemetryConfig, TelemetryPlugin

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
    """Native Vertebra TelemetryPlugin with emit_otel bridged to ObservabilityRuntime and path exclusions."""

    __slots__ = (
        "_active",
        "_exclude_paths",
        "_meter_provider",
        "_otel_tokens",
        "_otel_tokens_lock",
        "_tracer_provider",
    )

    def __init__(
        self,
        active: ObservabilityRuntime,
        *,
        exclude_paths: Sequence[str] = LISTENER_EXCLUDED_PATHS,
        config: TelemetryConfig | None = None,
        on_open_span_evicted: Callable[[int, OpenSpanInfo], None] | None = None,
    ) -> None:
        """Initialize native TelemetryPlugin with emit_otel bound to GOE providers and path exclusions."""
        resolved_config = config or TelemetryConfig(service_name=active.settings.service_name, emit_otel=True)
        super().__init__(
            resolved_config,
            on_open_span_evicted=on_open_span_evicted,
            emit_otel=True,
            tracer_provider=active.tracer_provider,
            meter_provider=active.meter_provider,
        )
        self._active = active
        self._tracer_provider = active.tracer_provider
        self._meter_provider = active.meter_provider
        self._exclude_paths = tuple(exclude_paths)
        self._otel_tokens: dict[int, tuple[int, Any]] = {}
        self._otel_tokens_lock = threading.Lock()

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
        """Register native Vertebra telemetry hooks and expose active ObservabilityRuntime on app state."""
        updated = super().on_app_init(app_config)
        updated.state["observability_runtime"] = self._active
        return updated

    def on_open_span_evicted(self, key: int, span: OpenSpanInfo) -> None:
        """Detach any attached OpenTelemetry context token for an evicted open span before forwarding."""
        self._pop_and_detach_token(key, span.request_id)
        super().on_open_span_evicted(key, span)

    def _open_request_span(self, request: Request) -> bool:
        """Open aligned native and OpenTelemetry SERVER spans and attach request trace/baggage context."""
        if self.is_excluded_path(request.path):
            return True

        super()._open_request_span(request)
        key = id(request)
        with self._open_spans_lock:
            entry = self._open_spans.get(key)
        if entry is not None and entry.request_id == request.request_id and entry.sdk_span is not None:
            parent_ctx = extract_carrier(request.headers_dict())
            token = context.attach(trace.set_span_in_context(entry.sdk_span, parent_ctx))
            with self._otel_tokens_lock:
                stale = self._otel_tokens.pop(key, None)
                self._otel_tokens[key] = (request.request_id, token)
            if stale is not None:
                _detach_token_safely(stale[1])
        return True

    def _make_before_send_hook(self) -> Callable[[Any, Any], None]:
        """Wrap native TelemetryPlugin before_send hook with path exclusions and OTel token detach."""
        base_hook = super()._make_before_send_hook()
        return _ListenerRequestSpanHook(
            base_hook=base_hook,
            is_excluded=self.is_excluded_path,
            detach_request=self._detach_for_request,
        )

    def _detach_for_request(self, request: Any) -> None:
        """Detach the OpenTelemetry context token associated with request when present."""
        if request is None:
            return
        req_id = int(getattr(request, "request_id", 0) or 0)
        self._pop_and_detach_token(id(request), req_id)

    def _pop_and_detach_token(self, key: int, request_id: int) -> None:
        """Pop and detach the context token stored for (key, request_id) if it matches."""
        token: Any | None = None
        with self._otel_tokens_lock:
            existing = self._otel_tokens.get(key)
            if existing is not None and existing[0] == request_id:
                self._otel_tokens.pop(key, None)
                token = existing[1]
        if token is not None:
            _detach_token_safely(token)


def build_listener_otel_plugin(active: ObservabilityRuntime) -> ListenerTelemetryPlugin | None:
    """Return a Vertebra TelemetryPlugin bridged to GOE providers, or None when telemetry is disabled."""
    if not active.enabled:
        return None
    return ListenerTelemetryPlugin(active)


def before_mcp_tool_call(tool_name: str, arguments: dict[str, Any], request: Any, /) -> None:
    """Start ``goe.mcp.tool.<tool_name>`` as the current span and attach it to request state."""
    del arguments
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
    del tool_name, arguments, result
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
        _detach_token_safely(token)
    span.end()


class _ListenerRequestSpanHook:
    """Callable before_send hook skipping excluded paths and detaching OTel context on buffered or streaming finish."""

    __slots__ = ("_base_hook", "_detach_request", "_is_excluded")

    def __init__(
        self,
        *,
        base_hook: Any,
        is_excluded: Callable[[str], bool],
        detach_request: Callable[[Any], None],
    ) -> None:
        self._base_hook = base_hook
        self._is_excluded = is_excluded
        self._detach_request = detach_request

    def __call__(self, response: Any, request: Any) -> None:
        """Finalize native and OpenTelemetry SERVER spans for buffered responses unless excluded."""
        if request is not None and self._is_excluded(str(getattr(request, "path", "") or "")):
            return
        try:
            self._base_hook(response, request)
        finally:
            self._detach_request(request)

    def on_direct_submit(self, request: Any, status_code: int) -> None:
        """Finalize native and OpenTelemetry SERVER spans for direct-submit streaming responses unless excluded."""
        if request is not None and self._is_excluded(str(getattr(request, "path", "") or "")):
            return
        try:
            direct_fn = getattr(self._base_hook, "on_direct_submit", None)
            if callable(direct_fn):
                direct_fn(request, status_code)
        finally:
            self._detach_request(request)


def _detach_token_safely(token: Any) -> None:
    """Detach an OpenTelemetry context token, suppressing cross-context ValueError."""
    with suppress(ValueError):
        context.detach(token)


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
    if isinstance(state, MutableMapping):
        state[_MCP_SPAN_ATTR] = span
        state[_MCP_TOKEN_ATTR] = token
        return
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
    if isinstance(state, MutableMapping):
        span = state.pop(_MCP_SPAN_ATTR, None)
        token = state.pop(_MCP_TOKEN_ATTR, None)
        if span is not None:
            return span, token
    elif state is not None:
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
