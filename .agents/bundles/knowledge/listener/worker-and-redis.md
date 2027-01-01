---
type: concept
title: Listener Durable Job Queue & Shared-Memory Caching
description: Schema-qualified Oracle GOE_QUEUE_* durable job queue with Vertebra
  QueuePlugin and GOEWorkerRunner, cooperative cancellation, cluster heartbeats,
  and shm:// AsyncCacheStore ListenerCache.
status: stable
tags:
  - reference
  - listener
  - cache
  - workers
  - jobs
  - oracle
  - vertebra
  - sqlspec
generated:
  by: flow/0.30.1
  at: "2026-12-02T22:25:00Z"
verified:
  - by: agent:bb-executor
    at: "2026-12-02T22:25:00Z"
    commit: 930a484
sources:
  - id: job-store
    resource: repo:src/goe/listener/jobs/store.py::create_job_store
    title: Schema-Qualified Oracle Queue Store and GOEQueueBackend
  - id: job-worker
    resource: repo:src/goe/listener/jobs/worker.py::GOEWorkerRunner
    title: Vertebra QueuePlugin, GOEWorkerRunner, and Cooperative Cancellation
  - id: listener-cache
    resource: repo:src/goe/listener/cache.py::ListenerCache
    title: Shared-Memory AsyncCacheStore Listener Cache and Invalidation Sink
---

# Listener Durable Job Queue & Shared-Memory Caching

<!-- truth: start -->
- `GOEOracleQueueStore` and `GOEAsyncOracleQueueStore` (`src/goe/listener/jobs/store.py`) persist jobs in `&REPO_USER..GOE_QUEUE_JOBS`, leases in `GOE_QUEUE_LEASES`, table reservations in `GOE_QUEUE_UNIQUE_KEYS`, and node heartbeats in `GOE_LISTENER_ENDPOINTS`.[^job-store]
- `GOEQueueBackend`, `QueuePlugin`, and `GOEWorkerRunner` (`src/goe/listener/jobs/worker.py`) execute `goe.execute_command` with `consumer_group="goe-workers"`, `stream_prefix="goe:queue"`, single-round-trip `RETURNING CANCEL_REQUESTED` lease renewal, and `LameDuckController` `release_job` drain.[^job-worker]
- `ListenerCache` (`src/goe/listener/cache.py`) wraps `vertebra.cache.AsyncCacheStore` and `SyncCacheStore` on `shm://goe-listener-cache` (with `memory://`, `valkey://`, and `redis://` support), namespace generation counters, singleflight loading, and `ListenerCacheSink`.[^listener-cache]
<!-- truth: end -->

The GOE Listener persists durable background jobs in schema-qualified Oracle `GOE_QUEUE_*` tables through Vertebra `QueuePlugin` and `GOEWorkerRunner`. Cross-process response caching runs on `vertebra.cache.AsyncCacheStore` (`shm://goe-listener-cache` by default) without requiring external Redis infrastructure.

## Oracle Durable Job Queue (`src/goe/listener/jobs/`)

- **Domain Models (`src/goe/listener/jobs/models.py`)**:
  - `JobState`: `StrEnum` exposing `PENDING`, `CLAIMED`, `RUNNING`, `SUCCEEDED`, `FAILED`, `CANCELLED`, and `DEAD_LETTER`. Database `GOE_QUEUE_JOBS.STATUS` values (`ready`, `claimed`, `completed`, `failed`, `cancelled`, `dead_letter`, `expired`) map onto `JobState`.
  - `JobRecord(FrozenBaseStruct)`: Immutable job snapshot (`job_id`, `execution_id`, `table_key`, `status`, `payload_json`, `attempt`, `max_attempts`, `worker_id`, `claimed_at`, `lease_expires_at`, `started_at`, `finished_at`, `error_message`, `cancel_requested`, `created_at`, `updated_at`).
  - `NodeHeartbeat(FrozenBaseStruct)`: Active Listener or worker node heartbeat (`endpoint_id`, `listener_group_id`, `host_url`, `worker_role`, `updated_at`, `expires_at`, `version`).
  - `DuplicateActiveTableJobError` (`HTTP 409 Conflict` in `store.py`), `LeaseRenewalResult(renewed, cancel_requested)`, and `JobCancelledError`.
- **Repository DDL (`src/goe/persistence/oracle/ddl/sql/create_offload_repo_24.sql`) & Named SQL (`src/goe/listener/jobs/sql/job_queue.sql`)**:
  - Defines four schema-qualified tables under `&REPO_USER.` (validated via `validate_oracle_identifier`, default `GOE_REPO`): `GOE_QUEUE_JOBS`, `GOE_QUEUE_LEASES`, `GOE_QUEUE_UNIQUE_KEYS`, and `GOE_LISTENER_ENDPOINTS`.
  - `GOE_QUEUE_JOBS` stores `BLOB` payloads, epoch-millisecond timestamps (`SCHEDULED_AT_MS`, `LEASE_UNTIL_MS`, `HEARTBEAT_AT_MS`, `CREATED_AT_MS`, `UPDATED_AT_MS`, `COMPLETED_AT_MS`), `CANCEL_REQUESTED NUMBER(1) DEFAULT 0 NOT NULL`, and four operational indexes (`GOE_QUEUE_JOBS_CLAIM_IX`, `GOE_QUEUE_JOBS_STALE_IX`, `GOE_QUEUE_JOBS_TERMINAL_IX`, `GOE_QUEUE_JOBS_CREATED_IX`).
  - `GOE_QUEUE_UNIQUE_KEYS` enforces per-table active exclusivity via atomic `MERGE INTO` reservations (`reserve_identity`), and `GOE_QUEUE_LEASES` coordinates distributed leader leases.
- **Stores & Vertebra Backend (`src/goe/listener/jobs/store.py`)**:
  - `create_job_store()` and `create_async_job_store()` resolve `OracleDatabaseRegistry` and `ora_repo_user` to build `GOEOracleQueueStore` (`SyncQueueStore` + `JobStoreProtocol`, aliased as `OracleJobStore`) and `GOEAsyncOracleQueueStore` (`AsyncQueueStore`). `GOEQueueBackend` adapts either store to Vertebra `QueueBackend`.[^job-store]
  - **Claiming & Exclusivity**: `claim` and `claim_batch` run `SELECT ... FROM <repo_user>.GOE_QUEUE_JOBS ... FOR UPDATE SKIP LOCKED` with `arraysize` and `prefetchrows` set to `limit` plus `cursor.fetchmany(limit)`. `reserve_identity` maps conflicts in `GOE_QUEUE_UNIQUE_KEYS` to `DuplicateActiveTableJobError` (`HTTP 409`).
  - **Lease Renewal, Drain & Cancellation**: `renew_lease` runs `UPDATE ... RETURNING CANCEL_REQUESTED INTO :out_cancel_requested` in one round trip and returns `LeaseRenewalResult`. `release_job` returns active `claimed` rows to `ready` during `SIGTERM` drain without incrementing `ATTEMPT`. `cancel_job` transitions `ready` rows straight to `cancelled` and sets `CANCEL_REQUESTED = 1` on `claimed` rows, while `reap_expired_leases` cancels flagged expired rows, requeues remaining attempts, and dead-letters exhausted jobs.
- **`QueuePlugin`, `GOEWorkerRunner` & Cooperative Cancellation (`src/goe/listener/jobs/worker.py`)**:
  - `build_queue_config` configures `backend_url="oracle://goe"`, `default_lane="io"`, `consumer_group="goe-workers"`, and `stream_prefix="goe:queue"`. `build_queue_plugin` wraps `GOECommandQueueBackend` (bridging `"default"` and `"io"` lanes) and registers the `goe.execute_command` task on `QueueService`.[^job-worker]
  - `GOEWorkerRunner` (subclassing Vertebra `WorkerRunner`) and `DurableJobWorker` integrate with `LameDuckController`, `ZPagesRegistry`, and optional `HealthProbeServer` (`--health-port`). On `SIGTERM`, `handle_sigterm` enters lame-duck mode and calls `release_job` for interrupted claims.
  - Each claimed job runs `OrchestrationRunner` in `asyncio.to_thread` with `_CooperativeCancelSink` and `ListenerCacheSink` attached while an async task calls `renew_lease`. When `CANCEL_REQUESTED` or drain fires, `_CooperativeCancelSink` raises `JobCancelledError` or `_WorkerDrainError` so table locks unwind before `mark_job_cancelled` or `release_job` updates Oracle.
  - Workers launch co-located via `goe listener start --with-workers` (`vtb run ... --with-workers`) or standalone via `goe listener worker` (`vtb run goe.listener.app:create_app --worker-only --queues <names> --concurrency <N>`).

## Shared-Memory Cache (`src/goe/listener/cache.py`)

- **`ListenerCache`**: Wraps `vertebra.cache.AsyncCacheStore` and a paired `SyncCacheStore` (`key_prefix="goe:listener:"`, default capacity `2048` entries, default TTL `60.0s`). It defaults to `shm://goe-listener-cache` (configurable via `OFFLOAD_LISTENER_CACHE_URL` to `shm://`, `memory://`, `valkey://`, or `redis://`) and falls back to `memory://` when POSIX shared memory is unavailable.[^listener-cache]
- **Serialization & SHM Chunking**: Values serialize through `src/goe/serializers.py` (`msgspec`) inside `_CacheEnvelope` with safe rehydration for trusted `goe.*` `msgspec.Struct` types. Payloads over `768` bytes on `shm://` are chunked and reassembled automatically across indexed SHM entries.
- **Namespace Generations & Singleflight**: `invalidate_prefix` and `invalidate_prefix_sync` delete matching keys and increment generation counters (`global`, `executions`, `schemas`, `schemas:<OWNER>`, `tables`, `tables:<OWNER>`, `tables:<OWNER>:<TABLE>`) so sibling HTTP workers reject stale reads immediately. `get_or_load` coalesces concurrent misses per worker through an `asyncio.Future` map.
- **`ListenerCacheSink`**: Implements `ExecutionSink` (`src/goe/orchestration/sinks.py`) and calls `invalidate_prefix_sync` for `executions:`, `schemas:`, and `tables:` prefixes on `step_finished` and `command_finished` events.
- **MCP Task Store (`src/goe/listener/mcp.py`)**: `build_mcp_task_store()` pairs `CacheMCPTaskStore` with a dedicated `AsyncCacheStore` on `shm://goe-mcp-tasks` (`OFFLOAD_LISTENER_MCP_TASK_CACHE_URL`, default TTL `3600s` via `OFFLOAD_LISTENER_MCP_TASK_TTL_SECONDS`) using the same `memory://` fallback and 768-byte SHM chunking.

[^job-store]: `src/goe/listener/jobs/store.py::create_job_store` — Schema-qualified Oracle `GOE_QUEUE_*` queue store factory and `GOEQueueBackend`.
[^job-worker]: `src/goe/listener/jobs/worker.py::GOEWorkerRunner` — Multi-lane Vertebra `WorkerRunner`, `QueuePlugin`, and cooperative cancellation sink.
[^listener-cache]: `src/goe/listener/cache.py::ListenerCache` — Shared-memory `AsyncCacheStore` Listener cache and `ListenerCacheSink`.
