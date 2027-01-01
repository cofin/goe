---
type: concept
title: Microsoft SQL Server Frontend Adapter
description: Pure-Rust Vertebra SQLSpec MSSQLSyncConfig (TDS 7.4), named catalog
  SQL, MssqlTableCatalogSnapshot, FrontendCatalogCache, select_to_arrow, and
  ColumnSpec type mapping for SQL Server.
status: stable
tags:
  - frontends
  - sqlserver
  - mssql
  - database
  - sqlspec
  - vertebra
generated:
  by: flow/0.30.1
  at: "2026-12-02T22:30:00Z"
verified:
  - by: agent:bb-executor
    at: "2026-12-02T22:30:00Z"
    commit: 930a484
sources:
  - id: mssql-api
    resource: repo:src/goe/offload/microsoft/mssql_frontend_api.py::MSSQLFrontendApi
    title: SQL Server Frontend API over Vertebra MSSQLSyncConfig
  - id: mssql-table
    resource: repo:src/goe/offload/microsoft/mssql_offload_source_table.py::MSSQLSourceTable
    title: SQL Server Offload Source Table
  - id: column-spec
    resource: repo:src/goe/offload/schema/column_spec.py::ColumnSpec
    title: Canonical ColumnSpec with MSSQL Dialect Support
---

# Microsoft SQL Server Frontend Adapter

<!-- truth: start -->
- `MSSQLFrontendApi` (`src/goe/offload/microsoft/mssql_frontend_api.py`) connects over pure-Rust TDS 7.4 via `vertebra.extensions.sqlspec.adapters.mssql` (`MSSQLSyncConfig` and `MSSQLPoolParams`) backed by `vertebra._mssql` and executes named catalog queries from `src/goe/offload/microsoft/sql/mssql_catalog.sql`.[^mssql-api]
- `MSSQLFrontendApi.select_to_arrow()` executes SQL Server queries over pooled `MSSQLSyncConfig` sessions and returns Arrow tables or batches directly.[^mssql-api]
- `MssqlTableCatalogSnapshot` is cached in `FrontendCatalogCache` by `(dsn, schema, table_name)` and cleared automatically after `_execute_ddl_or_dml()`.
- SQL Server column metadata uses `ColumnSpec` (`ColumnDialect.MSSQL` in `src/goe/offload/schema/column_spec.py`) and `TYPE_REGISTRY` (`MappingTarget.MSSQL` in `src/goe/offload/schema/type_registry.py`).[^column-spec]
<!-- truth: end -->

## Key Modules

- **`MSSQLFrontendApi` & `MssqlTableCatalogSnapshot` (`src/goe/offload/microsoft/mssql_frontend_api.py`)**: Pure-Rust TDS pool construction (`build_mssql_config`), standalone connection helper (`setup_mssql_session`), `NamedStatements` catalog execution from `src/goe/offload/microsoft/sql/mssql_catalog.sql`, `select_to_arrow()` extraction, and `FrontendCatalogCache`-backed `get_table_snapshot(schema, table_name)`.[^mssql-api]
- **`MSSQLSourceTable` (`src/goe/offload/microsoft/mssql_offload_source_table.py`)**: Source table metadata hydrated from `MssqlTableCatalogSnapshot` on a single cacheable lookup and canonical column type translation through `TYPE_REGISTRY` (`MappingTarget.MSSQL`).[^mssql-table]
- **`ColumnSpec` (`ColumnDialect.MSSQL` in `src/goe/offload/schema/column_spec.py`)**: MSSQL column model (`BIGINT`, `BIT`, `CHAR`, `DATE`, `DATETIME`, `DATETIME2`, `DATETIMEOFFSET`, `DECIMAL`, `FLOAT`, `INT`, `MONEY`, `NCHAR`, `NUMERIC`, `NVARCHAR`, `REAL`, `SMALLDATETIME`, `SMALLINT`, `SMALLMONEY`, `TIME`, `TINYINT`, `UNIQUEIDENTIFIER`, `VARBINARY`, `VARCHAR`).[^column-spec]
- **`OffloadTransportMSSQLApi` (`src/goe/offload/microsoft/mssql_offload_transport_rdbms_api.py`)**: Spark/JDBC URL generation (`jdbc:sqlserver://...`) and transport helper scaffolding for SQL Server sources.

## Connection & Session Initialization

- **Driver & Extras**: Pure-Rust TDS 7.4 via `vertebra._mssql` and `vertebra.extensions.sqlspec.adapters.mssql` (`MSSQLSyncConfig`, `MSSQLPoolParams`), declared in `pyproject.toml` under the `sql_server`, `mssql`, and `synapse` optional extras (`vertebra-core[mssql]>=0.9.0`) with zero external ODBC driver manager dependency.
- **DSN Parsing & Pool Configuration**: `extract_connection_details_from_dsn()` parses GOE's `<server>:<port>;database=<database>` `rdbms_dsn` into `(server, port, database)`. `build_mssql_config()` verifies `vertebra._mssql` and `vertebra.extensions.sqlspec.adapters.mssql` via `ensure_module(..., extra="sql_server")` and constructs `MSSQLSyncConfig(connection_config=MSSQLPoolParams(host=server, port=int(port), database=database, user=username, password=password, trust_server_certificate=True, application_name=appname), observability_config=build_db_observability_config())`.
- **Named Catalog SQL (`src/goe/offload/microsoft/sql/mssql_catalog.sql`)**:
  - `format_query_parameter()` emits `qmark` (`?`) positional placeholders rewritten to `@P1..@Pn` by Vertebra TDS.
  - Nine named catalog queries (`fetch_server_version`, `check_schema_exists`, `check_table_exists`, `check_view_exists`, `fetch_table_columns`, `fetch_primary_key_columns`, `fetch_table_details`, `fetch_table_size_bytes`, `fetch_hash_bucket_candidate`) execute via `NamedStatements`.
- **Arrow Extraction**: `MSSQLFrontendApi.select_to_arrow(sql, query_params=..., return_format="table", batch_size=...)` runs through pooled `MSSQLSyncConfig` sessions and unwraps `result.data` when present.

## Sizing & Catalog Snapshot Caching

- **Consolidated Snapshot (`MssqlTableCatalogSnapshot`)**: `MSSQLFrontendApi.get_table_snapshot(schema, table_name, force_refresh=False)` populates `table_exists`, `num_rows`, `partitioned`, `size_bytes`, `columns`, `primary_key_columns`, and `hash_bucket_candidate` and caches the snapshot in `FrontendCatalogCache`. Executing DDL or DML through `_execute_ddl_or_dml()` clears the cache automatically.[^mssql-api]
- **Identifier Quoting & Query Hints**: `enclose_identifier()` wraps identifiers in `[identifier]`, `enclose_query_hints()` emits `OPTION(...)`, and `parallel_query_hint()` formats `MAXDOP <n>`.

[^mssql-api]: `src/goe/offload/microsoft/mssql_frontend_api.py::MSSQLFrontendApi` — SQL Server frontend adapter over Vertebra `MSSQLSyncConfig`.
[^mssql-table]: `src/goe/offload/microsoft/mssql_offload_source_table.py::MSSQLSourceTable` — SQL Server source table metadata and column mapping.
[^column-spec]: `src/goe/offload/schema/column_spec.py::ColumnSpec` — Canonical `ColumnSpec` model supporting `ColumnDialect.MSSQL`.
