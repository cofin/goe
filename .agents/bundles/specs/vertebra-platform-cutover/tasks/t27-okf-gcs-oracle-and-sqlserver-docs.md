---
type: Task
id: "vertebra-platform-cutover:t27"
chapter_id: null
title: "Sync GCS, Oracle, and SQL Server Docs"
description: "Update storage/gcs.md, frontends/oracle.md, and
  frontends/sqlserver.md for SyncObjectStore, SyncGcpTokenCache, pure-Rust
  Oracle TTC + PL/SQL UDTs, and pure-Rust MSSQLSyncConfig."
worksheet_format: compact
status: stable
state: completed
priority: P2
verification_strategy: documentation_validation
depends_on:
  - "vertebra-platform-cutover:t21"
  - "vertebra-platform-cutover:t23"
read_set:
  - ".agents/bundles/knowledge/storage/gcs.md:1-110"
  - ".agents/bundles/knowledge/frontends/oracle.md:1-130"
  - ".agents/bundles/knowledge/frontends/sqlserver.md:1-110"
files:
  - .agents/bundles/knowledge/storage/gcs.md
  - .agents/bundles/knowledge/frontends/oracle.md
  - .agents/bundles/knowledge/frontends/sqlserver.md
tests: []
estimated_loc: 140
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
  - id: oracle-registry
    resource: "repo:src/goe/persistence/registry.py::OracleDatabaseRegistry"
    title: "Pooled SQLSpec Oracle Database Registry"
  - id: mssql-fe
    resource: "repo:src/goe/offload/microsoft/mssql_frontend_api.py::MSSQLFrontendApi"
    title: "Microsoft SQL Server Frontend API"
tags:
  - docs
  - okf
  - frontends
  - storage
---

# Sync GCS, Oracle, and SQL Server Docs

## Objective & Scope Boundary

Update `.agents/bundles/knowledge/storage/gcs.md`, `.agents/bundles/knowledge/frontends/oracle.md`, and `.agents/bundles/knowledge/frontends/sqlserver.md` in present tense to document `SyncObjectStore` + `SyncGcpTokenCache`, default `vertebra.extensions.sqlspec.adapters.oracle` pure-Rust TTC + server-side PL/SQL UDT blocks + `VTBARROW` `query_arrow`, and pure-Rust `MSSQLSyncConfig` TDS 7.4.[^storage-service][^oracle-registry][^mssql-fe]

## Bounded Read Manifest

- `.agents/bundles/knowledge/storage/gcs.md:1-110`
- `.agents/bundles/knowledge/frontends/oracle.md:1-130`
- `.agents/bundles/knowledge/frontends/sqlserver.md:1-110`

## Contracts & Edge Cases

- In `storage/gcs.md`, replace `google-cloud-storage` client references in `StagingStorageService` and `GOELogFileHandle` with `vertebra.storage.SyncObjectStore`, `SyncGcpTokenCache`, `SyncGcsBearerSecretProvider`, and `SyncObjectStore.open_writer`.
- In `frontends/oracle.md`, document `vertebra.extensions.sqlspec.adapters.oracle` as default (including Wallet `.zip`/`ewallet.pem`), `sqlspec.adapters.oracledb` fallback for `thick_mode=True` and `connect_proxy`, anonymous PL/SQL `offload_metadata_ot` and `JSON_TABLE` `offload_partition_ntt` construction in `OracleRepositoryService`, and `VTBARROW` `query_arrow`.
- In `frontends/sqlserver.md`, replace `mssql-python` and `MssqlPythonConfig` with `vertebra.extensions.sqlspec.adapters.mssql` (`MSSQLSyncConfig` and `MSSQLPoolParams`).

## Test Matrix

| Case | Input | Expected Output / Error |
| --- | --- | --- |
| OKF bundle validation | `bb docs audit .agents/bundles/knowledge/storage/gcs.md .agents/bundles/knowledge/frontends/oracle.md .agents/bundles/knowledge/frontends/sqlserver.md` | Zero errors on `storage/gcs.md`, `frontends/oracle.md`, and `frontends/sqlserver.md` |
| Prose lint | `bb design check .agents/bundles/knowledge/storage/gcs.md .agents/bundles/knowledge/frontends/oracle.md .agents/bundles/knowledge/frontends/sqlserver.md` | Exits `0` |

## Verification

- `bb docs audit .agents/bundles/knowledge/storage/gcs.md .agents/bundles/knowledge/frontends/oracle.md .agents/bundles/knowledge/frontends/sqlserver.md`
- `bb design check .agents/bundles/knowledge/storage/gcs.md .agents/bundles/knowledge/frontends/oracle.md .agents/bundles/knowledge/frontends/sqlserver.md`

## Acceptance Criteria

- [ ] Maps to R14: `storage/gcs.md`, `frontends/oracle.md`, and `frontends/sqlserver.md` reflect `SyncObjectStore`, Vertebra Oracle TTC + PL/SQL UDTs, and Vertebra MSSQL TDS.
- [ ] `bb docs audit` and `bb design check` exit `0`.

[^storage-service]: `src/goe/filesystem/storage_service.py::StagingStorageService` — Multicloud staging storage service.
[^oracle-registry]: `src/goe/persistence/registry.py::OracleDatabaseRegistry` — Pooled Oracle connection registry.
[^mssql-fe]: `src/goe/offload/microsoft/mssql_frontend_api.py::MSSQLFrontendApi` — SQL Server frontend adapter.
