# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""System controller for native Vertebra GOE Listener."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from typing import Any, ClassVar, cast

from vertebra import Controller, FromQuery, JSONBody, NamedDependency, Route, get, post
from vertebra.agent import current_agent_context
from vertebra.agent.mcp import mcp_tool

from goe.connect.models import ConnectivityReport
from goe.listener import schemas
from goe.listener.cache import ListenerCache
from goe.listener.jobs.store import JobStoreProtocol
from goe.listener.mcp import IDEMPOTENT_MUTATION_ANNOTATIONS, READ_ONLY_TOOL_ANNOTATIONS, ConfirmationGate
from goe.listener.schemas import CacheInvalidationRequest, CacheInvalidationResponse
from goe.listener.services.system import SystemService
from goe.report.models import StatusReportEnvelope
from goe.util.concurrency import async_

__all__ = (
    "CacheInvalidationRequest",
    "CacheInvalidationResponse",
    "SystemController",
)

_DEFAULT_CACHE_INVALIDATION_REQUEST = CacheInvalidationRequest()


def _head(
    path: str = "/",
    *,
    status_code: int = 200,
    tags: Sequence[str] = (),
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Attach a native Vertebra HEAD route definition to a controller handler."""

    def decorator(handler: Callable[..., Any]) -> Callable[..., Any]:
        routes: list[Route] = list(getattr(handler, "__vertebra_routes__", ()))
        routes.append(
            Route(
                method="HEAD",
                path=path,
                handler=handler,
                status_code=status_code,
                tags=tuple(tags),
            )
        )
        target: Any = handler
        target.__vertebra_routes__ = routes
        return handler

    return decorator


class SystemController(Controller):
    """Controller for /api/system status, connectivity, configuration, reports, and cache invalidation."""

    path: ClassVar[str] = "/api/system"
    tags: ClassVar[Sequence[str]] = ("System",)

    @get("/status/")
    async def health_check(self) -> schemas.HealthCheck:
        """Run basic application health check."""
        return schemas.HealthCheck(status="OK")

    @_head("/status/", status_code=200)
    async def health_check_head(self) -> None:
        """Respond to HEAD /api/system/status/ health probes with an empty body."""
        return None

    @get("/connectivity/")
    @mcp_tool(
        "check_connectivity",
        description=(
            "Execute frontend, backend, and staging storage connectivity probes before planning or executing "
            "an offload or schema sync, returning a ConnectivityReport with per-probe latency and error details."
        ),
        annotations=READ_ONLY_TOOL_ANNOTATIONS,
    )
    async def check_connectivity(
        self,
        system_service: NamedDependency[SystemService],
    ) -> ConnectivityReport:
        """Run connectivity probes off the event loop and return the report."""
        return await asyncio.to_thread(system_service.check_connectivity)

    @get("/config/")
    @mcp_tool(
        "get_listener_config",
        description=(
            "Retrieve GOE Listener endpoint metadata, database unique name, active listeners, and "
            "frontend/backend types."
        ),
        annotations=READ_ONLY_TOOL_ANNOTATIONS,
    )
    async def get_configuration(
        self,
        system_service: NamedDependency[SystemService],
        listener_cache: NamedDependency[ListenerCache],
        job_store: NamedDependency[JobStoreProtocol],
    ) -> schemas.ListenerConfig:
        """Get listener configuration metadata without blocking the event loop."""
        heartbeats = await asyncio.to_thread(job_store.list_active_heartbeats)
        active_urls = [hb.host_url for hb in heartbeats if hb.host_url]
        if not active_urls and hasattr(system_service, "get_active_listener_endpoints"):
            fallback_endpoints = await system_service.get_active_listener_endpoints()
            active_urls = [str(item) for item in (fallback_endpoints or []) if item is not None]

        db_unique_name = await listener_cache.get_or_load(
            "system:db_unique_name",
            lambda: async_(system_service.get_db_unique_name)(),
        )
        return schemas.ListenerConfig(
            endpoint_id=str(system_service.generate_listener_endpoint_id()),
            listener_group_id=str(system_service.generate_listener_group_id()),
            db_unique_name=str(db_unique_name),
            active_listeners=active_urls,
            version=system_service.get_version(),
            frontend_type=system_service.get_frontend_type(),
            backend_type=system_service.get_backend_type(),
        )

    @get("/reports/status/")
    @mcp_tool(
        "generate_status_report",
        description=(
            "Generate an aggregated Offload Status Report across schemas or for a specific schema/table, "
            "returning database rollup totals and per-table TableStatusReport metrics."
        ),
        annotations=READ_ONLY_TOOL_ANNOTATIONS,
    )
    async def generate_status_report(
        self,
        system_service: NamedDependency[SystemService],
        schema_name: FromQuery[str | None] = None,
        table_name: FromQuery[str | None] = None,
        demo: FromQuery[bool] = False,
    ) -> StatusReportEnvelope:
        """Generate an Offload Status Report envelope off the event loop."""
        return await async_(system_service.get_status_report)(
            schema_name=schema_name,
            table_name=table_name,
            demo=demo,
        )

    @post("/cache/invalidate/")
    @mcp_tool(
        "invalidate_listener_cache",
        description=(
            "Evict matching keys from the shared ListenerCache by prefix, or clear all cached entries "
            "when prefix is omitted or empty."
        ),
        annotations=IDEMPOTENT_MUTATION_ANNOTATIONS,
    )
    async def invalidate_listener_cache(
        self,
        listener_cache: NamedDependency[ListenerCache],
        confirmation_gate: NamedDependency[ConfirmationGate],
        data: JSONBody[CacheInvalidationRequest] = _DEFAULT_CACHE_INVALIDATION_REQUEST,
    ) -> CacheInvalidationResponse:
        """Evict matching ListenerCache keys by prefix or clear all cached entries when prefix is empty."""
        normalized_prefix = (data.prefix or "").strip() if data is not None else ""
        ctx = current_agent_context()
        if ctx is not None:
            require_fn = getattr(confirmation_gate, "require_mcp_confirmation", None)
            if callable(require_fn):
                challenge_result = require_fn(
                    tool_name="invalidate_listener_cache",
                    owner_table=normalized_prefix or "*",
                    payload={"prefix": normalized_prefix or None},
                    confirmation_token=data.confirmation_token if data is not None else None,
                )
                if challenge_result is not None:
                    return cast("CacheInvalidationResponse", challenge_result)
        evicted = await listener_cache.invalidate_prefix(normalized_prefix)
        return CacheInvalidationResponse(
            evicted=evicted,
            prefix=normalized_prefix or None,
        )
