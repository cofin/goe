---
type: Spec
flow_id: vertebra-platform-cutover
title: "Vertebra Platform Cutover and Standalone Packaging"
description: "Replace the Litestar listener stack, cloud storage SDKs, C++/ODBC
  database bindings, and PyApp bundler with vertebra-core>=0.8.0 companion
  wheels and scie-jump v1.13.0 standalone executables."
status: stable
state: completed
has_chapters: false
chapters: []
current_chapter: null
current_task: null
planning_quality: standard
planning_degraded_reason: null
research: []
plan_revision: 1
plan_commit: "930a484"
state_revision: 1
last_verified_checkpoint: null
last_reviewed_chapter: null
last_reviewed_commit: f7726ae
created_at: "2026-12-02T18:25:00Z"
updated_at: "2026-12-02T18:25:00Z"
tags:
  - listener
  - dataplane
  - storage
  - packaging
  - vertebra
sources:
  - id: pyproject
    resource: "repo:pyproject.toml::project"
    title: "GOE Build System and Dependency Manifest"
  - id: arch-check
    resource: "repo:tools/verify_architecture.py::scan_paths"
    title: "AST and Token Architecture Boundary Verifier"
  - id: storage-service
    resource: "repo:src/goe/filesystem/storage_service.py::StagingStorageService"
    title: "Multicloud Staging Storage Service"
  - id: oracle-registry
    resource: "repo:src/goe/persistence/registry.py::OracleDatabaseRegistry"
    title: "Pooled SQLSpec Oracle Database Registry"
  - id: oracle-repo
    resource: "repo:src/goe/persistence/oracle/oracle_repository.py::OracleReposito\
      ryService"
    title: "Oracle OFFLOAD_REPO Persistence Service"
  - id: duckdb-engine
    resource: "repo:src/goe/offload/transport/duckdb/engine.py::DuckDBEngine"
    title: "DuckDB 2.0 Session and Secret Engine"
  - id: bq-ingest
    resource: "repo:src/goe/offload/bigquery/ingest_strategy.py::StorageWriteStream\
      Strategy"
    title: "BigQuery Data Ingestion Strategies"
  - id: listener-app
    resource: "repo:src/goe/listener/app.py::create_app"
    title: "GOE Listener Application Factory"
  - id: listener-store
    resource: "repo:src/goe/listener/jobs/store.py::create_job_store"
    title: "Oracle Durable Job Queue Store"
  - id: listener-mcp
    resource: "repo:src/goe/listener/mcp.py::ConfirmationGate"
    title: "Listener MCP Configuration and Confirmation Gate"
  - id: listener-cli
    resource: "repo:src/goe/cli/commands/listener.py::listener"
    title: "Listener CLI Command Group"
  - id: legacy-bundler
    resource: "tools/bundle_python.py::DEFAULT_PYTHON_VERSION"
    title: "Legacy Standalone Python Distribution Bundler"
---

# Vertebra Platform Cutover and Standalone Packaging

<!-- truth: start -->
- Build backend uses `uv_build>=0.13.0,<0.14.0` with `vertebra-core[oracle,bigquery,duckdb,storage,uvloop]>=0.8.0`, `sqlspec[performance,oracledb]>=0.74.2`, and `certifi>=2024.8.30`; `litestar*`, `httpx2`, `httptools`, `boto3`, `azure-storage-blob`, `google-cloud-storage`, `mssql-python`, `pyodbc`, and PyPI `duckdb` are removed.[^pyproject][^arch-check]
- `StagingStorageService` and `GOELogFileHandle` route `gs://`, `s3://`, `s3a://`, `az://`, `abfs://`, `abfss://`, `wasb://`, `wasbs://`, `oci://`, `r2://`, and `file://` I/O through `vertebra.storage.SyncObjectStore` and `SyncGcpTokenCache`.[^storage-service]
- `OracleDatabaseRegistry` defaults to `vertebra.extensions.sqlspec.adapters.oracle` pure-Rust TTC pools (with `oracledb` fallback for `thick_mode=True` and `[proxy_schema]` sessions), while `OracleRepositoryService` builds `OFFLOAD_METADATA_OT` and `OFFLOAD_PARTITION_NTT` inside server-side PL/SQL blocks.[^oracle-registry][^oracle-repo]
- `MSSQLFrontendApi` and `BackendSynapseApi` use `vertebra.extensions.sqlspec.adapters.mssql.MSSQLSyncConfig` (pure-Rust TDS 7.4 + Entra `FEDAUTH`), DuckDB callers use `vertebra._duckdb.SyncDuckDBClient`, and BigQuery Arrow ingest/reads use `vertebra._bigquery.SyncBigQueryClient`.[^duckdb-engine][^bq-ingest]
- `create_app` builds a native `vertebra.Vertebra` server with `SecurityPlugin`, `OpenAPIConfig`, `AutowirePlugin`, `ProblemDetailsPlugin`, `TelemetryPlugin`, `ZPagesPlugin`, `QueuePlugin`, and `AgentPlugin` (`MCP 2026-07-28` + `CacheMCPTaskStore` on `shm://goe-mcp-tasks`) without spawning background workers inside HTTP worker startup.[^listener-app][^listener-mcp]
- Durable jobs use `&REPO_USER..GOE_QUEUE_JOBS`, `&REPO_USER..GOE_QUEUE_LEASES`, and `&REPO_USER..GOE_QUEUE_UNIQUE_KEYS` (`consumer_group="goe-workers"`, `stream_prefix="goe:queue"`, zero `vertebra_` prefixes) with `ListenerCache` backed by `AsyncCacheStore` (`shm://goe-listener-cache`).[^listener-store]
- Standalone executables are assembled by `tools/build_scie.py` on `a-scie/jump` (`v1.13.0`) and `python-build-standalone` (`3.13`, `install_only_stripped`) with `lift.json` boot commands for `goe`, `listener`, and `worker`.[^listener-cli][^legacy-bundler]
<!-- truth: end -->

## 1. Specification, Context & Provenance

### 1.1 Problem Statement and Objectives

Operators deploying GOE across Linux, macOS, and Cloud Run currently pull a fragmented runtime stack. The Listener layers Litestar, `litestar-security`, `litestar-autowire`, `litestar-mcp`, and `httpx2` over an ASGI bridge, while background workers use process-local `OrderedDict` caches that cannot share invalidations across processes. Storage and data-plane adapters pull separate `google-cloud-storage`, `boto3`, `azure-storage-blob`, `mssql-python`, `pyodbc`, `google-cloud-bigquery-storage`, and PyPI `duckdb` distributions, and standalone releases require Rust, Zig, `cargo-zigbuild`, and source-patching `ofek/pyapp`.

This specification cuts GOE over to `vertebra-core>=0.8.0` companion wheels and `a-scie/jump` (`v1.13.0`) standalone executables in one coordinated platform upgrade:

1. Switch packaging to `uv_build` and enforce `retired-sdk-boundary` in `tools/verify_architecture.py` so retired web, HTTP, storage, ODBC, and standalone DuckDB packages cannot re-enter `src/goe/` or `tests/unit/`.
2. Unify multicloud staging storage and remote log streaming onto `vertebra.storage.SyncObjectStore`, `SyncGcpTokenCache`, and `SyncGcsBearerSecretProvider`.
3. Migrate Oracle default pooling, repository PL/SQL UDT writes, `VTBARROW` extraction, SQL Server and Synapse TDS pooling, DuckDB 2.0 `SyncDuckDBClient` sessions, and BigQuery `SyncBigQueryClient` Arrow ingest and validation reads onto Vertebra companion extensions.
4. Rebuild the GOE Listener natively on `vertebra.Vertebra`, `AsyncCacheStore` (`shm://`), `GOE_QUEUE_*` Oracle queue tables with `QueueService` and `WorkerRunner`, `AgentPlugin` MCP `2026-07-28`, and `vtb` CLI process supervision.
5. Replace `tools/bundle_python.py` and PyApp cross-compilation with `tools/build_scie.py` producing SHA-256-verified `scie-jump` single-file executables with multi-command `lift.json` boot entrypoints.

### 1.2 Upstream Execution Baseline

- Base commit: `930a484` on branch `integrate_vertebra_replacement`.
- Verification commands: `GOOGLE_API_USE_CLIENT_CERTIFICATE=false uv run pytest tests/unit -q --tb=short`, `uv run ruff check .`, `uv run mypy src/goe`, and `uv run python tools/verify_architecture.py`.

### 1.3 Code Analysis and Seam Summary

| Area | Files Examined | Public Interface and Dependency Role |
| --- | --- | --- |
| Build and Architecture Checks | `pyproject.toml::project`, `tools/verify_architecture.py::scan_paths` | Package metadata, extras, `mypy` overrides, and AST import boundary rules |
| Multicloud Storage and Logs | `src/goe/config/gcp_credentials.py::resolve_gcp_credentials`, `src/goe/filesystem/storage_service.py::StagingStorageService`, `src/goe/util/goe_log_fh.py::GOELogFileHandle` | Google Cloud token caching, object store CRUD, and buffered remote log streaming |
| RDBMS, DuckDB 2.0, and BigQuery | `src/goe/persistence/registry.py::OracleDatabaseRegistry`, `src/goe/persistence/oracle/oracle_repository.py::OracleRepositoryService`, `src/goe/offload/transport/duckdb/engine.py::DuckDBEngine`, `src/goe/offload/bigquery/ingest_strategy.py::StorageWriteStreamStrategy` | Pure-Rust TTC and TDS pools, PL/SQL UDT blocks, `SyncDuckDBClient`, and `VTBARROW` streams |
| Native Listener, Queue, and MCP | `src/goe/listener/app.py::create_app`, `src/goe/listener/jobs/store.py::create_job_store`, `src/goe/listener/cache.py::ListenerCache`, `src/goe/listener/mcp.py::ConfirmationGate`, `src/goe/cli/commands/listener.py::listener` | Native `Vertebra` server, `GOE_QUEUE_*` stores, `shm://` caches, `AgentPlugin` MCP, and `vtb` CLI |
| Standalone Packaging and CI | `tools/bundle_python.py::DEFAULT_PYTHON_VERSION`, `Makefile::lint` | `scie-jump` `v1.13.0` standalone builder, GitHub Actions release matrix, and Cloud Run image |

### 1.4 Relevant OKF Knowledge Chapters & Skills

- [Technology Stack](../../product/tech-stack.md)
- [Listener REST API & MCP Architecture](../../knowledge/listener/rest-api.md)
- [Listener Durable Job Queue & Bounded Caching](../../knowledge/listener/worker-and-redis.md)
- [Google Cloud Storage & StagingStorageService](../../knowledge/storage/gcs.md)
- [Oracle Frontend Adapter](../../knowledge/frontends/oracle.md)
- [SQL Server Frontend Adapter](../../knowledge/frontends/sqlserver.md)
- [Google BigQuery Backend Adapter](../../knowledge/backends/bigquery.md)
- [DuckDB 2.0 & duckdb-oracle Transport](../../knowledge/transport/duckdb.md)
- [ADR-003: Staged OffloadPipeline, Vertebra Listener & Oracle Durable Queue](../../knowledge/decisions/adr-003-staged-offload-pipeline-and-oracle-durable-listener.md)
- [Listener and Observability Skill](../../../skills/listener-and-observability/SKILL.md)
- [Offload Backends and Dataplane Skill](../../../skills/offload-backends-and-dataplane/SKILL.md)
- [SQLSpec and SQL AST Skill](../../../skills/sqlspec-and-sql-ast/SKILL.md)

## 2. Requirements, Concrete Contracts & Architecture

```mermaid
flowchart TD
    CLI["GOE CLI and scie-jump Binary (goe, listener, worker)"]
    SRV["Native Vertebra Server (SecurityPlugin, OpenAPIConfig, AgentPlugin)"]
    SHM["Shared Memory and Queue Plane (AsyncCacheStore shm://, WorkerRunner)"]
    DPL["Rust Data and Storage Plane (SyncObjectStore, MSSQL, DuckDB 2.0, BigQuery, Oracle TTC)"]
    DB[("Oracle, SQL Server, BigQuery, Snowflake, Synapse, and Object Stores")]

    CLI --> SRV
    CLI --> DPL
    SRV --> SHM
    SHM --> DPL
    DPL --> DB
```

### 2.1 Functional Requirements

- **R1 (Build Backend and Dependencies)**: `pyproject.toml` switches `[build-system]` to `uv_build>=0.13.0,<0.14.0` with `[tool.uv.build-backend] module-name = "goe"`. Runtime dependencies add `vertebra-core[oracle,bigquery,duckdb,storage,uvloop]>=0.8.0`, `certifi>=2024.8.30`, and `sqlspec[performance,oracledb]>=0.74.2`. Optional `sql_server`, `mssql`, and `synapse` extras point to `vertebra-core[mssql]>=0.8.0`, and `otel` points to `vertebra-core[opentelemetry]>=0.8.0` plus OTLP exporters. Retired Litestar, HTTP, cloud storage, ODBC, and PyPI `duckdb` packages are removed.
- **R2 (Architecture Boundary and Strict Mypy)**: `tools/verify_architecture.py` adds `retired-sdk-boundary` rejecting direct and dynamic imports of retired SDKs across `src/goe/` and `tests/unit/`. It also updates `oracledb-boundary` to cover `oracledb` and `vertebra._oracle`, including `src/goe/offload/transport/arrow_extractor.py`, while `pyproject.toml` adds `goe.listener.*` to strict `[[tool.mypy.overrides]]`.
- **R3 (Google Cloud Auth and Multicloud Storage)**: `src/goe/config/gcp_credentials.py` provides `build_gcp_auth_options` and `build_gcp_token_cache` returning `SyncGcpTokenCache`. `StagingStorageService` routes `gs://`, `s3://`, `s3a://`, `az://`, `abfs://`, `abfss://`, `wasb://`, `wasbs://`, `oci://`, `r2://`, and `file://` operations through `vertebra.storage.SyncObjectStore` and `ObjectStoreBackend`. `GOELogFileHandle` streams remote logs via `SyncObjectStore.open_writer` with an 8 MiB multipart buffer.
- **R4 (Oracle TTC Pool, Server-Side PL/SQL UDTs, and `VTBARROW`)**: `OracleDatabaseRegistry` defaults `adm_config`, `app_config`, and `adm_async_config` to `vertebra.extensions.sqlspec.adapters.oracle` with Wallet `.zip`/`ewallet.pem` and piggybacked `set_session_attrs`. It retains `sqlspec.adapters.oracledb` for `thick_mode=True` and `connect_proxy`. `adm_session` and `adm_async_session` default `action="adm"`, and callers at `oracle_frontend_api.py:615` and `oracle_offload_source_table.py:754,774` pass explicit `action=` values. `OracleRepositoryService` replaces client `conn.gettype` reflection with PL/SQL UDT blocks and `JSON_TABLE`, while `OracleArrowStreamExtractor` uses `query_arrow` (`VTBARROW`) first.
- **R5 (Pure-Rust SQL Server and Synapse TDS)**: `MSSQLFrontendApi` and `BackendSynapseApi` replace `mssql_python` and `pyodbc` with `vertebra.extensions.sqlspec.adapters.mssql` (`MSSQLSyncConfig` and `MSSQLPoolParams`). They support SQL login, Azure AD Service Principal, Managed Identity (`FEDAUTH`), and `select_to_arrow`.
- **R6 (DuckDB 2.0 `SyncDuckDBClient` Migration)**: All nine DuckDB callers migrate onto `vertebra._duckdb` (`SyncDuckDBClient`, `SyncDuckDBCursor`, `DuckDBClientError`) and `vertebra.db.adapters.duckdb` (`DuckDBConfig`, `DuckDBSecretConfig` with `SyncGcsBearerSecretProvider`). `DuckDBEngine` drops unused `_sqlspec_config`, and `ArrowParquetStagingWriter.write` streams `RecordBatchReader` batches via `load_from_arrow`.
- **R7 (BigQuery `SyncBigQueryClient` Arrow Data Plane)**: `DirectArrowUploadStrategy` and `StorageWriteStreamStrategy` replace Python protobuf row construction and `google-cloud-bigquery-storage` with `vertebra._bigquery.SyncBigQueryClient.append_arrow(..., mode="pending")`. `BackendBigQueryApi` exposes `read_table_arrow` over `VTBARROW` shared memory while keeping `google-cloud-bigquery` and `google-cloud-kms` for REST metadata.
- **R8 (Listener Runtime Verifier and Server Settings)**: `src/goe/listener/runtime.py` replaces deleted `vertebra_gate.py` with `ListenerRuntimeReport`, `verify_listener_runtime()`, `build_server_launch_command`, and `build_worker_launch_command`. `ListenerSettings` renames `to_vertebra_env` to `to_server_env` and adds `cache_url="shm://goe-listener-cache"`, `mcp_task_cache_url="shm://goe-mcp-tasks"`, `enable_iap=False`, `jwt_audience=None`, and `with_workers=True`.
- **R9 (Shared-Memory `ListenerCache`)**: `ListenerCache` replaces process-local `OrderedDict` storage with `vertebra.cache.AsyncCacheStore` (`shm://goe-listener-cache` with `memory://` fallback and `valkey://`/`redis://` overrides). It keeps per-process singleflight coalescing and propagates prefix/version invalidations across all HTTP and job workers.
- **R10 (`GOE_QUEUE_*` Oracle Queue Stores and `WorkerRunner`)**: `create_offload_repo_24.sql` and `job_queue.sql` replace `GOE_LISTENER_JOBS` with `&REPO_USER..GOE_QUEUE_JOBS`, `&REPO_USER..GOE_QUEUE_LEASES`, and `&REPO_USER..GOE_QUEUE_UNIQUE_KEYS` with zero `vertebra_` prefixes. `GOEOracleQueueStore` and `GOEAsyncOracleQueueStore` implement `reserve_identity` (`409 Conflict` with active `EXECUTION_ID`), `FOR UPDATE SKIP LOCKED` claims with `fetch_lobs=False`, SQL-limited `list_jobs`, single-round-trip `renew_lease` returning `CANCEL_REQUESTED`, `cancel_job`, `purge_terminal_jobs`, and `release_job` on `SIGTERM` drain. `worker.py` registers `goe.execute_command` on `QueueService` (`consumer_group="goe-workers"`, `stream_prefix="goe:queue"`) with `_CooperativeCancelSink`.
- **R11 (Native `Vertebra` Application, Security, Telemetry, and OpenAPI)**: `security.py` configures `SecurityPlugin` (`hmac.compare_digest` on `x-goe-console-key` and `Authorization: Bearer`, optional IAP, `RateLimitConfig`, public `exclude_paths`, and `IdentitySource` emitting `CallerIdentity`). `telemetry.py` bridges `TelemetryPlugin` to `goe.observability`, and `exceptions/handlers.py` formats `ErrorMessage` problem details. `create_app` registers `SecurityPlugin`, `ProblemDetailsPlugin`, `TelemetryPlugin`, `ZPagesPlugin`, `AutowirePlugin`, `QueuePlugin`, `AgentPlugin`, and `OpenAPIConfig` (Scalar at `/docs` and `/schema` with `mcp_endpoint="/mcp"`, Swagger at `/schema/swagger`, OpenAPI 3.1 JSON at `/schema/openapi.json`) without spawning background workers inside HTTP worker startup.
- **R12 (Native `AgentPlugin` MCP `2026-07-28` and Controllers)**: All six Listener controllers migrate to native `vertebra` routing/DI and `vertebra.agent.mcp` decorators (`@mcp_tool`, `@mcp_resource`, `PromptController`, `@mcp_prompt`, `ResourceLinkContent`). `mcp.py` configures `AgentPlugin` with `CacheMCPTaskStore` (`shm://goe-mcp-tasks`), `FilesystemSkillSource`, and `requires_confirmation=True` on `execute_offload`, `present_table`, `apply_schema_sync`, `cancel_offload_job`, and `invalidate_listener_cache` backed by `AgentRuntime.confirmation_gate` and caller-scoped `MRTRManager`.
- **R13 (`goe listener` CLI on `vtb` and `SyncHttpClient`)**: `goe listener start` verifies runtime readiness and `os.execvpe`s into `vtb run goe.listener.app:create_app` (`--with-workers`/`--no-workers`). `goe listener worker` launches `vtb run goe.listener.app:create_app --worker-only`, and `goe listener status` probes via `SyncHttpClient`. `goe listener mcp {stdio,bridge,inspect}` uses `run_stdio_server`, `run_stdio_http_bridge` (`StaticTokenSource` and `OidcTokenSource`), and `AgentPlugin.mcp_registry`, while dead `src/goe/listener/asgi.py` is deleted.
- **R14 (`scie-jump` Standalone Packaging, CI/Release, and OKF Docs)**: `tools/build_scie.py` replaces deleted `tools/bundle_python.py` to build SHA-256-verified `a-scie/jump` (`v1.13.0`) and `python-build-standalone` (`3.13`) executables with `lift.json` (`""`, `"listener"`, `"worker"`). `.github/workflows/{release,ci}.yaml`, `Makefile` (`build-wheel`, `build-onefile`), and `docs/google_cloud_run/` adopt `uv_build` and `build_scie.py`. OKF v0.2 bundle chapters and domain skills update to match the Vertebra platform stack.

### 2.2 Public Type, Signature & Integration Contracts

- **Google Cloud Auth (`src/goe/config/gcp_credentials.py`)**:
  - `build_gcp_auth_options(connection_options: object | None = None, *, scopes: Sequence[str] | None = None) -> dict[str, str]`
  - `build_gcp_token_cache(connection_options: object | None = None, *, scopes: Sequence[str] | None = None) -> SyncGcpTokenCache`
- **Oracle Registry & Repository (`src/goe/persistence/registry.py`, `src/goe/persistence/oracle/oracle_repository.py`)**:
  - `OracleDatabaseRegistry.adm_session(self, *, action: str = "adm") -> Iterator[Any]`
  - `OracleDatabaseRegistry.adm_async_session(self, *, action: str = "adm") -> AsyncIterator[Any]`
  - `OracleRepositoryService.set_offload_metadata` and `start_offload_chunk` execute anonymous PL/SQL blocks constructing `"REPO_USER".offload_metadata_ot(...)` and `"REPO_USER".offload_partition_ntt` (via `JSON_TABLE(:partitions_json, '$[*]' COLUMNS (...))`) with scalar `:out_*` binds and zero `conn.gettype(...)` calls.
- **Listener Runtime & Settings (`src/goe/listener/runtime.py`, `src/goe/listener/config/application.py`)**:
  - `ListenerRuntimeReport(FrozenBaseStruct, frozen=True)`: `vertebra_version: str`, `passed: bool`, `binary_path: str | None`, `criteria: tuple[RuntimeCriterionResult, ...]`.
  - `verify_listener_runtime(*, require_passed: bool = True) -> ListenerRuntimeReport`
  - `build_server_launch_command(*, host: str, port: int, workers: int, threads: int = 1, topology: str = "shm", with_workers: bool = True, drain_timeout: int = 30, tls_cert: str | None = None, tls_key: str | None = None, zpages: bool = False, reload: bool = False, app_target: str = "goe.listener.app:create_app") -> list[str]`
  - `build_worker_launch_command(*, queues: tuple[str, ...] = ("default",), concurrency: int = 2, drain_timeout: int = 30, health_port: int | None = None, app_target: str = "goe.listener.app:create_app") -> list[str]`
  - `ListenerSettings.to_server_env(self, base_env: Mapping[str, str] | None = None) -> dict[str, str]`
- **Oracle Queue Schema & Stores (`src/goe/listener/jobs/store.py`)**:
  - Tables: `&REPO_USER..GOE_QUEUE_JOBS`, `&REPO_USER..GOE_QUEUE_LEASES`, `&REPO_USER..GOE_QUEUE_UNIQUE_KEYS`, and `&REPO_USER..GOE_LISTENER_ENDPOINTS`.
  - Classes: `GOEOracleQueueStore`, `GOEAsyncOracleQueueStore`, `GOEQueueBackend`, keeping `DuplicateActiveTableJobError(table_key, existing_execution_id)` and `create_job_store` for controller and worker wiring.
- **Standalone Builder (`tools/build_scie.py`)**:
  - CLI subcommand: `uv run python tools/build_scie.py build [--target <target>] [--wheel <path>] [--output-dir dist]` producing `dist/goe-<target>` (or `.exe` on Windows) and `dist/goe-<target>.sha256`.

### Non-Goals / Out-of-Scope

- Replacing `google-cloud-bigquery` or `google-cloud-kms` for dataset, table, CMEK, or load-job REST metadata control-plane calls.
- Removing `oracledb` fallback for `ORACLEDB_THICK_MODE=true` or `[proxy_schema]` DDL connections in `OracleDatabaseRegistry.connect_proxy`.
- Altering Spark/Dataproc/Livy transport execution, `DialectSqlEngine` SQLGlot AST compilation, or `OffloadPipeline` stage boundaries.
- Introducing non-Oracle durable job stores (such as SQLite or PostgreSQL) for the GOE Listener.

### Failure Modes / Invariants

- **Single-Winner Active Table Reservation**: Concurrent `enqueue` and `reserve_identity` calls for the same `OWNER.TABLE` run an atomic `MERGE` on `GOE_QUEUE_UNIQUE_KEYS`. Duplicate calls raise `DuplicateActiveTableJobError` with `existing_execution_id` and return HTTP `409 Conflict`.
- **Zero Per-HTTP-Worker Background Loops**: `create_app` never spawns `asyncio.create_task` worker loops inside HTTP worker startup. Job lanes run under `vtb run --with-workers` or dedicated `goe listener worker` (`vtb run --worker-only`) supervisor processes.
- **Graceful `SIGTERM` Drain Without Burning Retries**: When `LameDuckController` drains an active worker on `SIGTERM`, `release_job` returns interrupted `claimed` jobs to `ready` without incrementing `ATTEMPT`.
- **Zero-Batch Arrow Parquet Staging**: When `ArrowParquetStagingWriter.write` receives a `pa.RecordBatchReader` yielding zero batches, it creates an empty typed DuckDB table from `reader.schema`. It writes valid Parquet metadata and drops the table in `finally`.
- **Hermetic `scie-jump` Extraction Integrity**: `tools/build_scie.py` verifies SHA-256 digests on every `scie-jump` binary and `python-build-standalone` archive before calling `tarfile.extractall(..., filter="data")`. It sets `PYTHONNOUSERSITE=1` and `PYTHONPATH=""` in `lift.json`.

### 2.3 Acceptance Scenarios (Given / When / Then)

- **Given** a clean checkout after `uv sync --all-extras --dev`, **when** `uv run python tools/verify_architecture.py` and `make lint` execute, **then** all seven AST/token checks and strict `mypy src/goe` exit `0`.
- **Given** an active offload job for `SH.SALES` in `GOE_QUEUE_UNIQUE_KEYS`, **when** a second `POST /api/orchestration/offload/` request arrives for `sh.sales`, **then** the endpoint returns HTTP `409` citing `existing_execution_id`.
- **Given** an unconfirmed MCP `tools/call` for a mutating tool, **when** `AgentPlugin` dispatches the request, **then** `ConfirmationGate` returns an elicitation challenge and executes once the caller confirms.
- **Given** a built `goe_framework-*.whl`, **when** `uv run python tools/build_scie.py build --target linux-x86_64` runs, **then** `./dist/goe-linux-x86_64 --help` and `SCIE_BOOT=listener ./dist/goe-linux-x86_64 --help` exit `0`.

### 2.4 Alternatives Comparison

| Option | Reason Rejected |
| --- | --- |
| Keep Litestar over Vertebra ASGI bridge | Preserves ASGI serialization overhead, duplicate security/MCP plugins, and per-process `OrderedDict` caches. |
| Keep `ofek/pyapp` standalone bundler | Requires Rust, Zig, `cargo-zigbuild`, and fragile regex patching of `pyapp/src/app.rs` in release CI. |
| Use `vertebra_`-prefixed Oracle queue tables | Violates GOE repository naming conventions (`&REPO_USER..GOE_*`) expected by DBAs and repository grants. |

## 3. Documentation & OKF Knowledge Plan

- `[0/3 files documented]` `docs/google_cloud_run/{Dockerfile,README.md}` and `.agents/bundles/knowledge/operations/cloud-run-deployment.md` — Update container build and Cloud Run deployment instructions for `uv_build`, `goe listener start`, and `goe listener worker`.
- `[0/6 files documented]` `.agents/bundles/product/tech-stack.md`, `.agents/bundles/knowledge/listener/{index,rest-api,worker-and-redis}.md`, `.agents/bundles/knowledge/decisions/adr-003-staged-offload-pipeline-and-oracle-durable-listener.md`, and `.agents/bundles/knowledge/operations/observability.md` — Document native `Vertebra`, `AgentPlugin` MCP `2026-07-28`, `shm://` `AsyncCacheStore`, `GOE_QUEUE_*` schema, and `TelemetryPlugin`.
- `[0/9 files documented]` `.agents/bundles/knowledge/storage/{gcs,s3,azure-blob}.md`, `.agents/bundles/knowledge/frontends/{oracle,sqlserver}.md`, `.agents/bundles/knowledge/backends/{bigquery,synapse}.md`, and `.agents/bundles/knowledge/transport/{duckdb,staging-serialization}.md` — Document `SyncObjectStore`, pure-Rust Oracle TTC + PL/SQL UDTs, pure-Rust MSSQL TDS, `SyncDuckDBClient`, and `SyncBigQueryClient`.
- `[0/6 files documented]` `.agents/skills/{listener-and-observability,review-listener-and-observability,offload-backends-and-dataplane,sqlspec-and-sql-ast}/` — Align domain implementation skills, patterns, and review checklists with the Vertebra platform stack.

## 4. Requirement-to-Task Traceability Matrix

| Requirement | Owning Task | Verification Strategy | Canonical Test or Check |
| --- | --- | --- | --- |
| R1 | t01 | static_validation | `tests/unit/offload/microsoft/test_mssql_source_table.py`, `tests/unit/offload/test_registry.py` |
| R2 | t21 | static_validation | `tests/unit/tools/test_verify_architecture.py`, `tests/unit/cli/test_cli_root.py` |
| R3 | t02, t03 | behavior_tdd | `tests/unit/config/test_gcp_credentials.py`, `tests/unit/util/test_goe_log_fh.py`, `tests/unit/filesystem/test_storage_service.py` |
| R4 | t04, t05 | behavior_tdd | `tests/unit/persistence/test_registry.py`, `tests/unit/persistence/test_oracle_repository.py`, `tests/unit/offload/transport/test_arrow_extractor.py` |
| R5 | t06 | behavior_tdd | `tests/unit/offload/microsoft/test_mssql_frontend_api.py`, `tests/unit/offload/microsoft/test_synapse_backend.py` |
| R6 | t07, t08, t09 | behavior_tdd | `tests/unit/offload/transport/test_duckdb_engine.py`, `tests/unit/offload/staging/test_arrow_writers.py`, `tests/unit/report/test_service.py` |
| R7 | t10 | behavior_tdd | `tests/unit/offload/bigquery/test_ingest_strategy.py`, `tests/unit/offload/bigquery/test_bigquery_backend_api.py` |
| R8 | t11 | behavior_tdd | `tests/unit/listener/test_runtime.py`, `tests/unit/listener/test_settings.py` |
| R9 | t12 | behavior_tdd | `tests/unit/listener/test_cache.py` |
| R10 | t13, t14 | behavior_tdd | `tests/unit/listener/test_queue_store.py`, `tests/unit/listener/test_job_store_and_worker.py` |
| R11 | t15, t19 | integration_acceptance | `tests/unit/observability/test_listener_telemetry.py`, `tests/unit/listener/test_vertebra_runtime_integration.py` |
| R12 | t16, t17, t18, t19 | integration_acceptance | `tests/unit/listener/test_system_controllers.py`, `tests/unit/listener/test_orchestration_controllers.py`, `tests/unit/listener/test_mcp.py`, `tests/unit/listener/test_mcp_protocol_contract.py` |
| R13 | t20 | behavior_tdd | `tests/unit/cli/test_listener_command.py`, `tests/unit/listener/test_listener_cli_vertebra.py` |
| R14 | t22, t23, t24, t25, t26, t27, t28, t29, t30, t31 | behavior_tdd | `tests/unit/tools/test_build_scie.py`, `tests/unit/tools/test_release_packaging.py`, `bb docs audit` |

## 5. Implementation Plan

### Phase 1: Build System and Multicloud Storage

- [x] [f7726ae] t01 — Switch Build Backend and Vertebra Dependencies (tasks/t01-uv-build-and-vertebra-dependencies.md)
- [x] [f7726ae] t02 — Add Google Cloud Token Cache and Log Streaming (tasks/t02-gcp-token-cache-and-log-handle.md)
- [x] [f7726ae] t03 — Migrate StagingStorageService to SyncObjectStore (tasks/t03-staging-storage-sync-object-store.md)
- **Phase 1 Checkpoint**: `GOOGLE_API_USE_CLIENT_CERTIFICATE=false uv run pytest tests/unit/config/test_gcp_credentials.py tests/unit/util/test_goe_log_fh.py tests/unit/filesystem -q --tb=short`

### Phase 2: Rust Drivers, DuckDB, and BigQuery

- [x] [f7726ae] t04 — Default OracleDatabaseRegistry to Vertebra TTC (tasks/t04-oracle-registry-and-session-actions.md)
- [x] [f7726ae] t05 — Migrate Repository UDTs and VTBARROW Extractor (tasks/t05-oracle-repo-plsql-and-vtbarrow.md)
- [x] [f7726ae] t06 — Migrate MSSQL and Synapse to Vertebra TDS (tasks/t06-mssql-and-synapse-vertebra-tds.md)
- [x] [f7726ae] t07 — Migrate DuckDB Engine and Pushdown Client (tasks/t07-duckdb-core-engine-sync-client.md)
- [x] [f7726ae] t08 — Stream Arrow Batches into DuckDB Parquet (tasks/t08-duckdb-transport-and-arrow-staging-writer.md)
- [x] [f7726ae] t09 — Migrate Validation Diff, Report, and Connect (tasks/t09-duckdb-validation-report-and-connect.md)
- [x] [f7726ae] t10 — Route BigQuery Arrow Ingest Through SyncBigQueryClient (tasks/t10-bigquery-arrow-ingest-and-reads.md)
- **Phase 2 Checkpoint**: `GOOGLE_API_USE_CLIENT_CERTIFICATE=false uv run pytest tests/unit/persistence tests/unit/offload tests/unit/report tests/unit/connect -q --tb=short`

### Phase 3: Native Vertebra Listener, Queue, and MCP

- [x] [f7726ae] t11 — Replace Listener Runtime Check and Server Settings (tasks/t11-listener-runtime-and-settings.md)
- [x] [f7726ae] t12 — Back ListenerCache with Shared-Memory AsyncCacheStore (tasks/t12-shared-memory-listener-cache.md)
- [x] [f7726ae] t13 — Implement GOE_QUEUE Schema and Oracle Queue Stores (tasks/t13-goe-queue-schema-and-store.md)
- [x] [f7726ae] t14 — Register QueueService Task and WorkerRunner Lanes (tasks/t14-queue-service-and-worker-runner.md)
- [x] [f7726ae] t15 — Migrate SecurityPlugin, TelemetryPlugin, and Exceptions (tasks/t15-listener-security-telemetry-and-exceptions.md)
- [x] [f7726ae] t16 — Migrate System, Schemas, and Tables Controllers (tasks/t16-listener-system-schemas-tables-controllers.md)
- [x] [f7726ae] t17 — Migrate Orchestration Controller and Request Schemas (tasks/t17-listener-orchestration-controller-and-dtos.md)
- [x] [f7726ae] t18 — Configure AgentPlugin MCP, Resources, and Prompts (tasks/t18-listener-resources-prompts-and-agent-mcp.md)
- [x] [f7726ae] t19 — Build Native Vertebra App and Protocol Contract (tasks/t19-native-vertebra-app-and-mcp-contract.md)
- [x] [f7726ae] t20 — Migrate Listener CLI to vtb and SyncHttpClient (tasks/t20-listener-cli-vtb-and-http-bridge.md)
- [x] [f7726ae] t21 — Enforce Retired-SDK Check and Listener Mypy (tasks/t21-architecture-retired-sdk-and-mypy-ratchet.md)
- **Phase 3 Checkpoint**: `GOOGLE_API_USE_CLIENT_CERTIFICATE=false uv run pytest tests/unit/listener tests/unit/observability tests/unit/cli tests/unit/tools/test_verify_architecture.py -q --tb=short && make lint`

### Phase 4: Standalone `scie-jump` Packaging and OKF Knowledge

- [x] [f7726ae] t22 — Replace PyApp Bundler with scie-jump Builder (tasks/t22-scie-jump-standalone-builder.md)
- [x] [f7726ae] t23 — Update Release Workflows, CI, and Makefile (tasks/t23-ci-release-and-makefile.md)
- [x] t24 — Update Cloud Run Container and Deployment Docs (tasks/t24-cloud-run-and-listener-deployment-docs.md)
- [x] t25 — Sync OKF Tech Stack and Listener Docs (tasks/t25-okf-tech-stack-and-listener-docs.md)
- [x] t26 — Sync Listener Overview, ADR-003, and Observability (tasks/t26-okf-listener-overview-adr-and-observability.md)
- [x] t27 — Sync GCS, Oracle, and SQL Server Docs (tasks/t27-okf-gcs-oracle-and-sqlserver-docs.md)
- [x] t28 — Sync BigQuery, Synapse, and DuckDB Docs (tasks/t28-okf-bigquery-synapse-and-duckdb-docs.md)
- [x] t29 — Sync S3, Azure Blob, and Staging Docs (tasks/t29-okf-s3-azure-and-staging-docs.md)
- [x] [f7726ae] t30 — Sync Listener and Dataplane Domain Skills (tasks/t30-domain-skills-vertebra-sync.md)
- [x] [f7726ae] t31 — Sync SQLSpec Skill and Listener Checklists (tasks/t31-sqlspec-skill-and-listener-references.md)
- **Phase 4 Checkpoint**: `GOOGLE_API_USE_CLIENT_CERTIFICATE=false make test-unit && make lint && uv build --wheel --clear`

## 6. Current State & Remaining Plan Snapshot

- Active state: `planned`
- Current chapter / task: `none` / `vertebra-platform-cutover:t01`
- Completed tasks: `0 / 31`
- Last reviewed commit: `none`

[^pyproject]: `pyproject.toml::project` — Build backend, runtime dependencies, optional extras, and strict `mypy` module overrides.
[^arch-check]: `tools/verify_architecture.py::scan_paths` — AST and token boundary checker enforcing GOE architectural rules.
[^storage-service]: `src/goe/filesystem/storage_service.py::StagingStorageService` — Unified cloud and local staging storage facade.
[^oracle-registry]: `src/goe/persistence/registry.py::OracleDatabaseRegistry` — Pooled SQLSpec Oracle connection registry for admin, transport, and async Listener roles.
[^oracle-repo]: `src/goe/persistence/oracle/oracle_repository.py::OracleRepositoryService` — Oracle `OFFLOAD_REPO` metadata and command tracking service.
[^duckdb-engine]: `src/goe/offload/transport/duckdb/engine.py::DuckDBEngine` — Execution-scoped DuckDB 2.0 session and cloud secret manager.
[^bq-ingest]: `src/goe/offload/bigquery/ingest_strategy.py::StorageWriteStreamStrategy` — Pluggable BigQuery batch, Arrow upload, and Storage Write strategies.
[^listener-app]: `src/goe/listener/app.py::create_app` — GOE Listener application factory and plugin registration entrypoint.
[^listener-store]: `src/goe/listener/jobs/store.py::create_job_store` — Oracle-backed durable job queue store and factory.
[^listener-mcp]: `src/goe/listener/mcp.py::ConfirmationGate` — Listener MCP configuration and HMAC/MRTR confirmation challenge manager.
[^listener-cli]: `src/goe/cli/commands/listener.py::listener` — Rich-Click `goe listener` command group for server, worker, status, and MCP operations.
[^legacy-bundler]: `tools/bundle_python.py::DEFAULT_PYTHON_VERSION` — Standalone Python distribution bundler replaced by `tools/build_scie.py`.
