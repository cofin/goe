---
type: concept
title: OpenTelemetry Observability, Step Spans, Metrics & Log Correlation
description: Zero-cost-by-default OpenTelemetry architecture,
  ObservabilitySettings, ExecutionId-to-W3C context bridge, OTLP/GCP Telemetry
  API exporters, native Vertebra TelemetryPlugin, and structured log
  correlation.
status: stable
tags:
  - reference
  - operations
  - observability
  - opentelemetry
  - tracing
  - metrics
  - vertebra
generated:
  by: flow/0.26.0
  at: "2026-11-01T15:25:00Z"
verified:
  - by: agent:bb-executor
    at: "2026-12-02T22:25:00Z"
    commit: 930a484
sources:
  - id: otel-runtime
    resource: repo:src/goe/observability/runtime.py::ObservabilityRuntime
    title: Zero-Overhead Default OpenTelemetry Runtime
  - id: otel-ctx
    resource: repo:src/goe/observability/context.py::bind_execution_context
    title: ExecutionId to W3C Traceparent and Baggage Bridge
  - id: otel-spans
    resource: repo:src/goe/observability/spans.py::traced_step
    title: Orchestration Command and Step Span Decorators
  - id: listener-tel
    resource: repo:src/goe/listener/telemetry.py::build_listener_otel_plugin
    title: Listener TelemetryPlugin and MCP Span Hooks
---

# OpenTelemetry Observability, Step Spans, Metrics & Log Correlation

<!-- truth: start -->
- `ObservabilityRuntime` (`src/goe/observability/runtime.py`) defaults to a zero-SDK-import no-op when `GOE_OTEL_ENABLED=false` and lazily loads `opentelemetry-sdk` exporters (`otlp`, `gcp`, `jsonl`, `console`, `memory`) when enabled.[^otel-runtime]
- `bind_execution_context` (`src/goe/observability/context.py`) bridges `ExecutionId` into W3C `baggage` (`goe.execution.id`, `goe.command.type`) and SQLSpec `CorrelationContext`.[^otel-ctx]
- `traced_command` and `traced_step` (`src/goe/observability/spans.py`) record `_trace_id` and `_span_id` into `GOE_REPO` JSON metadata and JSONL log sidecars.[^otel-spans]
- `build_listener_otel_plugin` (`src/goe/listener/telemetry.py`) attaches `ListenerTelemetryPlugin` (`vertebra.telemetry.TelemetryPlugin`) to native `Vertebra` HTTP handling and wraps MCP tool calls in `goe.mcp.tool.<tool_name>` spans.[^listener-tel]
<!-- truth: end -->

GOE provides an opt-in, zero-cost-by-default OpenTelemetry observability layer (`src/goe/observability/` and `src/goe/listener/telemetry.py`). It instruments CLI commands, orchestration steps, native `Vertebra` Listener HTTP/MCP/queue workers, SQLSpec database pools, offload transports (Spark, Dataproc, Query Import, DuckDB), cloud staging storage (`GOEGcs`), and Google BigQuery.

## Zero-Cost-By-Default Architecture

- **Dependency Split (`pyproject.toml`)**:
  - `opentelemetry-api>=1.40.0` is a lightweight core dependency.
  - `vertebra-core[opentelemetry]>=0.9.0`, `opentelemetry-sdk>=1.40.0`, `opentelemetry-exporter-otlp-proto-grpc>=1.40.0`, and `opentelemetry-exporter-otlp-proto-http>=1.40.0` reside in the optional `otel` extra (`uv sync --extra otel`).
- **Disabled Path (`GOE_OTEL_ENABLED=false`, Default)**:
  - `ObservabilityRuntime` (`src/goe/observability/runtime.py`) returns `NoOpTracerProvider` and `NoOpMeterProvider` without importing `opentelemetry.sdk`.
  - No background threads start, no network sockets open, and Oracle session attributes (`V$SESSION.CLIENT_INFO`), SQL text, subprocess environments, Spark properties, BigQuery labels, and `.log` text output remain unchanged.
- **Fail-Safe Exporter Initialization**:
  - If `GOE_OTEL_ENABLED=true` is set without the `otel` extra installed or an exporter constructor raises an exception, `ObservabilityRuntime` logs a single warning and degrades to a no-op runtime without aborting the offload.

## Configuration (`ObservabilitySettings` in `src/goe/observability/config.py`)

`ObservabilitySettings.from_env_and_config(config)` resolves settings with precedence `config attribute (CLI flag / CommonOptions) > GOE_OTEL_* / GOE_LOG_* > default`:

| Setting / CLI Flag | Environment Variable | Default | Description |
| :--- | :--- | :--- | :--- |
| `--otel-enabled` | `GOE_OTEL_ENABLED` | `False` | Master opt-in switch for OpenTelemetry tracing, metrics, and log correlation. |
| `--otel-exporter` | `GOE_OTEL_EXPORTER` | `"none"` | Exporter backend: `none`, `console`, `jsonl`, `otlp`, `gcp`, `memory`. |
| `--otel-endpoint` | `GOE_OTEL_ENDPOINT` | `None` | OTLP collector endpoint URL (defaults to `https://telemetry.googleapis.com` for `gcp`). |
| `--otel-protocol` | `GOE_OTEL_PROTOCOL` | `"grpc"` | OTLP wire protocol (`grpc` or `http/protobuf`). |
| `--otel-service-name` | `GOE_OTEL_SERVICE_NAME` | `"goe"` | OpenTelemetry `service.name` resource attribute. |
| `--otel-sample-rate` | `GOE_OTEL_SAMPLE_RATE` | `1.0` | Head-sampling ratio passed to `ParentBasedTraceIdRatio`. |
| `--otel-sqlcommenter` | `GOE_OTEL_SQLCOMMENTER` | `False` | Append W3C SQLCommenter metadata to transport SQL comments. |
| `--log-format` | `GOE_LOG_FORMAT` | `"text"` | Primary log file format (`text` or `json`). |
| `--log-json-sidecar` | `GOE_LOG_JSON_SIDECAR` | `False` | Write a structured `<log_path>.jsonl` sidecar alongside a human-readable `.log` file. |

### Google Cloud Telemetry (OTLP) API Exporter (`exporter="gcp"`)
When `exporter="gcp"`, `src/goe/observability/_sdk.py` targets Google Cloud's OTLP endpoint (`https://telemetry.googleapis.com/v1/traces` and `/v1/metrics`) over `OTLPSpanExporter` / `OTLPMetricExporter` (`http/protobuf`), attaching a `google.auth.transport.requests.AuthorizedSession` authenticated via `resolve_gcp_credentials(config, scopes=DEFAULT_GCP_SCOPES)` and setting `gcp.project_id` on the OpenTelemetry `Resource`.

## `ExecutionId` <-> W3C Trace Context Bridge (`src/goe/observability/context.py`)

- `bind_execution_context(execution_id, command_type=..., source_owner=..., source_table=...)` binds `ExecutionId` (`str(execution_id)`) into:
  1. Process-local `ContextVar`s exposed via `get_current_trace_context()` and `current_execution_attributes()`.
  2. W3C `baggage` (`goe.execution.id`, `goe.command.type`, and `goe.step.id` inside `bind_step_context`).
  3. SQLSpec `CorrelationContext` (`CorrelationContext.context(str(execution_id))`).
- **`ExecutionContextSpanProcessor` (`src/goe/observability/_sdk.py`)**: Stamps `goe.execution.id`, `goe.command.type`, `goe.step.id`, `goe.source.owner`, and `goe.source.table` onto every recording span started while context is bound, including child database spans (`sqlspec.query`) and native `Vertebra` HTTP spans.
- **Cross-Boundary Helpers**:
  - `inject_carrier(carrier)` / `extract_carrier(carrier)`: W3C `traceparent`, `tracestate`, and `baggage` propagation across HTTP headers and queue metadata.
  - `build_subprocess_trace_env(base_env)` / `extract_env_context(env)`: Injects and restores `TRACEPARENT`, `TRACESTATE`, `BAGGAGE`, and `GOE_EXECUTION_ID` across child subprocess environments when telemetry is active.
  - `submit_with_context(executor, fn, *args, **kwargs)` (`src/goe/observability/transport.py`): Copies `contextvars.copy_context()` and active OpenTelemetry context into `ThreadPoolExecutor` worker threads (used by `OffloadTransportDuckDB`).

## Span Hierarchy & Metric Catalog

### Span Hierarchy
```text
<METHOD> <PATH> (SERVER, ListenerTelemetryPlugin)
└── goe.mcp.tool.<tool_name> (INTERNAL, before_mcp_tool_call / after_mcp_tool_call)
    └── goe.command.offload (INTERNAL, OrchestrationRunner.offload)
        └── goe.step.<step_id> (INTERNAL, OffloadMessages.offload_step)
            ├── sqlspec.query (CLIENT, Oracle/MSSQL SQLSpec pools + SQLCommenter)
            ├── goe.chunk (INTERNAL, traced_offload_chunk)
            │   └── goe.transport.<method> (CLIENT, traced_transport)
            │       ├── goe.os_cmd.<exe> (CLIENT, traced_os_cmd with TRACEPARENT)
            │       └── goe.transport.duckdb.batch (CLIENT, OffloadTransportDuckDB)
            ├── goe.storage.gs.<op> (CLIENT, @traced_storage_call)
            └── goe.backend.bigquery.<op> (CLIENT, traced_bigquery_job)
```

### Metric Instruments (`GOEMetrics` in `src/goe/observability/metrics.py` & `ListenerTelemetryPlugin`)
1. `goe.commands.total` (Counter, `1`): Total GOE orchestration commands executed.
2. `goe.command.duration` (Histogram, `s`): End-to-end GOE command duration.
3. `goe.steps.duration` (Histogram, `s`): Individual `offload_step` execution duration.
4. `goe.offload.rows_transported` (Counter, `1`): Rows extracted and staged from the source RDBMS.
5. `goe.offload.bytes_staged` (Counter, `By`): Bytes written to staging storage by transport.
6. `goe.offload.bytes_loaded` (Counter, `By`): Bytes added to backend target tables.
7. `goe.bigquery.bytes_billed` (Counter, `By`): Bytes billed by BigQuery jobs.
8. `goe.bigquery.slot_ms` (Counter, `ms`): Compute milliseconds consumed by BigQuery jobs.
9. `http.server.request.duration` (Histogram, `s`): Inbound GOE Listener HTTP request duration recorded by `ListenerTelemetryPlugin`.

## Repository, Log & Listener Correlation

- **`OFFLOAD_REPO` Persistence**: `OrchestrationRunner` and `OffloadMessages` attach `current_trace_ids()` (`_trace_id` and `_span_id`) to `OracleRepositoryService.start_command()` (`COMMAND_PARAMETERS` JSON) and `end_command_step()` (`STEP_DETAILS` JSON) when a recording span exists.
- **Structured Log Correlation (`src/goe/observability/log_correlation.py`, `src/goe/util/goe_log_fh.py`)**:
  - `GOELogFileHandle` (backed by `vertebra.storage.SyncObjectStore` for remote object stores) keeps stdout human-readable (`text`), formats the `.log` file as JSON lines when `GOE_LOG_FORMAT=json`, or writes a parallel `<log_path>.jsonl` sidecar when `GOE_LOG_JSON_SIDECAR=true` (`StructuredLogEntry`: `timestamp`, `level`, `message`, `execution_id`, `command_type`, `step_id`, `trace_id`, `span_id`).
  - `install_log_record_correlation()` wraps `logging.setLogRecordFactory` to attach `trace_id`, `span_id`, `execution_id`, `step_id`, and `command_type` onto Python `LogRecord` instances.
- **Native Vertebra Listener, Queue & MCP Telemetry (`src/goe/listener/telemetry.py`, `src/goe/listener/mcp.py`, `src/goe/listener/jobs/`)**:
  - `build_listener_otel_plugin(active)` returns `ListenerTelemetryPlugin` (subclassing `vertebra.telemetry.TelemetryPlugin`) when `active.enabled` is true, or `None` when disabled.[^listener-tel]
  - `ListenerTelemetryPlugin` extracts incoming W3C `traceparent` headers, opens aligned native Vertebra `TraceContext` and OpenTelemetry `SERVER` spans (excluding `LISTENER_EXCLUDED_PATHS`: `/api/system/status` and `/api/system/status/`), injects `traceparent` onto outgoing responses, records unhandled exceptions, and emits `http.server.request.duration`.
  - `GOEAgentPlugin` (`src/goe/listener/mcp.py`) attaches `AgentTelemetryRecorder` bridged to `ObservabilityRuntime` providers and runs `before_mcp_tool_call` / `after_mcp_tool_call` hooks to record `goe.mcp.tool.<tool_name>` spans with `goe.mcp.tool_name` and `goe.mcp.duration_s` attributes.
  - Durable background jobs stored in `GOE_QUEUE_JOBS`, `GOE_QUEUE_LEASES`, and `GOE_QUEUE_UNIQUE_KEYS` and executed by `QueueService` and `GOEWorkerRunner` carry `execution_id`, `table_key`, and W3C `traceparent` metadata in `GOE_QUEUE_JOBS.HEADERS`, while `ZPagesPlugin` and `HealthProbeServer` expose `/healthz`, `/readyz`, `/statusz`, and `/varz` diagnostics.

[^otel-runtime]: `src/goe/observability/runtime.py::ObservabilityRuntime` — Zero-Overhead Default OpenTelemetry Runtime.
[^otel-ctx]: `src/goe/observability/context.py::bind_execution_context` — ExecutionId to W3C Traceparent and Baggage Bridge.
[^otel-spans]: `src/goe/observability/spans.py::traced_step` — Orchestration Command and Step Span Decorators.
[^listener-tel]: `src/goe/listener/telemetry.py::build_listener_otel_plugin` — Listener `TelemetryPlugin` HTTP instrumentation and MCP tool span hooks.
