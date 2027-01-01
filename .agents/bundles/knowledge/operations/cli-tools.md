---
type: concept
title: CLI Utilities Reference
description: Command-line reference for offload, connect, validate, sync,
  report, logmgr, and listener (Vertebra server, durable worker, and MCP
  stdio/bridge/inspect) tools.
status: stable
tags:
  - reference
  - operations
  - cli
  - mcp
  - tools
generated:
  by: flow/0.30.1
  at: "2026-12-02T22:25:00Z"
verified:
  - by: agent:bb-executor
    at: "2026-12-02T22:25:00Z"
    commit: 930a484
sources:
  - id: cli-main
    resource: repo:src/goe/cli/main.py::cli
    title: Root GOE Rich-Click Command Group
  - id: connect-runner
    resource: repo:src/goe/connect/runner.py::ConnectRunner
    title: Concurrent Pre-Flight Connectivity Runner
  - id: report-svc
    resource: repo:src/goe/report/service.py::StatusReportService
    title: DuckDB Rollup Offload Status Report Service
  - id: listener-cmd
    resource: repo:src/goe/cli/commands/listener.py::listener
    title: Listener CLI Command Group
---

# CLI Utilities Reference

<!-- truth: start -->
- The `goe` CLI (`src/goe/cli/main.py`) is the single unified entrypoint exposing `offload`, `connect`, `validate`, `sync`, `report`, `listener` (`start`, `worker`, `status`, `mcp {stdio,bridge,inspect}`), `logmgr`, and `version`.[^cli-main][^listener-cmd]
- `ConnectRunner` (`src/goe/connect/runner.py`) executes frontend, backend, storage, and transport connectivity checks concurrently via `run_bounded`.[^connect-runner]
- `StatusReportService` (`src/goe/report/service.py`) fetches Oracle catalog and repository state in two queries and aggregates multi-dimensional rollups via DuckDB `GROUP BY ROLLUP`.[^report-svc]
<!-- truth: end -->

The GOE framework provides a unified `rich-click` CLI registered as `goe` (`src/goe/cli/main.py`):

## 1. `goe offload`

Primary CLI for executing data offloading operations.

### Common Options

- `-t, --table <owner.table>`: Fully qualified table name to offload.
- `-x, --execute`: Executes the offload (dry-run without this flag).
- `--target <bigquery|snowflake|synapse|impala|hive>`: Target backend platform.
- `--older-than-days <days>`: Offload partitions older than N days.
- `--older-than-date <YYYY-MM-DD>`: Offload partitions older than a specific date.
- `--less-than-value <val>`: Offload range partitions below a specific integer boundary.
- `--partition-names <p1,p2>`: Explicit comma-separated partition list.
- `--offload-predicate <sql>`: DSL predicate parsed into `PredicateExpr` (`src/goe/offload/predicates/`) for predicate-based offload.
- `--reset-backend-table`: Drop and recreate target table and cached metadata.
- `--preserve-load-table`: Keep intermediate staging files and tables for inspection.
- `--no-ansi`: Disable terminal ANSI colors.

## 2. `goe connect`

Pre-flight environment and connectivity validation suite powered by `ConnectRunner` (`src/goe/connect/runner.py`) and `ConnectivityReport` (`src/goe/connect/models.py`).

### Modes & Flags

- `goe connect`: Runs concurrent pre-flight checks (`run_bounded`) across OS (`/etc/os-release` `PRETTY_NAME`), SSH transport hosts, frontend database, backend cloud platform, and Spark loopback networking.
- `goe connect --json`: Emits structured `ConnectivityReport` JSON via `goe.serializers`.
- Listener endpoint: `GET /api/system/connectivity/` (MCP tool `check_connectivity` and resource `goe://system/connectivity`) delegates to `ConnectRunner`.

### Exit Codes

- `0`: Success (all checks passed).
- `1`: Fatal error.
- `2`: Verification failure.
- `3`: Non-fatal warning.

## 3. `goe validate`

Cross-database data consistency and aggregation validator powered by `CrossDbValidationBuilder` and `CrossDbValidator` (`src/goe/offload/validation/`).

### Options

- `-d, --schema <owner>` / `-t, --table <table>`: Schema and table to validate.
- `-a, --agg-fns <csv>`: Comma-separated aggregate functions (`COUNT`, `MIN`, `MAX`, `SUM`, `AVG`, `STDDEV`), grouped up to 64 aggregates per query.
- `--scn <scn>`: Flashback SCN (`AS OF SCN :scn`) on Oracle source.
- `-f, --filters <where>`: Custom filter predicate validated via `CrossDbValidationBuilder.parse_filter_tuples` and `DialectSqlEngine.transpile_safe_filter`.
- `--diff`: Stream primary-key and column projections from source and target into an in-memory DuckDB 2.0 relation and run bidirectional `EXCEPT` to isolate row-level discrepancies (`CrossDbValidator.run_row_diff`).
- Listener endpoint: `POST /api/orchestration/validate/` (MCP tool `validate_table`).

## 4. `goe sync` & `goe report`

- `goe sync` (`src/goe/cli/commands/sync.py` -> `SchemaSyncService` in `src/goe/sync/differ.py`):
  - `--include <pattern>`: CSV list of schemas or `schema.table` patterns (default `*.*`).
  - `-x, --execute`: Apply generated `ALTER TABLE` evolution DDL to the target warehouse rather than previewing.
  - `--command-file <path>`: Write generated evolution DDL statements to a file.
  - Listener endpoints: `GET /api/system/schemas/{schema_name}/{table_name}/drift/` (MCP tool `preview_schema_drift` and resource `goe://schemas/{schema_name}/{table_name}/drift`) and `POST /api/orchestration/sync/` (MCP tool `apply_schema_sync`).
- `goe report` (`src/goe/cli/commands/report.py` -> `StatusReportService` in `src/goe/report/service.py`):
  - Collects source and target partition metrics concurrently (`run_bounded(max_workers=2)`), aggregates table and schema totals via DuckDB 2.0 `GROUP BY ROLLUP`, and renders `HTML`, `TEXT`, `JSON`, `RAW`, or `CSV` at `summary` or `detail` level.
  - `-d, --demo`: Loads the compressed `src/goe/report/fixtures/demo_report.json.gz` fixture into `StatusReportEnvelope` / `OffloadStatusReport`.
  - Listener endpoints: `GET /api/system/reports/status/` (MCP tool `generate_status_report` and resources `goe://reports/status`, `goe://reports/status/{schema_filter}`) and `GET /api/system/schemas/{schema_name}/{table_name}/status/` (MCP tool `get_table_offload_status` and resource `goe://schemas/{schema_name}/{table_name}/status`).

## 5. `goe logmgr`

Log rotation and retention utility designed for scheduled execution.

- Scans `$OFFLOAD_HOME/log` for log files older than `LOG_MV_MINS` (default 60m).
- Archives into `$OFFLOAD_HOME/log/archive/YYYY.MM.DD/`.

## 6. `goe listener`

Native Vertebra server, dedicated durable job worker, and Model Context Protocol (`2026-07-28`) CLI (`src/goe/cli/commands/listener.py`).[^listener-cmd]

### Server & Worker Subcommands

- `goe listener start`: Runs `verify_listener_runtime()` and starts the native Vertebra app via `vtb run goe.listener.app:create_app --host <host> --port <port> --workers <N> --threads <T> --topology <shm|embedded> --drain-timeout <S>` with `--with-workers` or `--no-workers`.
- `goe listener worker`: Runs `vtb run goe.listener.app:create_app --worker-only --queues <csv> --concurrency <N> --drain-timeout <S>` (with optional `--health-port`) to execute durable jobs from `GOE_QUEUE_JOBS` without binding HTTP API ingress.
- `goe listener status`: Probes `GET /api/system/status/` (and authenticated `GET /api/system/config/` when `OFFLOAD_LISTENER_SHARED_TOKEN` is set) via `vertebra.utils.http_client.SyncHttpClient`, exiting `0` when healthy or `1` when unreachable or unhealthy.

### MCP Subcommands (`goe listener mcp`)

- `goe listener mcp stdio`: Serves the GOE Listener MCP endpoint in-process over newline-delimited JSON-RPC `stdin`/`stdout` via `vertebra.agent.mcp.run_stdio_server`, redirecting root `stdout` log handlers to `sys.stderr` (`--client-id`, `--owner-id`, `--header`, `--bearer-env`, `--header-name`, `--token-prefix`, `--max-message-size`).
- `goe listener mcp bridge`: Bridges local `stdin`/`stdout` JSON-RPC to a remote Streamable HTTP `/mcp` endpoint via `vertebra.agent.mcp.run_stdio_http_bridge` with `StaticTokenSource` or Cloud Run / IAP `OidcTokenSource` (`--endpoint`, `--bearer-env`, `--oidc-audience`, `--timeout`, `--max-message-size`, `--reconnect-delay`).
- `goe listener mcp inspect`: Prints a JSON (`--json`) or Rich table summary of all registered MCP tools, static resources, RFC 6570 resource templates, prompts, and skills from `AgentPlugin.mcp_registry`.

[^cli-main]: `src/goe/cli/main.py::cli` — Root GOE Rich-Click Command Group.
[^connect-runner]: `src/goe/connect/runner.py::ConnectRunner` — Concurrent Pre-Flight Connectivity Runner.
[^report-svc]: `src/goe/report/service.py::StatusReportService` — DuckDB Rollup Offload Status Report Service.
[^listener-cmd]: `src/goe/cli/commands/listener.py::listener` — Listener CLI Command Group.
