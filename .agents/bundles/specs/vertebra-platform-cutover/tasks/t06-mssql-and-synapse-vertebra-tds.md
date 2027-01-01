---
type: Task
id: "vertebra-platform-cutover:t06"
chapter_id: null
title: "Migrate MSSQL and Synapse to Vertebra TDS"
description: "Replace mssql-python and pyodbc in MSSQLFrontendApi and
  BackendSynapseApi with pure-Rust vertebra.extensions.sqlspec.adapters.mssql."
worksheet_format: compact
status: stable
state: completed
priority: P1
verification_strategy: behavior_tdd
depends_on:
  - "vertebra-platform-cutover:t03"
read_set:
  - "src/goe/offload/microsoft/mssql_frontend_api.py:55-165"
  - "src/goe/offload/microsoft/synapse_backend_api.py:145-230"
  - "tests/unit/offload/microsoft/test_mssql_frontend_api.py:1-140"
  - "tests/unit/offload/microsoft/test_synapse_backend.py:1-140"
files:
  - src/goe/offload/microsoft/mssql_frontend_api.py
  - src/goe/offload/microsoft/synapse_backend_api.py
tests:
  - tests/unit/offload/microsoft/test_mssql_frontend_api.py
  - tests/unit/offload/microsoft/test_synapse_backend.py
estimated_loc: 140
plan_revision: 1
plan_commit: "930a484"
state_revision: 1
claimed_by: null
claimed_at: null
commit: f7726ae
created_at: "2026-12-02T18:25:00Z"
updated_at: "2026-12-02T18:25:00Z"
sources:
  - id: mssql-fe
    resource: "repo:src/goe/offload/microsoft/mssql_frontend_api.py::MSSQLFrontendApi"
    title: "Microsoft SQL Server Frontend API"
  - id: synapse-be
    resource: "repo:src/goe/offload/microsoft/synapse_backend_api.py::BackendSynapseApi"
    title: "Azure Synapse Backend API"
tags:
  - mssql
  - synapse
  - sqlspec
  - vertebra
---

# Migrate MSSQL and Synapse to Vertebra TDS

## Objective & Scope Boundary

Replace `mssql_python`, `pyodbc`, and `sqlspec.adapters.mssql_python` in `src/goe/offload/microsoft/mssql_frontend_api.py` and `src/goe/offload/microsoft/synapse_backend_api.py` with `vertebra.extensions.sqlspec.adapters.mssql` (`MSSQLSyncConfig` and `MSSQLPoolParams`). Support SQL login, Azure AD Service Principal, and Managed Identity (`FEDAUTH`) over pure-Rust TDS 7.4 without OS ODBC libraries.[^mssql-fe][^synapse-be]

## Bounded Read Manifest

- `src/goe/offload/microsoft/mssql_frontend_api.py:55-165`
- `src/goe/offload/microsoft/synapse_backend_api.py:145-230`
- `tests/unit/offload/microsoft/test_mssql_frontend_api.py:1-140`
- `tests/unit/offload/microsoft/test_synapse_backend.py:1-140`

## Contracts & Edge Cases

- In `build_mssql_config` (`src/goe/offload/microsoft/mssql_frontend_api.py`), load `vertebra.extensions.sqlspec.adapters.mssql` via `ensure_module("vertebra.extensions.sqlspec.adapters.mssql", extra="sql_server")` and build `MSSQLSyncConfig(connection_config=MSSQLPoolParams(host=server, port=int(port), database=database, user=username, password=password, trust_server_certificate=True, application_name=appname), observability_config=build_db_observability_config())`.
- In `build_synapse_mssql_config` (`src/goe/offload/microsoft/synapse_backend_api.py`), load `vertebra.extensions.sqlspec.adapters.mssql` via `ensure_module("vertebra.extensions.sqlspec.adapters.mssql", extra="synapse")` and map `SYNAPSE_USER_PASS_AUTH_MECHANISMS` (decrypting `synapse_pass` when `password_decryptor` is provided), `SYNAPSE_AUTH_MECHANISM_AD_SERVICE_PRINCIPAL` (`client_id` / `client_secret` Entra `FEDAUTH`), and `SYNAPSE_AUTH_MECHANISM_AD_MSI` (Managed Identity `client_id` `FEDAUTH`) onto `MSSQLPoolParams` with `encrypt=True`, `trust_server_certificate=False`, `connect_timeout=30`, and `autocommit=True`.
- Preserve `select_to_arrow` numeric sampling and `NamedStatements` catalog execution on `MSSQLFrontendApi` and `BackendSynapseApi`.

## Test Matrix

| Case | Input | Expected Output / Error |
| --- | --- | --- |
| MSSQL SQL login config | `build_mssql_config("sqlhost", 1433, "salesdb", "sa", "secret")` | Returns `MSSQLSyncConfig` bound to `MSSQLPoolParams` with `port=1433` and `trust_server_certificate=True` |
| Synapse SQL login with decryptor | `synapse_auth_mechanism` in user/pass set + `password_decryptor` | Decrypts password and builds `MSSQLSyncConfig` with `encrypt=True` and `autocommit=True` |
| Synapse Entra Service Principal & MSI | `AD_SERVICE_PRINCIPAL` and `AD_MSI` options | Populates `FEDAUTH` authentication fields on `MSSQLPoolParams` without importing `pyodbc` or `mssql_python` |
| Missing `vertebra-core[mssql]` extra | Simulated missing module in `ensure_module` | Raises `MissingOptionalDependencyError` citing `sql_server` or `synapse` extra |

## Verification

- `GOOGLE_API_USE_CLIENT_CERTIFICATE=false uv run pytest tests/unit/offload/microsoft/test_mssql_frontend_api.py tests/unit/offload/microsoft/test_synapse_backend.py -q --tb=short`
- `uv run ruff check src/goe/offload/microsoft/mssql_frontend_api.py src/goe/offload/microsoft/synapse_backend_api.py`
- `uv run mypy src/goe/offload/microsoft/mssql_frontend_api.py src/goe/offload/microsoft/synapse_backend_api.py`

## Acceptance Criteria

- [ ] Maps to R5: `MSSQLFrontendApi` and `BackendSynapseApi` construct `MSSQLSyncConfig` and `MSSQLPoolParams` from `vertebra.extensions.sqlspec.adapters.mssql`.
- [ ] Zero references to `mssql_python` or `pyodbc` remain in `src/goe/offload/microsoft/`.
- [ ] Microsoft frontend and Synapse backend unit tests, `ruff`, and `mypy` exit `0`.

[^mssql-fe]: `src/goe/offload/microsoft/mssql_frontend_api.py::MSSQLFrontendApi` — SQL Server catalog, sampling, and session facade.
[^synapse-be]: `src/goe/offload/microsoft/synapse_backend_api.py::BackendSynapseApi` — Azure Synapse backend DDL and load adapter.
