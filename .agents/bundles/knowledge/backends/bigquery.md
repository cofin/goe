---
type: concept
title: Google Cloud BigQuery Backend Adapter
description: BigQuery REST control plane via google-cloud-bigquery and
  google-cloud-kms, SyncBigQueryClient Arrow ingest and VTBARROW reads,
  CachedBackendCatalog, and OpenTelemetry spans/metrics.
status: stable
tags:
  - backends
  - bigquery
  - gcp
  - data-warehouse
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
  - id: bq-api
    resource: repo:src/goe/offload/bigquery/bigquery_backend_api.py::BackendBigQueryApi
    title: BigQuery Backend API Adapter
  - id: bq-table
    resource: repo:src/goe/offload/bigquery/bigquery_backend_table.py::BackendBigQueryTable
    title: BigQuery Backend Table Adapter
  - id: bq-ingest
    resource: repo:src/goe/offload/bigquery/ingest_strategy.py::StorageWriteStreamStrategy
    title: BigQuery Data Ingestion Strategies
  - id: gcp-creds
    resource: repo:src/goe/config/gcp_credentials.py::build_gcp_auth_options
    title: Unified GCP ADC, Token Cache, and Impersonation Resolver
---

# Google Cloud BigQuery Backend Adapter

<!-- truth: start -->
- `BackendBigQueryApi` (`src/goe/offload/bigquery/bigquery_backend_api.py`) combines `google-cloud-bigquery` (`bigquery.Client`) and `google-cloud-kms` (`kms.KeyManagementServiceClient`) for REST DDL, metadata, query jobs, GCS load jobs, and KMS CMEK control-plane operations with a lazily initialized `vertebra._bigquery.SyncBigQueryClient` for high-throughput Arrow reads and writes.[^bq-api][^gcp-creds]
- `BackendBigQueryTable` (`src/goe/offload/bigquery/bigquery_backend_table.py`) generates DDL through `DialectSqlEngine` (`src/goe/offload/sql_ast/dialect_engine.py`), loads GCS staging tables via `GcsLoadJobStrategy` (`BIGQUERY_LOAD_TABLE_MODE=NATIVE`) or external staging tables (`EXTERNAL`), and dispatches direct target loads through `select_bigquery_ingest_strategy` (`src/goe/offload/bigquery/ingest_strategy.py`).[^bq-table][^bq-ingest]
- `DirectArrowUploadStrategy` and `StorageWriteStreamStrategy` serialize PyArrow `Table`, `RecordBatchReader`, or `RecordBatch` inputs to Arrow IPC streams and commit them atomically via `SyncBigQueryClient.append_arrow(request.table_path, ipc_bytes, mode="pending")`.[^bq-ingest]
- `BackendBigQueryApi.read_table_arrow()` streams BigQuery table rows over `VTBARROW` shared memory via `SyncBigQueryClient.read_table_arrow`, returning a `pyarrow.RecordBatchReader` and releasing the underlying Rust `ArrowCursor`.[^bq-api]
- Partition inspection queries parameterized GoogleSQL `INFORMATION_SCHEMA.PARTITIONS` (`@table_name`), and every `QueryJobConfig`, `LoadJobConfig`, and `SyncBigQueryClient` attaches sanitized `goe_*` job labels (`goe_version`, `goe_execution_id`, `goe_command`, `goe_step`, `goe_trace_id`) with OpenTelemetry spans and metrics (`src/goe/observability/bigquery.py`).
<!-- truth: end -->

## Key Modules

- **`BackendBigQueryApi` (`src/goe/offload/bigquery/bigquery_backend_api.py`)**:
  - Exposes `BackendCapabilities.for_bigquery()`, caches table handles and column schemas in `CachedBackendCatalog` (including `warm_schema(db_name)` over `INFORMATION_SCHEMA.TABLES` and `INFORMATION_SCHEMA.COLUMNS`), and runs REST queries through `query_and_wait` or `query`.
  - Lazily builds a shared `vertebra._bigquery.SyncBigQueryClient` (`_get_storage_client()`) bound to `build_gcp_token_cache()` and `build_gcp_auth_options()`, sharing job labels and closing both clients in `close()`.
  - Exposes `execute_ingest(request, strategy=None, *, ingest_mode="AUTO", write_client=None)` and `read_table_arrow(db_name, table_name, *, columns=None, row_restriction=None)` for Arrow data-plane writes and `VTBARROW` shared-memory table reads.[^bq-api]
- **`BackendBigQueryTable` (`src/goe/offload/bigquery/bigquery_backend_table.py`)**:
  - Coordinates target table DDL via `DialectSqlEngine` (`get_dialect_engine("bigquery")`), evaluates direct-load eligibility in `can_ingest_direct_to_target()`, runs `ingest_direct_to_final_table()` with `WRITE_APPEND`, or stages GCS files through `_create_load_table()` (`BIGQUERY_LOAD_TABLE_MODE=NATIVE` via `GcsLoadJobStrategy` or `EXTERNAL` via `CREATE EXTERNAL TABLE`) followed by `validate_type_conversions()` and `load_final_table()`.[^bq-table]
- **`BigQueryIngestStrategyProtocol` (`src/goe/offload/bigquery/ingest_strategy.py`)**:
  - `select_bigquery_ingest_strategy()` resolves `BigQueryIngestMode` (`AUTO`, `GCS_LOAD_JOB`, `DIRECT_ARROW`, `STORAGE_WRITE`), choosing `DirectArrowUploadStrategy` in `AUTO` mode when an Arrow source is present and `payload_bytes < 10 MiB` (`DIRECT_ARROW_UPLOAD_THRESHOLD_BYTES`), and `GcsLoadJobStrategy` otherwise.
  - `GcsLoadJobStrategy` (`GCS_LOAD_JOB`): Loads staged GCS Parquet or Avro URIs through REST `bigquery.Client.load_table_from_uri()` using `build_staging_load_job_config()`.
  - `DirectArrowUploadStrategy` (`DIRECT_ARROW`): Streams in-memory PyArrow `Table`, `RecordBatchReader`, or `RecordBatch` payloads via `SyncBigQueryClient.append_arrow(request.table_path, ipc_bytes, mode="pending")`, flattening dictionary-encoded columns and splitting oversized batches below the 9 MiB Storage Write gRPC frame limit.
  - `StorageWriteStreamStrategy` (`STORAGE_WRITE`): Streams Arrow IPC batches through `SyncBigQueryClient.append_arrow(request.table_path, ipc_bytes, mode="pending")` for atomic `PENDING` stream finalization and commit, recording stream row/byte telemetry via `record_bigquery_stream_metadata()`. Both Arrow strategies wrap `vertebra._vertebra.BigQueryError` in `BackendApiException`.[^bq-ingest]
- **`build_staging_load_job_config` (`src/goe/offload/bigquery/bigquery_load_job.py`)**: Builds `bigquery.LoadJobConfig` for GCS Parquet (`DecimalTargetTypes` `[NUMERIC, BIGNUMERIC, STRING]`) and Avro loads with configurable `write_disposition`, optional KMS CMEK `EncryptionConfiguration`, and sanitized `job_labels`.
- **`src/goe/observability/bigquery.py`**: Provides `traced_bigquery_job` (`goe.backend.bigquery.<operation>` for `query`, `ddl_dml`, `load`, `direct_arrow_load`, `storage_write`, and `storage_read`), `bigquery_trace_labels`, `merge_trace_labels`, `record_bigquery_job_metadata`, and `record_bigquery_stream_metadata`.

## Connection, Lifecycle & Security

- **Unified Keyless ADC, Token Cache & Impersonation (`src/goe/config/gcp_credentials.py`)**:
  - REST clients (`bigquery.Client` and `kms.KeyManagementServiceClient`) obtain credentials from `resolve_gcp_credentials(self._connection_options)`.
  - `SyncBigQueryClient` binds to `build_gcp_auth_options()` and process-wide `build_gcp_token_cache()` (`vertebra.storage.SyncGcpTokenCache`), passing `allow_ambient_adc`, optional `GOOGLE_APPLICATION_CREDENTIALS`, `GOOGLE_IMPERSONATE_SERVICE_ACCOUNT`, `GOOGLE_CLOUD_QUOTA_PROJECT`, and resolved project bindings.[^gcp-creds]
  - Job billing project precedence resolves `GOOGLE_CLOUD_PROJECT`, then the ADC default project, then `BIGQUERY_DATASET_PROJECT`, while dataset and table DDL identifiers stay scoped to `BIGQUERY_DATASET_PROJECT`.
- **Client Metadata & Cleanup**: `bigquery.Client` sets `ClientInfo(user_agent=f"goe/{GOE_VERSION}")` and UTC session normalization (`bigquery.ConnectionProperty("time_zone", "UTC")`). `BackendBigQueryApi.close()` closes both `_storage_client` and `_client` once across context-manager exit or repeated calls.
- **Encryption (CMEK)**: Google Cloud KMS customer-managed keys (`google-cloud-kms`) apply across dataset creation (`default_kms_key_name`), table DDL (`OPTIONS (kms_key_name=...)`), GCS load jobs, and query jobs.

## Table Design, Metadata & Query Execution

- **Partitioning & Clustering (`DialectSqlEngine`)**:
  - Date and timestamp partitioning emits `PARTITION BY col` or `PARTITION BY DATE_TRUNC`/`DATETIME_TRUNC`/`TIMESTAMP_TRUNC(col, DAY|MONTH|YEAR)`.
  - Integer range partitioning emits `PARTITION BY RANGE_BUCKET(col, GENERATE_ARRAY(start, end, interval))` for `INT64`.
  - Clustering emits `CLUSTER BY col1, col2, ...` with up to 4 clustering columns.
- **GoogleSQL `INFORMATION_SCHEMA.PARTITIONS`**:
  - `get_table_partition_count()` and `get_table_partitions()` query `project.dataset.INFORMATION_SCHEMA.PARTITIONS` with parameterized `@table_name` (`WHERE table_name = @table_name AND partition_id IS NOT NULL`), using `DISTINCT partition_id` to count and enumerate partitions consistently.
- **REST Query Fast Path & Storage Reads**:
  - `_execute_query_fetch_x()` runs `client.query_and_wait(sql, job_config=job_config, max_results=...)` by default, switching to `client.query(sql, job_config=job_config)` when query profiling (`profile`) or destination CMEK verification is requested.
  - `read_table_arrow()` reads columns directly from BigQuery Storage Read over `VTBARROW` shared memory via `SyncBigQueryClient.read_table_arrow()`, applying optional `selected_fields` projection and `row_restriction` pushdown filters and releasing `ArrowCursor` after constructing `pyarrow.RecordBatchReader.from_stream(...)`.

[^bq-api]: `src/goe/offload/bigquery/bigquery_backend_api.py::BackendBigQueryApi` — BigQuery REST/Storage client, catalog cache, query execution, and `VTBARROW` Arrow reads.
[^bq-table]: `src/goe/offload/bigquery/bigquery_backend_table.py::BackendBigQueryTable` — BigQuery target table DDL, staging, and direct ingestion orchestration.
[^bq-ingest]: `src/goe/offload/bigquery/ingest_strategy.py::StorageWriteStreamStrategy` — BigQuery GCS load job, direct Arrow upload, and Storage Write API strategies.
[^gcp-creds]: `src/goe/config/gcp_credentials.py::build_gcp_auth_options` — Unified GCP ADC, `SyncGcpTokenCache`, and service account impersonation resolver.
