---
type: Task
id: "vertebra-platform-cutover:t05"
chapter_id: null
title: "Migrate Repository UDTs and VTBARROW Extractor"
description: "Replace client-side Oracle UDT reflection in
  OracleRepositoryService with server-side PL/SQL blocks and add VTBARROW
  query_arrow support to OracleArrowStreamExtractor."
worksheet_format: compact
status: stable
state: completed
priority: P1
verification_strategy: behavior_tdd
depends_on:
  - "vertebra-platform-cutover:t04"
read_set:
  - "src/goe/persistence/oracle/oracle_repository.py:65-345"
  - "src/goe/persistence/oracle/oracle_repository.py:514-610"
  - "src/goe/offload/transport/arrow_extractor.py:64-205"
  - "tests/unit/persistence/test_oracle_repository.py:1-160"
  - "tests/unit/offload/transport/test_arrow_extractor.py:1-150"
files:
  - src/goe/persistence/oracle/oracle_repository.py
  - src/goe/offload/transport/arrow_extractor.py
tests:
  - tests/unit/persistence/test_oracle_repository.py
  - tests/unit/offload/transport/test_arrow_extractor.py
estimated_loc: 215
plan_revision: 1
plan_commit: "930a484"
state_revision: 1
claimed_by: null
claimed_at: null
commit: f7726ae
created_at: "2026-12-02T18:25:00Z"
updated_at: "2026-12-02T18:25:00Z"
sources:
  - id: oracle-repo
    resource: "repo:src/goe/persistence/oracle/oracle_repository.py::OracleReposito\
      ryService"
    title: "Oracle OFFLOAD_REPO Persistence Service"
  - id: arrow-ext
    resource: "repo:src/goe/offload/transport/arrow_extractor.py::OracleArrowStream\
      Extractor"
    title: "Streaming Oracle Arrow Batch Extractor"
tags:
  - oracle
  - persistence
  - arrow
  - vertebra
---

# Migrate Repository UDTs and VTBARROW Extractor

## Objective & Scope Boundary

Eliminate client-side `conn.gettype(...)` UDT reflection and `cursor.callproc(...)` in `src/goe/persistence/oracle/oracle_repository.py`. Execute anonymous PL/SQL blocks with scalar binds and `JSON_TABLE` hydration so repository writes work on both `vertebra._oracle` and `python-oracledb`.[^oracle-repo] Add `vertebra._oracle` `query_arrow` (`VTBARROW` shared memory) as the primary path in `OracleArrowStreamExtractor.extract_record_batch_reader`.[^arrow-ext]

## Bounded Read Manifest

- `src/goe/persistence/oracle/oracle_repository.py:65-345`
- `src/goe/persistence/oracle/oracle_repository.py:514-610`
- `src/goe/offload/transport/arrow_extractor.py:64-205`
- `tests/unit/persistence/test_oracle_repository.py:1-160`
- `tests/unit/offload/transport/test_arrow_extractor.py:1-150`

## Contracts & Edge Cases

- In `OracleRepositoryService`, remove `_weak_udt_cache`, `_id_udt_cache`, `_get_ora_type`, `_set_ora_object_attr`, `_build_metadata_ora_object`, and `_build_partitions_ora_object`.
- `set_offload_metadata` executes an anonymous PL/SQL block (`DECLARE v_meta "<REPO_USER>".offload_metadata_ot; BEGIN v_meta := "<REPO_USER>".offload_metadata_ot(...); "<REPO_USER>".offload_repo.save_offload_metadata(:frontend_owner, :frontend_name, v_meta); END;`) binding every `OffloadMetadata.to_repo_binds()` attribute by name and committing on success.
- `start_offload_chunk` serializes `offload_partitions` with `goe.serializers.encode_json` and populates `"<REPO_USER>".offload_partition_ntt` inside PL/SQL via `SELECT "<REPO_USER>".offload_partition_ot(...) BULK COLLECT INTO v_parts FROM JSON_TABLE(:partitions_json, '$[*]' COLUMNS (...))` (initializing an empty `"<REPO_USER>".offload_partition_ntt()` when `offload_partitions` is empty).
- `drop_offload_metadata`, `start_command`, `end_command`, `start_command_step`, `end_command_step`, `start_offload_chunk`, and `end_offload_chunk` execute anonymous `BEGIN ... END;` PL/SQL blocks supporting both `vertebra._oracle` out-bind / `execute` semantics and `oracledb` `cursor.var(int)` out binds.
- In `OracleArrowStreamExtractor.extract_record_batch_reader`, detect `query_arrow` on `conn` (or `getattr(conn, "_client", None)` / `getattr(conn, "raw_connection", None)`), stream Arrow batches via `query_arrow(sql_text, params=binds or {}, batch_size=self._config.batch_size)` normalized through `self.normalize_batch(...)`, return a typed empty `RecordBatchReader` when 0 rows arrive, and retain `fetch_df_batches` / `from_cursor` fallback when `query_arrow` is absent.

## Test Matrix

| Case | Input | Expected Output / Error |
| --- | --- | --- |
| `set_offload_metadata` without `gettype` | `OffloadMetadata` with long predicate CLOB strings on a connection lacking `gettype` | Executes PL/SQL `offload_metadata_ot` constructor block with scalar binds and commits |
| `start_offload_chunk` empty vs populated partitions | `offload_partitions=None` and `offload_partitions=[OffloadSourcePartition(...)]` | Executes PL/SQL `JSON_TABLE` block returning integer `chunk_id` |
| `VTBARROW` primary path | Connection exposing `query_arrow` returning 2 batches | Streams normalized `pa.RecordBatch` items matching `build_expected_arrow_schema` |
| Zero-row `query_arrow` and thick fallback | Empty `query_arrow` cursor vs connection exposing only `fetch_df_batches` | Yields 0 batches with expected schema; falls back to `fetch_df_batches` when `query_arrow` is absent |

## Verification

- `GOOGLE_API_USE_CLIENT_CERTIFICATE=false uv run pytest tests/unit/persistence/test_oracle_repository.py tests/unit/offload/transport/test_arrow_extractor.py -q --tb=short`
- `uv run ruff check src/goe/persistence/oracle/oracle_repository.py src/goe/offload/transport/arrow_extractor.py`
- `uv run mypy src/goe/persistence/oracle/oracle_repository.py src/goe/offload/transport/arrow_extractor.py`

## Acceptance Criteria

- [ ] Maps to R4: `OracleRepositoryService` performs zero `conn.gettype(...)` calls and executes all `OFFLOAD_REPO` writes through PL/SQL blocks.
- [ ] `OracleArrowStreamExtractor.extract_record_batch_reader` uses `query_arrow` (`VTBARROW`) when available and preserves `fetch_df_batches` fallback.
- [ ] Repository and Arrow extractor unit tests, `ruff`, and `mypy` exit `0`.

[^oracle-repo]: `src/goe/persistence/oracle/oracle_repository.py::OracleRepositoryService` — Oracle repository metadata and execution step persistence service.
[^arrow-ext]: `src/goe/offload/transport/arrow_extractor.py::OracleArrowStreamExtractor` — Lazy PyArrow `RecordBatchReader` extractor for Oracle sources.
