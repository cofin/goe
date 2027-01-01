---
type: architecture
title: Orchestration Core Engine
description: Detailed design of OrchestrationRunner, ExecutionContext,
  ExecutionSink, staged OffloadPipeline, table concurrency locking, and step
  state machines.
status: stable
tags:
  - architecture
  - orchestration
  - runner
  - pipeline
  - locking
  - state-machine
  - opentelemetry
generated:
  by: flow/0.40.0
  at: "2026-12-31T21:00:00Z"
verified:
  - by: agent:flow-setup
    at: "2026-12-31T21:00:00Z"
    commit: f8cc78a
sources:
  - id: ctx
    resource: repo:src/goe/orchestration/context.py::ExecutionContext
    title: Per-Execution Context Object
  - id: sinks
    resource: repo:src/goe/orchestration/sinks.py::ExecutionSink
    title: Pluggable Execution Progress Sinks
  - id: runner
    resource: repo:src/goe/orchestration/orchestration_runner.py::OrchestrationRunner
    title: Orchestration Command Controller
---

# Orchestration Core Engine

<!-- truth: start -->
- `ExecutionContext` (`src/goe/orchestration/context.py`) carries immutable per-execution settings and `ExecutionSink` targets (`ConsoleSink`, `LogFileSink`, `TelemetrySink`, `RepositoryStepSink`) so concurrent offloads run safely in one process.[^ctx][^sinks]
- `OrchestrationRunner` (`src/goe/orchestration/orchestration_runner.py`) acquires the table-level `filelock` mutex (`orchestration_lock_for_table`) and delegates offload execution to `OffloadPipeline`.[^runner]
<!-- truth: end -->

The orchestration engine coordinates data offloading, schema synchronization, and validation workflows across frontend RDBMS and backend cloud platforms using an explicit per-execution context, pluggable telemetry sinks, and a stateless 4-stage pipeline.

## Core Components

### 1. `ExecutionContext` & Pluggable `ExecutionSink` (`src/goe/orchestration/context.py`, `src/goe/orchestration/sinks.py`)
- **`ExecutionContext(FrozenBaseStruct, frozen=True)` (`src/goe/orchestration/context.py`)**: Immutable per-execution context carrying `detail`, `ansi`, `execution_id`, `command_type`, `log_dir`, `sinks`, `operation_name`, `config`, `log_path`, `dry_run`, `trace_id`, and `span_id`, scoped through `execution_context_scope` and `bind_execution_context`.
- **`ExecutionSink` Protocol & Implementations (`src/goe/orchestration/sinks.py`)**:
  - Event structs (`FrozenBaseStruct, frozen=True`): `LogEvent`, `WarningEvent`, `StepStartedEvent`, `StepFinishedEvent`, and `StepSkippedEvent` (`ExecutionEvent` union).
  - `ConsoleSink`: Thread-safe stream writer honoring verbosity (`QUIET`..`VVERBOSE`) and ANSI wrapping (`ansi_wrap`).
  - `LogFileSink`: Writes formatted execution logs through `GOELogFileHandle`.
  - `TelemetrySink`: Records OpenTelemetry span events and skipped steps.
  - `RepositoryStepSink`: Persists step start/completion rows to `GOE_REPO.COMMAND_EXECUTION_STEP` via `OrchestrationRepoClient`.

### 2. `OrchestrationRunner` (`src/goe/orchestration/orchestration_runner.py`)
`OrchestrationRunner` is the primary controller for all GOE commands:
- **Initialization**: Configures operational context (`ExecutionContext`), loads `OrchestrationConfig`, resolves execution options, and establishes the repository connection via `OrchestrationRepoClient`.
- **Command Registration & Trace Context**: Assigns a unique `ExecutionId` (UUID4), binds `ExecutionId` to OpenTelemetry W3C baggage (`goe.execution.id`) and SQLSpec `CorrelationContext` via `traced_command()` (`goe.command.offload`), and records `COMMAND_OFFLOAD` in `GOE_REPO.COMMAND_EXECUTION` with status `EXECUTING` (including `_trace_id` and `_span_id` inside `COMMAND_PARAMETERS` when OpenTelemetry is enabled).
- **Concurrency Protection**: Obtains an exclusive table lock via `orchestration_lock_for_table()`.
- **Pipeline Execution**: Instantiates `OffloadPipeline` (`src/goe/orchestration/pipeline.py`) to run the 4 stateless stages (`DiscoveryStage`, `BoundaryResolutionStage`, `PlanResolutionStage`, `OffloadPlanExecutor`).
- **Finalization & Error Handling**: Records final status (`COMMAND_SUCCESS` or `COMMAND_ERROR`), records `goe.commands.total` and `goe.commands.duration` metrics, emits step summary timings, and releases locks and connections.

### 3. Stateless 4-Stage `OffloadPipeline` (`src/goe/orchestration/models.py`, `src/goe/orchestration/stages/`, `src/goe/orchestration/pipeline.py`)
The legacy monolithic `OffloadOperation`, `execution.py`, and `OffloadSourceData*` hierarchy were replaced by immutable `FrozenBaseStruct` stage artifacts and 4 stateless stages:
- **`DiscoveryStage` (`src/goe/orchestration/stages/discovery.py`)**: Inspects source RDBMS metadata, partition dictionaries, existing backend table state, and stored repository `OffloadMetadata` to produce an immutable `DiscoveryResult(FrozenBaseStruct)`.
- **`BoundaryResolutionStage` (`src/goe/orchestration/stages/boundary.py`)**: Computes partition high-water marks (IPA `RANGE` and `LIST`), predicate-based offload (`PBO`) filters, full-table (`RBO` `100:0` / `90:10`) rules, and partition chunks without mutating table objects, producing an immutable `BoundaryResult(FrozenBaseStruct)`.
- **`PlanResolutionStage` (`src/goe/orchestration/stages/plan_resolution.py`)**: Resolves canonical column mappings, RDBMS precision/scale sampling (`sample_rdbms_data_types`), transport method selection, staging format, and verification strategy into an immutable, serializable `OffloadPlan(FrozenBaseStruct)`.
- **`OffloadPlanExecutor` (`src/goe/orchestration/stages/executor.py`)**: Executes target DDL creation, snapshot SCN capture, staging transport (`Spark`, `Dataproc`, `QueryImport`, `DuckDB`), staging validation, cast verification, final load, staging cleanup, metadata persistence, and cross-database row/aggregate verification from the resolved `OffloadPlan`, returning `OffloadExecutionResult(FrozenBaseStruct)`.

### 4. Execution Locking & Process Worker Primitives (`src/goe/platform/locking.py`, `src/goe/platform/worker.py`)
- **`FileOrchestrationLock` (`src/goe/platform/locking.py`)**: Uses `filelock.FileLock` to acquire `$OFFLOAD_HOME/run/orchestration_<owner>_<table_name>.lock` via `orchestration_lock_for_table()` and `orchestration_lock_from_hybrid_metadata()`.
- **Fail-Fast Semantics**: Zero-second timeout ensures that if another process is operating on the same table, `OrchestrationLockTimeout` is thrown immediately to prevent concurrent metadata corruption or conflicting data staging.
- **`LocalProcessWorker`, `LameDuckController`, and `CgroupQuota` (`src/goe/platform/worker.py`)**: Provide cgroup v2 CPU/memory quota reading (`cpu.max`, `memory.max`), graceful lame-duck drain signaling (`SIGTERM` / `SIGINT` with in-flight task tracking), and subprocess execution management.

### 5. Declarative Adapter Registry (`src/goe/offload/registry.py`)
- **`AdapterRegistry` & `ADAPTER_REGISTRY`**: Consolidates all 9 adapter domains (`FRONTEND_API`, `BACKEND_API`, `BACKEND_TABLE`, `SOURCE_TABLE`, `REPOSITORY_CLIENT`, `TRANSPORT`, `TRANSPORT_RDBMS_API`, `STAGING_FILE`, `QUERY_IMPORT_ENCODER`) into a single declarative registry of `AdapterEntry(kind, key, LazyTarget(module, attribute, extra))` structs.
- **Lazy Resolution**: `ADAPTER_REGISTRY.resolve(kind, key)` imports target modules on demand via `ensure_module(target.module, extra=target.extra)` (`src/goe/util/module_loader.py`), while `resolve_dry_run(kind, key)` inspects registered targets without importing third-party driver packages.

### 6. Execution Identity & OpenTelemetry Context Bridge (`src/goe/orchestration/execution_id.py`, `src/goe/observability/context.py`)
- **`ExecutionId`**: `FrozenBaseStruct` wrapping Python `uuid.UUID` with 36-char string and 16-byte `RAW(16)` binary conversions.
- **`bind_execution_context`**: Propagates `ExecutionId` simultaneously into `ContextVar`s, W3C `baggage` (`goe.execution.id`), and SQLSpec `CorrelationContext`, allowing `ExecutionContextSpanProcessor` to stamp `goe.execution.id`, `goe.command.type`, and `goe.step.id` onto all spans.

### 7. Command Step State Machine (`src/goe/orchestration/command_steps.py`, `src/goe/offload/offload_messages.py`)
Discrete transactional steps executed via `OffloadMessages.offload_step()`, wrapped in `traced_step()` (`goe.step.<step_id>`), emitted to `ExecutionContext.sink`, and tracked in `GOE_REPO.COMMAND_EXECUTION_STEP`:
- `STEP_MESSAGES`, `STEP_ANALYZE_DATA_TYPES`, `STEP_FIND_OFFLOAD_DATA`, `STEP_CREATE_TABLE`, `STEP_STAGING_SETUP`, `STEP_STAGING_TRANSPORT`, `STEP_VALIDATE_DATA`, `STEP_VALIDATE_CASTS`, `STEP_FINAL_LOAD`, `STEP_STAGING_CLEANUP`, `STEP_SAVE_METADATA`, `STEP_VERIFY_EXPORTED_DATA`.

[^ctx]: `src/goe/orchestration/context.py::ExecutionContext` — Per-Execution Context Object.
[^sinks]: `src/goe/orchestration/sinks.py::ExecutionSink` — Pluggable execution event sink protocol and implementations.
[^runner]: `src/goe/orchestration/orchestration_runner.py::OrchestrationRunner` — Orchestration Command Controller.
