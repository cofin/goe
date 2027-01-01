---
type: Task
id: "vertebra-platform-cutover:t14"
chapter_id: null
title: "Register QueueService Task and WorkerRunner Lanes"
description: "Refactor worker.py onto Vertebra QueueService, QueuePlugin, and
  WorkerRunner with consumer_group='goe-workers', stream_prefix='goe:queue',
  SIGTERM release_job drain, and ListenerCache invalidation."
worksheet_format: compact
status: stable
state: completed
priority: P1
verification_strategy: behavior_tdd
depends_on:
  - "vertebra-platform-cutover:t12"
  - "vertebra-platform-cutover:t13"
read_set:
  - "src/goe/listener/jobs/worker.py:1-297"
  - "src/goe/listener/skills/goe-diagnostics-and-recovery/SKILL.md:1-23"
  - "tests/unit/listener/test_job_store_and_worker.py:1-180"
files:
  - src/goe/listener/jobs/worker.py
  - src/goe/listener/skills/goe-diagnostics-and-recovery/SKILL.md
tests:
  - tests/unit/listener/test_job_store_and_worker.py
estimated_loc: 205
plan_revision: 1
plan_commit: "930a484"
state_revision: 1
claimed_by: null
claimed_at: null
commit: f7726ae
created_at: "2026-12-02T18:25:00Z"
updated_at: "2026-12-02T18:25:00Z"
sources:
  - id: job-worker
    resource: "repo:src/goe/listener/jobs/worker.py::DurableJobWorker"
    title: "Listener Background Job Worker and Cancel Sink"
tags:
  - listener
  - queue
  - worker
  - vertebra
---

# Register QueueService Task and WorkerRunner Lanes

## Objective & Scope Boundary

Refactor `src/goe/listener/jobs/worker.py` to register GOE command execution (`goe.execute_command`) on Vertebra `QueueService` (`QueuePlugin` with `QueueConfig(consumer_group="goe-workers", stream_prefix="goe:queue")`) and `WorkerRunner` with `HealthProbeServer` and `LameDuckController`.[^job-worker] Update `src/goe/listener/skills/goe-diagnostics-and-recovery/SKILL.md` to reference `GOE_QUEUE_JOBS`.

## Bounded Read Manifest

- `src/goe/listener/jobs/worker.py:1-297`
- `src/goe/listener/skills/goe-diagnostics-and-recovery/SKILL.md:1-23`
- `tests/unit/listener/test_job_store_and_worker.py:1-180`

## Contracts & Edge Cases

- Export `GOE_COMMAND_TASK_NAME = "goe.execute_command"`, `GOE_WORKER_CONSUMER_GROUP = "goe-workers"`, `GOE_QUEUE_STREAM_PREFIX = "goe:queue"`, `build_queue_plugin(...) -> QueuePlugin`, `build_worker_runner(...) -> WorkerRunner`, and `_CooperativeCancelSink` (plus `DurableJobWorker` adapter if used by direct `process_once` tests).
- Configure `QueueConfig(consumer_group="goe-workers", stream_prefix="goe:queue", backend=GOEQueueBackend(store))`.
- Maintain active lease heartbeats during `goe.execute_command`; when `renew_lease` reports `CANCEL_REQUESTED`, set the `threading.Event` observed by `_CooperativeCancelSink` so execution aborts at the next step boundary, releases `orchestration_lock_for_table`, clears `GOE_QUEUE_UNIQUE_KEYS`, and records `CANCELLED`.
- On `LameDuckController` `SIGTERM` drain, invoke `store.release_job(job_id=..., worker_id=...)` so interrupted jobs return to `ready` without burning an attempt.
- Emit `ListenerCacheSink` invalidations on step and command completion so shared-memory `ListenerCache` entries evict immediately across workers.

## Test Matrix

| Case | Input | Expected Output / Error |
| --- | --- | --- |
| `QueueConfig` identifiers | `build_queue_plugin` inspection | `consumer_group == "goe-workers"` and `stream_prefix == "goe:queue"` with zero `vertebra_` prefixes |
| `goe.execute_command` happy path | Enqueued offload job processed by worker lane | Transitions job to `SUCCEEDED`, releases unique table key, and invalidates `ListenerCache` |
| Cooperative cancellation | `cancel_job` called while `goe.execute_command` is between steps | `_CooperativeCancelSink` raises `JobCancelledError`; job ends `CANCELLED` and releases table lock |
| Lame-duck `SIGTERM` drain | Shutdown signal during claim/drain | Calls `release_job`, returning job to `ready` with unchanged `attempt` count |

## Verification

- `GOOGLE_API_USE_CLIENT_CERTIFICATE=false uv run pytest tests/unit/listener/test_job_store_and_worker.py -q --tb=short`
- `uv run ruff check src/goe/listener/jobs/worker.py tests/unit/listener/test_job_store_and_worker.py`
- `uv run mypy src/goe/listener/jobs/worker.py`

## Acceptance Criteria

- [ ] Maps to R10: `worker.py` registers `goe.execute_command` on `QueueService` (`QueuePlugin`) and wires `WorkerRunner`, `HealthProbeServer`, and `LameDuckController` `release_job` draining.
- [ ] `goe-diagnostics-and-recovery/SKILL.md` references `GOE_QUEUE_JOBS` with zero `GOE_LISTENER_JOBS` mentions.
- [ ] `tests/unit/listener/test_job_store_and_worker.py`, `ruff`, and `mypy` exit `0`.

[^job-worker]: `src/goe/listener/jobs/worker.py::DurableJobWorker` — Background job execution runner, lease renewer, and cooperative cancel sink.
