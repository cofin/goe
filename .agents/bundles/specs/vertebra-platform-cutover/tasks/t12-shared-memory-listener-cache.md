---
type: Task
id: "vertebra-platform-cutover:t12"
chapter_id: null
title: "Back ListenerCache with Shared-Memory AsyncCacheStore"
description: "Replace OrderedDict storage in ListenerCache with
  vertebra.cache.AsyncCacheStore over shm://goe-listener-cache (with memory://
  and valkey:// support) and cross-worker namespace invalidation."
worksheet_format: compact
status: stable
state: completed
priority: P1
verification_strategy: behavior_tdd
depends_on:
  - "vertebra-platform-cutover:t11"
read_set:
  - "src/goe/listener/cache.py:1-158"
  - "src/goe/listener/config/application.py:34-165"
files:
  - src/goe/listener/cache.py
tests:
  - tests/unit/listener/test_cache.py
estimated_loc: 160
plan_revision: 1
plan_commit: "930a484"
state_revision: 1
claimed_by: null
claimed_at: null
commit: f7726ae
created_at: "2026-12-02T18:25:00Z"
updated_at: "2026-12-02T18:25:00Z"
sources:
  - id: listener-cache
    resource: "repo:src/goe/listener/cache.py::ListenerCache"
    title: "Listener Cache and Execution Event Invalidation Sink"
tags:
  - listener
  - cache
  - shared-memory
  - vertebra
---

# Back ListenerCache with Shared-Memory AsyncCacheStore

## Objective & Scope Boundary

Replace the process-local `OrderedDict` store in `src/goe/listener/cache.py` with `vertebra.cache.AsyncCacheStore`. Default to `shm://goe-listener-cache` on POSIX with `memory://` fallback and `valkey://`/`redis://` support via `OFFLOAD_LISTENER_CACHE_URL`.[^listener-cache] Preserve per-process singleflight coalescing and propagate prefix invalidations across all HTTP and worker instances.

## Bounded Read Manifest

- `src/goe/listener/cache.py:1-158`
- `src/goe/listener/config/application.py:34-165`

## Contracts & Edge Cases

- `ListenerCache.__init__(self, max_entries: int = 2048, default_ttl_seconds: float = 60.0, *, cache_url: str | None = None, store: AsyncCacheStore | None = None)` resolves `cache_url` from `settings.cache_url` when omitted and exposes `@property def store(self) -> AsyncCacheStore`.
- Encode and decode structured Python values through `goe.serializers.encode_json_bytes` / `decode_json` (or `AsyncCacheStore` byte storage) while keeping `get`, `set`, `get_or_load`, `invalidate_prefix`, `invalidate_prefix_sync`, and `clear` signatures intact.
- Maintain namespace generation counters in `AsyncCacheStore` for global, `executions:`, `schemas:<OWNER>`, and `tables:<OWNER>:<TABLE>` scopes alongside prefix deletion. `invalidate_prefix`, `invalidate_prefix_sync`, and `clear` invalidate stale keys across all sibling `ListenerCache` instances.
- Keep `asyncio.Future` singleflight coalescing in `get_or_load` so concurrent callers in the same worker invoke `loader()` once per cache miss.

## Test Matrix

| Case | Input | Expected Output / Error |
| --- | --- | --- |
| TTL and capacity behavior | `set("k1", {"v": 1}, ttl_seconds=0.05)` and `max_entries` bound | Returns `{"v": 1}` before expiry and `None` after TTL elapses |
| Singleflight stampede coalescing | 10 concurrent `get_or_load("schemas:all", loader)` calls | `loader` executes once and all 10 callers receive identical payload |
| Cross-instance invalidation | Two `ListenerCache` instances sharing one `shm://` or `AsyncCacheStore` backend | `cache_a.invalidate_prefix("tables:SH:SALES")` makes `cache_b.get("tables:SH:SALES:columns")` return `None` while keeping `tables:HR:EMP:columns` |
| `ListenerCacheSink` worker thread emit | `sink.emit(SimpleNamespace(kind="step_finished"))` for `sh.sales` | Synchronously invalidates `executions:`, `schemas:SH`, and `tables:SH:SALES` across shared store |

## Verification

- `GOOGLE_API_USE_CLIENT_CERTIFICATE=false uv run pytest tests/unit/listener/test_cache.py -q --tb=short`
- `uv run ruff check src/goe/listener/cache.py tests/unit/listener/test_cache.py`
- `uv run mypy src/goe/listener/cache.py`

## Acceptance Criteria

- [ ] Maps to R9: `ListenerCache` wraps `vertebra.cache.AsyncCacheStore`, exposes `.store`, and removes `OrderedDict` storage.
- [ ] Prefix and sink invalidations propagate across separate `ListenerCache` instances sharing a backing store.
- [ ] `tests/unit/listener/test_cache.py`, `ruff`, and `mypy` exit `0`.

[^listener-cache]: `src/goe/listener/cache.py::ListenerCache` — Singleflight Listener metadata cache and execution invalidation sink.
