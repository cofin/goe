# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Vertebra QueueService command task, multi-lane WorkerRunner, and cooperative cancellation for GOE Listener."""

from __future__ import annotations

import asyncio
import contextvars
import inspect
import logging
import socket
import threading
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final, cast
from uuid import uuid4

import msgspec
from vertebra.framework.queues import (
    DeadLetterEntry,
    LaneConfig,
    QueueConfig,
    QueuePlugin,
    QueueService,
    TaskEnvelope,
    TaskLane,
    TaskRetryPolicy,
    WorkerRunner,
    task,
)
from vertebra.server.platform import HealthProbeServer, LameDuckController, ZPagesRegistry

from goe.listener.cache import ListenerCache, ListenerCacheSink, get_listener_cache
from goe.listener.config.application import settings
from goe.listener.jobs.models import (
    JobCancelledError,
    JobRecord,
    JobState,
    NodeHeartbeat,
    normalize_table_key,
)
from goe.listener.jobs.store import (
    DEFAULT_QUEUE_NAME,
    DEFAULT_TASK_NAME,
    GOEAsyncOracleQueueStore,
    GOEOracleQueueStore,
    GOEQueueBackend,
    LeaseRenewalResult,
    create_job_store,
)
from goe.orchestration.execution_id import ExecutionId
from goe.orchestration.orchestration_runner import OrchestrationRunner
from goe.orchestration.sinks import ExecutionEvent, ExecutionSink
from goe.serializers import decode_json, encode_json
from goe.typing import FrozenBaseStruct

if TYPE_CHECKING:
    from vertebra.db.driver.capabilities import QueueEntry
    from vertebra.telemetry.otel import SpanExporter

__all__ = (
    "GOE_COMMAND_TASK_NAME",
    "GOE_QUEUE_STREAM_PREFIX",
    "GOE_WORKER_CONSUMER_GROUP",
    "DurableJobWorker",
    "GOECommandQueueBackend",
    "GOEWorkerRunner",
    "_CooperativeCancelSink",
    "build_queue_config",
    "build_queue_plugin",
    "build_worker_runner",
)

logger = logging.getLogger(__name__)

GOE_COMMAND_TASK_NAME: Final[str] = DEFAULT_TASK_NAME
GOE_WORKER_CONSUMER_GROUP: Final[str] = "goe-workers"
GOE_QUEUE_STREAM_PREFIX: Final[str] = "goe:queue"
_VALID_TASK_LANES: Final[frozenset[str]] = frozenset({"cpu", "io", "agent"})
_CLAIMED_RECORDS_CAPTURE: contextvars.ContextVar[list[JobRecord] | None] = contextvars.ContextVar(
    "goe_claimed_records_capture",
    default=None,
)
_CLAIM_NOW_OVERRIDE: contextvars.ContextVar[datetime | None] = contextvars.ContextVar(
    "goe_claim_now_override",
    default=None,
)


class _WorkerDrainError(Exception):
    """Raised inside a worker thread sink when lame-duck shutdown drain interrupts execution."""


class _CommandFinishedEvent(FrozenBaseStruct, frozen=True):
    """Lifecycle event signaling command completion to ListenerCacheSink."""

    kind: str = "command_finished"
    execution_id: str | None = None
    status: str = "SUCCEEDED"


class _ActiveJobHandle:
    """Mutable synchronization state for a single claimed GOE command job."""

    __slots__ = ("cancel_event", "done_event", "drain_event", "execution_id", "job_id", "worker_id")

    def __init__(self, *, job_id: str, execution_id: str, worker_id: str) -> None:
        self.job_id = job_id
        self.execution_id = execution_id
        self.worker_id = worker_id
        self.cancel_event = threading.Event()
        self.drain_event = threading.Event()
        self.done_event = asyncio.Event()


class GOECommandQueueBackend(GOEQueueBackend):
    """GOEQueueBackend subclass adding default/io lane bridging, active-job tracking, and lame-duck release_job drain."""

    def __init__(
        self,
        store: GOEOracleQueueStore | GOEAsyncOracleQueueStore | None = None,
        *,
        async_store: GOEAsyncOracleQueueStore | None = None,
        sync_store: GOEOracleQueueStore | None = None,
        config: QueueConfig | None = None,
        lame_duck: LameDuckController | None = None,
    ) -> None:
        resolved_config = config or build_queue_config()
        super().__init__(
            store,
            async_store=async_store,
            sync_store=sync_store,
            config=resolved_config,
        )
        self._lame_duck: LameDuckController | None = lame_duck
        self._active_lock = threading.Lock()
        self._active_jobs: dict[str, _ActiveJobHandle] = {}
        self._settled_jobs: set[str] = set()
        self._released_count = 0

    @property
    def lame_duck(self) -> LameDuckController | None:
        """Return the bound LameDuckController, if any."""
        return self._lame_duck

    @property
    def active_job_ids(self) -> frozenset[str]:
        """Return currently tracked active job IDs held by this worker backend."""
        with self._active_lock:
            return frozenset(self._active_jobs)

    @property
    def released_count(self) -> int:
        """Return the cumulative count of claimed jobs returned to ready via release_job."""
        with self._active_lock:
            return self._released_count

    def bind_lame_duck(self, lame_duck: LameDuckController | None) -> None:
        """Bind or replace the LameDuckController observed during claim and drain."""
        self._lame_duck = lame_duck

    async def dequeue(
        self,
        lanes: Sequence[TaskLane],
        *,
        batch_size: int = 1,
        timeout_seconds: float = 0.0,
    ) -> list[TaskEnvelope]:
        """Claim ready jobs across lanes while refusing or releasing claims once lame-duck draining begins."""
        if self._is_draining():
            return []
        lane_names = _expand_claim_queues(lanes)
        entries = await self._claim_entries_with_now(lane_names, limit=batch_size)
        if not entries and timeout_seconds > 0 and not self._is_draining():
            await asyncio.sleep(min(timeout_seconds, self._config.poll_interval_seconds))
            if self._is_draining():
                return []
            entries = await self._claim_entries_with_now(lane_names, limit=batch_size)
        if not entries:
            return []

        if self._is_draining():
            for entry in entries:
                await self.release_job(
                    job_id=entry.job_id,
                    worker_id=entry.worker_id or self._config.consumer_name,
                )
                with self._active_lock:
                    self._settled_jobs.discard(entry.job_id)
            return []

        envelopes: list[TaskEnvelope] = []
        captured = _CLAIMED_RECORDS_CAPTURE.get()
        for entry in entries:
            envelope, record = _entry_to_command_envelope(entry)
            self._register_active_job(
                job_id=entry.job_id,
                execution_id=record.execution_id,
                worker_id=entry.worker_id or self._config.consumer_name,
            )
            if captured is not None:
                captured.append(record)
            envelopes.append(envelope)
        return envelopes

    async def ack(self, envelope: TaskEnvelope) -> None:
        """Acknowledge completion of envelope unless already settled via release_job or mark_job_cancelled."""
        with self._active_lock:
            already_settled = envelope.task_id in self._settled_jobs
            self._settled_jobs.discard(envelope.task_id)
        if already_settled:
            self._forget_active_job(envelope.task_id)
            return
        try:
            await super().ack(envelope)
        finally:
            self._forget_active_job(envelope.task_id)

    async def nack(
        self,
        envelope: TaskEnvelope,
        *,
        error: Exception | str,
        delay_seconds: float | None = None,
        send_to_dlq: bool = False,
    ) -> DeadLetterEntry | None:
        """Handle task failure while releasing drained jobs and preserving already-settled or cancelled jobs."""
        if isinstance(error, _WorkerDrainError):
            await self.release_job(job_id=envelope.task_id, worker_id=self._config.consumer_name)
            with self._active_lock:
                self._settled_jobs.discard(envelope.task_id)
            self._forget_active_job(envelope.task_id)
            return None
        if isinstance(error, JobCancelledError):
            with self._active_lock:
                self._settled_jobs.discard(envelope.task_id)
            self._forget_active_job(envelope.task_id)
            return None
        with self._active_lock:
            already_settled = envelope.task_id in self._settled_jobs
            self._settled_jobs.discard(envelope.task_id)
        if already_settled:
            self._forget_active_job(envelope.task_id)
            return None
        try:
            return await super().nack(
                envelope,
                error=error,
                delay_seconds=delay_seconds,
                send_to_dlq=send_to_dlq,
            )
        finally:
            self._forget_active_job(envelope.task_id)

    async def release_job(
        self,
        *,
        job_id: str,
        worker_id: str | None = None,
        now: datetime | None = None,
    ) -> bool:
        """Return an active claimed job to ready without incrementing ATTEMPT and mark it settled."""
        released = await super().release_job(job_id=job_id, worker_id=worker_id, now=now)
        with self._active_lock:
            if released:
                self._released_count += 1
                self._settled_jobs.add(job_id)
            elif job_id in self._active_jobs:
                self._settled_jobs.add(job_id)
        return released

    async def release_active_jobs(self, *, signal_drain: bool = True) -> int:
        """Release all currently tracked claimed jobs back to ready without burning attempts."""
        with self._active_lock:
            handles = list(self._active_jobs.values())
        released_count = 0
        for handle in handles:
            if signal_drain:
                handle.drain_event.set()
                handle.done_event.set()
            if await self.release_job(job_id=handle.job_id, worker_id=handle.worker_id):
                released_count += 1
            self._forget_active_job(handle.job_id)
        return released_count

    async def mark_job_cancelled(
        self,
        *,
        job_id: str,
        worker_id: str,
        reason: str | None = None,
    ) -> bool:
        """Transition a worker-owned claimed job to CANCELLED and clear its GOE_QUEUE_UNIQUE_KEYS entry."""
        resolved_reason = reason or "Cancelled by operator"
        try:
            if self._async_store is not None:
                return await self._async_store.mark_cancelled(
                    job_id=job_id,
                    worker_id=worker_id,
                    reason=resolved_reason,
                )
            assert self._sync_store is not None
            return await asyncio.to_thread(
                self._sync_store.mark_cancelled,
                job_id=job_id,
                worker_id=worker_id,
                reason=resolved_reason,
            )
        finally:
            with self._active_lock:
                self._settled_jobs.add(job_id)
            self._forget_active_job(job_id)

    async def close(self) -> None:
        """Release any remaining active claimed jobs back to ready before closing underlying stores."""
        await self.release_active_jobs(signal_drain=True)
        await super().close()

    def _is_draining(self) -> bool:
        """Return True when the bound LameDuckController has entered lame-duck drain mode."""
        return self._lame_duck is not None and self._lame_duck.is_lame_duck

    def _register_active_job(self, *, job_id: str, execution_id: str, worker_id: str) -> _ActiveJobHandle:
        """Record or return the synchronization handle for a claimed job."""
        with self._active_lock:
            self._settled_jobs.discard(job_id)
            existing = self._active_jobs.get(job_id)
            if existing is not None:
                return existing
            handle = _ActiveJobHandle(job_id=job_id, execution_id=execution_id, worker_id=worker_id)
            self._active_jobs[job_id] = handle
            return handle

    def _forget_active_job(self, job_id: str) -> None:
        """Remove job_id from active tracking once settled or released."""
        with self._active_lock:
            self._active_jobs.pop(job_id, None)

    async def _claim_entries_with_now(self, lane_names: Sequence[str], *, limit: int) -> list[QueueEntry]:
        """Claim QueueEntry rows from the bound store using an optional scoped timestamp override."""
        now_override = _CLAIM_NOW_OVERRIDE.get()
        if self._async_store is not None:
            return await self._async_store.claim(
                lane_names,
                limit=limit,
                worker_id=self._config.consumer_name,
                lease_seconds=self._config.visibility_timeout_seconds,
                now=now_override,
            )
        assert self._sync_store is not None
        return await asyncio.to_thread(
            self._sync_store.claim,
            lane_names,
            limit=limit,
            worker_id=self._config.consumer_name,
            lease_seconds=self._config.visibility_timeout_seconds,
            now=now_override,
        )


class GOEWorkerRunner(WorkerRunner):
    """Multi-lane GOE WorkerRunner wired to HealthProbeServer and LameDuckController release_job draining."""

    __slots__ = (
        "_goe_heartbeat_interval_seconds",
        "_health_probe_server",
        "_lease_seconds",
        "_zpages",
    )

    def __init__(
        self,
        lanes: Sequence[LaneConfig],
        *,
        queue_service: QueueService,
        lame_duck: LameDuckController | None = None,
        zpages: ZPagesRegistry | None = None,
        health_probe_server: HealthProbeServer | None = None,
        span_exporter: SpanExporter | None = None,
        heartbeat_interval_seconds: float = 30.0,
        lease_seconds: int = 120,
        reap_interval_seconds: float = 60.0,
    ) -> None:
        resolved_lame_duck = (
            lame_duck
            if lame_duck is not None
            else (
                zpages.lame_duck
                if zpages is not None
                else LameDuckController(drain_grace_seconds=max((lane.drain_timeout_s for lane in lanes), default=30.0))
            )
        )
        resolved_zpages = (
            zpages
            if zpages is not None
            else ZPagesRegistry(service_name=GOE_WORKER_CONSUMER_GROUP, lame_duck=resolved_lame_duck)
        )
        resolved_lease = max(1, int(lease_seconds))
        resolved_hb = max(0.01, float(heartbeat_interval_seconds))
        runner_hb = max(resolved_hb, float(resolved_lease) / 3.0)
        super().__init__(
            lanes,
            queue_service=queue_service,
            lame_duck=resolved_lame_duck,
            span_exporter=span_exporter,
            heartbeat_interval_seconds=runner_hb,
            reap_interval_seconds=reap_interval_seconds,
        )
        self._goe_heartbeat_interval_seconds = resolved_hb
        self._lease_seconds = resolved_lease
        self._zpages = resolved_zpages
        self._health_probe_server = health_probe_server
        self._zpages.register_worker(GOE_WORKER_CONSUMER_GROUP, resolved_lame_duck, state="starting")
        backend = queue_service.backend
        if isinstance(backend, GOECommandQueueBackend):
            backend.bind_lame_duck(resolved_lame_duck)

    @property
    def zpages(self) -> ZPagesRegistry:
        """Return the ZPagesRegistry backing /healthz, /statusz, and /varz probes."""
        return self._zpages

    @property
    def health_probe_server(self) -> HealthProbeServer | None:
        """Return the optional HealthProbeServer wired to this runner."""
        return self._health_probe_server

    @property
    def heartbeat_interval_seconds(self) -> float:
        """Return the configured GOE lease heartbeat interval in seconds."""
        return self._goe_heartbeat_interval_seconds

    @property
    def active_job_ids(self) -> frozenset[str]:
        """Return currently active claimed job IDs tracked by the queue backend."""
        if self._queue_service is None:
            return frozenset()
        backend = self._queue_service.backend
        if isinstance(backend, GOECommandQueueBackend):
            return backend.active_job_ids
        return frozenset()

    async def start_health_probe(self) -> int | None:
        """Start the attached HealthProbeServer and return its bound TCP port, or None."""
        if self._health_probe_server is None:
            return None
        await self._health_probe_server.start()
        return self._health_probe_server.bound_port

    async def stop_health_probe(self) -> None:
        """Stop the attached HealthProbeServer when configured."""
        if self._health_probe_server is not None:
            await self._health_probe_server.stop()

    async def release_in_flight_jobs(self, *, signal_drain: bool = True) -> int:
        """Invoke store.release_job for all still-active claimed jobs so they return to ready."""
        if self._queue_service is None:
            return 0
        backend = self._queue_service.backend
        if isinstance(backend, GOECommandQueueBackend):
            return await backend.release_active_jobs(signal_drain=signal_drain)
        return 0

    async def handle_sigterm(self) -> int:
        """Enter lame-duck drain mode on SIGTERM, wait up to drain timeout, and release interrupted jobs."""
        self._lame_duck.enter_lame_duck()
        return await self._stop_and_release()

    async def run(
        self,
        *,
        install_signal_handlers: bool = False,
        poll_interval_s: float = 0.05,
    ) -> None:
        """Run health probes and multi-lane polling loop until stopped, draining cleanly on exit."""
        probe_started = False
        if self._health_probe_server is not None:
            await self._health_probe_server.start()
            probe_started = True
        self._zpages.set_worker_state(GOE_WORKER_CONSUMER_GROUP, "ready")
        try:
            await super().run(
                install_signal_handlers=install_signal_handlers,
                poll_interval_s=poll_interval_s,
            )
        finally:
            await self._stop_and_release()
            if probe_started:
                await self.stop_health_probe()
            self._zpages.set_worker_state(GOE_WORKER_CONSUMER_GROUP, "stopped")

    async def stop(self) -> None:
        """Enter lame-duck mode, drain in-flight tasks, and release any interrupted jobs to ready."""
        await self._stop_and_release()

    async def _stop_and_release(self) -> int:
        """Drain active tasks within timeout and invoke release_job for any interrupted claims."""
        self._zpages.set_worker_state(GOE_WORKER_CONSUMER_GROUP, "draining")
        backend = self._queue_service.backend if self._queue_service is not None else None
        released_before = backend.released_count if isinstance(backend, GOECommandQueueBackend) else 0
        await super().stop()
        pending = tuple(task_obj for task_obj in self._in_flight if not task_obj.done())
        if pending or self.active_job_ids:
            await self.release_in_flight_jobs(signal_drain=True)
            for task_obj in pending:
                task_obj.cancel()
            if pending:
                with suppress(BaseException):
                    await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=1.0)
        if isinstance(backend, GOECommandQueueBackend):
            return backend.released_count - released_before
        return 0


class DurableJobWorker:
    """Adapter running GOE jobs through QueuePlugin, QueueService, and GOEWorkerRunner."""

    def __init__(
        self,
        *,
        store: GOEOracleQueueStore,
        executor: Callable[..., Awaitable[Any] | Any] | None = None,
        worker_id: str | None = None,
        endpoint_id: str | None = None,
        listener_group_id: str = "default",
        host_url: str = "http://127.0.0.1:8000",
        worker_role: str = "all",
        version: str = "1.0.0",
        lease_seconds: int = 120,
        heartbeat_interval_seconds: float = 30.0,
        poll_interval_seconds: float = 1.0,
        max_concurrency: int = 2,
        drain_timeout_seconds: float | None = None,
        sinks_factory: Callable[[JobRecord], tuple[Any, ...]] | None = None,
        cache: ListenerCache | None = None,
        lame_duck: LameDuckController | None = None,
        health_port: int | None = None,
    ) -> None:
        resolved_worker_id = worker_id or _default_worker_id()
        self._store = store
        self._worker_id = resolved_worker_id
        self._endpoint_id = endpoint_id or self._worker_id
        self._listener_group_id = listener_group_id
        self._host_url = host_url
        self._worker_role = worker_role
        self._version = version
        self._lease_seconds = max(1, int(lease_seconds))
        self._heartbeat_interval_seconds = max(0.01, float(heartbeat_interval_seconds))
        self._poll_interval_seconds = max(0.01, float(poll_interval_seconds))
        self._max_concurrency = max(1, int(max_concurrency))
        resolved_drain = (
            float(settings.drain_timeout_seconds) if drain_timeout_seconds is None else max(0.0, drain_timeout_seconds)
        )
        self._lame_duck = lame_duck or LameDuckController(drain_grace_seconds=resolved_drain)
        self._queue_plugin = build_queue_plugin(
            store=store,
            cache=cache,
            executor=executor,
            sinks_factory=sinks_factory,
            worker_id=self._worker_id,
            lease_seconds=self._lease_seconds,
            heartbeat_interval_seconds=self._heartbeat_interval_seconds,
            poll_interval_seconds=self._poll_interval_seconds,
            max_concurrency=self._max_concurrency,
            lame_duck=self._lame_duck,
        )
        self._runner = build_worker_runner(
            queue_plugin=self._queue_plugin,
            queues=(DEFAULT_QUEUE_NAME,),
            concurrency=self._max_concurrency,
            drain_timeout_seconds=resolved_drain,
            heartbeat_interval_seconds=self._heartbeat_interval_seconds,
            lease_seconds=self._lease_seconds,
            lame_duck=self._lame_duck,
            health_port=health_port,
        )
        self._stop_event = asyncio.Event()
        self._loop_task: asyncio.Task[None] | None = None

    @property
    def worker_id(self) -> str:
        """Return the unique identifier for this worker instance."""
        return self._worker_id

    @property
    def store(self) -> GOEOracleQueueStore:
        """Return the underlying durable job store."""
        return self._store

    @property
    def queue_plugin(self) -> QueuePlugin:
        """Return the underlying Vertebra QueuePlugin."""
        return self._queue_plugin

    @property
    def queue_service(self) -> QueueService:
        """Return the underlying Vertebra QueueService."""
        return self._queue_plugin.service

    @property
    def runner(self) -> GOEWorkerRunner:
        """Return the underlying GOEWorkerRunner."""
        return self._runner

    @property
    def lame_duck(self) -> LameDuckController:
        """Return the shared LameDuckController."""
        return self._lame_duck

    async def process_once(self, *, now: datetime | None = None) -> list[JobRecord]:
        """Claim up to max_concurrency pending jobs and execute them via GOEWorkerRunner."""
        captured: list[JobRecord] = []
        records_token = _CLAIMED_RECORDS_CAPTURE.set(captured)
        now_token = _CLAIM_NOW_OVERRIDE.set(now)
        try:
            await self._runner.process_once()
        finally:
            _CLAIMED_RECORDS_CAPTURE.reset(records_token)
            _CLAIM_NOW_OVERRIDE.reset(now_token)
        return captured

    def reap_expired_leases(self, *, now: datetime | None = None) -> int:
        """Requeue expired leases with remaining attempts and dead-letter exhausted ones."""
        return self._store.reap_expired_leases(now=now)

    def publish_node_heartbeat(self, *, now: datetime | None = None) -> NodeHeartbeat:
        """Write or refresh this worker node's heartbeat row in the durable store."""
        ts = now if now is not None else datetime.now(UTC)
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=UTC)
        ttl_seconds = max(float(self._lease_seconds), self._heartbeat_interval_seconds * 3.0)
        heartbeat = NodeHeartbeat(
            endpoint_id=self._endpoint_id,
            listener_group_id=self._listener_group_id,
            host_url=self._host_url,
            worker_role=self._worker_role,
            updated_at=ts,
            expires_at=ts + timedelta(seconds=ttl_seconds),
            version=self._version,
        )
        self._store.upsert_heartbeat(heartbeat)
        return heartbeat

    def start(self) -> None:
        """Start the background worker loop inside the current running event loop."""
        if self._loop_task is not None and not self._loop_task.done():
            return
        self._stop_event.clear()
        self._loop_task = asyncio.create_task(self.run_forever())

    async def stop(self) -> None:
        """Signal the worker loop to stop, drain in-flight jobs, and release interrupted claims."""
        self._stop_event.set()
        await self._runner.stop()
        if self._loop_task is not None:
            self._loop_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._loop_task
            self._loop_task = None

    async def run_forever(self) -> None:
        """Run node heartbeats, expired-lease reaping, and job polling until stopped."""
        self._stop_event.clear()
        heartbeat_task = asyncio.create_task(self._periodic_maintenance_loop())
        try:
            while not self._stop_event.is_set() and not self._lame_duck.is_lame_duck:
                await self.process_once()
                with suppress(TimeoutError):
                    await asyncio.wait_for(self._stop_event.wait(), timeout=self._poll_interval_seconds)
        finally:
            heartbeat_task.cancel()
            with suppress(asyncio.CancelledError):
                await heartbeat_task

    async def _periodic_maintenance_loop(self) -> None:
        """Publish node heartbeats and reap expired leases on heartbeat_interval_seconds."""
        while not self._stop_event.is_set():
            with suppress(Exception):
                await asyncio.to_thread(self.publish_node_heartbeat)
                await asyncio.to_thread(self.reap_expired_leases)
            with suppress(TimeoutError):
                await asyncio.wait_for(self._stop_event.wait(), timeout=self._heartbeat_interval_seconds)


class _CooperativeCancelSink(ExecutionSink):
    """ExecutionSink that checks cancellation, drain events, and backend lame-duck state on each step."""

    def __init__(
        self,
        cancel_event: threading.Event,
        *,
        drain_event: threading.Event | None = None,
        is_draining: Callable[[], bool] | None = None,
    ) -> None:
        self._cancel_event = cancel_event
        self._drain_event = drain_event
        self._is_draining = is_draining

    def emit(self, event: ExecutionEvent) -> None:
        """Raise JobCancelledError on operator cancel or _WorkerDrainError on shutdown drain abort."""
        del event
        if self._cancel_event.is_set():
            raise JobCancelledError("Durable job cancelled by operator")
        if self._is_draining is not None and self._is_draining():
            if self._drain_event is not None:
                self._drain_event.set()
            raise _WorkerDrainError("Durable job interrupted by worker lame-duck drain")
        if self._drain_event is not None and self._drain_event.is_set():
            raise _WorkerDrainError("Durable job interrupted by worker lame-duck drain")

    def close(self) -> None:
        """No-op close for stateless cooperative cancel sink."""


def build_queue_config(
    *,
    worker_id: str | None = None,
    max_concurrency: int = 2,
    lease_seconds: int = 120,
    poll_interval_seconds: float = 0.25,
) -> QueueConfig:
    """Build a GOE QueueConfig with consumer_group='goe-workers' and stream_prefix='goe:queue'."""
    resolved_worker_id = worker_id or _default_worker_id()
    resolved_lease = float(max(1, int(lease_seconds)))
    return QueueConfig(
        backend_url="oracle://goe",
        default_lane="io",
        max_concurrency=max(1, int(max_concurrency)),
        visibility_timeout_seconds=resolved_lease,
        poll_interval_seconds=max(0.01, float(poll_interval_seconds)),
        consumer_group=GOE_WORKER_CONSUMER_GROUP,
        consumer_name=resolved_worker_id,
        stream_prefix=GOE_QUEUE_STREAM_PREFIX,
        lease_ttl_seconds=resolved_lease,
    )


def build_queue_plugin(
    store: GOEOracleQueueStore | GOEAsyncOracleQueueStore | None = None,
    *,
    async_store: GOEAsyncOracleQueueStore | None = None,
    backend: GOEQueueBackend | None = None,
    cache: ListenerCache | None = None,
    executor: Callable[..., Awaitable[Any] | Any] | None = None,
    sinks_factory: Callable[[JobRecord], tuple[Any, ...]] | None = None,
    worker_id: str | None = None,
    lease_seconds: int = 120,
    heartbeat_interval_seconds: float | None = None,
    poll_interval_seconds: float = 0.25,
    max_concurrency: int = 2,
    lame_duck: LameDuckController | None = None,
    retry_policy: TaskRetryPolicy | None = None,
    timeout_seconds: float = 3600.0,
) -> QueuePlugin:
    """Construct a Vertebra QueuePlugin with GOEQueueBackend and registered goe.execute_command task."""
    resolved_lease = max(1, int(lease_seconds))
    resolved_heartbeat = (
        float(settings.heartbeat_interval)
        if heartbeat_interval_seconds is None
        else max(0.01, float(heartbeat_interval_seconds))
    )
    config = build_queue_config(
        worker_id=worker_id,
        max_concurrency=max_concurrency,
        lease_seconds=resolved_lease,
        poll_interval_seconds=poll_interval_seconds,
    )
    resolved_backend = _resolve_command_backend(
        store=store,
        async_store=async_store,
        backend=backend,
        config=config,
        lame_duck=lame_duck,
    )
    command_handler = _build_execute_command_handler(
        backend=resolved_backend,
        worker_id=config.consumer_name,
        lease_seconds=resolved_lease,
        heartbeat_interval_seconds=resolved_heartbeat,
        cache=cache,
        executor=executor,
        sinks_factory=sinks_factory,
    )
    command_task = task(
        command_handler,
        name=GOE_COMMAND_TASK_NAME,
        lane="io",
        retry_policy=retry_policy or TaskRetryPolicy(max_retries=3),
        timeout_seconds=timeout_seconds,
    )
    queue_service = QueueService(config=config, backend=resolved_backend)
    return QueuePlugin(queue_service=queue_service, tasks=(command_task,))


def build_worker_runner(
    *,
    queue_service: QueueService | None = None,
    queue_plugin: QueuePlugin | None = None,
    store: GOEOracleQueueStore | GOEAsyncOracleQueueStore | None = None,
    async_store: GOEAsyncOracleQueueStore | None = None,
    cache: ListenerCache | None = None,
    executor: Callable[..., Awaitable[Any] | Any] | None = None,
    sinks_factory: Callable[[JobRecord], tuple[Any, ...]] | None = None,
    queues: Sequence[str] | str = (DEFAULT_QUEUE_NAME,),
    concurrency: int | str = 2,
    drain_timeout_seconds: float | None = None,
    heartbeat_interval_seconds: float | None = None,
    reap_interval_seconds: float = 60.0,
    lease_seconds: int = 120,
    poll_interval_seconds: float = 0.25,
    worker_id: str | None = None,
    lame_duck: LameDuckController | None = None,
    zpages: ZPagesRegistry | None = None,
    health_host: str = "127.0.0.1",
    health_port: int | None = None,
    health_probe_server: HealthProbeServer | None = None,
    span_exporter: SpanExporter | None = None,
) -> GOEWorkerRunner:
    """Build a multi-lane GOEWorkerRunner wired to QueueService, HealthProbeServer, and LameDuckController."""
    resolved_drain = (
        float(settings.drain_timeout_seconds)
        if drain_timeout_seconds is None
        else max(0.0, float(drain_timeout_seconds))
    )
    resolved_heartbeat = (
        float(settings.heartbeat_interval)
        if heartbeat_interval_seconds is None
        else max(0.01, float(heartbeat_interval_seconds))
    )
    resolved_lame_duck = (
        lame_duck
        if lame_duck is not None
        else (zpages.lame_duck if zpages is not None else LameDuckController(drain_grace_seconds=resolved_drain))
    )
    resolved_zpages = (
        zpages
        if zpages is not None
        else ZPagesRegistry(service_name=GOE_WORKER_CONSUMER_GROUP, lame_duck=resolved_lame_duck)
    )
    resolved_probe = health_probe_server
    if resolved_probe is None and health_port is not None:
        resolved_probe = HealthProbeServer(resolved_zpages, host=health_host, port=health_port)

    queues_csv = queues if isinstance(queues, str) else ",".join(item.strip() for item in queues if item.strip())
    concurrency_csv = str(concurrency)
    lanes = WorkerRunner.parse_lanes(
        queues_csv or DEFAULT_QUEUE_NAME,
        concurrency_csv,
        drain_timeout_s=resolved_drain,
    )
    total_concurrency = max(1, sum(lane.concurrency for lane in lanes))

    resolved_service = queue_service
    if resolved_service is None and queue_plugin is not None:
        resolved_service = queue_plugin.service
    if resolved_service is None:
        plugin = build_queue_plugin(
            store=store,
            async_store=async_store,
            cache=cache,
            executor=executor,
            sinks_factory=sinks_factory,
            worker_id=worker_id,
            lease_seconds=lease_seconds,
            heartbeat_interval_seconds=resolved_heartbeat,
            poll_interval_seconds=poll_interval_seconds,
            max_concurrency=total_concurrency,
            lame_duck=resolved_lame_duck,
        )
        resolved_service = plugin.service

    return GOEWorkerRunner(
        lanes,
        queue_service=resolved_service,
        lame_duck=resolved_lame_duck,
        zpages=resolved_zpages,
        health_probe_server=resolved_probe,
        span_exporter=span_exporter,
        heartbeat_interval_seconds=resolved_heartbeat,
        lease_seconds=lease_seconds,
        reap_interval_seconds=reap_interval_seconds,
    )


def _default_worker_id() -> str:
    """Return a GOE-scoped default worker consumer identifier."""
    return f"goe-worker-{socket.gethostname()}-{uuid4().hex[:8]}"


def _resolve_command_backend(
    *,
    store: GOEOracleQueueStore | GOEAsyncOracleQueueStore | None,
    async_store: GOEAsyncOracleQueueStore | None,
    backend: GOEQueueBackend | None,
    config: QueueConfig,
    lame_duck: LameDuckController | None,
) -> GOECommandQueueBackend:
    """Resolve or upgrade a GOEQueueBackend into GOECommandQueueBackend."""
    if backend is not None:
        if isinstance(backend, GOECommandQueueBackend):
            if lame_duck is not None:
                backend.bind_lame_duck(lame_duck)
            return backend
        return GOECommandQueueBackend(
            async_store=backend.async_store,
            sync_store=backend.sync_store,
            config=config,
            lame_duck=lame_duck,
        )
    resolved_store = store if store is not None else (None if async_store is not None else create_job_store())
    return GOECommandQueueBackend(
        resolved_store,
        async_store=async_store,
        config=config,
        lame_duck=lame_duck,
    )


def _expand_claim_queues(lanes: Sequence[TaskLane]) -> list[str]:
    """Map Vertebra TaskLane names to Oracle QUEUE column values bridging 'io' and 'default'."""
    expanded: list[str] = []
    for lane in lanes:
        name = str(lane)
        if name not in expanded:
            expanded.append(name)
        if name == "io" and DEFAULT_QUEUE_NAME not in expanded:
            expanded.append(DEFAULT_QUEUE_NAME)
        elif name == DEFAULT_QUEUE_NAME and "io" not in expanded:
            expanded.append("io")
    if not expanded:
        return ["io", DEFAULT_QUEUE_NAME]
    return expanded


def _coerce_task_lane(queue_name: str) -> TaskLane:
    """Coerce a queue name into a Vertebra TaskLane literal, defaulting non-standard queues to 'io'."""
    if queue_name in _VALID_TASK_LANES:
        return cast("TaskLane", queue_name)
    return "io"


def _entry_to_command_envelope(entry: QueueEntry) -> tuple[TaskEnvelope, JobRecord]:
    """Hydrate a claimed QueueEntry into a TaskEnvelope and JobRecord snapshot for command execution."""
    now_dt = datetime.now(UTC)
    lease_dt = datetime.fromtimestamp(entry.lease_until_ms / 1000.0, tz=UTC) if entry.lease_until_ms > 0 else None
    hb_dt = datetime.fromtimestamp(entry.heartbeat_at_ms / 1000.0, tz=UTC) if entry.heartbeat_at_ms else now_dt
    receipt = f"{entry.job_id}:{entry.attempt}"

    envelope_decoded: TaskEnvelope | None = None
    with suppress(Exception):
        envelope_decoded = decode_json(entry.payload, target_type=TaskEnvelope)

    if envelope_decoded is not None:
        merged_kwargs = dict(envelope_decoded.kwargs)
        execution_id = str(merged_kwargs.get("execution_id") or entry.headers.get("execution_id") or entry.job_id)
        raw_table = str(
            merged_kwargs.get("table_key") or merged_kwargs.get("owner_table") or entry.headers.get("table_key") or ""
        )
        table_key = _safe_table_key(raw_table)
        merged_kwargs.setdefault("job_id", entry.job_id)
        merged_kwargs.setdefault("execution_id", execution_id)
        if table_key and "table_key" not in merged_kwargs and "owner_table" not in merged_kwargs:
            merged_kwargs["table_key"] = table_key
        merged_kwargs.setdefault("attempt", entry.attempt)
        merged_kwargs.setdefault("max_attempts", entry.max_attempts)
        payload_dict = _extract_command_payload(
            payload=merged_kwargs.get("payload") if isinstance(merged_kwargs.get("payload"), Mapping) else None,
            owner_table=table_key or None,
            command_type=str(merged_kwargs["command_type"]) if "command_type" in merged_kwargs else None,
            params=merged_kwargs.get("params") if isinstance(merged_kwargs.get("params"), Mapping) else None,
            extra=merged_kwargs,
        )
        envelope = msgspec.structs.replace(
            envelope_decoded,
            task_id=entry.job_id,
            lane=_coerce_task_lane(envelope_decoded.lane or entry.queue),
            kwargs=merged_kwargs,
            attempt=entry.attempt,
            max_retries=entry.max_attempts,
            receipt_handle=receipt,
        )
    else:
        raw_decoded: Any = {}
        if entry.payload:
            with suppress(Exception):
                raw_decoded = decode_json(entry.payload)
        payload_dict = dict(raw_decoded) if isinstance(raw_decoded, Mapping) else {}
        execution_id = str(entry.headers.get("execution_id") or payload_dict.get("execution_id") or entry.job_id)
        raw_table = str(
            entry.headers.get("table_key") or payload_dict.get("table_key") or payload_dict.get("owner_table") or ""
        )
        table_key = _safe_table_key(raw_table)
        envelope = TaskEnvelope(
            task_id=entry.job_id,
            task_name=entry.task_name or GOE_COMMAND_TASK_NAME,
            lane=_coerce_task_lane(entry.queue),
            args=(),
            kwargs={
                "job_id": entry.job_id,
                "execution_id": execution_id,
                "table_key": table_key,
                "payload": payload_dict,
                "attempt": entry.attempt,
                "max_attempts": entry.max_attempts,
            },
            attempt=entry.attempt,
            max_retries=entry.max_attempts,
            receipt_handle=receipt,
        )

    record = JobRecord(
        job_id=entry.job_id,
        execution_id=execution_id,
        table_key=table_key,
        status=JobState.RUNNING,
        payload_json=encode_json(payload_dict),
        created_at=hb_dt,
        updated_at=hb_dt,
        attempt=entry.attempt,
        max_attempts=entry.max_attempts,
        worker_id=entry.worker_id,
        claimed_at=hb_dt,
        lease_expires_at=lease_dt,
        started_at=hb_dt,
    )
    return envelope, record


def _safe_table_key(raw_table: str) -> str:
    """Normalize OWNER.TABLE strings when well-formed, otherwise return stripped uppercase text."""
    cleaned = raw_table.strip()
    if not cleaned:
        return ""
    if "." in cleaned:
        with suppress(ValueError):
            return normalize_table_key(cleaned)
    return cleaned.upper()


def _extract_command_payload(
    *,
    payload: Mapping[str, Any] | None,
    owner_table: str | None,
    command_type: str | None,
    params: Mapping[str, Any] | None,
    extra: Mapping[str, Any],
) -> dict[str, Any]:
    """Assemble the canonical GOE command payload dictionary from task kwargs."""
    resolved = dict(payload) if payload is not None else {}
    if owner_table and "owner_table" not in resolved:
        resolved["owner_table"] = owner_table
    if command_type and "command_type" not in resolved:
        resolved["command_type"] = command_type
    if params is not None and "params" not in resolved:
        resolved["params"] = dict(params)
    reserved = {"job_id", "execution_id", "table_key", "attempt", "max_attempts", "payload", "envelope"}
    for key, value in extra.items():
        if key not in reserved and key not in resolved:
            resolved[key] = value
    return resolved


def _build_execute_command_handler(
    *,
    backend: GOECommandQueueBackend,
    worker_id: str,
    lease_seconds: int,
    heartbeat_interval_seconds: float,
    cache: ListenerCache | None,
    executor: Callable[..., Awaitable[Any] | Any] | None,
    sinks_factory: Callable[[JobRecord], tuple[Any, ...]] | None,
) -> Callable[..., Awaitable[dict[str, Any]]]:
    """Create the async goe.execute_command QueueService task callable."""

    async def _execute_command(
        *,
        job_id: str | None = None,
        execution_id: str | None = None,
        owner_table: str | None = None,
        table_key: str | None = None,
        payload: dict[str, Any] | None = None,
        command_type: str | None = None,
        params: dict[str, Any] | None = None,
        attempt: int | None = None,
        max_attempts: int | None = None,
        envelope: TaskEnvelope | None = None,
        **extra: Any,
    ) -> dict[str, Any]:
        resolved_job_id = job_id or (envelope.task_id if envelope is not None else uuid4().hex)
        resolved_exec_id = execution_id or resolved_job_id
        resolved_table = _safe_table_key(table_key or owner_table or "")
        payload_dict = _extract_command_payload(
            payload=payload,
            owner_table=resolved_table or owner_table,
            command_type=command_type,
            params=params,
            extra=extra,
        )
        if not resolved_table:
            resolved_table = _safe_table_key(str(payload_dict.get("owner_table") or ""))

        handle = backend._register_active_job(
            job_id=resolved_job_id,
            execution_id=resolved_exec_id,
            worker_id=worker_id,
        )
        if backend._is_draining():
            await backend.release_job(job_id=resolved_job_id, worker_id=worker_id)
            backend._forget_active_job(resolved_job_id)
            return {
                "job_id": resolved_job_id,
                "execution_id": resolved_exec_id,
                "status": "RELEASED",
            }

        now_dt = datetime.now(UTC)
        record = JobRecord(
            job_id=resolved_job_id,
            execution_id=resolved_exec_id,
            table_key=resolved_table,
            status=JobState.RUNNING,
            payload_json=encode_json(payload_dict),
            created_at=now_dt,
            updated_at=now_dt,
            attempt=attempt if attempt is not None else (envelope.attempt if envelope is not None else 1),
            max_attempts=(
                max_attempts if max_attempts is not None else (envelope.max_retries if envelope is not None else 3)
            ),
            worker_id=worker_id,
            claimed_at=now_dt,
            lease_expires_at=now_dt + timedelta(seconds=lease_seconds),
            started_at=now_dt,
        )

        sinks, cache_sink = _build_execution_sinks(
            record=record,
            cache=cache,
            sinks_factory=sinks_factory,
            cancel_event=handle.cancel_event,
            drain_event=handle.drain_event,
            is_draining=backend._is_draining,
        )
        renewal_task = asyncio.create_task(
            _lease_renewal_loop(
                backend=backend,
                job_id=resolved_job_id,
                worker_id=worker_id,
                lease_seconds=lease_seconds,
                heartbeat_interval_seconds=heartbeat_interval_seconds,
                done_event=handle.done_event,
                cancel_event=handle.cancel_event,
                drain_event=handle.drain_event,
            )
        )
        try:
            if executor is not None:
                outcome = _invoke_custom_executor(executor, record, handle.cancel_event, sinks)
                if inspect.isawaitable(outcome):
                    await outcome
            else:
                await asyncio.to_thread(
                    _execute_orchestration_command,
                    record,
                    sinks,
                    handle.cancel_event,
                    handle.drain_event,
                    backend._is_draining,
                )

            if handle.drain_event.is_set() or backend._is_draining():
                handle.drain_event.set()
                await backend.release_job(job_id=resolved_job_id, worker_id=worker_id)
                backend._forget_active_job(resolved_job_id)
                return {
                    "job_id": resolved_job_id,
                    "execution_id": resolved_exec_id,
                    "status": "RELEASED",
                }
            if handle.cancel_event.is_set():
                await backend.mark_job_cancelled(
                    job_id=resolved_job_id,
                    worker_id=worker_id,
                    reason="Cancelled by operator",
                )
                await _emit_command_finished(cache_sink, execution_id=resolved_exec_id, status="CANCELLED")
                return {
                    "job_id": resolved_job_id,
                    "execution_id": resolved_exec_id,
                    "status": "CANCELLED",
                }

            await _emit_command_finished(cache_sink, execution_id=resolved_exec_id, status="SUCCEEDED")
            return {
                "job_id": resolved_job_id,
                "execution_id": resolved_exec_id,
                "status": "SUCCEEDED",
            }
        except _WorkerDrainError:
            handle.drain_event.set()
            await backend.release_job(job_id=resolved_job_id, worker_id=worker_id)
            backend._forget_active_job(resolved_job_id)
            return {
                "job_id": resolved_job_id,
                "execution_id": resolved_exec_id,
                "status": "RELEASED",
            }
        except JobCancelledError as exc:
            await backend.mark_job_cancelled(
                job_id=resolved_job_id,
                worker_id=worker_id,
                reason=str(exc) or "Cancelled by operator",
            )
            await _emit_command_finished(cache_sink, execution_id=resolved_exec_id, status="CANCELLED")
            return {
                "job_id": resolved_job_id,
                "execution_id": resolved_exec_id,
                "status": "CANCELLED",
            }
        except asyncio.CancelledError:
            if handle.cancel_event.is_set():
                await asyncio.shield(
                    backend.mark_job_cancelled(
                        job_id=resolved_job_id,
                        worker_id=worker_id,
                        reason="Cancelled by operator",
                    )
                )
                await asyncio.shield(
                    _emit_command_finished(cache_sink, execution_id=resolved_exec_id, status="CANCELLED")
                )
            else:
                handle.drain_event.set()
                await asyncio.shield(backend.release_job(job_id=resolved_job_id, worker_id=worker_id))
                backend._forget_active_job(resolved_job_id)
            raise
        except Exception as exc:
            if handle.drain_event.is_set() or backend._is_draining():
                handle.drain_event.set()
                await backend.release_job(job_id=resolved_job_id, worker_id=worker_id)
                backend._forget_active_job(resolved_job_id)
                return {
                    "job_id": resolved_job_id,
                    "execution_id": resolved_exec_id,
                    "status": "RELEASED",
                }
            if handle.cancel_event.is_set():
                await backend.mark_job_cancelled(
                    job_id=resolved_job_id,
                    worker_id=worker_id,
                    reason=str(exc) or "Cancelled by operator",
                )
                await _emit_command_finished(cache_sink, execution_id=resolved_exec_id, status="CANCELLED")
                return {
                    "job_id": resolved_job_id,
                    "execution_id": resolved_exec_id,
                    "status": "CANCELLED",
                }
            logger.exception("Durable offload job %s (%s) failed", resolved_job_id, resolved_exec_id)
            await _emit_command_finished(cache_sink, execution_id=resolved_exec_id, status="FAILED")
            raise
        finally:
            handle.done_event.set()
            renewal_task.cancel()
            with suppress(asyncio.CancelledError):
                await renewal_task
            for sink in sinks:
                with suppress(Exception):
                    sink.close()

    return _execute_command


def _build_execution_sinks(
    *,
    record: JobRecord,
    cache: ListenerCache | None,
    sinks_factory: Callable[[JobRecord], tuple[Any, ...]] | None,
    cancel_event: threading.Event,
    drain_event: threading.Event,
    is_draining: Callable[[], bool] | None = None,
) -> tuple[tuple[ExecutionSink, ...], ListenerCacheSink | None]:
    """Assemble execution sinks including ListenerCacheSink and _CooperativeCancelSink."""
    base_sinks: list[Any] = list(sinks_factory(record)) if sinks_factory is not None else []
    cache_sink: ListenerCacheSink | None = None
    for sink in base_sinks:
        if isinstance(sink, ListenerCacheSink):
            cache_sink = sink
            break
    if cache_sink is None:
        resolved_cache = cache if cache is not None else get_listener_cache()
        cache_sink = ListenerCacheSink(resolved_cache, record.table_key or None)
        base_sinks.append(cache_sink)
    base_sinks.append(_CooperativeCancelSink(cancel_event, drain_event=drain_event, is_draining=is_draining))
    return tuple(cast("list[ExecutionSink]", base_sinks)), cache_sink


async def _emit_command_finished(
    cache_sink: ListenerCacheSink | None,
    *,
    execution_id: str,
    status: str,
) -> None:
    """Emit a command_finished invalidation event through ListenerCacheSink off the event loop."""
    if cache_sink is None:
        return
    event = _CommandFinishedEvent(execution_id=execution_id, status=status)
    await asyncio.to_thread(cache_sink.emit, event)


async def _lease_renewal_loop(
    *,
    backend: GOECommandQueueBackend,
    job_id: str,
    worker_id: str,
    lease_seconds: int,
    heartbeat_interval_seconds: float,
    done_event: asyncio.Event,
    cancel_event: threading.Event,
    drain_event: threading.Event,
) -> None:
    """Extend LEASE_UNTIL_MS via single-round-trip renew_lease and observe lame-duck drain promptly."""
    loop = asyncio.get_running_loop()
    drain_poll_step = min(heartbeat_interval_seconds, 0.1)
    next_renewal_at = loop.time() + heartbeat_interval_seconds
    while not done_event.is_set() and not drain_event.is_set():
        if backend._is_draining():
            drain_event.set()
            return
        remaining = max(0.0, next_renewal_at - loop.time())
        wait_slice = min(drain_poll_step, remaining) if remaining > 0.0 else 0.0
        if wait_slice > 0.0:
            with suppress(TimeoutError):
                await asyncio.wait_for(done_event.wait(), timeout=wait_slice)
        if done_event.is_set() or drain_event.is_set():
            return
        if backend._is_draining():
            drain_event.set()
            return
        if loop.time() < next_renewal_at:
            continue
        renewal: LeaseRenewalResult = await backend.renew_lease(
            job_id=job_id,
            worker_id=worker_id,
            lease_seconds=lease_seconds,
        )
        next_renewal_at = loop.time() + heartbeat_interval_seconds
        if renewal.cancel_requested:
            cancel_event.set()
            return
        if not renewal.renewed:
            return


def _invoke_custom_executor(
    executor: Callable[..., Awaitable[Any] | Any],
    record: JobRecord,
    cancel_event: threading.Event,
    sinks: tuple[ExecutionSink, ...],
) -> Any:
    """Invoke a custom executor supporting (record,), (record, cancel_event), or sinks injection."""
    try:
        sig = inspect.signature(executor)
        params = list(sig.parameters.values())
        pos_params = [
            p for p in params if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
        has_sinks_kw = "sinks" in sig.parameters
        if has_sinks_kw and len(pos_params) >= 2 and pos_params[1].name != "sinks":
            return executor(record, cancel_event, sinks=sinks)
        if has_sinks_kw and len(pos_params) == 1:
            return executor(record, sinks=sinks)
        if has_varargs or len(pos_params) >= 3:
            return executor(record, cancel_event, sinks)
        if len(pos_params) >= 2:
            return executor(record, cancel_event)
    except (TypeError, ValueError):
        pass
    return executor(record)


def _execute_orchestration_command(
    record: JobRecord,
    sinks: tuple[ExecutionSink, ...],
    cancel_event: threading.Event,
    drain_event: threading.Event,
    is_draining: Callable[[], bool] | None = None,
) -> None:
    """Execute an offload or present command payload through OrchestrationRunner on a worker thread."""
    if cancel_event.is_set():
        raise JobCancelledError("Durable job cancelled before execution start")
    if drain_event.is_set() or (is_draining is not None and is_draining()):
        drain_event.set()
        raise _WorkerDrainError("Durable job interrupted by worker lame-duck drain")
    payload = record.decode_payload()
    command_type = str(payload.get("command_type", "offload")).lower()
    raw_params = payload.get("params")
    params = dict(raw_params) if isinstance(raw_params, Mapping) else dict(payload)
    execution_id_obj = ExecutionId.from_str(record.execution_id)
    runner = OrchestrationRunner(sinks=sinks)
    present_fn = getattr(runner, "present", None)
    if command_type == "present" and callable(present_fn):
        present_fn(params, execution_id=execution_id_obj)
    else:
        runner.offload(params, execution_id=execution_id_obj)
