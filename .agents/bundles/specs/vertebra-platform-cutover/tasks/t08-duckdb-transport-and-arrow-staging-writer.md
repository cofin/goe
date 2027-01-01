---
type: Task
id: "vertebra-platform-cutover:t08"
chapter_id: null
title: "Stream Arrow Batches into DuckDB Parquet"
description: "Migrate duckdb_transport.py, duckdb_availability.py, and
  ArrowParquetStagingWriter onto SyncDuckDBClient.load_from_arrow with
  empty-batch table creation and cleanup."
worksheet_format: compact
status: stable
state: completed
priority: P1
verification_strategy: behavior_tdd
depends_on:
  - "vertebra-platform-cutover:t03"
  - "vertebra-platform-cutover:t07"
read_set:
  - "src/goe/offload/transport/duckdb_transport.py:1-290"
  - "src/goe/offload/transport/duckdb_availability.py:1-104"
  - "src/goe/offload/staging/arrow_writers.py:1-140"
  - "tests/unit/offload/staging/test_arrow_writers.py:1-150"
files:
  - src/goe/offload/transport/duckdb_transport.py
  - src/goe/offload/transport/duckdb_availability.py
  - src/goe/offload/staging/arrow_writers.py
tests:
  - tests/unit/offload/transport/test_duckdb_transport.py
  - tests/unit/offload/transport/test_duckdb_availability.py
  - tests/unit/offload/staging/test_arrow_writers.py
estimated_loc: 185
plan_revision: 1
plan_commit: "930a484"
state_revision: 1
claimed_by: null
claimed_at: null
commit: f7726ae
created_at: "2026-12-02T18:25:00Z"
updated_at: "2026-12-02T18:25:00Z"
sources:
  - id: duckdb-transport
    resource: "repo:src/goe/offload/transport/duckdb_transport.py::OffloadTransport\
      DuckDB"
    title: "DuckDB Offload Transport"
  - id: arrow-writers
    resource: "repo:src/goe/offload/staging/arrow_writers.py::ArrowParquetStagingWriter"
    title: "Streaming Arrow-to-Parquet Staging Writer"
tags:
  - duckdb
  - staging
  - arrow
  - vertebra
---

# Stream Arrow Batches into DuckDB Parquet

## Objective & Scope Boundary

Migrate `OffloadTransportDuckDB` and `duckdb_availability.py` from PyPI `duckdb` onto `vertebra._duckdb` (`DuckDBClientError` and runtime version inspection) plus `SyncGcsBearerSecretProvider`.[^duckdb-transport] Refactor `ArrowParquetStagingWriter.write` to stream `pa.RecordBatchReader` batches through `SyncDuckDBClient.load_from_arrow` into a scoped DuckDB staging table before Parquet export.[^arrow-writers]

## Bounded Read Manifest

- `src/goe/offload/transport/duckdb_transport.py:1-290`
- `src/goe/offload/transport/duckdb_availability.py:1-104`
- `src/goe/offload/staging/arrow_writers.py:1-140`
- `tests/unit/offload/staging/test_arrow_writers.py:1-150`

## Contracts & Edge Cases

- In `duckdb_transport.py`, catch `DuckDBClientError` (wrapping into `OffloadTransportException`) and wire `build_gcp_token_cache` / `SyncGcsBearerSecretProvider` for automatic `gs://` OAuth2 token refresh during multi-batch exports.
- In `duckdb_availability.py`, read the installed DuckDB engine version from `vertebra._duckdb` instead of `duckdb.__version__`, enforcing `MIN_SUPPORTED_DUCKDB_VERSION`.
- In `ArrowParquetStagingWriter.write`, allocate a unique table identifier `goe_arrow_stage_<uuid4_hex>`:
  - Stream non-empty `pa.RecordBatchReader` batches via `client.load_from_arrow(table_name, reader)` (or per-batch `load_from_arrow`).
  - When `reader` yields zero batches, create an empty typed table matching `reader.schema` and `effective_columns`.
  - Run `self._writer.write_relation(cursor, f"SELECT {cast_projection} FROM {table_name}", resolved_uri)` to emit Parquet output and return `StagedFileManifest`.
  - Always execute `DROP TABLE IF EXISTS <table_name>` in `finally`, and close the engine in `finally` when `owns_engine` is `True`.

## Test Matrix

| Case | Input | Expected Output / Error |
| --- | --- | --- |
| Multi-batch Arrow Parquet write | `pa.RecordBatchReader` with 3 batches and decimal/timestamp columns | Streams via `load_from_arrow`, writes Parquet file, verifies row count, and drops staging table |
| Zero-batch Arrow reader | Empty `pa.RecordBatchReader` with typed schema | Creates empty typed DuckDB table, writes 0-row Parquet file with target schema, and drops table |
| DuckDB version eligibility | `duckdb_unavailable_reason` with version below and above `2.0.0` | Returns clear mismatch message below minimum and `None` when eligible |
| Transport error translation | `DuckDBClientError` raised during `_run_batch` | Wraps into `OffloadTransportException` and cleans up engine |

## Verification

- `GOOGLE_API_USE_CLIENT_CERTIFICATE=false uv run pytest tests/unit/offload/transport/test_duckdb_transport.py tests/unit/offload/transport/test_duckdb_availability.py tests/unit/offload/staging/test_arrow_writers.py -q --tb=short`
- `uv run ruff check src/goe/offload/transport/duckdb_transport.py src/goe/offload/transport/duckdb_availability.py src/goe/offload/staging/arrow_writers.py`
- `uv run mypy src/goe/offload/transport/duckdb_transport.py src/goe/offload/transport/duckdb_availability.py src/goe/offload/staging/arrow_writers.py`

## Acceptance Criteria

- [ ] Maps to R6: `duckdb_transport.py`, `duckdb_availability.py`, and `arrow_writers.py` use `vertebra._duckdb` with zero `import duckdb` statements.
- [ ] `ArrowParquetStagingWriter.write` handles both multi-batch and 0-batch readers via `load_from_arrow` and drops the staging table in `finally`.
- [ ] Transport, availability, and staging writer unit tests, `ruff`, and `mypy` exit `0`.

[^duckdb-transport]: `src/goe/offload/transport/duckdb_transport.py::OffloadTransportDuckDB` — Shared-engine DuckDB offload transport implementation.
[^arrow-writers]: `src/goe/offload/staging/arrow_writers.py::ArrowParquetStagingWriter` — Streaming Arrow-to-Parquet staging writer.
