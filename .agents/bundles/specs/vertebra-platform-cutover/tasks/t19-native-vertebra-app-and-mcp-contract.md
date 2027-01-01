---
type: Task
id: "vertebra-platform-cutover:t19"
chapter_id: null
title: "Build Native Vertebra App and Protocol Contract"
description: "Replace Litestar create_app in src/goe/listener/app.py with native
  Vertebra registering SecurityPlugin, ProblemDetailsPlugin, TelemetryPlugin,
  ZPagesPlugin, AutowirePlugin, QueuePlugin, AgentPlugin, and OpenAPIConfig."
worksheet_format: compact
status: stable
state: completed
priority: P1
verification_strategy: integration_acceptance
depends_on:
  - "vertebra-platform-cutover:t18"
read_set:
  - "src/goe/listener/app.py:1-148"
  - "tests/unit/listener/test_listener_cache_and_controllers.py:1-228"
  - "tests/unit/listener/test_vertebra_runtime_integration.py:1-193"
  - "tests/unit/listener/test_mcp_protocol_contract.py:1-160"
files:
  - src/goe/listener/app.py
tests:
  - tests/unit/listener/test_listener_cache_and_controllers.py
  - tests/unit/listener/test_vertebra_runtime_integration.py
  - tests/unit/listener/test_mcp_protocol_contract.py
estimated_loc: 210
plan_revision: 1
plan_commit: "930a484"
state_revision: 1
claimed_by: null
claimed_at: null
commit: f7726ae
created_at: "2026-12-02T18:25:00Z"
updated_at: "2026-12-02T18:25:00Z"
sources:
  - id: listener-app
    resource: "repo:src/goe/listener/app.py::create_app"
    title: "GOE Listener Application Factory"
tags:
  - listener
  - vertebra
  - openapi
  - mcp
---

# Build Native Vertebra App and Protocol Contract

## Objective & Scope Boundary

Replace `Litestar` in `src/goe/listener/app.py` with native `vertebra.Vertebra(...)` registering `SecurityPlugin`, `ProblemDetailsPlugin`, `TelemetryPlugin`, `ZPagesPlugin`, `AutowirePlugin`, `QueuePlugin`, `AgentPlugin`, and `OpenAPIConfig`.[^listener-app] Bind app-scoped `Provider` entries and `stores={"listener_cache": cache.store, "mcp_tasks": mcp_task_store}` without spawning background worker loops inside HTTP worker startup.

## Bounded Read Manifest

- `src/goe/listener/app.py:1-148`
- `tests/unit/listener/test_listener_cache_and_controllers.py:1-228`
- `tests/unit/listener/test_vertebra_runtime_integration.py:1-193`
- `tests/unit/listener/test_mcp_protocol_contract.py:1-160`

## Contracts & Edge Cases

- `create_app(dependencies: dict[str, Any] | None = None, *, startup_hooks: Sequence[Callable[[Vertebra], Awaitable[None] | None]] = ()) -> Vertebra` registers app-scoped `Provider` entries for `system_service`, `operations_service`, `listener_cache`, `job_store`, and `confirmation_gate` (overridable via `dependencies` in unit tests).
- Register `SecurityPlugin`, `ProblemDetailsPlugin`, `TelemetryPlugin` (when `telemetry.enabled`), `ZPagesPlugin`, `AutowirePlugin` (`domain_packages=["goe.listener"]`), `QueuePlugin` (`build_queue_plugin`), and `AgentPlugin` (`build_agent_plugin`).
- Configure `OpenAPIConfig` with `title="GOE Listener REST API"`, `version=goe_version()`, Scalar UI at `/docs` and `/schema` (`mcp_endpoint="/mcp"`), Swagger UI at `/schema/swagger`, and OpenAPI 3.1 JSON at `/schema/openapi.json`.
- Bind `stores={"listener_cache": cache.store, "mcp_tasks": mcp_task_store}` and attach `app_instance.state.listener_cache` plus `app_instance.state.job_store` during lifespan startup while never starting per-HTTP-worker `DurableJobWorker` tasks.

## Test Matrix

| Case | Input | Expected Output / Error |
| --- | --- | --- |
| Native `Vertebra` dispatch & OpenAPI | `GET /docs`, `GET /schema`, `GET /schema/swagger`, `GET /schema/openapi.json`, `OPTIONS` CORS, `HEAD /api/system/status/` | Serves Scalar (`mcp_endpoint="/mcp"`), Swagger, OpenAPI 3.1 JSON, CORS preflight headers, and `200` `HEAD` status |
| Lifespan startup failure propagation | `create_app(startup_hooks=(failing_hook,))` | Raises startup exception and refuses traffic |
| Zero per-HTTP-worker loop spawning | Startup of `create_app()` | Populates `stores` and `state` without spawning in-HTTP-worker polling tasks |
| End-to-end MCP `2026-07-28` contract | Discovery, `tools/list`, `resources/read`, `prompts/get`, `tasks/get`, and mutating tool confirmation refusals | Passes HTTP `/mcp` and stdio JSON-RPC contract scenarios |

## Verification

- `GOOGLE_API_USE_CLIENT_CERTIFICATE=false uv run pytest tests/unit/listener/test_listener_cache_and_controllers.py tests/unit/listener/test_vertebra_runtime_integration.py tests/unit/listener/test_mcp_protocol_contract.py -q --tb=short`
- `uv run ruff check src/goe/listener/app.py tests/unit/listener/test_listener_cache_and_controllers.py tests/unit/listener/test_vertebra_runtime_integration.py tests/unit/listener/test_mcp_protocol_contract.py`
- `uv run mypy src/goe/listener/app.py`

## Acceptance Criteria

- [ ] Maps to R11 and R12: `src/goe/listener/app.py` constructs native `vertebra.Vertebra` with zero `litestar*` imports and zero HTTP-worker background task loops.
- [ ] Scalar (`/docs`, `/schema`), Swagger (`/schema/swagger`), OpenAPI 3.1 (`/schema/openapi.json`), and MCP `2026-07-28` endpoints pass acceptance tests.
- [ ] All three Listener integration/contract test suites, `ruff`, and strict `mypy` exit `0`.

[^listener-app]: `src/goe/listener/app.py::create_app` — Native `Vertebra` application factory for the GOE Listener.
