# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Schema-qualified Oracle durable job queue stores and Vertebra QueueBackend for GOE."""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final, Protocol, cast, overload, runtime_checkable
from uuid import uuid4

import msgspec
from vertebra.db.driver.capabilities import (
    AsyncQueueStore,
    QueueEntry,
    QueueReservation,
    SyncQueueStore,
)
from vertebra.framework.queues.base import (
    CronLease,
    DeadLetterEntry,
    QueueBackend,
    QueueBackendSettings,
    QueueConfig,
    TaskEnvelope,
    TaskLane,
)

from goe.config.orchestration_config import OrchestrationConfig
from goe.exceptions import GOEError
from goe.listener.jobs.models import (
    JobRecord,
    JobState,
    NodeHeartbeat,
    normalize_table_key,
)
from goe.persistence.registry import OracleConnectionSettings, OracleDatabaseRegistry
from goe.persistence.statements import NamedStatements, validate_oracle_identifier
from goe.serializers import decode_json, encode_json, encode_json_bytes
from goe.typing import FrozenBaseStruct

__all__ = (
    "DEFAULT_QUEUE_NAME",
    "DEFAULT_TASK_NAME",
    "DuplicateActiveTableJobError",
    "GOEAsyncOracleQueueStore",
    "GOEOracleQueueStore",
    "GOEQueueBackend",
    "JobStoreProtocol",
    "LeaseRenewalResult",
    "create_async_job_store",
    "create_job_store",
)

logger = logging.getLogger(__name__)

SQL_DIR: Final[Path] = Path(__file__).resolve().parent / "sql"
JOB_QUEUE_SQL_PATH: Final[Path] = SQL_DIR / "job_queue.sql"
DEFAULT_QUEUE_NAME: Final[str] = "default"
DEFAULT_TASK_NAME: Final[str] = "goe.execute_command"
_DEFAULT_REPO_USER: Final[str] = "GOE_REPO"
_IGNORED_DDL_CODES: Final[tuple[str, ...]] = (
    "ORA-00955",
    "00955",
    "ORA-01408",
    "01408",
    "ORA-01430",
    "01430",
    "ORA-01442",
    "01442",
    "ORA-01451",
    "01451",
)
_DDL_STATEMENT_NAMES: Final[tuple[str, ...]] = (
    "oracle_ddl_jobs_table",
    "oracle_ddl_jobs_claim_ix",
    "oracle_ddl_jobs_stale_ix",
    "oracle_ddl_jobs_terminal_ix",
    "oracle_ddl_jobs_created_ix",
    "oracle_ddl_leases_table",
    "oracle_ddl_unique_keys_table",
    "oracle_ddl_endpoints_table",
)
_JOB_SELECT_COLUMNS: Final[str] = (
    "JOB_ID, EXECUTION_ID, QUEUE, TASK_NAME, TABLE_KEY, PAYLOAD, ATTEMPT, MAX_ATTEMPTS, "
    "STATUS, SCHEDULED_AT_MS, LEASE_UNTIL_MS, WORKER_ID, HEADERS, LAST_ERROR, PRIORITY, "
    "EXPIRES_AT_MS, COMPLETED_AT_MS, HEARTBEAT_AT_MS, RESULT, ERROR, CANCEL_REQUESTED, "
    "CREATED_AT_MS, UPDATED_AT_MS"
)


class DuplicateActiveTableJobError(GOEError):
    """Raised when an active job already exists for the target frontend table."""

    def __init__(self, table_key: str, existing_execution_id: str | None = None) -> None:
        self.table_key = table_key
        self.existing_execution_id = existing_execution_id
        detail = f"Active offload job already exists for table {table_key}"
        if existing_execution_id:
            detail = f"{detail} (execution_id={existing_execution_id})"
        super().__init__(detail)


class LeaseRenewalResult(FrozenBaseStruct, frozen=True):
    """Outcome of a single-round-trip lease renewal and cooperative cancellation check."""

    renewed: bool
    cancel_requested: bool = False

    def __bool__(self) -> bool:
        """Return True when the active job lease was extended."""
        return self.renewed


@runtime_checkable
class JobStoreProtocol(Protocol):
    """Protocol implemented by GOE Oracle durable job stores."""

    backend_name: str

    def enqueue(
        self,
        *,
        execution_id: str,
        owner_table: str,
        payload: dict[str, Any],
        max_attempts: int = 3,
        now: datetime | None = None,
    ) -> JobRecord:
        """Reserve active table exclusivity and insert a ready job or raise DuplicateActiveTableJobError."""

    def claim_batch(
        self,
        *,
        worker_id: str,
        limit: int = 1,
        lease_seconds: int = 120,
        now: datetime | None = None,
    ) -> list[JobRecord]:
        """Atomically claim up to limit ready jobs directly into claimed status."""

    def mark_running(
        self,
        *,
        job_id: str,
        worker_id: str,
        lease_seconds: int = 120,
        now: datetime | None = None,
    ) -> bool:
        """Confirm an active claimed job is running and extend its visibility lease."""

    def renew_lease(
        self,
        *,
        job_id: str,
        worker_id: str,
        lease_seconds: int = 120,
        now: datetime | None = None,
    ) -> LeaseRenewalResult:
        """Extend LEASE_UNTIL_MS and return CANCEL_REQUESTED in one round trip."""

    def release_job(
        self,
        *,
        job_id: str,
        worker_id: str | None = None,
        now: datetime | None = None,
    ) -> bool:
        """Return an active claimed job to ready during graceful drain without incrementing ATTEMPT."""

    def mark_succeeded(
        self,
        *,
        job_id: str,
        worker_id: str,
        now: datetime | None = None,
    ) -> bool:
        """Transition a claimed job to completed and release its table reservation."""

    def mark_failed(
        self,
        *,
        job_id: str,
        worker_id: str,
        error_message: str,
        dead_letter: bool = False,
        now: datetime | None = None,
    ) -> bool:
        """Transition a claimed job to failed or dead_letter and release its table reservation."""

    def cancel_job(
        self,
        *,
        execution_id: str,
        reason: str | None = None,
        now: datetime | None = None,
    ) -> JobRecord | None:
        """Cancel a ready job immediately or flag a claimed job for cooperative cancellation."""

    def mark_cancelled(
        self,
        *,
        job_id: str,
        worker_id: str,
        reason: str | None = None,
        now: datetime | None = None,
    ) -> bool:
        """Transition a claimed job to cancelled after cooperative unwind and release its table reservation."""

    def reap_expired_leases(self, *, now: datetime | None = None) -> int:
        """Requeue expired leases with remaining attempts, cancel flagged ones, and dead-letter exhausted ones."""

    def purge_terminal_jobs(
        self,
        *,
        before: datetime | None = None,
        older_than_seconds: float | None = None,
        limit: int | None = None,
        now: datetime | None = None,
    ) -> int:
        """Remove expired terminal rows and expired unique key reservations."""

    def get_job_by_execution_id(self, execution_id: str) -> JobRecord | None:
        """Return the JobRecord for execution_id, or None when absent."""

    def get_active_job_for_table(self, owner_table: str) -> JobRecord | None:
        """Return the active JobRecord for owner_table, or None when unlocked."""

    def list_jobs(self, *, limit: int = 100, status: JobState | None = None) -> list[JobRecord]:
        """List recent jobs ordered by CREATED_AT_MS descending using SQL FETCH FIRST."""

    def upsert_heartbeat(self, heartbeat: NodeHeartbeat) -> None:
        """Insert or update a Listener/worker node heartbeat row."""

    def list_active_heartbeats(self, *, now: datetime | None = None) -> list[NodeHeartbeat]:
        """Return non-expired node heartbeat rows."""


class GOEOracleQueueStore:
    """Schema-qualified synchronous Oracle queue store implementing SyncQueueStore and JobStoreProtocol."""

    backend_name = "oracle"

    def __init__(
        self,
        *,
        connection_factory: Callable[[], Any] | None = None,
        registry: Any | None = None,
        repo_user: str | None = None,
    ) -> None:
        if connection_factory is None and registry is None:
            raise ValueError("GOEOracleQueueStore requires either connection_factory or registry")
        self._connection_factory = connection_factory
        self._registry = registry
        self._repo_user = _resolve_repo_user(repo_user)
        self._statements = NamedStatements(JOB_QUEUE_SQL_PATH, slots={"repo_user": self._repo_user})

    @property
    def repo_user(self) -> str:
        """Return the validated Oracle repository schema name."""
        return self._repo_user

    def probe_tables(self) -> bool:
        """Return True when GOE_QUEUE_JOBS, GOE_QUEUE_LEASES, and GOE_QUEUE_UNIQUE_KEYS exist."""
        sql = self._sql("oracle_probe_tables")
        try:
            with self._connection() as conn:
                cursor = conn.cursor()
                try:
                    cursor.execute(sql, {"repo_user": self._repo_user})
                    row = cursor.fetchone()
                    return bool(row and int(row[0]) >= 3)
                finally:
                    cursor.close()
        except Exception:
            logger.debug("Oracle GOE_QUEUE_* probe failed", exc_info=True)
            return False

    def ensure_schema(self) -> None:
        """Idempotently create GOE_QUEUE_* and GOE_LISTENER_ENDPOINTS tables and indexes."""
        with self._connection() as conn:
            cursor = conn.cursor()
            try:
                for stmt_name in _DDL_STATEMENT_NAMES:
                    try:
                        cursor.execute(self._sql(stmt_name))
                    except Exception as exc:
                        if _is_ignored_ddl_error(exc):
                            continue
                        raise
                conn.commit()
            finally:
                cursor.close()

    @overload
    def enqueue(self, entry: QueueEntry) -> str: ...

    @overload
    def enqueue(
        self,
        *,
        execution_id: str,
        owner_table: str,
        payload: dict[str, Any],
        max_attempts: int = 3,
        now: datetime | None = None,
        queue: str = DEFAULT_QUEUE_NAME,
        task_name: str = DEFAULT_TASK_NAME,
    ) -> JobRecord: ...

    def enqueue(
        self,
        entry: QueueEntry | None = None,
        *,
        execution_id: str | None = None,
        owner_table: str | None = None,
        payload: dict[str, Any] | None = None,
        max_attempts: int = 3,
        now: datetime | None = None,
        queue: str = DEFAULT_QUEUE_NAME,
        task_name: str = DEFAULT_TASK_NAME,
    ) -> str | JobRecord:
        """Enqueue a QueueEntry (SyncQueueStore) or a GOE JobRecord (JobStoreProtocol)."""
        if entry is not None:
            return self._enqueue_entry(entry, now=now)
        if execution_id is None or owner_table is None or payload is None:
            raise ValueError("enqueue requires either a QueueEntry or execution_id, owner_table, and payload")
        return self._enqueue_job(
            execution_id=execution_id,
            owner_table=owner_table,
            payload=payload,
            max_attempts=max_attempts,
            now=now,
            queue=queue,
            task_name=task_name,
        )

    def enqueue_many(self, entries: Sequence[QueueEntry]) -> list[str]:
        """Bulk-enqueue QueueEntry instances and return assigned job IDs."""
        return [self._enqueue_entry(item) for item in entries]

    def reserve_identity(
        self,
        key: str,
        *,
        job_id: str,
        task_name: str = DEFAULT_TASK_NAME,
        ttl_seconds: float | None = None,
        now: datetime | None = None,
    ) -> QueueReservation | None:
        """Atomically MERGE into GOE_QUEUE_UNIQUE_KEYS or raise DuplicateActiveTableJobError on conflict."""
        normalized_key = _normalize_unique_key(key)
        now_ms = _dt_to_ms(now)
        expires_at_ms = now_ms + int(ttl_seconds * 1000) if ttl_seconds is not None else None
        with self._connection() as conn:
            cursor = conn.cursor()
            try:
                acquired = self._execute_reserve_identity(
                    cursor,
                    unique_key=normalized_key,
                    job_id=job_id,
                    task_name=task_name,
                    expires_at_ms=expires_at_ms,
                    now_ms=now_ms,
                )
                if not acquired:
                    existing_exec_id = self._lookup_active_execution_id(cursor, normalized_key, now_ms)
                    conn.rollback()
                    raise DuplicateActiveTableJobError(normalized_key, existing_exec_id)
                conn.commit()
                return None
            except DuplicateActiveTableJobError:
                raise
            except Exception as exc:
                conn.rollback()
                if _is_oracle_unique_violation(exc):
                    existing = self.get_active_job_for_table(normalized_key) if "." in normalized_key else None
                    existing_exec_id = existing.execution_id if existing is not None else None
                    raise DuplicateActiveTableJobError(normalized_key, existing_exec_id) from exc
                raise
            finally:
                cursor.close()

    def get_reservation(self, key: str) -> QueueReservation | None:
        """Retrieve an active identity reservation for key, or None."""
        normalized_key = _normalize_unique_key(key)
        now_ms = _dt_to_ms(None)
        sql = self._sql("oracle_get_reservation")
        with self._connection() as conn:
            cursor = conn.cursor()
            try:
                cursor.execute(sql, {"unique_key": normalized_key, "now_ms": now_ms})
                row = cursor.fetchone()
                return _row_to_reservation(row) if row is not None else None
            finally:
                cursor.close()

    def reset_identity(self, key: str, *, expected_job_id: str | None = None) -> bool:
        """Release an identity reservation, optionally fenced by expected_job_id."""
        normalized_key = _normalize_unique_key(key)
        if expected_job_id is not None:
            sql = self._sql("oracle_reset_identity_fenced")
            params: dict[str, Any] = {"unique_key": normalized_key, "expected_job_id": expected_job_id}
        else:
            sql = self._sql("oracle_reset_identity")
            params = {"unique_key": normalized_key}
        with self._connection() as conn:
            cursor = conn.cursor()
            try:
                cursor.execute(sql, params)
                conn.commit()
                return bool(cursor.rowcount > 0)
            finally:
                cursor.close()

    def claim(
        self,
        queues: Sequence[str],
        *,
        limit: int = 1,
        worker_id: str,
        lease_seconds: float = 30.0,
        now: datetime | None = None,
    ) -> list[QueueEntry]:
        """Atomically claim up to limit ready jobs across queues via FOR UPDATE SKIP LOCKED."""
        if not queues or limit <= 0:
            return []
        ts = _ensure_utc(now)
        now_ms = _dt_to_ms(ts)
        lease_until_ms = now_ms + int(lease_seconds * 1000)
        select_sql, select_params = _build_claim_queues_sql(self._repo_user, queues, now_ms=now_ms)
        update_sql = self._sql("oracle_mark_claimed")
        entries: list[QueueEntry] = []
        with self._connection() as conn:
            cursor = conn.cursor()
            try:
                _configure_claim_cursor(cursor, limit)
                cursor.execute(select_sql, select_params)
                rows = cursor.fetchmany(limit)
                for row in rows:
                    next_attempt = _next_claim_attempt(str(row[8]), int(row[6]))
                    cursor.execute(
                        update_sql,
                        {
                            "job_id": str(row[0]),
                            "next_attempt": next_attempt,
                            "worker_id": worker_id,
                            "lease_until_ms": lease_until_ms,
                            "now_ms": now_ms,
                        },
                    )
                    if cursor.rowcount == 1:
                        entries.append(
                            _row_to_queue_entry(
                                row,
                                attempt_override=next_attempt,
                                lease_until_ms_override=lease_until_ms,
                                worker_id_override=worker_id,
                                heartbeat_at_ms_override=now_ms,
                            )
                        )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                cursor.close()
        return entries

    def claim_batch(
        self,
        *,
        worker_id: str,
        limit: int = 1,
        lease_seconds: int = 120,
        now: datetime | None = None,
        queues: Sequence[str] | None = None,
    ) -> list[JobRecord]:
        """Atomically claim up to limit ready jobs directly into claimed status (projected as RUNNING)."""
        if limit <= 0:
            return []
        ts = _ensure_utc(now)
        now_ms = _dt_to_ms(ts)
        lease_until_ms = now_ms + int(lease_seconds * 1000)
        if queues:
            select_sql, select_params = _build_claim_queues_sql(self._repo_user, queues, now_ms=now_ms)
        else:
            select_sql = self._sql("oracle_claim_ready_jobs")
            select_params = {"now_ms": now_ms}
        update_sql = self._sql("oracle_mark_claimed")
        claimed: list[JobRecord] = []
        with self._connection() as conn:
            cursor = conn.cursor()
            try:
                _configure_claim_cursor(cursor, limit)
                cursor.execute(select_sql, select_params)
                rows = cursor.fetchmany(limit)
                for row in rows:
                    next_attempt = _next_claim_attempt(str(row[8]), int(row[6]))
                    cursor.execute(
                        update_sql,
                        {
                            "job_id": str(row[0]),
                            "next_attempt": next_attempt,
                            "worker_id": worker_id,
                            "lease_until_ms": lease_until_ms,
                            "now_ms": now_ms,
                        },
                    )
                    if cursor.rowcount == 1:
                        claimed.append(
                            _row_to_job_record(
                                row,
                                status_override="claimed",
                                attempt_override=next_attempt,
                                worker_id_override=worker_id,
                                lease_until_ms_override=lease_until_ms,
                                heartbeat_at_ms_override=now_ms,
                                updated_at_ms_override=now_ms,
                            )
                        )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                cursor.close()
        return claimed

    def mark_running(
        self,
        *,
        job_id: str,
        worker_id: str,
        lease_seconds: int = 120,
        now: datetime | None = None,
    ) -> bool:
        """Extend the lease of an active claimed job owned by worker_id."""
        now_ms = _dt_to_ms(now)
        lease_until_ms = now_ms + int(lease_seconds * 1000)
        sql = self._sql("oracle_mark_running")
        with self._connection() as conn:
            cursor = conn.cursor()
            try:
                cursor.execute(
                    sql,
                    {
                        "job_id": job_id,
                        "worker_id": worker_id,
                        "lease_until_ms": lease_until_ms,
                        "now_ms": now_ms,
                    },
                )
                conn.commit()
                return bool(cursor.rowcount == 1)
            finally:
                cursor.close()

    def renew_lease(
        self,
        *,
        job_id: str,
        worker_id: str,
        lease_seconds: int = 120,
        now: datetime | None = None,
    ) -> LeaseRenewalResult:
        """Update LEASE_UNTIL_MS and return CANCEL_REQUESTED in one database round trip."""
        now_ms = _dt_to_ms(now)
        lease_until_ms = now_ms + int(lease_seconds * 1000)
        sql = self._sql("oracle_renew_lease")
        binds: dict[str, Any] = {
            "job_id": job_id,
            "worker_id": worker_id,
            "lease_until_ms": lease_until_ms,
            "now_ms": now_ms,
        }
        with self._connection() as conn:
            cursor = conn.cursor()
            try:
                renewed, cancel_flag = _execute_returning_cancel_flag(cursor, sql, binds)
                conn.commit()
                return LeaseRenewalResult(renewed=renewed, cancel_requested=cancel_flag)
            finally:
                cursor.close()

    def release_job(
        self,
        *,
        job_id: str,
        worker_id: str | None = None,
        now: datetime | None = None,
    ) -> bool:
        """Return an active claimed job to ready during SIGTERM drain without incrementing ATTEMPT."""
        now_ms = _dt_to_ms(now)
        sql = self._sql("oracle_release_job")
        with self._connection() as conn:
            cursor = conn.cursor()
            try:
                cursor.execute(
                    sql,
                    {
                        "job_id": job_id,
                        "worker_id": worker_id,
                        "now_ms": now_ms,
                    },
                )
                conn.commit()
                return bool(cursor.rowcount == 1)
            finally:
                cursor.close()

    def ack(self, job_id: str, *, attempt: int, worker_id: str | None = None) -> bool:
        """Mark a fenced (job_id, attempt, worker_id) claim as completed and release its table reservation."""
        now_ms = _dt_to_ms(None)
        ack_sql = self._sql("oracle_ack_job")
        del_key_sql = self._sql("oracle_delete_unique_keys_for_job")
        with self._connection() as conn:
            cursor = conn.cursor()
            try:
                cursor.execute(
                    ack_sql,
                    {"job_id": job_id, "attempt": attempt, "worker_id": worker_id, "now_ms": now_ms},
                )
                updated = bool(cursor.rowcount > 0)
                if updated:
                    cursor.execute(del_key_sql, {"job_id": job_id})
                conn.commit()
                return updated
            finally:
                cursor.close()

    def nack(
        self,
        job_id: str,
        *,
        attempt: int,
        error: str,
        retry_delay_s: float | None = None,
        worker_id: str | None = None,
    ) -> bool:
        """Record a failed (job_id, attempt, worker_id) execution and schedule retry or dead-letter transition."""
        now_ms = _dt_to_ms(None)
        get_sql = self._sql("oracle_get_job_by_id")
        retry_sql = self._sql("oracle_nack_retry_job")
        dlq_sql = self._sql("oracle_nack_dead_letter_job")
        del_key_sql = self._sql("oracle_delete_unique_keys_for_job")
        with self._connection() as conn:
            cursor = conn.cursor()
            try:
                cursor.execute(get_sql, {"job_id": job_id})
                row = cursor.fetchone()
                if row is None or int(row[6]) != attempt or (worker_id is not None and row[11] != worker_id):
                    return False
                max_attempts = int(row[7])
                if attempt >= max_attempts or retry_delay_s is None:
                    cursor.execute(
                        dlq_sql,
                        {
                            "job_id": job_id,
                            "attempt": attempt,
                            "worker_id": worker_id,
                            "error": error,
                            "now_ms": now_ms,
                        },
                    )
                    updated = bool(cursor.rowcount > 0)
                    if updated:
                        cursor.execute(del_key_sql, {"job_id": job_id})
                else:
                    cursor.execute(
                        retry_sql,
                        {
                            "job_id": job_id,
                            "attempt": attempt,
                            "worker_id": worker_id,
                            "retry_sched_ms": now_ms + int(retry_delay_s * 1000),
                            "error": error,
                            "now_ms": now_ms,
                        },
                    )
                    updated = bool(cursor.rowcount > 0)
                conn.commit()
                return updated
            finally:
                cursor.close()

    def heartbeat(self, job_ids: Sequence[str], *, worker_id: str, lease_seconds: float) -> int:
        """Extend the visibility lease for active (job_ids, worker_id) claims."""
        if not job_ids:
            return 0
        now_ms = _dt_to_ms(None)
        sql, params = _build_heartbeat_sql(
            self._repo_user,
            job_ids,
            worker_id=worker_id,
            lease_until_ms=now_ms + int(lease_seconds * 1000),
            now_ms=now_ms,
        )
        with self._connection() as conn:
            cursor = conn.cursor()
            try:
                cursor.execute(sql, params)
                conn.commit()
                return int(max(0, cursor.rowcount))
            finally:
                cursor.close()

    def mark_succeeded(
        self,
        *,
        job_id: str,
        worker_id: str,
        now: datetime | None = None,
    ) -> bool:
        """Transition a claimed job to completed and clear its unique table reservation."""
        now_ms = _dt_to_ms(now)
        sql = self._sql("oracle_mark_terminal")
        del_key_sql = self._sql("oracle_delete_unique_keys_for_job")
        with self._connection() as conn:
            cursor = conn.cursor()
            try:
                cursor.execute(
                    sql,
                    {
                        "job_id": job_id,
                        "worker_id": worker_id,
                        "status": "completed",
                        "completed_at_ms": now_ms,
                        "error_message": None,
                        "updated_at_ms": now_ms,
                    },
                )
                updated = bool(cursor.rowcount == 1)
                if updated:
                    cursor.execute(del_key_sql, {"job_id": job_id})
                conn.commit()
                return updated
            finally:
                cursor.close()

    def mark_failed(
        self,
        *,
        job_id: str,
        worker_id: str,
        error_message: str,
        dead_letter: bool = False,
        now: datetime | None = None,
    ) -> bool:
        """Transition a claimed job to failed or dead_letter and clear its unique table reservation."""
        now_ms = _dt_to_ms(now)
        target_status = "dead_letter" if dead_letter else "failed"
        sql = self._sql("oracle_mark_terminal")
        del_key_sql = self._sql("oracle_delete_unique_keys_for_job")
        with self._connection() as conn:
            cursor = conn.cursor()
            try:
                cursor.execute(
                    sql,
                    {
                        "job_id": job_id,
                        "worker_id": worker_id,
                        "status": target_status,
                        "completed_at_ms": now_ms,
                        "error_message": error_message,
                        "updated_at_ms": now_ms,
                    },
                )
                updated = bool(cursor.rowcount == 1)
                if updated:
                    cursor.execute(del_key_sql, {"job_id": job_id})
                conn.commit()
                return updated
            finally:
                cursor.close()

    def cancel_job(
        self,
        *,
        execution_id: str,
        reason: str | None = None,
        now: datetime | None = None,
    ) -> JobRecord | None:
        """Cancel a ready job immediately or flag a claimed job for cooperative cancellation on one connection."""
        now_ms = _dt_to_ms(now)
        get_sql = self._sql("oracle_get_job_by_execution_id")
        cancel_ready_sql = self._sql("oracle_cancel_ready_job")
        request_cancel_sql = self._sql("oracle_request_cancel_claimed_job")
        del_key_sql = self._sql("oracle_delete_unique_keys_for_job")
        with self._connection() as conn:
            cursor = conn.cursor()
            try:
                cursor.execute(get_sql, {"execution_id": execution_id})
                row = cursor.fetchone()
                if row is None:
                    return None
                existing = _row_to_job_record(row)
                if existing.status.is_terminal():
                    return existing
                db_status = str(row[8]).lower()
                if db_status == "ready":
                    cursor.execute(
                        cancel_ready_sql,
                        {"execution_id": execution_id, "now_ms": now_ms, "error_message": reason},
                    )
                    if cursor.rowcount > 0:
                        cursor.execute(del_key_sql, {"job_id": existing.job_id})
                elif db_status == "claimed":
                    cursor.execute(
                        request_cancel_sql,
                        {"execution_id": execution_id, "now_ms": now_ms, "error_message": reason},
                    )
                conn.commit()
                cursor.execute(get_sql, {"execution_id": execution_id})
                updated_row = cursor.fetchone()
                return _row_to_job_record(updated_row) if updated_row is not None else None
            finally:
                cursor.close()

    def mark_cancelled(
        self,
        *,
        job_id: str,
        worker_id: str,
        reason: str | None = None,
        now: datetime | None = None,
    ) -> bool:
        """Transition a claimed job to cancelled after cooperative worker unwind and release its unique key."""
        now_ms = _dt_to_ms(now)
        sql = self._sql("oracle_mark_cancelled")
        del_key_sql = self._sql("oracle_delete_unique_keys_for_job")
        with self._connection() as conn:
            cursor = conn.cursor()
            try:
                cursor.execute(
                    sql,
                    {
                        "job_id": job_id,
                        "worker_id": worker_id,
                        "completed_at_ms": now_ms,
                        "error_message": reason,
                        "updated_at_ms": now_ms,
                    },
                )
                updated = bool(cursor.rowcount == 1)
                if updated:
                    cursor.execute(del_key_sql, {"job_id": job_id})
                conn.commit()
                return updated
            finally:
                cursor.close()

    def cancel(self, job_id: str) -> bool:
        """Cancel a ready or claimed job by job_id and release its unique key."""
        now_ms = _dt_to_ms(None)
        sql = self._sql("oracle_cancel_by_job_id")
        del_key_sql = self._sql("oracle_delete_unique_keys_for_job")
        with self._connection() as conn:
            cursor = conn.cursor()
            try:
                cursor.execute(sql, {"job_id": job_id, "now_ms": now_ms})
                updated = bool(cursor.rowcount > 0)
                if updated:
                    cursor.execute(del_key_sql, {"job_id": job_id})
                conn.commit()
                return updated
            finally:
                cursor.close()

    def reap_stale(self, *, lease_seconds: float = 300.0) -> int:
        """Reap expired claimed leases back to ready, cancelled, or dead_letter."""
        del lease_seconds
        return self.reap_expired_leases()

    def reap_expired_leases(self, *, now: datetime | None = None) -> int:
        """Requeue expired leases with remaining attempts, cancel flagged ones, and dead-letter exhausted ones."""
        now_ms = _dt_to_ms(now)
        to_cancelled_sql = self._sql("oracle_reap_expired_to_cancelled")
        to_ready_sql = self._sql("oracle_reap_expired_to_ready")
        to_dead_sql = self._sql("oracle_reap_expired_to_dead_letter")
        cleanup_keys_sql = self._sql("oracle_cleanup_terminal_unique_keys")
        with self._connection() as conn:
            cursor = conn.cursor()
            try:
                cursor.execute(to_cancelled_sql, {"now_ms": now_ms})
                cancelled = int(max(0, cursor.rowcount))
                cursor.execute(to_ready_sql, {"now_ms": now_ms})
                requeued = int(max(0, cursor.rowcount))
                cursor.execute(to_dead_sql, {"now_ms": now_ms})
                dead = int(max(0, cursor.rowcount))
                if cancelled + dead > 0:
                    cursor.execute(cleanup_keys_sql)
                conn.commit()
                return cancelled + requeued + dead
            finally:
                cursor.close()

    def promote_scheduled(self, *, limit: int = 100) -> int:
        """Promote due scheduled jobs into immediate ready status."""
        now_ms = _dt_to_ms(None)
        sql = self._sql("oracle_promote_scheduled")
        with self._connection() as conn:
            cursor = conn.cursor()
            try:
                cursor.execute(sql, {"now_ms": now_ms, "limit": max(1, int(limit))})
                conn.commit()
                return int(max(0, cursor.rowcount))
            finally:
                cursor.close()

    def purge_terminal_jobs(
        self,
        *,
        before: datetime | None = None,
        older_than_seconds: float | None = None,
        limit: int | None = None,
        now: datetime | None = None,
    ) -> int:
        """Remove expired terminal rows from GOE_QUEUE_JOBS and expired reservations from GOE_QUEUE_UNIQUE_KEYS."""
        cutoff_ms = _resolve_purge_cutoff_ms(before=before, older_than_seconds=older_than_seconds, now=now)
        return self.cleanup_terminal(before_ms=cutoff_ms, limit=limit)

    def cleanup_terminal(self, *, before_ms: int, limit: int | None = None) -> int:
        """Delete terminal queue records completed or expired by before_ms while preserving active reservations."""
        if limit is not None:
            sql = self._sql("oracle_purge_terminal_jobs_limited")
            params: dict[str, Any] = {"before_ms": before_ms, "limit": max(1, int(limit))}
        else:
            sql = self._sql("oracle_purge_terminal_jobs")
            params = {"before_ms": before_ms}
        purge_keys_sql = self._sql("oracle_purge_expired_unique_keys")
        with self._connection() as conn:
            cursor = conn.cursor()
            try:
                cursor.execute(sql, params)
                deleted = int(max(0, cursor.rowcount))
                cursor.execute(purge_keys_sql, {"before_ms": before_ms})
                conn.commit()
                return deleted
            finally:
                cursor.close()

    def get_job_by_execution_id(self, execution_id: str) -> JobRecord | None:
        """Return the JobRecord for execution_id, or None when absent."""
        sql = self._sql("oracle_get_job_by_execution_id")
        with self._connection() as conn:
            cursor = conn.cursor()
            try:
                cursor.execute(sql, {"execution_id": execution_id})
                row = cursor.fetchone()
                return _row_to_job_record(row) if row is not None else None
            finally:
                cursor.close()

    def get_active_job_for_table(self, owner_table: str) -> JobRecord | None:
        """Return the active JobRecord for owner_table, or None when unlocked."""
        table_key = normalize_table_key(owner_table)
        sql = self._sql("oracle_get_active_job_for_table")
        with self._connection() as conn:
            cursor = conn.cursor()
            try:
                cursor.execute(sql, {"table_key": table_key})
                row = cursor.fetchone()
                return _row_to_job_record(row) if row is not None else None
            finally:
                cursor.close()

    def get_entry(self, job_id: str) -> QueueEntry | None:
        """Retrieve a QueueEntry by job_id, or None when absent."""
        sql = self._sql("oracle_get_job_by_id")
        with self._connection() as conn:
            cursor = conn.cursor()
            try:
                cursor.execute(sql, {"job_id": job_id})
                row = cursor.fetchone()
                return _row_to_queue_entry(row) if row is not None else None
            finally:
                cursor.close()

    def get_entry_by_key(self, key: str, *, queue: str | None = None) -> QueueEntry | None:
        """Retrieve a QueueEntry matching reservation key, table key, or idempotency header."""
        normalized_key = _normalize_unique_key(key)
        sql = self._sql("oracle_get_entry_by_key")
        with self._connection() as conn:
            cursor = conn.cursor()
            try:
                cursor.execute(sql, {"unique_key": normalized_key, "queue": queue})
                row = cursor.fetchone()
                return _row_to_queue_entry(row) if row is not None else None
            finally:
                cursor.close()

    def list_jobs(self, *, limit: int = 100, status: JobState | None = None) -> list[JobRecord]:
        """List recent jobs using SQL FETCH FIRST :limit ROWS ONLY and map claimed to JobState.RUNNING."""
        sql = self._sql("oracle_list_jobs")
        bounded_limit = max(1, int(limit))
        db_status = _job_state_to_db_status(status) if status is not None else None
        with self._connection() as conn:
            cursor = conn.cursor()
            try:
                cursor.execute(sql, {"status": db_status, "limit": bounded_limit})
                rows = cursor.fetchall()
                return [_row_to_job_record(row) for row in rows]
            finally:
                cursor.close()

    def list_entries(
        self,
        queue: str | None = None,
        *,
        status: str | None = None,
        limit: int = 100,
    ) -> list[QueueEntry]:
        """List QueueEntry records matching optional queue and status up to limit."""
        sql = self._sql("oracle_list_entries")
        bounded_limit = max(1, int(limit))
        with self._connection() as conn:
            cursor = conn.cursor()
            try:
                cursor.execute(sql, {"queue": queue, "status": status, "limit": bounded_limit})
                rows = cursor.fetchall()
                return [_row_to_queue_entry(row) for row in rows]
            finally:
                cursor.close()

    def pop_dead_letter(self, job_id: str) -> QueueEntry | None:
        """Atomically remove and return a dead-lettered QueueEntry by job_id."""
        select_sql = self._sql("oracle_pop_dead_letter_select")
        delete_sql = self._sql("oracle_delete_dead_letter")
        with self._connection() as conn:
            cursor = conn.cursor()
            try:
                cursor.execute(select_sql, {"job_id": job_id})
                row = cursor.fetchone()
                if row is None:
                    conn.commit()
                    return None
                cursor.execute(delete_sql, {"job_id": job_id})
                conn.commit()
                return _row_to_queue_entry(row)
            except Exception:
                conn.rollback()
                raise
            finally:
                cursor.close()

    def assign_worker(self, job_id: str, *, worker_id: str, attempt: int) -> bool:
        """Record worker_id assignment for an active fenced claim."""
        sql = self._sql("oracle_assign_worker")
        with self._connection() as conn:
            cursor = conn.cursor()
            try:
                cursor.execute(
                    sql,
                    {"job_id": job_id, "worker_id": worker_id, "attempt": attempt, "now_ms": _dt_to_ms(None)},
                )
                conn.commit()
                return bool(cursor.rowcount > 0)
            finally:
                cursor.close()

    def touch_heartbeats(self, job_ids: Sequence[str], *, heartbeat_at_ms: int) -> int:
        """Update HEARTBEAT_AT_MS for active claimed jobs and return updated count."""
        if not job_ids:
            return 0
        sql, params = _build_touch_heartbeats_sql(
            self._repo_user, job_ids, now_ms=_dt_to_ms(None), heartbeat_at_ms=heartbeat_at_ms
        )
        with self._connection() as conn:
            cursor = conn.cursor()
            try:
                cursor.execute(sql, params)
                conn.commit()
                return int(max(0, cursor.rowcount))
            finally:
                cursor.close()

    def null_heartbeats(self, job_ids: Sequence[str]) -> int:
        """Clear HEARTBEAT_AT_MS for the specified job IDs and return updated count."""
        if not job_ids:
            return 0
        sql, params = _build_touch_heartbeats_sql(
            self._repo_user, job_ids, now_ms=_dt_to_ms(None), heartbeat_at_ms=None
        )
        with self._connection() as conn:
            cursor = conn.cursor()
            try:
                cursor.execute(sql, params)
                conn.commit()
                return int(max(0, cursor.rowcount))
            finally:
                cursor.close()

    def interrupt_task(self, job_id: str, *, error: str | None = None) -> bool:
        """Interrupt a ready or claimed job with optional error detail and release its unique key."""
        now_ms = _dt_to_ms(None)
        sql = self._sql("oracle_interrupt_job")
        del_key_sql = self._sql("oracle_delete_unique_keys_for_job")
        with self._connection() as conn:
            cursor = conn.cursor()
            try:
                cursor.execute(sql, {"job_id": job_id, "error_message": error, "now_ms": now_ms})
                updated = bool(cursor.rowcount > 0)
                if updated:
                    cursor.execute(del_key_sql, {"job_id": job_id})
                conn.commit()
                return updated
            finally:
                cursor.close()

    def expire_overdue(self, *, now_ms: int, limit: int | None = None) -> int:
        """Mark overdue ready or claimed jobs as expired and release their unique keys."""
        if limit is not None:
            sql = self._sql("oracle_expire_overdue_limited")
            params: dict[str, Any] = {"now_ms": now_ms, "limit": max(1, int(limit))}
        else:
            sql = self._sql("oracle_expire_overdue")
            params = {"now_ms": now_ms}
        cleanup_keys_sql = self._sql("oracle_cleanup_terminal_unique_keys")
        with self._connection() as conn:
            cursor = conn.cursor()
            try:
                cursor.execute(sql, params)
                expired = int(max(0, cursor.rowcount))
                if expired > 0:
                    cursor.execute(cleanup_keys_sql)
                conn.commit()
                return expired
            finally:
                cursor.close()

    def next_due_delay(self, queues: Sequence[str]) -> float | None:
        """Return delay in seconds until the next scheduled job is due across queues, or None."""
        if not queues:
            return None
        now_ms = _dt_to_ms(None)
        sql, params = _build_next_due_sql(self._repo_user, queues, now_ms=now_ms)
        with self._connection() as conn:
            cursor = conn.cursor()
            try:
                cursor.execute(sql, params)
                row = cursor.fetchone()
                return _parse_next_due_row(row, now_ms)
            finally:
                cursor.close()

    def reserve_unique_key(self, key: str, *, ttl_seconds: float) -> bool:
        """Reserve an idempotency key in GOE_QUEUE_UNIQUE_KEYS for ttl_seconds."""
        normalized_key = _normalize_unique_key(key)
        now_ms = _dt_to_ms(None)
        sql = self._sql("oracle_reserve_unique_key")
        with self._connection() as conn:
            cursor = conn.cursor()
            try:
                cursor.execute(
                    sql,
                    {
                        "unique_key": normalized_key,
                        "expires_at_ms": now_ms + int(ttl_seconds * 1000),
                        "now_ms": now_ms,
                    },
                )
                conn.commit()
                return bool(cursor.rowcount > 0)
            finally:
                cursor.close()

    def release_unique_key(self, key: str) -> bool:
        """Release an idempotency key from GOE_QUEUE_UNIQUE_KEYS."""
        return self.reset_identity(key)

    def acquire_lease(self, lease_key: str, *, owner_id: str, ttl_seconds: float) -> bool:
        """Acquire or renew a distributed leader lease in GOE_QUEUE_LEASES."""
        now_ms = _dt_to_ms(None)
        sql = self._sql("oracle_acquire_lease")
        with self._connection() as conn:
            cursor = conn.cursor()
            try:
                cursor.execute(
                    sql,
                    {
                        "lease_key": lease_key,
                        "owner_id": owner_id,
                        "expires_at_ms": now_ms + int(ttl_seconds * 1000),
                        "now_ms": now_ms,
                    },
                )
                conn.commit()
                return bool(cursor.rowcount > 0)
            finally:
                cursor.close()

    def release_lease(self, lease_key: str, *, owner_id: str) -> bool:
        """Release a held distributed leader lease from GOE_QUEUE_LEASES."""
        sql = self._sql("oracle_release_lease")
        with self._connection() as conn:
            cursor = conn.cursor()
            try:
                cursor.execute(sql, {"lease_key": lease_key, "owner_id": owner_id})
                conn.commit()
                return bool(cursor.rowcount > 0)
            finally:
                cursor.close()

    def upsert_heartbeat(self, heartbeat: NodeHeartbeat) -> None:
        """Insert or update a Listener/worker node heartbeat row in GOE_LISTENER_ENDPOINTS."""
        sql = self._sql("oracle_upsert_heartbeat")
        with self._connection() as conn:
            cursor = conn.cursor()
            try:
                cursor.execute(
                    sql,
                    {
                        "endpoint_id": heartbeat.endpoint_id,
                        "listener_group_id": heartbeat.listener_group_id,
                        "host_url": heartbeat.host_url,
                        "worker_role": heartbeat.worker_role,
                        "version": heartbeat.version,
                        "updated_at": heartbeat.updated_at,
                        "expires_at": heartbeat.expires_at,
                    },
                )
                conn.commit()
            finally:
                cursor.close()

    def list_active_heartbeats(self, *, now: datetime | None = None) -> list[NodeHeartbeat]:
        """Return non-expired node heartbeat rows from GOE_LISTENER_ENDPOINTS."""
        ts = _ensure_utc(now)
        sql = self._sql("oracle_list_active_heartbeats")
        with self._connection() as conn:
            cursor = conn.cursor()
            try:
                cursor.execute(sql, {"now": ts})
                rows = cursor.fetchall()
                return [_row_to_heartbeat(row) for row in rows]
            finally:
                cursor.close()

    def close(self) -> None:
        """No-op close because connections are leased and returned per operation."""

    def _enqueue_job(
        self,
        *,
        execution_id: str,
        owner_table: str,
        payload: dict[str, Any],
        max_attempts: int = 3,
        now: datetime | None = None,
        queue: str = DEFAULT_QUEUE_NAME,
        task_name: str = DEFAULT_TASK_NAME,
    ) -> JobRecord:
        """Atomically reserve table_key in GOE_QUEUE_UNIQUE_KEYS and insert a ready job row."""
        ts = _ensure_utc(now)
        now_ms = _dt_to_ms(ts)
        record = JobRecord.create_pending(
            job_id=uuid4().hex,
            execution_id=execution_id,
            owner_table=owner_table,
            payload=payload,
            now=ts,
            max_attempts=max_attempts,
        )
        insert_sql = self._sql("oracle_insert_job")
        with self._connection() as conn:
            cursor = conn.cursor()
            try:
                acquired = self._execute_reserve_identity(
                    cursor,
                    unique_key=record.table_key,
                    job_id=record.job_id,
                    task_name=task_name,
                    expires_at_ms=None,
                    now_ms=now_ms,
                )
                if not acquired:
                    existing_exec_id = self._lookup_active_execution_id(cursor, record.table_key, now_ms)
                    conn.rollback()
                    raise DuplicateActiveTableJobError(record.table_key, existing_exec_id)
                cursor.execute(
                    insert_sql,
                    {
                        "job_id": record.job_id,
                        "execution_id": record.execution_id,
                        "queue": queue,
                        "task_name": task_name,
                        "table_key": record.table_key,
                        "payload": record.payload_json.encode("utf-8"),
                        "attempt": record.attempt,
                        "max_attempts": record.max_attempts,
                        "status": "ready",
                        "scheduled_at_ms": None,
                        "lease_until_ms": 0,
                        "worker_id": None,
                        "headers": encode_json({"execution_id": record.execution_id, "table_key": record.table_key}),
                        "last_error": None,
                        "priority": 0,
                        "expires_at_ms": None,
                        "completed_at_ms": None,
                        "heartbeat_at_ms": None,
                        "result": None,
                        "error": None,
                        "cancel_requested": 0,
                        "created_at_ms": now_ms,
                        "updated_at_ms": now_ms,
                    },
                )
                conn.commit()
            except DuplicateActiveTableJobError:
                raise
            except Exception as exc:
                conn.rollback()
                if _is_oracle_unique_violation(exc):
                    existing = self.get_active_job_for_table(record.table_key)
                    existing_exec_id = existing.execution_id if existing is not None else None
                    raise DuplicateActiveTableJobError(record.table_key, existing_exec_id) from exc
                raise
            finally:
                cursor.close()
        return record

    def _enqueue_entry(self, entry: QueueEntry, *, now: datetime | None = None) -> str:
        """Insert a Vertebra QueueEntry into GOE_QUEUE_JOBS, reserving table_key when present."""
        now_ms = _dt_to_ms(now)
        job_id = entry.job_id or uuid4().hex
        execution_id = entry.headers.get("execution_id") or job_id
        raw_table_key = entry.headers.get("table_key")
        table_key = normalize_table_key(raw_table_key) if raw_table_key else None
        insert_sql = self._sql("oracle_insert_job")
        with self._connection() as conn:
            cursor = conn.cursor()
            try:
                if table_key is not None:
                    acquired = self._execute_reserve_identity(
                        cursor,
                        unique_key=table_key,
                        job_id=job_id,
                        task_name=entry.task_name,
                        expires_at_ms=None,
                        now_ms=now_ms,
                    )
                    if not acquired:
                        existing_exec_id = self._lookup_active_execution_id(cursor, table_key, now_ms)
                        conn.rollback()
                        raise DuplicateActiveTableJobError(table_key, existing_exec_id)
                cursor.execute(
                    insert_sql,
                    {
                        "job_id": job_id,
                        "execution_id": execution_id,
                        "queue": entry.queue,
                        "task_name": entry.task_name,
                        "table_key": table_key,
                        "payload": bytes(entry.payload),
                        "attempt": entry.attempt,
                        "max_attempts": entry.max_attempts,
                        "status": "ready",
                        "scheduled_at_ms": entry.scheduled_at_ms,
                        "lease_until_ms": entry.lease_until_ms,
                        "worker_id": entry.worker_id,
                        "headers": encode_json(entry.headers) if entry.headers else None,
                        "last_error": entry.error,
                        "priority": entry.priority,
                        "expires_at_ms": entry.expires_at_ms,
                        "completed_at_ms": entry.completed_at_ms,
                        "heartbeat_at_ms": entry.heartbeat_at_ms,
                        "result": entry.result,
                        "error": entry.error,
                        "cancel_requested": 0,
                        "created_at_ms": now_ms,
                        "updated_at_ms": now_ms,
                    },
                )
                conn.commit()
            except DuplicateActiveTableJobError:
                raise
            except Exception as exc:
                conn.rollback()
                if table_key is not None and _is_oracle_unique_violation(exc):
                    existing = self.get_active_job_for_table(table_key)
                    existing_exec_id = existing.execution_id if existing is not None else None
                    raise DuplicateActiveTableJobError(table_key, existing_exec_id) from exc
                raise
            finally:
                cursor.close()
        return job_id

    def _execute_reserve_identity(
        self,
        cursor: Any,
        *,
        unique_key: str,
        job_id: str,
        task_name: str,
        expires_at_ms: int | None,
        now_ms: int,
    ) -> bool:
        """Run the atomic MERGE into GOE_QUEUE_UNIQUE_KEYS on an active cursor."""
        cursor.execute(
            self._sql("oracle_reserve_identity"),
            {
                "unique_key": unique_key,
                "job_id": job_id,
                "task_name": task_name,
                "expires_at_ms": expires_at_ms,
                "created_at_ms": now_ms,
                "now_ms": now_ms,
            },
        )
        return bool(cursor.rowcount > 0)

    def _lookup_active_execution_id(self, cursor: Any, unique_key: str, now_ms: int) -> str | None:
        """Resolve the active EXECUTION_ID holding unique_key on the same open cursor."""
        cursor.execute(
            self._sql("oracle_lookup_active_execution_for_unique_key"),
            {"unique_key": unique_key, "now_ms": now_ms},
        )
        row = cursor.fetchone()
        if row is not None and row[0] is not None:
            return str(row[0])
        if "." in unique_key:
            cursor.execute(self._sql("oracle_get_active_job_for_table"), {"table_key": unique_key})
            active_row = cursor.fetchone()
            if active_row is not None and active_row[1] is not None:
                return str(active_row[1])
        return None

    @contextmanager
    def _connection(self) -> Iterator[Any]:
        """Acquire and release a synchronous Oracle connection from connection_factory or registry."""
        if self._connection_factory is not None:
            conn = self._connection_factory()
            try:
                yield conn
            finally:
                if hasattr(conn, "close"):
                    conn.close()
            return

        assert self._registry is not None
        conn = self._registry.lease("adm", action="GOEOracleQueueStore")
        try:
            yield conn
        finally:
            self._registry.release("adm", conn)

    def _sql(self, query_name: str) -> str:
        """Return schema-qualified SQL text for query_name without trailing semicolon."""
        return self._statements.text(query_name)


class GOEAsyncOracleQueueStore:
    """Schema-qualified asynchronous Oracle queue store implementing AsyncQueueStore and GOE job operations."""

    backend_name = "oracle"

    def __init__(
        self,
        *,
        connection_factory: Callable[[], Awaitable[Any] | Any] | None = None,
        registry: Any | None = None,
        repo_user: str | None = None,
    ) -> None:
        if connection_factory is None and registry is None:
            raise ValueError("GOEAsyncOracleQueueStore requires either connection_factory or registry")
        self._connection_factory = connection_factory
        self._registry = registry
        self._repo_user = _resolve_repo_user(repo_user)
        self._statements = NamedStatements(JOB_QUEUE_SQL_PATH, slots={"repo_user": self._repo_user})

    @property
    def repo_user(self) -> str:
        """Return the validated Oracle repository schema name."""
        return self._repo_user

    async def probe_tables(self) -> bool:
        """Return True when GOE_QUEUE_JOBS, GOE_QUEUE_LEASES, and GOE_QUEUE_UNIQUE_KEYS exist."""
        sql = self._sql("oracle_probe_tables")
        try:
            async with self._connection() as conn:
                cursor = conn.cursor()
                try:
                    await _maybe_await(cursor.execute(sql, {"repo_user": self._repo_user}))
                    row = await _maybe_await(cursor.fetchone())
                    return bool(row and int(row[0]) >= 3)
                finally:
                    await _maybe_await(cursor.close())
        except Exception:
            logger.debug("Async Oracle GOE_QUEUE_* probe failed", exc_info=True)
            return False

    async def ensure_schema(self) -> None:
        """Idempotently create GOE_QUEUE_* and GOE_LISTENER_ENDPOINTS tables and indexes."""
        async with self._connection() as conn:
            cursor = conn.cursor()
            try:
                for stmt_name in _DDL_STATEMENT_NAMES:
                    try:
                        await _maybe_await(cursor.execute(self._sql(stmt_name)))
                    except Exception as exc:
                        if _is_ignored_ddl_error(exc):
                            continue
                        raise
                await _maybe_await(conn.commit())
            finally:
                await _maybe_await(cursor.close())

    @overload
    async def enqueue(self, entry: QueueEntry) -> str: ...

    @overload
    async def enqueue(
        self,
        *,
        execution_id: str,
        owner_table: str,
        payload: dict[str, Any],
        max_attempts: int = 3,
        now: datetime | None = None,
        queue: str = DEFAULT_QUEUE_NAME,
        task_name: str = DEFAULT_TASK_NAME,
    ) -> JobRecord: ...

    async def enqueue(
        self,
        entry: QueueEntry | None = None,
        *,
        execution_id: str | None = None,
        owner_table: str | None = None,
        payload: dict[str, Any] | None = None,
        max_attempts: int = 3,
        now: datetime | None = None,
        queue: str = DEFAULT_QUEUE_NAME,
        task_name: str = DEFAULT_TASK_NAME,
    ) -> str | JobRecord:
        """Enqueue a QueueEntry (AsyncQueueStore) or a GOE JobRecord asynchronously."""
        if entry is not None:
            return await self._enqueue_entry(entry, now=now)
        if execution_id is None or owner_table is None or payload is None:
            raise ValueError("enqueue requires either a QueueEntry or execution_id, owner_table, and payload")
        return await self._enqueue_job(
            execution_id=execution_id,
            owner_table=owner_table,
            payload=payload,
            max_attempts=max_attempts,
            now=now,
            queue=queue,
            task_name=task_name,
        )

    async def enqueue_many(self, entries: Sequence[QueueEntry]) -> list[str]:
        """Bulk-enqueue QueueEntry instances asynchronously and return assigned job IDs."""
        return [await self._enqueue_entry(item) for item in entries]

    async def reserve_identity(
        self,
        key: str,
        *,
        job_id: str,
        task_name: str = DEFAULT_TASK_NAME,
        ttl_seconds: float | None = None,
        now: datetime | None = None,
    ) -> QueueReservation | None:
        """Atomically MERGE into GOE_QUEUE_UNIQUE_KEYS or raise DuplicateActiveTableJobError on conflict."""
        normalized_key = _normalize_unique_key(key)
        now_ms = _dt_to_ms(now)
        expires_at_ms = now_ms + int(ttl_seconds * 1000) if ttl_seconds is not None else None
        async with self._connection() as conn:
            cursor = conn.cursor()
            try:
                acquired = await self._execute_reserve_identity(
                    cursor,
                    unique_key=normalized_key,
                    job_id=job_id,
                    task_name=task_name,
                    expires_at_ms=expires_at_ms,
                    now_ms=now_ms,
                )
                if not acquired:
                    existing_exec_id = await self._lookup_active_execution_id(cursor, normalized_key, now_ms)
                    await _maybe_await(conn.rollback())
                    raise DuplicateActiveTableJobError(normalized_key, existing_exec_id)
                await _maybe_await(conn.commit())
                return None
            except DuplicateActiveTableJobError:
                raise
            except Exception as exc:
                await _maybe_await(conn.rollback())
                if _is_oracle_unique_violation(exc):
                    existing = await self.get_active_job_for_table(normalized_key) if "." in normalized_key else None
                    existing_exec_id = existing.execution_id if existing is not None else None
                    raise DuplicateActiveTableJobError(normalized_key, existing_exec_id) from exc
                raise
            finally:
                await _maybe_await(cursor.close())

    async def get_reservation(self, key: str) -> QueueReservation | None:
        """Retrieve an active identity reservation for key, or None."""
        normalized_key = _normalize_unique_key(key)
        now_ms = _dt_to_ms(None)
        sql = self._sql("oracle_get_reservation")
        async with self._connection() as conn:
            cursor = conn.cursor()
            try:
                await _maybe_await(cursor.execute(sql, {"unique_key": normalized_key, "now_ms": now_ms}))
                row = await _maybe_await(cursor.fetchone())
                return _row_to_reservation(row) if row is not None else None
            finally:
                await _maybe_await(cursor.close())

    async def reset_identity(self, key: str, *, expected_job_id: str | None = None) -> bool:
        """Release an identity reservation, optionally fenced by expected_job_id."""
        normalized_key = _normalize_unique_key(key)
        if expected_job_id is not None:
            sql = self._sql("oracle_reset_identity_fenced")
            params: dict[str, Any] = {"unique_key": normalized_key, "expected_job_id": expected_job_id}
        else:
            sql = self._sql("oracle_reset_identity")
            params = {"unique_key": normalized_key}
        async with self._connection() as conn:
            cursor = conn.cursor()
            try:
                await _maybe_await(cursor.execute(sql, params))
                await _maybe_await(conn.commit())
                return bool(cursor.rowcount > 0)
            finally:
                await _maybe_await(cursor.close())

    async def claim(
        self,
        queues: Sequence[str],
        *,
        limit: int = 1,
        worker_id: str,
        lease_seconds: float = 30.0,
        now: datetime | None = None,
    ) -> list[QueueEntry]:
        """Atomically claim up to limit ready jobs across queues via FOR UPDATE SKIP LOCKED."""
        if not queues or limit <= 0:
            return []
        ts = _ensure_utc(now)
        now_ms = _dt_to_ms(ts)
        lease_until_ms = now_ms + int(lease_seconds * 1000)
        select_sql, select_params = _build_claim_queues_sql(self._repo_user, queues, now_ms=now_ms)
        update_sql = self._sql("oracle_mark_claimed")
        entries: list[QueueEntry] = []
        async with self._connection() as conn:
            cursor = conn.cursor()
            try:
                _configure_claim_cursor(cursor, limit)
                await _maybe_await(cursor.execute(select_sql, select_params))
                rows = await _maybe_await(cursor.fetchmany(limit))
                for row in rows:
                    next_attempt = _next_claim_attempt(str(row[8]), int(row[6]))
                    await _maybe_await(
                        cursor.execute(
                            update_sql,
                            {
                                "job_id": str(row[0]),
                                "next_attempt": next_attempt,
                                "worker_id": worker_id,
                                "lease_until_ms": lease_until_ms,
                                "now_ms": now_ms,
                            },
                        )
                    )
                    if cursor.rowcount == 1:
                        entries.append(
                            _row_to_queue_entry(
                                row,
                                attempt_override=next_attempt,
                                lease_until_ms_override=lease_until_ms,
                                worker_id_override=worker_id,
                                heartbeat_at_ms_override=now_ms,
                            )
                        )
                await _maybe_await(conn.commit())
            except Exception:
                await _maybe_await(conn.rollback())
                raise
            finally:
                await _maybe_await(cursor.close())
        return entries

    async def renew_lease(
        self,
        *,
        job_id: str,
        worker_id: str,
        lease_seconds: int = 120,
        now: datetime | None = None,
    ) -> LeaseRenewalResult:
        """Update LEASE_UNTIL_MS and return CANCEL_REQUESTED in one async round trip."""
        now_ms = _dt_to_ms(now)
        lease_until_ms = now_ms + int(lease_seconds * 1000)
        sql = self._sql("oracle_renew_lease")
        binds: dict[str, Any] = {
            "job_id": job_id,
            "worker_id": worker_id,
            "lease_until_ms": lease_until_ms,
            "now_ms": now_ms,
        }
        async with self._connection() as conn:
            cursor = conn.cursor()
            try:
                renewed, cancel_flag = await _execute_returning_cancel_flag_async(cursor, sql, binds)
                await _maybe_await(conn.commit())
                return LeaseRenewalResult(renewed=renewed, cancel_requested=cancel_flag)
            finally:
                await _maybe_await(cursor.close())

    async def release_job(
        self,
        *,
        job_id: str,
        worker_id: str | None = None,
        now: datetime | None = None,
    ) -> bool:
        """Return an active claimed job to ready during SIGTERM drain without incrementing ATTEMPT."""
        now_ms = _dt_to_ms(now)
        sql = self._sql("oracle_release_job")
        async with self._connection() as conn:
            cursor = conn.cursor()
            try:
                await _maybe_await(cursor.execute(sql, {"job_id": job_id, "worker_id": worker_id, "now_ms": now_ms}))
                await _maybe_await(conn.commit())
                return bool(cursor.rowcount == 1)
            finally:
                await _maybe_await(cursor.close())

    async def ack(self, job_id: str, *, attempt: int, worker_id: str | None = None) -> bool:
        """Mark a fenced (job_id, attempt, worker_id) claim as completed and release its unique table key."""
        now_ms = _dt_to_ms(None)
        ack_sql = self._sql("oracle_ack_job")
        del_key_sql = self._sql("oracle_delete_unique_keys_for_job")
        async with self._connection() as conn:
            cursor = conn.cursor()
            try:
                await _maybe_await(
                    cursor.execute(
                        ack_sql,
                        {"job_id": job_id, "attempt": attempt, "worker_id": worker_id, "now_ms": now_ms},
                    )
                )
                updated = bool(cursor.rowcount > 0)
                if updated:
                    await _maybe_await(cursor.execute(del_key_sql, {"job_id": job_id}))
                await _maybe_await(conn.commit())
                return updated
            finally:
                await _maybe_await(cursor.close())

    async def nack(
        self,
        job_id: str,
        *,
        attempt: int,
        error: str,
        retry_delay_s: float | None = None,
        worker_id: str | None = None,
    ) -> bool:
        """Record a failed (job_id, attempt, worker_id) execution and schedule retry or dead-letter transition."""
        now_ms = _dt_to_ms(None)
        get_sql = self._sql("oracle_get_job_by_id")
        retry_sql = self._sql("oracle_nack_retry_job")
        dlq_sql = self._sql("oracle_nack_dead_letter_job")
        del_key_sql = self._sql("oracle_delete_unique_keys_for_job")
        async with self._connection() as conn:
            cursor = conn.cursor()
            try:
                await _maybe_await(cursor.execute(get_sql, {"job_id": job_id}))
                row = await _maybe_await(cursor.fetchone())
                if row is None or int(row[6]) != attempt or (worker_id is not None and row[11] != worker_id):
                    return False
                max_attempts = int(row[7])
                if attempt >= max_attempts or retry_delay_s is None:
                    await _maybe_await(
                        cursor.execute(
                            dlq_sql,
                            {
                                "job_id": job_id,
                                "attempt": attempt,
                                "worker_id": worker_id,
                                "error": error,
                                "now_ms": now_ms,
                            },
                        )
                    )
                    updated = bool(cursor.rowcount > 0)
                    if updated:
                        await _maybe_await(cursor.execute(del_key_sql, {"job_id": job_id}))
                else:
                    await _maybe_await(
                        cursor.execute(
                            retry_sql,
                            {
                                "job_id": job_id,
                                "attempt": attempt,
                                "worker_id": worker_id,
                                "retry_sched_ms": now_ms + int(retry_delay_s * 1000),
                                "error": error,
                                "now_ms": now_ms,
                            },
                        )
                    )
                    updated = bool(cursor.rowcount > 0)
                await _maybe_await(conn.commit())
                return updated
            finally:
                await _maybe_await(cursor.close())

    async def heartbeat(self, job_ids: Sequence[str], *, worker_id: str, lease_seconds: float) -> int:
        """Extend the visibility lease for active (job_ids, worker_id) claims."""
        if not job_ids:
            return 0
        now_ms = _dt_to_ms(None)
        sql, params = _build_heartbeat_sql(
            self._repo_user,
            job_ids,
            worker_id=worker_id,
            lease_until_ms=now_ms + int(lease_seconds * 1000),
            now_ms=now_ms,
        )
        async with self._connection() as conn:
            cursor = conn.cursor()
            try:
                await _maybe_await(cursor.execute(sql, params))
                await _maybe_await(conn.commit())
                return int(max(0, cursor.rowcount))
            finally:
                await _maybe_await(cursor.close())

    async def cancel_job(
        self,
        *,
        execution_id: str,
        reason: str | None = None,
        now: datetime | None = None,
    ) -> JobRecord | None:
        """Cancel a ready job immediately or flag a claimed job for cooperative cancellation on one connection."""
        now_ms = _dt_to_ms(now)
        get_sql = self._sql("oracle_get_job_by_execution_id")
        cancel_ready_sql = self._sql("oracle_cancel_ready_job")
        request_cancel_sql = self._sql("oracle_request_cancel_claimed_job")
        del_key_sql = self._sql("oracle_delete_unique_keys_for_job")
        async with self._connection() as conn:
            cursor = conn.cursor()
            try:
                await _maybe_await(cursor.execute(get_sql, {"execution_id": execution_id}))
                row = await _maybe_await(cursor.fetchone())
                if row is None:
                    return None
                existing = _row_to_job_record(row)
                if existing.status.is_terminal():
                    return existing
                db_status = str(row[8]).lower()
                if db_status == "ready":
                    await _maybe_await(
                        cursor.execute(
                            cancel_ready_sql,
                            {"execution_id": execution_id, "now_ms": now_ms, "error_message": reason},
                        )
                    )
                    if cursor.rowcount > 0:
                        await _maybe_await(cursor.execute(del_key_sql, {"job_id": existing.job_id}))
                elif db_status == "claimed":
                    await _maybe_await(
                        cursor.execute(
                            request_cancel_sql,
                            {"execution_id": execution_id, "now_ms": now_ms, "error_message": reason},
                        )
                    )
                await _maybe_await(conn.commit())
                await _maybe_await(cursor.execute(get_sql, {"execution_id": execution_id}))
                updated_row = await _maybe_await(cursor.fetchone())
                return _row_to_job_record(updated_row) if updated_row is not None else None
            finally:
                await _maybe_await(cursor.close())

    async def mark_cancelled(
        self,
        *,
        job_id: str,
        worker_id: str,
        reason: str | None = None,
        now: datetime | None = None,
    ) -> bool:
        """Transition a worker-owned claimed job to cancelled and release its unique table key."""
        now_ms = _dt_to_ms(now)
        sql = self._sql("oracle_mark_cancelled")
        del_key_sql = self._sql("oracle_delete_unique_keys_for_job")
        async with self._connection() as conn:
            cursor = conn.cursor()
            try:
                await _maybe_await(
                    cursor.execute(
                        sql,
                        {
                            "job_id": job_id,
                            "worker_id": worker_id,
                            "completed_at_ms": now_ms,
                            "error_message": reason,
                            "updated_at_ms": now_ms,
                        },
                    )
                )
                updated = bool(cursor.rowcount == 1)
                if updated:
                    await _maybe_await(cursor.execute(del_key_sql, {"job_id": job_id}))
                await _maybe_await(conn.commit())
                return updated
            finally:
                await _maybe_await(cursor.close())

    async def cancel(self, job_id: str) -> bool:
        """Cancel a ready or claimed job by job_id and release its unique key."""
        now_ms = _dt_to_ms(None)
        sql = self._sql("oracle_cancel_by_job_id")
        del_key_sql = self._sql("oracle_delete_unique_keys_for_job")
        async with self._connection() as conn:
            cursor = conn.cursor()
            try:
                await _maybe_await(cursor.execute(sql, {"job_id": job_id, "now_ms": now_ms}))
                updated = bool(cursor.rowcount > 0)
                if updated:
                    await _maybe_await(cursor.execute(del_key_sql, {"job_id": job_id}))
                await _maybe_await(conn.commit())
                return updated
            finally:
                await _maybe_await(cursor.close())

    async def reap_stale(self, *, lease_seconds: float = 300.0) -> int:
        """Reap expired claimed leases back to ready, cancelled, or dead_letter."""
        del lease_seconds
        return await self.reap_expired_leases()

    async def reap_expired_leases(self, *, now: datetime | None = None) -> int:
        """Requeue expired leases with remaining attempts, cancel flagged ones, and dead-letter exhausted ones."""
        now_ms = _dt_to_ms(now)
        to_cancelled_sql = self._sql("oracle_reap_expired_to_cancelled")
        to_ready_sql = self._sql("oracle_reap_expired_to_ready")
        to_dead_sql = self._sql("oracle_reap_expired_to_dead_letter")
        cleanup_keys_sql = self._sql("oracle_cleanup_terminal_unique_keys")
        async with self._connection() as conn:
            cursor = conn.cursor()
            try:
                await _maybe_await(cursor.execute(to_cancelled_sql, {"now_ms": now_ms}))
                cancelled = int(max(0, cursor.rowcount))
                await _maybe_await(cursor.execute(to_ready_sql, {"now_ms": now_ms}))
                requeued = int(max(0, cursor.rowcount))
                await _maybe_await(cursor.execute(to_dead_sql, {"now_ms": now_ms}))
                dead = int(max(0, cursor.rowcount))
                if cancelled + dead > 0:
                    await _maybe_await(cursor.execute(cleanup_keys_sql))
                await _maybe_await(conn.commit())
                return cancelled + requeued + dead
            finally:
                await _maybe_await(cursor.close())

    async def promote_scheduled(self, *, limit: int = 100) -> int:
        """Promote due scheduled jobs into immediate ready status."""
        now_ms = _dt_to_ms(None)
        sql = self._sql("oracle_promote_scheduled")
        async with self._connection() as conn:
            cursor = conn.cursor()
            try:
                await _maybe_await(cursor.execute(sql, {"now_ms": now_ms, "limit": max(1, int(limit))}))
                await _maybe_await(conn.commit())
                return int(max(0, cursor.rowcount))
            finally:
                await _maybe_await(cursor.close())

    async def purge_terminal_jobs(
        self,
        *,
        before: datetime | None = None,
        older_than_seconds: float | None = None,
        limit: int | None = None,
        now: datetime | None = None,
    ) -> int:
        """Remove expired terminal rows from GOE_QUEUE_JOBS and expired reservations from GOE_QUEUE_UNIQUE_KEYS."""
        cutoff_ms = _resolve_purge_cutoff_ms(before=before, older_than_seconds=older_than_seconds, now=now)
        return await self.cleanup_terminal(before_ms=cutoff_ms, limit=limit)

    async def cleanup_terminal(self, *, before_ms: int, limit: int | None = None) -> int:
        """Delete terminal queue records completed or expired by before_ms."""
        if limit is not None:
            sql = self._sql("oracle_purge_terminal_jobs_limited")
            params: dict[str, Any] = {"before_ms": before_ms, "limit": max(1, int(limit))}
        else:
            sql = self._sql("oracle_purge_terminal_jobs")
            params = {"before_ms": before_ms}
        purge_keys_sql = self._sql("oracle_purge_expired_unique_keys")
        async with self._connection() as conn:
            cursor = conn.cursor()
            try:
                await _maybe_await(cursor.execute(sql, params))
                deleted = int(max(0, cursor.rowcount))
                await _maybe_await(cursor.execute(purge_keys_sql, {"before_ms": before_ms}))
                await _maybe_await(conn.commit())
                return deleted
            finally:
                await _maybe_await(cursor.close())

    async def get_job_by_execution_id(self, execution_id: str) -> JobRecord | None:
        """Return the JobRecord for execution_id, or None when absent."""
        sql = self._sql("oracle_get_job_by_execution_id")
        async with self._connection() as conn:
            cursor = conn.cursor()
            try:
                await _maybe_await(cursor.execute(sql, {"execution_id": execution_id}))
                row = await _maybe_await(cursor.fetchone())
                return _row_to_job_record(row) if row is not None else None
            finally:
                await _maybe_await(cursor.close())

    async def get_active_job_for_table(self, owner_table: str) -> JobRecord | None:
        """Return the active JobRecord for owner_table, or None when unlocked."""
        table_key = normalize_table_key(owner_table)
        sql = self._sql("oracle_get_active_job_for_table")
        async with self._connection() as conn:
            cursor = conn.cursor()
            try:
                await _maybe_await(cursor.execute(sql, {"table_key": table_key}))
                row = await _maybe_await(cursor.fetchone())
                return _row_to_job_record(row) if row is not None else None
            finally:
                await _maybe_await(cursor.close())

    async def get_entry(self, job_id: str) -> QueueEntry | None:
        """Retrieve a QueueEntry by job_id, or None when absent."""
        sql = self._sql("oracle_get_job_by_id")
        async with self._connection() as conn:
            cursor = conn.cursor()
            try:
                await _maybe_await(cursor.execute(sql, {"job_id": job_id}))
                row = await _maybe_await(cursor.fetchone())
                return _row_to_queue_entry(row) if row is not None else None
            finally:
                await _maybe_await(cursor.close())

    async def get_entry_by_key(self, key: str, *, queue: str | None = None) -> QueueEntry | None:
        """Retrieve a QueueEntry matching reservation key, table key, or idempotency header."""
        normalized_key = _normalize_unique_key(key)
        sql = self._sql("oracle_get_entry_by_key")
        async with self._connection() as conn:
            cursor = conn.cursor()
            try:
                await _maybe_await(cursor.execute(sql, {"unique_key": normalized_key, "queue": queue}))
                row = await _maybe_await(cursor.fetchone())
                return _row_to_queue_entry(row) if row is not None else None
            finally:
                await _maybe_await(cursor.close())

    async def list_jobs(self, *, limit: int = 100, status: JobState | None = None) -> list[JobRecord]:
        """List recent jobs using SQL FETCH FIRST :limit ROWS ONLY and map claimed to JobState.RUNNING."""
        sql = self._sql("oracle_list_jobs")
        bounded_limit = max(1, int(limit))
        db_status = _job_state_to_db_status(status) if status is not None else None
        async with self._connection() as conn:
            cursor = conn.cursor()
            try:
                await _maybe_await(cursor.execute(sql, {"status": db_status, "limit": bounded_limit}))
                rows = await _maybe_await(cursor.fetchall())
                return [_row_to_job_record(row) for row in rows]
            finally:
                await _maybe_await(cursor.close())

    async def list_entries(
        self,
        queue: str | None = None,
        *,
        status: str | None = None,
        limit: int = 100,
    ) -> list[QueueEntry]:
        """List QueueEntry records matching optional queue and status up to limit."""
        sql = self._sql("oracle_list_entries")
        bounded_limit = max(1, int(limit))
        async with self._connection() as conn:
            cursor = conn.cursor()
            try:
                await _maybe_await(cursor.execute(sql, {"queue": queue, "status": status, "limit": bounded_limit}))
                rows = await _maybe_await(cursor.fetchall())
                return [_row_to_queue_entry(row) for row in rows]
            finally:
                await _maybe_await(cursor.close())

    async def pop_dead_letter(self, job_id: str) -> QueueEntry | None:
        """Atomically remove and return a dead-lettered QueueEntry by job_id."""
        select_sql = self._sql("oracle_pop_dead_letter_select")
        delete_sql = self._sql("oracle_delete_dead_letter")
        async with self._connection() as conn:
            cursor = conn.cursor()
            try:
                await _maybe_await(cursor.execute(select_sql, {"job_id": job_id}))
                row = await _maybe_await(cursor.fetchone())
                if row is None:
                    await _maybe_await(conn.commit())
                    return None
                await _maybe_await(cursor.execute(delete_sql, {"job_id": job_id}))
                await _maybe_await(conn.commit())
                return _row_to_queue_entry(row)
            except Exception:
                await _maybe_await(conn.rollback())
                raise
            finally:
                await _maybe_await(cursor.close())

    async def assign_worker(self, job_id: str, *, worker_id: str, attempt: int) -> bool:
        """Record worker_id assignment for an active fenced claim."""
        sql = self._sql("oracle_assign_worker")
        async with self._connection() as conn:
            cursor = conn.cursor()
            try:
                await _maybe_await(
                    cursor.execute(
                        sql,
                        {"job_id": job_id, "worker_id": worker_id, "attempt": attempt, "now_ms": _dt_to_ms(None)},
                    )
                )
                await _maybe_await(conn.commit())
                return bool(cursor.rowcount > 0)
            finally:
                await _maybe_await(cursor.close())

    async def touch_heartbeats(self, job_ids: Sequence[str], *, heartbeat_at_ms: int) -> int:
        """Update HEARTBEAT_AT_MS for active claimed jobs and return updated count."""
        if not job_ids:
            return 0
        sql, params = _build_touch_heartbeats_sql(
            self._repo_user, job_ids, now_ms=_dt_to_ms(None), heartbeat_at_ms=heartbeat_at_ms
        )
        async with self._connection() as conn:
            cursor = conn.cursor()
            try:
                await _maybe_await(cursor.execute(sql, params))
                await _maybe_await(conn.commit())
                return int(max(0, cursor.rowcount))
            finally:
                await _maybe_await(cursor.close())

    async def null_heartbeats(self, job_ids: Sequence[str]) -> int:
        """Clear HEARTBEAT_AT_MS for the specified job IDs and return updated count."""
        if not job_ids:
            return 0
        sql, params = _build_touch_heartbeats_sql(
            self._repo_user, job_ids, now_ms=_dt_to_ms(None), heartbeat_at_ms=None
        )
        async with self._connection() as conn:
            cursor = conn.cursor()
            try:
                await _maybe_await(cursor.execute(sql, params))
                await _maybe_await(conn.commit())
                return int(max(0, cursor.rowcount))
            finally:
                await _maybe_await(cursor.close())

    async def interrupt_task(self, job_id: str, *, error: str | None = None) -> bool:
        """Interrupt a ready or claimed job with optional error detail and release its unique key."""
        now_ms = _dt_to_ms(None)
        sql = self._sql("oracle_interrupt_job")
        del_key_sql = self._sql("oracle_delete_unique_keys_for_job")
        async with self._connection() as conn:
            cursor = conn.cursor()
            try:
                await _maybe_await(cursor.execute(sql, {"job_id": job_id, "error_message": error, "now_ms": now_ms}))
                updated = bool(cursor.rowcount > 0)
                if updated:
                    await _maybe_await(cursor.execute(del_key_sql, {"job_id": job_id}))
                await _maybe_await(conn.commit())
                return updated
            finally:
                await _maybe_await(cursor.close())

    async def expire_overdue(self, *, now_ms: int, limit: int | None = None) -> int:
        """Mark overdue ready or claimed jobs as expired and release their unique keys."""
        if limit is not None:
            sql = self._sql("oracle_expire_overdue_limited")
            params: dict[str, Any] = {"now_ms": now_ms, "limit": max(1, int(limit))}
        else:
            sql = self._sql("oracle_expire_overdue")
            params = {"now_ms": now_ms}
        cleanup_keys_sql = self._sql("oracle_cleanup_terminal_unique_keys")
        async with self._connection() as conn:
            cursor = conn.cursor()
            try:
                await _maybe_await(cursor.execute(sql, params))
                expired = int(max(0, cursor.rowcount))
                if expired > 0:
                    await _maybe_await(cursor.execute(cleanup_keys_sql))
                await _maybe_await(conn.commit())
                return expired
            finally:
                await _maybe_await(cursor.close())

    async def next_due_delay(self, queues: Sequence[str]) -> float | None:
        """Return delay in seconds until the next scheduled job is due across queues, or None."""
        if not queues:
            return None
        now_ms = _dt_to_ms(None)
        sql, params = _build_next_due_sql(self._repo_user, queues, now_ms=now_ms)
        async with self._connection() as conn:
            cursor = conn.cursor()
            try:
                await _maybe_await(cursor.execute(sql, params))
                row = await _maybe_await(cursor.fetchone())
                return _parse_next_due_row(row, now_ms)
            finally:
                await _maybe_await(cursor.close())

    async def reserve_unique_key(self, key: str, *, ttl_seconds: float) -> bool:
        """Reserve an idempotency key in GOE_QUEUE_UNIQUE_KEYS for ttl_seconds."""
        normalized_key = _normalize_unique_key(key)
        now_ms = _dt_to_ms(None)
        sql = self._sql("oracle_reserve_unique_key")
        async with self._connection() as conn:
            cursor = conn.cursor()
            try:
                await _maybe_await(
                    cursor.execute(
                        sql,
                        {
                            "unique_key": normalized_key,
                            "expires_at_ms": now_ms + int(ttl_seconds * 1000),
                            "now_ms": now_ms,
                        },
                    )
                )
                await _maybe_await(conn.commit())
                return bool(cursor.rowcount > 0)
            finally:
                await _maybe_await(cursor.close())

    async def release_unique_key(self, key: str) -> bool:
        """Release an idempotency key from GOE_QUEUE_UNIQUE_KEYS."""
        return await self.reset_identity(key)

    async def acquire_lease(self, lease_key: str, *, owner_id: str, ttl_seconds: float) -> bool:
        """Acquire or renew a distributed leader lease in GOE_QUEUE_LEASES."""
        now_ms = _dt_to_ms(None)
        sql = self._sql("oracle_acquire_lease")
        async with self._connection() as conn:
            cursor = conn.cursor()
            try:
                await _maybe_await(
                    cursor.execute(
                        sql,
                        {
                            "lease_key": lease_key,
                            "owner_id": owner_id,
                            "expires_at_ms": now_ms + int(ttl_seconds * 1000),
                            "now_ms": now_ms,
                        },
                    )
                )
                await _maybe_await(conn.commit())
                return bool(cursor.rowcount > 0)
            finally:
                await _maybe_await(cursor.close())

    async def release_lease(self, lease_key: str, *, owner_id: str) -> bool:
        """Release a held distributed leader lease from GOE_QUEUE_LEASES."""
        sql = self._sql("oracle_release_lease")
        async with self._connection() as conn:
            cursor = conn.cursor()
            try:
                await _maybe_await(cursor.execute(sql, {"lease_key": lease_key, "owner_id": owner_id}))
                await _maybe_await(conn.commit())
                return bool(cursor.rowcount > 0)
            finally:
                await _maybe_await(cursor.close())

    async def upsert_heartbeat(self, heartbeat: NodeHeartbeat) -> None:
        """Insert or update a Listener/worker node heartbeat row in GOE_LISTENER_ENDPOINTS."""
        sql = self._sql("oracle_upsert_heartbeat")
        async with self._connection() as conn:
            cursor = conn.cursor()
            try:
                await _maybe_await(
                    cursor.execute(
                        sql,
                        {
                            "endpoint_id": heartbeat.endpoint_id,
                            "listener_group_id": heartbeat.listener_group_id,
                            "host_url": heartbeat.host_url,
                            "worker_role": heartbeat.worker_role,
                            "version": heartbeat.version,
                            "updated_at": heartbeat.updated_at,
                            "expires_at": heartbeat.expires_at,
                        },
                    )
                )
                await _maybe_await(conn.commit())
            finally:
                await _maybe_await(cursor.close())

    async def list_active_heartbeats(self, *, now: datetime | None = None) -> list[NodeHeartbeat]:
        """Return non-expired node heartbeat rows from GOE_LISTENER_ENDPOINTS."""
        ts = _ensure_utc(now)
        sql = self._sql("oracle_list_active_heartbeats")
        async with self._connection() as conn:
            cursor = conn.cursor()
            try:
                await _maybe_await(cursor.execute(sql, {"now": ts}))
                rows = await _maybe_await(cursor.fetchall())
                return [_row_to_heartbeat(row) for row in rows]
            finally:
                await _maybe_await(cursor.close())

    async def aclose(self) -> None:
        """No-op close because connections are leased and returned per operation."""

    async def _enqueue_job(
        self,
        *,
        execution_id: str,
        owner_table: str,
        payload: dict[str, Any],
        max_attempts: int = 3,
        now: datetime | None = None,
        queue: str = DEFAULT_QUEUE_NAME,
        task_name: str = DEFAULT_TASK_NAME,
    ) -> JobRecord:
        """Atomically reserve table_key in GOE_QUEUE_UNIQUE_KEYS and insert a ready job row asynchronously."""
        ts = _ensure_utc(now)
        now_ms = _dt_to_ms(ts)
        record = JobRecord.create_pending(
            job_id=uuid4().hex,
            execution_id=execution_id,
            owner_table=owner_table,
            payload=payload,
            now=ts,
            max_attempts=max_attempts,
        )
        insert_sql = self._sql("oracle_insert_job")
        async with self._connection() as conn:
            cursor = conn.cursor()
            try:
                acquired = await self._execute_reserve_identity(
                    cursor,
                    unique_key=record.table_key,
                    job_id=record.job_id,
                    task_name=task_name,
                    expires_at_ms=None,
                    now_ms=now_ms,
                )
                if not acquired:
                    existing_exec_id = await self._lookup_active_execution_id(cursor, record.table_key, now_ms)
                    await _maybe_await(conn.rollback())
                    raise DuplicateActiveTableJobError(record.table_key, existing_exec_id)
                await _maybe_await(
                    cursor.execute(
                        insert_sql,
                        {
                            "job_id": record.job_id,
                            "execution_id": record.execution_id,
                            "queue": queue,
                            "task_name": task_name,
                            "table_key": record.table_key,
                            "payload": record.payload_json.encode("utf-8"),
                            "attempt": record.attempt,
                            "max_attempts": record.max_attempts,
                            "status": "ready",
                            "scheduled_at_ms": None,
                            "lease_until_ms": 0,
                            "worker_id": None,
                            "headers": encode_json(
                                {"execution_id": record.execution_id, "table_key": record.table_key}
                            ),
                            "last_error": None,
                            "priority": 0,
                            "expires_at_ms": None,
                            "completed_at_ms": None,
                            "heartbeat_at_ms": None,
                            "result": None,
                            "error": None,
                            "cancel_requested": 0,
                            "created_at_ms": now_ms,
                            "updated_at_ms": now_ms,
                        },
                    )
                )
                await _maybe_await(conn.commit())
            except DuplicateActiveTableJobError:
                raise
            except Exception as exc:
                await _maybe_await(conn.rollback())
                if _is_oracle_unique_violation(exc):
                    existing = await self.get_active_job_for_table(record.table_key)
                    existing_exec_id = existing.execution_id if existing is not None else None
                    raise DuplicateActiveTableJobError(record.table_key, existing_exec_id) from exc
                raise
            finally:
                await _maybe_await(cursor.close())
        return record

    async def _enqueue_entry(self, entry: QueueEntry, *, now: datetime | None = None) -> str:
        """Insert a Vertebra QueueEntry into GOE_QUEUE_JOBS asynchronously."""
        now_ms = _dt_to_ms(now)
        job_id = entry.job_id or uuid4().hex
        execution_id = entry.headers.get("execution_id") or job_id
        raw_table_key = entry.headers.get("table_key")
        table_key = normalize_table_key(raw_table_key) if raw_table_key else None
        insert_sql = self._sql("oracle_insert_job")
        async with self._connection() as conn:
            cursor = conn.cursor()
            try:
                if table_key is not None:
                    acquired = await self._execute_reserve_identity(
                        cursor,
                        unique_key=table_key,
                        job_id=job_id,
                        task_name=entry.task_name,
                        expires_at_ms=None,
                        now_ms=now_ms,
                    )
                    if not acquired:
                        existing_exec_id = await self._lookup_active_execution_id(cursor, table_key, now_ms)
                        await _maybe_await(conn.rollback())
                        raise DuplicateActiveTableJobError(table_key, existing_exec_id)
                await _maybe_await(
                    cursor.execute(
                        insert_sql,
                        {
                            "job_id": job_id,
                            "execution_id": execution_id,
                            "queue": entry.queue,
                            "task_name": entry.task_name,
                            "table_key": table_key,
                            "payload": bytes(entry.payload),
                            "attempt": entry.attempt,
                            "max_attempts": entry.max_attempts,
                            "status": "ready",
                            "scheduled_at_ms": entry.scheduled_at_ms,
                            "lease_until_ms": entry.lease_until_ms,
                            "worker_id": entry.worker_id,
                            "headers": encode_json(entry.headers) if entry.headers else None,
                            "last_error": entry.error,
                            "priority": entry.priority,
                            "expires_at_ms": entry.expires_at_ms,
                            "completed_at_ms": entry.completed_at_ms,
                            "heartbeat_at_ms": entry.heartbeat_at_ms,
                            "result": entry.result,
                            "error": entry.error,
                            "cancel_requested": 0,
                            "created_at_ms": now_ms,
                            "updated_at_ms": now_ms,
                        },
                    )
                )
                await _maybe_await(conn.commit())
            except DuplicateActiveTableJobError:
                raise
            except Exception as exc:
                await _maybe_await(conn.rollback())
                if table_key is not None and _is_oracle_unique_violation(exc):
                    existing = await self.get_active_job_for_table(table_key)
                    existing_exec_id = existing.execution_id if existing is not None else None
                    raise DuplicateActiveTableJobError(table_key, existing_exec_id) from exc
                raise
            finally:
                await _maybe_await(cursor.close())
        return job_id

    async def _execute_reserve_identity(
        self,
        cursor: Any,
        *,
        unique_key: str,
        job_id: str,
        task_name: str,
        expires_at_ms: int | None,
        now_ms: int,
    ) -> bool:
        """Run the atomic MERGE into GOE_QUEUE_UNIQUE_KEYS on an active async cursor."""
        await _maybe_await(
            cursor.execute(
                self._sql("oracle_reserve_identity"),
                {
                    "unique_key": unique_key,
                    "job_id": job_id,
                    "task_name": task_name,
                    "expires_at_ms": expires_at_ms,
                    "created_at_ms": now_ms,
                    "now_ms": now_ms,
                },
            )
        )
        return bool(cursor.rowcount > 0)

    async def _lookup_active_execution_id(self, cursor: Any, unique_key: str, now_ms: int) -> str | None:
        """Resolve the active EXECUTION_ID holding unique_key on the same open async cursor."""
        await _maybe_await(
            cursor.execute(
                self._sql("oracle_lookup_active_execution_for_unique_key"),
                {"unique_key": unique_key, "now_ms": now_ms},
            )
        )
        row = await _maybe_await(cursor.fetchone())
        if row is not None and row[0] is not None:
            return str(row[0])
        if "." in unique_key:
            await _maybe_await(cursor.execute(self._sql("oracle_get_active_job_for_table"), {"table_key": unique_key}))
            active_row = await _maybe_await(cursor.fetchone())
            if active_row is not None and active_row[1] is not None:
                return str(active_row[1])
        return None

    @asynccontextmanager
    async def _connection(self) -> AsyncIterator[Any]:
        """Acquire and release an asynchronous Oracle connection from connection_factory or registry."""
        if self._connection_factory is not None:
            conn = await _maybe_await(self._connection_factory())
            try:
                yield conn
            finally:
                if hasattr(conn, "close"):
                    await _maybe_await(conn.close())
            return

        assert self._registry is not None
        async with self._registry.adm_async_session(action="GOEAsyncOracleQueueStore") as driver:
            yield driver.connection

    def _sql(self, query_name: str) -> str:
        """Return schema-qualified SQL text for query_name without trailing semicolon."""
        return self._statements.text(query_name)


class GOEQueueBackend:
    """Vertebra QueueBackend backed by schema-qualified GOE_QUEUE_* Oracle queue stores."""

    def __init__(
        self,
        store: GOEOracleQueueStore | GOEAsyncOracleQueueStore | None = None,
        *,
        async_store: GOEAsyncOracleQueueStore | None = None,
        sync_store: GOEOracleQueueStore | None = None,
        config: QueueConfig | QueueBackendSettings | None = None,
    ) -> None:
        resolved_async = async_store
        resolved_sync = sync_store
        if isinstance(store, GOEAsyncOracleQueueStore) and resolved_async is None:
            resolved_async = store
        elif isinstance(store, GOEOracleQueueStore) and resolved_sync is None:
            resolved_sync = store
        if resolved_async is None and resolved_sync is None:
            raise ValueError("GOEQueueBackend requires a GOEOracleQueueStore or GOEAsyncOracleQueueStore")
        self._async_store: GOEAsyncOracleQueueStore | None = resolved_async
        self._sync_store: GOEOracleQueueStore | None = resolved_sync
        self._config: QueueConfig | QueueBackendSettings = config or QueueConfig(
            backend_url="oracle://goe",
            consumer_group="goe-workers",
            stream_prefix="goe:queue",
        )

    @property
    def store(self) -> GOEAsyncOracleQueueStore | GOEOracleQueueStore:
        """Return the primary store exposed to Vertebra WorkerRunner heartbeats and stale reaping."""
        if self._async_store is not None:
            return self._async_store
        assert self._sync_store is not None
        return self._sync_store

    @property
    def sync_store(self) -> GOEOracleQueueStore | None:
        """Return the synchronous GOEOracleQueueStore when bound."""
        return self._sync_store

    @property
    def async_store(self) -> GOEAsyncOracleQueueStore | None:
        """Return the asynchronous GOEAsyncOracleQueueStore when bound."""
        return self._async_store

    def enqueue_sync(self, envelope: TaskEnvelope) -> TaskEnvelope:
        """Enqueue a TaskEnvelope synchronously via the bound GOEOracleQueueStore."""
        if self._sync_store is None:
            raise RuntimeError("GOEQueueBackend.enqueue_sync requires a bound GOEOracleQueueStore")
        self._sync_store.enqueue(_envelope_to_queue_entry(envelope))
        return envelope

    async def enqueue(self, envelope: TaskEnvelope) -> TaskEnvelope:
        """Enqueue a TaskEnvelope asynchronously into GOE_QUEUE_JOBS."""
        entry = _envelope_to_queue_entry(envelope)
        if self._async_store is not None:
            await self._async_store.enqueue(entry)
        else:
            assert self._sync_store is not None
            await asyncio.to_thread(self._sync_store.enqueue, entry)
        return envelope

    async def dequeue(
        self,
        lanes: Sequence[TaskLane],
        *,
        batch_size: int = 1,
        timeout_seconds: float = 0.0,
    ) -> list[TaskEnvelope]:
        """Claim ready TaskEnvelope items across lanes via FOR UPDATE SKIP LOCKED."""
        lane_names = [str(lane) for lane in lanes]
        entries = await self._claim_entries(lane_names, limit=batch_size)
        if not entries and timeout_seconds > 0:
            await asyncio.sleep(min(timeout_seconds, self._config.poll_interval_seconds))
            entries = await self._claim_entries(lane_names, limit=batch_size)
        return [_entry_to_envelope(entry, receipt_handle=f"{entry.job_id}:{entry.attempt}") for entry in entries]

    async def ack(self, envelope: TaskEnvelope) -> bool:
        """Acknowledge successful execution of envelope fenced by consumer worker_id."""
        worker_id = self._config.consumer_name
        if self._async_store is not None:
            return await self._async_store.ack(envelope.task_id, attempt=envelope.attempt, worker_id=worker_id)
        assert self._sync_store is not None
        return await asyncio.to_thread(
            self._sync_store.ack,
            envelope.task_id,
            attempt=envelope.attempt,
            worker_id=worker_id,
        )

    async def release(
        self,
        envelope: TaskEnvelope,
        *,
        delay_seconds: float | None = None,
    ) -> bool:
        """Return a claimed envelope to ready without incrementing ATTEMPT for QueueService cancellation release."""
        del delay_seconds
        return await self.release_job(job_id=envelope.task_id, worker_id=self._config.consumer_name)

    async def nack(
        self,
        envelope: TaskEnvelope,
        *,
        error: Exception | str,
        delay_seconds: float | None = None,
        send_to_dlq: bool = False,
    ) -> DeadLetterEntry | None:
        """Record task failure fenced by consumer worker_id and schedule retry or dead-letter transition."""
        worker_id = self._config.consumer_name
        err_type = type(error).__name__ if isinstance(error, Exception) else "TaskExecutionError"
        err_msg = str(error)
        combined_error = f"{err_type}: {err_msg}"
        is_dlq = send_to_dlq or envelope.attempt >= envelope.max_retries
        retry_delay = None if is_dlq else (delay_seconds if delay_seconds is not None else 1.0)
        if self._async_store is not None:
            await self._async_store.nack(
                envelope.task_id,
                attempt=envelope.attempt,
                error=combined_error,
                retry_delay_s=retry_delay,
                worker_id=worker_id,
            )
        else:
            assert self._sync_store is not None
            await asyncio.to_thread(
                self._sync_store.nack,
                envelope.task_id,
                attempt=envelope.attempt,
                error=combined_error,
                retry_delay_s=retry_delay,
                worker_id=worker_id,
            )
        if is_dlq:
            return DeadLetterEntry(
                dlq_id=envelope.task_id,
                envelope=envelope,
                error_type=err_type,
                error_message=err_msg,
                failed_at=time.time(),
            )
        return None

    async def promote_scheduled(self, *, now: float | None = None, batch_size: int = 100) -> int:
        """Promote due scheduled jobs into ready status."""
        del now
        if self._async_store is not None:
            return await self._async_store.promote_scheduled(limit=batch_size)
        assert self._sync_store is not None
        return await asyncio.to_thread(self._sync_store.promote_scheduled, limit=batch_size)

    async def list_dlq(self, *, limit: int = 100) -> list[DeadLetterEntry]:
        """List dead-lettered jobs up to limit."""
        if self._async_store is not None:
            dead_entries = await self._async_store.list_entries(None, status="dead_letter", limit=limit)
        else:
            assert self._sync_store is not None
            dead_entries = await asyncio.to_thread(
                self._sync_store.list_entries, None, status="dead_letter", limit=limit
            )
        now = time.time()
        return [
            DeadLetterEntry(
                dlq_id=entry.job_id,
                envelope=_entry_to_envelope(entry),
                error_type="DeadLetterError",
                error_message=entry.error or "Job exceeded max retries",
                failed_at=now,
            )
            for entry in dead_entries
        ]

    async def replay_dlq(self, dlq_id: str) -> TaskEnvelope | None:
        """Remove a dead-lettered job and re-enqueue it for attempt 1."""
        if self._async_store is not None:
            entry = await self._async_store.pop_dead_letter(dlq_id)
        else:
            assert self._sync_store is not None
            entry = await asyncio.to_thread(self._sync_store.pop_dead_letter, dlq_id)
        if entry is None:
            return None
        envelope = _entry_to_envelope(entry, attempt_override=1)
        idem_key = envelope.idempotency_key or entry.headers.get("idempotency_key")
        if idem_key:
            if self._async_store is not None:
                await self._async_store.release_unique_key(idem_key)
            else:
                assert self._sync_store is not None
                await asyncio.to_thread(self._sync_store.release_unique_key, idem_key)
        replayed = msgspec.structs.replace(envelope, attempt=1, scheduled_at=None, receipt_handle=None)
        return await self.enqueue(replayed)

    async def acquire_lease(
        self,
        lease_key: str,
        owner_id: str,
        ttl_seconds: float,
        *,
        slot: str | None = None,
    ) -> CronLease | None:
        """Acquire a distributed leader lease in GOE_QUEUE_LEASES."""
        if self._async_store is not None:
            acquired = await self._async_store.acquire_lease(lease_key, owner_id=owner_id, ttl_seconds=ttl_seconds)
        else:
            assert self._sync_store is not None
            acquired = await asyncio.to_thread(
                self._sync_store.acquire_lease,
                lease_key,
                owner_id=owner_id,
                ttl_seconds=ttl_seconds,
            )
        if not acquired:
            return None
        return CronLease(
            lease_key=lease_key,
            owner_id=owner_id,
            expires_at=time.time() + ttl_seconds,
            last_slot=slot,
        )

    @overload
    async def renew_lease(
        self,
        lease_key: str,
        owner_id: str,
        ttl_seconds: float,
        *,
        slot: str | None = None,
    ) -> CronLease | None: ...

    @overload
    async def renew_lease(
        self,
        *,
        job_id: str,
        worker_id: str,
        lease_seconds: int = 120,
        now: datetime | None = None,
    ) -> LeaseRenewalResult: ...

    async def renew_lease(
        self,
        lease_key: str | None = None,
        owner_id: str | None = None,
        ttl_seconds: float | None = None,
        *,
        slot: str | None = None,
        job_id: str | None = None,
        worker_id: str | None = None,
        lease_seconds: int = 120,
        now: datetime | None = None,
    ) -> CronLease | LeaseRenewalResult | None:
        """Renew either a distributed cron lease (QueueBackend) or an active job lease (GOE)."""
        if lease_key is not None:
            if owner_id is None or ttl_seconds is None:
                raise ValueError("Cron lease renewal requires owner_id and ttl_seconds")
            return await self.acquire_lease(lease_key, owner_id, ttl_seconds, slot=slot)
        if job_id is None or worker_id is None:
            raise ValueError("Job lease renewal requires job_id and worker_id")
        if self._async_store is not None:
            return await self._async_store.renew_lease(
                job_id=job_id,
                worker_id=worker_id,
                lease_seconds=lease_seconds,
                now=now,
            )
        assert self._sync_store is not None
        return await asyncio.to_thread(
            self._sync_store.renew_lease,
            job_id=job_id,
            worker_id=worker_id,
            lease_seconds=lease_seconds,
            now=now,
        )

    async def reserve_identity(
        self,
        key: str,
        *,
        job_id: str,
        task_name: str = DEFAULT_TASK_NAME,
        ttl_seconds: float | None = None,
        now: datetime | None = None,
    ) -> QueueReservation | None:
        """Reserve an active table or unique key in GOE_QUEUE_UNIQUE_KEYS."""
        if self._async_store is not None:
            return await self._async_store.reserve_identity(
                key,
                job_id=job_id,
                task_name=task_name,
                ttl_seconds=ttl_seconds,
                now=now,
            )
        assert self._sync_store is not None
        return await asyncio.to_thread(
            self._sync_store.reserve_identity,
            key,
            job_id=job_id,
            task_name=task_name,
            ttl_seconds=ttl_seconds,
            now=now,
        )

    async def release_job(
        self,
        *,
        job_id: str,
        worker_id: str | None = None,
        now: datetime | None = None,
    ) -> bool:
        """Return an active claimed job to ready during graceful drain without incrementing ATTEMPT."""
        if self._async_store is not None:
            return await self._async_store.release_job(job_id=job_id, worker_id=worker_id, now=now)
        assert self._sync_store is not None
        return await asyncio.to_thread(self._sync_store.release_job, job_id=job_id, worker_id=worker_id, now=now)

    async def cancel_job(
        self,
        *,
        execution_id: str,
        reason: str | None = None,
        now: datetime | None = None,
    ) -> JobRecord | None:
        """Cancel a ready job immediately or flag a claimed job for cooperative cancellation."""
        if self._async_store is not None:
            return await self._async_store.cancel_job(execution_id=execution_id, reason=reason, now=now)
        assert self._sync_store is not None
        return await asyncio.to_thread(self._sync_store.cancel_job, execution_id=execution_id, reason=reason, now=now)

    async def list_jobs(self, *, limit: int = 100, status: JobState | None = None) -> list[JobRecord]:
        """List recent jobs using SQL FETCH FIRST :limit ROWS ONLY."""
        if self._async_store is not None:
            return await self._async_store.list_jobs(limit=limit, status=status)
        assert self._sync_store is not None
        return await asyncio.to_thread(self._sync_store.list_jobs, limit=limit, status=status)

    async def purge_terminal_jobs(
        self,
        *,
        before: datetime | None = None,
        older_than_seconds: float | None = None,
        limit: int | None = None,
        now: datetime | None = None,
    ) -> int:
        """Purge expired terminal rows from GOE_QUEUE_JOBS and expired keys from GOE_QUEUE_UNIQUE_KEYS."""
        if self._async_store is not None:
            return await self._async_store.purge_terminal_jobs(
                before=before,
                older_than_seconds=older_than_seconds,
                limit=limit,
                now=now,
            )
        assert self._sync_store is not None
        return await asyncio.to_thread(
            self._sync_store.purge_terminal_jobs,
            before=before,
            older_than_seconds=older_than_seconds,
            limit=limit,
            now=now,
        )

    async def close(self) -> None:
        """Close underlying async and sync queue stores."""
        if self._async_store is not None:
            await self._async_store.aclose()
        if self._sync_store is not None:
            self._sync_store.close()

    async def _claim_entries(self, lane_names: Sequence[str], *, limit: int) -> list[QueueEntry]:
        """Claim up to limit QueueEntry rows across lane_names from the bound store."""
        if self._async_store is not None:
            return await self._async_store.claim(
                lane_names,
                limit=limit,
                worker_id=self._config.consumer_name,
                lease_seconds=self._config.visibility_timeout_seconds,
            )
        assert self._sync_store is not None
        return await asyncio.to_thread(
            self._sync_store.claim,
            lane_names,
            limit=limit,
            worker_id=self._config.consumer_name,
            lease_seconds=self._config.visibility_timeout_seconds,
        )


def create_job_store(
    *,
    registry: Any | None = None,
    connection_factory: Callable[[], Any] | None = None,
    repo_user: str | None = None,
    config: Any | None = None,
) -> GOEOracleQueueStore:
    """Create a schema-qualified GOEOracleQueueStore backed by the GOE Oracle repository."""
    resolved_registry, resolved_repo_user = _resolve_registry_and_repo_user(
        registry=registry,
        connection_factory=connection_factory,
        repo_user=repo_user,
        config=config,
    )
    return GOEOracleQueueStore(
        connection_factory=connection_factory,
        registry=resolved_registry,
        repo_user=resolved_repo_user,
    )


def create_async_job_store(
    *,
    registry: Any | None = None,
    connection_factory: Callable[[], Awaitable[Any] | Any] | None = None,
    repo_user: str | None = None,
    config: Any | None = None,
) -> GOEAsyncOracleQueueStore:
    """Create a schema-qualified GOEAsyncOracleQueueStore backed by the GOE Oracle repository."""
    resolved_registry, resolved_repo_user = _resolve_registry_and_repo_user(
        registry=registry,
        connection_factory=connection_factory,
        repo_user=repo_user,
        config=config,
    )
    return GOEAsyncOracleQueueStore(
        connection_factory=connection_factory,
        registry=resolved_registry,
        repo_user=resolved_repo_user,
    )


def _resolve_registry_and_repo_user(
    *,
    registry: Any | None,
    connection_factory: Callable[[], Any] | None,
    repo_user: str | None,
    config: Any | None,
) -> tuple[Any | None, str | None]:
    """Resolve OracleDatabaseRegistry and repository schema name from config or environment."""
    resolved_registry = registry
    resolved_repo_user = repo_user
    if resolved_registry is None and connection_factory is None:
        resolved_config = config
        if resolved_config is None:
            try:
                as_defaults_fn = cast("Callable[..., Any]", OrchestrationConfig.as_defaults)
                resolved_config = as_defaults_fn(do_not_connect=True)
            except Exception:
                resolved_config = None
        if resolved_config is not None:
            resolved_registry = OracleDatabaseRegistry.for_options(resolved_config)
            if resolved_repo_user is None:
                resolved_repo_user = getattr(resolved_config, "ora_repo_user", None)
        else:
            dsn = os.environ.get("ORA_ADM_DSN") or os.environ.get("ORACLE_DSN") or os.environ.get("RDBMS_DSN") or ""
            transport_dsn = os.environ.get("OFFLOAD_TRANSPORT_DSN") or dsn
            resolved_registry = OracleDatabaseRegistry(
                OracleConnectionSettings(
                    dsn=dsn,
                    transport_dsn=transport_dsn,
                    adm_user=os.environ.get("ORA_ADM_USER"),
                    adm_password=os.environ.get("ORA_ADM_PASS"),
                    app_user=os.environ.get("ORA_APP_USER") or os.environ.get("RDBMS_APP_USER"),
                    app_password=os.environ.get("ORA_APP_PASS") or os.environ.get("RDBMS_APP_PASS"),
                    use_wallet=os.environ.get("USE_ORACLE_WALLET", "").lower() in {"1", "true", "yes"},
                    thick_mode=os.environ.get("ORACLEDB_THICK_MODE", "").lower() in {"1", "true", "yes"},
                )
            )
            if resolved_repo_user is None:
                resolved_repo_user = os.environ.get("ORA_REPO_USER", _DEFAULT_REPO_USER)
    return resolved_registry, resolved_repo_user


def _resolve_repo_user(repo_user: str | None) -> str:
    """Validate and return the uppercase Oracle repository schema identifier."""
    candidate = (repo_user or os.environ.get("ORA_REPO_USER") or _DEFAULT_REPO_USER).strip()
    return validate_oracle_identifier(candidate or _DEFAULT_REPO_USER)


def _normalize_unique_key(key: str) -> str:
    """Normalize OWNER.TABLE keys via normalize_table_key and other keys via strip().upper()."""
    cleaned = key.strip()
    if "." in cleaned:
        return normalize_table_key(cleaned)
    return cleaned.upper()


def _ensure_utc(value: datetime | None) -> datetime:
    """Return value in UTC or the current UTC timestamp when None."""
    if value is None:
        return datetime.now(UTC)
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _dt_to_ms(value: datetime | None) -> int:
    """Convert a UTC datetime (or current time when None) into epoch milliseconds."""
    return int(_ensure_utc(value).timestamp() * 1000)


def _ms_to_dt(value: Any, *, zero_as_none: bool = False) -> datetime | None:
    """Convert epoch milliseconds or datetime into a UTC datetime."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return _ensure_utc(value)
    ms = int(value)
    if zero_as_none and ms <= 0:
        return None
    return datetime.fromtimestamp(ms / 1000.0, tz=UTC)


def _parse_ts(value: Any) -> datetime | None:
    """Convert an ISO string, datetime, or epoch ms value into a UTC datetime."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return _ensure_utc(value)
    if isinstance(value, (int, float)):
        return _ms_to_dt(value)
    return _ensure_utc(datetime.fromisoformat(str(value)))


def _read_lob_or_str(value: Any) -> str | None:
    """Read an Oracle CLOB/LOB or string value into a Python str."""
    if value is None:
        return None
    if hasattr(value, "read") and callable(value.read):
        raw = value.read()
        if isinstance(raw, (bytes, bytearray, memoryview)):
            return bytes(raw).decode("utf-8")
        return str(raw)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).decode("utf-8")
    return str(value)


def _read_blob_bytes(value: Any) -> bytes | None:
    """Read an Oracle BLOB/LOB, bytes, or string value into raw bytes."""
    if value is None:
        return None
    if hasattr(value, "read") and callable(value.read):
        raw = value.read()
        if isinstance(raw, (bytes, bytearray, memoryview)):
            return bytes(raw)
        return str(raw).encode("utf-8")
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value)
    return str(value).encode("utf-8")


def _parse_headers(value: Any) -> dict[str, str]:
    """Decode JSON CLOB headers into a string-keyed dictionary."""
    text = _read_lob_or_str(value)
    if not text:
        return {}
    decoded = decode_json(text)
    if not isinstance(decoded, Mapping):
        return {}
    return {str(k): str(v) for k, v in decoded.items()}


def _job_state_to_db_status(state: JobState) -> str:
    """Map an API JobState enum value onto its GOE_QUEUE_JOBS.STATUS database value."""
    mapping = {
        JobState.PENDING: "ready",
        JobState.CLAIMED: "claimed",
        JobState.RUNNING: "claimed",
        JobState.SUCCEEDED: "completed",
        JobState.FAILED: "failed",
        JobState.CANCELLED: "cancelled",
        JobState.DEAD_LETTER: "dead_letter",
    }
    return mapping[state]


def _db_status_to_job_state(raw_status: str) -> JobState:
    """Project a GOE_QUEUE_JOBS.STATUS database value onto the API JobState enum."""
    normalized = raw_status.strip().lower()
    mapping = {
        "ready": JobState.PENDING,
        "pending": JobState.PENDING,
        "claimed": JobState.RUNNING,
        "running": JobState.RUNNING,
        "completed": JobState.SUCCEEDED,
        "succeeded": JobState.SUCCEEDED,
        "failed": JobState.FAILED,
        "cancelled": JobState.CANCELLED,
        "dead_letter": JobState.DEAD_LETTER,
        "expired": JobState.DEAD_LETTER,
    }
    return mapping.get(normalized, JobState.PENDING)


def _next_claim_attempt(current_status: str, current_attempt: int) -> int:
    """Compute ATTEMPT when claiming a ready or expired claimed row without burning retries after release_job."""
    if current_status.strip().lower() == "claimed":
        return current_attempt + 1
    return 1 if current_attempt < 1 else current_attempt


def _configure_claim_cursor(cursor: Any, limit: int) -> None:
    """Set bounded arraysize, prefetchrows, and fetch_lobs=False on a claim cursor."""
    bounded = max(1, int(limit))
    if hasattr(cursor, "arraysize"):
        cursor.arraysize = bounded
    if hasattr(cursor, "prefetchrows"):
        cursor.prefetchrows = bounded
    if hasattr(cursor, "fetch_lobs"):
        cursor.fetch_lobs = False


def _extract_out_int(raw_val: Any) -> int:
    """Coerce an Oracle OUT bind scalar or single-element sequence into an integer."""
    if raw_val is None:
        return 0
    if isinstance(raw_val, (list, tuple)):
        if not raw_val or raw_val[0] is None:
            return 0
        return int(raw_val[0])
    return int(raw_val)


def _execute_returning_cancel_flag(cursor: Any, sql: str, binds: dict[str, Any]) -> tuple[bool, bool]:
    """Execute UPDATE ... RETURNING CANCEL_REQUESTED INTO :out_cancel_requested in one sync round trip."""
    if hasattr(cursor, "var") and callable(cursor.var):
        out_var = cursor.var(int)
        cursor.execute(sql, {**binds, "out_cancel_requested": out_var})
        renewed = bool(cursor.rowcount >= 1)
        if not renewed:
            return False, False
        return True, bool(_extract_out_int(out_var.getvalue()))
    cursor.execute(sql, binds, out_binds={"out_cancel_requested": "INTEGER"})
    renewed = bool(cursor.rowcount >= 1)
    if not renewed:
        return False, False
    out_payload = getattr(cursor, "out_binds", None)
    return True, _extract_cancel_from_out_binds(out_payload)


async def _execute_returning_cancel_flag_async(cursor: Any, sql: str, binds: dict[str, Any]) -> tuple[bool, bool]:
    """Execute UPDATE ... RETURNING CANCEL_REQUESTED INTO :out_cancel_requested in one async round trip."""
    if hasattr(cursor, "var") and callable(cursor.var):
        out_var = cursor.var(int)
        await _maybe_await(cursor.execute(sql, {**binds, "out_cancel_requested": out_var}))
        renewed = bool(cursor.rowcount >= 1)
        if not renewed:
            return False, False
        return True, bool(_extract_out_int(out_var.getvalue()))
    await _maybe_await(cursor.execute(sql, binds, out_binds={"out_cancel_requested": "INTEGER"}))
    renewed = bool(cursor.rowcount >= 1)
    if not renewed:
        return False, False
    out_payload = getattr(cursor, "out_binds", None)
    return True, _extract_cancel_from_out_binds(out_payload)


def _extract_cancel_from_out_binds(out_payload: Any) -> bool:
    """Extract the CANCEL_REQUESTED integer flag from a cursor out_binds mapping or sequence."""
    if isinstance(out_payload, Mapping):
        for candidate in ("out_cancel_requested", "OUT_CANCEL_REQUESTED", ":out_cancel_requested"):
            if candidate in out_payload:
                return bool(_extract_out_int(out_payload[candidate]))
        if out_payload:
            return bool(_extract_out_int(next(iter(out_payload.values()))))
        return False
    if isinstance(out_payload, Sequence) and not isinstance(out_payload, (str, bytes, bytearray)) and out_payload:
        return bool(_extract_out_int(out_payload[0]))
    return False


def _resolve_purge_cutoff_ms(
    *,
    before: datetime | None,
    older_than_seconds: float | None,
    now: datetime | None,
) -> int:
    """Resolve the purge cutoff timestamp in epoch milliseconds."""
    if before is not None:
        return _dt_to_ms(before)
    base = _ensure_utc(now)
    if older_than_seconds is not None:
        return _dt_to_ms(base - timedelta(seconds=older_than_seconds))
    return _dt_to_ms(base)


def _build_claim_queues_sql(repo_user: str, queues: Sequence[str], *, now_ms: int) -> tuple[str, dict[str, Any]]:
    """Build schema-qualified SELECT ... FOR UPDATE SKIP LOCKED filtered by queue names."""
    in_clause = ", ".join(f":q{idx}" for idx in range(len(queues)))
    params: dict[str, Any] = {f"q{idx}": q for idx, q in enumerate(queues)}
    params["now_ms"] = now_ms
    sql = (
        f"SELECT {_JOB_SELECT_COLUMNS} "
        f"FROM {repo_user}.GOE_QUEUE_JOBS "
        f"WHERE QUEUE IN ({in_clause}) "
        "AND ("
        "(STATUS = 'ready' AND CANCEL_REQUESTED = 0 AND (SCHEDULED_AT_MS IS NULL OR SCHEDULED_AT_MS <= :now_ms)) "
        "OR (STATUS = 'claimed' AND CANCEL_REQUESTED = 0 AND LEASE_UNTIL_MS > 0 "
        "AND LEASE_UNTIL_MS <= :now_ms AND ATTEMPT < MAX_ATTEMPTS)"
        ") "
        "ORDER BY PRIORITY DESC, CREATED_AT_MS ASC "
        "FOR UPDATE SKIP LOCKED"
    )
    return sql, params


def _build_heartbeat_sql(
    repo_user: str,
    job_ids: Sequence[str],
    *,
    worker_id: str,
    lease_until_ms: int,
    now_ms: int,
) -> tuple[str, dict[str, Any]]:
    """Build schema-qualified UPDATE SQL extending visibility leases for active claimed job IDs."""
    in_clause = ", ".join(f":j{idx}" for idx in range(len(job_ids)))
    params: dict[str, Any] = {f"j{idx}": jid for idx, jid in enumerate(job_ids)}
    params["worker_id"] = worker_id
    params["lease_until_ms"] = lease_until_ms
    params["now_ms"] = now_ms
    sql = (
        f"UPDATE {repo_user}.GOE_QUEUE_JOBS "
        "SET LEASE_UNTIL_MS = :lease_until_ms, HEARTBEAT_AT_MS = :now_ms, UPDATED_AT_MS = :now_ms "
        f"WHERE WORKER_ID = :worker_id AND STATUS = 'claimed' AND JOB_ID IN ({in_clause})"
    )
    return sql, params


def _build_touch_heartbeats_sql(
    repo_user: str,
    job_ids: Sequence[str],
    *,
    now_ms: int,
    heartbeat_at_ms: int | None,
) -> tuple[str, dict[str, Any]]:
    """Build schema-qualified UPDATE SQL setting or clearing HEARTBEAT_AT_MS across job IDs."""
    in_clause = ", ".join(f":j{idx}" for idx in range(len(job_ids)))
    params: dict[str, Any] = {f"j{idx}": jid for idx, jid in enumerate(job_ids)}
    params["now_ms"] = now_ms
    if heartbeat_at_ms is not None:
        params["heartbeat_at_ms"] = heartbeat_at_ms
        sql = (
            f"UPDATE {repo_user}.GOE_QUEUE_JOBS "
            "SET HEARTBEAT_AT_MS = :heartbeat_at_ms, UPDATED_AT_MS = :now_ms "
            f"WHERE STATUS = 'claimed' AND JOB_ID IN ({in_clause})"
        )
    else:
        sql = (
            f"UPDATE {repo_user}.GOE_QUEUE_JOBS "
            "SET HEARTBEAT_AT_MS = NULL, UPDATED_AT_MS = :now_ms "
            f"WHERE JOB_ID IN ({in_clause})"
        )
    return sql, params


def _build_next_due_sql(repo_user: str, queues: Sequence[str], *, now_ms: int) -> tuple[str, dict[str, Any]]:
    """Build schema-qualified query returning MIN(SCHEDULED_AT_MS) for delayed ready jobs."""
    in_clause = ", ".join(f":q{idx}" for idx in range(len(queues)))
    params: dict[str, Any] = {f"q{idx}": q for idx, q in enumerate(queues)}
    params["now_ms"] = now_ms
    sql = (
        f"SELECT MIN(SCHEDULED_AT_MS) AS min_sched "
        f"FROM {repo_user}.GOE_QUEUE_JOBS "
        f"WHERE STATUS = 'ready' AND SCHEDULED_AT_MS > :now_ms AND QUEUE IN ({in_clause})"
    )
    return sql, params


def _parse_next_due_row(row: Any, now_ms: int) -> float | None:
    """Convert a MIN(SCHEDULED_AT_MS) query row into remaining delay seconds."""
    if row is None or row[0] is None:
        return None
    return max(0.0, (int(row[0]) - now_ms) / 1000.0)


def _row_to_job_record(
    row: tuple[Any, ...],
    *,
    status_override: str | None = None,
    attempt_override: int | None = None,
    worker_id_override: str | None = None,
    lease_until_ms_override: int | None = None,
    heartbeat_at_ms_override: int | None = None,
    updated_at_ms_override: int | None = None,
) -> JobRecord:
    """Hydrate a JobRecord from a 23-column GOE_QUEUE_JOBS SELECT row."""
    raw_status = status_override if status_override is not None else str(row[8])
    attempt = attempt_override if attempt_override is not None else int(row[6])
    worker_id = (
        worker_id_override if worker_id_override is not None else (str(row[11]) if row[11] is not None else None)
    )
    lease_until_ms = lease_until_ms_override if lease_until_ms_override is not None else int(row[10] or 0)
    heartbeat_at_ms = heartbeat_at_ms_override if heartbeat_at_ms_override is not None else row[17]
    updated_at_ms = updated_at_ms_override if updated_at_ms_override is not None else row[22]
    created_at = _ms_to_dt(row[21])
    updated_at = _ms_to_dt(updated_at_ms)
    assert created_at is not None
    assert updated_at is not None
    payload_text = _read_lob_or_str(row[5]) or "{}"
    error_text = _read_lob_or_str(row[19]) or _read_lob_or_str(row[13])
    is_claimed = raw_status.strip().lower() == "claimed"
    heartbeat_dt = _ms_to_dt(heartbeat_at_ms, zero_as_none=True)
    return JobRecord(
        job_id=str(row[0]),
        execution_id=str(row[1]),
        table_key=str(row[4]) if row[4] is not None else "",
        status=_db_status_to_job_state(raw_status),
        payload_json=payload_text,
        attempt=attempt,
        max_attempts=int(row[7]),
        worker_id=worker_id,
        claimed_at=heartbeat_dt if is_claimed else None,
        lease_expires_at=_ms_to_dt(lease_until_ms, zero_as_none=True),
        started_at=heartbeat_dt if is_claimed else None,
        finished_at=_ms_to_dt(row[16], zero_as_none=True),
        error_message=error_text,
        cancel_requested=bool(int(row[20])) if row[20] is not None else False,
        created_at=created_at,
        updated_at=updated_at,
    )


def _row_to_queue_entry(
    row: tuple[Any, ...],
    *,
    attempt_override: int | None = None,
    lease_until_ms_override: int | None = None,
    worker_id_override: str | None = None,
    heartbeat_at_ms_override: int | None = None,
) -> QueueEntry:
    """Hydrate a Vertebra QueueEntry from a 23-column GOE_QUEUE_JOBS SELECT row."""
    payload_bytes = _read_blob_bytes(row[5])
    if payload_bytes is None:
        payload_bytes = b""
    headers = _parse_headers(row[12])
    if row[1] is not None and "execution_id" not in headers:
        headers["execution_id"] = str(row[1])
    if row[4] is not None and "table_key" not in headers:
        headers["table_key"] = str(row[4])
    error_text = _read_lob_or_str(row[19]) or _read_lob_or_str(row[13])
    worker_id = (
        worker_id_override if worker_id_override is not None else (str(row[11]) if row[11] is not None else None)
    )
    heartbeat_raw = heartbeat_at_ms_override if heartbeat_at_ms_override is not None else row[17]
    return QueueEntry(
        job_id=str(row[0]),
        queue=str(row[2]),
        task_name=str(row[3]),
        payload=payload_bytes,
        attempt=attempt_override if attempt_override is not None else int(row[6]),
        max_attempts=int(row[7]),
        lease_until_ms=lease_until_ms_override if lease_until_ms_override is not None else int(row[10] or 0),
        scheduled_at_ms=int(row[9]) if row[9] is not None else None,
        headers=headers,
        priority=int(row[14] or 0),
        expires_at_ms=int(row[15]) if row[15] is not None else None,
        completed_at_ms=int(row[16]) if row[16] is not None else None,
        worker_id=worker_id,
        heartbeat_at_ms=int(heartbeat_raw) if heartbeat_raw is not None else None,
        result=_read_blob_bytes(row[18]),
        error=error_text,
    )


def _row_to_reservation(row: tuple[Any, ...]) -> QueueReservation:
    """Hydrate a QueueReservation from a 4-column GOE_QUEUE_UNIQUE_KEYS SELECT row."""
    return QueueReservation(
        key=str(row[0]),
        job_id=str(row[1] or ""),
        task_name=str(row[2] or ""),
        created_at_ms=int(row[3] or 0),
    )


def _row_to_heartbeat(row: tuple[Any, ...]) -> NodeHeartbeat:
    """Hydrate a NodeHeartbeat from a 7-column GOE_LISTENER_ENDPOINTS SELECT row."""
    updated_at = _parse_ts(row[4])
    expires_at = _parse_ts(row[5])
    assert updated_at is not None
    assert expires_at is not None
    return NodeHeartbeat(
        endpoint_id=str(row[0]),
        listener_group_id=str(row[1]),
        host_url=str(row[2]),
        worker_role=str(row[3]),
        updated_at=updated_at,
        expires_at=expires_at,
        version=str(row[6]),
    )


def _envelope_to_queue_entry(envelope: TaskEnvelope) -> QueueEntry:
    """Convert a Vertebra TaskEnvelope into a QueueEntry carrying GOE execution and table metadata."""
    headers: dict[str, str] = {}
    if envelope.idempotency_key:
        headers["idempotency_key"] = envelope.idempotency_key
    if envelope.traceparent:
        headers["traceparent"] = envelope.traceparent
    raw_exec_id = envelope.kwargs.get("execution_id")
    if isinstance(raw_exec_id, str) and raw_exec_id.strip():
        headers["execution_id"] = raw_exec_id.strip()
    raw_table = envelope.kwargs.get("table_key") or envelope.kwargs.get("owner_table")
    if isinstance(raw_table, str) and "." in raw_table:
        headers["table_key"] = normalize_table_key(raw_table)
    sched_ms = int(envelope.scheduled_at * 1000) if envelope.scheduled_at is not None else None
    return QueueEntry(
        job_id=envelope.task_id,
        queue=envelope.lane,
        task_name=envelope.task_name,
        payload=encode_json_bytes(envelope),
        attempt=envelope.attempt,
        max_attempts=envelope.max_retries,
        scheduled_at_ms=sched_ms,
        headers=headers,
    )


def _entry_to_envelope(
    entry: QueueEntry,
    *,
    receipt_handle: str | None = None,
    attempt_override: int | None = None,
) -> TaskEnvelope:
    """Decode a QueueEntry payload into a TaskEnvelope, falling back to entry metadata on non-envelope payloads."""
    attempt = entry.attempt if attempt_override is None else attempt_override
    try:
        envelope = decode_json(entry.payload, target_type=TaskEnvelope)
        if receipt_handle is not None or attempt_override is not None:
            return msgspec.structs.replace(envelope, attempt=attempt, receipt_handle=receipt_handle)
        return envelope
    except Exception:
        return TaskEnvelope(
            task_id=entry.job_id,
            task_name=entry.task_name,
            lane=cast("TaskLane", entry.queue),
            args=(),
            kwargs={},
            attempt=attempt,
            max_retries=entry.max_attempts,
            receipt_handle=receipt_handle,
        )


def _is_ignored_ddl_error(exc: Exception) -> bool:
    """Return True when an Oracle DDL exception represents an already-applied schema object."""
    text = str(exc).upper()
    return any(code in text for code in _IGNORED_DDL_CODES)


def _is_oracle_unique_violation(exc: Exception) -> bool:
    """Return True when exc represents an Oracle unique constraint violation (ORA-00001)."""
    text = str(exc).upper()
    return "ORA-00001" in text or "GOE_QUEUE_UNIQUE_KEYS_PK" in text or "GOE_QUEUE_JOBS_EXEC_UQ" in text


async def _maybe_await(value: Any) -> Any:
    """Await value when awaitable, otherwise return value directly."""
    if inspect.isawaitable(value):
        return await value
    return value


def _check_protocol_conformance(
    sync_store: GOEOracleQueueStore,
    async_store: GOEAsyncOracleQueueStore,
    backend: GOEQueueBackend,
) -> tuple[SyncQueueStore, JobStoreProtocol, AsyncQueueStore, QueueBackend]:
    """Static protocol conformance witness verified by strict mypy."""
    return sync_store, sync_store, async_store, backend
