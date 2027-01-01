---
type: Task
id: "vertebra-platform-cutover:t21"
chapter_id: null
title: "Enforce Retired-SDK Check and Listener Mypy"
description: "Add retired-sdk-boundary and updated oracledb-boundary rules in
  tools/verify_architecture.py, update architecture_baseline.toml, and enable
  strict mypy on goe.listener.*."
worksheet_format: compact
status: stable
state: completed
priority: P1
verification_strategy: static_validation
depends_on:
  - "vertebra-platform-cutover:t03"
  - "vertebra-platform-cutover:t05"
  - "vertebra-platform-cutover:t06"
  - "vertebra-platform-cutover:t08"
  - "vertebra-platform-cutover:t09"
  - "vertebra-platform-cutover:t10"
  - "vertebra-platform-cutover:t20"
read_set:
  - "tools/verify_architecture.py:1-220"
  - "tools/architecture_baseline.toml:1-25"
  - "pyproject.toml:300-325"
  - "tests/unit/tools/test_verify_architecture.py:1-160"
  - "tests/unit/cli/test_cli_root.py:70-115"
files:
  - tools/verify_architecture.py
  - tools/architecture_baseline.toml
  - pyproject.toml
tests:
  - tests/unit/tools/test_verify_architecture.py
  - tests/unit/cli/test_cli_root.py
  - tests/unit/offload/test_registry.py
estimated_loc: 155
plan_revision: 1
plan_commit: "930a484"
state_revision: 1
claimed_by: null
claimed_at: null
commit: f7726ae
created_at: "2026-12-02T18:25:00Z"
updated_at: "2026-12-02T18:25:00Z"
sources:
  - id: arch-check
    resource: "repo:tools/verify_architecture.py::scan_paths"
    title: "AST and Token Architecture Boundary Verifier"
  - id: pyproject
    resource: "repo:pyproject.toml::project"
    title: "GOE Build System and Strict Mypy Overrides"
tags:
  - architecture
  - typing
  - lint
  - vertebra
---

# Enforce Retired-SDK Check and Listener Mypy

## Objective & Scope Boundary

Add `retired-sdk-boundary` and expand `oracledb-boundary` in `tools/verify_architecture.py` with an empty `[retired-sdk-boundary]` section in `tools/architecture_baseline.toml`. Add `"goe.listener.*"` to strict `[[tool.mypy.overrides]]` in `pyproject.toml`, and verify that `src/goe/` and `tests/unit/` pass all seven AST/token checks.[^arch-check][^pyproject]

## Bounded Read Manifest

- `tools/verify_architecture.py:1-220`
- `tools/architecture_baseline.toml:1-25`
- `pyproject.toml:300-325`
- `tests/unit/tools/test_verify_architecture.py:1-160`
- `tests/unit/cli/test_cli_root.py:70-115`

## Contracts & Edge Cases

- Add `"retired-sdk-boundary"` to `RULE_NAMES` in `tools/verify_architecture.py` and `[retired-sdk-boundary]\nfiles = []` in `tools/architecture_baseline.toml`.
- `retired-sdk-boundary` rejects AST `import` / `from ... import` statements (plus `ensure_module(...)` and `import_optional(...)` string-literal arguments) targeting `litestar`, `litestar_security`, `litestar_autowire`, `litestar_mcp`, `litestar_granian`, `httpx2`, `httptools`, `boto3`, `botocore`, `azure.storage`, `google.cloud.storage`, `google.cloud.bigquery_storage_v1`, `mssql_python`, `pyodbc`, and standalone `duckdb` across `src/goe/` and `tests/unit/`.
- Update `oracledb-boundary` to govern both `oracledb` and `vertebra._oracle`, allowing them only inside `src/goe/persistence/oracle/`, `src/goe/offload/oracle/`, `src/goe/offload/transport/arrow_extractor.py`, and `src/goe/persistence/registry.py`.
- Add `"goe.listener.*"` to `[[tool.mypy.overrides]]` in `pyproject.toml`, and extend `tests/unit/cli/test_cli_root.py` to assert root CLI startup does not eagerly import `vertebra.supervisor` or `vertebra.agent`.

## Test Matrix

| Case | Input | Expected Output / Error |
| --- | --- | --- |
| Seeded retired SDK import | Temporary `src/goe/foo.py` importing `litestar`, `boto3`, `azure.storage.blob`, `pyodbc`, or `duckdb` | `scan_paths` reports `ArchitectureViolation(rule="retired-sdk-boundary")` |
| Seeded dynamic `ensure_module` call | `ensure_module("mssql_python")` or `import_optional("google.cloud.bigquery_storage_v1")` | `scan_paths` reports `ArchitectureViolation(rule="retired-sdk-boundary")` |
| `vertebra._oracle` boundary | `from vertebra import _oracle` in `arrow_extractor.py` vs `src/goe/report/service.py` | Allowed in `arrow_extractor.py`; flagged as `oracledb-boundary` in `report/service.py` |
| Repository-wide lint & unit suite | `make lint` and `make test-unit` | Exits `0` with zero violations and strict `mypy` clean across `goe.listener.*` |

## Verification

- `uv run python tools/verify_architecture.py`
- `GOOGLE_API_USE_CLIENT_CERTIFICATE=false uv run pytest tests/unit/tools/test_verify_architecture.py tests/unit/cli/test_cli_root.py -q --tb=short`
- `make lint`

## Acceptance Criteria

- [ ] Maps to R2: `tools/verify_architecture.py` enforces all 7 rules (`raw-json`, `sqlglot-boundary`, `oracledb-boundary`, `retired-sdk-boundary`, `nested-import`, `member-ordering`, `inline-comment`) with zero baseline suppressions.
- [ ] `goe.listener.*` passes strict `mypy src/goe` under `[[tool.mypy.overrides]]`.
- [ ] `make lint` and focused unit tests exit `0`.

[^arch-check]: `tools/verify_architecture.py::scan_paths` — AST and token architecture verifier for `src/goe/` and `tests/unit/`.
[^pyproject]: `pyproject.toml::project` — Project configuration and strict `mypy` override list.
