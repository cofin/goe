---
type: concept
title: Google Cloud Storage (GCS) & StagingStorageService Adapter
description: StagingStorageService and CloudStorageDfsAdapter over
  vertebra.storage.SyncObjectStore and ObjectStoreBackend, SyncGcpTokenCache
  authentication, atomic if_not_exists uploads, bounded list_page probes, remote
  log streaming, and OpenTelemetry spans.
status: stable
tags:
  - storage
  - gcs
  - google-cloud
  - vertebra
  - sqlspec
  - opentelemetry
generated:
  by: flow/0.30.1
  at: "2026-12-02T22:30:00Z"
verified:
  - by: agent:bb-executor
    at: "2026-12-02T22:30:00Z"
    commit: 930a484
sources:
  - id: storage-svc
    resource: repo:src/goe/filesystem/storage_service.py::StagingStorageService
    title: Unified Multi-Cloud Staging Storage Service
  - id: goe-dfs
    resource: repo:src/goe/filesystem/goe_dfs.py::CloudStorageDfsAdapter
    title: Cloud Storage DFS Adapter
  - id: gcp-creds
    resource: repo:src/goe/config/gcp_credentials.py::build_gcp_token_cache
    title: Keyless Google Cloud ADC and Token Cache Resolver
  - id: log-fh
    resource: repo:src/goe/util/goe_log_fh.py::GOELogFileHandle
    title: Object-Store Streaming Log File Handle
  - id: storage-otel
    resource: repo:src/goe/observability/storage.py::traced_storage_call
    title: OpenTelemetry Storage Call Decorator
---

# Google Cloud Storage (GCS) & `StagingStorageService` Adapter

<!-- truth: start -->
- `StagingStorageService` (`src/goe/filesystem/storage_service.py`) and `CloudStorageDfsAdapter` (`src/goe/filesystem/goe_dfs.py`) route `gs://`, `s3://`, `s3a://`, `az://`, `abfs://`, `abfss://`, `wasb://`, `wasbs://`, `oci://`, `r2://`, and `file://` staging operations through `vertebra.storage.SyncObjectStore` and `vertebra.extensions.sqlspec.storage.ObjectStoreBackend`.[^storage-svc][^goe-dfs]
- Google Cloud authentication resolves through `build_gcp_auth_options` and `build_gcp_token_cache` (`src/goe/config/gcp_credentials.py`), sharing one `SyncGcpTokenCache` across `GCSConfig`-backed `SyncObjectStore` instances, `GOELogFileHandle`, and `SyncGcsBearerSecretProvider` for DuckDB `httpfs` secrets.[^gcp-creds][^log-fh]
- `StagingStorageService` enforces create-only uploads with `if_not_exists=True` (`put` up to `STREAMING_UPLOAD_THRESHOLD_BYTES = 8 MiB` and `open_writer` above 8 MiB, catching `PreconditionError`), probes prefixes in `stat_uri` with `list_page(..., limit=2)`, and deletes prefixes in chunks of `DELETE_BATCH_LIMIT = 1000`.[^storage-svc]
- `GOELogFileHandle` (`src/goe/util/goe_log_fh.py`) streams remote logs over `SyncObjectStore.open_writer(..., part_size=LOG_PART_SIZE_BYTES)` (8 MiB multipart buffer) and `SyncObjectStore.open_reader`.[^log-fh]
- All seven data-plane methods on `CloudStorageDfsAdapter` and `StagingStorageService` emit OpenTelemetry `CLIENT` spans via `@traced_storage_call` (`src/goe/observability/storage.py`).[^storage-otel]
<!-- truth: end -->

## Key Features

- **Classes**: `StagingStorageService` (`src/goe/filesystem/storage_service.py`) and `CloudStorageDfsAdapter(GOEDfs)` (`src/goe/filesystem/goe_dfs.py`), instantiated via `get_dfs_from_options()` (`src/goe/filesystem/goe_dfs_factory.py`).[^storage-svc][^goe-dfs]
- **Driver / Library**: `vertebra.storage` (`SyncObjectStore`, `GCSConfig`, `S3Config`, `AzureConfig`, `OCIConfig`, `R2Config`, `LocalConfig`, `SyncGcpTokenCache`, `SyncGcsBearerSecretProvider`, `PreconditionError`) and `vertebra.extensions.sqlspec.storage` (`ObjectStoreBackend`, `ObjectStoreRegistry`).
- **Scheme**: `gs://<bucket>/<prefix>/<dataset>/<load_table>/part*`.
- **Google Cloud Authentication (`src/goe/config/gcp_credentials.py`)**:
  1. `build_gcp_auth_options(connection_options, scopes=...)` resolves `google_cloud_project`, `bigquery_dataset_project`, `google_cloud_quota_project`, `google_impersonate_service_account` (`GOOGLE_IMPERSONATE_SERVICE_ACCOUNT`), and `google_application_credentials` with ambient ADC enabled (`allow_ambient_adc="true"`).
  2. `build_gcp_token_cache(connection_options, scopes=...)` memoizes a process-wide `SyncGcpTokenCache` keyed by resolved auth options and scopes, passed into `SyncObjectStore.from_config(GCSConfig(...), token_cache=token_cache)` and `ObjectStoreBackend(uri, token_cache=token_cache)`.[^gcp-creds]
  3. DuckDB 2.0 `httpfs` staging wraps `SyncGcpTokenCache` in `SyncGcsBearerSecretProvider` (`src/goe/offload/transport/duckdb/engine.py`, `src/goe/offload/transport/duckdb_transport.py`) to supply fresh bearer tokens for temporary `gcs` secrets.
  4. `resolve_gcp_credentials(config)` provides `google-auth` credentials for REST control-plane clients (`google-cloud-bigquery` and `google-cloud-kms`), and Dataproc transport passes `resolve_gcloud_impersonation_principal(config)` when impersonating a service account.
- **Remote Log Streaming (`src/goe/util/goe_log_fh.py`)**:
  - `GOELogFileHandle` supports `gs://`, `s3://`, `az://`, `oci://`, and `r2://` URIs via `SyncObjectStore`, passing `token_cache=build_gcp_token_cache()` for `gs://`.
  - Writable handles open `SyncObjectStore.open_writer(object_key, part_size=LOG_PART_SIZE_BYTES)` (8 MiB buffer) wrapped in `io.TextIOWrapper`; read-only handles open `SyncObjectStore.open_reader(object_key)`. Optional `.jsonl` sidecar files reuse the same streaming writer.[^log-fh]
- **Atomic Upload Preconditions (`if_not_exists`)**:
  - `upload_file()` / `copy_from_local()` calls `SyncObjectStore.put_file()` when `overwrite=True`. When `overwrite=False`, files up to `STREAMING_UPLOAD_THRESHOLD_BYTES` (8 MiB) call `put(..., if_not_exists=True)` and larger files stream through `open_writer(..., if_not_exists=True)`.
  - `write_bytes()` / `write()` calls `put(..., if_not_exists=not overwrite)`. `PreconditionError` and `FileExistsError` translate into `GOEDfsException`.
- **Bounded `stat_uri` (`limit=2`)**:
  - `StagingStorageService._stat_uri_impl()` probes exact objects with `SyncObjectStore.head(key)` and falls back to `list_page(prefix, limit=2)` to detect virtual directory prefixes in `O(1)` time without paginating entire buckets.
- **Chunked Batch Deletions (`DELETE_BATCH_LIMIT = 1000`)**:
  - `delete_prefix()` / `delete()` paginates matching keys through `list_page(..., limit=DELETE_BATCH_LIMIT)` and removes objects in chunks of at most `DELETE_BATCH_LIMIT = 1000` via `delete_many` (falling back to per-key `delete`).

## OpenTelemetry Storage Spans (`src/goe/observability/storage.py`)

All seven data-plane methods on `CloudStorageDfsAdapter` (`copy_from_local`, `copy_to_local`, `delete`, `list_dir`, `read`, `stat`, `write`) and `StagingStorageService` (`upload_file`, `download_file`, `delete_prefix`, `list_prefix`, `read_bytes`, `stat_uri`, `write_bytes`) are decorated with `@traced_storage_call("<operation>", "<uri_param>")`.[^storage-otel]

[^storage-svc]: `src/goe/filesystem/storage_service.py::StagingStorageService` — Unified multi-cloud staging storage service over `vertebra.storage.SyncObjectStore`.
[^goe-dfs]: `src/goe/filesystem/goe_dfs.py::CloudStorageDfsAdapter` — `GOEDfs` adapter wrapping `StagingStorageService`.
[^gcp-creds]: `src/goe/config/gcp_credentials.py::build_gcp_token_cache` — Keyless Google Cloud ADC and shared `SyncGcpTokenCache` resolver.
[^log-fh]: `src/goe/util/goe_log_fh.py::GOELogFileHandle` — Object-store streaming log file handle over `SyncObjectStore.open_writer`.
[^storage-otel]: `src/goe/observability/storage.py::traced_storage_call` — OpenTelemetry span decorator for storage operations.
