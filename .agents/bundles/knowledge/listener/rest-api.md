---
type: concept
title: Listener REST API & MCP Architecture
description: Native Vertebra application factory, vtb runtime verification,
  SecurityPlugin authentication, AgentPlugin MCP 2026-07-28
  tools/resources/prompts/skills, ConfirmationGate, TelemetryPlugin, and
  endpoint catalog.
status: stable
tags:
  - reference
  - listener
  - api
  - mcp
  - vertebra
  - security
  - opentelemetry
generated:
  by: flow/0.30.1
  at: "2026-12-02T22:25:00Z"
verified:
  - by: agent:bb-executor
    at: "2026-12-02T22:25:00Z"
    commit: 930a484
sources:
  - id: listener-app
    resource: repo:src/goe/listener/app.py::create_app
    title: Native Vertebra Listener Application Factory
  - id: listener-mcp
    resource: repo:src/goe/listener/mcp.py::build_agent_plugin
    title: AgentPlugin MCP Configuration and ConfirmationGate
  - id: listener-runtime
    resource: repo:src/goe/listener/runtime.py::verify_listener_runtime
    title: Vertebra Runtime Readiness Verifier and Launch Builders
  - id: listener-security
    resource: repo:src/goe/listener/security.py::build_security_plugin
    title: SecurityPlugin Shared-Token, IAP, and Rate-Limit Configuration
---

# Listener REST API & MCP Architecture

<!-- truth: start -->
- `create_app` (`src/goe/listener/app.py`) builds a native `Vertebra` app wiring `SystemController`, `SchemasController`, `TablesController`, `OrchestrationController`, `GOEResourcesController` (`goe://`), `GOEPromptController`, `QueuePlugin`, and `GOEAgentPlugin`.[^listener-app][^listener-mcp]
- `build_security_plugin` (`src/goe/listener/security.py`) verifies `x-goe-console-key`, `Authorization: Bearer`, or optional Cloud Run IAP assertions across `/api/*` and `POST /mcp`, while health, OpenAPI, and `/.well-known/mcp.json` routes stay public.[^listener-security]
- Mutating MCP tools (`execute_offload`, `present_table`, `apply_schema_sync`, `cancel_offload_job`, `invalidate_listener_cache`) require `ConfirmationGate` approval (`MCPInputRequired` MRTR or signed HMAC-SHA256 `confirmation_token`) inside an active `AgentContext`. Direct HTTP REST `POST` calls run without an extra round-trip.[^listener-mcp]
- `goe listener start` checks `vertebra-core>=0.9.0` via `verify_listener_runtime()` (`src/goe/listener/runtime.py`) and launches `vtb run goe.listener.app:create_app`.[^listener-runtime]
<!-- truth: end -->

The GOE Listener (`src/goe/listener/`) runs natively on the `Vertebra` Rust and Python runtime. It exposes catalog discovery, dry-run offload planning, schema drift sync, cross-database validation, durable jobs, and Model Context Protocol (`2026-07-28`) endpoints.

## Application Architecture

- **Framework**: `create_app` (`src/goe/listener/app.py`) constructs `vertebra.Vertebra` with `FrozenBaseStruct` request and response models (`src/goe/listener/schemas.py`) and app-scoped `Provider` bindings. `AutowirePlugin(AutowireConfig(domain_packages=("goe.listener",)))` discovers controllers alongside `SystemService` and `ListenerOperationsService`. HTTP workers do not spawn background worker loops on startup.[^listener-app]
- **Server Runtime & CLI**: `verify_listener_runtime()` (`src/goe/listener/runtime.py`) verifies `vertebra-core>=0.9.0` metadata, `vertebra._vertebra`, bundled `vertebra-server` or `vtb`, and `vertebra.supervisor.run_supervisor`. `build_server_launch_command()` builds `vtb run goe.listener.app:create_app --topology shm --workers <N> --threads 1 --drain-timeout 30 --with-workers|--no-workers`, while `goe listener worker` runs `vtb run goe.listener.app:create_app --worker-only`.[^listener-runtime]
- **Plugins, Stores & Middleware**:
  - `SecurityPlugin` (`src/goe/listener/security.py`): Enforces shared-token, optional IAP JWT, and sliding-window rate-limit checks (`RateLimitConfig`, 600 requests per 60s) across REST `/api/*` and `POST /mcp`.[^listener-security]
  - `ProblemDetailsPlugin` & Exception Handlers (`src/goe/listener/exceptions/handlers.py`): Formats RFC 9457 error responses alongside `http_exception_handler` and `generic_exception_handler`.
  - `GOEAgentPlugin` (`AgentPlugin` subclass in `src/goe/listener/mcp.py`): Exposes Streamable HTTP `POST /mcp` (`MCP 2026-07-28`) and `/.well-known/mcp.json` via `build_mcp_config()` and `build_agent_plugin()`. It wires `CacheMCPTaskStore` (`shm://goe-mcp-tasks` with `memory://` fallback), `MCPSkillsConfig` (`FilesystemSkillSource`), `GOEPromptController`, `ConfirmationGate`, and `AgentTelemetryRecorder`.[^listener-mcp]
  - `QueuePlugin` (`src/goe/listener/jobs/worker.py`): Registers `QueueService` and `goe.execute_command` over `GOECommandQueueBackend`, paired with `ZPagesPlugin` (`LameDuckController`, `drain_grace_seconds`).
  - `ListenerTelemetryPlugin` (`TelemetryPlugin` subclass in `src/goe/listener/telemetry.py`): Registers when `GOE_OTEL_ENABLED=true`. It bridges `ObservabilityRuntime` tracer and meter providers, W3C `traceparent` headers, `http.server.request.duration`, and `goe.mcp.tool.<name>` spans while excluding `/api/system/status/`.
  - `_ListenerOpenAPIPlugin` & CORS: Serves OpenAPI `3.1.0` at `/schema/openapi.json`, Scalar UI at `/docs` and `/schema`, and Swagger UI at `/schema/swagger`, excluding MCP, resource, prompt, agent, and `OPTIONS` routes. `CorsOffloadSpec` handles `/api/*` preflight and response CORS headers.
  - **Registered Stores**: `Vertebra(stores=...)` attaches `"listener_cache"` (`ListenerCache.store` on `shm://goe-listener-cache`) and `"mcp_tasks"` (`CacheMCPTaskStore` on `shm://goe-mcp-tasks`).

## Authentication & Mutating Tool Confirmation

- **Identity Resolution (`ListenerIdentitySource` in `src/goe/listener/security.py`)**: Compares `x-goe-console-key` or `Authorization: Bearer` in constant time (`hmac.compare_digest`) against `OFFLOAD_LISTENER_SHARED_TOKEN` (`settings.shared_token`). When `OFFLOAD_LISTENER_ENABLE_IAP=true` and `OFFLOAD_LISTENER_JWT_AUDIENCE` is set, `IapIdentitySource` verifies Cloud Run IAP assertion headers. Local anonymous access (`local-anonymous`) is permitted only when both shared token and IAP are unset.[^listener-security]
- **Public & Excluded Paths (`PUBLIC_EXCLUDE_PATHS`)**: `/api/system/status`, `/api/system/status/`, `/docs`, `/schema`, `/schema/swagger`, `/schema/openapi.json`, `/health`, `/healthz`, `/readyz`, and `/.well-known/mcp.json` bypass authentication and rate limits.
- **MCP Confirmation (`ConfirmationGate` in `src/goe/listener/mcp.py`)**:
  - Subclasses `vertebra.agent.ConfirmationGate` and inspects `current_agent_context()`. Direct HTTP REST `POST` requests have no `AgentContext` and run without an MCP confirmation step.
  - Mutating tools (`execute_offload`, `present_table`, `apply_schema_sync` when `execute=True`, `cancel_offload_job`, and `invalidate_listener_cache`) declare `requires_confirmation=True`. Under MCP (`POST /mcp` or `goe listener mcp stdio`), `ConfirmationGate` accepts a Vertebra confirmation ticket or enforces two flows:
    1. **Two-round MRTR (`MCPInputRequired`)**: Returns `MCPInputRequired` with an `elicitation/create` boolean form and signed `MRTRManager` continuation state holding an HMAC-SHA256 token (`OFFLOAD_LISTENER_CONFIRMATION_TTL_SECONDS`, default `300s`). Round 2 accepts `confirm=true` with matching caller identity and payload digest.
    2. **One-round Preview Token**: `preview_offload_plan` and `preview_schema_drift` (`goe://schemas/{schema_name}/{table_name}/drift`) mint a `ConfirmationChallenge`. Callers pass `confirmation_token` in the request body or the `x-goe-mcp-confirmation-token` header.

## REST & MCP Endpoint Catalog

### System, Schemas & Tables Endpoints (`/api/system/`)
- `GET /api/system/status/` (`HEAD /api/system/status/`): Public liveness health check (`{"status": "OK"}`).
- `GET /api/system/connectivity/`: Runs `ConnectRunner` connectivity probes (`@mcp_tool("check_connectivity")`).
- `GET /api/system/config/`: Returns `ListenerConfig` with active listener endpoints from `job_store.list_active_heartbeats()` (`@mcp_tool("get_listener_config")`).
- `GET /api/system/reports/status/`: Collects a multi-table or single-table `StatusReportEnvelope` via `SystemService` (`@mcp_tool("generate_status_report")`).
- `POST /api/system/cache/invalidate/`: Evicts matching `ListenerCache` keys by prefix or clears the cache when `prefix` is empty (`@mcp_tool("invalidate_listener_cache", requires_confirmation=True)`).
- `GET /api/system/schemas/`: Lists offloadable schemas (`@mcp_tool("get_offloadable_schemas")`).
- `GET /api/system/schemas/{schema_name}/`: Lists offloadable tables for a schema (`@mcp_tool("get_offloadable_tables")`).
- `GET /api/system/schemas/{schema_name}/{table_name}/columns/`: Returns ordered `ColumnDetail` entries (`@mcp_tool("get_table_columns")`).
- `GET /api/system/schemas/{schema_name}/{table_name}/partitions/`: Returns partition high-water marks and nested subpartitions (`@mcp_tool("get_table_partitions")`).
- `GET /api/system/schemas/{schema_name}/{table_name}/status/`: Returns a single-table `TableStatusReport` (`@mcp_tool("get_table_offload_status")`).
- `GET /api/system/schemas/{schema_name}/{table_name}/drift/`: Compares live frontend and backend columns via `SchemaSyncService` and returns `SchemaDiff` with `ddl_statements` and an `apply_schema_sync` `ConfirmationChallenge` (`@mcp_tool("preview_schema_drift")`).
- `GET /api/system/schemas/{schema_name}/{table_name}/metadata/`: Returns persisted `TableOffloadMetadataResponse` from `OracleRepositoryService` or `404 TableMetadataNotFound` (`@mcp_tool("get_table_offload_metadata")`).

### Orchestration Endpoints (`/api/orchestration/`)
- `GET /api/orchestration/executions/`: Lists historical command executions (`@mcp_tool("get_command_executions")`).
- `GET /api/orchestration/executions/{execution_id}/`: Returns execution metadata and optional step timings (`@mcp_tool("get_command_execution")`).
- `GET /api/orchestration/executions/{execution_id}/execution-log/`: Reads a size-capped execution log tail (`settings.max_log_bytes`) with `log_resource_uri="goe://executions/{execution_id}/log"` (`@mcp_tool("get_command_execution_log")`).
- `GET /api/orchestration/executions/{execution_id}/execution-log/link/`: Returns a `ResourceLinkContent` pointer to `goe://executions/{execution_id}/log` (`@mcp_tool("get_execution_log_link")`).
- `GET /api/orchestration/jobs/`: Lists durable jobs from `GOE_QUEUE_JOBS` (`@mcp_tool("list_offload_jobs")`).
- `GET /api/orchestration/jobs/{execution_id}/`: Retrieves a single durable `JobStatusResponse` by `execution_id` (`@mcp_tool("get_offload_job")`).
- `POST /api/orchestration/offload/preview/`: Runs read-only `OffloadPipeline.plan()` via `ListenerOperationsService.preview_offload` and returns `OffloadPlanPreview` with a signed `ConfirmationChallenge` (`@mcp_tool("preview_offload_plan")`).
- `POST /api/orchestration/offload/`: Enqueues a durable offload job into `GOE_QUEUE_JOBS` (`@mcp_tool("execute_offload", requires_confirmation=True)`). Under MCP, returns `ToolCallOutput` with `goe://jobs/{execution_id}` and `goe://executions/{execution_id}/log` `ResourceLinkContent` blocks.
- `POST /api/orchestration/present/`: Enqueues a durable table presentation job into `GOE_QUEUE_JOBS` (`@mcp_tool("present_table", requires_confirmation=True)`).
- `POST /api/orchestration/sync/`: Previews or applies additive target warehouse DDL via `ListenerOperationsService.synchronize_schema` and invalidates table and schema cache prefixes (`@mcp_tool("apply_schema_sync", requires_confirmation=True)`).
- `POST /api/orchestration/validate/`: Executes read-only cross-database count, aggregate, or DuckDB 2.0 row-diff validation (`@mcp_tool("validate_table")`).
- `POST /api/orchestration/executions/{execution_id}/cancel/`: Cancels a `ready` job in `GOE_QUEUE_JOBS` immediately or flags a `claimed` job for cooperative cancellation (`@mcp_tool("cancel_offload_job", requires_confirmation=True)`).

### MCP Resources, Prompts, Skills & CLI Transports
- **`GOEResourcesController` (`src/goe/listener/controllers/resources.py`, `path="/api/_mcp/resources"`, `include_in_schema=False`)**:
  - Static resources: `goe://system/status`, `goe://system/connectivity`, `goe://system/config`, `goe://reports/status`, `goe://schemas`, `goe://executions`, `goe://jobs`.
  - RFC 6570 resource templates: `goe://reports/status/{schema_filter}`, `goe://schemas/{schema_name}/tables`, `goe://schemas/{schema_name}/{table_name}/columns`, `goe://schemas/{schema_name}/{table_name}/partitions`, `goe://schemas/{schema_name}/{table_name}/status`, `goe://schemas/{schema_name}/{table_name}/drift`, `goe://schemas/{schema_name}/{table_name}/metadata`, `goe://executions/{execution_id}`, `goe://executions/{execution_id}/log`, `goe://jobs/{execution_id}`.
- **`GOEPromptController` (`src/goe/listener/controllers/prompts.py`, `PromptController`)**: Publishes DBA workflow prompts: `plan_table_offload`, `diagnose_failed_execution`, `reconcile_schema_drift`, and `audit_schema_readiness`.
- **Packaged MCP Skills (`src/goe/listener/skills/<name>/SKILL.md`)**: Loaded by `FilesystemSkillSource` (`MCPSkillsConfig`) as `skill://goe-offload-operations/SKILL.md`, `skill://goe-diagnostics-and-recovery/SKILL.md`, and `skill://goe-schema-drift-and-validation/SKILL.md`.
- **CLI MCP Transports (`src/goe/cli/commands/listener.py`)**: `goe listener mcp stdio` runs `run_stdio_server` in-process, `goe listener mcp bridge` runs `run_stdio_http_bridge` with `StaticTokenSource` or `OidcTokenSource`, and `goe listener mcp inspect` prints the live MCP catalog.

[^listener-app]: `src/goe/listener/app.py::create_app` — Native `Vertebra` Listener application factory.
[^listener-mcp]: `src/goe/listener/mcp.py::build_agent_plugin` — Native `AgentPlugin` MCP `2026-07-28` factory, `CacheMCPTaskStore`, and `ConfirmationGate`.
[^listener-runtime]: `src/goe/listener/runtime.py::verify_listener_runtime` — Vertebra runtime readiness verifier and `vtb` launch builders.
[^listener-security]: `src/goe/listener/security.py::build_security_plugin` — `SecurityPlugin`, `ListenerIdentitySource`, IAP, and rate-limit configuration.
