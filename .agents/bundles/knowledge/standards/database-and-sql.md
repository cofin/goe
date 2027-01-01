---
type: concept
title: Database & SQL Standards
description: Unified DialectSqlEngine AST compilation, FrozenBaseStruct
  PredicateExpr IR, concurrent CrossDbValidator, and Vertebra SQLSpec
  Oracle/MSSQL adapter conventions.
status: stable
tags:
  - standards
  - database
  - sql
  - oracle
  - mssql
  - sqlspec
  - sqlglot
  - vertebra
generated:
  by: flow/0.26.0
  at: "2026-11-01T15:25:00Z"
verified:
  - by: agent:bb-executor
    at: "2026-12-02T22:25:00Z"
    commit: 930a484
sources:
  - id: dialect-engine
    resource: repo:src/goe/offload/sql_ast/dialect_engine.py::DialectSqlEngine
    title: Unified Multi-Dialect SQLGlot AST Engine
  - id: pred-compiler
    resource: repo:src/goe/offload/predicates/compiler.py::PredicateCompiler
    title: Multi-Dialect Predicate IR Compiler
  - id: validator
    resource: repo:src/goe/offload/validation/runner.py::CrossDbValidator
    title: Concurrent Cross-Database Validator
  - id: ora-registry
    resource: repo:src/goe/persistence/registry.py::OracleDatabaseRegistry
    title: Pooled Vertebra SQLSpec Oracle Database Registry
---

# Database & SQL Standards

<!-- truth: start -->
- Direct `sqlglot` imports are restricted to `src/goe/offload/sql_ast/` and `src/goe/offload/predicates/` (`[sqlglot-boundary]` in `tools/verify_architecture.py`).[^dialect-engine][^pred-compiler]
- Direct `oracledb` and `vertebra._oracle` imports are restricted to `src/goe/persistence/oracle/`, `src/goe/offload/oracle/`, `src/goe/persistence/registry.py`, and `src/goe/offload/transport/arrow_extractor.py` (`[oracledb-boundary]` in `tools/verify_architecture.py`).[^ora-registry]
- All extraction queries against Oracle include Flashback `AS OF SCN <scn>` (rendered by `DialectSqlEngine` and checked by `verify_batch_scn_invariant` in DuckDB transport).
- User-supplied `--offload-predicate` expressions parse through `parse_predicate_dsl` into `PredicateExpr` IR (`src/goe/offload/predicates/ast.py`) and render via `PredicateCompiler` without raw string interpolation.[^pred-compiler]
- `sqlspec.core.sqlcommenter.generate_comment(attrs)` returns inner key/value pairs without `/* ... */` delimiters; wrap via `format_sqlcommenter` (`src/goe/observability/db.py`).
<!-- truth: end -->

## Unified SQL Dialect & AST Engine (`src/goe/offload/sql_ast/`)

- **Strict `sqlglot` Boundary (`[sqlglot-boundary] files = []`)**:
  - Direct `sqlglot` imports are restricted to [`src/goe/offload/sql_ast/`](../../../../src/goe/offload/sql_ast/__init__.py) and [`src/goe/offload/predicates/compiler.py`](../../../../src/goe/offload/predicates/compiler.py), enforced by `tools/verify_architecture.py`.
  - Callers access SQL generation, transpilation, and validation through [`DialectSqlEngine`](../../../../src/goe/offload/sql_ast/dialect_engine.py) (`get_dialect_engine(dialect)`).[^dialect-engine]
- **Oracle Partition and Flashback AST Builders (`src/goe/offload/sql_ast/dialect_engine.py`)**:
  - `DialectSqlEngine.table_from_clause()`, `snapshot_scn_clause()`, and `iot_partition_clause()` build SQLGlot table, `PARTITION ("P1")` / `SUBPARTITION ("SP1")`, and Flashback `AS OF SCN <int>` AST nodes without string concatenation.
- **Verbatim Projection & Filter Preservation**:
  - Caller-supplied column cast expressions, literal projections, and pre-rendered filter clauses are embedded as verbatim AST leaves (`exp.Var` / `exp.Paren(this=exp.Var(...))`) rather than re-parsed through `sqlglot.parse_one(...).sql(...)`, preserving Oracle 9-digit nanosecond `TIMESTAMP` literals and BigQuery typed literals.
- **BigQuery `OPTIONS (...)` Property Rendering**:
  - `DialectSqlEngine` builds `PartitionedByProperty`, `Cluster`, and `Property` AST nodes inside `properties_clause()` / `_build_properties()` so `OPTIONS (...)` clauses render without nested `OPTIONS (OPTIONS (...))` wrappers.

## Predicate IR & Multi-Dialect Compiler (`src/goe/offload/predicates/`)

- **`FrozenBaseStruct` Predicate IR (`src/goe/offload/predicates/ast.py`)**:
  - User-facing `--offload-predicate` expressions parse via `parse_predicate_dsl()` and `resolve_predicate_types()` (`src/goe/offload/predicates/parser.py`) into an immutable, GC-free `PredicateExpr` union (`ColumnRef`, `LiteralValue`, `BinaryComparison`, `InListPredicate`, `NullCheckPredicate`, `LogicalAnd`, `LogicalOr`, `LogicalNot`).
  - `PredicateCompiler.render(expr, dialect, bind_style=..., quote_identifiers=...)` compiles `PredicateExpr` trees into `RenderedSQL(sql, params)` across `oracle`, `bigquery`, `snowflake`, `tsql`, `hive`, `spark`, and `duckdb`.[^pred-compiler]
- **Safe User Filter Clause Check (`transpile_safe_filter`, `parse_safe_sql_predicate`, and `parse_filter_tuples`)**:
  - User-supplied `--filters` clauses in validation pass through `DialectSqlEngine.transpile_safe_filter()`, `parse_safe_sql_predicate()`, and `CrossDbValidationBuilder.parse_filter_tuples()`, rejecting semicolons, SQL comments (`--`, `/*`), subqueries, set operations, and DDL/DML tokens.

## Concurrent Cross-Database Validation (`src/goe/offload/validation/`)

- **`CrossDbValidationBuilder` (`src/goe/offload/validation/ast_builder.py`)**:
  - Groups `AggregateQuestion` items (`COUNT`, `MIN`, `MAX`, `SUM`, `AVG`, `STDDEV`, `HASH_XOR`) into batched `ValidationBatchQuery` projections capped at `MAX_AGGREGATES_PER_QUERY = 64` per `SELECT` statement.
- **`CrossDbValidator` (`src/goe/offload/validation/runner.py`)**:
  - Executes source and target validation batches in parallel via `run_bounded(..., max_workers=2)`, comparing integer/decimal aggregates exactly and floating-point aggregates (`AVG`, `STDDEV`) within `DEFAULT_APPROXIMATE_TOLERANCE = 1e-6`, with optional `--diff` row-level comparison via `diff_rows_in_duckdb` (`src/goe/offload/offload_validation.py`, backed by `vertebra._duckdb.SyncDuckDBClient`).[^validator]

## SQLSpec Parameter & Named SQL Discipline

- **Pooled Vertebra SQLSpec Adapters & `NamedStatements`**:
  - Oracle dictionary, repository, and Listener queue SQL executes via `OracleDatabaseRegistry` ([`src/goe/persistence/registry.py`](../../../../src/goe/persistence/registry.py)), defaulting synchronous (`adm`, `app`) and asynchronous (`adm`) pools to `vertebra.extensions.sqlspec.adapters.oracle` (`OracleSyncConfig`, `OracleAsyncConfig`, `OraclePoolParams`) over pure-Rust TTC and falling back to `sqlspec.adapters.oracledb` only when `thick_mode=True` or opening `[proxy_schema]` sessions via `connect_proxy`. Named SQL loads from `src/goe/offload/oracle/sql/oracle_catalog.sql`, `src/goe/offload/oracle/sql/frontend_metadata.sql`, `src/goe/persistence/sql/oracle_repo.sql`, and `src/goe/listener/jobs/sql/job_queue.sql`.[^ora-registry]
  - Microsoft SQL Server frontend catalog SQL (`src/goe/offload/microsoft/mssql_frontend_api.py`, `src/goe/offload/microsoft/sql/mssql_catalog.sql`) and Azure Synapse backend SQL (`src/goe/offload/microsoft/synapse_backend_api.py`) execute via `vertebra.extensions.sqlspec.adapters.mssql` (`MSSQLSyncConfig`, `MSSQLPoolParams`) with `AzureEntraTokenProvider` support for Entra Service Principal and Managed Identity authentication.
- **Execution-Scoped Catalog Caching (`FrontendCatalogCache`)**:
  - Frontend catalog inspection caches immutable `FrozenBaseStruct` snapshots in `FrontendCatalogCache` (`src/goe/offload/frontend_cache.py`) per `(execution_id, db_type, owner, table_name)` and invalidates on DDL, partition maintenance, or statistics gathering.

[^dialect-engine]: `src/goe/offload/sql_ast/dialect_engine.py::DialectSqlEngine` — Multi-dialect SQLGlot AST engine and Oracle partition/Flashback builders.
[^pred-compiler]: `src/goe/offload/predicates/compiler.py::PredicateCompiler` — Multi-dialect compiler for `PredicateExpr` IR trees.
[^validator]: `src/goe/offload/validation/runner.py::CrossDbValidator` — Concurrent source/target aggregate and row-diff validator.
[^ora-registry]: `src/goe/persistence/registry.py::OracleDatabaseRegistry` — Pooled Vertebra SQLSpec Oracle connection registry.
