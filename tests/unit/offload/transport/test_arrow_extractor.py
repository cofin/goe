# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Behavioral unit tests for OracleArrowStreamExtractor lazy RecordBatchReader extraction."""

import base64
import gc
import math
import os
from collections.abc import Iterator
from contextlib import contextmanager
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pyarrow as pa
import pytest
from vertebra._vertebra import ArrowCursor as RustArrowCursor
from vertebra.db.arrow import ArrowCursor

from goe.offload.offload_messages import OffloadMessages
from goe.offload.oracle.oracle_offload_transport_rdbms_api import OffloadTransportOracleApi
from goe.offload.schema.column_spec import (
    ORACLE_TYPE_TIMESTAMP_LOCAL_TZ,
    PARQUET_TYPE_BINARY,
    PARQUET_TYPE_DOUBLE,
    PARQUET_TYPE_INT64,
    PARQUET_TYPE_STRING,
    ColumnDialect,
    ColumnSpec,
)
from goe.offload.transport.arrow_extractor import (
    ArrowExtractionConfig,
    OracleArrowStreamExtractor,
)
from tests.unit.test_functions import FAKE_ORACLE_BQ_ENV, build_mock_options


class _FakeOracleDataFrame:
    """Fake OracleDataFrame exposing the Arrow PyCapsule __arrow_c_stream__ protocol."""

    def __init__(self, batch: pa.RecordBatch) -> None:
        self._batch = batch

    def __arrow_c_stream__(self, requested_schema: object = None) -> object:
        reader = pa.RecordBatchReader.from_batches(self._batch.schema, [self._batch])
        return reader.__arrow_c_stream__(requested_schema)


def test_arrow_extractor_streams_batches_lazily_without_eager_materialization() -> None:
    """extract_record_batch_reader pulls at most the first batch on construction and streams on demand."""
    pulled_batches = 0
    schema = pa.schema([("ID", pa.int64()), ("NAME", pa.string())])

    def df_generator() -> Iterator[_FakeOracleDataFrame]:
        nonlocal pulled_batches
        for idx in range(3):
            pulled_batches += 1
            batch = pa.RecordBatch.from_arrays(
                [pa.array([idx * 10 + 1, idx * 10 + 2], type=pa.int64()), pa.array(["a", "b"], type=pa.string())],
                schema=schema,
            )
            yield _FakeOracleDataFrame(batch)

    conn = MagicMock()
    conn.fetch_df_batches.return_value = df_generator()
    staging_cols = [
        ColumnSpec(ColumnDialect.PARQUET, "ID", PARQUET_TYPE_INT64),
        ColumnSpec(ColumnDialect.PARQUET, "NAME", PARQUET_TYPE_STRING),
    ]
    extractor = OracleArrowStreamExtractor(ArrowExtractionConfig(batch_size=2))
    reader = extractor.extract_record_batch_reader(conn, "SELECT id, name FROM t", None, staging_cols)
    assert pulled_batches == 1

    first = next(reader)
    assert first.num_rows == 2
    assert pulled_batches == 1

    second = next(reader)
    assert second.num_rows == 2
    assert pulled_batches == 2

    third = next(reader)
    assert third.num_rows == 2
    assert pulled_batches == 3


def test_arrow_extractor_preserves_decimal128_intervals_timestamptz_lobs_and_nanoseconds() -> None:
    """normalize_batch preserves decimal128(38, 9), large LOBs, intervals, nanosecond timestamps, and NaN scrubbing."""
    large_clob = "X" * (130 * 1024)
    large_blob = b"\xab" * (130 * 1024)
    raw_b64 = base64.b64encode(b"raw-bytes-payload").decode("ascii")

    raw_schema = pa.schema(
        [
            pa.field("DEC38", pa.decimal128(38, 9)),
            pa.field("UNBOUNDED_NUM", pa.string()),
            pa.field("INT_YM", pa.string()),
            pa.field("INT_DS", pa.string()),
            pa.field("TS_TZ", pa.string()),
            pa.field("TS_LTZ", pa.string()),
            pa.field("TS_NANO", pa.string()),
            pa.field("CLOB_COL", pa.string()),
            pa.field("BLOB_COL", pa.binary()),
            pa.field("RAW_B64", pa.string()),
            pa.field("DBL_COL", pa.float64()),
        ]
    )
    raw_batch = pa.RecordBatch.from_arrays(
        [
            pa.array([Decimal("12345678901234567890123456789.123456789"), None], type=pa.decimal128(38, 9)),
            pa.array(["99999999999999999999999999999999999999999", None], type=pa.string()),
            pa.array(["+0123-06", None], type=pa.string()),
            pa.array(["+00012 05:06:07.123456", None], type=pa.string()),
            pa.array(["2026-10-24 12:34:56.123456 +00:00", None], type=pa.string()),
            pa.array(["2026-10-24 12:34:56.", None], type=pa.string()),
            pa.array(["2026-10-24 12:34:56.123456789", None], type=pa.string()),
            pa.array([large_clob, None], type=pa.string()),
            pa.array([large_blob, None], type=pa.binary()),
            pa.array([raw_b64, None], type=pa.string()),
            pa.array([math.nan, 42.5], type=pa.float64()),
        ],
        schema=raw_schema,
    )
    staging_cols = [
        ColumnSpec(ColumnDialect.PARQUET, "DEC38", PARQUET_TYPE_STRING),
        ColumnSpec(ColumnDialect.PARQUET, "UNBOUNDED_NUM", PARQUET_TYPE_STRING),
        ColumnSpec(ColumnDialect.PARQUET, "INT_YM", PARQUET_TYPE_STRING),
        ColumnSpec(ColumnDialect.PARQUET, "INT_DS", PARQUET_TYPE_STRING),
        ColumnSpec(ColumnDialect.PARQUET, "TS_TZ", PARQUET_TYPE_STRING),
        ColumnSpec(ColumnDialect.PARQUET, "TS_LTZ", PARQUET_TYPE_STRING),
        ColumnSpec(ColumnDialect.PARQUET, "TS_NANO", PARQUET_TYPE_STRING),
        ColumnSpec(ColumnDialect.PARQUET, "CLOB_COL", PARQUET_TYPE_STRING),
        ColumnSpec(ColumnDialect.PARQUET, "BLOB_COL", PARQUET_TYPE_BINARY),
        ColumnSpec(ColumnDialect.PARQUET, "RAW_B64", PARQUET_TYPE_BINARY),
        ColumnSpec(ColumnDialect.PARQUET, "DBL_COL", PARQUET_TYPE_DOUBLE),
    ]
    source_cols = [
        SimpleNamespace(name=col.name, data_type=(ORACLE_TYPE_TIMESTAMP_LOCAL_TZ if col.name == "TS_LTZ" else "OTHER"))
        for col in staging_cols
    ]

    conn = MagicMock()
    conn.fetch_df_batches.return_value = [_FakeOracleDataFrame(raw_batch)]

    extractor = OracleArrowStreamExtractor(
        ArrowExtractionConfig(
            nan_values_as_null=True,
            base64_columns=frozenset({"RAW_B64"}),
        )
    )
    reader = extractor.extract_record_batch_reader(
        conn,
        "SELECT * FROM t",
        None,
        staging_cols,
        source_columns=source_cols,
    )
    table = reader.read_all()
    assert table.num_rows == 2
    assert table.schema.field("DEC38").type == pa.decimal128(38, 9)
    rows = table.to_pylist()
    assert rows[0]["DEC38"] == Decimal("12345678901234567890123456789.123456789")
    assert rows[0]["TS_LTZ"] == "2026-10-24 12:34:56"
    assert rows[0]["TS_NANO"] == "2026-10-24 12:34:56.123456789"
    assert len(rows[0]["CLOB_COL"]) == 130 * 1024
    assert len(rows[0]["BLOB_COL"]) == 130 * 1024
    assert rows[0]["RAW_B64"] == b"raw-bytes-payload"
    assert rows[0]["DBL_COL"] is None
    assert rows[1]["DBL_COL"] == 42.5


def test_arrow_extractor_returns_typed_empty_reader_for_zero_rows() -> None:
    """A 0-row query returns a typed pa.RecordBatchReader with num_rows == 0."""
    conn = MagicMock()
    conn.fetch_df_batches.return_value = []
    staging_cols = [
        ColumnSpec(ColumnDialect.PARQUET, "ID", PARQUET_TYPE_INT64),
        ColumnSpec(ColumnDialect.PARQUET, "NAME", PARQUET_TYPE_STRING),
    ]
    extractor = OracleArrowStreamExtractor()
    reader = extractor.extract_record_batch_reader(conn, "SELECT id, name FROM t WHERE 1=0", None, staging_cols)
    table = reader.read_all()
    assert table.num_rows == 0
    assert table.schema.names == ["ID", "NAME"]
    assert table.schema.field("ID").type == pa.int64()
    assert table.schema.field("NAME").type == pa.string()


@pytest.mark.parametrize("wrapper_kind", ["direct", "_client", "raw_connection"])
def test_arrow_extractor_vtbarrow_query_arrow_primary_path_streams_normalized_batches(wrapper_kind: str) -> None:
    """extract_record_batch_reader prefers query_arrow (VTBARROW) and normalizes multi-batch streams."""
    raw_schema = pa.schema([("id", pa.int32()), ("name", pa.string())])
    batch_one = pa.record_batch([pa.array([1, 2], type=pa.int32()), pa.array(["alpha", "beta"])], schema=raw_schema)
    batch_two = pa.record_batch([pa.array([3, 4], type=pa.int32()), pa.array(["gamma", "delta"])], schema=raw_schema)
    sink = pa.BufferOutputStream()
    with pa.ipc.new_stream(sink, raw_schema) as writer:
        writer.write_batch(batch_one)
        writer.write_batch(batch_two)
    arrow_cursor = ArrowCursor(sink.getvalue().to_pybytes())

    captured_calls: list[tuple[str, dict[str, object], int]] = []

    def _query_arrow(sql: str, params: dict[str, object] | None = None, *, batch_size: int = 8192) -> ArrowCursor:
        captured_calls.append((sql, dict(params or {}), batch_size))
        return arrow_cursor

    leaf = SimpleNamespace(query_arrow=_query_arrow)
    if wrapper_kind == "direct":
        conn: object = leaf
    elif wrapper_kind == "_client":
        conn = SimpleNamespace(_client=leaf)
    else:
        conn = SimpleNamespace(raw_connection=leaf)

    staging_cols = [
        ColumnSpec(ColumnDialect.PARQUET, "ID", PARQUET_TYPE_INT64),
        ColumnSpec(ColumnDialect.PARQUET, "NAME", PARQUET_TYPE_STRING),
    ]
    extractor = OracleArrowStreamExtractor(ArrowExtractionConfig(batch_size=2))
    reader = extractor.extract_record_batch_reader(
        conn,
        "SELECT id, name FROM t WHERE id > :min_id",
        {"min_id": 0},
        staging_cols,
    )

    assert captured_calls == [("SELECT id, name FROM t WHERE id > :min_id", {"min_id": 0}, 2)]
    batches = list(reader)
    assert len(batches) == 2
    expected_schema = extractor.build_expected_arrow_schema(staging_cols)
    assert batches[0].schema == expected_schema
    assert batches[1].schema == expected_schema
    assert batches[0].to_pylist() == [{"ID": 1, "NAME": "alpha"}, {"ID": 2, "NAME": "beta"}]
    assert batches[1].to_pylist() == [{"ID": 3, "NAME": "gamma"}, {"ID": 4, "NAME": "delta"}]


def test_arrow_extractor_zero_row_query_arrow_and_thick_fallback() -> None:
    """Empty query_arrow returns 0 batches with target schema; missing query_arrow falls back to fetch_df_batches."""
    staging_cols = [
        ColumnSpec(ColumnDialect.PARQUET, "ID", PARQUET_TYPE_INT64),
        ColumnSpec(ColumnDialect.PARQUET, "NAME", PARQUET_TYPE_STRING),
    ]
    extractor = OracleArrowStreamExtractor(ArrowExtractionConfig(batch_size=4))

    empty_cursor = ArrowCursor(b"", rows=(), columns=("ID", "NAME"), row_count=0)
    vtbarrow_conn = SimpleNamespace(query_arrow=lambda sql, params=None, *, batch_size=8192: empty_cursor)
    empty_reader = extractor.extract_record_batch_reader(
        vtbarrow_conn,
        "SELECT id, name FROM t WHERE 1=0",
        None,
        staging_cols,
    )
    assert list(empty_reader) == []
    assert empty_reader.schema == extractor.build_expected_arrow_schema(staging_cols)

    fallback_schema = pa.schema([("ID", pa.int64()), ("NAME", pa.string())])
    fallback_batch = pa.record_batch([pa.array([10], type=pa.int64()), pa.array(["fallback"])], schema=fallback_schema)
    thick_conn = SimpleNamespace(
        fetch_df_batches=lambda **kwargs: [_FakeOracleDataFrame(fallback_batch)],
    )
    fallback_reader = extractor.extract_record_batch_reader(
        thick_conn,
        "SELECT id, name FROM t",
        {"p": 1},
        staging_cols,
    )
    fallback_table = fallback_reader.read_all()
    assert fallback_table.to_pylist() == [{"ID": 10, "NAME": "fallback"}]


def test_oracle_transport_api_arrow_batch_extraction_uses_pure_rust_query_arrow() -> None:
    """OffloadTransportOracleApi.arrow_batch_extraction uses VTBARROW query_arrow without requiring fetch_df_batches."""
    raw_schema = pa.schema([("id", pa.int32()), ("name", pa.string())])
    batch = pa.record_batch([pa.array([7, 8], type=pa.int32()), pa.array(["x", "y"])], schema=raw_schema)
    sink = pa.BufferOutputStream()
    with pa.ipc.new_stream(sink, raw_schema) as writer:
        writer.write_batch(batch)
    ipc_bytes = sink.getvalue().to_pybytes()

    setup_executed: list[str] = []
    setup_cursor = MagicMock()
    setup_cursor.execute.side_effect = lambda stmt, *_a, **_kw: setup_executed.append(stmt)
    query_arrow_calls: list[tuple[str, dict[str, object], int]] = []
    arrow_closed = 0

    class _TrackingArrowCursor:
        def __init__(self) -> None:
            self._inner = ArrowCursor(ipc_bytes)

        def __arrow_c_stream__(self, requested_schema: object = None) -> object:
            return self._inner.__arrow_c_stream__(requested_schema)

        def close(self) -> None:
            nonlocal arrow_closed
            arrow_closed += 1
            self._inner.close()

    class _PureRustTtcConnection:
        def cursor(self) -> MagicMock:
            return setup_cursor

        def query_arrow(
            self,
            sql: str,
            params: dict[str, object] | None = None,
            *,
            batch_size: int = 8192,
        ) -> _TrackingArrowCursor:
            query_arrow_calls.append((sql, dict(params or {}), batch_size))
            return _TrackingArrowCursor()

    ttc_conn = _PureRustTtcConnection()
    assert not hasattr(ttc_conn, "fetch_df_batches")

    @contextmanager
    def _fake_session(module: str, action: str, *, isolate_session: bool = False) -> Iterator[_PureRustTtcConnection]:
        del module, action, isolate_session
        yield ttc_conn

    fake_registry = SimpleNamespace(app_transport_session=_fake_session)
    options = build_mock_options(FAKE_ORACLE_BQ_ENV)
    staging_cols = [
        ColumnSpec(ColumnDialect.PARQUET, "ID", PARQUET_TYPE_INT64),
        ColumnSpec(ColumnDialect.PARQUET, "NAME", PARQUET_TYPE_STRING),
    ]
    with patch(
        "goe.offload.oracle.oracle_offload_transport_rdbms_api.OracleDatabaseRegistry.for_options",
        return_value=fake_registry,
    ):
        api = OffloadTransportOracleApi("SH", "SALES", options, OffloadMessages(), dry_run=False)
        with api.arrow_batch_extraction(
            staging_cols,
            "SELECT id, name FROM sh.sales WHERE id > :min_id",
            {"min_id": 5},
            256,
            True,
            ["ALTER SESSION SET TIME_ZONE = 'UTC'"],
        ) as reader:
            rows = reader.read_all().to_pylist()

    assert setup_executed == ["ALTER SESSION SET TIME_ZONE = 'UTC'"]
    assert query_arrow_calls == [("SELECT id, name FROM sh.sales WHERE id > :min_id", {"min_id": 5}, 256)]
    assert rows == [{"ID": 7, "NAME": "x"}, {"ID": 8, "NAME": "y"}]
    assert arrow_closed == 1
    setup_cursor.close.assert_called_once_with()


@pytest.mark.parametrize("binds", [None, {"min_id": 1}])
def test_arrow_extractor_connection_cursor_fallback_streams_and_closes_cursor(
    binds: dict[str, int] | None,
) -> None:
    """_extract_from_connection_cursor executes binds, streams rows, and closes cursor on completion and errors."""
    staging_cols = [
        ColumnSpec(ColumnDialect.PARQUET, "ID", PARQUET_TYPE_INT64),
        ColumnSpec(ColumnDialect.PARQUET, "NAME", PARQUET_TYPE_STRING),
    ]
    extractor = OracleArrowStreamExtractor(ArrowExtractionConfig(batch_size=2))

    executed: list[tuple[object, ...]] = []
    close_calls = 0

    class _Cursor:
        def __init__(self, chunks: list[list[tuple[int, str]]]) -> None:
            self._chunks = list(chunks)

        def execute(self, *args: object) -> None:
            executed.append(args)

        def fetchmany(self, size: int = 2) -> list[tuple[int, str]]:
            del size
            return self._chunks.pop(0) if self._chunks else []

        def close(self) -> None:
            nonlocal close_calls
            close_calls += 1

    cursor = _Cursor([[(1, "a"), (2, "b")], [(3, "c")]])
    conn = SimpleNamespace(cursor=lambda: cursor)

    reader = extractor.extract_record_batch_reader(conn, "SELECT id, name FROM t", binds, staging_cols)
    rows = reader.read_all().to_pylist()
    assert rows == [{"ID": 1, "NAME": "a"}, {"ID": 2, "NAME": "b"}, {"ID": 3, "NAME": "c"}]
    assert executed == ([("SELECT id, name FROM t", binds)] if binds else [("SELECT id, name FROM t",)])
    assert close_calls == 1
    del reader
    gc.collect()
    assert close_calls == 1


def test_arrow_extractor_connection_cursor_closes_on_execute_from_cursor_and_unconsumed_gc() -> None:
    """Connection cursor fallback closes cursor on execute error, from_cursor error, and unconsumed reader GC."""
    staging_cols = [
        ColumnSpec(ColumnDialect.PARQUET, "ID", PARQUET_TYPE_INT64),
        ColumnSpec(ColumnDialect.PARQUET, "NAME", PARQUET_TYPE_STRING),
    ]
    extractor = OracleArrowStreamExtractor(ArrowExtractionConfig(batch_size=2))

    exec_err_cursor = MagicMock()
    exec_err_cursor.execute.side_effect = RuntimeError("ORA-00942")
    with pytest.raises(RuntimeError, match="ORA-00942"):
        extractor.extract_record_batch_reader(
            SimpleNamespace(cursor=lambda: exec_err_cursor),
            "SELECT id, name FROM missing",
            None,
            staging_cols,
        )
    exec_err_cursor.close.assert_called_once_with()

    from_cursor_err = MagicMock()
    with (
        patch.object(extractor, "from_cursor", side_effect=RuntimeError("schema failure")),
        pytest.raises(RuntimeError, match="schema failure"),
    ):
        extractor.extract_record_batch_reader(
            SimpleNamespace(cursor=lambda: from_cursor_err),
            "SELECT id, name FROM t",
            None,
            staging_cols,
        )
    from_cursor_err.close.assert_called_once_with()

    unconsumed_cursor = MagicMock()
    unconsumed_reader = extractor.extract_record_batch_reader(
        SimpleNamespace(cursor=lambda: unconsumed_cursor),
        "SELECT id, name FROM t",
        None,
        staging_cols,
    )
    unconsumed_cursor.close.assert_not_called()
    del unconsumed_reader
    gc.collect()
    unconsumed_cursor.close.assert_called_once_with()


@pytest.mark.parametrize(
    "case", ["complete", "empty_row_count", "empty_stream", "iter_error", "batch0_normalize_error"]
)
def test_arrow_extractor_query_arrow_closes_resource_across_lifecycle_outcomes(case: str) -> None:
    """_extract_from_query_arrow closes arrow_result exactly once on completion, empty streams, and batch-0 errors."""
    staging_cols = [
        ColumnSpec(ColumnDialect.PARQUET, "ID", PARQUET_TYPE_INT64),
        ColumnSpec(ColumnDialect.PARQUET, "NAME", PARQUET_TYPE_STRING),
    ]
    extractor = OracleArrowStreamExtractor(ArrowExtractionConfig(batch_size=2))
    raw_schema = pa.schema([("ID", pa.int64()), ("NAME", pa.string())])
    sample_batch = pa.record_batch([pa.array([1], type=pa.int64()), pa.array(["ok"])], schema=raw_schema)
    close_calls = 0

    class _SpyArrowResult:
        def __init__(self, *, row_count: int | None = None, batches: list[pa.RecordBatch] | None = None) -> None:
            if row_count is not None:
                self.row_count = row_count
            self._batches = list(batches or [])

        def __iter__(self) -> Iterator[pa.RecordBatch]:
            if case == "iter_error":
                raise RuntimeError("stream read error")
            return iter(self._batches)

        def close(self) -> None:
            nonlocal close_calls
            close_calls += 1

    if case == "empty_row_count":
        result_obj = _SpyArrowResult(row_count=0)
    elif case == "empty_stream":
        result_obj = _SpyArrowResult(batches=[])
    else:
        result_obj = _SpyArrowResult(batches=[sample_batch])

    conn = SimpleNamespace(query_arrow=lambda sql, params=None, *, batch_size=8192: result_obj)

    if case == "iter_error":
        with pytest.raises(RuntimeError, match="stream read error"):
            extractor.extract_record_batch_reader(conn, "SELECT id, name FROM t", None, staging_cols)
        assert close_calls == 1
        return

    if case == "batch0_normalize_error":
        with (
            patch.object(extractor, "normalize_batch", side_effect=ValueError("bad batch 0")),
            pytest.raises(ValueError, match="bad batch 0"),
        ):
            extractor.extract_record_batch_reader(conn, "SELECT id, name FROM t", None, staging_cols)
        assert close_calls == 1
        return

    reader = extractor.extract_record_batch_reader(conn, "SELECT id, name FROM t", None, staging_cols)
    list(reader)
    assert close_calls == 1
    del reader
    gc.collect()
    assert close_calls == 1


def test_arrow_extractor_query_arrow_closes_unconsumed_reader_on_gc() -> None:
    """An unconsumed RecordBatchReader returned from query_arrow closes arrow_result on garbage collection."""
    staging_cols = [
        ColumnSpec(ColumnDialect.PARQUET, "ID", PARQUET_TYPE_INT64),
        ColumnSpec(ColumnDialect.PARQUET, "NAME", PARQUET_TYPE_STRING),
    ]
    extractor = OracleArrowStreamExtractor(ArrowExtractionConfig(batch_size=2))
    raw_schema = pa.schema([("ID", pa.int64()), ("NAME", pa.string())])
    sample_batch = pa.record_batch([pa.array([1], type=pa.int64()), pa.array(["ok"])], schema=raw_schema)
    close_calls = 0

    class _SpyArrowResult:
        def __iter__(self) -> Iterator[pa.RecordBatch]:
            return iter([sample_batch])

        def close(self) -> None:
            nonlocal close_calls
            close_calls += 1

    conn = SimpleNamespace(query_arrow=lambda sql, params=None, *, batch_size=8192: _SpyArrowResult())
    reader = extractor.extract_record_batch_reader(conn, "SELECT id, name FROM t", None, staging_cols)
    assert close_calls == 0
    del reader
    gc.collect()
    assert close_calls == 1


@pytest.mark.parametrize("mode", ["consume", "gc_unconsumed", "direct_drop", "unconsumed_capsule"])
def test_native_rust_arrow_cursor_cleans_up_dev_shm(mode: str) -> None:
    """Native vertebra._vertebra.ArrowCursor unlinks /dev/shm on close, reader GC, drop, and unconsumed capsule."""
    raw_schema = pa.schema([("id", pa.int32()), ("name", pa.string())])
    batch = pa.record_batch([pa.array([1, 2], type=pa.int32()), pa.array(["a", "b"])], schema=raw_schema)
    sink = pa.BufferOutputStream()
    with pa.ipc.new_stream(sink, raw_schema) as writer:
        writer.write_batch(batch)
    ipc_bytes = sink.getvalue().to_pybytes()

    shm_name = f"/vtb-extractor-{mode}-{os.getpid()}"
    shm_path = f"/dev/shm{shm_name}"
    rust_cursor = RustArrowCursor.write_ipc_to_shm(shm_name, ipc_bytes, 2)
    assert os.path.exists(shm_path)

    if mode == "direct_drop":
        del rust_cursor
        gc.collect()
        assert not os.path.exists(shm_path)
        return

    if mode == "unconsumed_capsule":
        capsule = rust_cursor.__arrow_c_stream__()
        del rust_cursor
        del capsule
        gc.collect()
        assert not os.path.exists(shm_path)
        return

    staging_cols = [
        ColumnSpec(ColumnDialect.PARQUET, "ID", PARQUET_TYPE_INT64),
        ColumnSpec(ColumnDialect.PARQUET, "NAME", PARQUET_TYPE_STRING),
    ]
    extractor = OracleArrowStreamExtractor(ArrowExtractionConfig(batch_size=2))
    cursors = [rust_cursor]
    conn = SimpleNamespace(query_arrow=lambda sql, params=None, *, batch_size=8192: cursors.pop())
    reader = extractor.extract_record_batch_reader(conn, "SELECT id, name FROM t", None, staging_cols)
    if mode == "consume":
        assert reader.read_all().to_pylist() == [{"ID": 1, "NAME": "a"}, {"ID": 2, "NAME": "b"}]
        assert not os.path.exists(shm_path)
        return

    del rust_cursor
    del reader
    gc.collect()
    assert not os.path.exists(shm_path)
