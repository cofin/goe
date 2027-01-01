---
type: decision
title: "ADR-003: Staged OffloadPipeline, Native Vertebra Listener & Oracle
  Durable Job Queue"
description: Decompose offload orchestration into a staged immutable
  OffloadPipeline and run the REST and MCP Listener on native Vertebra with an
  Oracle durable job queue.
status: stable
tags:
  - decision
  - adr
  - orchestration
  - listener
  - vertebra
  - mcp
generated:
  by: flow/0.26.0
  at: "2026-11-01T15:25:00Z"
verified:
  - by: agent:bb-executor
    at: "2026-12-02T22:25:00Z"
    commit: 930a484
sources:
  - id: pipeline
    resource: repo:src/goe/orchestration/pipeline.py::OffloadPipeline
    title: Staged Offload Pipeline
  - id: job-store
    resource: repo:src/goe/listener/jobs/store.py::GOEOracleQueueStore
    title: Oracle Durable Listener Job Store
  - id: job-worker
    resource: repo:src/goe/listener/jobs/worker.py::GOEWorkerRunner
    title: Vertebra QueueService and Multi-Lane WorkerRunner
  - id: listener-runtime
    resource: repo:src/goe/listener/runtime.py::verify_listener_runtime
    title: Vertebra Listener Runtime Verification and Command Builders
  - id: listener-mcp
    resource: repo:src/goe/listener/mcp.py::build_agent_plugin
    title: Native Vertebra AgentPlugin MCP Configuration and ConfirmationGate
  - id: listener-tel
    resource: repo:src/goe/listener/telemetry.py::build_listener_otel_plugin
    title: Listener TelemetryPlugin and MCP Span Hooks
---

# ADR-003: Staged OffloadPipeline, Native Vertebra Listener & Oracle Durable Job Queue

<!-- truth: start -->
- **Status**: Accepted (`stable`).
- **Decision**: Execute offloads through the staged `OffloadPipeline` (`SourceDiscoveryStage -> BoundaryResolutionStage -> SchemaAndTransportPlanningStage -> OffloadPlanExecutor`) with explicit `ExecutionContext` and `ExecutionSink`. Serve REST and MCP `2026-07-28` natively on `Vertebra` (`vtb run goe.listener.app:create_app` with `AgentPlugin` and `TelemetryPlugin`). Persist asynchronous jobs exclusively in Oracle (`GOE_QUEUE_JOBS`, `GOE_QUEUE_LEASES`, `GOE_QUEUE_UNIQUE_KEYS`, and `GOE_LISTENER_ENDPOINTS`) and run them through `QueueService` and `GOEWorkerRunner`.[^pipeline][^job-store][^job-worker][^listener-runtime][^listener-mcp][^listener-tel]
<!-- truth: end -->

## Context

Offload orchestration separates discovery, boundary resolution, transport planning, and execution into immutable stages with explicit `ExecutionContext` and `ExecutionSink` objects. This keeps dry-run previews side-effect-free and lets concurrent in-process offloads run without shared global state. In the Listener, running REST, MCP `2026-07-28`, security, telemetry, caching, and durable workers directly on native `Vertebra` removes external message brokers and extra web-framework layers. Persisting queue state in the existing `GOE_REPO` Oracle schema preserves jobs across container restarts and multi-node deployments.

## Alternatives Considered

| Option | Summary | Why Rejected / Selected |
| :--- | :--- | :--- |
| **Selected: Staged `OffloadPipeline` + Native `Vertebra` + Oracle `GOE_QUEUE_*` Store + `AgentPlugin`** | Thread `ExecutionContext` through immutable `OffloadPlan` stages; serve REST and MCP `2026-07-28` on native `Vertebra` (`goe.listener.app:create_app`); persist jobs in `GOE_QUEUE_JOBS`, `GOE_QUEUE_LEASES`, and `GOE_QUEUE_UNIQUE_KEYS` with `FOR UPDATE SKIP LOCKED`; execute jobs via `QueueService` and `GOEWorkerRunner`; expose `@mcp_tool` controllers with `ConfirmationGate` and `TelemetryPlugin`. | **Selected**: Enables side-effect-free `OffloadPipeline.plan()` previews, thread-safe concurrent offloads, zero-extra-infra HA job persistence in `GOE_REPO`, native `TelemetryPlugin` HTTP tracing, and caller-bound MRTR/HMAC confirmation for mutating MCP tools. |
| **SQLite or In-Memory Queue Fallback** | Allow SQLite or in-memory queues when Oracle is unconfigured. | **Rejected**: GOE requires an Oracle repository (`GOE_REPO`) to operate; maintaining a second SQLite dialect duplicates SQL maintenance and cannot coordinate multi-worker leases or active table reservations across containers. |
| **Separate ASGI Web Framework and Telemetry Middleware** | Layer a separate ASGI framework, ASGI OpenTelemetry middleware, and standalone MCP wrapper in front of Vertebra. | **Rejected**: Duplicates routing, dependency injection, security, and HTTP span instrumentation when native `Vertebra` provides controllers, DI, `SecurityPlugin`, `AgentPlugin`, `QueuePlugin`, `ZPagesPlugin`, and `TelemetryPlugin` directly. |

## Consequences

- `OffloadPipeline.plan()` builds a complete immutable `OffloadPlan` without mutating backend tables, powering CLI `--dry-run`, REST `POST /api/orchestration/offload/preview/`, and the `preview_offload_plan` MCP tool.[^pipeline]
- `verify_listener_runtime()`, `build_server_launch_command()`, and `build_worker_launch_command()` (`src/goe/listener/runtime.py`) validate `vertebra-core>=0.9.0`, `vertebra._vertebra`, the `vertebra-server` / `vtb` executable, and `vertebra.supervisor` before spawning `vtb run goe.listener.app:create_app` server or `--worker-only` worker processes.[^listener-runtime]
- `GOEOracleQueueStore` and `GOEAsyncOracleQueueStore` enforce active table exclusivity with an atomic `MERGE` into `GOE_QUEUE_UNIQUE_KEYS`, claim ready jobs from `GOE_QUEUE_JOBS` via `SELECT ... FOR UPDATE SKIP LOCKED`, coordinate distributed leader leases in `GOE_QUEUE_LEASES`, and renew leases while checking `CANCEL_REQUESTED` in one `UPDATE ... RETURNING` round trip.[^job-store]
- `QueueService` and `GOEWorkerRunner` run `goe.execute_command` tasks with `LameDuckController` graceful drain release (`release_job`) and `_CooperativeCancelSink`, unwinding `orchestration_lock_for_table` cleanly on cancellation before clearing `GOE_QUEUE_UNIQUE_KEYS`.[^job-worker]
- `ListenerTelemetryPlugin` (`vertebra.telemetry.TelemetryPlugin`) bridges native Vertebra HTTP spans and `http.server.request.duration` metrics to `ObservabilityRuntime`, while `before_mcp_tool_call` and `after_mcp_tool_call` wrap MCP tool calls in `goe.mcp.tool.<tool_name>` spans.[^listener-tel]
- Mutating MCP tools (`execute_offload`, `present_table`, `apply_schema_sync`, `cancel_offload_job`) enforce handler-level `ConfirmationGate.require_mcp_confirmation` (`MCPInputRequired` MRTR elicitation or signed HMAC-SHA256 `confirmation_token`), while direct HTTP REST `POST` endpoints execute without an extra confirmation round trip.[^listener-mcp]

[^pipeline]: `src/goe/orchestration/pipeline.py::OffloadPipeline` — Staged offload discovery, boundary resolution, planning, and execution pipeline.
[^job-store]: `src/goe/listener/jobs/store.py::GOEOracleQueueStore` — Oracle-backed durable queue store across `GOE_QUEUE_JOBS`, `GOE_QUEUE_LEASES`, `GOE_QUEUE_UNIQUE_KEYS`, and `GOE_LISTENER_ENDPOINTS`.
[^job-worker]: `src/goe/listener/jobs/worker.py::GOEWorkerRunner` — Vertebra `QueueService` task runner, multi-lane `WorkerRunner`, `LameDuckController` drain release, and cooperative cancellation.
[^listener-runtime]: `src/goe/listener/runtime.py::verify_listener_runtime` — Vertebra runtime readiness verifier and `vtb run` command builders.
[^listener-mcp]: `src/goe/listener/mcp.py::build_agent_plugin` — Native Vertebra `AgentPlugin` MCP `2026-07-28` configuration, `CacheMCPTaskStore`, and `ConfirmationGate`.
[^listener-tel]: `src/goe/listener/telemetry.py::build_listener_otel_plugin` — Listener `TelemetryPlugin` HTTP instrumentation and MCP tool span hooks.
