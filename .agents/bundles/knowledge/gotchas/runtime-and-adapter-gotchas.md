---
type: gotcha
title: Runtime, Driver & Adapter Gotchas
description: Verified footguns and runtime caveats across msgspec typing,
  SQLGlot AST rendering, pure-Rust Oracle/MSSQL/BigQuery/DuckDB/storage drivers,
  Vertebra Listener SHM caching, and standalone scie packaging.
status: stable
tags:
  - gotchas
  - oracle
  - bigquery
  - duckdb
  - vertebra
  - listener
  - packaging
generated:
  by: flow/0.30.1
  at: "2026-12-02T22:51:00Z"
verified:
  - by: agent:vertebra-platform-cutover
    at: "2026-12-02T22:51:00Z"
    commit: f7726ae
sources:
  - id: goe-typing
    resource: repo:src/goe/typing.py::FrozenBaseStruct
    title: Frozen msgspec Struct Base Class
  - id: dialect-engine
    resource: repo:src/goe/offload/sql_ast/dialect_engine.py::DialectSqlEngine
    title: Multi-Dialect SQLGlot AST Engine and BigQuery DDL Builder
  - id: ora-registry
    resource: repo:src/goe/persistence/registry.py::OracleDatabaseRegistry
    title: Oracle Database Registry Rust TTC Default and Fallback
  - id: listener-cache
    resource: repo:src/goe/listener/cache.py::ListenerCache
    title: Shared-Memory ListenerCache with Chunking and Singleflight
  - id: listener-store
    resource: repo:src/goe/listener/jobs/store.py::GOEOracleQueueStore
    title: Oracle Durable Queue Store on GOE_QUEUE_* Tables
  - id: duckdb-engine
    resource: repo:src/goe/offload/transport/duckdb/engine.py::DuckDBEngine
    title: Vertebra Embedded DuckDB 2.0 Engine
  - id: build-scie
    resource: repo:tools/build_scie.py::build_scie
    title: Standalone scie-jump Executable Builder
---

# Runtime, Driver & Adapter Gotchas

<!-- truth: start -->
- **`FrozenBaseStruct` + strict `mypy`**: Subclasses of `FrozenBaseStruct` (`src/goe/typing.py`) must repeat `frozen=True` in the class header (`class MySpec(FrozenBaseStruct, frozen=True):`) so mypy's `msgspec` plugin recognizes the subclass as frozen.[^goe-typing]
- **`sqlglot` BigQuery `CREATE TABLE ... OPTIONS(...)`**: Attaching `exp.Properties` directly via `exp.Create(..., properties=...)` causes `sqlglot`'s BigQuery generator to emit invalid double-wrapped `OPTIONS (OPTIONS (...))`; build BigQuery DDL via `DialectSqlEngine` (`src/goe/offload/sql_ast/dialect_engine.py`).[^dialect-engine]
- **Oracle Proxy Authentication & Thick Mode Fallback**: `OracleDatabaseRegistry` defaults to pure-Rust Vertebra Oracle TTC pools (`vertebra.extensions.sqlspec.adapters.oracle`, including SEPS external wallets via `externalauth=True`) and falls back to `python-oracledb` strictly when `thick_mode=True` or `connect_proxy` is configured. Never pre-bracket `user="app_user[target_schema]"` when `oracle_adm_proxy_user` is already set; `OracleDatabaseRegistry` formats proxy credentials in one place.[^ora-registry]
- **`vertebra._duckdb` Exception Type & Arrow Staging**: `DuckDBEngine` imports `DatabaseError` directly from `vertebra._duckdb` as `DuckDBClientError`, emits native `TEMPORARY SECRET` DDL via `DuckDBSecretConfig`, and cleans up temporary Arrow staging tables (`DROP TABLE`) after `load_from_arrow`.[^duckdb-engine]
- **`AsyncCacheStore` SHM Arena & `SyncObjectStore` Slots**: `ListenerCache` uses `vertebra>=0.9.0`'s native `shm://` hybrid inline + overflow ring arena (default 64 KiB max value, 4 MiB arena) with namespace generation counters and falls back to `memory://`.[^listener-cache] `SyncObjectStore` uses `__slots__`; unit tests should use `from_local(tmp_path)` or `from_memory()` instead of patching live methods.
- **Standalone `scie` Binary Extras**: `tools/build_scie.py` defaults to binary-wheel extras (`mssql`, `otel`, `snowflake`) under `--only-binary=:all:`. The `hadoop` extra (`hdfs`, `pure-sasl`, `krb5`) requires source distributions and Kerberos headers (`krb5-config`), so Hadoop hosts should install `goe-framework[hadoop]` into a system Python environment.[^build-scie]
<!-- truth: end -->

## Detailed Gotcha & Limitation Reference

### Typing, CLI & Configuration
- **`FrozenBaseStruct` Subclassing**: `msgspec` inherits `gc=False` and `kw_only=True` at runtime, but strict `mypy` requires `class Model(FrozenBaseStruct, frozen=True):` on every concrete subclass.[^goe-typing]
- **`rich-click` 1.9+ Global Config**: Assigning `click.rich_click.rich_config = ...` is a no-op because `RichContext` calls `RichHelpConfiguration.load_from_globals()`; always pass `command_groups=COMMAND_GROUPS` and `option_groups=OPTION_GROUPS` to `RichHelpConfiguration(...)` and call `.dump_to_globals()` in `src/goe/cli/config.py`.
- **`goe.cli` Eager `main` Import**: Keep `from goe.cli.main import cli, main` eager in `src/goe/cli/__init__.py`; lazy `__getattr__` lookup for `main` on `goe.cli` collides with the `goe.cli.main` submodule attribute in Python's import machinery.
- **`OffloadOperation` Allowed Argument Keys**: `OffloadOperation.from_dict` validates keys against `EXPECTED_OFFLOAD_ARGS` (which excludes `"dry_run"`, `"quiet"`, and `"verbose"`). For dry-run planning, pass `"execute": False` in options and `dry_run=True` only on gateway constructors.

### Oracle, SQLSpec & SQLGlot
- **Oracle->BigQuery Direct `sqlglot.transpile` Is Unsafe**: Direct `sqlglot.transpile(sql, read="oracle", write="bigquery")` maps `NUMBER(38,0)` to `NUMERIC` (overflowing 29-digit values that require `BIGNUMERIC`), `TIMESTAMP(9)` to `DATETIME`, and `FF9` to invalid `PARSE_TIMESTAMP` masks. Always route type mapping through `ColumnSpec` / `TYPE_REGISTRY` and SQL generation through `DialectSqlEngine`.[^dialect-engine]
- **Oracle `V$SESSION.CLIENT_INFO` 64-Byte Limit**: `DBMS_APPLICATION_INFO.SET_CLIENT_INFO` truncates beyond 64 bytes; W3C `traceparent` strings (`00-<32hex>-<16hex>-<2hex>`, 55 bytes) fit within `CLIENT_INFO` and are applied by `OracleDatabaseRegistry` on checkout.[^ora-registry]
- **`sqlspec` SQLCommenter Formatting**: `sqlspec.core.sqlcommenter.generate_comment(attrs)` returns raw `key='value'` pairs without `/* ... */` delimiters; always wrap with `format_sqlcommenter()` in `src/goe/observability/db.py`.

### DuckDB 2.0, Cloud Storage & Listener
- **DuckDB Optional `httpfs` Loading**: When `cloud_secret is None` (local filesystem staging), `DuckDBEngine` skips `LOAD httpfs` unless an `httpfs`-backed URI (`gs://`, `s3://`, `abfss://`) is targeted, allowing offline unit tests to run without pre-installed network extensions.[^duckdb-engine]
- **GCS Credentials via `SyncGcpTokenCache`**: Always pass auth options resolved through `build_gcp_auth_options()` / `build_gcp_token_cache()` (`src/goe/config/gcp_credentials.py`) to `SyncObjectStore`, `SyncBigQueryClient`, and `SyncGcsBearerSecretProvider` so keyless ADC and service-account impersonation behave consistently across storage, DuckDB, and BigQuery.
- **Cooperative Cancellation & Active-Table Uniqueness**: `GOE_QUEUE_UNIQUE_KEYS` prevents enqueueing a second active job for the same `OWNER.TABLE` while a prior job is active; `GOEWorkerRunner` unwinds its offload thread cooperatively via cancellation callbacks and clears the unique key only when the job reaches a terminal state (`completed`, `failed`, `cancelled`, `dead_letter`).[^listener-store]
- **Live Wire-Protocol Integration Scope**: Unit tests exercise `GOEOracleQueueStore`, `OracleRepositoryService` anonymous PL/SQL UDT blocks, `SyncBigQueryClient` Storage Write API pending commits, and `MSSQLSyncConfig` / Entra `FEDAUTH` through in-memory doubles and contract tests; live wire-protocol validation against Oracle Free, BigQuery, and SQL Server/Synapse runs in integration CI suites when database credentials are configured.

[^goe-typing]: `src/goe/typing.py::FrozenBaseStruct` — Base `msgspec.Struct` classes with `gc=False` and `kw_only=True`.
[^dialect-engine]: `src/goe/offload/sql_ast/dialect_engine.py::DialectSqlEngine` — Multi-dialect SQLGlot AST engine and BigQuery DDL builder.
[^ora-registry]: `src/goe/persistence/registry.py::OracleDatabaseRegistry` — Pooled SQLSpec Oracle connection registry.
[^listener-cache]: `src/goe/listener/cache.py::ListenerCache` — Cross-worker SHM cache with chunking, generation counters, and singleflight.
[^listener-store]: `src/goe/listener/jobs/store.py::GOEOracleQueueStore` — Oracle durable job queue store backed by `GOE_QUEUE_*` tables.
[^duckdb-engine]: `src/goe/offload/transport/duckdb/engine.py::DuckDBEngine` — Embedded DuckDB 2.0 engine built on `vertebra._duckdb.SyncDuckDBClient`.
[^build-scie]: `tools/build_scie.py::build_scie` — Standalone `a-scie/jump` executable bundler.
