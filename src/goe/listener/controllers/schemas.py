# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Schemas controller for native Vertebra GOE Listener."""

from __future__ import annotations

from collections.abc import Sequence
from typing import ClassVar

from vertebra import Controller, FromPath, NamedDependency, get
from vertebra.agent.mcp import mcp_tool

from goe.listener import schemas
from goe.listener.cache import ListenerCache
from goe.listener.mcp import READ_ONLY_TOOL_ANNOTATIONS
from goe.listener.services.system import SystemService
from goe.util.concurrency import async_

__all__ = ("SchemasController",)


class SchemasController(Controller):
    """Controller for /api/system/schemas discovery endpoints."""

    path: ClassVar[str] = "/api/system/schemas"
    tags: ClassVar[Sequence[str]] = ("Schemas",)

    @get("/")
    @mcp_tool(
        "get_offloadable_schemas",
        description=(
            "List database schemas eligible for GOE offload along with hybrid schema existence, table counts, "
            "and byte sizes."
        ),
        annotations=READ_ONLY_TOOL_ANNOTATIONS,
    )
    async def get_offloadable_schemas(
        self,
        system_service: NamedDependency[SystemService],
        listener_cache: NamedDependency[ListenerCache],
    ) -> schemas.OffloadableSchemas:
        """Get list of offloadable schemas backed by ListenerCache."""
        raw_schemas = await listener_cache.get_or_load(
            "schemas:all",
            lambda: async_(system_service.get_schemas)(),
        )
        typed_results = [schemas.OffloadableSchema.from_item(item) for item in (raw_schemas or [])]
        return schemas.OffloadableSchemas(count=len(typed_results), results=typed_results)

    @get("/{schema_name:str}/")
    @mcp_tool(
        "get_offloadable_tables",
        description=(
            "List tables in a frontend schema with offload status, partitioning, and byte sizes for readiness "
            "auditing or table discovery."
        ),
        annotations=READ_ONLY_TOOL_ANNOTATIONS,
    )
    async def get_offloadable_tables(
        self,
        system_service: NamedDependency[SystemService],
        listener_cache: NamedDependency[ListenerCache],
        schema_name: FromPath[str],
    ) -> schemas.TableDetails:
        """Get list of tables for a schema backed by ListenerCache."""
        cache_key = f"schemas:{schema_name.upper()}:tables"
        raw_tables = await listener_cache.get_or_load(
            cache_key,
            lambda: async_(system_service.get_schema_tables)(schema_name),
        )
        typed_results = [schemas.TableDetail.from_item(item) for item in (raw_tables or [])]
        return schemas.TableDetails(count=len(typed_results), results=typed_results)
