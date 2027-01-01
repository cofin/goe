---
type: Task
id: "vertebra-platform-cutover:t16"
chapter_id: null
title: "Migrate System, Schemas, and Tables Controllers"
description: "Migrate SystemController, SchemasController, and TablesController
  from litestar/litestar_mcp to native vertebra routing/DI and
  vertebra.agent.mcp decorators, adding invalidate_listener_cache."
worksheet_format: compact
status: stable
state: completed
priority: P1
verification_strategy: behavior_tdd
depends_on:
  - "vertebra-platform-cutover:t12"
  - "vertebra-platform-cutover:t15"
read_set:
  - "src/goe/listener/controllers/system.py:1-117"
  - "src/goe/listener/controllers/schemas.py:1-74"
  - "src/goe/listener/controllers/tables.py:1-157"
  - "tests/unit/listener/test_system_controllers.py:1-160"
files:
  - src/goe/listener/controllers/system.py
  - src/goe/listener/controllers/schemas.py
  - src/goe/listener/controllers/tables.py
tests:
  - tests/unit/listener/test_system_controllers.py
estimated_loc: 180
plan_revision: 1
plan_commit: "930a484"
state_revision: 1
claimed_by: null
claimed_at: null
commit: f7726ae
created_at: "2026-12-02T18:25:00Z"
updated_at: "2026-12-02T18:25:00Z"
sources:
  - id: sys-ctrl
    resource: "repo:src/goe/listener/controllers/system.py::SystemController"
    title: "Listener System Health, Connectivity, and Config Controller"
  - id: sch-ctrl
    resource: "repo:src/goe/listener/controllers/schemas.py::SchemasController"
    title: "Listener Offloadable Schemas Controller"
  - id: tbl-ctrl
    resource: "repo:src/goe/listener/controllers/tables.py::TablesController"
    title: "Listener Table Metadata, Drift, and Status Controller"
tags:
  - listener
  - controllers
  - mcp
  - vertebra
---

# Migrate System, Schemas, and Tables Controllers

## Objective & Scope Boundary

Migrate `SystemController`, `SchemasController`, and `TablesController` from `litestar`, `litestar_security`, and `litestar_mcp` to native `vertebra` routing and `vertebra.agent.mcp` (`@mcp_tool`). Add the `invalidate_listener_cache` endpoint and mutating MCP tool (`requires_confirmation=True`) to `SystemController`.[^sys-ctrl][^sch-ctrl][^tbl-ctrl]

## Bounded Read Manifest

- `src/goe/listener/controllers/system.py:1-117`
- `src/goe/listener/controllers/schemas.py:1-74`
- `src/goe/listener/controllers/tables.py:1-157`
- `tests/unit/listener/test_system_controllers.py:1-160`

## Contracts & Edge Cases

- Replace `SecureController` and `litestar` route/parameter imports with `vertebra` (`Controller`, `get`, `head`, `post`, `FromPath`, `FromQuery`, `JSONBody`, `NamedDependency`) and `vertebra.agent.mcp.mcp_tool` across all three controllers.
- Keep `GET /api/system/status/` and `HEAD /api/system/status/` public (matching `PUBLIC_EXCLUDE_PATHS`), while protecting `/api/system/connectivity/`, `/api/system/config/`, `/api/system/reports/status/`, `/api/system/cache/invalidate/`, `/api/system/schemas/*`, and `/api/system/schemas/{schema_name}/{table_name}/*`.
- Define `CacheInvalidationRequest(FrozenBaseStruct, frozen=True)` (`prefix: str | None = None`, `confirmation_token: str | None = None`) and `CacheInvalidationResponse(FrozenBaseStruct, frozen=True)` (`evicted: int`, `prefix: str | None = None`) in `src/goe/listener/controllers/system.py`.
- Add `@post("/cache/invalidate/")` + `@mcp_tool("invalidate_listener_cache", requires_confirmation=True, ...)` on `SystemController`, evicting matching keys via `await listener_cache.invalidate_prefix(prefix)` (or clearing all entries when `prefix` is empty/`None`).

## Test Matrix

| Case | Input | Expected Output / Error |
| --- | --- | --- |
| Public status probes | `GET /api/system/status/` and `HEAD /api/system/status/` without auth header | Returns `200` `{"status": "OK"}` on `GET` and `200` empty body on `HEAD` |
| Cached schema and table routes | `GET /api/system/schemas/`, `/{schema_name}/`, `/columns/`, `/partitions/`, `/metadata/` | Populates `ListenerCache` on first call, serves second call from cache, and returns `404` on missing metadata |
| `invalidate_listener_cache` endpoint & tool | `POST /api/system/cache/invalidate/` with `{"prefix": "tables:SH:SALES"}` and `@mcp_tool` metadata check | Evicts matching keys, returns `CacheInvalidationResponse`, and marks `requires_confirmation=True` |

## Verification

- `GOOGLE_API_USE_CLIENT_CERTIFICATE=false uv run pytest tests/unit/listener/test_system_controllers.py -q --tb=short`
- `uv run ruff check src/goe/listener/controllers/system.py src/goe/listener/controllers/schemas.py src/goe/listener/controllers/tables.py tests/unit/listener/test_system_controllers.py`
- `uv run mypy src/goe/listener/controllers/system.py src/goe/listener/controllers/schemas.py src/goe/listener/controllers/tables.py`

## Acceptance Criteria

- [ ] Maps to R12: `system.py`, `schemas.py`, and `tables.py` contain zero `litestar*` imports and use native `vertebra` + `vertebra.agent.mcp` decorators.
- [ ] `invalidate_listener_cache` is exposed with `requires_confirmation=True`.
- [ ] `tests/unit/listener/test_system_controllers.py`, `ruff`, and strict `mypy` exit `0`.

[^sys-ctrl]: `src/goe/listener/controllers/system.py::SystemController` — `/api/system` status, connectivity, config, and report endpoints.
[^sch-ctrl]: `src/goe/listener/controllers/schemas.py::SchemasController` — `/api/system/schemas` discovery endpoints.
[^tbl-ctrl]: `src/goe/listener/controllers/tables.py::TablesController` — `/api/system/schemas/{schema}/{table}` metadata, partition, and drift endpoints.
