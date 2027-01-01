---
type: concept
title: Azure Blob & ADLS Gen2 Storage Adapter
description: StagingStorageService Azure backend over
  vertebra.storage.SyncObjectStore and ObjectStoreBackend, Entra ID and SAS
  authentication, limit-2 stat probes, and reverse-depth ADLS Gen2 deletion.
status: stable
tags:
  - reference
  - storage
  - azure
  - adls
  - blob
  - vertebra
  - sqlspec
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
    title: Unified Multicloud Staging Storage Service
  - id: goe-dfs
    resource: repo:src/goe/filesystem/goe_dfs.py::CloudStorageDfsAdapter
    title: Cloud Storage DFS Adapter
  - id: storage-otel
    resource: repo:src/goe/observability/storage.py::traced_storage_call
    title: OpenTelemetry Storage Call Decorator
---

# Azure Blob & ADLS Gen2 Storage Adapter

<!-- truth: start -->
- `StagingStorageService` (`src/goe/filesystem/storage_service.py`) and `CloudStorageDfsAdapter` (`src/goe/filesystem/goe_dfs.py`) manage `az://`, `abfs://`, `abfss://`, `wasb://`, `wasbs://`, `adl://`, and `azure://` staging paths over `vertebra.storage.SyncObjectStore` (`AzureConfig`) and `ObjectStoreBackend`.[^storage-svc][^goe-dfs]
- Storage data-plane methods emit `@traced_storage_call` OpenTelemetry `CLIENT` spans (`src/goe/observability/storage.py`).[^storage-otel]
<!-- truth: end -->

Azure Blob and ADLS Gen2 staging storage runs through `StagingStorageService` (`src/goe/filesystem/storage_service.py`) and `CloudStorageDfsAdapter` (`src/goe/filesystem/goe_dfs.py`), backed by `vertebra.storage.SyncObjectStore`.[^storage-svc][^goe-dfs]

## Key Features

- **Classes**: `StagingStorageService` (`backend_dfs="Azure"`, `dfs_mechanism="GOEAzure"`) and `CloudStorageDfsAdapter(GOEDfs)`.[^storage-svc][^goe-dfs]
- **Storage Backend**: `vertebra.storage.SyncObjectStore` (`AzureConfig`, `PreconditionError`) and `vertebra.extensions.sqlspec.storage.ObjectStoreBackend` via `StagingStorageService.resolve_sqlspec_backend()`.
- **URI Schemes & Normalization**:
  - Accepts `az://`, `abfs://`, `abfss://`, `wasb://`, `wasbs://`, `adl://`, and `azure://` (`AZURE_STORAGE_SCHEMES`).
  - `azure_fq_container_name` formats `<container>@<account>.<domain>` (or `<account>.<domain>/<container>` for `adl://`).
  - `StagingStorageService.normalize_object_store_uri` maps all Azure staging URIs onto canonical `az://<container>/<path>` URIs for `SyncObjectStore` and `ObjectStoreBackend`.

## Authentication & Endpoint Resolution

`StagingStorageService._build_sync_store` builds `AzureConfig` from explicit arguments, configuration attributes, or environment variables:

- **Storage Account**: Resolved from the URI netloc (`@<account>.<domain>`), `offload_fs_azure_account_name`/`OFFLOAD_FS_AZURE_ACCOUNT_NAME`, `azure_storage_account`/`AZURE_STORAGE_ACCOUNT_NAME`, or `AZURE_STORAGE_ACCOUNT`.
- **Credentials**: Supports Storage Account Key (`offload_fs_azure_account_key`/`OFFLOAD_FS_AZURE_ACCOUNT_KEY`, `AZURE_STORAGE_ACCESS_KEY`, `AZURE_STORAGE_KEY`), SAS token (`azure_sas_token`/`AZURE_STORAGE_SAS_TOKEN`), or Entra ID Service Principal (`AZURE_TENANT_ID`, `AZURE_CLIENT_ID`, `AZURE_CLIENT_SECRET`).
- **Custom Endpoints**: Reads `azure_endpoint`/`AZURE_STORAGE_ENDPOINT`, or builds `https://<account><domain>` when `azure_account_domain` is not `.blob.core.windows.net` or `.dfs.core.windows.net`.

## Data-Plane Semantics & Hierarchical Namespace Deletion

- **Conditional Writes & Stat**: `write_bytes` and `upload_file` enforce create-only preconditions (`if_not_exists=True` on `put` or streaming `open_writer` above `8 MiB`), converting `PreconditionError` and `FileExistsError` to `GOEDfsException`. `stat_uri` checks `head(key)` first and falls back to `list_page(prefix, limit=2)`.
- **ADLS Gen2 Reverse-Depth Deletion**: For recursive `abfs://` and `abfss://` deletes, `_delete_prefix_impl` paginates matching keys in `DELETE_BATCH_LIMIT = 1000` pages. It sorts keys by slash depth (`item.count("/")`) in reverse order so child objects are removed before parent directories, then deletes chunks of up to `1,000` keys via `delete_many` (or `delete`).
- **OpenTelemetry Spans**: `upload_file`, `download_file`, `read_bytes`, `write_bytes`, `stat_uri`, `list_prefix`, and `delete_prefix` emit `@traced_storage_call` `CLIENT` spans (`src/goe/observability/storage.py`).[^storage-otel]

[^storage-svc]: `src/goe/filesystem/storage_service.py::StagingStorageService` — Unified multicloud staging storage service backed by `vertebra.storage.SyncObjectStore`.
[^goe-dfs]: `src/goe/filesystem/goe_dfs.py::CloudStorageDfsAdapter` — `GOEDfs` adapter delegating cloud staging operations to `StagingStorageService`.
[^storage-otel]: `src/goe/observability/storage.py::traced_storage_call` — OpenTelemetry `CLIENT` span decorator for storage operations.
