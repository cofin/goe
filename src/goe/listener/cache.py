# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Shared-memory AsyncCacheStore cache and execution-event invalidation sink for GOE Listener."""

from __future__ import annotations

import asyncio
import importlib
import logging
import os
import threading
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from typing import Any

import msgspec
from vertebra.cache import AsyncCacheStore, SyncCacheStore

from goe.listener.config.application import settings
from goe.serializers import decode_json, encode_json_bytes
from goe.typing import FrozenBaseStruct

__all__ = (
    "ListenerCache",
    "ListenerCacheSink",
    "get_listener_cache",
)

logger = logging.getLogger(__name__)

_DEFAULT_CACHE_URL = "shm://goe-listener-cache"
_CACHE_KEY_PREFIX = "goe:listener:"
_DATA_PREFIX = "d:"
_GEN_PREFIX = "g:"
_CHUNK_HEADER_PREFIX = b"\x00GOECHUNK:"
_SHM_CHUNK_BYTES = 768
_TRUSTED_STRUCT_MODULE_PREFIX = "goe."


class _CacheEnvelope(FrozenBaseStruct, frozen=True):
    """Serialized cache entry carrying scope generation counters and optional struct type metadata."""

    generations: dict[str, int]
    payload: Any
    struct_type: str | None = None
    is_struct_list: bool = False


class ListenerCache:
    """Shared-memory-capable async cache with namespace generations and per-process singleflight loading."""

    def __init__(
        self,
        max_entries: int = 2048,
        default_ttl_seconds: float = 60.0,
        *,
        cache_url: str | None = None,
        store: AsyncCacheStore | None = None,
    ) -> None:
        """Initialize ListenerCache over an existing AsyncCacheStore or resolved backend URL.

        Args:
            max_entries: Maximum entry capacity forwarded to newly created backing stores.
            default_ttl_seconds: Default entry time-to-live in seconds.
            cache_url: Explicit cache URL (``shm://``, ``memory://``, ``valkey://``, ``redis://``).
                Defaults to ``OFFLOAD_LISTENER_CACHE_URL`` or ``settings.cache_url``.
            store: Optional externally managed ``AsyncCacheStore`` to share across instances.
        """
        self._max_entries = max(1, max_entries)
        self._default_ttl_seconds = float(default_ttl_seconds)
        self._inflight: dict[str, asyncio.Future[Any]] = {}
        self._inflight_lock = asyncio.Lock()
        self._sync_store_lock = threading.Lock()
        self._sync_store: SyncCacheStore | None = None
        if store is not None:
            self._store = store
            self._owns_store = False
            self._cache_url = cache_url or f"{store.scheme}://"
        else:
            resolved_url = _resolve_cache_url(cache_url)
            self._store, self._sync_store, self._cache_url = _build_backing_stores(
                resolved_url,
                capacity=self._max_entries,
            )
            self._owns_store = True

    @property
    def store(self) -> AsyncCacheStore:
        """Return the underlying Vertebra AsyncCacheStore."""
        return self._store

    @property
    def cache_url(self) -> str:
        """Return the active cache backend URL for this instance."""
        return self._cache_url

    async def get(self, key: str) -> Any | None:
        """Return cached value for key if present, unexpired, and current for its namespace generations."""
        raw = await self._read_raw(key)
        if raw is None:
            return None
        try:
            envelope = decode_json(raw, target_type=_CacheEnvelope)
        except Exception:
            await self._delete_data_key(key)
            return None

        scopes = _scopes_for_key(key)
        current_generations = await self._read_generations(scopes)
        for scope, current_gen in current_generations.items():
            if envelope.generations.get(scope, 0) < current_gen:
                await self._delete_data_key(key)
                return None

        return _rehydrate_payload(envelope)

    async def set(
        self,
        key: str,
        value: Any,
        ttl_seconds: float | None = None,
        *,
        expected_generations: Mapping[str, int] | None = None,
    ) -> None:
        """Serialize and store value at key unless namespace generations advanced past expected_generations."""
        ttl = self._default_ttl_seconds if ttl_seconds is None else float(ttl_seconds)
        if ttl <= 0.0:
            await self._delete_data_key(key)
            return
        scopes = _scopes_for_key(key)
        generations = await self._read_generations(scopes)
        if expected_generations is not None:
            for scope, current_gen in generations.items():
                if current_gen > expected_generations.get(scope, 0):
                    return
        encoded = _encode_payload(value, generations)
        await self._write_raw(key, encoded, ttl=ttl)

    async def get_or_load(
        self,
        key: str,
        loader: Callable[[], Awaitable[Any]],
        ttl_seconds: float | None = None,
    ) -> Any:
        """Return cached value or coalesce concurrent misses in this worker into one loader call."""
        cached = await self.get(key)
        if cached is not None:
            return cached

        async with self._inflight_lock:
            existing_future = self._inflight.get(key)
            if existing_future is None:
                cached = await self.get(key)
                if cached is not None:
                    return cached
                loop = asyncio.get_running_loop()
                future: asyncio.Future[Any] = loop.create_future()
                self._inflight[key] = future
                is_leader = True
            else:
                future = existing_future
                is_leader = False

        if not is_leader:
            return await asyncio.shield(future)

        try:
            initial_generations = await self._read_generations(_scopes_for_key(key))
            loaded = await loader()
            await self.set(key, loaded, ttl_seconds=ttl_seconds, expected_generations=initial_generations)
            if not future.done():
                future.set_result(loaded)
            return loaded
        except BaseException as exc:
            if not future.done():
                future.set_exception(exc)
                future.exception()
            raise
        finally:
            async with self._inflight_lock:
                self._inflight.pop(key, None)

    async def invalidate_prefix(self, prefix: str) -> int:
        """Evict keys starting with prefix and advance matching namespace generation counters."""
        removed = await self._store.delete_prefix(f"{_DATA_PREFIX}{prefix}")
        for scope in _scopes_for_prefix(prefix):
            await self._store.incr(f"{_GEN_PREFIX}{scope}", 1)
        return int(removed)

    def invalidate_prefix_sync(self, prefix: str) -> int:
        """Synchronously evict keys starting with prefix and bump namespace generations from worker threads."""
        sync_store = self._get_or_open_sync_store()
        if sync_store is not None:
            removed = sync_store.delete_prefix(f"{_DATA_PREFIX}{prefix}")
            for scope in _scopes_for_prefix(prefix):
                sync_store.incr(f"{_GEN_PREFIX}{scope}", 1)
            return int(removed)
        return _run_coro_sync(self.invalidate_prefix(prefix))

    async def clear(self) -> None:
        """Delete all cached data entries and advance the global generation counter across instances."""
        await self._store.delete_prefix(_DATA_PREFIX)
        await self._store.incr(f"{_GEN_PREFIX}global", 1)

    async def aclose(self) -> None:
        """Release owned asynchronous and synchronous backing store handles."""
        if not self._owns_store:
            return
        await self._store.aclose()
        with self._sync_store_lock:
            if self._sync_store is not None:
                self._sync_store.close()
                self._sync_store = None

    async def _read_generations(self, scopes: tuple[str, ...]) -> dict[str, int]:
        """Fetch current integer generation counters for scopes without mutating missing keys."""
        keys = [f"{_GEN_PREFIX}{scope}" for scope in scopes]
        raw_map = await self._store.get_many(keys)
        generations: dict[str, int] = {}
        for scope, gen_key in zip(scopes, keys, strict=True):
            raw = raw_map.get(gen_key)
            generations[scope] = _parse_generation(raw)
        return generations

    async def _read_raw(self, key: str) -> bytes | None:
        """Read raw JSON envelope bytes for key, reassembling SHM chunks when present."""
        data_key = f"{_DATA_PREFIX}{key}"
        raw = await self._store.get(data_key)
        if raw is None:
            return None
        if not raw.startswith(_CHUNK_HEADER_PREFIX):
            return raw
        chunk_count = _parse_chunk_count(raw)
        if chunk_count <= 0:
            return None
        chunk_keys = [f"{data_key}#c:{idx}" for idx in range(chunk_count)]
        chunks_map = await self._store.get_many(chunk_keys)
        parts: list[bytes] = []
        for chunk_key in chunk_keys:
            part = chunks_map.get(chunk_key)
            if part is None:
                return None
            parts.append(part)
        return b"".join(parts)

    async def _write_raw(self, key: str, payload: bytes, *, ttl: float) -> None:
        """Write raw JSON envelope bytes for key, chunking large payloads and cleaning stale SHM chunks."""
        data_key = f"{_DATA_PREFIX}{key}"
        if self._store.scheme == "shm":
            if len(payload) > _SHM_CHUNK_BYTES:
                prev_raw = await self._store.get(data_key)
                prev_count = (
                    _parse_chunk_count(prev_raw)
                    if prev_raw is not None and prev_raw.startswith(_CHUNK_HEADER_PREFIX)
                    else 0
                )
                chunks = [payload[i : i + _SHM_CHUNK_BYTES] for i in range(0, len(payload), _SHM_CHUNK_BYTES)]
                for idx, chunk in enumerate(chunks):
                    await self._store.set(f"{data_key}#c:{idx}", chunk, ttl=ttl)
                header = _CHUNK_HEADER_PREFIX + f"{len(chunks)}:{len(payload)}".encode("ascii")
                await self._store.set(data_key, header, ttl=ttl)
                for stale_idx in range(len(chunks), prev_count):
                    await self._store.delete(f"{data_key}#c:{stale_idx}")
                return
            await self._store.set(data_key, payload, ttl=ttl)
            await self._store.delete_prefix(f"{data_key}#c:")
            return
        await self._store.set(data_key, payload, ttl=ttl)

    async def _delete_data_key(self, key: str) -> None:
        """Remove the stored data entry and any associated SHM chunks for key."""
        data_key = f"{_DATA_PREFIX}{key}"
        await self._store.delete(data_key)
        if self._store.scheme == "shm":
            await self._store.delete_prefix(f"{data_key}#c:")

    def _get_or_open_sync_store(self) -> SyncCacheStore | None:
        """Return a shared or lazily opened SyncCacheStore for synchronous worker invalidations."""
        if self._sync_store is not None:
            return self._sync_store
        if not self._owns_store:
            return None
        with self._sync_store_lock:
            if self._sync_store is None:
                self._sync_store = SyncCacheStore(
                    self._cache_url,
                    capacity=self._max_entries,
                    default_ttl=None,
                    key_prefix=_CACHE_KEY_PREFIX,
                )
            return self._sync_store


class ListenerCacheSink:
    """Execution event sink that invalidates ListenerCache entries on step completion."""

    def __init__(self, cache: ListenerCache, owner_table: str | None = None) -> None:
        self._cache = cache
        self._owner_table = owner_table.upper() if owner_table else None

    def emit(self, event: Any) -> None:
        """Invalidate execution and table metadata cache entries when steps finish."""
        event_kind = getattr(event, "kind", None) or type(event).__name__
        if event_kind in ("step_finished", "command_finished", "StepFinishedEvent", "CommandFinishedEvent"):
            self._cache.invalidate_prefix_sync("executions:")
            if self._owner_table and "." in self._owner_table:
                owner, table = self._owner_table.split(".", 1)
                self._cache.invalidate_prefix_sync(f"schemas:{owner}")
                self._cache.invalidate_prefix_sync(f"tables:{owner}:{table}")
            else:
                self._cache.invalidate_prefix_sync("schemas:")
                self._cache.invalidate_prefix_sync("tables:")

    def close(self) -> None:
        """No-op close hook satisfying ExecutionSink protocol."""


_default_cache: ListenerCache | None = None


def get_listener_cache() -> ListenerCache:
    """Return the default process-scoped ListenerCache instance."""
    global _default_cache
    if _default_cache is None:
        _default_cache = ListenerCache()
    return _default_cache


def _resolve_cache_url(cache_url: str | None) -> str:
    """Resolve cache backend URL from explicit argument, OFFLOAD_LISTENER_CACHE_URL, or settings.cache_url."""
    explicit = (cache_url or "").strip()
    if explicit:
        return explicit
    env_url = (os.environ.get("OFFLOAD_LISTENER_CACHE_URL") or "").strip()
    if env_url:
        return env_url
    configured = (settings.cache_url or "").strip()
    return configured or _DEFAULT_CACHE_URL


def _build_backing_stores(
    url: str,
    *,
    capacity: int,
) -> tuple[AsyncCacheStore, SyncCacheStore | None, str]:
    """Construct AsyncCacheStore and paired SyncCacheStore with POSIX SHM to memory:// fallback."""
    lower_url = url.lower()
    if lower_url.startswith("shm://"):
        if os.name != "posix":
            logger.warning("POSIX shared memory is unavailable on %s; falling back to memory://", os.name)
            return _build_local_pair("memory://", capacity=capacity)
        try:
            return _build_local_pair(url, capacity=capacity)
        except (OSError, RuntimeError, ImportError) as exc:
            logger.warning("Failed to open shared-memory cache %s (%s); falling back to memory://", url, exc)
            return _build_local_pair("memory://", capacity=capacity)

    if lower_url.startswith("memory://"):
        return _build_local_pair(url, capacity=capacity)

    async_store = AsyncCacheStore(
        url,
        capacity=capacity,
        default_ttl=None,
        key_prefix=_CACHE_KEY_PREFIX,
    )
    return async_store, None, url


def _build_local_pair(url: str, *, capacity: int) -> tuple[AsyncCacheStore, SyncCacheStore, str]:
    """Build a paired SyncCacheStore and AsyncCacheStore sharing local memory or POSIX SHM state."""
    sync_store = SyncCacheStore(
        url,
        capacity=capacity,
        default_ttl=None,
        key_prefix=_CACHE_KEY_PREFIX,
    )
    async_store = AsyncCacheStore.from_sync(sync_store)
    return async_store, sync_store, url


def _scopes_for_key(key: str) -> tuple[str, ...]:
    """Return ordered namespace generation scopes governing key."""
    scopes: list[str] = ["global"]
    if key == "system" or key.startswith("system:"):
        scopes.append("system")
        return tuple(scopes)
    if key == "executions" or key.startswith("executions:"):
        scopes.append("executions")
        return tuple(scopes)
    if key == "schemas" or key.startswith("schemas:"):
        scopes.append("schemas")
        parts = key.split(":")
        if len(parts) >= 2 and parts[1] and parts[1].lower() != "all":
            scopes.append(f"schemas:{parts[1].upper()}")
        return tuple(scopes)
    if key == "tables" or key.startswith("tables:"):
        scopes.append("tables")
        parts = key.split(":")
        if len(parts) >= 2 and parts[1]:
            owner = parts[1].upper()
            scopes.append(f"tables:{owner}")
            if len(parts) >= 3 and parts[2]:
                scopes.append(f"tables:{owner}:{parts[2].upper()}")
        return tuple(scopes)
    return tuple(scopes)


def _scopes_for_prefix(prefix: str) -> tuple[str, ...]:
    """Return namespace generation scopes that must advance when invalidating prefix."""
    if not prefix:
        return ("global",)
    if prefix == "system" or prefix.startswith("system:"):
        return ("system",)
    if prefix in ("executions", "executions:"):
        return ("executions",)
    if prefix in ("schemas", "schemas:"):
        return ("schemas",)
    if prefix.startswith("schemas:"):
        parts = prefix[len("schemas:") :].split(":")
        owner = parts[0].upper()
        if owner and owner != "ALL":
            return (f"schemas:{owner}",)
        return ()
    if prefix in ("tables", "tables:"):
        return ("tables",)
    if prefix.startswith("tables:"):
        parts = prefix[len("tables:") :].split(":")
        owner = parts[0].upper() if parts else ""
        if owner and (len(parts) == 1 or (len(parts) == 2 and parts[1] == "")):
            return (f"tables:{owner}",)
        if owner and len(parts) >= 2 and parts[1]:
            table = parts[1].upper()
            return (f"tables:{owner}:{table}",)
        return ()
    return ()


def _parse_generation(raw: bytes | None) -> int:
    """Parse an integer generation counter from store bytes, defaulting to 0 when absent or invalid."""
    if raw is None:
        return 0
    try:
        return int(raw.decode("ascii").strip(), 10)
    except (UnicodeDecodeError, ValueError):
        return 0


def _parse_chunk_count(header: bytes) -> int:
    """Parse the chunk count from an SHM chunked-value manifest header."""
    body = header[len(_CHUNK_HEADER_PREFIX) :].decode("ascii", "replace")
    count_str, _, _ = body.partition(":")
    return int(count_str) if count_str.isdigit() else 0


def _qualname_if_trusted_struct(cls: type[Any]) -> str | None:
    """Return a module:qualname tag for top-level goe.* msgspec.Struct classes."""
    if not issubclass(cls, msgspec.Struct):
        return None
    if not cls.__module__.startswith(_TRUSTED_STRUCT_MODULE_PREFIX):
        return None
    if "<locals>" in cls.__qualname__:
        return None
    return f"{cls.__module__}:{cls.__qualname__}"


def _resolve_trusted_struct(type_tag: str) -> type[msgspec.Struct] | None:
    """Resolve a previously recorded goe.* msgspec.Struct type tag safely."""
    module_name, sep, qualname = type_tag.partition(":")
    if not sep or not module_name.startswith(_TRUSTED_STRUCT_MODULE_PREFIX):
        return None
    try:
        obj: Any = importlib.import_module(module_name)
        for attr in qualname.split("."):
            obj = getattr(obj, attr)
    except Exception:
        return None
    if isinstance(obj, type) and issubclass(obj, msgspec.Struct):
        return obj
    return None


def _encode_payload(value: Any, generations: dict[str, int]) -> bytes:
    """Serialize value and scope generations into UTF-8 JSON bytes via goe.serializers."""
    struct_type: str | None = None
    is_struct_list = False
    if isinstance(value, msgspec.Struct):
        struct_type = _qualname_if_trusted_struct(type(value))
    elif (
        isinstance(value, list)
        and value
        and isinstance(value[0], msgspec.Struct)
        and all(type(item) is type(value[0]) for item in value)
    ):
        struct_type = _qualname_if_trusted_struct(type(value[0]))
        is_struct_list = struct_type is not None

    envelope = _CacheEnvelope(
        generations=generations,
        payload=value,
        struct_type=struct_type,
        is_struct_list=is_struct_list,
    )
    return encode_json_bytes(envelope)


def _rehydrate_payload(envelope: _CacheEnvelope) -> Any:
    """Restore cached payload primitives or trusted goe.* msgspec.Struct instances."""
    if envelope.struct_type is None:
        return envelope.payload
    cls = _resolve_trusted_struct(envelope.struct_type)
    if cls is None:
        return envelope.payload
    encoded_payload = encode_json_bytes(envelope.payload)
    if envelope.is_struct_list:
        target: Any = list[cls]  # type: ignore[valid-type]
        return decode_json(encoded_payload, target_type=target)
    return decode_json(encoded_payload, target_type=cls)


def _run_coro_sync[T](coro: Coroutine[Any, Any, T]) -> T:
    """Execute an async coroutine synchronously whether or not an event loop is running on this thread."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)

    result_box: list[T] = []
    error_box: list[BaseException] = []

    def _runner() -> None:
        try:
            result_box.append(asyncio.run(coro))
        except BaseException as exc:
            error_box.append(exc)

    thread = threading.Thread(target=_runner, daemon=True)
    thread.start()
    thread.join()
    if error_box:
        raise error_box[0]
    return result_box[0]
