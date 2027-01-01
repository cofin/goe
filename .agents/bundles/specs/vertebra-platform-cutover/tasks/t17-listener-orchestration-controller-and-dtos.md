---
type: Task
id: "vertebra-platform-cutover:t17"
chapter_id: null
title: "Migrate Orchestration Controller and Request Schemas"
description: "Migrate OrchestrationController onto native vertebra routing and
  vertebra.agent.mcp, add present_table, set requires_confirmation=True on
  mutating tools, and update DTO schemas."
worksheet_format: compact
status: stable
state: completed
priority: P1
verification_strategy: behavior_tdd
depends_on:
  - "vertebra-platform-cutover:t14"
  - "vertebra-platform-cutover:t15"
read_set:
  - "src/goe/listener/controllers/orchestration.py:1-408"
  - "src/goe/listener/schemas.py:1-120"
  - "tests/unit/listener/test_orchestration_controllers.py:1-160"
  - "tests/unit/listener/test_offload_options_schema.py:1-163"
files:
  - src/goe/listener/schemas.py
  - src/goe/listener/controllers/orchestration.py
tests:
  - tests/unit/listener/test_orchestration_controllers.py
  - tests/unit/listener/test_offload_options_schema.py
estimated_loc: 215
plan_revision: 1
plan_commit: "930a484"
state_revision: 1
claimed_by: null
claimed_at: null
commit: f7726ae
created_at: "2026-12-02T18:25:00Z"
updated_at: "2026-12-02T18:25:00Z"
sources:
  - id: orch-ctrl
    resource: "repo:src/goe/listener/controllers/orchestration.py::OrchestrationCon\
      troller"
    title: "Listener Orchestration REST and MCP Controller"
  - id: listener-schemas
    resource: "repo:src/goe/listener/schemas.py::OffloadOptions"
    title: "Listener FrozenBaseStruct Request and Response Schemas"
tags:
  - listener
  - orchestration
  - mcp
  - vertebra
---

# Migrate Orchestration Controller and Request Schemas

## Objective & Scope Boundary

Migrate `OrchestrationController` (`src/goe/listener/controllers/orchestration.py`) from `litestar`, `litestar_security`, and `litestar_mcp` to native `vertebra` routing and `vertebra.agent.mcp` (`@mcp_tool`, `ResourceLinkContent`, `MCPToolResult`). Add `PresentTableRequest` in `src/goe/listener/schemas.py`, expose `present_table` (`POST /api/orchestration/present/`), mark mutating tools `requires_confirmation=True`, and reference `GOE_QUEUE_JOBS`.[^orch-ctrl][^listener-schemas]

## Bounded Read Manifest

- `src/goe/listener/controllers/orchestration.py:1-408`
- `src/goe/listener/schemas.py:1-120`
- `tests/unit/listener/test_orchestration_controllers.py:1-160`
- `tests/unit/listener/test_offload_options_schema.py:1-163`

## Contracts & Edge Cases

- Add `PresentTableRequest(FrozenBaseStruct, frozen=True)` (`owner_table: str`, `execute: bool = True`, `confirmation_token: str | None = None`) in `src/goe/listener/schemas.py` (and re-export `CacheInvalidationRequest` / `CacheInvalidationResponse` or define shared DTOs cleanly in `schemas.py`).
- Add `@post("/present/")` + `@mcp_tool("present_table", requires_confirmation=True, annotations=DESTRUCTIVE_TOOL_ANNOTATIONS, ...)` on `OrchestrationController`, validating `owner_table`, checking `utils.orchestrate.check_for_running_command`, enqueueing `{"command_type": "present", "owner_table": ..., "execute": ...}` via `job_store.enqueue`, and returning `CommandScheduled` (or `409` on `DuplicateActiveTableJobError`).
- Declare `requires_confirmation=True` on `@mcp_tool` definitions for `execute_offload`, `present_table`, `apply_schema_sync`, and `cancel_offload_job`, honoring both `AgentRuntime.confirmation_gate` / `MRTRManager` challenges and signed `confirmation_token` verification while leaving direct HTTP REST `POST` calls unchallenged.
- Replace `MCPResourceLink` with `ResourceLinkContent` for `goe://jobs/{id}` and `goe://executions/{id}/log` links, and update `cancel_offload_job` `agent_instructions` to reference `GOE_QUEUE_JOBS`.

## Test Matrix

| Case | Input | Expected Output / Error |
| --- | --- | --- |
| `POST /api/orchestration/offload/` & `/present/` | Valid `OffloadOptions` / `PresentTableRequest` vs duplicate active table | Enqueues job returning `CommandScheduled` (`execution_id`); returns `409` with `existing_execution_id` on duplicate |
| Mutating MCP tool metadata | Inspect `@mcp_tool` metadata on `execute_offload`, `present_table`, `apply_schema_sync`, `cancel_offload_job` | All four declare `requires_confirmation=True` and reference `GOE_QUEUE_JOBS` (zero `GOE_LISTENER_JOBS`) |
| Execution log & `ResourceLinkContent` | `GET /executions/{id}/execution-log/link/` and invalid UUID `:id` | Returns `ResourceLinkContent` for valid UUID; returns `400` on malformed UUID |
| `OffloadOptions` alias normalization | Legacy alias keys in `POST /api/orchestration/offload/` | Normalizes to `EXPECTED_OFFLOAD_ARGS` without `litestar` test client dependencies |

## Verification

- `GOOGLE_API_USE_CLIENT_CERTIFICATE=false uv run pytest tests/unit/listener/test_orchestration_controllers.py tests/unit/listener/test_offload_options_schema.py -q --tb=short`
- `uv run ruff check src/goe/listener/schemas.py src/goe/listener/controllers/orchestration.py tests/unit/listener/test_orchestration_controllers.py tests/unit/listener/test_offload_options_schema.py`
- `uv run mypy src/goe/listener/schemas.py src/goe/listener/controllers/orchestration.py`

## Acceptance Criteria

- [ ] Maps to R12: `OrchestrationController` uses native `vertebra` and `vertebra.agent.mcp` primitives with zero `litestar*` imports.
- [ ] `present_table` is implemented alongside `execute_offload`, `apply_schema_sync`, and `cancel_offload_job` with `requires_confirmation=True`.
- [ ] `test_orchestration_controllers.py`, `test_offload_options_schema.py`, `ruff`, and strict `mypy` exit `0`.

[^orch-ctrl]: `src/goe/listener/controllers/orchestration.py::OrchestrationController` — `/api/orchestration` execution, preview, sync, validation, and job endpoints.
[^listener-schemas]: `src/goe/listener/schemas.py::OffloadOptions` — Listener DTO models for REST and MCP payloads.
