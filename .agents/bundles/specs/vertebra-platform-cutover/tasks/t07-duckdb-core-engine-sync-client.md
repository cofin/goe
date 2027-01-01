---
type: Task
id: "vertebra-platform-cutover:t07"
chapter_id: null
title: "Migrate DuckDB Engine and Pushdown Client"
description: "Migrate DuckDBEngine, DuckDBParquetWriter, and
  OracleExtensionTransport onto vertebra._duckdb.SyncDuckDBClient and
  DuckDBSecretConfig while removing unused _sqlspec_config."
worksheet_format: compact
status: stable
state: completed
priority: P1
verification_strategy: behavior_tdd
depends_on:
  - "vertebra-platform-cutover:t02"
read_set:
  - "src/goe/offload/transport/duckdb/engine.py:1-373"
  - "src/goe/offload/transport/duckdb/parquet_writer.py:1-138"
  - "src/goe/offload/transport/duckdb/oracle_pushdown.py:1-152"
  - "tests/unit/offload/transport/test_duckdb_engine.py:1-160"
files:
  - src/goe/offload/transport/duckdb/engine.py
  - src/goe/offload/transport/duckdb/parquet_writer.py
  - src/goe/offload/transport/duckdb/oracle_pushdown.py
tests:
  - tests/unit/offload/transport/test_duckdb_engine.py
  - tests/unit/offload/transport/test_parquet_writer.py
  - tests/unit/offload/transport/test_oracle_pushdown.py
estimated_loc: 190
plan_revision: 1
plan_commit: "930a484"
state_revision: 1
claimed_by: null
claimed_at: null
commit: f7726ae
created_at: "2026-12-02T18:25:00Z"
updated_at: "2026-12-02T18:25:00Z"
sources:
  - id: duckdb-engine
    resource: "repo:src/goe/offload/transport/duckdb/engine.py::DuckDBEngine"
    title: "DuckDB 2.0 Session and Cloud Secret Engine"
  - id: parquet-writer
    resource: "repo:src/goe/offload/transport/duckdb/parquet_writer.py::DuckDBParqu\
      etWriter"
    title: "Multi-File DuckDB Parquet Writer"
tags:
  - duckdb
  - transport
  - dataplane
  - vertebra
---

# Migrate DuckDB Engine and Pushdown Client

## Objective & Scope Boundary

Replace PyPI `duckdb` and `sqlspec.adapters.duckdb.DuckDBConfig` across `engine.py`, `parquet_writer.py`, and `oracle_pushdown.py` with `vertebra._duckdb` (`SyncDuckDBClient`, `SyncDuckDBCursor`, `DuckDBClientError`) and `vertebra.db.adapters.duckdb` (`DuckDBConfig`, `DuckDBSecretConfig`).[^duckdb-engine][^parquet-writer] Remove the unused `self._sqlspec_config` field and property from `DuckDBEngine`.

## Bounded Read Manifest

- `src/goe/offload/transport/duckdb/engine.py:1-373`
- `src/goe/offload/transport/duckdb/parquet_writer.py:1-138`
- `src/goe/offload/transport/duckdb/oracle_pushdown.py:1-152`
- `tests/unit/offload/transport/test_duckdb_engine.py:1-160`

## Contracts & Edge Cases

- `DuckDBEngine.open` builds `DuckDBConfig(database=f":memory:goe_{self._config.execution_key}", ...)` and opens `SyncDuckDBClient`, configuring `memory_limit` (75% of `CgroupQuota.detect()`), `threads`, `temp_directory`, `parquet_metadata_cache`, and `preserve_insertion_order`.
- `CloudStorageSecretSpec` supports optional `secret_provider: SyncGcsBearerSecretProvider | None = None` alongside static `bearer_token`, `s3`/`s3a`, and `azure` secret clauses via `DuckDBSecretConfig`.
- Delete `self._sqlspec_config` and the `sqlspec_config` property on `DuckDBEngine`.
- `DuckDBEngine.cursor()` yields `SyncDuckDBCursor` and closes it in `finally`.
- Catch `DuckDBClientError` instead of `duckdb.Error` across `engine.py`, and annotate cursor/client parameters in `DuckDBParquetWriter` and `OracleExtensionTransport` with `SyncDuckDBClient` / `SyncDuckDBCursor`.

## Test Matrix

| Case | Input | Expected Output / Error |
| --- | --- | --- |
| Session open and resource clamping | `DuckDBSessionConfig(execution_key="k1", parallelism=2)` | Opens `SyncDuckDBClient` with `:memory:goe_k1` and zero `_sqlspec_config` attribute |
| Auto-refreshing GCS secret | `CloudStorageSecretSpec(scheme="gs", secret_provider=provider)` | Configures `DuckDBSecretConfig` / `TEMPORARY SECRET` with `SyncGcsBearerSecretProvider` |
| Parquet footer verification | `DuckDBParquetWriter.write_relation(cursor, sql, target_uri)` | Executes `COPY ... TO ... (FORMAT PARQUET, RETURN_FILES true)` and sums footer `num_rows` |
| Oracle SCN pushdown invariant | `OraclePushdownPlan(consistent_read=True, snapshot_scn=100)` missing `AS OF SCN` | Raises `ValueError` before query execution |

## Verification

- `GOOGLE_API_USE_CLIENT_CERTIFICATE=false uv run pytest tests/unit/offload/transport/test_duckdb_engine.py tests/unit/offload/transport/test_parquet_writer.py tests/unit/offload/transport/test_oracle_pushdown.py -q --tb=short`
- `uv run ruff check src/goe/offload/transport/duckdb/`
- `uv run mypy src/goe/offload/transport/duckdb/`

## Acceptance Criteria

- [ ] Maps to R6: `engine.py`, `parquet_writer.py`, and `oracle_pushdown.py` contain zero `import duckdb` statements and use `SyncDuckDBClient`.
- [ ] `DuckDBEngine` no longer allocates or exposes `_sqlspec_config`.
- [ ] DuckDB engine, Parquet writer, and Oracle pushdown unit tests, `ruff`, and `mypy` exit `0`.

[^duckdb-engine]: `src/goe/offload/transport/duckdb/engine.py::DuckDBEngine` — Execution-scoped DuckDB 2.0 session and secret manager.
[^parquet-writer]: `src/goe/offload/transport/duckdb/parquet_writer.py::DuckDBParquetWriter` — DuckDB Parquet `COPY` writer and footer row-count verifier.
