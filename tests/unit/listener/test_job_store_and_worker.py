# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for GOEOracleQueueStore, QueuePlugin, GOEWorkerRunner, lame-duck drain, and DurableJobWorker."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Iterator
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from vertebra.framework.queues import QueueConfig, QueuePlugin, QueueService, WorkerRunner
from vertebra.server.platform import HealthProbeServer, LameDuckController

import goe.listener.jobs as jobs_pkg
from goe.listener.cache import ListenerCache
from goe.listener.jobs.models import JobCancelledError, JobRecord, JobState
from goe.listener.jobs.store import (
    DuplicateActiveTableJobError,
    GOEOracleQueueStore,
    GOEQueueBackend,
    create_job_store,
)
from goe.listener.jobs.worker import (
    GOE_COMMAND_TASK_NAME,
    GOE_QUEUE_STREAM_PREFIX,
    GOE_WORKER_CONSUMER_GROUP,
    DurableJobWorker,
    GOECommandQueueBackend,
    GOEWorkerRunner,
    _CooperativeCancelSink,
    build_queue_plugin,
    build_worker_runner,
)
from goe.orchestration.sinks import ExecutionSink, LogEvent, StepFinishedEvent
from tests.unit.listener.conftest import (
    FakeOracleConnection,
    make_fake_oracle_job_store,
    make_fake_oracle_state,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
DIAGNOSTICS_SKILL_PATH = REPO_ROOT / "src" / "goe" / "listener" / "skills" / "goe-diagnostics-and-recovery" / "SKILL.md"


@pytest.fixture
def shm_cache_url() -> Iterator[str]:
    """Provide an isolated POSIX shared-memory cache URL and remove its segment on teardown."""
    segment = f"goe-test-worker-cache-{uuid4().hex[:10]}"
    url = f"shm://{segment}"
    try:
        yield url
    finally:
        (Path("/dev/shm") / segment).unlink(missing_ok=True)


def test_build_queue_plugin_config_identifiers_and_task_registration() -> None:
    """Verify build_queue_plugin configures goe-workers/goe:queue identifiers with zero vertebra_ prefixes."""
    store = make_fake_oracle_job_store()
    plugin = build_queue_plugin(store=store)

    assert isinstance(plugin, QueuePlugin)
    assert isinstance(plugin.service, QueueService)
    assert isinstance(plugin.service.config, QueueConfig)
    assert isinstance(plugin.service.backend, GOEQueueBackend)

    config = plugin.service.config
    assert config.consumer_group == GOE_WORKER_CONSUMER_GROUP == "goe-workers"
    assert config.stream_prefix == GOE_QUEUE_STREAM_PREFIX == "goe:queue"
    assert "vertebra" not in config.consumer_group.lower()
    assert "vertebra" not in config.stream_prefix.lower()
    assert "vtb" not in config.stream_prefix.lower()
    assert "vertebra" not in config.consumer_name.lower()
    assert "vertebra" not in config.backend_url.lower()

    assert GOE_COMMAND_TASK_NAME == "goe.execute_command"
    assert GOE_COMMAND_TASK_NAME in plugin.service.registered_tasks
    assert plugin.service.registered_tasks[GOE_COMMAND_TASK_NAME].lane == "io"


@pytest.mark.anyio
@pytest.mark.parametrize("enqueue_mode", ["store", "queue_service"])
async def test_worker_runner_happy_path_succeeds_releases_key_and_invalidates_shm_cache(
    shm_cache_url: str,
    enqueue_mode: str,
) -> None:
    """Verify WorkerRunner executes goe.execute_command, clears unique table key, and evicts shared-memory cache."""
    store = make_fake_oracle_job_store()
    worker_cache = ListenerCache(max_entries=64, default_ttl_seconds=60.0, cache_url=shm_cache_url)
    http_cache = ListenerCache(max_entries=64, default_ttl_seconds=60.0, cache_url=shm_cache_url)

    try:
        await http_cache.set("executions:recent", [{"id": "old"}])
        await http_cache.set("schemas:SH", {"tables": ["SALES"]})
        await http_cache.set("tables:SH:SALES", {"offloaded": False})
        await http_cache.set("tables:HR:EMPLOYEES", {"offloaded": True})

        observed: list[tuple[str, str]] = []

        async def step_emitting_executor(
            record: JobRecord,
            cancel_event: threading.Event,
            sinks: tuple[ExecutionSink, ...],
        ) -> None:
            del cancel_event
            observed.append((record.execution_id, record.table_key))
            step_event = StepFinishedEvent(
                step_id="step-1",
                step_title="Stage offload data",
                status="SUCCEEDED",
            )
            for sink in sinks:
                sink.emit(step_event)

        plugin = build_queue_plugin(
            store=store,
            cache=worker_cache,
            executor=step_emitting_executor,
            worker_id="goe-worker-happy",
        )
        runner = build_worker_runner(queue_plugin=plugin, queues=("default",), concurrency=2)
        assert isinstance(runner, WorkerRunner)
        assert isinstance(runner, GOEWorkerRunner)

        exec_id = f"exec-happy-{enqueue_mode}"
        if enqueue_mode == "store":
            store.enqueue(
                execution_id=exec_id,
                owner_table="sh.sales",
                payload={"owner_table": "sh.sales", "execute": True},
            )
        else:
            await plugin.service.enqueue(
                GOE_COMMAND_TASK_NAME,
                execution_id=exec_id,
                owner_table="sh.sales",
                payload={"owner_table": "sh.sales", "execute": True},
            )

        processed = await runner.process_once()
        assert processed == 1
        assert observed == [(exec_id, "SH.SALES")]

        final = store.get_job_by_execution_id(exec_id)
        assert final is not None
        assert final.status is JobState.SUCCEEDED
        assert final.lease_expires_at is None
        assert store.get_active_job_for_table("SH.SALES") is None

        follow_up = store.enqueue(
            execution_id=f"{exec_id}-next",
            owner_table="sh.sales",
            payload={"owner_table": "sh.sales"},
        )
        assert follow_up.status is JobState.PENDING

        assert await http_cache.get("executions:recent") is None
        assert await http_cache.get("schemas:SH") is None
        assert await http_cache.get("tables:SH:SALES") is None
        assert await http_cache.get("tables:HR:EMPLOYEES") == {"offloaded": True}
    finally:
        await worker_cache.aclose()
        await http_cache.aclose()


@pytest.mark.anyio
async def test_worker_runner_command_completion_invalidates_cache_without_step_events(shm_cache_url: str) -> None:
    """Verify command completion emits ListenerCacheSink invalidation even when no StepFinishedEvent is emitted."""
    store = make_fake_oracle_job_store()
    worker_cache = ListenerCache(max_entries=64, default_ttl_seconds=60.0, cache_url=shm_cache_url)
    http_cache = ListenerCache(max_entries=64, default_ttl_seconds=60.0, cache_url=shm_cache_url)

    try:
        await http_cache.set("executions:summary", {"count": 1})
        await http_cache.set("schemas:SH", {"count": 1})
        await http_cache.set("tables:SH:COSTS", {"status": "stale"})

        async def minimal_executor(record: JobRecord) -> None:
            assert record.table_key == "SH.COSTS"

        runner = build_worker_runner(
            store=store,
            cache=worker_cache,
            executor=minimal_executor,
            worker_id="goe-worker-completion-cache",
        )
        store.enqueue(execution_id="exec-min-cache", owner_table="sh.costs", payload={"owner_table": "sh.costs"})

        assert await runner.process_once() == 1
        assert await http_cache.get("executions:summary") is None
        assert await http_cache.get("schemas:SH") is None
        assert await http_cache.get("tables:SH:COSTS") is None
    finally:
        await worker_cache.aclose()
        await http_cache.aclose()


@pytest.mark.anyio
async def test_worker_runner_cooperative_cancellation_unwinds_lock_and_releases_unique_key() -> None:
    """Verify cancel_job triggers renew_lease CANCEL_REQUESTED, _CooperativeCancelSink abort, and lock unwind."""
    state = make_fake_oracle_state()
    store = make_fake_oracle_job_store(state)
    cache = ListenerCache(max_entries=32, default_ttl_seconds=60.0, cache_url="memory://")
    exec_id = "00000000-0000-0000-0000-000000000031"
    store.enqueue(execution_id=exec_id, owner_table="sh.sales", payload={"owner_table": "sh.sales"})
    await cache.set("executions:active", [exec_id])
    await cache.set("tables:SH:SALES", {"locked": True})

    events_log: list[str] = []
    started = asyncio.Event()

    async def lock_holding_executor(
        record: JobRecord,
        cancel_event: threading.Event,
        sinks: tuple[ExecutionSink, ...],
    ) -> None:
        del record, cancel_event
        started.set()

        def _sync_work() -> None:
            events_log.append("lock_acquired")
            try:
                while True:
                    for sink in sinks:
                        sink.emit(LogEvent(line="step tick"))
                    threading.Event().wait(0.01)
            finally:
                events_log.append("lock_released")

        await asyncio.to_thread(_sync_work)

    runner = build_worker_runner(
        store=store,
        cache=cache,
        executor=lock_holding_executor,
        worker_id="goe-worker-coop",
        lease_seconds=120,
        heartbeat_interval_seconds=0.02,
    )

    async def _trigger_cancel() -> None:
        await started.wait()
        await asyncio.sleep(0.02)
        store.cancel_job(execution_id=exec_id, reason="Operator requested cancel")

    cancel_task = asyncio.create_task(_trigger_cancel())
    processed = await runner.process_once()
    await cancel_task

    assert processed == 1
    assert events_log == ["lock_acquired", "lock_released"]
    assert any("RETURNING CANCEL_REQUESTED INTO" in sql.upper() for sql, _ in state["executed"])

    final = store.get_job_by_execution_id(exec_id)
    assert final is not None
    assert final.status is JobState.CANCELLED
    assert final.cancel_requested is True
    assert store.get_active_job_for_table("SH.SALES") is None

    requeued = store.enqueue(
        execution_id="00000000-0000-0000-0000-000000000032",
        owner_table="sh.sales",
        payload={"owner_table": "sh.sales"},
    )
    assert requeued.status is JobState.PENDING
    assert await cache.get("executions:active") is None
    assert await cache.get("tables:SH:SALES") is None
    await cache.aclose()


@pytest.mark.anyio
async def test_worker_runner_lame_duck_sigterm_drain_releases_job_without_burning_attempt() -> None:
    """Verify SIGTERM lame-duck drain flips HealthProbeServer to 503 and releases jobs back to ready."""
    store = make_fake_oracle_job_store()
    exec_id = "exec-sigterm-drain"
    enqueued = store.enqueue(
        execution_id=exec_id,
        owner_table="sh.orders",
        payload={"owner_table": "sh.orders"},
    )
    started = asyncio.Event()
    unblock = asyncio.Event()

    async def long_running_executor(record: JobRecord) -> None:
        assert record.job_id == enqueued.job_id
        started.set()
        await unblock.wait()

    lame_duck = LameDuckController(drain_grace_seconds=0.05)
    runner = build_worker_runner(
        store=store,
        executor=long_running_executor,
        worker_id="goe-worker-sigterm",
        drain_timeout_seconds=0.05,
        heartbeat_interval_seconds=0.05,
        lame_duck=lame_duck,
        health_port=0,
    )
    assert isinstance(runner.health_probe_server, HealthProbeServer)

    bound_port = await runner.start_health_probe()
    assert bound_port is not None
    try:
        status_before, body_before = await _http_get_probe(bound_port, "/healthz")
        assert status_before == 200
        assert '"ok"' in body_before

        process_task = asyncio.create_task(runner.process_once())
        await started.wait()

        in_flight = store.get_job_by_execution_id(exec_id)
        assert in_flight is not None
        assert in_flight.status is JobState.RUNNING
        assert in_flight.attempt == 1

        released_count = await runner.handle_sigterm()
        with suppress(asyncio.CancelledError):
            await process_task

        assert released_count == 1
        assert lame_duck.is_lame_duck is True

        status_after, body_after = await _http_get_probe(bound_port, "/healthz")
        assert status_after == 503
        assert '"lame_duck"' in body_after

        after_drain = store.get_job_by_execution_id(exec_id)
        assert after_drain is not None
        assert after_drain.status is JobState.PENDING
        assert after_drain.attempt == 1
        assert after_drain.worker_id is None
        assert after_drain.lease_expires_at is None

        reclaimed = store.claim_batch(worker_id="goe-worker-replacement", limit=1, lease_seconds=120)
        assert len(reclaimed) == 1
        assert reclaimed[0].job_id == enqueued.job_id
        assert reclaimed[0].attempt == 1
        assert reclaimed[0].status is JobState.RUNNING
    finally:
        unblock.set()
        await runner.stop_health_probe()


@pytest.mark.anyio
async def test_lame_duck_during_claim_immediately_releases_job_back_to_ready() -> None:
    """Verify a shutdown signal triggered while claim is in flight immediately calls release_job."""
    store = make_fake_oracle_job_store()
    enqueued = store.enqueue(
        execution_id="exec-claim-race",
        owner_table="sh.items",
        payload={"owner_table": "sh.items"},
    )
    lame_duck = LameDuckController()
    original_claim = store.claim

    def _claim_with_concurrent_sigterm(*args: Any, **kwargs: Any) -> list[Any]:
        claimed_entries = original_claim(*args, **kwargs)
        lame_duck.enter_lame_duck()
        return claimed_entries

    store.claim = _claim_with_concurrent_sigterm  # type: ignore[method-assign]
    backend = GOECommandQueueBackend(store, lame_duck=lame_duck)

    envelopes = await backend.dequeue(["io"], batch_size=2)
    assert envelopes == []
    assert backend.released_count == 1

    record = store.get_job_by_execution_id("exec-claim-race")
    assert record is not None
    assert record.job_id == enqueued.job_id
    assert record.status is JobState.PENDING
    assert record.attempt == 1
    assert record.worker_id is None


def test_cooperative_cancel_sink_raises_job_cancelled_error() -> None:
    """Verify _CooperativeCancelSink passes events when unset and raises JobCancelledError once set."""
    cancel_event = threading.Event()
    sink = _CooperativeCancelSink(cancel_event)

    sink.emit(LogEvent(line="before cancel"))
    cancel_event.set()
    with pytest.raises(JobCancelledError, match="cancelled"):
        sink.emit(LogEvent(line="after cancel"))
    sink.close()


def test_diagnostics_skill_references_goe_queue_jobs() -> None:
    """Verify goe-diagnostics-and-recovery SKILL.md references GOE_QUEUE_JOBS with zero GOE_LISTENER_JOBS."""
    content = DIAGNOSTICS_SKILL_PATH.read_text(encoding="utf-8")
    assert "GOE_QUEUE_JOBS" in content
    assert "GOE_LISTENER_JOBS" not in content


def test_oracle_job_store_table_exclusivity_and_lifecycle() -> None:
    """Verify GOEOracleQueueStore enforces table exclusivity across active states and allows re-enqueue after completion."""
    store = make_fake_oracle_job_store()
    assert store.backend_name == "oracle"

    now = datetime(2026, 10, 24, 12, 0, 0, tzinfo=UTC)
    first = store.enqueue(
        execution_id="exec-1",
        owner_table="sh.sales",
        payload={"owner_table": "sh.sales", "execute": True},
        now=now,
    )
    assert first.status is JobState.PENDING
    assert first.table_key == "SH.SALES"

    with pytest.raises(DuplicateActiveTableJobError) as exc_info:
        store.enqueue(
            execution_id="exec-2",
            owner_table="SH.SALES",
            payload={"owner_table": "SH.SALES"},
            now=now,
        )
    assert exc_info.value.table_key == "SH.SALES"
    assert exc_info.value.existing_execution_id == "exec-1"

    claimed = store.claim_batch(worker_id="worker-a", limit=2, lease_seconds=120, now=now)
    assert len(claimed) == 1
    assert claimed[0].job_id == first.job_id
    assert claimed[0].status is JobState.RUNNING
    assert claimed[0].attempt == 1

    with pytest.raises(DuplicateActiveTableJobError):
        store.enqueue(
            execution_id="exec-3",
            owner_table="sh.sales",
            payload={"owner_table": "sh.sales"},
            now=now,
        )

    assert store.mark_running(job_id=first.job_id, worker_id="worker-a", lease_seconds=120, now=now) is True
    with pytest.raises(DuplicateActiveTableJobError):
        store.enqueue(
            execution_id="exec-4",
            owner_table="sh.sales",
            payload={"owner_table": "sh.sales"},
            now=now,
        )

    assert store.mark_succeeded(job_id=first.job_id, worker_id="worker-a", now=now + timedelta(seconds=10)) is True
    completed = store.get_job_by_execution_id("exec-1")
    assert completed is not None
    assert completed.status is JobState.SUCCEEDED
    assert completed.lease_expires_at is None

    second = store.enqueue(
        execution_id="exec-5",
        owner_table="sh.sales",
        payload={"owner_table": "sh.sales"},
        now=now + timedelta(seconds=20),
    )
    assert second.status is JobState.PENDING
    assert second.execution_id == "exec-5"


def test_oracle_job_store_claim_batch_uses_skip_locked_and_fetchmany() -> None:
    """Verify GOEOracleQueueStore claims with FOR UPDATE SKIP LOCKED + fetchmany(limit) and enforces table exclusivity."""
    now = datetime(2026, 10, 24, 12, 0, 0, tzinfo=UTC)
    now_ms = int(now.timestamp() * 1000)
    pending_rows = [
        (
            f"job-{idx}",
            f"exec-{idx}",
            "default",
            GOE_COMMAND_TASK_NAME,
            f"SH.TABLE_{idx}",
            b'{"table": "SH.SALES"}',
            0,
            3,
            "ready",
            None,
            0,
            None,
            None,
            None,
            0,
            None,
            None,
            None,
            None,
            None,
            0,
            now_ms,
            now_ms,
        )
        for idx in range(1, 5)
    ]
    state = make_fake_oracle_state(pending_rows=pending_rows)
    store = GOEOracleQueueStore(
        connection_factory=lambda: FakeOracleConnection(state),
        repo_user="GOE_REPO",
    )

    claimed = store.claim_batch(worker_id="ora-worker-1", limit=2, lease_seconds=120, now=now)
    assert len(claimed) == 2
    assert [job.job_id for job in claimed] == ["job-1", "job-2"]
    assert all(job.status is JobState.RUNNING for job in claimed)
    assert all(job.attempt == 1 for job in claimed)
    assert state["fetchmany_limits"] == [2]
    assert any("FOR UPDATE SKIP LOCKED" in sql.upper() for sql, _ in state["executed"])
    assert not any("FETCH FIRST" in sql.upper() for sql, _ in state["executed"])

    store.enqueue(
        execution_id="exec-dup-1",
        owner_table="sh.sales",
        payload={"owner_table": "sh.sales"},
        now=now,
    )
    with pytest.raises(DuplicateActiveTableJobError) as exc_info:
        store.enqueue(
            execution_id="exec-dup-2",
            owner_table="SH.SALES",
            payload={"owner_table": "SH.SALES"},
            now=now,
        )
    assert exc_info.value.table_key == "SH.SALES"
    assert exc_info.value.existing_execution_id == "exec-dup-1"


def test_create_job_store_returns_oracle_job_store() -> None:
    """Verify create_job_store always constructs an GOEOracleQueueStore."""
    ora_state = make_fake_oracle_state()
    oracle_store = create_job_store(
        connection_factory=lambda: FakeOracleConnection(ora_state),
        repo_user="GOE_REPO",
    )
    assert isinstance(oracle_store, GOEOracleQueueStore)
    assert oracle_store.probe_tables() is True

    default_store = create_job_store()
    assert isinstance(default_store, GOEOracleQueueStore)


@pytest.mark.anyio
async def test_durable_job_worker_renews_lease_during_slow_execution() -> None:
    """Verify DurableJobWorker renews the lease via QueueService/WorkerRunner while a slow job executes."""
    store = make_fake_oracle_job_store()
    base_now = datetime(2026, 10, 24, 12, 0, 0, tzinfo=UTC)
    enqueued = store.enqueue(
        execution_id="exec-slow",
        owner_table="sh.sales",
        payload={"owner_table": "sh.sales"},
        now=base_now,
    )

    observed_leases: list[datetime] = []

    async def slow_executor(record: JobRecord) -> None:
        for _ in range(3):
            await asyncio.sleep(0.05)
            current = store.get_job_by_execution_id(record.execution_id)
            assert current is not None
            assert current.status is JobState.RUNNING
            assert current.lease_expires_at is not None
            observed_leases.append(current.lease_expires_at)

    worker = DurableJobWorker(
        store=store,
        executor=slow_executor,
        worker_id="worker-lease-test",
        lease_seconds=120,
        heartbeat_interval_seconds=0.03,
        poll_interval_seconds=0.02,
    )
    processed = await worker.process_once()
    assert len(processed) == 1
    assert processed[0].job_id == enqueued.job_id
    assert len(observed_leases) >= 2
    assert observed_leases[-1] > observed_leases[0]

    final_record = store.get_job_by_execution_id("exec-slow")
    assert final_record is not None
    assert final_record.status is JobState.SUCCEEDED
    assert final_record.lease_expires_at is None


def test_reap_expired_leases_and_node_heartbeats() -> None:
    """Verify expired leases transition to PENDING or DEAD_LETTER and node heartbeats filter expired rows."""
    store = make_fake_oracle_job_store()
    t0 = datetime(2026, 10, 24, 12, 0, 0, tzinfo=UTC)

    job = store.enqueue(
        execution_id="exec-reap",
        owner_table="sh.customers",
        payload={"owner_table": "sh.customers"},
        max_attempts=2,
        now=t0,
    )
    claimed = store.claim_batch(worker_id="worker-dead", limit=1, lease_seconds=60, now=t0)
    assert len(claimed) == 1
    assert claimed[0].attempt == 1
    store.mark_running(job_id=job.job_id, worker_id="worker-dead", lease_seconds=60, now=t0)

    worker = DurableJobWorker(
        store=store,
        worker_id="worker-reaper",
        endpoint_id="endpoint-1",
        listener_group_id="group-1",
        host_url="http://127.0.0.1:8000",
        heartbeat_interval_seconds=30,
    )
    reaped_count = worker.reap_expired_leases(now=t0 + timedelta(seconds=61))
    assert reaped_count == 1
    requeued = store.get_job_by_execution_id("exec-reap")
    assert requeued is not None
    assert requeued.status is JobState.PENDING
    assert requeued.attempt == 2

    claimed_again = store.claim_batch(
        worker_id="worker-dead-2", limit=1, lease_seconds=60, now=t0 + timedelta(seconds=62)
    )
    assert len(claimed_again) == 1
    assert claimed_again[0].attempt == 2

    reaped_dead = worker.reap_expired_leases(now=t0 + timedelta(seconds=130))
    assert reaped_dead == 1
    dead_lettered = store.get_job_by_execution_id("exec-reap")
    assert dead_lettered is not None
    assert dead_lettered.status is JobState.DEAD_LETTER

    hb = worker.publish_node_heartbeat(now=t0)
    active = store.list_active_heartbeats(now=t0 + timedelta(seconds=30))
    assert len(active) == 1
    assert active[0].endpoint_id == hb.endpoint_id

    expired = store.list_active_heartbeats(now=hb.expires_at + timedelta(seconds=1))
    assert expired == []


def test_oracle_cancel_job_state_machine_and_reaping() -> None:
    """Verify pending, claimed, running, and terminal cancellation and expired lease reaping on GOEOracleQueueStore."""
    store = make_fake_oracle_job_store()
    t0 = datetime(2026, 10, 24, 12, 0, 0, tzinfo=UTC)

    pending_job = store.enqueue(
        execution_id="00000000-0000-0000-0000-000000000021",
        owner_table="sh.sales",
        payload={"owner_table": "sh.sales"},
        now=t0,
    )
    cancelled_pending = store.cancel_job(
        execution_id=pending_job.execution_id,
        reason="Cancelled by operator",
        now=t0 + timedelta(seconds=5),
    )
    assert cancelled_pending is not None
    assert cancelled_pending.status is JobState.CANCELLED
    assert cancelled_pending.cancel_requested is True
    assert cancelled_pending.finished_at is not None
    assert cancelled_pending.lease_expires_at is None
    assert store.get_active_job_for_table("sh.sales") is None
    assert store.claim_batch(worker_id="w1", limit=5, now=t0 + timedelta(seconds=6)) == []

    idempotent = store.cancel_job(execution_id=pending_job.execution_id, now=t0 + timedelta(seconds=10))
    assert idempotent is not None
    assert idempotent.status is JobState.CANCELLED
    assert store.cancel_job(execution_id="00000000-0000-0000-0000-000000000099") is None

    running_job = store.enqueue(
        execution_id="00000000-0000-0000-0000-000000000022",
        owner_table="sh.sales",
        payload={"owner_table": "sh.sales"},
        now=t0 + timedelta(seconds=15),
    )
    store.claim_batch(worker_id="w1", limit=1, lease_seconds=30, now=t0 + timedelta(seconds=15))
    store.mark_running(job_id=running_job.job_id, worker_id="w1", lease_seconds=30, now=t0 + timedelta(seconds=15))

    flagged_running = store.cancel_job(
        execution_id=running_job.execution_id,
        reason="Abort long offload",
        now=t0 + timedelta(seconds=20),
    )
    assert flagged_running is not None
    assert flagged_running.status is JobState.RUNNING
    assert flagged_running.cancel_requested is True

    reaped = store.reap_expired_leases(now=t0 + timedelta(seconds=60))
    assert reaped == 1
    after_reap = store.get_job_by_execution_id(running_job.execution_id)
    assert after_reap is not None
    assert after_reap.status is JobState.CANCELLED
    assert after_reap.lease_expires_at is None


@pytest.mark.anyio
async def test_cooperative_cancel_sink_unwinds_worker_thread_before_mark_cancelled() -> None:
    """Verify DurableJobWorker cooperative cancel trips _CooperativeCancelSink and unwinds thread lock."""
    store = make_fake_oracle_job_store()
    exec_id = "00000000-0000-0000-0000-000000000033"
    store.enqueue(
        execution_id=exec_id,
        owner_table="sh.sales",
        payload={"owner_table": "sh.sales"},
    )
    events_log: list[str] = []

    async def thread_backed_executor(record: JobRecord, cancel_event: threading.Event) -> None:
        del record
        sink = _CooperativeCancelSink(cancel_event)

        def _sync_work() -> None:
            events_log.append("lock_acquired")
            try:
                while True:
                    sink.emit(LogEvent(line="step tick"))
                    threading.Event().wait(0.01)
            finally:
                events_log.append("lock_released")

        await asyncio.to_thread(_sync_work)

    worker = DurableJobWorker(
        store=store,
        executor=thread_backed_executor,
        worker_id="worker-coop",
        lease_seconds=120,
        heartbeat_interval_seconds=0.02,
        poll_interval_seconds=0.01,
    )

    async def _trigger_cancel() -> None:
        await asyncio.sleep(0.03)
        store.cancel_job(execution_id=exec_id, reason="Operator requested cancel")

    cancel_task = asyncio.create_task(_trigger_cancel())
    await worker.process_once()
    await cancel_task

    final = store.get_job_by_execution_id(exec_id)
    assert final is not None
    assert final.status is JobState.CANCELLED
    assert final.cancel_requested is True
    assert events_log == ["lock_acquired", "lock_released"]


@pytest.mark.anyio
async def test_stale_ack_after_release_and_reclaim_does_not_clobber_worker_b() -> None:
    """Verify Worker A's stale ack after release_job and Worker B reclaim leaves Worker B's job and unique key intact."""
    state = make_fake_oracle_state()
    store = make_fake_oracle_job_store(state)
    t0 = datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)
    record = store.enqueue(
        execution_id="exec-reclaim-1",
        owner_table="SH.RECLAIMED",
        payload={"owner_table": "SH.RECLAIMED"},
        now=t0,
    )

    plugin_a = build_queue_plugin(store=store, worker_id="worker-a")
    plugin_b = build_queue_plugin(store=store, worker_id="worker-b")
    backend_a = plugin_a.service.backend
    backend_b = plugin_b.service.backend
    assert isinstance(backend_a, GOECommandQueueBackend)
    assert isinstance(backend_b, GOECommandQueueBackend)

    envelopes_a = await backend_a.dequeue(["io"], batch_size=1)
    assert len(envelopes_a) == 1
    assert await backend_a.release_job(job_id=record.job_id, worker_id="worker-a") is True

    envelopes_b = await backend_b.dequeue(["io"], batch_size=1)
    assert len(envelopes_b) == 1
    assert envelopes_b[0].attempt == 1

    assert await backend_a.ack(envelopes_a[0]) is False

    after_stale_ack = store.get_job_by_execution_id("exec-reclaim-1")
    assert after_stale_ack is not None
    assert after_stale_ack.status is JobState.RUNNING
    assert after_stale_ack.worker_id == "worker-b"
    assert "SH.RECLAIMED" in state["unique_keys"]

    assert await backend_b.ack(envelopes_b[0]) is True
    completed = store.get_job_by_execution_id("exec-reclaim-1")
    assert completed is not None
    assert completed.status is JobState.SUCCEEDED
    assert "SH.RECLAIMED" not in state["unique_keys"]


@pytest.mark.anyio
async def test_base_worker_runner_lame_duck_drains_cooperatively_and_close_releases_active_jobs() -> None:
    """Verify base WorkerRunner lame_duck transition aborts active job via sink and backend.close releases active claims."""
    assert jobs_pkg.GOEWorkerRunner is GOEWorkerRunner
    assert jobs_pkg.GOECommandQueueBackend is GOECommandQueueBackend
    assert jobs_pkg.build_queue_plugin is build_queue_plugin
    assert jobs_pkg.build_worker_runner is build_worker_runner

    state = make_fake_oracle_state()
    store = make_fake_oracle_job_store(state)
    lame_duck = LameDuckController(drain_grace_seconds=5.0)
    started = asyncio.Event()

    async def sink_polling_executor(
        record: JobRecord,
        cancel_event: threading.Event,
        sinks: tuple[Any, ...],
    ) -> None:
        del record, cancel_event
        started.set()
        for _ in range(100):
            for sink in sinks:
                sink.emit(LogEvent(line="working"))
            await asyncio.sleep(0.01)

    store.enqueue(
        execution_id="exec-base-drain",
        owner_table="SH.DRAIN_BASE",
        payload={"owner_table": "SH.DRAIN_BASE"},
    )
    plugin = build_queue_plugin(
        store=store,
        executor=sink_polling_executor,
        worker_id="worker-base",
        heartbeat_interval_seconds=30.0,
        lame_duck=lame_duck,
    )
    assert isinstance(plugin.service.backend, GOECommandQueueBackend)
    assert not hasattr(plugin.service.backend, "_settled_jobs")
    assert plugin.service.config.on_drain == plugin.service.backend.on_drain
    base_runner = WorkerRunner(
        WorkerRunner.parse_lanes("io", "1", drain_timeout_s=5.0),
        queue_service=plugin.service,
        lame_duck=lame_duck,
    )
    assert base_runner.on_drain == plugin.service.backend.on_drain

    run_task = asyncio.create_task(base_runner.run(install_signal_handlers=False, poll_interval_s=0.01))
    await asyncio.wait_for(started.wait(), timeout=2.0)
    lame_duck.enter_lame_duck()
    await base_runner.stop()
    await asyncio.wait_for(run_task, timeout=2.0)
    assert base_runner.metrics["io"].released_total == 1
    assert base_runner.metrics["io"].processed_total == 0

    drained = store.get_job_by_execution_id("exec-base-drain")
    assert drained is not None
    assert drained.status is JobState.PENDING
    assert drained.attempt == 1
    assert drained.worker_id is None
    assert "SH.DRAIN_BASE" in state["unique_keys"]

    backend_close_test = build_queue_plugin(store=store, worker_id="worker-close").service.backend
    assert isinstance(backend_close_test, GOECommandQueueBackend)
    claimed = await backend_close_test.dequeue(["io"], batch_size=1)
    assert len(claimed) == 1
    assert claimed[0].task_id in backend_close_test.active_job_ids
    await backend_close_test.close()

    released_on_close = store.get_job_by_execution_id("exec-base-drain")
    assert released_on_close is not None
    assert released_on_close.status is JobState.PENDING
    assert released_on_close.worker_id is None
    assert backend_close_test.active_job_ids == frozenset()


async def _http_get_probe(port: int, path: str) -> tuple[int, str]:
    """Perform a minimal HTTP/1.1 GET request against a local HealthProbeServer port."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        request = f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n"
        writer.write(request.encode("ascii"))
        await writer.drain()
        raw = await reader.read()
    finally:
        writer.close()
        with suppress(OSError):
            await writer.wait_closed()
    head, _, body = raw.partition(b"\r\n\r\n")
    status_line = head.split(b"\r\n", 1)[0].decode("ascii", errors="replace")
    status_code = int(status_line.split(" ", 2)[1])
    return status_code, body.decode("utf-8", errors="replace")
