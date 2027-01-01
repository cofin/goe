---
type: Task
id: "vertebra-platform-cutover:t20"
chapter_id: null
title: "Migrate Listener CLI to vtb and SyncHttpClient"
description: "Update goe listener {start,worker,status,mcp} in
  src/goe/cli/commands/listener.py onto vtb, SyncHttpClient, run_stdio_server,
  and run_stdio_http_bridge, and delete legacy asgi.py."
worksheet_format: compact
status: stable
state: completed
priority: P1
verification_strategy: behavior_tdd
depends_on:
  - "vertebra-platform-cutover:t19"
read_set:
  - "src/goe/cli/commands/listener.py:1-280"
  - "src/goe/cli/commands/listener.py:281-636"
  - "src/goe/listener/asgi.py:1-16"
  - "tests/unit/cli/test_listener_command.py:1-160"
  - "tests/unit/listener/test_listener_cli_vertebra.py:1-138"
files:
  - src/goe/cli/commands/listener.py
  - src/goe/listener/asgi.py
tests:
  - tests/unit/cli/test_listener_command.py
  - tests/unit/listener/test_listener_cli_vertebra.py
  - tests/unit/listener/test_asgi.py
estimated_loc: 225
plan_revision: 1
plan_commit: "930a484"
state_revision: 1
claimed_by: null
claimed_at: null
commit: f7726ae
created_at: "2026-12-02T18:25:00Z"
updated_at: "2026-12-02T18:25:00Z"
sources:
  - id: listener-cli
    resource: "repo:src/goe/cli/commands/listener.py::listener"
    title: "Listener CLI Command Group"
  - id: legacy-asgi
    resource: "src/goe/listener/asgi.py::app"
    title: "Legacy Listener ASGI Entrypoint"
tags:
  - cli
  - listener
  - mcp
  - vertebra
---

# Migrate Listener CLI to vtb and SyncHttpClient

## Objective & Scope Boundary

Migrate `src/goe/cli/commands/listener.py` off `httpx2`, `litestar_mcp`, `vertebra_gate`, and `goe.listener.asgi` onto `verify_listener_runtime()`, `os.execvpe` `vtb run goe.listener.app:create_app`, `SyncHttpClient`, `run_stdio_server`, `run_stdio_http_bridge`, and `AgentPlugin.mcp_registry`.[^listener-cli] Delete the retired `src/goe/listener/asgi.py` shim and `tests/unit/listener/test_asgi.py`.[^legacy-asgi]

## Bounded Read Manifest

- `src/goe/cli/commands/listener.py:1-280`
- `src/goe/cli/commands/listener.py:281-636`
- `src/goe/listener/asgi.py:1-16`
- `tests/unit/cli/test_listener_command.py:1-160`
- `tests/unit/listener/test_listener_cli_vertebra.py:1-138`

## Contracts & Edge Cases

- `goe listener start` calls `verify_listener_runtime(require_passed=True)`, exports `settings.to_server_env(os.environ)`, builds argv via `build_server_launch_command` (`vtb run goe.listener.app:create_app` with `--host`, `--port`, `--workers`, `--topology`, `--with-workers` / `--no-workers`, `--drain-timeout`, `--tls-cert`, `--tls-key`, `--zpages`, `--reload`), and replaces the current process via `os.execvpe(cmd[0], cmd, env)`.
- Add `goe listener worker` invoking `verify_listener_runtime(require_passed=True)` and `os.execvpe` into `build_worker_launch_command` (`vtb run goe.listener.app:create_app --worker-only` with `--queues`, `--concurrency`, `--drain-timeout`, and `--health-port`).
- `goe listener status` probes `/api/system/status/` and `/api/system/config/` using `vertebra.utils.http_client.SyncHttpClient` (`timeout=2.0`, `x-goe-console-key` header when `settings.shared_token` is set), exiting `1` on network error or non-`200` status.
- `goe listener mcp stdio` invokes `vertebra.agent.mcp.run_stdio_server` with stdout log handlers redirected to `sys.stderr`.
- `goe listener mcp bridge` invokes `vertebra.agent.mcp.run_stdio_http_bridge` supporting both `StaticTokenSource` (`--bearer-env` / `settings.shared_token`) and Cloud Run `OidcTokenSource` (`--oidc-audience`).
- `goe listener mcp inspect` reads tools, `goe://` resources, RFC 6570 resource templates, prompts, and skills from `AgentPlugin.mcp_registry` and `skill_catalog` without starting background workers.

## Test Matrix

| Case | Input | Expected Output / Error |
| --- | --- | --- |
| `goe listener start` `--with-workers` / `--no-workers` | CLI invocation with mocked `verify_listener_runtime` and `os.execvpe` | Verifies runtime and calls `os.execvpe` with `vtb run goe.listener.app:create_app` and `to_server_env` |
| `goe listener worker` | `--queues default,priority --concurrency 4 --health-port 8081` | Calls `os.execvpe` with `vtb run goe.listener.app:create_app --worker-only` and queue/health flags |
| `goe listener status` | Healthy `200` vs `401` config probe vs connection error on `SyncHttpClient` | Exits `0` when healthy; exits `1` on `401` or unreachable server |
| `goe listener mcp {stdio,bridge,inspect}` | `--json` inspect, stdio launch, and bridge with `StaticTokenSource` vs `OidcTokenSource` | Emits sorted catalog JSON and passes exact auth sources to Vertebra MCP runners |

## Verification

- `GOOGLE_API_USE_CLIENT_CERTIFICATE=false uv run pytest tests/unit/cli/test_listener_command.py tests/unit/listener/test_listener_cli_vertebra.py -q --tb=short`
- `uv run ruff check src/goe/cli/commands/listener.py tests/unit/cli/test_listener_command.py tests/unit/listener/test_listener_cli_vertebra.py`
- `uv run mypy src/goe/cli/commands/listener.py`

## Acceptance Criteria

- [ ] Maps to R13: `src/goe/cli/commands/listener.py` uses `vtb`, `SyncHttpClient`, `run_stdio_server`, `run_stdio_http_bridge`, and `AgentPlugin` with zero `httpx2` or `litestar_mcp` references.
- [ ] `src/goe/listener/asgi.py` and `tests/unit/listener/test_asgi.py` are deleted.
- [ ] CLI unit tests, `ruff`, and `mypy` exit `0`.

[^listener-cli]: `src/goe/cli/commands/listener.py::listener` — `goe listener` CLI group for server, worker, status, and MCP commands.
[^legacy-asgi]: `src/goe/listener/asgi.py::app` — Retired Litestar ASGI module removed in this task.
