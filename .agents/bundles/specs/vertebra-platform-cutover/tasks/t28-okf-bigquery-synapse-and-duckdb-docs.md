---
type: Task
id: "vertebra-platform-cutover:t28"
chapter_id: null
title: "Sync BigQuery, Synapse, and DuckDB Docs"
description: "Update backends/bigquery.md, backends/synapse.md, and
  transport/duckdb.md for SyncBigQueryClient Arrow ingest/reads, pure-Rust
  Synapse MSSQLSyncConfig, and SyncDuckDBClient."
worksheet_format: compact
status: stable
state: completed
priority: P2
verification_strategy: documentation_validation
depends_on:
  - "vertebra-platform-cutover:t21"
  - "vertebra-platform-cutover:t23"
read_set:
  - ".agents/bundles/knowledge/backends/bigquery.md:1-130"
  - ".agents/bundles/knowledge/backends/synapse.md:1-100"
  - ".agents/bundles/knowledge/transport/duckdb.md:1-130"
files:
  - .agents/bundles/knowledge/backends/bigquery.md
  - .agents/bundles/knowledge/backends/synapse.md
  - .agents/bundles/knowledge/transport/duckdb.md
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
  - id: bq-ingest
    resource: "repo:src/goe/offload/bigquery/ingest_strategy.py::StorageWriteStream\
      Strategy"
    title: "BigQuery Data Ingestion Strategies"
  - id: synapse-be
    resource: "repo:src/goe/offload/microsoft/synapse_backend_api.py::BackendSynapseApi"
    title: "Azure Synapse Backend API"
  - id: duckdb-engine
    resource: "repo:src/goe/offload/transport/duckdb/engine.py::DuckDBEngine"
    title: "DuckDB 2.0 Session and Cloud Secret Engine"
tags:
  - docs
  - okf
  - backends
  - duckdb
---

# Sync BigQuery, Synapse, and DuckDB Docs

## Objective & Scope Boundary

Update `.agents/bundles/knowledge/backends/bigquery.md`, `.agents/bundles/knowledge/backends/synapse.md`, and `.agents/bundles/knowledge/transport/duckdb.md` in present tense to document `SyncBigQueryClient` (`append_arrow` pending commits and `read_table_arrow` over `VTBARROW`), pure-Rust Synapse `MSSQLSyncConfig` (`FEDAUTH`), and `vertebra._duckdb.SyncDuckDBClient` + `SyncGcsBearerSecretProvider`.[^bq-ingest][^synapse-be][^duckdb-engine]

## Bounded Read Manifest

- `.agents/bundles/knowledge/backends/bigquery.md:1-130`
- `.agents/bundles/knowledge/backends/synapse.md:1-100`
- `.agents/bundles/knowledge/transport/duckdb.md:1-130`

## Contracts & Edge Cases

- In `backends/bigquery.md`, document `SyncBigQueryClient.append_arrow(..., mode="pending")` for `DirectArrowUploadStrategy` and `StorageWriteStreamStrategy` plus `BackendBigQueryApi.read_table_arrow`, while retaining `google-cloud-bigquery` and `google-cloud-kms` for REST control-plane operations.
- In `backends/synapse.md`, replace `pyodbc` and `mssql-python` references with `vertebra.extensions.sqlspec.adapters.mssql` (`MSSQLSyncConfig` and `MSSQLPoolParams` with Entra `FEDAUTH`).
- In `transport/duckdb.md`, replace PyPI `duckdb` and `sqlspec.adapters.duckdb.DuckDBConfig` with `vertebra._duckdb` (`SyncDuckDBClient`, `SyncDuckDBCursor`, `DuckDBClientError`) and `vertebra.db.adapters.duckdb` (`DuckDBConfig`, `DuckDBSecretConfig`, `SyncGcsBearerSecretProvider`).

## Test Matrix

| Case | Input | Expected Output / Error |
| --- | --- | --- |
| OKF bundle validation | `bb docs audit .agents/bundles/knowledge/backends/bigquery.md .agents/bundles/knowledge/backends/synapse.md .agents/bundles/knowledge/transport/duckdb.md` | Zero errors on `backends/bigquery.md`, `backends/synapse.md`, and `transport/duckdb.md` |
| Prose lint | `bb design check .agents/bundles/knowledge/backends/bigquery.md .agents/bundles/knowledge/backends/synapse.md .agents/bundles/knowledge/transport/duckdb.md` | Exits `0` |

## Verification

- `bb docs audit .agents/bundles/knowledge/backends/bigquery.md .agents/bundles/knowledge/backends/synapse.md .agents/bundles/knowledge/transport/duckdb.md`
- `bb design check .agents/bundles/knowledge/backends/bigquery.md .agents/bundles/knowledge/backends/synapse.md .agents/bundles/knowledge/transport/duckdb.md`

## Acceptance Criteria

- [ ] Maps to R14: `backends/bigquery.md`, `backends/synapse.md`, and `transport/duckdb.md` document the Vertebra BigQuery, Synapse, and DuckDB 2.0 data plane in present tense.
- [ ] `bb docs audit` and `bb design check` exit `0`.

[^bq-ingest]: `src/goe/offload/bigquery/ingest_strategy.py::StorageWriteStreamStrategy` — BigQuery Arrow and GCS ingest strategies.
[^synapse-be]: `src/goe/offload/microsoft/synapse_backend_api.py::BackendSynapseApi` — Azure Synapse backend adapter.
[^duckdb-engine]: `src/goe/offload/transport/duckdb/engine.py::DuckDBEngine` — Execution-scoped DuckDB 2.0 session engine.
