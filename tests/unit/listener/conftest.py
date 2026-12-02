# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Shared unit test doubles for the GOE Listener schema-qualified Oracle queue stores."""

from __future__ import annotations

import copy
import threading
from collections.abc import Iterator
from datetime import datetime
from typing import Any

import pytest

from goe.listener.jobs.store import GOEAsyncOracleQueueStore, GOEOracleQueueStore
from goe.serializers import decode_json
from goe.util.module_loader import import_optional

__all__ = (
    "FakeAsyncOracleConnection",
    "FakeAsyncOracleCursor",
    "FakeOracleConnection",
    "FakeOracleCursor",
    "FakeOutBindVar",
    "make_fake_async_oracle_job_store",
    "make_fake_oracle_job_store",
    "make_fake_oracle_state",
)


class FakeOutBindVar:
    """In-memory stand-in for an Oracle RETURNING ... INTO OUT bind variable."""

    def __init__(self, type_code: Any = int) -> None:
        self.type_code = type_code
        self._value: Any = None

    def setvalue(self, pos: int, value: Any) -> None:
        """Store an output bind scalar at pos."""
        del pos
        self._value = value

    def getvalue(self, pos: int = 0) -> Any:
        """Return the stored output bind scalar."""
        del pos
        return self._value


class FakeOracleCursor:
    """In-memory stateful fake Oracle cursor implementing the GOE_QUEUE_* job_queue.sql queries."""

    def __init__(self, state: dict[str, Any]) -> None:
        self._state = state
        self.rowcount = 0
        self.arraysize = 100
        self.prefetchrows = 2
        self.fetch_lobs = True
        self.out_binds: dict[str, Any] | None = None
        self._rows: list[tuple[Any, ...]] = []

    def var(self, type_code: Any, size: int = 0, arraysize: int = 1) -> FakeOutBindVar:
        """Create a FakeOutBindVar for DML RETURNING ... INTO statements."""
        del size, arraysize
        return FakeOutBindVar(type_code)

    def execute(
        self,
        sql: str,
        params: dict[str, Any] | None = None,
        *,
        out_binds: dict[str, str] | None = None,
    ) -> None:
        """Execute a schema-qualified GOE_QUEUE_* SQL statement against in-memory state."""
        del out_binds
        lock: threading.RLock = self._state["lock"]
        with lock:
            self._state["executed"].append((sql, dict(params) if params is not None else None))
            upper_sql = " ".join(sql.upper().split())
            self.rowcount = 0
            self.out_binds = None
            self._rows = []

            if "FROM ALL_TABLES" in upper_sql:
                self._rows = [(3 if self._state.get("tables_exist", True) else 0,)]
                return

            if upper_sql.startswith(("CREATE TABLE ", "CREATE INDEX ", "CREATE UNIQUE INDEX ")):
                self.rowcount = 0
                return

            if "MERGE INTO" in upper_sql and "GOE_QUEUE_UNIQUE_KEYS" in upper_sql:
                assert params is not None
                self._exec_merge_unique_key(params)
                return

            if "FROM" in upper_sql and "GOE_QUEUE_UNIQUE_KEYS" in upper_sql and "LEFT JOIN" in upper_sql:
                assert params is not None
                self._exec_lookup_active_execution(params)
                return

            if "SELECT UNIQUE_KEY, JOB_ID, TASK_NAME, CREATED_AT_MS" in upper_sql:
                assert params is not None
                self._exec_get_reservation(params)
                return

            if "DELETE FROM" in upper_sql and "GOE_QUEUE_UNIQUE_KEYS" in upper_sql:
                self._exec_delete_unique_keys(upper_sql, params)
                return

            if "MERGE INTO" in upper_sql and "GOE_QUEUE_LEASES" in upper_sql:
                assert params is not None
                self._exec_merge_lease(params)
                return

            if "DELETE FROM" in upper_sql and "GOE_QUEUE_LEASES" in upper_sql:
                assert params is not None
                self._exec_delete_lease(params)
                return

            if "INSERT INTO" in upper_sql and "GOE_QUEUE_JOBS" in upper_sql:
                assert params is not None
                self._exec_insert_job(params)
                return

            if "FOR UPDATE SKIP LOCKED" in upper_sql:
                self._state["cursor_settings"].append(
                    {
                        "arraysize": self.arraysize,
                        "prefetchrows": self.prefetchrows,
                        "fetch_lobs": self.fetch_lobs,
                    }
                )
                self._exec_claim_select(upper_sql, params)
                return

            if "RETURNING CANCEL_REQUESTED INTO :OUT_CANCEL_REQUESTED" in upper_sql:
                assert params is not None
                self._exec_renew_lease(params)
                return

            if "SET STATUS = 'READY', WORKER_ID = NULL, LEASE_UNTIL_MS = 0, HEARTBEAT_AT_MS = NULL" in upper_sql:
                assert params is not None
                self._exec_release_job(params)
                return

            if "SET STATUS = 'CLAIMED', ATTEMPT = :NEXT_ATTEMPT" in upper_sql:
                assert params is not None
                self._exec_mark_claimed(params)
                return

            if "SET LEASE_UNTIL_MS = :LEASE_UNTIL_MS, HEARTBEAT_AT_MS = COALESCE" in upper_sql:
                assert params is not None
                self._exec_mark_running(params)
                return

            if "SET STATUS = 'COMPLETED', LEASE_UNTIL_MS = 0" in upper_sql:
                assert params is not None
                self._exec_ack_job(params)
                return

            if "SET STATUS = 'READY', ATTEMPT = ATTEMPT + 1, SCHEDULED_AT_MS = :RETRY_SCHED_MS" in upper_sql:
                assert params is not None
                self._exec_nack_retry(params)
                return

            if "SET STATUS = 'DEAD_LETTER', ERROR = :ERROR" in upper_sql and "WHERE JOB_ID = :JOB_ID" in upper_sql:
                assert params is not None
                self._exec_nack_dead_letter(params)
                return

            if "SET STATUS = :STATUS, LEASE_UNTIL_MS = 0" in upper_sql:
                assert params is not None
                self._exec_mark_terminal(params)
                return

            if "WHERE EXECUTION_ID = :EXECUTION_ID AND STATUS = 'READY'" in upper_sql:
                assert params is not None
                self._exec_cancel_ready_job(params)
                return

            if "SET CANCEL_REQUESTED = 1" in upper_sql and "WHERE EXECUTION_ID = :EXECUTION_ID" in upper_sql:
                assert params is not None
                self._exec_request_cancel_claimed(params)
                return

            if "SET STATUS = 'CANCELLED', CANCEL_REQUESTED = 1" in upper_sql and "WORKER_ID = :WORKER_ID" in upper_sql:
                assert params is not None
                self._exec_mark_cancelled(params)
                return

            if "SET STATUS = 'CANCELLED', CANCEL_REQUESTED = 1" in upper_sql and "WHERE JOB_ID = :JOB_ID" in upper_sql:
                assert params is not None
                self._exec_cancel_or_interrupt_by_id(params)
                return

            if "SET STATUS = 'CANCELLED'" in upper_sql and "AND CANCEL_REQUESTED = 1" in upper_sql:
                assert params is not None
                self._exec_reap_cancelled(params)
                return

            if "SET STATUS = 'READY', ATTEMPT = ATTEMPT + 1" in upper_sql and "ATTEMPT < MAX_ATTEMPTS" in upper_sql:
                assert params is not None
                self._exec_reap_ready(params)
                return

            if "SET STATUS = 'DEAD_LETTER'" in upper_sql and "ATTEMPT >= MAX_ATTEMPTS" in upper_sql:
                assert params is not None
                self._exec_reap_dead_letter(params)
                return

            if "SET SCHEDULED_AT_MS = NULL" in upper_sql:
                assert params is not None
                self._exec_promote_scheduled(params)
                return

            if "SET STATUS = 'EXPIRED'" in upper_sql:
                assert params is not None
                self._exec_expire_overdue(params)
                return

            if "SET WORKER_ID = :WORKER_ID, UPDATED_AT_MS = :NOW_MS" in upper_sql:
                assert params is not None
                self._exec_assign_worker(params)
                return

            if "SET LEASE_UNTIL_MS = :LEASE_UNTIL_MS, HEARTBEAT_AT_MS = :NOW_MS" in upper_sql:
                assert params is not None
                self._exec_batch_heartbeat(params)
                return

            if "SET HEARTBEAT_AT_MS = :HEARTBEAT_AT_MS" in upper_sql:
                assert params is not None
                self._exec_touch_heartbeats(params, clear=False)
                return

            if "SET HEARTBEAT_AT_MS = NULL" in upper_sql:
                assert params is not None
                self._exec_touch_heartbeats(params, clear=True)
                return

            if "DELETE FROM" in upper_sql and "GOE_QUEUE_JOBS" in upper_sql:
                assert params is not None
                self._exec_delete_jobs(upper_sql, params)
                return

            if "SELECT MIN(SCHEDULED_AT_MS)" in upper_sql:
                assert params is not None
                self._exec_next_due(params)
                return

            if "GOE_QUEUE_JOBS" in upper_sql and "STATUS = 'DEAD_LETTER' FOR UPDATE" in upper_sql:
                assert params is not None
                self._exec_select_dead_letter(params)
                return

            if "GOE_QUEUE_JOBS" in upper_sql and "LEFT JOIN" in upper_sql and "GOE_QUEUE_UNIQUE_KEYS" in upper_sql:
                assert params is not None
                self._exec_get_entry_by_key(params)
                return

            if "GOE_QUEUE_JOBS" in upper_sql and "WHERE EXECUTION_ID = :EXECUTION_ID" in upper_sql:
                assert params is not None
                self._rows = [
                    _job_dict_to_row(r)
                    for r in self._state["jobs"].values()
                    if r["execution_id"] == params["execution_id"]
                ]
                return

            if "GOE_QUEUE_JOBS" in upper_sql and "WHERE JOB_ID = :JOB_ID" in upper_sql:
                assert params is not None
                job = self._state["jobs"].get(params["job_id"])
                self._rows = [_job_dict_to_row(job)] if job is not None else []
                return

            if "GOE_QUEUE_JOBS" in upper_sql and "WHERE TABLE_KEY = :TABLE_KEY" in upper_sql:
                assert params is not None
                self._rows = [
                    _job_dict_to_row(r)
                    for r in self._state["jobs"].values()
                    if r["table_key"] == params["table_key"] and r["status"] in ("ready", "claimed")
                ]
                return

            if "GOE_QUEUE_JOBS" in upper_sql and "(:QUEUE IS NULL OR QUEUE = :QUEUE)" in upper_sql:
                assert params is not None
                self._exec_list_entries(params)
                return

            if "GOE_QUEUE_JOBS" in upper_sql and "(:STATUS IS NULL OR STATUS = :STATUS)" in upper_sql:
                assert params is not None
                self._exec_list_jobs(params)
                return

            if "MERGE INTO" in upper_sql and "GOE_LISTENER_ENDPOINTS" in upper_sql:
                assert params is not None
                self._state["heartbeats"][params["endpoint_id"]] = (
                    params["endpoint_id"],
                    params["listener_group_id"],
                    params["host_url"],
                    params["worker_role"],
                    params["updated_at"],
                    params["expires_at"],
                    params["version"],
                )
                self.rowcount = 1
                return

            if "GOE_LISTENER_ENDPOINTS" in upper_sql and "WHERE EXPIRES_AT > :NOW" in upper_sql:
                assert params is not None
                now: datetime = params["now"]
                hb_rows = [row for row in self._state["heartbeats"].values() if row[5] > now]
                hb_rows.sort(key=lambda row: str(row[0]))
                self._rows = hb_rows
                return

    def fetchmany(self, size: int = 1) -> list[tuple[Any, ...]]:
        """Return at most size rows and record the requested limit."""
        self._state["fetchmany_limits"].append(size)
        batch = self._rows[:size]
        self._rows = self._rows[size:]
        return batch

    def fetchone(self) -> tuple[Any, ...] | None:
        """Return the first row if available."""
        return self._rows.pop(0) if self._rows else None

    def fetchall(self) -> list[tuple[Any, ...]]:
        """Return all remaining rows."""
        rows = list(self._rows)
        self._rows = []
        return rows

    def close(self) -> None:
        """No-op cursor close."""

    def _exec_merge_unique_key(self, params: dict[str, Any]) -> None:
        key = str(params["unique_key"])
        now_ms = int(params["now_ms"])
        existing = self._state["unique_keys"].get(key)
        if existing is None:
            self._state["unique_keys"][key] = {
                "unique_key": key,
                "expires_at_ms": params.get("expires_at_ms"),
                "job_id": params.get("job_id"),
                "task_name": params.get("task_name"),
                "created_at_ms": params.get("created_at_ms", now_ms),
            }
            self.rowcount = 1
            return
        exp = existing.get("expires_at_ms")
        if exp is not None and int(exp) <= now_ms:
            existing["expires_at_ms"] = params.get("expires_at_ms")
            if "job_id" in params:
                existing["job_id"] = params.get("job_id")
            if "task_name" in params:
                existing["task_name"] = params.get("task_name")
            if "created_at_ms" in params:
                existing["created_at_ms"] = params.get("created_at_ms")
            self.rowcount = 1
            return
        self.rowcount = 0

    def _exec_lookup_active_execution(self, params: dict[str, Any]) -> None:
        key = str(params["unique_key"])
        now_ms = int(params["now_ms"])
        rec = self._state["unique_keys"].get(key)
        if rec is None:
            return
        exp = rec.get("expires_at_ms")
        if exp is not None and int(exp) <= now_ms:
            return
        job_id = rec.get("job_id")
        job = self._state["jobs"].get(job_id) if job_id is not None else None
        self._rows = [(job["execution_id"] if job is not None else None,)]

    def _exec_get_reservation(self, params: dict[str, Any]) -> None:
        key = str(params["unique_key"])
        now_ms = int(params["now_ms"])
        rec = self._state["unique_keys"].get(key)
        if rec is None:
            return
        exp = rec.get("expires_at_ms")
        if exp is not None and int(exp) <= now_ms:
            return
        self._rows = [(rec["unique_key"], rec.get("job_id"), rec.get("task_name"), rec.get("created_at_ms"))]

    def _exec_delete_unique_keys(self, upper_sql: str, params: dict[str, Any] | None) -> None:
        if "WHERE JOB_ID IN" in upper_sql:
            terminal_ids = {
                jid
                for jid, job in self._state["jobs"].items()
                if job["status"] in ("completed", "failed", "cancelled", "dead_letter", "expired")
            }
            to_delete = [k for k, v in self._state["unique_keys"].items() if v.get("job_id") in terminal_ids]
            for k in to_delete:
                self._state["unique_keys"].pop(k, None)
                self.rowcount += 1
            return
        assert params is not None
        if "WHERE EXPIRES_AT_MS IS NOT NULL" in upper_sql:
            before_ms = int(params["before_ms"])
            to_delete = [
                k
                for k, v in self._state["unique_keys"].items()
                if v.get("expires_at_ms") is not None and int(v["expires_at_ms"]) <= before_ms
            ]
            for k in to_delete:
                self._state["unique_keys"].pop(k, None)
                self.rowcount += 1
            return
        if "WHERE JOB_ID = :JOB_ID" in upper_sql:
            job_id = str(params["job_id"])
            to_delete = [k for k, v in self._state["unique_keys"].items() if v.get("job_id") == job_id]
            for k in to_delete:
                self._state["unique_keys"].pop(k, None)
                self.rowcount += 1
            return
        key = str(params["unique_key"])
        expected_job_id = params.get("expected_job_id")
        existing = self._state["unique_keys"].get(key)
        if existing is None:
            return
        if expected_job_id is not None and existing.get("job_id") != expected_job_id:
            return
        self._state["unique_keys"].pop(key, None)
        self.rowcount = 1

    def _exec_merge_lease(self, params: dict[str, Any]) -> None:
        lease_key = str(params["lease_key"])
        owner_id = str(params["owner_id"])
        expires_at_ms = int(params["expires_at_ms"])
        now_ms = int(params["now_ms"])
        existing = self._state["leases"].get(lease_key)
        if existing is None or int(existing["expires_at_ms"]) <= now_ms or existing["owner_id"] == owner_id:
            self._state["leases"][lease_key] = {
                "lease_key": lease_key,
                "owner_id": owner_id,
                "expires_at_ms": expires_at_ms,
            }
            self.rowcount = 1
            return
        self.rowcount = 0

    def _exec_delete_lease(self, params: dict[str, Any]) -> None:
        lease_key = str(params["lease_key"])
        owner_id = str(params["owner_id"])
        existing = self._state["leases"].get(lease_key)
        if existing is not None and existing["owner_id"] == owner_id:
            self._state["leases"].pop(lease_key, None)
            self.rowcount = 1

    def _exec_insert_job(self, params: dict[str, Any]) -> None:
        exec_id = str(params["execution_id"])
        for existing in self._state["jobs"].values():
            if existing["execution_id"] == exec_id:
                raise RuntimeError("ORA-00001: unique constraint (GOE_REPO.GOE_QUEUE_JOBS_EXEC_UQ) violated")
        self._state["jobs"][params["job_id"]] = {
            "job_id": params["job_id"],
            "execution_id": exec_id,
            "queue": params["queue"],
            "task_name": params["task_name"],
            "table_key": params["table_key"],
            "payload": params["payload"],
            "attempt": int(params["attempt"]),
            "max_attempts": int(params["max_attempts"]),
            "status": str(params["status"]),
            "scheduled_at_ms": params["scheduled_at_ms"],
            "lease_until_ms": int(params["lease_until_ms"] or 0),
            "worker_id": params["worker_id"],
            "headers": params["headers"],
            "last_error": params["last_error"],
            "priority": int(params["priority"] or 0),
            "expires_at_ms": params["expires_at_ms"],
            "completed_at_ms": params["completed_at_ms"],
            "heartbeat_at_ms": params["heartbeat_at_ms"],
            "result": params["result"],
            "error": params["error"],
            "cancel_requested": int(params["cancel_requested"] or 0),
            "created_at_ms": int(params["created_at_ms"]),
            "updated_at_ms": int(params["updated_at_ms"]),
        }
        self.rowcount = 1

    def _exec_claim_select(self, upper_sql: str, params: dict[str, Any] | None) -> None:
        if self._state.get("pending_rows"):
            self._rows = list(self._state["pending_rows"])
            return
        now_ms = int(params["now_ms"]) if params is not None and "now_ms" in params else 0
        allowed_queues: set[str] | None = None
        if params is not None and "QUEUE IN" in upper_sql:
            allowed_queues = {str(v) for k, v in params.items() if k.startswith("q")}
        candidates: list[dict[str, Any]] = []
        for job in self._state["jobs"].values():
            if allowed_queues is not None and job["queue"] not in allowed_queues:
                continue
            if int(job["cancel_requested"]) != 0:
                continue
            is_ready = job["status"] == "ready" and (
                job["scheduled_at_ms"] is None or int(job["scheduled_at_ms"]) <= now_ms
            )
            is_expired_claim = (
                "OR (STATUS = 'CLAIMED'" in upper_sql
                and job["status"] == "claimed"
                and int(job["lease_until_ms"] or 0) > 0
                and int(job["lease_until_ms"]) <= now_ms
                and int(job["attempt"]) < int(job["max_attempts"])
            )
            if is_ready or is_expired_claim:
                candidates.append(job)
        candidates.sort(key=lambda r: (-int(r["priority"]), int(r["created_at_ms"])))
        self._rows = [_job_dict_to_row(r) for r in candidates]

    def _exec_mark_claimed(self, params: dict[str, Any]) -> None:
        job = self._state["jobs"].get(params["job_id"])
        now_ms = int(params["now_ms"])
        if job is not None and (
            job["status"] == "ready"
            or (
                job["status"] == "claimed"
                and int(job["lease_until_ms"] or 0) > 0
                and int(job["lease_until_ms"]) <= now_ms
            )
        ):
            job["status"] = "claimed"
            job["attempt"] = int(params["next_attempt"])
            job["worker_id"] = params["worker_id"]
            job["lease_until_ms"] = int(params["lease_until_ms"])
            job["heartbeat_at_ms"] = now_ms
            job["updated_at_ms"] = now_ms
            self.rowcount = 1
        elif self._state.get("pending_rows"):
            self.rowcount = 1

    def _exec_mark_running(self, params: dict[str, Any]) -> None:
        job = self._state["jobs"].get(params["job_id"])
        if job is not None and job["worker_id"] == params["worker_id"] and job["status"] == "claimed":
            job["lease_until_ms"] = int(params["lease_until_ms"])
            if job["heartbeat_at_ms"] is None:
                job["heartbeat_at_ms"] = int(params["now_ms"])
            job["updated_at_ms"] = int(params["now_ms"])
            self.rowcount = 1

    def _exec_renew_lease(self, params: dict[str, Any]) -> None:
        job = self._state["jobs"].get(params["job_id"])
        if job is not None and job["worker_id"] == params["worker_id"] and job["status"] == "claimed":
            job["lease_until_ms"] = int(params["lease_until_ms"])
            job["heartbeat_at_ms"] = int(params["now_ms"])
            job["updated_at_ms"] = int(params["now_ms"])
            out_var = params.get("out_cancel_requested")
            cancel_val = int(job["cancel_requested"])
            if isinstance(out_var, FakeOutBindVar):
                out_var.setvalue(0, cancel_val)
            self.out_binds = {"out_cancel_requested": cancel_val}
            self.rowcount = 1

    def _exec_release_job(self, params: dict[str, Any]) -> None:
        job = self._state["jobs"].get(params["job_id"])
        expected_worker = params.get("worker_id")
        if (
            job is not None
            and job["status"] == "claimed"
            and (expected_worker is None or job["worker_id"] == expected_worker)
        ):
            job["status"] = "ready"
            job["worker_id"] = None
            job["lease_until_ms"] = 0
            job["heartbeat_at_ms"] = None
            job["updated_at_ms"] = int(params["now_ms"])
            self.rowcount = 1

    def _exec_ack_job(self, params: dict[str, Any]) -> None:
        job = self._state["jobs"].get(params["job_id"])
        expected_worker = params.get("worker_id")
        if (
            job is not None
            and job["status"] == "claimed"
            and int(job["attempt"]) == int(params["attempt"])
            and (expected_worker is None or job["worker_id"] == expected_worker)
        ):
            job["status"] = "completed"
            job["lease_until_ms"] = 0
            job["worker_id"] = None
            job["completed_at_ms"] = int(params["now_ms"])
            job["updated_at_ms"] = int(params["now_ms"])
            self.rowcount = 1

    def _exec_nack_retry(self, params: dict[str, Any]) -> None:
        job = self._state["jobs"].get(params["job_id"])
        expected_worker = params.get("worker_id")
        if (
            job is not None
            and job["status"] == "claimed"
            and int(job["attempt"]) == int(params["attempt"])
            and (expected_worker is None or job["worker_id"] == expected_worker)
        ):
            job["status"] = "ready"
            job["attempt"] = int(job["attempt"]) + 1
            job["scheduled_at_ms"] = int(params["retry_sched_ms"])
            job["error"] = params["error"]
            job["last_error"] = params["error"]
            job["lease_until_ms"] = 0
            job["worker_id"] = None
            job["updated_at_ms"] = int(params["now_ms"])
            self.rowcount = 1

    def _exec_nack_dead_letter(self, params: dict[str, Any]) -> None:
        job = self._state["jobs"].get(params["job_id"])
        expected_worker = params.get("worker_id")
        if (
            job is not None
            and job["status"] == "claimed"
            and int(job["attempt"]) == int(params["attempt"])
            and (expected_worker is None or job["worker_id"] == expected_worker)
        ):
            job["status"] = "dead_letter"
            job["error"] = params["error"]
            job["last_error"] = params["error"]
            job["lease_until_ms"] = 0
            job["worker_id"] = None
            job["completed_at_ms"] = int(params["now_ms"])
            job["updated_at_ms"] = int(params["now_ms"])
            self.rowcount = 1

    def _exec_mark_terminal(self, params: dict[str, Any]) -> None:
        job = self._state["jobs"].get(params["job_id"])
        if job is not None and job["worker_id"] == params["worker_id"] and job["status"] == "claimed":
            job["status"] = str(params["status"])
            job["lease_until_ms"] = 0
            job["worker_id"] = None
            job["completed_at_ms"] = int(params["completed_at_ms"])
            job["error"] = params["error_message"]
            job["last_error"] = params["error_message"]
            job["updated_at_ms"] = int(params["updated_at_ms"])
            self.rowcount = 1

    def _exec_cancel_ready_job(self, params: dict[str, Any]) -> None:
        for job in self._state["jobs"].values():
            if job["execution_id"] == params["execution_id"] and job["status"] == "ready":
                job["status"] = "cancelled"
                job["cancel_requested"] = 1
                job["lease_until_ms"] = 0
                job["worker_id"] = None
                job["completed_at_ms"] = int(params["now_ms"])
                msg = params["error_message"] or job["error"] or "Cancelled by operator"
                job["error"] = msg
                job["last_error"] = msg
                job["updated_at_ms"] = int(params["now_ms"])
                self.rowcount += 1

    def _exec_request_cancel_claimed(self, params: dict[str, Any]) -> None:
        for job in self._state["jobs"].values():
            if job["execution_id"] == params["execution_id"] and job["status"] == "claimed":
                job["cancel_requested"] = 1
                if params["error_message"] is not None:
                    job["error"] = params["error_message"]
                    job["last_error"] = params["error_message"]
                job["updated_at_ms"] = int(params["now_ms"])
                self.rowcount += 1

    def _exec_mark_cancelled(self, params: dict[str, Any]) -> None:
        job = self._state["jobs"].get(params["job_id"])
        if job is not None and job["worker_id"] == params["worker_id"] and job["status"] == "claimed":
            job["status"] = "cancelled"
            job["cancel_requested"] = 1
            job["lease_until_ms"] = 0
            job["worker_id"] = None
            job["completed_at_ms"] = int(params["completed_at_ms"])
            msg = params["error_message"] or job["error"] or "Cancelled by operator"
            job["error"] = msg
            job["last_error"] = msg
            job["updated_at_ms"] = int(params["updated_at_ms"])
            self.rowcount = 1

    def _exec_cancel_or_interrupt_by_id(self, params: dict[str, Any]) -> None:
        job = self._state["jobs"].get(params["job_id"])
        if job is not None and job["status"] in ("ready", "claimed"):
            job["status"] = "cancelled"
            job["cancel_requested"] = 1
            job["lease_until_ms"] = 0
            job["worker_id"] = None
            job["completed_at_ms"] = int(params["now_ms"])
            if params.get("error_message") is not None:
                job["error"] = params["error_message"]
                job["last_error"] = params["error_message"]
            job["updated_at_ms"] = int(params["now_ms"])
            self.rowcount = 1

    def _exec_reap_cancelled(self, params: dict[str, Any]) -> None:
        now_ms = int(params["now_ms"])
        for job in self._state["jobs"].values():
            if (
                job["status"] == "claimed"
                and int(job["cancel_requested"]) == 1
                and int(job["lease_until_ms"] or 0) > 0
                and int(job["lease_until_ms"]) <= now_ms
            ):
                job["status"] = "cancelled"
                job["lease_until_ms"] = 0
                job["worker_id"] = None
                job["completed_at_ms"] = now_ms
                job["error"] = job["error"] or "Job cancelled after lease expiration"
                job["last_error"] = job["last_error"] or "Job cancelled after lease expiration"
                job["updated_at_ms"] = now_ms
                self.rowcount += 1

    def _exec_reap_ready(self, params: dict[str, Any]) -> None:
        now_ms = int(params["now_ms"])
        for job in self._state["jobs"].values():
            if (
                job["status"] == "claimed"
                and int(job["cancel_requested"]) == 0
                and int(job["lease_until_ms"] or 0) > 0
                and int(job["lease_until_ms"]) <= now_ms
                and int(job["attempt"]) < int(job["max_attempts"])
            ):
                job["status"] = "ready"
                job["attempt"] = int(job["attempt"]) + 1
                job["worker_id"] = None
                job["lease_until_ms"] = 0
                job["heartbeat_at_ms"] = None
                job["updated_at_ms"] = now_ms
                self.rowcount += 1

    def _exec_reap_dead_letter(self, params: dict[str, Any]) -> None:
        now_ms = int(params["now_ms"])
        for job in self._state["jobs"].values():
            if (
                job["status"] == "claimed"
                and int(job["cancel_requested"]) == 0
                and int(job["lease_until_ms"] or 0) > 0
                and int(job["lease_until_ms"]) <= now_ms
                and int(job["attempt"]) >= int(job["max_attempts"])
            ):
                job["status"] = "dead_letter"
                job["lease_until_ms"] = 0
                job["worker_id"] = None
                job["completed_at_ms"] = now_ms
                job["error"] = job["error"] or "Job lease expired and max_attempts exhausted"
                job["last_error"] = job["last_error"] or "Job lease expired and max_attempts exhausted"
                job["updated_at_ms"] = now_ms
                self.rowcount += 1

    def _exec_promote_scheduled(self, params: dict[str, Any]) -> None:
        now_ms = int(params["now_ms"])
        limit = int(params["limit"])
        for job in self._state["jobs"].values():
            if self.rowcount >= limit:
                break
            if (
                job["status"] == "ready"
                and job["scheduled_at_ms"] is not None
                and int(job["scheduled_at_ms"]) <= now_ms
            ):
                job["scheduled_at_ms"] = None
                job["updated_at_ms"] = now_ms
                self.rowcount += 1

    def _exec_expire_overdue(self, params: dict[str, Any]) -> None:
        now_ms = int(params["now_ms"])
        limit = int(params["limit"]) if "limit" in params else None
        candidates = [
            job
            for job in self._state["jobs"].values()
            if job["status"] in ("ready", "claimed")
            and job["expires_at_ms"] is not None
            and int(job["expires_at_ms"]) <= now_ms
        ]
        candidates.sort(key=lambda r: int(r["expires_at_ms"]))
        if limit is not None:
            candidates = candidates[:limit]
        for job in candidates:
            job["status"] = "expired"
            job["lease_until_ms"] = 0
            job["worker_id"] = None
            job["completed_at_ms"] = now_ms
            job["updated_at_ms"] = now_ms
            self.rowcount += 1

    def _exec_assign_worker(self, params: dict[str, Any]) -> None:
        job = self._state["jobs"].get(params["job_id"])
        if job is not None and job["status"] == "claimed" and int(job["attempt"]) == int(params["attempt"]):
            job["worker_id"] = params["worker_id"]
            job["updated_at_ms"] = int(params["now_ms"])
            self.rowcount = 1

    def _exec_batch_heartbeat(self, params: dict[str, Any]) -> None:
        job_ids = {str(v) for k, v in params.items() if k.startswith("j")}
        for jid in job_ids:
            job = self._state["jobs"].get(jid)
            if job is not None and job["worker_id"] == params["worker_id"] and job["status"] == "claimed":
                job["lease_until_ms"] = int(params["lease_until_ms"])
                job["heartbeat_at_ms"] = int(params["now_ms"])
                job["updated_at_ms"] = int(params["now_ms"])
                self.rowcount += 1

    def _exec_touch_heartbeats(self, params: dict[str, Any], *, clear: bool) -> None:
        job_ids = {str(v) for k, v in params.items() if k.startswith("j")}
        for jid in job_ids:
            job = self._state["jobs"].get(jid)
            if job is None:
                continue
            if clear:
                job["heartbeat_at_ms"] = None
                job["updated_at_ms"] = int(params["now_ms"])
                self.rowcount += 1
            elif job["status"] == "claimed":
                job["heartbeat_at_ms"] = int(params["heartbeat_at_ms"])
                job["updated_at_ms"] = int(params["now_ms"])
                self.rowcount += 1

    def _exec_delete_jobs(self, upper_sql: str, params: dict[str, Any]) -> None:
        if "STATUS = 'DEAD_LETTER'" in upper_sql and "WHERE JOB_ID = :JOB_ID" in upper_sql:
            job = self._state["jobs"].get(params["job_id"])
            if job is not None and job["status"] == "dead_letter":
                self._state["jobs"].pop(params["job_id"], None)
                self.rowcount = 1
            return
        before_ms = int(params["before_ms"])
        limit = int(params["limit"]) if "limit" in params else None
        candidates = [
            job
            for job in self._state["jobs"].values()
            if job["status"] in ("completed", "failed", "cancelled", "dead_letter", "expired")
            and (
                int(job["completed_at_ms"] if job["completed_at_ms"] is not None else job["updated_at_ms"]) <= before_ms
                or (job["expires_at_ms"] is not None and int(job["expires_at_ms"]) <= before_ms)
            )
        ]
        candidates.sort(
            key=lambda r: int(r["completed_at_ms"] if r["completed_at_ms"] is not None else r["updated_at_ms"])
        )
        if limit is not None:
            candidates = candidates[:limit]
        for job in candidates:
            self._state["jobs"].pop(job["job_id"], None)
            self.rowcount += 1

    def _exec_next_due(self, params: dict[str, Any]) -> None:
        now_ms = int(params["now_ms"])
        queues = {str(v) for k, v in params.items() if k.startswith("q")}
        due_times = [
            int(job["scheduled_at_ms"])
            for job in self._state["jobs"].values()
            if job["status"] == "ready"
            and job["queue"] in queues
            and job["scheduled_at_ms"] is not None
            and int(job["scheduled_at_ms"]) > now_ms
        ]
        self._rows = [(min(due_times) if due_times else None,)]

    def _exec_select_dead_letter(self, params: dict[str, Any]) -> None:
        job = self._state["jobs"].get(params["job_id"])
        if job is not None and job["status"] == "dead_letter":
            self._rows = [_job_dict_to_row(job)]

    def _exec_get_entry_by_key(self, params: dict[str, Any]) -> None:
        key = str(params["unique_key"])
        queue_filter = params.get("queue")
        matched_job_ids = {v.get("job_id") for k, v in self._state["unique_keys"].items() if k == key}
        matches: list[dict[str, Any]] = []
        for job in self._state["jobs"].values():
            if queue_filter is not None and job["queue"] != queue_filter:
                continue
            headers = decode_json(job["headers"]) if job["headers"] else {}
            if (
                job["job_id"] in matched_job_ids
                or job["table_key"] == key
                or (isinstance(headers, dict) and (headers.get("key") == key or headers.get("idempotency_key") == key))
            ):
                matches.append(job)
        matches.sort(key=lambda r: int(r["created_at_ms"]), reverse=True)
        self._rows = [_job_dict_to_row(matches[0])] if matches else []

    def _exec_list_jobs(self, params: dict[str, Any]) -> None:
        status_filter = params.get("status")
        limit = int(params["limit"])
        matches = [r for r in self._state["jobs"].values() if status_filter is None or r["status"] == status_filter]
        matches.sort(key=lambda r: int(r["created_at_ms"]), reverse=True)
        self._rows = [_job_dict_to_row(r) for r in matches[:limit]]

    def _exec_list_entries(self, params: dict[str, Any]) -> None:
        queue_filter = params.get("queue")
        status_filter = params.get("status")
        limit = int(params["limit"])
        matches = [
            r
            for r in self._state["jobs"].values()
            if (queue_filter is None or r["queue"] == queue_filter)
            and (status_filter is None or r["status"] == status_filter)
        ]
        matches.sort(key=lambda r: int(r["created_at_ms"]))
        self._rows = [_job_dict_to_row(r) for r in matches[:limit]]


class FakeOracleConnection:
    """In-memory fake Oracle connection with transactional rollback snapshots."""

    def __init__(self, state: dict[str, Any]) -> None:
        self._state = state
        self._state["connections_opened"] += 1
        self._snapshot = self._take_snapshot()

    def cursor(self) -> FakeOracleCursor:
        """Return a fake synchronous Oracle cursor."""
        return FakeOracleCursor(self._state)

    def commit(self) -> None:
        """Record commit and refresh transaction snapshot."""
        self._state["commits"] += 1
        self._snapshot = self._take_snapshot()

    def rollback(self) -> None:
        """Restore jobs, unique_keys, and leases to the last committed snapshot."""
        self._state["rollbacks"] += 1
        self._state["jobs"].clear()
        self._state["jobs"].update(copy.deepcopy(self._snapshot["jobs"]))
        self._state["unique_keys"].clear()
        self._state["unique_keys"].update(copy.deepcopy(self._snapshot["unique_keys"]))
        self._state["leases"].clear()
        self._state["leases"].update(copy.deepcopy(self._snapshot["leases"]))

    def close(self) -> None:
        """No-op connection close."""

    def _take_snapshot(self) -> dict[str, Any]:
        return {
            "jobs": copy.deepcopy(self._state["jobs"]),
            "unique_keys": copy.deepcopy(self._state["unique_keys"]),
            "leases": copy.deepcopy(self._state["leases"]),
        }


class FakeAsyncOracleCursor:
    """Async wrapper around FakeOracleCursor matching Vertebra AsyncOracleCursor semantics."""

    def __init__(self, inner: FakeOracleCursor) -> None:
        self._inner = inner

    @property
    def rowcount(self) -> int:
        """Return affected row count from the last execute."""
        return self._inner.rowcount

    @property
    def arraysize(self) -> int:
        """Return configured cursor arraysize."""
        return self._inner.arraysize

    @arraysize.setter
    def arraysize(self, value: int) -> None:
        """Configure cursor arraysize."""
        self._inner.arraysize = value

    @property
    def prefetchrows(self) -> int:
        """Return configured cursor prefetchrows."""
        return self._inner.prefetchrows

    @prefetchrows.setter
    def prefetchrows(self, value: int) -> None:
        """Configure cursor prefetchrows."""
        self._inner.prefetchrows = value

    @property
    def fetch_lobs(self) -> bool:
        """Return configured cursor fetch_lobs flag."""
        return self._inner.fetch_lobs

    @fetch_lobs.setter
    def fetch_lobs(self, value: bool) -> None:
        """Configure cursor fetch_lobs flag."""
        self._inner.fetch_lobs = value

    @property
    def out_binds(self) -> dict[str, Any] | None:
        """Return out_binds from the last execute."""
        return self._inner.out_binds

    def var(self, type_code: Any, size: int = 0, arraysize: int = 1) -> FakeOutBindVar:
        """Create a FakeOutBindVar for async DML RETURNING statements."""
        return self._inner.var(type_code, size=size, arraysize=arraysize)

    async def execute(
        self,
        sql: str,
        params: dict[str, Any] | None = None,
        *,
        out_binds: dict[str, str] | None = None,
    ) -> None:
        """Execute SQL asynchronously against the shared in-memory state."""
        self._inner.execute(sql, params, out_binds=out_binds)

    async def fetchmany(self, size: int = 1) -> list[tuple[Any, ...]]:
        """Fetch up to size rows asynchronously."""
        return self._inner.fetchmany(size)

    async def fetchone(self) -> tuple[Any, ...] | None:
        """Fetch one row asynchronously."""
        return self._inner.fetchone()

    async def fetchall(self) -> list[tuple[Any, ...]]:
        """Fetch all remaining rows asynchronously."""
        return self._inner.fetchall()

    async def close(self) -> None:
        """No-op async cursor close."""
        self._inner.close()


class FakeAsyncOracleConnection:
    """Async wrapper around FakeOracleConnection for GOEAsyncOracleQueueStore unit tests."""

    def __init__(self, state: dict[str, Any]) -> None:
        self._inner = FakeOracleConnection(state)

    def cursor(self) -> FakeAsyncOracleCursor:
        """Return an async fake cursor."""
        return FakeAsyncOracleCursor(self._inner.cursor())

    async def commit(self) -> None:
        """Commit transaction asynchronously."""
        self._inner.commit()

    async def rollback(self) -> None:
        """Rollback transaction asynchronously."""
        self._inner.rollback()

    async def close(self) -> None:
        """Close connection asynchronously."""
        self._inner.close()


def make_fake_oracle_state(*, pending_rows: list[tuple[Any, ...]] | None = None) -> dict[str, Any]:
    """Create a thread-safe in-memory state dictionary for FakeOracleConnection."""
    return {
        "lock": threading.RLock(),
        "executed": [],
        "cursor_settings": [],
        "fetchmany_limits": [],
        "pending_rows": list(pending_rows) if pending_rows else [],
        "unique_keys": {},
        "leases": {},
        "jobs": {},
        "heartbeats": {},
        "commits": 0,
        "rollbacks": 0,
        "connections_opened": 0,
        "tables_exist": True,
    }


def make_fake_oracle_job_store(state: dict[str, Any] | None = None) -> GOEOracleQueueStore:
    """Return a GOEOracleQueueStore wired to an in-memory FakeOracleConnection."""
    resolved_state = state if state is not None else make_fake_oracle_state()
    return GOEOracleQueueStore(
        connection_factory=lambda: FakeOracleConnection(resolved_state),
        repo_user="GOE_REPO",
    )


def make_fake_async_oracle_job_store(state: dict[str, Any] | None = None) -> GOEAsyncOracleQueueStore:
    """Return a GOEAsyncOracleQueueStore wired to an in-memory FakeAsyncOracleConnection."""
    resolved_state = state if state is not None else make_fake_oracle_state()
    return GOEAsyncOracleQueueStore(
        connection_factory=lambda: FakeAsyncOracleConnection(resolved_state),
        repo_user="GOE_REPO",
    )


@pytest.fixture(autouse=True)
def _default_fake_oracle_job_store(monkeypatch: pytest.MonkeyPatch) -> Iterator[GOEOracleQueueStore]:
    """Bind goe.listener.app._default_job_store to an in-memory GOEOracleQueueStore when available."""
    store = make_fake_oracle_job_store()
    listener_app = import_optional("goe.listener.app")
    if listener_app is not None and hasattr(listener_app, "_default_job_store"):
        monkeypatch.setattr(listener_app, "_default_job_store", store)
    yield store


def _job_dict_to_row(job: dict[str, Any]) -> tuple[Any, ...]:
    """Serialize an in-memory fake GOE_QUEUE_JOBS dictionary into a 23-column tuple."""
    return (
        job["job_id"],
        job["execution_id"],
        job["queue"],
        job["task_name"],
        job["table_key"],
        job["payload"],
        job["attempt"],
        job["max_attempts"],
        job["status"],
        job["scheduled_at_ms"],
        job["lease_until_ms"],
        job["worker_id"],
        job["headers"],
        job["last_error"],
        job["priority"],
        job["expires_at_ms"],
        job["completed_at_ms"],
        job["heartbeat_at_ms"],
        job["result"],
        job["error"],
        job["cancel_requested"],
        job["created_at_ms"],
        job["updated_at_ms"],
    )
