---
type: concept
title: Oracle Database Frontend Adapter
description: Pooled Vertebra SQLSpec OracleDatabaseRegistry over pure-Rust TTC
  with oracledb Thick and proxy fallback, server-side PL/SQL UDT blocks in
  OracleRepositoryService, VTBARROW query_arrow extraction,
  OracleCatalogService, FrontendCatalogCache, and DialectSqlEngine.
status: stable
tags:
  - frontends
  - oracle
  - database
  - sql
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
  - id: ora-registry
    resource: repo:src/goe/persistence/registry.py::OracleDatabaseRegistry
    title: Pooled Vertebra SQLSpec Oracle Database Registry
  - id: ora-catalog
    resource: repo:src/goe/offload/oracle/catalog.py::OracleCatalogService
    title: Consolidated Oracle Catalog Snapshot Service
  - id: ora-repo
    resource: repo:src/goe/persistence/oracle/oracle_repository.py::OracleRepositoryService
    title: Oracle Repository Service and PL/SQL Wrapper
  - id: arrow-extractor
    resource: repo:src/goe/offload/transport/arrow_extractor.py::OracleArrowStreamExtractor
    title: VTBARROW and Arrow Batch Extractor
  - id: dialect-engine
    resource: repo:src/goe/offload/sql_ast/dialect_engine.py::DialectSqlEngine
    title: Multi-Dialect SQLGlot AST Engine
---

# Oracle Database Frontend Adapter

<!-- truth: start -->
- `OracleDatabaseRegistry` (`src/goe/persistence/registry.py`) defaults its synchronous `adm` and `app` pools and asynchronous `adm` Listener pool to `vertebra.extensions.sqlspec.adapters.oracle` (`OracleSyncConfig`, `OracleAsyncConfig`, `OraclePoolParams`) over pure-Rust TTC, falling back to `sqlspec.adapters.oracledb` for `thick_mode=True` and standalone `[proxy_schema]` sessions via `connect_proxy`.[^ora-registry]
- Wallet paths accept `.zip` archives, directories, or `ewallet.pem` / `cwallet.sso` files (normalized to their parent directory), enabling `externalauth=True` and `homogeneous=False` when `use_wallet=True` and setting `driver_config.tns_alias` for bare TNS aliases.[^ora-registry]
- Physical connections execute `TRACEFILE_IDENTIFIER` setup once per client and piggyback `MODULE`, `ACTION`, `CLIENT_IDENTIFIER`, and `ECID` via TTC `set_session_attrs` (or `apply_oracle_session_trace_attributes` on `oracledb`) with zero extra round-trips.[^ora-registry]
- `OracleRepositoryService` (`src/goe/persistence/oracle/oracle_repository.py`) runs `src/goe/persistence/sql/oracle_repo.sql` and server-side anonymous PL/SQL blocks constructing `offload_metadata_ot` and `JSON_TABLE`-backed `offload_partition_ntt` collections without client `conn.gettype` reflection.[^ora-repo]
- `OracleArrowStreamExtractor` (`src/goe/offload/transport/arrow_extractor.py`) prefers `vertebra._oracle` `query_arrow` (`VTBARROW`) streams before falling back to `python-oracledb` `fetch_df_batches` and DB-API cursors.[^arrow-extractor]
- `OracleCatalogService` (`src/goe/offload/oracle/catalog.py`) builds `OracleTableSnapshot` structs cached in `FrontendCatalogCache` (`src/goe/offload/frontend_cache.py`), while `DialectSqlEngine` (`src/goe/offload/sql_ast/dialect_engine.py`) renders `PARTITION`, `SUBPARTITION`, and `AS OF SCN` AST clauses.[^ora-catalog][^dialect-engine]
<!-- truth: end -->

## Key Modules

- **`OracleDatabaseRegistry` (`src/goe/persistence/registry.py`)**: Process-cached SQLSpec pool registry for `adm`, `app`, and async Listener `adm` roles defaulting to `vertebra.extensions.sqlspec.adapters.oracle` (`SyncOraclePool`, `AsyncOraclePool`) with `sqlspec.adapters.oracledb` fallback for `thick_mode=True` and `connect_proxy`. Direct `oracledb` and `vertebra._oracle` imports are limited by `[oracledb-boundary]` in `tools/verify_architecture.py`.[^ora-registry]
- **`OffloadMetadata` (`src/goe/persistence/models.py`) & `OracleRepositoryService` (`src/goe/persistence/oracle/oracle_repository.py`)**: Immutable `OffloadMetadata(FrozenBaseStruct, frozen=True)` model and pooled repository service running `src/goe/persistence/sql/oracle_repo.sql` and `OFFLOAD_REPO` PL/SQL calls (DDL packaged under `src/goe/persistence/oracle/ddl/`) with lost-session retry via `run_with_session_retry`.[^ora-repo]
- **`OracleArrowStreamExtractor` (`src/goe/offload/transport/arrow_extractor.py`)**: Lazy `pyarrow.RecordBatchReader` extractor prioritizing `vertebra._oracle` `query_arrow` (`VTBARROW`) ahead of `fetch_df_batches` and DB-API cursor reads.[^arrow-extractor]
- **`OracleCatalogService` (`src/goe/offload/oracle/catalog.py`)**: Consolidated catalog snapshot service returning immutable `OracleTableSnapshot` and `OracleSessionContext` structs from `src/goe/offload/oracle/sql/oracle_catalog.sql`, including pure-Python `HIGH_VALUE` literal parsing and RAW optimizer endpoint decoding.[^ora-catalog]
- **`FrontendCatalogCache` (`src/goe/offload/frontend_cache.py`)**: Thread-safe bounded LRU+TTL cache (`max_entries=512`, `ttl_seconds=300.0`) with singleflight deduplication keyed by `(dsn, owner, table_name)` and explicit `invalidate_table()`, `invalidate_schema()`, and `clear()` hooks after DDL.
- **`OracleFrontendApi` (`src/goe/offload/oracle/oracle_frontend_api.py`)**: Leases `adm` or `app` connections (or opens `connect_proxy` sessions) from `OracleDatabaseRegistry`, delegates catalog lookups to `OracleCatalogService` + `FrontendCatalogCache`, and executes auxiliary named queries from `src/goe/offload/oracle/sql/frontend_metadata.sql`.
- **`DialectSqlEngine` (`src/goe/offload/sql_ast/dialect_engine.py`)**: Multi-dialect `sqlglot` AST builder rendering Oracle `PARTITION ("P1")`, `SUBPARTITION ("SP1")`, and Flashback `AS OF SCN <int>` clauses through `table_from_clause()`, `snapshot_scn_clause()`, and `iot_partition_clause()`.[^dialect-engine]

## Connection Pooling, Wallet, Fallback & Session Tracing

- **Default Pure-Rust TTC Pools (`OracleDatabaseRegistry`)**:
  - Synchronous `adm_config` / `app_config` (`OracleSyncConfig`) and lazy asynchronous `adm_async_config` (`OracleAsyncConfig`) use `vertebra.extensions.sqlspec.adapters.oracle` with `min=0`, `max=8` (`POOL_MAX_SESSIONS`), `increment=1`, `ping_interval=60` (`POOL_PING_INTERVAL_SECONDS`), `enable_lowercase_column_names=True`, `enable_uuid_binary=False`, `fetch_lobs=False`, and `enable_session_tracing=True` on `adm`.
  - `adm_session(action="adm")` and `adm_async_session(action="adm")` wrap checkouts in `SQLCommenterContext`, share one `StatementCacheHolder` and observability runtime per pool, and tag session attributes. Callers such as `OracleFrontendApi` and `OracleSourceTable` pass explicit `action=` values.[^ora-registry]
- **Wallet `.zip` / `ewallet.pem` & TNS Alias Resolution**:
  - `OracleConnectionSettings.from_options()` reads `use_oracle_wallet` and `oracle_wallet_location`. `_resolved_wallet_location()` accepts a Wallet `.zip` archive, directory, or `ewallet.pem` / `cwallet.sso` file path (mapping `.pem` and `.sso` files to their parent directory).
  - When `use_wallet=True`, pools set `externalauth=True` and `homogeneous=False` without embedding credentials, and `_configure_ttc_driver_config()` assigns bare TNS service aliases to `driver_config.tns_alias`.
- **`sqlspec.adapters.oracledb` Fallback (`thick_mode=True` and `connect_proxy`)**:
  - When `oracledb_thick_mode=True`, synchronous pools construct `sqlspec.adapters.oracledb.OracleSyncConfig` (`thick_mode=True`), while `adm_async_config` raises `OracleRegistryError` because async Listener sessions require Thin/TTC mode.
  - `connect_proxy(proxy_schema, action=...)` and `proxy_ddl_session()` open standalone `oracledb.connect()` sessions (`user=f"[{proxy_schema}]"` with Wallet or `user=f"{adm_user}[{proxy_schema}]"` with password) and attach shared SQLSpec drivers via `driver_for()`.
- **Session Initialization & Piggybacked Trace Attributes**:
  - Physical connections run `ALTER SESSION SET TRACEFILE_IDENTIFIER = "GOE"` (`TRACEFILE_IDENTIFIER_SQL`) once per client (`initialize_session` / `initialize_async_session`).
  - `_apply_trace_attributes()` calls `connection.set_session_attrs(module=..., action=..., client_identifier=execution_id, ecid=traceparent)` on native TTC connections (or `apply_oracle_session_trace_attributes` on `oracledb`), piggybacking metadata onto the next database round-trip with zero extra round-trips.

## Server-Side PL/SQL UDT Construction (`OracleRepositoryService`)

- **`set_offload_metadata()`**: Executes an anonymous PL/SQL block that constructs `"REPO_USER".offload_metadata_ot(...)` directly on the database server from scalar named binds and calls `"REPO_USER".offload_repo.save_offload_metadata(...)`, eliminating client-side `conn.gettype()` reflection.
- **`start_offload_chunk()`**: Serializes `OffloadSourcePartition` records via `encode_json` (`src/goe/serializers.py`) into `:partitions_json` and executes an anonymous PL/SQL block using `SELECT "REPO_USER".offload_partition_ot(...) BULK COLLECT INTO v_parts FROM JSON_TABLE(:partitions_json, '$[*]' COLUMNS (...)) jt ORDER BY jt.ord` to build `"REPO_USER".offload_partition_ntt` before calling `"REPO_USER".offload_repo.start_offload_chunk(..., v_parts, :out_chunk_id)`.
- **Scalar `OUT` Binds**: `_execute_plsql_out_int()` passes `out_binds={out_bind_name: "INTEGER"}` to `vertebra._oracle` `connection.execute()` and uses `cursor.var(int)` on `oracledb` cursors.[^ora-repo]

## Arrow Extraction (`VTBARROW` `query_arrow`)

- `OracleArrowStreamExtractor.extract_record_batch_reader()` checks the connection (and wrapped `_client`, `client`, or `raw_connection`) for `query_arrow`.
- On `vertebra._oracle` connections, `query_arrow(sql_text, params=..., batch_size=...)` (`DEFAULT_ARROW_BATCH_SIZE = 65_536`) streams `VTBARROW` Arrow batches via `__arrow_c_stream__` / `RecordBatchReader` into `normalize_batch()` for target schema casting and NaN/Inf scrubbing.
- When `query_arrow` is unavailable, extraction falls back to `python-oracledb` `fetch_df_batches()` and then DB-API `cursor.fetchmany()` via `from_cursor()`.[^arrow-extractor]

## Row-Source Splitting Strategies (`DialectSqlEngine`)

| Strategy | Query Pattern | Best For |
| :--- | :--- | :--- |
| `SPLIT_BY_PARTITION` | `SELECT ... FROM "OWNER"."TABLE" PARTITION ("P1") AS OF SCN 12345` | Partitioned tables |
| `SPLIT_BY_SUBPARTITION` | `SELECT ... FROM "OWNER"."TABLE" SUBPARTITION ("SP1") AS OF SCN 12345` | Composite partitioned tables |
| `SPLIT_BY_EXTENT` | `SELECT ... FROM "OWNER"."TABLE" AS OF SCN 12345 WHERE ROWID BETWEEN CHARTOROWID(low) AND CHARTOROWID(high)` | Non-partitioned large tables |
| `SPLIT_BY_MOD` | `SELECT ... FROM "OWNER"."TABLE" AS OF SCN 12345 WHERE MOD(ORA_HASH(col), parallelism) = split_id` | Uniform hash splitting |
| `SPLIT_BY_ID_RANGE` | `SELECT ... FROM "OWNER"."TABLE" AS OF SCN 12345 WHERE id_col >= lower AND id_col < upper` | Monotonic primary key tables |

[^ora-registry]: `src/goe/persistence/registry.py::OracleDatabaseRegistry` — Role-keyed pooled Vertebra SQLSpec Oracle connection registry.
[^ora-catalog]: `src/goe/offload/oracle/catalog.py::OracleCatalogService` — Consolidated Oracle catalog snapshot service.
[^ora-repo]: `src/goe/persistence/oracle/oracle_repository.py::OracleRepositoryService` — Oracle repository service wrapping `oracle_repo.sql` and server-side `OFFLOAD_REPO` PL/SQL UDT blocks.
[^arrow-extractor]: `src/goe/offload/transport/arrow_extractor.py::OracleArrowStreamExtractor` — Lazy PyArrow stream extractor over `VTBARROW` `query_arrow`, `fetch_df_batches`, and DB-API cursors.
[^dialect-engine]: `src/goe/offload/sql_ast/dialect_engine.py::DialectSqlEngine` — Multi-dialect SQLGlot AST engine supporting Oracle `PARTITION`, `SUBPARTITION`, and `AS OF SCN`.
