---
type: product
title: Technology Stack
description: Core programming languages, Vertebra companion runtimes, database
  drivers, SQL AST engines, cloud backends, storage, and standalone packaging
  for GOE.
status: stable
tags:
  - product
  - tech-stack
  - dependencies
  - vertebra
generated:
  by: flow/0.30.1
  at: "2026-12-02T22:25:00Z"
verified:
  - by: agent:bb-executor
    at: "2026-12-02T22:25:00Z"
    commit: 930a484
sources:
  - id: pyproject
    resource: repo:pyproject.toml::project
    title: Project Metadata and Dependency Specification
  - id: ora-registry
    resource: repo:src/goe/persistence/registry.py::OracleDatabaseRegistry
    title: Pooled SQLSpec Oracle Database Registry
  - id: dialect-engine
    resource: repo:src/goe/offload/sql_ast/dialect_engine.py::DialectSqlEngine
    title: Multi-Dialect SQLGlot AST Engine
  - id: duckdb-engine
    resource: repo:src/goe/offload/transport/duckdb/engine.py::DuckDBEngine
    title: DuckDB 2.0 Session and Cloud Secret Engine
  - id: listener-app
    resource: repo:src/goe/listener/app.py::create_app
    title: Native Vertebra Listener Application Factory
  - id: scie-builder
    resource: repo:tools/build_scie.py::build_scie
    title: Standalone scie-jump Executable Builder
---

# Technology Stack

<!-- truth: start -->
- **Language & Build**: GOE targets Python >= 3.12 (CPython) with `uv` and `uv_build>=0.13.0,<0.14.0`. Core models use `FrozenBaseStruct` (`src/goe/typing.py`), `mypy src/goe`, and `tools/verify_architecture.py`.[^pyproject]
- **Platform Runtime**: `vertebra-core[oracle,bigquery,duckdb,storage,uvloop]>=0.9.0` and `sqlspec[performance,oracledb]>=0.74.3` provide the core runtime. They power database pooling, object storage, DuckDB 2.0, BigQuery Arrow transport, HTTP clients, caches, queues, and the Listener.[^pyproject]
- **Frontend Databases & SQL AST**: `OracleDatabaseRegistry` defaults to pure-Rust TTC via `vertebra.extensions.sqlspec.adapters.oracle`, with `oracledb` fallback for Thick mode and proxy DDL. SQL Server uses `MSSQLSyncConfig` (`vertebra-core[mssql]`), and `DialectSqlEngine` compiles SQL via `sqlglot`.[^ora-registry][^dialect-engine]
- **Cloud DW Backends**: BigQuery combines `vertebra._bigquery.SyncBigQueryClient` with `google-cloud-bigquery` and `google-cloud-kms`. Azure Synapse uses `MSSQLSyncConfig` with `AzureEntraTokenProvider`, Snowflake uses `snowflake-connector-python`, and Hadoop uses `impyla` and `hdfs`.
- **Storage & Logs**: `StagingStorageService` and `GOELogFileHandle` route cloud and local object URIs through `vertebra.storage.SyncObjectStore` and `SyncGcpTokenCache`. `HdfsClient` handles `hdfs://` and `webhdfs://` paths.
- **Data Transport & Serialization**: `DuckDBEngine` wraps `vertebra._duckdb.SyncDuckDBClient` with `cofin/duckdb-oracle` and `httpfs` secrets. `OracleArrowStreamExtractor` feeds `ArrowParquetStagingWriter` via `pyarrow`, Spark transports cover distributed loads, and `msgspec>=0.22.0` (`src/goe/serializers.py`) handles JSON.[^duckdb-engine]
- **Listener, MCP & Observability**: Native `Vertebra` (`create_app`) wires `SecurityPlugin`, `AutowirePlugin`, `ProblemDetailsPlugin`, `ZPagesPlugin`, `QueuePlugin` (`GOE_QUEUE_*`), and `AgentPlugin` MCP `2026-07-28`. `AsyncCacheStore` backs `shm://goe-listener-cache` and `shm://goe-mcp-tasks`, and `TelemetryPlugin` bridges OpenTelemetry.[^listener-app]
- **Standalone Packaging**: `tools/build_scie.py` builds single-file executables with `a-scie/jump` (`v1.13.0`) and `python-build-standalone` (`3.13.12`). Each `lift.json` manifest defines `goe`, `listener`, and `worker` boot commands with SHA-256 verification.[^scie-builder]
<!-- truth: end -->

## Subsystem Details

### Python Runtime, CLI & Packaging
- **Base Environment**: Python >= 3.12 is managed with `uv` (`pyproject.toml`, `uv.lock`) and built by `uv_build>=0.13.0,<0.14.0` with `certifi>=2024.8.30` and `uvloop`. Optional extras cover `hadoop`, `snowflake`, `sql_server`, `mssql`, `synapse`, `sqlspec`, `otel`, and `all`.[^pyproject]
- **CLI & Configuration**: `rich-click` powers the `goe` entrypoint (`src/goe/cli/main.py`) with lazy binding (`src/goe/cli/_lazy.py`). `OptionSpec` (`src/goe/config/option_registry.py`), `GOESettings` (`src/goe/config/settings.py`), and `msgspec.Struct` models (`src/goe/config/options.py`) define runtime options.
- **Concurrency, HTTP & Architecture Checks**: `filelock` (`src/goe/platform/locking.py`), `CgroupQuota` / `LocalProcessWorker` / `LameDuckController` (`src/goe/platform/worker.py`), and `run_bounded` (`src/goe/util/concurrency.py`) coordinate local execution. `vertebra.utils.http_client` (`SyncHttpClient`, `AsyncHttpClient`) handles Listener HTTP calls, and `tools/verify_architecture.py` enforces AST and token boundaries including `retired-sdk-boundary`.
- **Standalone Executables**: `tools/build_scie.py` exports locked runtime requirements from `uv.lock` into `python-build-standalone` (`3.13.12`, `install_only_stripped`) and assembles `a-scie/jump` (`v1.13.0`) executables for Linux, macOS, and Windows targets. Each binary ships with a `.sha256` sidecar and isolated `PYTHONNOUSERSITE=1` and `certifi` defaults.[^scie-builder]

### Frontend RDBMS & SQL AST Layer
- **Oracle**: `OracleDatabaseRegistry` (`src/goe/persistence/registry.py`) pools sync `adm`/`app` and async `adm` sessions over `vertebra.extensions.sqlspec.adapters.oracle` pure-Rust TTC. It falls back to `sqlspec.adapters.oracledb` for `thick_mode=True` and `[proxy_schema]` DDL sessions. `OracleCatalogService` (`src/goe/offload/oracle/catalog.py`), `OracleRepositoryService` (`src/goe/persistence/oracle/oracle_repository.py`, PL/SQL `OFFLOAD_METADATA_OT` and `OFFLOAD_PARTITION_NTT` blocks), and `FrontendCatalogCache` (`src/goe/offload/frontend_cache.py`) manage metadata.[^ora-registry]
- **Microsoft SQL Server**: `MSSQLFrontendApi` (`src/goe/offload/microsoft/mssql_frontend_api.py`) uses `vertebra.extensions.sqlspec.adapters.mssql.MSSQLSyncConfig` (pure-Rust TDS 7.4) and named SQL (`src/goe/offload/microsoft/sql/mssql_catalog.sql`). Sessions configure `ARITHABORT ON`, `DATEFORMAT ymd`, and `ANSI_WARNINGS ON`.
- **SQL AST & Predicate Compilation**: `DialectSqlEngine` (`src/goe/offload/sql_ast/dialect_engine.py`) generates multi-dialect SQL through `sqlglot`. Recursive-descent `PredicateParser` and `PredicateCompiler` (`src/goe/offload/predicates/`) compile partition and filter predicates.[^dialect-engine]

### Data Transport, Staging & Cloud Backends
- **DuckDB 2.0 Data Plane**: `DuckDBEngine` (`src/goe/offload/transport/duckdb/engine.py`) wraps `vertebra._duckdb.SyncDuckDBClient` and `vertebra.db.adapters.duckdb.DuckDBConfig` with cgroup-aware 75% memory clamping. `oracle_pushdown.py` verifies `AS OF SCN` via `cofin/duckdb-oracle`, and `parquet_writer.py` writes Parquet through `httpfs` secrets (`SyncGcsBearerSecretProvider`).[^duckdb-engine]
- **Arrow Parquet & Avro Staging**: `OracleArrowStreamExtractor` (`src/goe/offload/transport/arrow_extractor.py`) streams `vertebra._oracle` `VTBARROW` or `oracledb` `fetch_df_batches` into `ArrowParquetStagingWriter` and `ArrowAvroStagingWriter` (`src/goe/offload/staging/arrow_writers.py`). Spark, Dataproc, and Livy transports handle distributed extraction.
- **Storage Systems**: `StagingStorageService` (`src/goe/filesystem/storage_service.py`) uses `vertebra.storage.SyncObjectStore` and `vertebra.extensions.sqlspec.storage.ObjectStoreBackend` across `gs://`, `s3://`, `s3a://`, `az://`, `abfs://`, `abfss://`, `wasb://`, `wasbs://`, `oci://`, `r2://`, and `file://`. `GOELogFileHandle` (`src/goe/util/goe_log_fh.py`) streams remote logs over `SyncObjectStore`, and `HdfsClient` (`src/goe/filesystem/hdfs_client.py`) serves `hdfs://` and `webhdfs://`.
- **Cloud Warehouses**: Google BigQuery uses `SyncBigQueryClient` (`GcsLoadJobStrategy`, `DirectArrowUploadStrategy`, `StorageWriteStreamStrategy`) with `google-cloud-bigquery` and `google-cloud-kms`. Snowflake uses `BackendSnowflakeApi`, Azure Synapse uses `BackendSynapseApi` over `MSSQLSyncConfig` with `AzureEntraTokenProvider`, and Hadoop uses `BackendHiveApi` and `BackendImpalaApi` (`impyla`).

### Listener, MCP & Observability
- **Native Vertebra Runtime & Job Queue**: `create_app` (`src/goe/listener/app.py`) configures a native `Vertebra` server launched by `vtb run goe.listener.app:create_app` after `verify_listener_runtime()` (`src/goe/listener/runtime.py`). `QueuePlugin` and `GOEWorkerRunner` process jobs stored in `&REPO_USER..GOE_QUEUE_JOBS`, `GOE_QUEUE_LEASES`, and `GOE_QUEUE_UNIQUE_KEYS` (`src/goe/listener/jobs/`).[^listener-app]
- **MCP & Shared-Memory Caching**: `GOEAgentPlugin` (`src/goe/listener/mcp.py`) exposes MCP `2026-07-28` tools, `goe://` resources, prompts, skills, `ConfirmationGate`, and `CacheMCPTaskStore` on `shm://goe-mcp-tasks`. `ListenerCache` (`src/goe/listener/cache.py`) uses `AsyncCacheStore` on `shm://goe-listener-cache`, and `goe listener mcp {stdio,bridge,inspect}` provides CLI transports.
- **OpenTelemetry (`src/goe/observability/`)**: Observability defaults to no-op providers when `GOE_OTEL_ENABLED=false`. With the `otel` extra (`vertebra-core[opentelemetry]>=0.9.0`), `ListenerTelemetryPlugin` (`src/goe/listener/telemetry.py`) bridges `TelemetryPlugin` to OTLP (`grpc` / `http/protobuf`), Google Cloud Telemetry, and structured log correlation.

[^pyproject]: `pyproject.toml::project` — Build backend, runtime dependencies, optional extras, and tool configuration.
[^ora-registry]: `src/goe/persistence/registry.py::OracleDatabaseRegistry` — Pooled SQLSpec Oracle connection registry over pure-Rust TTC with `oracledb` fallback.
[^dialect-engine]: `src/goe/offload/sql_ast/dialect_engine.py::DialectSqlEngine` — Multi-dialect SQLGlot AST engine.
[^duckdb-engine]: `src/goe/offload/transport/duckdb/engine.py::DuckDBEngine` — DuckDB 2.0 session lifecycle, cgroup memory clamping, and `httpfs` secret builder.
[^listener-app]: `src/goe/listener/app.py::create_app` — Native `Vertebra` Listener application factory.
[^scie-builder]: `tools/build_scie.py::build_scie` — Standalone `scie-jump` and `python-build-standalone` executable builder.
