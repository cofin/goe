---
name: review-listener-and-observability
description: "Use when reviewing GOE changes touching src/goe/listener/, src/goe/cli/commands/listener.py, or src/goe/observability/."
disable-model-invocation: false
---

# Review: Native Vertebra Listener, Durable Jobs, AgentPlugin MCP & OpenTelemetry (`LST`)

<!-- truth: start -->
- `create_app` (`src/goe/listener/app.py`) builds a native `Vertebra` app wiring `SecurityPlugin` (`x-goe-console-key`, `Authorization: Bearer`, and optional Cloud Run IAP via `hmac.compare_digest` across `/api/*` and `POST /mcp`, keeping `/api/system/status/`, `/docs`, `/schema`, `/health`, `/healthz`, `/readyz`, and `/.well-known/mcp.json` public), `ProblemDetailsPlugin`, `ListenerTelemetryPlugin`, `ZPagesPlugin`, `AutowirePlugin`, `QueuePlugin`, `GOEAgentPlugin` (`MCP 2026-07-28`), and `OpenAPIConfig` without spawning background workers on HTTP worker startup.
- `GOEOracleQueueStore` and `GOEAsyncOracleQueueStore` (`src/goe/listener/jobs/store.py`) backed by `OracleDatabaseRegistry` persist jobs in `&REPO_USER..GOE_QUEUE_JOBS`, distributed leases in `GOE_QUEUE_LEASES`, active table reservations in `GOE_QUEUE_UNIQUE_KEYS`, and node heartbeats in `GOE_LISTENER_ENDPOINTS`, claiming via `FOR UPDATE SKIP LOCKED` + `cursor.fetchmany(limit)` and renewing leases in one `UPDATE ... RETURNING CANCEL_REQUESTED` round trip.
- `QueuePlugin`, `QueueService`, and `GOEWorkerRunner` (`WorkerRunner` subclass in `src/goe/listener/jobs/worker.py`) execute `goe.execute_command` (`consumer_group="goe-workers"`, `stream_prefix="goe:queue"`), unwind cooperative cancellation through `_CooperativeCancelSink`, and return interrupted claims via `release_job` on `LameDuckController` `SIGTERM` drain.
- `ListenerCache` (`src/goe/listener/cache.py`) wraps `vertebra.cache.AsyncCacheStore` on `shm://goe-listener-cache` (with `memory://`, `valkey://`, and `redis://` support, namespace generations, and singleflight loading). `build_agent_plugin` (`src/goe/listener/mcp.py`) attaches `CacheMCPTaskStore` on `shm://goe-mcp-tasks` and enforces `ConfirmationGate` (`MCPInputRequired` MRTR or signed HMAC-SHA256 `confirmation_token`) on mutating MCP tools (`execute_offload`, `present_table`, `apply_schema_sync`, `cancel_offload_job`, `invalidate_listener_cache`), while direct HTTP REST `POST` callers run without an extra confirmation step.
- `src/goe/listener/runtime.py` (`verify_listener_runtime`, `build_server_launch_command`, `build_worker_launch_command`) verifies `vertebra-core>=0.8.0` and launches `vtb run goe.listener.app:create_app` (server `--with-workers`/`--no-workers` or `--worker-only`).
- `ObservabilityRuntime` (`src/goe/observability/runtime.py`) is a zero-SDK-import no-op when `GOE_OTEL_ENABLED=false` and bridges `ExecutionId` to W3C `traceparent`/`baggage`, SQLSpec `CorrelationContext`, and `ListenerTelemetryPlugin` (`vertebra.telemetry.TelemetryPlugin`) when enabled.
<!-- truth: end -->

## Workflow

1. **Load Suppression & Checklist Catalogs**:
   - Read [Checklist (`LST-01..06`)](references/checklist.md) and [False-Positive Suppressions (`FP-LST-01..04`)](references/false-positive-suppressions.md) before flagging any finding.
2. **Inspect Changed Files & Surrounding Context**:
   - Read the full target files around every diff hunk in this domain to verify callers, types, resource cleanup, and concurrency invariants.
3. **Evaluate Two-Axis Conformance**:
   - Check spec/behavior correctness, public-seam test strength, and adherence to `LST-01..06` and all 7 rules in `tools/verify_architecture.py` (`raw-json`, `sqlglot-boundary`, `oracledb-boundary`, `retired-sdk-boundary`, `nested-import`, `member-ordering`, `inline-comment`).
4. **Filter Against Suppressions**:
   - Drop any candidate finding matching a `DO NOT FLAG` rule in [False-Positive Suppressions](references/false-positive-suppressions.md) or lacking a concrete failure mode.

## Guardrails

- Enforce all 7 AST/token rules in `tools/verify_architecture.py` (`raw-json`, `sqlglot-boundary`, `oracledb-boundary`, `retired-sdk-boundary`, `nested-import`, `member-ordering`, `inline-comment`), rejecting any reintroduction of retired web, HTTP, storage, or database SDKs.
- Never flag stylistic preferences already enforced by `ruff` or `mypy` unless a real defect is present.
- Never propose inline `#` comments inside function/method bodies or nested function-scoped imports (both violate `tools/verify_architecture.py`).
- Anchor every finding to an exact `path/to/file.py:line` range, rule ID (`LST-NN`), concrete failure scenario, and minimal fix.

## Validation

```bash
GOOGLE_API_USE_CLIENT_CERTIFICATE=false uv run --no-sync pytest tests/unit/listener tests/unit/observability -q
uv run python tools/verify_architecture.py
make lint
```

## Output

Return structured findings citing `[<PREFIX>-NN] path/to/file.py:line — <summary>`, severity (`blocking` | `important` | `nit`), reproduction/failure trace, and concrete fix, or state that zero issues were found across `LST-01..06`.
