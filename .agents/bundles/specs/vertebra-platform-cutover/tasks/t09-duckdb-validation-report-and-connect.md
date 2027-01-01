---
type: Task
id: "vertebra-platform-cutover:t09"
chapter_id: null
title: "Migrate Validation Diff, Report, and Connect"
description: "Migrate diff_rows_in_duckdb,
  StatusReportService._aggregate_in_duckdb, and
  ConnectRunner._probe_duckdb_transport onto vertebra._duckdb.SyncDuckDBClient."
worksheet_format: compact
status: stable
state: completed
priority: P1
verification_strategy: behavior_tdd
depends_on:
  - "vertebra-platform-cutover:t08"
read_set:
  - "src/goe/offload/offload_validation.py:150-195"
  - "src/goe/report/service.py:290-345"
  - "src/goe/connect/runner.py:148-170"
  - "tests/unit/offload/test_offload_validation.py:1-140"
  - "tests/unit/report/test_service.py:1-140"
  - "tests/unit/connect/test_runner.py:1-140"
files:
  - src/goe/offload/offload_validation.py
  - src/goe/report/service.py
  - src/goe/connect/runner.py
tests:
  - tests/unit/offload/test_offload_validation.py
  - tests/unit/report/test_service.py
  - tests/unit/connect/test_runner.py
estimated_loc: 135
plan_revision: 1
plan_commit: "930a484"
state_revision: 1
claimed_by: null
claimed_at: null
commit: f7726ae
created_at: "2026-12-02T18:25:00Z"
updated_at: "2026-12-02T18:25:00Z"
sources:
  - id: val-diff
    resource: "repo:src/goe/offload/offload_validation.py::diff_rows_in_duckdb"
    title: "In-Memory DuckDB EXCEPT Row Differ"
  - id: report-svc
    resource: "repo:src/goe/report/service.py::StatusReportService"
    title: "Offload Status Report Rollup Service"
  - id: connect-runner
    resource: "repo:src/goe/connect/runner.py::ConnectRunner"
    title: "Parallel Connectivity Probe Runner"
tags:
  - duckdb
  - validation
  - report
  - connect
---

# Migrate Validation Diff, Report, and Connect

## Objective & Scope Boundary

Replace the remaining standalone `import duckdb` usages in `src/goe/offload/offload_validation.py`, `src/goe/report/service.py`, and `src/goe/connect/runner.py` with `vertebra._duckdb.SyncDuckDBClient` and `DuckDBConfig(database=":memory:")`.[^val-diff][^report-svc][^connect-runner] Preserve `diff_rows_in_duckdb` output dictionaries, `GROUP BY ROLLUP` partition totals, and `ConnectRunner` transport check output.

## Bounded Read Manifest

- `src/goe/offload/offload_validation.py:150-195`
- `src/goe/report/service.py:290-345`
- `src/goe/connect/runner.py:148-170`
- `tests/unit/offload/test_offload_validation.py:1-140`
- `tests/unit/report/test_service.py:1-140`
- `tests/unit/connect/test_runner.py:1-140`

## Contracts & Edge Cases

- In `diff_rows_in_duckdb` (`src/goe/offload/offload_validation.py`), open `SyncDuckDBClient(DuckDBConfig(database=":memory:"))`, load `source_rows` and `target_rows` via parameterized batch execution or Arrow table loading, run `SELECT * FROM source_rows EXCEPT SELECT * FROM target_rows`, and always close the client in `finally`.
- In `StatusReportService._aggregate_in_duckdb` (`src/goe/report/service.py`), open `SyncDuckDBClient(DuckDBConfig(database=":memory:"))`, populate `part_metrics`, compute `GROUP BY ROLLUP (schema_name, table_name)` sums cast to `BIGINT`, and close the client in `finally`.
- In `ConnectRunner._probe_duckdb_transport` (`src/goe/connect/runner.py`), check `module_available("vertebra._duckdb")` and execute a lightweight `:memory:` `SELECT 1` probe on `SyncDuckDBClient`, recording the DuckDB engine version in `CheckDetail` and returning `status="failed"` with a clear message when unavailable.

## Test Matrix

| Case | Input | Expected Output / Error |
| --- | --- | --- |
| Row diff with `NULL` and mismatched cells | `source_rows` and `target_rows` dicts in `diff_rows_in_duckdb` | Returns mismatched source rows as uppercase-keyed dicts; returns `[]` on empty `source_rows` |
| Status report `GROUP BY ROLLUP` | Multi-schema partition metric tuples in `_aggregate_in_duckdb` | Computes exact per-table totals and database grand totals |
| Connect DuckDB runtime probe | `vertebra._duckdb` available vs simulated missing extension | Returns `CheckResult(status="passed")` with version detail, or `status="failed"` when absent |

## Verification

- `GOOGLE_API_USE_CLIENT_CERTIFICATE=false uv run pytest tests/unit/offload/test_offload_validation.py tests/unit/report/test_service.py tests/unit/connect/test_runner.py -q --tb=short`
- `uv run ruff check src/goe/offload/offload_validation.py src/goe/report/service.py src/goe/connect/runner.py`
- `uv run mypy src/goe/offload/offload_validation.py src/goe/report/service.py src/goe/connect/runner.py`

## Acceptance Criteria

- [ ] Maps to R6: Zero `import duckdb` statements remain anywhere in `src/goe/`.
- [ ] `diff_rows_in_duckdb`, `StatusReportService._aggregate_in_duckdb`, and `ConnectRunner._probe_duckdb_transport` execute against `vertebra._duckdb.SyncDuckDBClient`.
- [ ] Validation, report, and connect unit tests, `ruff`, and `mypy` exit `0`.

[^val-diff]: `src/goe/offload/offload_validation.py::diff_rows_in_duckdb` — Cross-database validation row difference helper.
[^report-svc]: `src/goe/report/service.py::StatusReportService` — Offload status report aggregation service.
[^connect-runner]: `src/goe/connect/runner.py::ConnectRunner` — Pre-flight connectivity probe runner.
