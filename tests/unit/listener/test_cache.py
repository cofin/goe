# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for AsyncCacheStore-backed ListenerCache and ListenerCacheSink."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from vertebra import Provider
from vertebra.cache import AsyncCacheStore

from goe.listener import cache as cache_module
from goe.listener.app import create_app
from goe.listener.cache import ListenerCache, ListenerCacheSink
from goe.orchestration.execution_id import ExecutionId
from goe.persistence.models import OffloadMetadata
from tests.unit.listener.conftest import make_fake_oracle_job_store


@pytest.fixture
def shm_cache_url() -> Iterator[str]:
    """Provide an isolated POSIX shared-memory cache URL and unlink its segment after the test."""
    segment = f"goe-test-cache-{uuid4().hex[:10]}"
    url = f"shm://{segment}"
    try:
        yield url
    finally:
        shm_path = Path("/dev/shm") / segment
        shm_path.unlink(missing_ok=True)


@pytest.mark.anyio
async def test_listener_cache_ttl_and_capacity_behavior() -> None:
    """Verify TTL expiration, zero-TTL deletion, and max_entries LRU eviction on memory:// store."""
    cache = ListenerCache(max_entries=2, default_ttl_seconds=60.0, cache_url="memory://")
    assert isinstance(cache.store, AsyncCacheStore)
    assert cache.store.scheme == "memory"

    await cache.set("k1", {"v": 1}, ttl_seconds=0.05)
    assert await cache.get("k1") == {"v": 1}
    await asyncio.sleep(0.08)
    assert await cache.get("k1") is None

    await cache.set("short", "ephemeral", ttl_seconds=0.0)
    assert await cache.get("short") is None

    await cache.set("a", "v1")
    await cache.set("b", "v2")
    assert await cache.get("a") == "v1"
    await cache.set("c", "v3")
    assert await cache.get("b") is None
    assert await cache.get("a") == "v1"
    assert await cache.get("c") == "v3"
    await cache.aclose()


@pytest.mark.anyio
async def test_listener_cache_singleflight_stampede_coalescing(shm_cache_url: str) -> None:
    """Verify 10 concurrent get_or_load misses execute loader once and share identical results."""
    cache = ListenerCache(max_entries=64, default_ttl_seconds=60.0, cache_url=shm_cache_url)
    call_count = 0

    async def slow_loader() -> dict[str, int]:
        nonlocal call_count
        call_count += 1
        await asyncio.sleep(0.03)
        return {"loaded": call_count}

    results = await asyncio.gather(*(cache.get_or_load("schemas:all", slow_loader) for _ in range(10)))
    assert call_count == 1
    assert all(item == {"loaded": 1} for item in results)

    cached_again = await cache.get_or_load("schemas:all", slow_loader)
    assert call_count == 1
    assert cached_again == {"loaded": 1}
    await cache.aclose()


@pytest.mark.anyio
async def test_listener_cache_singleflight_error_propagates_and_clears_inflight() -> None:
    """Verify a loader failure propagates to waiters without poisoning subsequent get_or_load calls."""
    cache = ListenerCache(max_entries=16, default_ttl_seconds=60.0, cache_url="memory://")
    attempts = 0

    async def flaky_loader() -> str:
        nonlocal attempts
        attempts += 1
        await asyncio.sleep(0.01)
        if attempts == 1:
            raise RuntimeError("transient backend failure")
        return "recovered"

    outcomes = await asyncio.gather(
        *(cache.get_or_load("system:db_unique_name", flaky_loader) for _ in range(4)),
        return_exceptions=True,
    )
    assert attempts == 1
    assert all(isinstance(outcome, RuntimeError) for outcome in outcomes)

    assert await cache.get_or_load("system:db_unique_name", flaky_loader) == "recovered"
    assert attempts == 2
    await cache.aclose()


@pytest.mark.anyio
async def test_listener_cache_cross_instance_invalidation_on_shm(shm_cache_url: str) -> None:
    """Verify sibling ListenerCache instances on one shm:// segment share values and prefix invalidations."""
    cache_a = ListenerCache(max_entries=64, default_ttl_seconds=60.0, cache_url=shm_cache_url)
    cache_b = ListenerCache(max_entries=64, default_ttl_seconds=60.0, cache_url=shm_cache_url)
    assert cache_a.store.scheme == "shm"
    assert cache_b.store.scheme == "shm"

    await cache_a.set("tables:SH:SALES:columns", ["PROD_ID", "AMOUNT"])
    await cache_a.set("tables:HR:EMP:columns", ["EMP_ID"])
    await cache_a.set("schemas:SH:tables", ["SALES"])
    await cache_a.set("schemas:HR:tables", ["EMP"])

    assert await cache_b.get("tables:SH:SALES:columns") == ["PROD_ID", "AMOUNT"]
    assert await cache_b.get("tables:HR:EMP:columns") == ["EMP_ID"]

    evicted = await cache_a.invalidate_prefix("tables:SH:SALES")
    assert evicted >= 1
    assert await cache_b.get("tables:SH:SALES:columns") is None
    assert await cache_b.get("tables:HR:EMP:columns") == ["EMP_ID"]
    assert await cache_b.get("schemas:SH:tables") == ["SALES"]

    await cache_a.invalidate_prefix("schemas:SH")
    assert await cache_b.get("schemas:SH:tables") is None
    assert await cache_b.get("schemas:HR:tables") == ["EMP"]

    await cache_a.clear()
    assert await cache_b.get("tables:HR:EMP:columns") is None
    assert await cache_b.get("schemas:HR:tables") is None

    await cache_a.aclose()
    await cache_b.aclose()


@pytest.mark.anyio
async def test_listener_cache_cross_instance_invalidation_on_shared_store() -> None:
    """Verify sibling ListenerCache instances sharing an AsyncCacheStore honor generation invalidation."""
    shared_store = AsyncCacheStore("memory://", capacity=64, default_ttl=None, key_prefix="goe:test:")
    cache_a = ListenerCache(store=shared_store)
    cache_b = ListenerCache(store=shared_store)
    assert cache_a.store is shared_store
    assert cache_b.store is shared_store

    await cache_a.set("tables:SH:SALES:columns", ["PROD_ID"])
    await cache_a.set("tables:HR:EMP:columns", ["EMP_ID"])

    stale_raw = await shared_store.get("d:tables:SH:SALES:columns")
    assert stale_raw is not None

    await cache_a.invalidate_prefix("tables:SH:SALES")
    assert await cache_b.get("tables:SH:SALES:columns") is None
    assert await cache_b.get("tables:HR:EMP:columns") == ["EMP_ID"]

    await shared_store.set("d:tables:SH:SALES:columns", stale_raw, ttl=60.0)
    assert await cache_b.get("tables:SH:SALES:columns") is None

    await cache_a.set("tables:SH:SALES:columns", ["PROD_ID", "NEW_COL"])
    assert await cache_b.get("tables:SH:SALES:columns") == ["PROD_ID", "NEW_COL"]
    await shared_store.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("column_count", "min_bytes"),
    [
        (160, 8_192),
        (620, 32_768),
    ],
)
async def test_listener_cache_large_shm_payload_and_struct_roundtrip(
    shm_cache_url: str,
    column_count: int,
    min_bytes: int,
) -> None:
    """Verify multi-KiB payloads (>=8 KiB and >=32 KiB) use native shm:// overflow arena with zero #c: chunks."""
    cache_a = ListenerCache(max_entries=128, default_ttl_seconds=60.0, cache_url=shm_cache_url)
    cache_b = ListenerCache(max_entries=128, default_ttl_seconds=60.0, cache_url=shm_cache_url)

    large_columns = [{"column_name": f"COL_{idx:03d}", "data_type": "VARCHAR2(4000)"} for idx in range(column_count)]
    await cache_a.set("tables:SH:SALES:columns", large_columns)
    raw_stored = await cache_a.store.get("d:tables:SH:SALES:columns")
    assert raw_stored is not None
    assert len(raw_stored) >= min_bytes
    assert await cache_a.store.get("d:tables:SH:SALES:columns#c:0") is None
    assert await cache_b.get("tables:SH:SALES:columns") == large_columns

    exec_id = ExecutionId.from_str("00000000-0000-0000-0000-000000000042")
    metadata = OffloadMetadata(
        offloaded_owner="SH",
        offloaded_table="SALES",
        backend_owner="sh_bq",
        backend_table="sales",
        offload_type="INCREMENTAL",
        command_execution=exec_id,
    )
    await cache_a.set("tables:SH:SALES:metadata", metadata)
    loaded_meta = await cache_b.get("tables:SH:SALES:metadata")
    assert isinstance(loaded_meta, OffloadMetadata)
    assert loaded_meta.offloaded_owner == "SH"
    assert loaded_meta.offloaded_table == "SALES"
    assert loaded_meta.command_execution == exec_id

    await cache_a.invalidate_prefix("tables:SH:SALES")
    assert await cache_b.get("tables:SH:SALES:columns") is None
    assert await cache_b.get("tables:SH:SALES:metadata") is None

    await cache_a.aclose()
    await cache_b.aclose()


@pytest.mark.anyio
async def test_listener_cache_sink_worker_thread_emit_across_shared_shm(shm_cache_url: str) -> None:
    """Verify ListenerCacheSink.emit from a background worker thread invalidates across sibling instances."""
    http_cache = ListenerCache(max_entries=64, default_ttl_seconds=60.0, cache_url=shm_cache_url)
    worker_cache = ListenerCache(max_entries=64, default_ttl_seconds=60.0, cache_url=shm_cache_url)

    await http_cache.set("executions:list:steps=0", ["exec-1"])
    await http_cache.set("schemas:SH:tables", ["SALES"])
    await http_cache.set("schemas:HR:tables", ["EMP"])
    await http_cache.set("tables:SH:SALES:columns", ["PROD_ID"])
    await http_cache.set("tables:HR:EMP:columns", ["EMP_ID"])

    sink = ListenerCacheSink(worker_cache, owner_table="sh.sales")
    worker_errors: list[BaseException] = []

    def _emit_in_worker_thread() -> None:
        try:
            sink.emit(SimpleNamespace(kind="step_started"))
            sink.emit(SimpleNamespace(kind="step_finished"))
        except BaseException as exc:
            worker_errors.append(exc)

    thread = threading.Thread(target=_emit_in_worker_thread)
    thread.start()
    thread.join(timeout=5.0)
    assert not thread.is_alive()
    assert not worker_errors

    assert await http_cache.get("executions:list:steps=0") is None
    assert await http_cache.get("schemas:SH:tables") is None
    assert await http_cache.get("tables:SH:SALES:columns") is None
    assert await http_cache.get("schemas:HR:tables") == ["EMP"]
    assert await http_cache.get("tables:HR:EMP:columns") == ["EMP_ID"]
    sink.close()

    await http_cache.aclose()
    await worker_cache.aclose()


@pytest.mark.anyio
async def test_listener_cache_sink_sync_emit_on_external_store_inside_event_loop() -> None:
    """Verify ListenerCacheSink.emit works synchronously inside an active event loop on external stores."""
    shared_store = AsyncCacheStore("memory://", capacity=64, default_ttl=None, key_prefix="goe:sink:")
    cache_a = ListenerCache(store=shared_store)
    cache_b = ListenerCache(store=shared_store)

    await cache_a.set("executions:list:steps=0", ["exec-1"])
    await cache_a.set("schemas:SH:tables", ["SALES"])
    await cache_a.set("tables:SH:SALES:columns", ["PROD_ID"])

    sink = ListenerCacheSink(cache_a, owner_table=None)
    sink.emit(SimpleNamespace(kind="command_finished"))

    assert await cache_b.get("executions:list:steps=0") is None
    assert await cache_b.get("schemas:SH:tables") is None
    assert await cache_b.get("tables:SH:SALES:columns") is None
    await shared_store.aclose()


@pytest.mark.parametrize(
    ("env_url", "expected_scheme"),
    [
        ("memory://", "memory"),
        ("shm://goe-test-env-override", "shm"),
    ],
)
@pytest.mark.anyio
async def test_listener_cache_resolves_env_url(
    monkeypatch: pytest.MonkeyPatch,
    env_url: str,
    expected_scheme: str,
) -> None:
    """Verify ListenerCache resolves OFFLOAD_LISTENER_CACHE_URL when cache_url is omitted."""
    monkeypatch.setenv("OFFLOAD_LISTENER_CACHE_URL", env_url)
    cache = ListenerCache(max_entries=16, default_ttl_seconds=30.0)
    try:
        assert cache.store.scheme == expected_scheme
        assert cache.cache_url == env_url
    finally:
        await cache.aclose()
        if env_url.startswith("shm://"):
            (Path("/dev/shm") / env_url.removeprefix("shm://")).unlink(missing_ok=True)


@pytest.mark.anyio
async def test_listener_cache_falls_back_to_memory_when_shm_unavailable() -> None:
    """Verify ListenerCache falls back cleanly to memory:// when POSIX SHM raises OSError."""
    real_sync_store = cache_module.SyncCacheStore

    def _fail_shm(url: str, **kwargs: object) -> object:
        if url.startswith("shm://"):
            raise OSError("permission denied on /dev/shm")
        return real_sync_store(url, **kwargs)  # type: ignore[arg-type]

    with patch.object(cache_module, "SyncCacheStore", side_effect=_fail_shm):
        cache = ListenerCache(max_entries=16, default_ttl_seconds=30.0, cache_url="shm://goe-denied")

    assert cache.store.scheme == "memory"
    assert cache.cache_url == "memory://"
    await cache.set("k1", {"fallback": True})
    assert await cache.get("k1") == {"fallback": True}
    await cache.aclose()


@pytest.mark.parametrize("remote_url", ["valkey://127.0.0.1:6379/0", "redis://127.0.0.1:6379/0"])
def test_listener_cache_passes_valkey_and_redis_urls_to_async_cache_store(remote_url: str) -> None:
    """Verify valkey:// and redis:// URLs are forwarded directly to AsyncCacheStore without SHM fallback."""
    stub_store = AsyncCacheStore("memory://", capacity=32, default_ttl=None, key_prefix="goe:listener:")
    with patch.object(cache_module, "AsyncCacheStore", return_value=stub_store) as mock_ctor:
        cache = ListenerCache(max_entries=32, default_ttl_seconds=45.0, cache_url=remote_url)

    mock_ctor.assert_called_once_with(
        remote_url,
        capacity=32,
        default_ttl=None,
        key_prefix="goe:listener:",
    )
    assert cache.store is stub_store
    assert cache.cache_url == remote_url


@pytest.mark.anyio
async def test_listener_cache_get_or_load_skips_stale_writeback_on_concurrent_invalidation() -> None:
    """Verify concurrent invalidation during get_or_load prevents stale loader output from poisoning the cache."""
    shared_store = AsyncCacheStore("memory://", capacity=64, default_ttl=None, key_prefix="goe:race:")
    cache_a = ListenerCache(store=shared_store)
    cache_b = ListenerCache(store=shared_store)

    loader_entered = asyncio.Event()
    allow_loader_finish = asyncio.Event()
    load_count = 0

    async def slow_loader() -> dict[str, Any]:
        nonlocal load_count
        load_count += 1
        if load_count == 1:
            loader_entered.set()
            await allow_loader_finish.wait()
            return {"version": "stale-1"}
        return {"version": "fresh-2"}

    load_task = asyncio.create_task(cache_a.get_or_load("tables:SH:SALES:columns", slow_loader))
    await asyncio.wait_for(loader_entered.wait(), timeout=2.0)

    await cache_b.invalidate_prefix("tables:SH:SALES:")
    allow_loader_finish.set()

    first_result = await load_task
    assert first_result == {"version": "stale-1"}
    assert await cache_b.get("tables:SH:SALES:columns") is None

    second_result = await cache_b.get_or_load("tables:SH:SALES:columns", slow_loader)
    assert second_result == {"version": "fresh-2"}
    assert load_count == 2
    await shared_store.aclose()


@pytest.mark.anyio
async def test_listener_cache_schema_tables_and_system_prefix_generations() -> None:
    """Verify schemas:<OWNER>:tables and system: invalidations advance generations across sibling instances."""
    shared_store = AsyncCacheStore("memory://", capacity=64, default_ttl=None, key_prefix="goe:scopes:")
    cache_a = ListenerCache(store=shared_store)
    cache_b = ListenerCache(store=shared_store)

    await cache_a.set("schemas:SH:tables", ["SALES"])
    await cache_a.set("schemas:HR:tables", ["EMPLOYEES"])
    await cache_a.set("system:db_unique_name", "ORCL")

    stale_schema_raw = await shared_store.get("d:schemas:SH:tables")
    stale_system_raw = await shared_store.get("d:system:db_unique_name")
    assert stale_schema_raw is not None
    assert stale_system_raw is not None

    await cache_a.invalidate_prefix("schemas:SH:tables")
    assert await cache_b.get("schemas:SH:tables") is None
    assert await cache_b.get("schemas:HR:tables") == ["EMPLOYEES"]
    await shared_store.set("d:schemas:SH:tables", stale_schema_raw, ttl=60.0)
    assert await cache_b.get("schemas:SH:tables") is None

    await cache_a.invalidate_prefix("system:")
    assert await cache_b.get("system:db_unique_name") is None
    await shared_store.set("d:system:db_unique_name", stale_system_raw, ttl=60.0)
    assert await cache_b.get("system:db_unique_name") is None
    await shared_store.aclose()


@pytest.mark.anyio
async def test_listener_cache_shm_native_overflow_overwrite_and_sizing(shm_cache_url: str) -> None:
    """Verify native shm:// overflow arena handles overflow-to-inline overwrites and custom sizing without #c: chunks."""
    assert not hasattr(cache_module, "_CHUNK_HEADER_PREFIX")
    cache = ListenerCache(
        max_entries=128,
        default_ttl_seconds=60.0,
        cache_url=shm_cache_url,
        max_value_bytes=131_072,
        arena_bytes=2 * 1024 * 1024,
    )
    try:
        large_payload = [{"column_name": f"COL_{idx:03d}", "data_type": "VARCHAR2(4000)"} for idx in range(150)]
        await cache.set("tables:SH:SALES:columns", large_payload)
        assert await cache.get("tables:SH:SALES:columns") == large_payload
        assert await cache.store.get("d:tables:SH:SALES:columns#c:0") is None

        await cache.set("tables:SH:SALES:columns", ["SMALL"])
        assert await cache.get("tables:SH:SALES:columns") == ["SMALL"]
        assert await cache.store.get("d:tables:SH:SALES:columns#c:0") is None

        oversized_payload = "x" * 100_000
        await cache.set("tables:SH:SALES:blob", oversized_payload)
        assert await cache.get("tables:SH:SALES:blob") == oversized_payload
    finally:
        await cache.aclose()


@pytest.mark.anyio
async def test_create_app_shutdown_closes_listener_cache() -> None:
    """Verify create_app registers an on_shutdown hook calling resolved_cache.aclose()."""
    cache = ListenerCache(cache_url="memory://")
    aclose_spy = AsyncMock(wraps=cache.aclose)
    store = make_fake_oracle_job_store()
    with (
        patch.object(cache, "aclose", aclose_spy),
        patch("goe.listener.app._default_job_store", store),
    ):
        app = create_app(
            dependencies={
                "listener_cache": Provider.value(cache, key="listener_cache", scope="app"),
                "job_store": Provider.value(store, key="job_store", scope="app"),
            }
        )
        await app.startup()
        await app.shutdown()
    aclose_spy.assert_awaited_once()
