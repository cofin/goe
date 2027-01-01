---
type: Task
id: "vertebra-platform-cutover:t29"
chapter_id: null
title: "Sync S3, Azure Blob, and Staging Docs"
description: "Update storage/s3.md, storage/azure-blob.md, and
  transport/staging-serialization.md for vertebra.storage.SyncObjectStore,
  oci:// and r2:// support, and ArrowParquetStagingWriter.load_from_arrow."
worksheet_format: compact
status: stable
state: completed
priority: P2
verification_strategy: documentation_validation
depends_on:
  - "vertebra-platform-cutover:t21"
  - "vertebra-platform-cutover:t23"
read_set:
  - ".agents/bundles/knowledge/storage/s3.md:1-80"
  - ".agents/bundles/knowledge/storage/azure-blob.md:1-80"
  - ".agents/bundles/knowledge/storage/hdfs.md:1-50"
  - ".agents/bundles/knowledge/transport/staging-serialization.md:1-110"
files:
  - .agents/bundles/knowledge/storage/s3.md
  - .agents/bundles/knowledge/storage/azure-blob.md
  - .agents/bundles/knowledge/storage/hdfs.md
  - .agents/bundles/knowledge/transport/staging-serialization.md
tests: []
estimated_loc: 120
plan_revision: 1
plan_commit: "930a484"
state_revision: 1
claimed_by: null
claimed_at: null
commit: null
created_at: "2026-12-02T18:25:00Z"
updated_at: "2026-12-02T18:25:00Z"
sources:
  - id: storage-service
    resource: "repo:src/goe/filesystem/storage_service.py::StagingStorageService"
    title: "Multicloud Staging Storage Service"
  - id: arrow-writers
    resource: "repo:src/goe/offload/staging/arrow_writers.py::ArrowParquetStagingWriter"
    title: "Streaming Arrow-to-Parquet Staging Writer"
tags:
  - docs
  - okf
  - storage
  - staging
---

# Sync S3, Azure Blob, and Staging Docs

## Objective & Scope Boundary

Update `.agents/bundles/knowledge/storage/s3.md`, `.agents/bundles/knowledge/storage/azure-blob.md`, and `.agents/bundles/knowledge/transport/staging-serialization.md` in present tense to document `vertebra.storage.SyncObjectStore` (`S3Config`, `R2Config`, `OCIConfig`, `AzureConfig`), `VTBARROW` `query_arrow` extraction, and `ArrowParquetStagingWriter.write` streaming via `SyncDuckDBClient.load_from_arrow`.[^storage-service][^arrow-writers]

## Bounded Read Manifest

- `.agents/bundles/knowledge/storage/s3.md:1-80`
- `.agents/bundles/knowledge/storage/azure-blob.md:1-80`
- `.agents/bundles/knowledge/transport/staging-serialization.md:1-110`

## Contracts & Edge Cases

- Remove `boto3`, `botocore`, and `azure-storage-blob` references from `storage/s3.md` and `storage/azure-blob.md`, documenting `SyncObjectStore` (`s3://`, `s3a://`, `r2://`, `oci://`, `az://`, `abfs://`, `abfss://`, `wasb://`, `wasbs://`) and `ObjectStoreBackend`.
- Update `transport/staging-serialization.md` to describe `OracleArrowStreamExtractor` (`VTBARROW` `query_arrow` primary path + `fetch_df_batches` fallback) and `ArrowParquetStagingWriter` (`SyncDuckDBClient.load_from_arrow` into scoped staging table + 0-batch empty typed table + `DROP TABLE` cleanup).
- In `storage/hdfs.md`, update the HDFS provenance source to `src/goe/filesystem/hdfs_client.py::HdfsClient`.

## Test Matrix

| Case | Input | Expected Output / Error |
| --- | --- | --- |
| OKF doc audit | `bb docs audit .agents/bundles/knowledge/storage/s3.md .agents/bundles/knowledge/storage/azure-blob.md .agents/bundles/knowledge/storage/hdfs.md .agents/bundles/knowledge/transport/staging-serialization.md` | Zero errors across all four chapters |
| Prose lint | `bb design check .agents/bundles/knowledge/storage/s3.md .agents/bundles/knowledge/storage/azure-blob.md .agents/bundles/knowledge/storage/hdfs.md .agents/bundles/knowledge/transport/staging-serialization.md` | Exits `0` |

## Verification

- `bb docs audit .agents/bundles/knowledge/storage/s3.md .agents/bundles/knowledge/storage/azure-blob.md .agents/bundles/knowledge/storage/hdfs.md .agents/bundles/knowledge/transport/staging-serialization.md`
- `bb design check .agents/bundles/knowledge/storage/s3.md .agents/bundles/knowledge/storage/azure-blob.md .agents/bundles/knowledge/storage/hdfs.md .agents/bundles/knowledge/transport/staging-serialization.md`

## Acceptance Criteria

- [ ] Maps to R14: `storage/{s3,azure-blob,hdfs}.md` and `transport/staging-serialization.md` reflect `SyncObjectStore`, `HdfsClient`, and `load_from_arrow` staging in present tense.
- [ ] `bb docs audit` and `bb design check` exit `0`.

[^storage-service]: `src/goe/filesystem/storage_service.py::StagingStorageService` — Unified multicloud staging storage service.
[^arrow-writers]: `src/goe/offload/staging/arrow_writers.py::ArrowParquetStagingWriter` — Streaming Arrow-to-Parquet staging writer.
