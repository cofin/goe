# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for GOE_QUEUE_* DDL, GOEOracleQueueStore, GOEAsyncOracleQueueStore, and GOEQueueBackend."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from vertebra.db.driver.capabilities import AsyncQueueStore, QueueEntry, SyncQueueStore
from vertebra.framework.queues.base import QueueBackend, TaskEnvelope

from goe.listener.jobs.models import JobState, NodeHeartbeat
from goe.listener.jobs.store import (
    DEFAULT_TASK_NAME,
    JOB_QUEUE_SQL_PATH,
    DuplicateActiveTableJobError,
    GOEAsyncOracleQueueStore,
    GOEOracleQueueStore,
    GOEQueueBackend,
    JobStoreProtocol,
    LeaseRenewalResult,
    create_async_job_store,
    create_job_store,
)
from goe.persistence.statements import NamedStatements
from tests.unit.listener.conftest import (
    FakeAsyncOracleConnection,
    FakeOracleConnection,
    make_fake_async_oracle_job_store,
    make_fake_oracle_job_store,
    make_fake_oracle_state,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
DDL_24_PATH = REPO_ROOT / "src" / "goe" / "persistence" / "oracle" / "ddl" / "sql" / "create_offload_repo_24.sql"


@pytest.mark.parametrize("sql_path", [DDL_24_PATH, JOB_QUEUE_SQL_PATH], ids=["create_offload_repo_24", "job_queue"])
def test_ddl_and_named_sql_declare_goe_queue_tables_with_zero_retired_tokens(sql_path: Path) -> None:
    """Verify DDL and named SQL declare GOE_QUEUE_* plus GOE_LISTENER_ENDPOINTS with zero retired prefixes."""
    text = sql_path.read_text(encoding="utf-8")
    upper = text.upper()
    assert "GOE_QUEUE_JOBS" in upper
    assert "GOE_QUEUE_LEASES" in upper
    assert "GOE_QUEUE_UNIQUE_KEYS" in upper
    assert "GOE_LISTENER_ENDPOINTS" in upper
    assert "VERTEBRA_" not in upper
    assert "GOE_LISTENER_JOBS" not in upper


@pytest.mark.parametrize(
    "expected_token",
    [
        "JOB_ID",
        "EXECUTION_ID",
        "QUEUE",
        "TASK_NAME",
        "TABLE_KEY",
        "PAYLOAD",
        "ATTEMPT",
        "MAX_ATTEMPTS",
        "STATUS",
        "SCHEDULED_AT_MS",
        "LEASE_UNTIL_MS",
        "WORKER_ID",
        "HEADERS",
        "LAST_ERROR",
        "PRIORITY",
        "EXPIRES_AT_MS",
        "COMPLETED_AT_MS",
        "HEARTBEAT_AT_MS",
        "RESULT",
        "ERROR",
        "CANCEL_REQUESTED",
        "CREATED_AT_MS",
        "UPDATED_AT_MS",
        "GOE_QUEUE_JOBS_CLAIM_IX",
        "GOE_QUEUE_JOBS_STALE_IX",
        "GOE_QUEUE_JOBS_TERMINAL_IX",
        "GOE_QUEUE_JOBS_CREATED_IX",
        "LEASE_KEY",
        "OWNER_ID",
        "UNIQUE_KEY",
    ],
)
def test_create_offload_repo_24_declares_required_columns_and_indexes(expected_token: str) -> None:
    """Verify create_offload_repo_24.sql defines every required GOE_QUEUE_* column and index."""
    ddl_upper = DDL_24_PATH.read_text(encoding="utf-8").upper()
    assert expected_token in ddl_upper


def test_job_queue_sql_renders_schema_qualified_statements() -> None:
    """Verify job_queue.sql qualifies all GOE_QUEUE_* and GOE_LISTENER_ENDPOINTS tables via repo_user slot."""
    statements = NamedStatements(JOB_QUEUE_SQL_PATH, slots={"repo_user": "custom_repo"})
    assert "CUSTOM_REPO.GOE_QUEUE_JOBS" in statements.text("oracle_insert_job")
    assert "CUSTOM_REPO.GOE_QUEUE_UNIQUE_KEYS" in statements.text("oracle_reserve_identity")
    assert "CUSTOM_REPO.GOE_QUEUE_LEASES" in statements.text("oracle_acquire_lease")
    assert "CUSTOM_REPO.GOE_LISTENER_ENDPOINTS" in statements.text("oracle_upsert_heartbeat")
    assert "FETCH FIRST :limit ROWS ONLY" in statements.text("oracle_list_jobs")
    assert "RETURNING CANCEL_REQUESTED INTO :out_cancel_requested" in statements.text("oracle_renew_lease")


def test_store_and_backend_protocol_conformance() -> None:
    """Verify sync store, async store, and backend satisfy Vertebra and GOE runtime protocols."""
    state = make_fake_oracle_state()
    sync_store = create_job_store(connection_factory=lambda: FakeOracleConnection(state), repo_user="GOE_REPO")
    async_store = create_async_job_store(
        connection_factory=lambda: FakeAsyncOracleConnection(state),
        repo_user="GOE_REPO",
    )
    backend = GOEQueueBackend(sync_store, async_store=async_store)

    assert isinstance(sync_store, GOEOracleQueueStore)
    assert isinstance(sync_store, SyncQueueStore)
    assert isinstance(sync_store, JobStoreProtocol)
    assert isinstance(async_store, GOEAsyncOracleQueueStore)
    assert isinstance(async_store, AsyncQueueStore)
    assert isinstance(backend, QueueBackend)
    assert sync_store.probe_tables() is True


def test_atomic_active_table_reservation_and_duplicate_conflict() -> None:
    """Verify enqueue and reserve_identity enforce case-insensitive table exclusivity with existing execution_id."""
    state = make_fake_oracle_state()
    store = make_fake_oracle_job_store(state)
    now = datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)

    first = store.enqueue(
        execution_id="exec-sh-sales-1",
        owner_table="SH.SALES",
        payload={"owner_table": "SH.SALES", "execute": True},
        now=now,
    )
    assert first.status is JobState.PENDING
    assert first.table_key == "SH.SALES"
    assert any("MERGE INTO GOE_REPO.GOE_QUEUE_UNIQUE_KEYS" in sql.upper() for sql, _ in state["executed"])

    with pytest.raises(DuplicateActiveTableJobError) as exc_info:
        store.enqueue(
            execution_id="exec-sh-sales-2",
            owner_table="sh.sales",
            payload={"owner_table": "sh.sales"},
            now=now,
        )
    assert exc_info.value.table_key == "SH.SALES"
    assert exc_info.value.existing_execution_id == "exec-sh-sales-1"

    with pytest.raises(DuplicateActiveTableJobError) as reserve_exc:
        store.reserve_identity("sh.sales", job_id="job-other", task_name=DEFAULT_TASK_NAME, now=now)
    assert reserve_exc.value.table_key == "SH.SALES"
    assert reserve_exc.value.existing_execution_id == "exec-sh-sales-1"

    claimed = store.claim_batch(worker_id="worker-1", limit=1, lease_seconds=120, now=now)
    assert len(claimed) == 1
    assert store.mark_succeeded(job_id=first.job_id, worker_id="worker-1", now=now + timedelta(seconds=10)) is True

    second = store.enqueue(
        execution_id="exec-sh-sales-3",
        owner_table="sh.sales",
        payload={"owner_table": "sh.sales"},
        now=now + timedelta(seconds=20),
    )
    assert second.execution_id == "exec-sh-sales-3"
    assert second.table_key == "SH.SALES"


def test_claim_batch_uses_skip_locked_bounded_cursor_and_projects_running() -> None:
    """Verify claim_batch uses FOR UPDATE SKIP LOCKED with bounded arraysize/prefetchrows, fetch_lobs=False, and RUNNING DTOs."""
    state = make_fake_oracle_state()
    store = make_fake_oracle_job_store(state)
    now = datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)

    store.enqueue(execution_id="exec-1", owner_table="SH.T1", payload={"owner_table": "SH.T1"}, now=now)
    store.enqueue(
        execution_id="exec-2",
        owner_table="SH.T2",
        payload={"owner_table": "SH.T2"},
        now=now + timedelta(seconds=1),
    )
    store.enqueue(
        execution_id="exec-3",
        owner_table="SH.T3",
        payload={"owner_table": "SH.T3"},
        now=now + timedelta(seconds=2),
    )

    claimed = store.claim_batch(worker_id="worker-a", limit=2, lease_seconds=90, now=now + timedelta(seconds=3))
    assert len(claimed) == 2
    assert [job.execution_id for job in claimed] == ["exec-1", "exec-2"]
    assert all(job.status is JobState.RUNNING for job in claimed)
    assert all(job.attempt == 1 for job in claimed)
    assert state["fetchmany_limits"] == [2]
    assert state["cursor_settings"] == [{"arraysize": 2, "prefetchrows": 2, "fetch_lobs": False}]

    claim_sqls = [sql.upper() for sql, _ in state["executed"] if "FOR UPDATE SKIP LOCKED" in sql.upper()]
    assert len(claim_sqls) == 1
    assert "FETCH FIRST" not in claim_sqls[0]


def test_single_round_trip_renew_lease_and_release_job_preserve_attempt() -> None:
    """Verify renew_lease returns cancel_requested in one round trip and release_job returns claimed to ready without burning attempts."""
    state = make_fake_oracle_state()
    store = make_fake_oracle_job_store(state)
    t0 = datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)

    job = store.enqueue(
        execution_id="exec-drain", owner_table="SH.ORDERS", payload={"owner_table": "SH.ORDERS"}, now=t0
    )
    claimed = store.claim_batch(worker_id="worker-1", limit=1, lease_seconds=60, now=t0)
    assert len(claimed) == 1
    assert claimed[0].attempt == 1
    assert claimed[0].status is JobState.RUNNING

    before_exec_count = len(state["executed"])
    ok_renewal = store.renew_lease(
        job_id=job.job_id,
        worker_id="worker-1",
        lease_seconds=120,
        now=t0 + timedelta(seconds=10),
    )
    assert ok_renewal == LeaseRenewalResult(renewed=True, cancel_requested=False)
    assert bool(ok_renewal) is True
    assert len(state["executed"]) - before_exec_count == 1
    assert "RETURNING CANCEL_REQUESTED INTO" in state["executed"][-1][0].upper()

    flagged = store.cancel_job(execution_id="exec-drain", reason="Operator abort", now=t0 + timedelta(seconds=15))
    assert flagged is not None
    assert flagged.status is JobState.RUNNING
    assert flagged.cancel_requested is True

    before_cancel_renew = len(state["executed"])
    cancel_renewal = store.renew_lease(
        job_id=job.job_id,
        worker_id="worker-1",
        lease_seconds=120,
        now=t0 + timedelta(seconds=20),
    )
    assert cancel_renewal == LeaseRenewalResult(renewed=True, cancel_requested=True)
    assert len(state["executed"]) - before_cancel_renew == 1

    wrong_worker = store.renew_lease(
        job_id=job.job_id,
        worker_id="worker-other",
        lease_seconds=120,
        now=t0 + timedelta(seconds=25),
    )
    assert wrong_worker == LeaseRenewalResult(renewed=False, cancel_requested=False)
    assert bool(wrong_worker) is False

    drain_job = store.enqueue(
        execution_id="exec-sigterm",
        owner_table="SH.ITEMS",
        payload={"owner_table": "SH.ITEMS"},
        now=t0,
    )
    drain_claimed = store.claim_batch(worker_id="worker-sigterm", limit=1, lease_seconds=60, now=t0)
    assert drain_claimed[0].job_id == drain_job.job_id
    assert drain_claimed[0].attempt == 1

    released = store.release_job(job_id=drain_job.job_id, worker_id="worker-sigterm", now=t0 + timedelta(seconds=5))
    assert released is True
    after_release = store.get_job_by_execution_id("exec-sigterm")
    assert after_release is not None
    assert after_release.status is JobState.PENDING
    assert after_release.attempt == 1
    assert after_release.worker_id is None
    assert after_release.lease_expires_at is None

    reclaimed = store.claim_batch(
        worker_id="worker-replacement", limit=1, lease_seconds=60, now=t0 + timedelta(seconds=6)
    )
    assert len(reclaimed) == 1
    assert reclaimed[0].job_id == drain_job.job_id
    assert reclaimed[0].attempt == 1
    assert reclaimed[0].status is JobState.RUNNING


def test_list_jobs_uses_sql_fetch_first_and_maps_claimed_to_running() -> None:
    """Verify list_jobs(limit=25, status=JobState.RUNNING) binds :limit=25 with FETCH FIRST and maps claimed to RUNNING."""
    state = make_fake_oracle_state()
    store = make_fake_oracle_job_store(state)
    t0 = datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)

    store.enqueue(execution_id="exec-run", owner_table="SH.SALES", payload={"owner_table": "SH.SALES"}, now=t0)
    store.enqueue(
        execution_id="exec-wait",
        owner_table="SH.COSTS",
        payload={"owner_table": "SH.COSTS"},
        now=t0 + timedelta(seconds=1),
    )
    store.claim_batch(worker_id="worker-1", limit=1, lease_seconds=120, now=t0 + timedelta(seconds=2))

    running_jobs = store.list_jobs(limit=25, status=JobState.RUNNING)
    assert len(running_jobs) == 1
    assert running_jobs[0].execution_id == "exec-run"
    assert running_jobs[0].status is JobState.RUNNING

    last_sql, last_params = state["executed"][-1]
    assert "FETCH FIRST :LIMIT ROWS ONLY" in last_sql.upper()
    assert last_params == {"status": "claimed", "limit": 25}


def test_cancel_job_uses_single_connection_and_releases_unique_key() -> None:
    """Verify cancel_job uses one connection, immediately cancels ready jobs, and frees GOE_QUEUE_UNIQUE_KEYS."""
    state = make_fake_oracle_state()
    store = make_fake_oracle_job_store(state)
    t0 = datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)

    store.enqueue(
        execution_id="exec-cancel-ready", owner_table="SH.PRODUCTS", payload={"owner_table": "SH.PRODUCTS"}, now=t0
    )
    conns_before = state["connections_opened"]
    cancelled = store.cancel_job(
        execution_id="exec-cancel-ready", reason="Operator cancel", now=t0 + timedelta(seconds=5)
    )
    assert state["connections_opened"] - conns_before == 1
    assert cancelled is not None
    assert cancelled.status is JobState.CANCELLED
    assert cancelled.cancel_requested is True
    assert store.get_active_job_for_table("SH.PRODUCTS") is None

    requeued = store.enqueue(
        execution_id="exec-cancel-retry",
        owner_table="sh.products",
        payload={"owner_table": "sh.products"},
        now=t0 + timedelta(seconds=10),
    )
    assert requeued.execution_id == "exec-cancel-retry"
    assert store.cancel_job(execution_id="missing-exec") is None


def test_purge_terminal_jobs_removes_only_expired_terminal_rows() -> None:
    """Verify purge_terminal_jobs deletes expired terminal rows while retaining active and recent terminal rows."""
    state = make_fake_oracle_state()
    store = make_fake_oracle_job_store(state)
    t0 = datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)

    old_job = store.enqueue(
        execution_id="exec-old", owner_table="SH.OLD_TBL", payload={"owner_table": "SH.OLD_TBL"}, now=t0
    )
    store.claim_batch(worker_id="w1", limit=1, lease_seconds=60, now=t0)
    store.mark_succeeded(job_id=old_job.job_id, worker_id="w1", now=t0 + timedelta(minutes=1))

    recent_job = store.enqueue(
        execution_id="exec-recent",
        owner_table="SH.RECENT_TBL",
        payload={"owner_table": "SH.RECENT_TBL"},
        now=t0 + timedelta(hours=2),
    )
    store.claim_batch(worker_id="w1", limit=1, lease_seconds=60, now=t0 + timedelta(hours=2))
    store.mark_failed(
        job_id=recent_job.job_id,
        worker_id="w1",
        error_message="boom",
        now=t0 + timedelta(hours=2, minutes=1),
    )

    store.enqueue(
        execution_id="exec-active",
        owner_table="SH.ACTIVE_TBL",
        payload={"owner_table": "SH.ACTIVE_TBL"},
        now=t0,
    )

    purged = store.purge_terminal_jobs(before=t0 + timedelta(hours=1))
    assert purged == 1
    assert store.get_job_by_execution_id("exec-old") is None
    assert store.get_job_by_execution_id("exec-recent") is not None
    assert store.get_job_by_execution_id("exec-active") is not None


def test_reap_expired_leases_and_heartbeats() -> None:
    """Verify reap_expired_leases transitions cancelled, retryable, and dead-lettered claims and heartbeats work."""
    state = make_fake_oracle_state()
    store = make_fake_oracle_job_store(state)
    t0 = datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)

    store.enqueue(
        execution_id="exec-reap",
        owner_table="SH.CUSTOMERS",
        payload={"owner_table": "SH.CUSTOMERS"},
        max_attempts=2,
        now=t0,
    )
    claimed = store.claim_batch(worker_id="worker-dead", limit=1, lease_seconds=60, now=t0)
    assert claimed[0].attempt == 1

    reaped_1 = store.reap_expired_leases(now=t0 + timedelta(seconds=61))
    assert reaped_1 == 1
    requeued = store.get_job_by_execution_id("exec-reap")
    assert requeued is not None
    assert requeued.status is JobState.PENDING
    assert requeued.attempt == 2

    claimed_2 = store.claim_batch(worker_id="worker-dead-2", limit=1, lease_seconds=60, now=t0 + timedelta(seconds=62))
    assert claimed_2[0].attempt == 2

    reaped_2 = store.reap_expired_leases(now=t0 + timedelta(seconds=130))
    assert reaped_2 == 1
    dead = store.get_job_by_execution_id("exec-reap")
    assert dead is not None
    assert dead.status is JobState.DEAD_LETTER
    assert store.get_active_job_for_table("SH.CUSTOMERS") is None

    hb = NodeHeartbeat(
        endpoint_id="ep-1",
        listener_group_id="grp-1",
        host_url="http://127.0.0.1:8000",
        worker_role="all",
        updated_at=t0,
        expires_at=t0 + timedelta(seconds=90),
    )
    store.upsert_heartbeat(hb)
    assert len(store.list_active_heartbeats(now=t0 + timedelta(seconds=30))) == 1
    assert store.list_active_heartbeats(now=t0 + timedelta(seconds=91)) == []


@pytest.mark.anyio
async def test_async_store_and_goe_queue_backend_round_trip() -> None:
    """Verify GOEAsyncOracleQueueStore and GOEQueueBackend support QueueBackend and GOE job operations."""
    state = make_fake_oracle_state()
    sync_store = make_fake_oracle_job_store(state)
    async_store = make_fake_async_oracle_job_store(state)
    backend = GOEQueueBackend(sync_store, async_store=async_store)
    t0 = datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)

    await async_store.ensure_schema()
    assert await async_store.probe_tables() is True

    envelope = TaskEnvelope(
        task_id="task-async-1",
        task_name=DEFAULT_TASK_NAME,
        lane="io",
        kwargs={"execution_id": "exec-async-1", "owner_table": "sh.channels"},
        attempt=1,
        max_retries=2,
        enqueued_at=t0.timestamp(),
    )
    await backend.enqueue(envelope)

    with pytest.raises(DuplicateActiveTableJobError) as conflict:
        await backend.reserve_identity("SH.CHANNELS", job_id="other-job", task_name=DEFAULT_TASK_NAME, now=t0)
    assert conflict.value.existing_execution_id == "exec-async-1"

    claimed_envs = await backend.dequeue(["io"], batch_size=5)
    assert len(claimed_envs) == 1
    assert claimed_envs[0].task_id == "task-async-1"

    running = await backend.list_jobs(limit=10, status=JobState.RUNNING)
    assert len(running) == 1
    assert running[0].execution_id == "exec-async-1"

    await backend.cancel_job(execution_id="exec-async-1", reason="Cancel async", now=t0 + timedelta(seconds=5))
    renewed = await backend.renew_lease(
        job_id="task-async-1",
        worker_id="worker-0",
        lease_seconds=120,
        now=t0 + timedelta(seconds=10),
    )
    assert renewed == LeaseRenewalResult(renewed=True, cancel_requested=True)

    released = await backend.release_job(job_id="task-async-1", worker_id="worker-0", now=t0 + timedelta(seconds=12))
    assert released is True

    cron_lease = await backend.acquire_lease("cron:reap", "node-1", 60.0, slot="slot-1")
    assert cron_lease is not None
    assert cron_lease.owner_id == "node-1"
    renewed_cron = await backend.renew_lease("cron:reap", "node-1", 60.0, slot="slot-2")
    assert renewed_cron is not None
    assert renewed_cron.last_slot == "slot-2"

    entry_dlq = QueueEntry(
        job_id="task-dlq-1",
        queue="io",
        task_name=DEFAULT_TASK_NAME,
        payload=b"{}",
        attempt=1,
        max_attempts=1,
    )
    await async_store.enqueue(entry_dlq)
    claimed_dlq = await backend.dequeue(["io"], batch_size=1)
    assert len(claimed_dlq) == 1
    dlq_record = await backend.nack(claimed_dlq[0], error="fatal", send_to_dlq=True)
    assert dlq_record is not None
    dlq_entries = await backend.list_dlq(limit=10)
    assert len(dlq_entries) == 1
    replayed = await backend.replay_dlq(dlq_entries[0].dlq_id)
    assert replayed is not None
    assert replayed.attempt == 1

    purged = await backend.purge_terminal_jobs(before=t0 + timedelta(days=1))
    assert purged >= 0
    await backend.close()


@pytest.mark.anyio
async def test_worker_fenced_ack_nack_and_async_mark_cancelled() -> None:
    """Verify worker-fenced ack/nack/mark_cancelled reject stale workers after release_job and reclaim."""
    state = make_fake_oracle_state()
    sync_store = make_fake_oracle_job_store(state)
    async_store = make_fake_async_oracle_job_store(state)
    t0 = datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)

    record = sync_store.enqueue(
        execution_id="exec-fence-1",
        owner_table="SH.FENCED",
        payload={"owner_table": "SH.FENCED"},
        now=t0,
    )
    claimed_a = sync_store.claim_batch(worker_id="worker-a", limit=1, lease_seconds=60, now=t0)
    assert len(claimed_a) == 1
    assert claimed_a[0].attempt == 1

    assert sync_store.release_job(job_id=record.job_id, worker_id="worker-a", now=t0 + timedelta(seconds=1)) is True
    claimed_b = sync_store.claim_batch(worker_id="worker-b", limit=1, lease_seconds=60, now=t0 + timedelta(seconds=2))
    assert len(claimed_b) == 1
    assert claimed_b[0].attempt == 1
    assert claimed_b[0].worker_id == "worker-b"

    assert sync_store.ack(record.job_id, attempt=1, worker_id="worker-a") is False
    assert (
        sync_store.nack(
            record.job_id,
            attempt=1,
            error="stale failure",
            retry_delay_s=None,
            worker_id="worker-a",
        )
        is False
    )
    assert await async_store.ack(record.job_id, attempt=1, worker_id="worker-a") is False
    assert (
        await async_store.nack(
            record.job_id,
            attempt=1,
            error="stale async failure",
            retry_delay_s=1.0,
            worker_id="worker-a",
        )
        is False
    )
    assert (
        await async_store.mark_cancelled(
            job_id=record.job_id,
            worker_id="worker-a",
            reason="stale cancel",
            now=t0 + timedelta(seconds=3),
        )
        is False
    )

    still_owned = sync_store.get_job_by_execution_id("exec-fence-1")
    assert still_owned is not None
    assert still_owned.status is JobState.RUNNING
    assert still_owned.worker_id == "worker-b"
    assert "SH.FENCED" in state["unique_keys"]

    assert (
        await async_store.mark_cancelled(
            job_id=record.job_id,
            worker_id="worker-b",
            reason="owner cancel",
            now=t0 + timedelta(seconds=4),
        )
        is True
    )
    cancelled = sync_store.get_job_by_execution_id("exec-fence-1")
    assert cancelled is not None
    assert cancelled.status is JobState.CANCELLED
    assert "SH.FENCED" not in state["unique_keys"]
