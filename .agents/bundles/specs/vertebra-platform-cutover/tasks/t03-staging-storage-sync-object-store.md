---
type: Task
id: "vertebra-platform-cutover:t03"
chapter_id: null
title: "Migrate StagingStorageService to SyncObjectStore"
description: "Replace boto3, google-cloud-storage, and azure-storage-blob in
  StagingStorageService with vertebra.storage.SyncObjectStore and
  ObjectStoreBackend across all cloud and local schemes."
worksheet_format: compact
status: stable
state: completed
priority: P1
verification_strategy: behavior_tdd
depends_on:
  - "vertebra-platform-cutover:t02"
read_set:
  - "src/goe/filesystem/storage_service.py:1-490"
  - "src/goe/filesystem/storage_service.py:491-1167"
  - "tests/unit/filesystem/test_storage_service.py:1-160"
  - "tests/unit/filesystem/test_goe_gcs_preconditions.py:1-120"
files:
  - src/goe/filesystem/storage_service.py
tests:
  - tests/unit/filesystem/test_storage_service.py
  - tests/unit/filesystem/test_goe_gcs.py
  - tests/unit/filesystem/test_goe_gcs_preconditions.py
estimated_loc: 240
plan_revision: 1
plan_commit: "930a484"
state_revision: 1
claimed_by: null
claimed_at: null
commit: f7726ae
created_at: "2026-12-02T18:25:00Z"
updated_at: "2026-12-02T18:25:00Z"
sources:
  - id: storage-service
    resource: "repo:src/goe/filesystem/storage_service.py::StagingStorageService"
    title: "Multicloud Staging Storage Service"
tags:
  - storage
  - filesystem
  - multicloud
  - vertebra
---

# Migrate StagingStorageService to SyncObjectStore

## Objective & Scope Boundary

Replace `boto3`, `botocore`, `google.cloud.storage`, `google.api_core`, and `azure.storage.blob` in `src/goe/filesystem/storage_service.py` with `vertebra.storage.SyncObjectStore` (`GCSConfig`, `S3Config`, `AzureConfig`, `OCIConfig`, `R2Config`, `LocalConfig`) and `vertebra.extensions.sqlspec.storage.ObjectStoreBackend`.[^storage-service] Preserve all `StagingStorageService` public methods, `StorageObjectStat` shapes, `@traced_storage_call` spans, and conditional overwrite preconditions.

## Bounded Read Manifest

- `src/goe/filesystem/storage_service.py:1-490`
- `src/goe/filesystem/storage_service.py:491-1167`
- `tests/unit/filesystem/test_storage_service.py:1-160`
- `tests/unit/filesystem/test_goe_gcs_preconditions.py:1-120`

## Contracts & Edge Cases

- Support `gs://`, `s3://`, `s3a://`, `az://`, `abfs://`, `abfss://`, `wasb://`, `wasbs://`, `adl://`, `oci://` (`OFFLOAD_FS_SCHEME_OCI = "oci"`), `r2://` (`OFFLOAD_FS_SCHEME_R2 = "r2"`), and `file://` in `uri_component_split` and `StagingStorageService`.
- Route `upload_file`, `download_file`, `read_bytes`, `write_bytes`, `stat_uri`, `list_prefix`, `delete_prefix`, and `container_exists` through `SyncObjectStore` (`put`, `get`, `put_file`, `get_file`, `head`, `exists`, `list`, `delete`, and 1,000-key chunked `delete_many`).
- Enforce `overwrite=False` conditional writes (`if_not_exists=True` on `put` / `put_file`), raising `GOEDfsException("Cannot copy file over existing file: ...")` on conflict.
- Distinguish `DFS_TYPE_FILE` from `DFS_TYPE_DIRECTORY` in `stat_uri` using `head(key)` followed by bounded prefix `list(prefix=..., max_keys=2)` when the exact object key is absent.
- Honor `dry_run=True` (log intent and skip mutating `put`/`put_file`/`delete`/`delete_many` calls), `do_not_connect=True`, and `backend_overrides` / `backend_store` injection for unit tests.

## Test Matrix

| Case | Input | Expected Output / Error |
| --- | --- | --- |
| Multicloud URI parsing | `gs://`, `s3a://`, `abfss://container@acct.dfs.core.windows.net/p`, `oci://`, `r2://`, `ftp://` | Normalizes container/path on supported schemes; raises `GOEDfsException` on `ftp://` |
| Conditional upload (`overwrite=False`) | Target key already exists in `SyncObjectStore` | Raises `GOEDfsException` without overwriting existing payload |
| Prefix stat and recursive batch delete | Directory prefix containing `> 1000` staged objects | `stat_uri` returns `DFS_TYPE_DIRECTORY`; `delete_prefix(..., recursive=True)` deletes in 1,000-key batches |
| Dry-run mutation | `upload_file`, `write_bytes`, `delete_prefix` with `dry_run=True` | Emits trace/log entries and performs zero store mutations |

## Verification

- `GOOGLE_API_USE_CLIENT_CERTIFICATE=false uv run pytest tests/unit/filesystem/test_storage_service.py tests/unit/filesystem/test_goe_gcs.py tests/unit/filesystem/test_goe_gcs_preconditions.py -q --tb=short`
- `uv run ruff check src/goe/filesystem/storage_service.py tests/unit/filesystem/`
- `uv run mypy src/goe/filesystem/storage_service.py`

## Acceptance Criteria

- [ ] Maps to R3: `src/goe/filesystem/storage_service.py` imports zero `boto3`, `botocore`, `google.cloud.storage`, or `azure.storage` modules.
- [ ] `SyncObjectStore` and `ObjectStoreBackend` back all supported cloud and `file://` operations including `oci://` and `r2://`.
- [ ] Filesystem unit tests, `ruff`, and `mypy` exit `0`.

[^storage-service]: `src/goe/filesystem/storage_service.py::StagingStorageService` — Unified staging storage facade for local and cloud object stores.
