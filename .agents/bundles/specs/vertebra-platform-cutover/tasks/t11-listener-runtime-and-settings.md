---
type: Task
id: "vertebra-platform-cutover:t11"
chapter_id: null
title: "Replace Listener Runtime Check and Server Settings"
description: "Delete vertebra_gate.py, implement src/goe/listener/runtime.py for
  vtb server/worker verification and launch commands, and update
  ListenerSettings with to_server_env and shm/IAP/worker fields."
worksheet_format: compact
status: stable
state: completed
priority: P1
verification_strategy: behavior_tdd
depends_on:
  - "vertebra-platform-cutover:t01"
read_set:
  - "src/goe/listener/vertebra_gate.py:1-120"
  - "src/goe/listener/config/application.py:1-204"
  - "tests/unit/listener/test_settings.py:1-120"
files:
  - src/goe/listener/vertebra_gate.py
  - src/goe/listener/runtime.py
  - src/goe/listener/config/application.py
tests:
  - tests/unit/listener/test_vertebra_gate.py
  - tests/unit/listener/test_runtime.py
  - tests/unit/listener/test_settings.py
estimated_loc: 195
plan_revision: 1
plan_commit: "930a484"
state_revision: 1
claimed_by: null
claimed_at: null
commit: f7726ae
created_at: "2026-12-02T18:25:00Z"
updated_at: "2026-12-02T18:25:00Z"
sources:
  - id: legacy-check
    resource: "src/goe/listener/vertebra_gate.py::verify_vertebra_runtime_gate"
    title: "Legacy Vertebra ASGI Release Verification"
  - id: listener-cfg
    resource: "repo:src/goe/listener/config/application.py::ListenerSettings"
    title: "Immutable Listener Configuration Settings"
tags:
  - listener
  - runtime
  - configuration
  - vertebra
---

# Replace Listener Runtime Check and Server Settings

## Objective & Scope Boundary

Delete `src/goe/listener/vertebra_gate.py` and `tests/unit/listener/test_vertebra_gate.py`, and create `src/goe/listener/runtime.py` to verify `vertebra-core>=0.8.0` readiness and build `vtb` launch commands. Update `ListenerSettings` (`src/goe/listener/config/application.py`) with `to_server_env`, shared-memory cache URLs, Cloud Run IAP flags, and `with_workers`.[^legacy-check][^listener-cfg]

## Bounded Read Manifest

- `src/goe/listener/vertebra_gate.py:1-120`
- `src/goe/listener/config/application.py:1-204`
- `tests/unit/listener/test_settings.py:1-120`

## Contracts & Edge Cases

- `src/goe/listener/runtime.py` defines `RuntimeCriterionResult(FrozenBaseStruct, frozen=True)`, `ListenerRuntimeReport(FrozenBaseStruct, frozen=True)`, and `ListenerRuntimeError(GOEError)`.
- `verify_listener_runtime(*, require_passed: bool = True) -> ListenerRuntimeReport` checks `vertebra-core>=0.8.0` metadata, `vertebra._vertebra`, bundled `vertebra/bin/vertebra-server` (or `vtb`), and `vertebra.supervisor`. It raises `ListenerRuntimeError` when `require_passed=True` and any check fails.
- `build_server_launch_command(...) -> list[str]` builds `vtb run <app_target>` (default `"goe.listener.app:create_app"`) with `--host`, `--port`, `--workers`, `--threads`, `--topology`, `--drain-timeout`, `--with-workers` (when `with_workers=True`), `--tls-cert`/`--tls-key`, `--zpages`, and `--reload` without `--interface asgi`.
- `build_worker_launch_command(...) -> list[str]` builds `vtb run <app_target> --worker-only` (or `vtb workers run`) with `--queues`, `--concurrency`, `--drain-timeout`, and optional `--health-port`.
- `ListenerSettings` renames `to_vertebra_env` to `to_server_env` (removing `to_vertebra_env`) and adds `cache_url: str = "shm://goe-listener-cache"` (`OFFLOAD_LISTENER_CACHE_URL`), `mcp_task_cache_url: str = "shm://goe-mcp-tasks"` (`OFFLOAD_LISTENER_MCP_TASK_CACHE_URL`), `enable_iap: bool = False` (`OFFLOAD_LISTENER_ENABLE_IAP`), `jwt_audience: str | None = None` (`OFFLOAD_LISTENER_JWT_AUDIENCE`), and `with_workers: bool = True` (`OFFLOAD_LISTENER_WITH_WORKERS`).

## Test Matrix

| Case | Input | Expected Output / Error |
| --- | --- | --- |
| Healthy `verify_listener_runtime` | Installed `vertebra-core>=0.8.0` or injected valid runtime metadata/binary | Returns `ListenerRuntimeReport(passed=True)` with `binary_path` |
| Missing `vertebra-server` or `< 0.8.0` | Simulated missing binary or old version with `require_passed=True` | Raises `ListenerRuntimeError` listing failed criterion IDs |
| Server and worker launch commands | `with_workers=True` vs `with_workers=False` vs `build_worker_launch_command` | Emits exact `vtb run goe.listener.app:create_app` CLI argv lists |
| `ListenerSettings.to_server_env` | Custom env overrides (`OFFLOAD_LISTENER_CACHE_URL`, `OFFLOAD_LISTENER_ENABLE_IAP`, `VERTEBRA_PORT`) | Preserves caller `VERTEBRA_*` keys and populates new cache, IAP, and worker fields |

## Verification

- `GOOGLE_API_USE_CLIENT_CERTIFICATE=false uv run pytest tests/unit/listener/test_runtime.py tests/unit/listener/test_settings.py -q --tb=short`
- `uv run ruff check src/goe/listener/runtime.py src/goe/listener/config/application.py tests/unit/listener/test_runtime.py tests/unit/listener/test_settings.py`
- `uv run mypy src/goe/listener/runtime.py src/goe/listener/config/application.py`

## Acceptance Criteria

- [ ] Maps to R8: `vertebra_gate.py` and `test_vertebra_gate.py` are deleted and replaced by `runtime.py` and `test_runtime.py`.
- [ ] `ListenerSettings` exposes `to_server_env`, `cache_url`, `mcp_task_cache_url`, `enable_iap`, `jwt_audience`, and `with_workers` with zero `to_vertebra_env` shim.
- [ ] Runtime and settings unit tests, `ruff`, and `mypy` exit `0`.

[^legacy-check]: `src/goe/listener/vertebra_gate.py::verify_vertebra_runtime_gate` — Legacy ASGI runtime verification module removed in this task.
[^listener-cfg]: `src/goe/listener/config/application.py::ListenerSettings` — Frozen Listener settings model and server environment exporter.
