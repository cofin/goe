---
type: Task
id: "vertebra-platform-cutover:t01"
chapter_id: null
title: "Switch Build Backend and Vertebra Dependencies"
description: "Migrate pyproject.toml to uv_build, add vertebra-core>=0.8.0 and
  sqlspec>=0.74.2, remove retired SDKs, refresh uv.lock, and update dependency
  metadata tests."
worksheet_format: compact
status: stable
state: completed
priority: P1
verification_strategy: static_validation
depends_on: []
read_set:
  - "pyproject.toml:1-165"
  - "tests/unit/offload/microsoft/test_mssql_source_table.py:175-191"
  - "tests/unit/offload/test_registry.py:30-55"
  - "tests/unit/test_functions.py:260-285"
files:
  - pyproject.toml
  - uv.lock
tests:
  - tests/unit/offload/microsoft/test_mssql_source_table.py
  - tests/unit/test_functions.py
estimated_loc: 120
plan_revision: 1
plan_commit: "930a484"
state_revision: 1
claimed_by: null
claimed_at: null
commit: f7726ae
created_at: "2026-12-02T18:25:00Z"
updated_at: "2026-12-02T18:25:00Z"
sources:
  - id: pyproject
    resource: "repo:pyproject.toml::project"
    title: "GOE Build System and Dependency Manifest"
tags:
  - packaging
  - dependencies
  - vertebra
---

# Switch Build Backend and Vertebra Dependencies

## Objective & Scope Boundary

Switch GOE package builds from `hatchling` to `uv_build` and add `vertebra-core>=0.8.0` plus `sqlspec>=0.74.2`. Remove retired web, HTTP, storage, ODBC, and standalone DuckDB packages.[^pyproject] Keep `google-cloud-bigquery`, `google-cloud-kms`, and `oracledb` for control-plane and thick/proxy paths. Leave `[[tool.mypy.overrides]]` Listener tightening to `t21` after Listener modules migrate.

## Bounded Read Manifest

- `pyproject.toml:1-165`
- `tests/unit/offload/microsoft/test_mssql_source_table.py:175-191`
- `tests/unit/offload/test_registry.py:30-55`
- `tests/unit/test_functions.py:260-285`

## Contracts & Edge Cases

- `[build-system]` sets `requires = ["uv_build>=0.13.0,<0.14.0"]` and `build-backend = "uv_build"`, adds `[tool.uv.build-backend]` with `module-name = "goe"`, and deletes all `[tool.hatch.*]` tables.
- `[project.dependencies]` adds `"vertebra-core[oracle,bigquery,duckdb,storage,uvloop]>=0.8.0"` and `"certifi>=2024.8.30"`, upgrades `"sqlspec[performance,oracledb]>=0.74.2"`, and removes `"google-cloud-storage"`, `"boto3"`, `"azure-storage-blob"`, `"httptools"`, `"httpx2>=2.16.0"`, `"litestar>=2.25.0"`, `"litestar-security>=0.6.0"`, `"litestar-autowire>=0.2.0"`, and `"litestar-mcp>=0.16.0"`.
- `[project.optional-dependencies]` sets `sql_server = ["vertebra-core[mssql]>=0.8.0"]`, `mssql = ["vertebra-core[mssql]>=0.8.0"]`, `synapse = ["vertebra-core[mssql]>=0.8.0"]`, `sqlspec = ["sqlspec[performance,oracledb]>=0.74.2"]`, `otel = ["vertebra-core[opentelemetry]>=0.8.0", "opentelemetry-sdk>=1.40.0", "opentelemetry-exporter-otlp-proto-grpc>=1.40.0", "opentelemetry-exporter-otlp-proto-http>=1.40.0"]`, and updates `all` to replace `mssql-python`, `pyodbc`, and old `sqlspec` extras.
- `[dependency-groups] test` removes `"opentelemetry-instrumentation-asgi>=0.61b0"`, and `uv lock` refreshes `uv.lock`.
- Update `_EXTRA_PROBE_MODULES` in `tests/unit/offload/test_registry.py`, `test_pyproject_declares_mssql_python_and_not_pymssql` (renamed for `vertebra-core[mssql]`) in `tests/unit/offload/microsoft/test_mssql_source_table.py`, and optional dependency predicates in `tests/unit/test_functions.py`.

## Test Matrix

| Case | Input | Expected Output / Error |
| --- | --- | --- |
| Build backend metadata | Parse `pyproject.toml` with `tomllib` | `build-backend == "uv_build"` and `tool.uv.build-backend.module-name == "goe"` |
| Retired SDK absence | Inspect `[project.dependencies]` and `[project.optional-dependencies]` | Zero `litestar*`, `httpx2`, `httptools`, `boto3`, `azure-storage-blob`, `google-cloud-storage`, `mssql-python`, `pyodbc`, or `duckdb` entries |
| Wheel assembly | Run `uv build --wheel --clear` | Emits `dist/goe_framework-*.whl` containing `goe/` package modules |

## Verification

- `uv lock && uv build --wheel --clear`
- `GOOGLE_API_USE_CLIENT_CERTIFICATE=false uv run pytest tests/unit/offload/microsoft/test_mssql_source_table.py tests/unit/offload/test_registry.py -q --tb=short`
- `uv run ruff check tests/unit/offload/microsoft/test_mssql_source_table.py tests/unit/offload/test_registry.py tests/unit/test_functions.py`

## Acceptance Criteria

- [ ] Maps to R1: `pyproject.toml` uses `uv_build>=0.13.0,<0.14.0` and declares `vertebra-core>=0.8.0`, `certifi>=2024.8.30`, and `sqlspec[performance,oracledb]>=0.74.2`.
- [ ] All retired web, HTTP, cloud storage, ODBC, ASGI telemetry, and standalone DuckDB entries are removed from `pyproject.toml` and `uv.lock`.
- [ ] `uv build --wheel --clear` and updated metadata unit tests exit `0`.

[^pyproject]: `pyproject.toml::project` — Build backend, dependencies, optional extras, and dependency groups.
