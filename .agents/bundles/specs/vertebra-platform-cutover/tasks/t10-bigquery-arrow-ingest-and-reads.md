---
type: Task
id: "vertebra-platform-cutover:t10"
chapter_id: null
title: "Route BigQuery Arrow Ingest Through SyncBigQueryClient"
description: "Replace google-cloud-bigquery-storage and row protobuf builders in
  BigQuery ingest strategies with
  vertebra._bigquery.SyncBigQueryClient.append_arrow and expose read_table_arrow
  on BackendBigQueryApi."
worksheet_format: compact
status: stable
state: completed
priority: P1
verification_strategy: behavior_tdd
depends_on:
  - "vertebra-platform-cutover:t03"
read_set:
  - "src/goe/offload/bigquery/ingest_strategy.py:1-390"
  - "src/goe/offload/bigquery/bigquery_backend_api.py:113-175"
  - "src/goe/offload/bigquery/bigquery_backend_api.py:1545-1635"
  - "tests/unit/offload/bigquery/test_ingest_strategy.py:1-180"
  - "tests/unit/offload/bigquery/test_bigquery_backend_api.py:1-160"
files:
  - src/goe/offload/bigquery/ingest_strategy.py
  - src/goe/offload/bigquery/bigquery_backend_api.py
tests:
  - tests/unit/offload/bigquery/test_ingest_strategy.py
  - tests/unit/offload/bigquery/test_bigquery_backend_api.py
estimated_loc: 210
plan_revision: 1
plan_commit: "930a484"
state_revision: 1
claimed_by: null
claimed_at: null
commit: f7726ae
created_at: "2026-12-02T18:25:00Z"
updated_at: "2026-12-02T18:25:00Z"
sources:
  - id: bq-ingest
    resource: "repo:src/goe/offload/bigquery/ingest_strategy.py::StorageWriteStream\
      Strategy"
    title: "BigQuery Data Ingestion Strategies"
  - id: bq-api
    resource: "repo:src/goe/offload/bigquery/bigquery_backend_api.py::BackendBigQueryApi"
    title: "Google BigQuery Backend API"
tags:
  - bigquery
  - arrow
  - dataplane
  - vertebra
---

# Route BigQuery Arrow Ingest Through SyncBigQueryClient

## Objective & Scope Boundary

Replace `google.cloud.bigquery_storage_v1` imports and Python protobuf row construction in `DirectArrowUploadStrategy` and `StorageWriteStreamStrategy` (`src/goe/offload/bigquery/ingest_strategy.py`) with `vertebra._bigquery.SyncBigQueryClient.append_arrow(..., mode="pending")`.[^bq-ingest] Expose `read_table_arrow` on `BackendBigQueryApi` (`src/goe/offload/bigquery/bigquery_backend_api.py`) over `VTBARROW` shared memory while keeping `google-cloud-bigquery` and `google-cloud-kms` for REST control-plane metadata.[^bq-api]

## Bounded Read Manifest

- `src/goe/offload/bigquery/ingest_strategy.py:1-390`
- `src/goe/offload/bigquery/bigquery_backend_api.py:113-175`
- `src/goe/offload/bigquery/bigquery_backend_api.py:1545-1635`
- `tests/unit/offload/bigquery/test_ingest_strategy.py:1-180`
- `tests/unit/offload/bigquery/test_bigquery_backend_api.py:1-160`

## Contracts & Edge Cases

- Remove `_bq_storage`, `_bq_storage_types`, and `_build_append_requests` from `src/goe/offload/bigquery/ingest_strategy.py`.
- Both `DirectArrowUploadStrategy.execute` and `StorageWriteStreamStrategy.execute` accept `pa.Table`, `pa.RecordBatchReader`, or `pa.RecordBatch` in `request.arrow_source` (raising `BackendApiException` when `None` or unsupported), honor `request.dry_run`, and stream Arrow IPC batches through `write_client.append_arrow(project=request.project, dataset=request.dataset, table=request.table, source=..., mode="pending", write_disposition=request.write_disposition)` inside `traced_bigquery_job` + `record_bigquery_stream_metadata`.
- Keep `GcsLoadJobStrategy` on `bq_client.load_table_from_uri` for `>= 10 MiB` staged `gs://` Parquet/Avro files and CMEK load jobs.
- On `BackendBigQueryApi`, lazily initialize `SyncBigQueryClient` using `build_gcp_token_cache(self._connection_options)` when `not do_not_connect`, pass it as `write_client` in `execute_ingest`, close it in `close()`, and expose `read_table_arrow(self, db_name: str, table_name: str, *, columns: Sequence[str] | None = None, row_restriction: str | None = None) -> pa.RecordBatchReader` delegating to `SyncBigQueryClient.read_table_arrow`.

## Test Matrix

| Case | Input | Expected Output / Error |
| --- | --- | --- |
| `StorageWriteStreamStrategy` pending commit | `BigQueryLoadRequest` with `pa.RecordBatchReader` | Calls `SyncBigQueryClient.append_arrow(..., mode="pending")` and returns `BigQueryLoadResult` with row/byte counts and stream name |
| `DirectArrowUploadStrategy` `< 10 MiB` upload | `BigQueryLoadRequest` with `pa.Table` | Streams via `SyncBigQueryClient.append_arrow(..., mode="pending")` without GCS round-trip |
| Dry-run and `None` `arrow_source` | `dry_run=True` vs `arrow_source=None` | `dry_run=True` returns command log with zero network calls; `arrow_source=None` raises `BackendApiException` |
| `BackendBigQueryApi.read_table_arrow` | `columns=["ID", "AMOUNT"]`, `row_restriction="ID > 10"` | Delegates to `SyncBigQueryClient.read_table_arrow` and returns `pa.RecordBatchReader` |

## Verification

- `GOOGLE_API_USE_CLIENT_CERTIFICATE=false uv run pytest tests/unit/offload/bigquery/test_ingest_strategy.py tests/unit/offload/bigquery/test_bigquery_backend_api.py -q --tb=short`
- `uv run ruff check src/goe/offload/bigquery/ingest_strategy.py src/goe/offload/bigquery/bigquery_backend_api.py`
- `uv run mypy src/goe/offload/bigquery/ingest_strategy.py src/goe/offload/bigquery/bigquery_backend_api.py`

## Acceptance Criteria

- [ ] Maps to R7: `ingest_strategy.py` contains zero `google.cloud.bigquery_storage_v1` references and routes Arrow uploads through `SyncBigQueryClient.append_arrow`.
- [ ] `BackendBigQueryApi` wires `SyncBigQueryClient` for `execute_ingest` and `read_table_arrow` while keeping REST dataset/table/CMEK clients intact.
- [ ] BigQuery ingest and backend unit tests, `ruff`, and `mypy` exit `0`.

[^bq-ingest]: `src/goe/offload/bigquery/ingest_strategy.py::StorageWriteStreamStrategy` — BigQuery Arrow and GCS load strategies.
[^bq-api]: `src/goe/offload/bigquery/bigquery_backend_api.py::BackendBigQueryApi` — BigQuery backend control-plane and data-plane adapter.
