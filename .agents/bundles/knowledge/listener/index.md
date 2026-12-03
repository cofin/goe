# GOE Listener REST & MCP Service

This section documents the architecture, REST and MCP `2026-07-28` endpoints, Oracle-backed durable `GOE_QUEUE_*` job queue (`QueueService` and `WorkerRunner`), native `Vertebra` runtime (`vtb run`), `TelemetryPlugin` OpenTelemetry instrumentation, and `AsyncCacheStore` shared-memory caching of the **GOE Listener** service (`src/goe/listener/`).

## Chapters

- [REST API & MCP Architecture](rest-api.md) - Native `Vertebra` application factory (`create_app` in `src/goe/listener/app.py`), runtime verification (`verify_listener_runtime`), and `vtb run` builders (`src/goe/listener/runtime.py`). Also covers `SecurityPlugin` authentication (`src/goe/listener/security.py`), `AgentPlugin` MCP `2026-07-28` and `ConfirmationGate` (`src/goe/listener/mcp.py`), `ListenerTelemetryPlugin` (`src/goe/listener/telemetry.py`), `ZPagesPlugin`, `ProblemDetailsPlugin`, and the six REST/MCP controllers.
- [Workers & Embedded Caching](worker-and-redis.md) - Oracle-backed durable queue stores (`GOEOracleQueueStore`, `GOEAsyncOracleQueueStore`, and `GOEQueueBackend`) across `GOE_QUEUE_JOBS`, `GOE_QUEUE_LEASES`, `GOE_QUEUE_UNIQUE_KEYS`, and `GOE_LISTENER_ENDPOINTS` (`src/goe/listener/jobs/store.py`). Also covers `QueueService` and `GOEWorkerRunner` (`goe listener worker` / `vtb run --worker-only`) with `LameDuckController` draining (`src/goe/listener/jobs/worker.py`) and `AsyncCacheStore`-backed `ListenerCache` (`src/goe/listener/cache.py`).
