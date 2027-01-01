---
type: concept
title: DuckDB 2.0 & duckdb-oracle Offload Transport
description: Zero-JVM DuckDB 2.0 transport engine backed by
  vertebra._duckdb.SyncDuckDBClient, vertebra.db.adapters.duckdb.DuckDBConfig,
  cgroup resource clamping, cofin/duckdb-oracle, and core httpfs secrets with
  SyncGcsBearerSecretProvider.
status: stable
tags:
  - transport
  - duckdb
  - oracle
  - gcs
  - parquet
  - opentelemetry
  - vertebra
generated:
  by: flow/0.26.0
  at: "2026-11-01T15:25:00Z"
verified:
  - by: agent:bb-executor
    at: "2026-12-02T22:30:00Z"
    commit: 930a484
sources:
  - id: duckdb-engine
    resource: repo:src/goe/offload/transport/duckdb/engine.py::DuckDBEngine
    title: DuckDB 2.0 Session and Cloud Secret Engine
  - id: oracle-pushdown
    resource: repo:src/goe/offload/transport/duckdb/oracle_pushdown.py::OracleExtensionTransport
    title: Oracle Extension Pushdown Planner and Fallback Router
  - id: parquet-writer
    resource: repo:src/goe/offload/transport/duckdb/parquet_writer.py::DuckDBParquetWriter
    title: DuckDB Parquet Copy Writer and Manifest Verifier
  - id: duckdb-transport
    resource: repo:src/goe/offload/transport/duckdb_transport.py::OffloadTransportDuckDB
    title: DuckDB Offload Transport Implementation
---

# DuckDB 2.0 & `duckdb-oracle` Offload Transport

<!-- truth: start -->
- `OffloadTransportDuckDB` (`src/goe/offload/transport/duckdb_transport.py`) runs on the embedded DuckDB 2.0 engine in `vertebra._duckdb` (`SyncDuckDBClient`, `SyncDuckDBCursor`, `DuckDBClientError`) and `vertebra.db.adapters.duckdb` (`DuckDBConfig`, `DuckDBSecretConfig`), enforcing `MIN_SUPPORTED_DUCKDB_VERSION = "2.0.0"` (`src/goe/offload/transport/duckdb_constants.py`).[^duckdb-engine][^duckdb-transport]
- `TransportSelector` (`src/goe/offload/transport/selector.py`) selects `QUERY_IMPORT` for `<= 5 GiB`, `DUCKDB` for `5 GiB < estimated_bytes <= 100 GiB`, and Spark transports above `100 GiB`.
- `DuckDBSessionConfig` (`src/goe/offload/transport/duckdb/engine.py`) clamps `memory_limit` to 75% of effective cgroup memory headroom (`CgroupQuota.detect()`), clamps threads to container CPU quota, and configures `preserve_insertion_order=false` and `parquet_metadata_cache=true`.[^duckdb-engine]
- `CloudStorageSecretSpec` builds `DuckDBSecretConfig` temporary secrets over core `httpfs` for `gs://`, `s3://`, `s3a://`, and Azure (`az://`, `abfs://`, `abfss://`, `wasb://`, `wasbs://`), using `vertebra.storage.SyncGcsBearerSecretProvider` backed by `build_gcp_token_cache()` for automatic GCS OAuth token rotation.[^duckdb-engine][^duckdb-transport]
- `verify_batch_scn_invariant(batch_sql, consistent_read, snapshot_scn)` checks that `AS OF SCN <snapshot_scn>` is present in every extraction query before opening any DuckDB session, and `DuckDBEngine` skips `LOAD httpfs` when `cloud_secret is None`.[^duckdb-engine][^oracle-pushdown]
<!-- truth: end -->

## Key Modules (`src/goe/offload/transport/duckdb/`)

- **`engine.py` (`src/goe/offload/transport/duckdb/engine.py`)**:
  - Imports `SyncDuckDBClient`, `SyncDuckDBCursor`, and `DatabaseError` (aliased as `DuckDBClientError`) directly from `vertebra._duckdb`, and uses `DuckDBConfig`, `DuckDBCore`, and `DuckDBSecretConfig` from `vertebra.db.adapters.duckdb` alongside `SyncGcsBearerSecretProvider` from `vertebra.storage`.
  - `DuckDBSessionConfig(FrozenBaseStruct, frozen=True, kw_only=True)`: Computes `effective_memory_limit()` clamped to 75% of `CgroupQuota.detect()` (256 MiB floor) and `effective_threads()` clamped to container CPUs, targeting `:memory:goe_<execution_key>` with `preserve_insertion_order=false`, `parquet_metadata_cache=true`, `temp_directory="/tmp/goe_duckdb"`, and `max_temp_directory_size="90%"`.
  - `DuckDBEngine`: Opens one shared `SyncDuckDBClient` configured via `DuckDBConfig` (`pool_max_size = max(8, parallelism + 2)`), loads `parquet`, loads or installs `httpfs` only when `cloud_secret` is supplied, optionally loads `cofin/duckdb-oracle` (`load_oracle_extension`), and registers `CREATE OR REPLACE TEMPORARY SECRET` statements via `configure_cloud_secret()`.
  - `DuckDBEngine.cursor()`: Probes `DuckDBCore.probe_provider_needs_refresh` and `DuckDBCore.probe_provider_generation` under `_secret_lock` to rotate expiring GCS bearer tokens in place before yielding a `SyncDuckDBCursor`.
  - `duckdb_engine_version()` & `verify_duckdb_version()`: Probe `SELECT version()` on `SyncDuckDBClient` and enforce `>= 2.0.0`.
  - `attach_oracle()`, `parse_ezconnect_dsn()`, `build_cast_projection()`, and `verify_batch_scn_invariant()`: Parse EZConnect DSNs or TNS aliases (with optional `WALLET_PATH`), register temporary `TYPE oracle` secrets (`goe_ora_secret`) and `ATTACH IF NOT EXISTS '' AS goe_ora`, generate target Parquet `CAST` projections, and verify `AS OF SCN <scn>`.[^duckdb-engine]
- **`oracle_pushdown.py` (`src/goe/offload/transport/duckdb/oracle_pushdown.py`)**:
  - `OracleExtensionTransport.prepare_session()` attaches `goe_ora` on `SyncDuckDBClient` via `attach_oracle()` and clears cached metadata with `SELECT oracle_clear_cache();`.
  - `OracleExtensionTransport.assess_table_eligibility()` checks Oracle Instant Client (`libclntsh`) availability and source column types (routing LOBs, intervals, timezone timestamps, `XMLTYPE`, `JSON`, `VECTOR`, `SDO_GEOMETRY`, `OBJECT`, and `NUMBER` precision above 18 to `OracleFallbackAssessment` Arrow extraction).
  - `OracleExtensionTransport.build_oracle_query_relation_sql(plan, batch_index)` verifies `AS OF SCN` and wraps the split query in `SELECT <cast_projection> FROM oracle_query('goe_ora', '...')`.[^oracle-pushdown]
- **`parquet_writer.py` (`src/goe/offload/transport/duckdb/parquet_writer.py`)**:
  - `DuckDBParquetWriter` (`ParquetWriteOptions`, `StagedParquetFile`, `StagedFileManifest`) renders `COPY (<relation_sql>) TO '<target_uri>' (FORMAT PARQUET, COMPRESSION SNAPPY|ZSTD|UNCOMPRESSED, ..., RETURN_FILES true)`, supporting optional multi-file `PER_THREAD_OUTPUT true` (`FILE_SIZE_BYTES`, default `256 MiB`) and verifying row counts from Parquet footers via `parquet_file_metadata()` on `SyncDuckDBCursor`.[^parquet-writer]
- **`duckdb_constants.py` & `duckdb_availability.py`**:
  - Enforce BigQuery targets, `OFFLOAD_STAGING_FORMAT=PARQUET`, supported cloud URI schemes (`gs`, `s3`, `s3a`, `az`, `abfs`, `abfss`, `wasb`, `wasbs`), embedded `vertebra._duckdb` version `>= 2.0.0`, table size `<= offload_transport_duckdb_max_bytes` (`100 GiB` default), and absence of unsupported LOB/XML columns (`BLOB`, `CLOB`, `NCLOB`, `LONG`, `LONG RAW`, `XMLTYPE`).
- **`duckdb_transport.py` (`src/goe/offload/transport/duckdb_transport.py`)**:
  - `OffloadTransportDuckDB` opens one shared `DuckDBEngine` wired to `SyncGcsBearerSecretProvider(build_gcp_token_cache(options, scopes=[DUCKDB_GCS_SCOPE]))` for GCS staging, runs single or parallel split batches across `ThreadPoolExecutor` worker cursors, or routes ineligible tables to the configured Arrow fallback (`OracleArrowStreamExtractor` in `src/goe/offload/transport/arrow_extractor.py`).[^duckdb-transport]

## Snapshot Invariant & Per-Batch Telemetry

- **Mandatory `AS OF SCN` Verification (`verify_batch_scn_invariant`)**: Because parallel batches execute independent Oracle queries through `ATTACH ... AS goe_ora`, `OffloadTransportDuckDB._batch_oracle_queries()` and `OracleExtensionTransport.build_oracle_query_relation_sql()` both call `verify_batch_scn_invariant()` before any DuckDB session opens, raising `ValueError` if `AS OF SCN <snapshot_scn>` is missing while consistent read is enabled.[^duckdb-engine][^oracle-pushdown]
- **Parallel Execution & OpenTelemetry Spans**:
  - `OffloadTransportDuckDB._run_batches()` dispatches `_run_batch_traced` across `ThreadPoolExecutor` via `submit_with_context()` (`src/goe/observability/transport.py`) so active OpenTelemetry spans and context variables propagate to every worker thread.
  - Each batch executes inside `traced_transport_batch("DUCKDB", batch)` (`src/goe/observability/transport.py`), emitting a `SpanKind.INTERNAL` span `goe.transport.duckdb.batch` annotated with `goe.transport.batch.index` and `goe.transport.batch.rows`, and wraps `DuckDBClientError` in `OffloadTransportException`.

[^duckdb-engine]: `src/goe/offload/transport/duckdb/engine.py::DuckDBEngine` — Shared `SyncDuckDBClient` engine, cgroup clamping, `DuckDBConfig`, and `DuckDBSecretConfig` rotation.
[^oracle-pushdown]: `src/goe/offload/transport/duckdb/oracle_pushdown.py::OracleExtensionTransport` — Oracle extension pushdown planner, metadata cache clear, and Arrow fallback router.
[^parquet-writer]: `src/goe/offload/transport/duckdb/parquet_writer.py::DuckDBParquetWriter` — DuckDB Parquet `COPY` writer and `parquet_file_metadata()` footer verifier.
[^duckdb-transport]: `src/goe/offload/transport/duckdb_transport.py::OffloadTransportDuckDB` — Shared-engine DuckDB 2.0 offload transport implementation.
