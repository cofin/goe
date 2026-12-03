---
name: goe-schema-drift-and-validation
description: Runbook for detecting frontend/backend schema drift, applying schema synchronization, and validating cross-database data integrity.
---

# GOE Schema Drift and Validation Runbook

## Detecting Schema Drift

1. Read `goe://schemas/{schema_name}/{table_name}/drift` or call `preview_schema_drift` (`GET /api/system/schemas/{schema_name}/{table_name}/drift/`).
2. Inspect the returned `SchemaDiff`:
   - `additions`: columns present in the frontend RDBMS table but absent from the backend table.
   - `widenings`: columns whose precision, scale, or length widened on the frontend.
   - `nullability_relaxations`: columns that became nullable on the frontend.
   - `partition_drops`: source partitions dropped since the previous offload.
   - `ddl_statements`: backend `ALTER TABLE` statements planned for compatible schema changes.
   - `confirmation_challenge`: signed challenge bound to `apply_schema_sync` for `{schema_name}.{table_name}`.

## Applying Schema Synchronization

1. Verify that `additions`, `widenings`, and `nullability_relaxations` are expected and review `ddl_statements` before mutating the backend table.
2. Call `apply_schema_sync` (`POST /api/orchestration/sync/`) with `owner_table="{schema_name}.{table_name}"`, `execute=true`, and the `confirmation_token` from `preview_schema_drift` (or confirm interactively via MRTR).
3. Re-read `goe://schemas/{schema_name}/{table_name}/drift` to confirm `additions`, `widenings`, `nullability_relaxations`, and `ddl_statements` are empty (and `has_drift` is `false` on `SchemaSyncExecutionResult`).

## Cross-Database Validation

1. Call `validate_table` (`POST /api/orchestration/validate/`) using `ValidateTableRequest` fields:
   - `aggregate_functions` (for example `["COUNT", "MIN", "MAX"]`), `select_columns`, `filters`, `group_bys`, `skip_boundary_check`, `frontend_parallelism`, and optional `as_of_scn` for Oracle Flashback snapshot consistency.
   - Set `include_row_diff=true` to return DuckDB row-level discrepancies in `ValidationResultSummary.differing_rows` alongside `passed` and `summary_message`.
