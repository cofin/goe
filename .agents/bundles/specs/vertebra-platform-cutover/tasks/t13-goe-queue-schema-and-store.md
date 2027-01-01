---
type: Task
id: "vertebra-platform-cutover:t13"
chapter_id: null
title: "Implement GOE_QUEUE Schema and Oracle Queue Stores"
description: "Replace GOE_LISTENER_JOBS with GOE_QUEUE_JOBS, GOE_QUEUE_LEASES,
  and GOE_QUEUE_UNIQUE_KEYS and implement GOEOracleQueueStore and
  GOEAsyncOracleQueueStore."
worksheet_format: compact
status: stable
state: completed
priority: P1
verification_strategy: behavior_tdd
depends_on:
  - "vertebra-platform-cutover:t04"
read_set:
  - "src/goe/persistence/oracle/ddl/sql/create_offload_repo_24.sql:1-63"
  - "src/goe/listener/jobs/sql/job_queue.sql:1-327"
  - "src/goe/listener/jobs/store.py:1-220"
  - "src/goe/listener/jobs/store.py:550-742"
  - "tests/unit/listener/conftest.py:1-140"
files:
  - src/goe/persistence/oracle/ddl/sql/create_offload_repo_24.sql
  - src/goe/listener/jobs/sql/job_queue.sql
  - src/goe/listener/jobs/store.py
tests:
  - tests/unit/listener/conftest.py
  - tests/unit/listener/test_queue_store.py
estimated_loc: 245
plan_revision: 1
plan_commit: "930a484"
state_revision: 1
claimed_by: null
claimed_at: null
commit: f7726ae
created_at: "2026-12-02T18:25:00Z"
updated_at: "2026-12-02T18:25:00Z"
sources:
  - id: listener-store
    resource: "repo:src/goe/listener/jobs/store.py::create_job_store"
    title: "Oracle Durable Job Queue Store"
tags:
  - listener
  - queue
  - oracle
  - vertebra
---

# Implement GOE_QUEUE Schema and Oracle Queue Stores

## Objective & Scope Boundary

Replace `GOE_LISTENER_JOBS` in `create_offload_repo_24.sql` and `job_queue.sql` with `&REPO_USER..GOE_QUEUE_JOBS`, `&REPO_USER..GOE_QUEUE_LEASES`, and `&REPO_USER..GOE_QUEUE_UNIQUE_KEYS` (retaining `&REPO_USER..GOE_LISTENER_ENDPOINTS`) with zero `vertebra_` prefixes.[^listener-store] Refactor `src/goe/listener/jobs/store.py` into schema-qualified `GOEOracleQueueStore`, `GOEAsyncOracleQueueStore`, and `GOEQueueBackend` implementing Vertebra `SyncQueueStore` and `AsyncQueueStore` plus `JobStoreProtocol`.

## Bounded Read Manifest

- `src/goe/persistence/oracle/ddl/sql/create_offload_repo_24.sql:1-63`
- `src/goe/listener/jobs/sql/job_queue.sql:1-327`
- `src/goe/listener/jobs/store.py:1-220`
- `src/goe/listener/jobs/store.py:550-742`
- `tests/unit/listener/conftest.py:1-140`

## Contracts & Edge Cases

- `GOE_QUEUE_JOBS` columns: `JOB_ID` (`PK`), `EXECUTION_ID` (`UNIQUE`), `QUEUE`, `TASK_NAME`, `TABLE_KEY`, `PAYLOAD` (`BLOB`), `ATTEMPT`, `MAX_ATTEMPTS`, `STATUS`, `SCHEDULED_AT_MS`, `LEASE_UNTIL_MS`, `WORKER_ID`, `HEADERS` (`CLOB`), `LAST_ERROR` (`CLOB`), `PRIORITY`, `EXPIRES_AT_MS`, `COMPLETED_AT_MS`, `HEARTBEAT_AT_MS`, `RESULT` (`BLOB`), `ERROR` (`CLOB`), `CANCEL_REQUESTED` (`NUMBER(1)`), `CREATED_AT_MS`, and `UPDATED_AT_MS`. Index `GOE_QUEUE_JOBS` with `GOE_QUEUE_JOBS_CLAIM_IX`, `GOE_QUEUE_JOBS_STALE_IX`, `GOE_QUEUE_JOBS_TERMINAL_IX`, and `GOE_QUEUE_JOBS_CREATED_IX`.
- `GOE_QUEUE_LEASES` columns: `LEASE_KEY` (`PK`), `OWNER_ID`, `EXPIRES_AT_MS`. `GOE_QUEUE_UNIQUE_KEYS` columns: `UNIQUE_KEY` (`PK`), `EXPIRES_AT_MS`, `JOB_ID`, `TASK_NAME`, `CREATED_AT_MS`.
- `reserve_identity(table_key, job_id=..., task_name=...)` executes an atomic `MERGE` against `{repo_user}.GOE_QUEUE_UNIQUE_KEYS` and looks up the active `EXECUTION_ID` to raise `DuplicateActiveTableJobError(table_key, existing_execution_id)` for HTTP `409 Conflict`.
- `claim` / `claim_batch` executes `SELECT ... FOR UPDATE SKIP LOCKED` directly into `claimed` (projected as `RUNNING` in API `JobRecord` DTOs) with bounded `arraysize`/`prefetchrows` and `fetch_lobs=False`.
- `list_jobs` uses `FETCH FIRST :limit ROWS ONLY`, and `renew_lease` updates `LEASE_UNTIL_MS` while returning `CANCEL_REQUESTED` in one round trip. `cancel_job` uses one connection, `purge_terminal_jobs` removes expired terminal rows, and `release_job` returns active `claimed` rows to `ready` during `SIGTERM` drain without incrementing `ATTEMPT`.

## Test Matrix

| Case | Input | Expected Output / Error |
| --- | --- | --- |
| DDL naming audit | Parse `create_offload_repo_24.sql` and `job_queue.sql` | Declares `GOE_QUEUE_JOBS`, `GOE_QUEUE_LEASES`, `GOE_QUEUE_UNIQUE_KEYS`, `GOE_LISTENER_ENDPOINTS`; zero `vertebra_` or `GOE_LISTENER_JOBS` tokens |
| Atomic active-table reservation | Two `enqueue` calls for `SH.SALES` and `sh.sales` | Second call raises `DuplicateActiveTableJobError` carrying first `execution_id` |
| Single-round-trip `renew_lease` & `release_job` | Active claimed job with `CANCEL_REQUESTED=1` vs `SIGTERM` drain | `renew_lease` returns `cancel_requested=True`; `release_job` resets status to `ready` keeping `attempt` unchanged |
| SQL-limited `list_jobs` | `list_jobs(limit=25, status=JobState.RUNNING)` | Binds `:limit = 25` with `FETCH FIRST :limit ROWS ONLY` and maps `claimed` to `JobState.RUNNING` |

## Verification

- `GOOGLE_API_USE_CLIENT_CERTIFICATE=false uv run pytest tests/unit/listener/test_queue_store.py -q --tb=short`
- `uv run ruff check src/goe/listener/jobs/store.py tests/unit/listener/conftest.py tests/unit/listener/test_queue_store.py`
- `uv run mypy src/goe/listener/jobs/store.py`

## Acceptance Criteria

- [ ] Maps to R10: `create_offload_repo_24.sql` and `job_queue.sql` define `GOE_QUEUE_JOBS`, `GOE_QUEUE_LEASES`, and `GOE_QUEUE_UNIQUE_KEYS` with zero `vertebra_` prefixes.
- [ ] `GOEOracleQueueStore`, `GOEAsyncOracleQueueStore`, and `GOEQueueBackend` implement `reserve_identity`, `renew_lease`, `release_job`, `cancel_job`, `list_jobs`, and `purge_terminal_jobs`.
- [ ] `tests/unit/listener/test_queue_store.py`, `ruff`, and `mypy` exit `0`.

[^listener-store]: `src/goe/listener/jobs/store.py::create_job_store` — Oracle durable job queue store and factory.
