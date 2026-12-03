---
name: listener-and-observability
description: "Use when working on the native Vertebra GOE Listener (src/goe/listener/), runtime verification (runtime.py), GOE_QUEUE_* Oracle queue stores, QueueService/WorkerRunner, shm:// AsyncCacheStore ListenerCache, AgentPlugin MCP 2026-07-28 tools/resources/prompts/ConfirmationGate, or OpenTelemetry observability (src/goe/observability/)."
disable-model-invocation: false
---

# Native Vertebra Listener, Durable Jobs, AgentPlugin MCP & OpenTelemetry

<!-- truth: start -->
- `create_app` (`src/goe/listener/app.py`) builds a native `Vertebra` app wiring `SecurityPlugin` (`x-goe-console-key`, `Authorization: Bearer`, and optional Cloud Run IAP via `hmac.compare_digest` across `/api/*` and `POST /mcp`, keeping `/api/system/status/`, `/docs`, `/schema`, `/health`, `/healthz`, `/readyz`, and `/.well-known/mcp.json` public), `ProblemDetailsPlugin`, `ListenerTelemetryPlugin`, `ZPagesPlugin`, `AutowirePlugin`, `QueuePlugin`, `GOEAgentPlugin` (`MCP 2026-07-28`), and `OpenAPIConfig` without spawning background workers on HTTP worker startup.
- `GOEOracleQueueStore` and `GOEAsyncOracleQueueStore` (`src/goe/listener/jobs/store.py`) backed by `OracleDatabaseRegistry` persist jobs in `&REPO_USER..GOE_QUEUE_JOBS`, distributed leases in `GOE_QUEUE_LEASES`, active table reservations in `GOE_QUEUE_UNIQUE_KEYS`, and node heartbeats in `GOE_LISTENER_ENDPOINTS`, claiming via `FOR UPDATE SKIP LOCKED` + `cursor.fetchmany(limit)` and renewing leases in one `UPDATE ... RETURNING CANCEL_REQUESTED` round trip.
- `QueuePlugin`, `QueueService`, and `GOEWorkerRunner` (`WorkerRunner` subclass in `src/goe/listener/jobs/worker.py`) execute `goe.execute_command` (`consumer_group="goe-workers"`, `stream_prefix="goe:queue"`), unwind cooperative cancellation through `_CooperativeCancelSink`, and return interrupted claims via `release_job` on `LameDuckController` `SIGTERM` drain.
- `ListenerCache` (`src/goe/listener/cache.py`) wraps `vertebra.cache.AsyncCacheStore` on `shm://goe-listener-cache` (with `memory://`, `valkey://`, and `redis://` support, namespace generations, and singleflight loading). `build_agent_plugin` (`src/goe/listener/mcp.py`) attaches `CacheMCPTaskStore` on `shm://goe-mcp-tasks` and enforces `ConfirmationGate` (`MCPInputRequired` MRTR or signed HMAC-SHA256 `confirmation_token`) on mutating MCP tools (`execute_offload`, `present_table`, `apply_schema_sync`, `cancel_offload_job`, `invalidate_listener_cache`), while direct HTTP REST `POST` callers run without an extra confirmation step.
- `src/goe/listener/runtime.py` (`verify_listener_runtime`, `build_server_launch_command`, `build_worker_launch_command`) verifies `vertebra-core>=0.9.0` and launches `vtb run goe.listener.app:create_app` (server `--with-workers`/`--no-workers` or `--worker-only`).
- `ObservabilityRuntime` (`src/goe/observability/runtime.py`) is a zero-SDK-import no-op when `GOE_OTEL_ENABLED=false` and bridges `ExecutionId` to W3C `traceparent`/`baggage`, SQLSpec `CorrelationContext`, and `ListenerTelemetryPlugin` (`vertebra.telemetry.TelemetryPlugin`) when enabled.
<!-- truth: end -->

## Workflow

1. **Ground in Domain Seams & Knowledge**:
   - Read [Patterns & Seams](references/patterns-and-seams.md) and the linked OKF v0.2 chapters before editing production modules:
- [Listener REST API & MCP Architecture](../../bundles/knowledge/listener/rest-api.md)
- [Listener Durable Job Queue & Shared-Memory Caching](../../bundles/knowledge/listener/worker-and-redis.md)
- [OpenTelemetry Observability](../../bundles/knowledge/operations/observability.md)
- [Google Cloud Run & Container Deployment](../../bundles/knowledge/operations/cloud-run-deployment.md)
- [ADR-003: Staged OffloadPipeline, Native Vertebra Listener & Oracle Durable Job Queue](../../bundles/knowledge/decisions/adr-003-staged-offload-pipeline-and-oracle-durable-listener.md)
2. **Verify Public Seams First**:
   - Classify touched dependencies (`In-process`, `Local-substitutable`, `Remote-owned`, `External boundary`) and write or update unit tests in the canonical `tests/unit/` module before changing implementation behavior.
3. **Implement Within Architectural Boundaries**:
   - Preserve `FrozenBaseStruct(..., frozen=True)` / `BaseStruct` contracts, route JSON through `goe.serializers`, keep imports at module top-level (or `if TYPE_CHECKING:` / `import_optional` / `ensure_module`), and place public methods/functions above `_` private helpers.
4. **Run Focused & Aggregate Verification**:
   - Run the focused pytest suite, `uv run python tools/verify_architecture.py`, and `make lint`.

## Guardrails

- Never violate the 7 AST/token rules in `tools/verify_architecture.py` (`raw-json`, `sqlglot-boundary`, `oracledb-boundary`, `retired-sdk-boundary`, `nested-import`, `member-ordering`, `inline-comment`).
- Never introduce inline `#` comments inside function or method bodies; document rationale in Google-style docstrings.
- Never add backward-compatibility shims, unused re-exports, or standalone `test_*_remediation.py` files; place tests in the canonical `tests/unit/` file for the module under test.
- Check [Review Checklist](../review-listener-and-observability/references/checklist.md) and [False-Positive Suppressions](../review-listener-and-observability/references/false-positive-suppressions.md) before finalizing changes.

## Validation

```bash
GOOGLE_API_USE_CLIENT_CERTIFICATE=false uv run --no-sync pytest tests/unit/listener tests/unit/observability -q
uv run python tools/verify_architecture.py
make lint
```

## Output

Summarize modified files, public-seam tests executed, and exact exit statuses for `pytest`, `verify_architecture.py`, and `make lint`.
