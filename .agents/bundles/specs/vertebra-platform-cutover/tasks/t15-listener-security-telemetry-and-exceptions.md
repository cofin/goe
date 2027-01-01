---
type: Task
id: "vertebra-platform-cutover:t15"
chapter_id: null
title: "Migrate SecurityPlugin, TelemetryPlugin, and Exceptions"
description: "Replace litestar_security, litestar.plugins.opentelemetry, and
  litestar.exceptions across security.py, telemetry.py, and
  exceptions/handlers.py with native Vertebra plugins and problem-details
  handlers."
worksheet_format: compact
status: stable
state: completed
priority: P1
verification_strategy: behavior_tdd
depends_on:
  - "vertebra-platform-cutover:t11"
read_set:
  - "src/goe/listener/security.py:1-115"
  - "src/goe/listener/telemetry.py:1-91"
  - "src/goe/listener/exceptions/handlers.py:1-91"
  - "tests/unit/observability/test_listener_telemetry.py:1-140"
files:
  - src/goe/listener/security.py
  - src/goe/listener/telemetry.py
  - src/goe/listener/exceptions/handlers.py
tests:
  - tests/unit/observability/test_listener_telemetry.py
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
  - id: listener-sec
    resource: "repo:src/goe/listener/security.py::build_security_config"
    title: "Listener Authentication and Security Configuration"
  - id: listener-tel
    resource: "repo:src/goe/listener/telemetry.py::build_listener_otel_plugin"
    title: "Listener OpenTelemetry Plugin and MCP Span Hooks"
  - id: listener-exc
    resource: "repo:src/goe/listener/exceptions/handlers.py::ApplicationError"
    title: "Listener HTTP Exception Classes and Error Handlers"
tags:
  - listener
  - security
  - observability
  - vertebra
---

# Migrate SecurityPlugin, TelemetryPlugin, and Exceptions

## Objective & Scope Boundary

Migrate `src/goe/listener/security.py`, `src/goe/listener/telemetry.py`, and `src/goe/listener/exceptions/handlers.py` off `litestar` and `litestar_security` onto native `vertebra` security, telemetry, and problem-details primitives. Enforce constant-time shared-token checks across `x-goe-console-key` and `Authorization: Bearer`, optional IAP, rate limits, excluded paths, and `CallerIdentity` propagation.[^listener-sec][^listener-tel][^listener-exc]

## Bounded Read Manifest

- `src/goe/listener/security.py:1-115`
- `src/goe/listener/telemetry.py:1-91`
- `src/goe/listener/exceptions/handlers.py:1-91`
- `tests/unit/observability/test_listener_telemetry.py:1-140`

## Contracts & Edge Cases

- `src/goe/listener/security.py` exports `API_KEY_HEADER = "x-goe-console-key"`, `PUBLIC_EXCLUDE_PATHS = ("/api/system/status", "/api/system/status/", "/docs", "/schema", "/schema/swagger", "/schema/openapi.json", "/health", "/healthz", "/readyz", "/.well-known/mcp.json")`, `build_security_config`, `build_security_plugin`, and `ListenerIdentitySource` (`IdentitySource` resolving `CallerIdentity` for `AgentPlugin`).
- Verify `settings.shared_token` with `hmac.compare_digest` on either `x-goe-console-key` or `Authorization: Bearer <token>`; support `SecurityConfig(enable_iap=cfg.enable_iap, jwt_audience=cfg.jwt_audience, rate_limit=RateLimitConfig(...), exclude_paths=PUBLIC_EXCLUDE_PATHS)` and allow local unauthenticated `local-anonymous` identity when `shared_token` is unset and `enable_iap` is `False`.
- `src/goe/listener/telemetry.py` replaces `litestar.plugins.opentelemetry` with `vertebra.telemetry.TelemetryPlugin` (`TelemetryConfig`) bridged to `ObservabilityRuntime` (`tracer_provider`, `meter_provider`, `exclude_paths=LISTENER_EXCLUDED_PATHS`), returning `None` when `not active.enabled`, and preserves `before_mcp_tool_call` / `after_mcp_tool_call`.
- `src/goe/listener/exceptions/handlers.py` subclasses `vertebra` `HTTPException` (`ApplicationError`, `DatabaseConnectivityError`, `HybridViewMetadataNotFoundError`, `CredentialValidationError`, `LogFileNotFoundError`, `CommandExecutionNotFound`, `TableMetadataNotFound`) and returns `vertebra` `Response` payloads compatible with `ProblemDetailsPlugin` and `ErrorMessage`.

## Test Matrix

| Case | Input | Expected Output / Error |
| --- | --- | --- |
| Shared token verification | Valid vs invalid `x-goe-console-key` and `Authorization: Bearer` headers | Constant-time `hmac.compare_digest` accepts matching token, rejects mismatch with `401`, and skips `PUBLIC_EXCLUDE_PATHS` |
| Cloud Run IAP configuration | `ListenerSettings(enable_iap=True, jwt_audience="/projects/1/global/backendServices/2")` | `build_security_config` enables IAP verification with configured audience |
| `TelemetryPlugin` disabled vs enabled | `ObservabilityRuntime(enabled=False)` vs `enabled=True` | Returns `None` when disabled; returns `TelemetryPlugin` excluding `/api/system/status` and records `goe.mcp.tool.<name>` spans when enabled |
| Exception status mapping | `CommandExecutionNotFound`, `TableMetadataNotFound`, `ApplicationError(409, ...)` | Preserves exact status codes (`404`, `409`, `500`) and `detail` text |

## Verification

- `GOOGLE_API_USE_CLIENT_CERTIFICATE=false uv run pytest tests/unit/observability/test_listener_telemetry.py -q --tb=short`
- `uv run ruff check src/goe/listener/security.py src/goe/listener/telemetry.py src/goe/listener/exceptions/handlers.py tests/unit/observability/test_listener_telemetry.py`
- `uv run mypy src/goe/listener/security.py src/goe/listener/telemetry.py src/goe/listener/exceptions/handlers.py`

## Acceptance Criteria

- [ ] Maps to R11: `security.py`, `telemetry.py`, and `exceptions/handlers.py` contain zero `litestar` or `litestar_security` imports.
- [ ] `SecurityPlugin`, `ListenerIdentitySource`, `TelemetryPlugin`, and exception handlers pass unit tests, `ruff`, and strict `mypy`.

[^listener-sec]: `src/goe/listener/security.py::build_security_config` — Listener authentication, IAP, and security scheme builder.
[^listener-tel]: `src/goe/listener/telemetry.py::build_listener_otel_plugin` — Listener OpenTelemetry plugin and MCP span hooks.
[^listener-exc]: `src/goe/listener/exceptions/handlers.py::ApplicationError` — Listener HTTP error hierarchy and response handlers.
