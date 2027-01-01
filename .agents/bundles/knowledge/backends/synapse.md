---
type: concept
title: Azure Synapse Analytics Backend Adapter
description: Pure-Rust Vertebra SQLSpec MSSQLSyncConfig connectivity with Entra
  FEDAUTH, SYNAPSE_CAPABILITIES, CachedBackendCatalog, PolyBase staging,
  clustered columnstore indexing, and distributions.
status: stable
tags:
  - reference
  - backends
  - synapse
  - azure
  - data-warehouse
  - vertebra
generated:
  by: flow/0.26.0
  at: "2026-11-01T15:25:00Z"
verified:
  - by: agent:bb-executor
    at: "2026-12-02T22:30:00Z"
    commit: 930a484
sources:
  - id: syn-api
    resource: repo:src/goe/offload/microsoft/synapse_backend_api.py::BackendSynapseApi
    title: Azure Synapse Backend API Adapter
  - id: syn-table
    resource: repo:src/goe/offload/microsoft/synapse_backend_table.py::BackendSynapseTable
    title: Azure Synapse Backend Table Adapter
---

# Azure Synapse Analytics Backend Adapter

<!-- truth: start -->
- `BackendSynapseApi` (`src/goe/offload/microsoft/synapse_backend_api.py`) connects over pure-Rust TDS 7.4 via `vertebra.extensions.sqlspec.adapters.mssql` (`MSSQLSyncConfig` and `MSSQLPoolParams` built by `build_synapse_mssql_config`), exposes `SYNAPSE_CAPABILITIES`, and caches metadata in `CachedBackendCatalog`.[^syn-api]
- Entra authentication (`ActiveDirectoryServicePrincipal` and `ActiveDirectoryMsi`) configures `fedauth` and attaches `vertebra.db.driver.AzureEntraTokenProvider` directly on `MSSQLPoolParams`, requiring no native ODBC driver manager.[^syn-api]
- `BackendSynapseTable` (`src/goe/offload/microsoft/synapse_backend_table.py`) coordinates PolyBase external Parquet tables over Azure storage (`abfss://`), `TRY_CONVERT` cast validation, `INSERT INTO ... SELECT` final loads, and clustered columnstore or heap index selection.[^syn-table]
<!-- truth: end -->

The Azure Synapse adapter (`src/goe/offload/microsoft/`) manages Dedicated and Serverless SQL Pools on Microsoft Azure Synapse Analytics.

## Key Modules

- **`BackendSynapseApi` & `build_synapse_mssql_config` (`src/goe/offload/microsoft/synapse_backend_api.py`)**:
  - Exposes `SYNAPSE_CAPABILITIES = BackendCapabilities.for_synapse()` and builds a pooled `vertebra.extensions.sqlspec.adapters.mssql.MSSQLSyncConfig` (`MSSQLPoolParams`) wired to `build_db_observability_config()`.
  - Routes `table_exists`, `get_columns`, `get_table_size`, `get_table_size_and_row_count`, `get_table_row_count_from_metadata`, and `warm_schema(db_name)` (querying `INFORMATION_SCHEMA.TABLES` and `INFORMATION_SCHEMA.COLUMNS`) through `CachedBackendCatalog`, invalidating cached entries on DDL mutations.
  - Exposes `select_to_arrow()` over `MSSQLSyncConfig.provide_session()` for columnar Arrow query results.
  - Renders T-SQL via `DialectSqlEngine("tsql")` (`get_dialect_engine("tsql")`), translates types through `TYPE_REGISTRY` (`MappingTarget.SYNAPSE`), and profiles statements with `OPTION (LABEL = 'GOE (...)')` plus DMV queries against `sys.dm_pdw_exec_requests` and `sys.dm_pdw_request_steps`.[^syn-api]
- **`BackendSynapseTable` (`src/goe/offload/microsoft/synapse_backend_table.py`)**: Coordinates PolyBase external staging tables (`CREATE EXTERNAL TABLE` / `DROP EXTERNAL TABLE`), `TRY_CONVERT` staged cast validation (`validate_type_conversions`), `INSERT INTO ... SELECT` final table loads (`load_final_table`), and column statistics initialization with catalog invalidation.[^syn-table]
- **`ColumnSpec` (`ColumnDialect.SYNAPSE`) & `SynapseLiteral`**: Column representation, collation clause formatting (`synapse_collation_clause`), and T-SQL literal formatting.

## Connection & Authentication

- **Pure-Rust Driver (`vertebra.extensions.sqlspec.adapters.mssql`)**:
  - `build_synapse_mssql_config()` loads `vertebra._mssql` and `vertebra.extensions.sqlspec.adapters.mssql` (`synapse` extra) and constructs `MSSQLPoolParams` with TLS encryption enforced (`encrypt=True`, `encryption="required"`, `trust_server_certificate=False`), `connect_timeout=30`, default port `1433`, and `autocommit=True`.
  - `BackendSynapseApi.close()` closes the active connection handle and calls `MSSQLSyncConfig.close_pool()`.
  - Binary T-SQL types including `DATETIMEOFFSET` decode natively inside the Rust TDS driver without manual `struct.unpack` handling.
- **Authentication Modes (`src/goe/offload/microsoft/synapse_constants.py`)**:
  - `ActiveDirectoryMsi`: Sets `fedauth="ActiveDirectoryMsi"`, optional `client_id` (`synapse_msi_client_id`), and `AzureEntraTokenProvider(client_id=...)` for Azure Managed Identity `FEDAUTH` token acquisition.
  - `ActiveDirectoryServicePrincipal`: Parses optional `client_id@tenant_id` (falling back to `synapse_tenant_id`, `AZURE_TENANT_ID`, or `"organizations"`), sets `fedauth="ActiveDirectoryServicePrincipal"`, and attaches `AzureEntraTokenProvider(client_id=..., client_secret=..., tenant_id=...)`.
  - `SqlPassword` and `ActiveDirectoryPassword`: Supply `user` and decrypted `password` directly on `MSSQLPoolParams`.

## Table Architecture & Distributions

- **Index Types**:
  - `CLUSTERED COLUMNSTORE INDEX ORDER (sort_cols)` when sort columns are specified on compatible schemas.
  - `HEAP` is automatically selected (ignoring sort columns and `DISTRIBUTION`) when a table contains `VARCHAR(MAX)`, `NVARCHAR(MAX)`, or `VARBINARY(MAX)` columns (`_cci_incompatible`).
- **Distribution Modes**:
  - `ROUND_ROBIN` for general tables and CTAS statements (`CREATE TABLE ... WITH (DISTRIBUTION = ROUND_ROBIN)`).
  - `HASH(distribution_column)` when a bucket hash column is configured on `BackendSynapseTable`.
  - `REPLICATE` supported for small lookup tables and reported via `table_distribution()`.
- **Staging & Statistics**: Loads Parquet files staged in ADLS Gen2 (`abfss://`) through PolyBase external tables bound to `DATA_SOURCE` and `FILE_FORMAT`, and maintains per-column `CREATE STATISTICS` / `UPDATE STATISTICS ... WITH SAMPLE 5 PERCENT` objects.

[^syn-api]: `src/goe/offload/microsoft/synapse_backend_api.py::BackendSynapseApi` — Azure Synapse Backend API Adapter over Vertebra SQLSpec `MSSQLSyncConfig`.
[^syn-table]: `src/goe/offload/microsoft/synapse_backend_table.py::BackendSynapseTable` — Azure Synapse Backend Table Adapter.
