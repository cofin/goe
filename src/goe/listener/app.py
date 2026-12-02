# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Native Vertebra application factory for GOE Listener."""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable, Sequence
from typing import TYPE_CHECKING, Any, ClassVar

from vertebra import HTTPException, Provider, Route, Vertebra
from vertebra._vertebra import Request, Response
from vertebra.framework._router import normalize_path
from vertebra.framework.autowire import AutowireConfig, AutowirePlugin
from vertebra.framework.openapi import (
    OpenAPIConfig,
    OpenAPIPlugin,
    ScalarDocsConfig,
    SwaggerDocsConfig,
)
from vertebra.framework.problem_details import ProblemDetailsConfig, ProblemDetailsPlugin
from vertebra.server._offload import (
    CorsOffloadSpec,
    evaluate_cors_preflight,
    evaluate_cors_response_headers,
)
from vertebra.server.platform import ZPagesConfig, ZPagesPlugin

from goe.config.config_file import load_env
from goe.listener.cache import ListenerCache
from goe.listener.config import settings
from goe.listener.exceptions.handlers import (
    generic_exception_handler,
    http_exception_handler,
)
from goe.listener.jobs.store import (
    GOEAsyncOracleQueueStore,
    GOEOracleQueueStore,
    JobStoreProtocol,
    create_job_store,
)
from goe.listener.jobs.worker import GOECommandQueueBackend, build_queue_plugin
from goe.listener.mcp import ConfirmationGate, build_agent_plugin, build_mcp_task_store
from goe.listener.security import build_security_plugin
from goe.listener.services.operations import ListenerOperationsService, get_operations_service
from goe.listener.services.system import get_system_service
from goe.listener.telemetry import build_listener_otel_plugin
from goe.observability.runtime import ensure_observability
from goe.util import goe_version

if TYPE_CHECKING:
    from vertebra.framework._config import AppConfig

    app: Vertebra

__all__ = (
    "app",
    "create_app",
    "get_confirmation_gate",
    "get_job_store",
)

_default_job_store: JobStoreProtocol | None = None
_default_app: Vertebra | None = None
_creating_app: bool = False

_DEFAULT_CORS_SPEC = CorsOffloadSpec(
    allow_origins=("*",),
    allow_methods=("GET", "POST", "PUT", "DELETE", "OPTIONS"),
    allow_headers=("*",),
    allow_credentials=False,
    expose_headers=(),
    max_age=600,
)


def get_job_store() -> JobStoreProtocol:
    """Return a lazily initialized process-wide JobStoreProtocol instance."""
    global _default_job_store
    if _default_job_store is None:
        _default_job_store = create_job_store()
    return _default_job_store


def get_confirmation_gate() -> ConfirmationGate:
    """Return a ConfirmationGate bound to active ListenerSettings."""
    return ConfirmationGate()


def create_app(
    dependencies: dict[str, Any] | None = None,
    *,
    startup_hooks: Sequence[Callable[[Vertebra], Awaitable[None] | None]] = (),
) -> Vertebra:
    """Create and configure the native Vertebra application instance for GOE Listener."""
    global _creating_app
    load_env()
    telemetry = ensure_observability()

    override_map = dict(dependencies) if dependencies else {}

    resolved_cache, cache_provider = _resolve_listener_cache_dependency(override_map.pop("listener_cache", None))
    resolved_job_store, job_store_provider = _resolve_job_store_dependency(override_map.pop("job_store", None))
    resolved_gate, gate_provider = _resolve_confirmation_gate_dependency(override_map.pop("confirmation_gate", None))

    deps: dict[str | type[Any], Provider] = {
        "system_service": Provider(get_system_service, key="system_service", scope="app"),
        "operations_service": Provider(
            _make_operations_service_factory(resolved_gate),
            key="operations_service",
            scope="app",
        ),
        "listener_cache": cache_provider,
        "job_store": job_store_provider,
        "confirmation_gate": gate_provider,
    }
    for dep_key, dep_value in override_map.items():
        deps[dep_key] = _normalize_dependency_provider(dep_key, dep_value)

    zpages_plugin = ZPagesPlugin(
        ZPagesConfig(
            service_name="goe-listener",
            drain_grace_seconds=float(settings.drain_timeout_seconds),
        )
    )
    queue_store = (
        resolved_job_store if isinstance(resolved_job_store, (GOEOracleQueueStore, GOEAsyncOracleQueueStore)) else None
    )
    queue_plugin = build_queue_plugin(
        store=queue_store,
        cache=resolved_cache,
        heartbeat_interval_seconds=float(settings.heartbeat_interval),
        lame_duck=zpages_plugin.lame_duck,
    )
    mcp_task_store = build_mcp_task_store()
    agent_plugin = build_agent_plugin(
        task_store=mcp_task_store,
        confirmation_gate=resolved_gate,
        queue_service=queue_plugin.service,
    )

    openapi_config = OpenAPIConfig(
        title="GOE Listener REST API",
        version=goe_version(),
        description="REST service and orchestration engine for Gluent Offload Engine.",
        openapi_version="3.1.0",
        schema_path="/schema/openapi.json",
        default_docs="scalar",
        enabled_docs=("scalar", "swagger"),
        scalar=ScalarDocsConfig(path="/docs", mcp_endpoint="/mcp"),
        swagger=SwaggerDocsConfig(path="/schema/swagger"),
    )

    plugins: list[Any] = [
        build_security_plugin(),
        ProblemDetailsPlugin(ProblemDetailsConfig()),
    ]
    otel_plugin = build_listener_otel_plugin(telemetry)
    if otel_plugin is not None:
        plugins.append(otel_plugin)
    plugins.extend(
        [
            zpages_plugin,
            AutowirePlugin(AutowireConfig(domain_packages=("goe.listener",))),
            queue_plugin,
            agent_plugin,
            _ListenerOpenAPIPlugin(openapi_config),
        ]
    )

    app_ref: list[Vertebra] = []

    async def _on_startup() -> None:
        app_instance = app_ref[0]
        for hook in startup_hooks:
            outcome = hook(app_instance)
            if inspect.isawaitable(outcome):
                await outcome
        _bind_state_attr(app_instance, "listener_cache", resolved_cache)
        _bind_state_attr(app_instance, "job_store", resolved_job_store)

    async def _on_shutdown() -> None:
        backend = queue_plugin.service.backend
        if isinstance(backend, GOECommandQueueBackend):
            await backend.release_active_jobs(signal_drain=True)
        await resolved_cache.aclose()

    previous_creating = _creating_app
    _creating_app = True
    try:
        app_instance = Vertebra(
            route_handlers=(Route(method="OPTIONS", path="/api/{path:path}", handler=_cors_preflight_handler),),
            dependencies=deps,
            exception_handlers={
                HTTPException: http_exception_handler,
                Exception: generic_exception_handler,
            },
            before_send=(_apply_cors_headers,),
            on_startup=(_on_startup,),
            on_shutdown=(_on_shutdown,),
            plugins=plugins,
            state={
                "cors_config": _DEFAULT_CORS_SPEC,
                "lame_duck": zpages_plugin.lame_duck,
            },
            stores={
                "listener_cache": resolved_cache.store,
                "mcp_tasks": mcp_task_store,
            },
            openapi_config=openapi_config,
        )
    finally:
        _creating_app = previous_creating

    app_ref.append(app_instance)
    return app_instance


def __getattr__(name: str) -> Any:
    """Provide lazy module-level access to the default Vertebra application instance."""
    if name == "app":
        if _creating_app:
            return None
        return _get_default_app()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class _ListenerOpenAPIPlugin(OpenAPIPlugin):
    """OpenAPIPlugin mounting /schema Scalar alias and excluding MCP, agent, and OPTIONS routes from schema."""

    _EXCLUDED_EXACT_PATHS: ClassVar[frozenset[str]] = frozenset(
        {
            "/schema",
            "/mcp",
            "/.well-known/mcp.json",
        }
    )
    _EXCLUDED_PATH_PREFIXES: ClassVar[tuple[str, ...]] = (
        "/api/_mcp/resources",
        "/api/prompts",
        "/agent/",
    )

    def on_app_init(self, app_config: AppConfig) -> AppConfig:
        """Register OpenAPI schema, Scalar (/docs and /schema), and Swagger (/schema/swagger) routes."""
        updated = super().on_app_init(app_config)
        scalar_html = self.config.scalar.render_html(
            title=self.config.title,
            default_schema_url=self.config.schema_path,
        )
        occupied = {
            normalize_path(getattr(item, "path", ""))
            for item in updated.route_handlers
            if isinstance(item, Route) and item.method.upper() in ("GET", "ANY")
        }
        if "/schema" not in occupied:
            updated.route_handlers.append(
                Route(
                    method="GET",
                    path="/schema",
                    handler=_make_scalar_alias_handler(scalar_html),
                    tags=(),
                )
            )
        return updated

    def receive_route(self, route: Route) -> None:
        """Record public REST API routes while skipping docs, MCP, internal resources, agent, and OPTIONS routes."""
        if route.method.upper() == "OPTIONS":
            return
        normalized = normalize_path(route.path)
        if normalized in self._EXCLUDED_EXACT_PATHS or normalized.startswith(self._EXCLUDED_PATH_PREFIXES):
            return
        super().receive_route(route)


def _get_default_app() -> Vertebra:
    """Lazily initialize and cache the module-level default Vertebra application."""
    global _default_app
    if _default_app is None:
        _default_app = create_app()
    return _default_app


def _make_scalar_alias_handler(html_payload: str) -> Callable[[], Response]:
    """Build the GET /schema handler serving the rendered Scalar API reference HTML."""
    html_bytes = html_payload.encode("utf-8")

    def _docs_schema() -> Response:
        return Response(200, html_bytes, [("content-type", "text/html; charset=utf-8")])

    _docs_schema.__name__ = "docs_schema"
    _docs_schema.__qualname__ = "Vertebra.docs_schema"
    return _docs_schema


def _cors_preflight_handler(request: Request) -> Response:
    """Answer CORS OPTIONS preflight requests for /api/* routes using CorsOffloadSpec."""
    preflight = evaluate_cors_preflight(_DEFAULT_CORS_SPEC, list(request.headers_dict().items()))
    if preflight is not None:
        status_code, response_headers = preflight
        return Response(
            status=status_code,
            body=b"",
            headers=response_headers,
            request_id=request.request_id,
        )
    return Response(
        status=204,
        body=b"",
        headers=[("allow", ", ".join(_DEFAULT_CORS_SPEC.allow_methods))],
        request_id=request.request_id,
    )


def _apply_cors_headers(response: Response, request: Request | None) -> None:
    """Attach configured CORS headers to non-preflight responses when Origin is present."""
    if request is None or request.method.upper() == "OPTIONS":
        return
    for name, value in evaluate_cors_response_headers(_DEFAULT_CORS_SPEC, list(request.headers_dict().items())):
        response.set_header_if_absent(name, value)


def _normalize_dependency_provider(key: str, entry: Any) -> Provider:
    """Coerce a Provider, callable factory, or constant value into an app-scoped Vertebra Provider."""
    if isinstance(entry, Provider):
        return entry
    if callable(entry):
        return Provider(entry, key=key, scope="app")
    return Provider.value(entry, key=key, scope="app")


def _try_resolve_sync_instance(provider: Provider) -> Any | None:
    """Invoke a zero-argument synchronous Provider dependency to share one instance across plugins and DI."""
    dep_fn = provider.dependency
    if dep_fn is None or provider.is_async or provider.is_generator or provider.is_async_generator:
        return None
    try:
        sig = inspect.signature(dep_fn)
    except (TypeError, ValueError):
        return None
    for param in sig.parameters.values():
        if param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            continue
        if param.default is inspect.Parameter.empty:
            return None
    return dep_fn()


def _resolve_listener_cache_dependency(override: Any | None) -> tuple[ListenerCache, Provider]:
    """Resolve the ListenerCache instance and app-scoped Provider for stores, state, and DI."""
    if override is None:
        cache = ListenerCache()
        return cache, Provider.value(cache, key="listener_cache", scope="app")
    provider = _normalize_dependency_provider("listener_cache", override)
    resolved = _try_resolve_sync_instance(provider)
    if isinstance(resolved, ListenerCache):
        return resolved, Provider.value(resolved, key="listener_cache", scope="app")
    return ListenerCache(), provider


def _resolve_job_store_dependency(override: Any | None) -> tuple[JobStoreProtocol, Provider]:
    """Resolve the JobStoreProtocol instance and app-scoped Provider for QueuePlugin, state, and DI."""
    if override is None:
        store = get_job_store()
        return store, Provider.value(store, key="job_store", scope="app")
    provider = _normalize_dependency_provider("job_store", override)
    resolved = _try_resolve_sync_instance(provider)
    if resolved is not None:
        return resolved, Provider.value(resolved, key="job_store", scope="app")
    return get_job_store(), provider


def _resolve_confirmation_gate_dependency(override: Any | None) -> tuple[ConfirmationGate, Provider]:
    """Resolve the ConfirmationGate instance and app-scoped Provider for AgentPlugin and DI."""
    if override is None:
        gate = get_confirmation_gate()
        return gate, Provider.value(gate, key="confirmation_gate", scope="app")
    provider = _normalize_dependency_provider("confirmation_gate", override)
    resolved = _try_resolve_sync_instance(provider)
    if isinstance(resolved, ConfirmationGate):
        return resolved, Provider.value(resolved, key="confirmation_gate", scope="app")
    return get_confirmation_gate(), provider


def _make_operations_service_factory(
    confirmation_gate: ConfirmationGate,
) -> Callable[[], ListenerOperationsService]:
    """Return a zero-argument DI factory binding resolved ConfirmationGate into ListenerOperationsService."""

    def _build() -> ListenerOperationsService:
        return get_operations_service(confirmation_gate=confirmation_gate)

    return _build


def _bind_state_attr(app_instance: Vertebra, name: str, value: Any) -> None:
    """Bind value to both dictionary key and attribute access on Vertebra application state."""
    app_instance.state[name] = value
    setattr(app_instance.state, name, value)
