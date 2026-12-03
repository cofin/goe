# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Behavioral unit tests for ArrowParquetStagingWriter and ArrowAvroStagingWriter."""

import base64
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import avro.datafile
import avro.io
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from vertebra.db import OperationalError

from goe.offload.schema.column_spec import PARQUET_TYPE_INT64, PARQUET_TYPE_STRING, ColumnDialect, ColumnSpec
from goe.offload.staging.arrow_writers import (
    ArrowAvroStagingWriter,
    ArrowParquetStagingWriter,
)
from goe.offload.transport.duckdb import (
    DuckDBEngine,
    DuckDBSessionConfig,
    ParquetWriteOptions,
)
from goe.util.module_loader import import_optional


def test_arrow_parquet_staging_writer_streams_three_batches_via_load_from_arrow_and_drops_table(
    tmp_path: Path,
) -> None:
    """ArrowParquetStagingWriter streams 3 Arrow batches with decimal/timestamp columns and drops staging table."""
    engine = DuckDBEngine(
        DuckDBSessionConfig(
            execution_key="apw_multi",
            parallelism=1,
            temp_directory=str(tmp_path / "spill"),
        )
    )
    client = engine.open()
    try:
        schema = pa.schema(
            [
                pa.field("ID", pa.int64(), nullable=False),
                pa.field("AMOUNT", pa.decimal128(18, 4), nullable=True),
                pa.field("CREATED_AT", pa.timestamp("us", tz="UTC"), nullable=True),
                pa.field("NAME", pa.string(), nullable=True),
            ]
        )
        t0 = datetime(2026, 1, 15, 10, 30, 0, tzinfo=UTC)
        t1 = datetime(2026, 2, 20, 14, 45, 12, 500000, tzinfo=UTC)
        t2 = datetime(2026, 3, 25, 0, 0, 0, tzinfo=UTC)
        batches = [
            pa.RecordBatch.from_arrays(
                [
                    pa.array([1, 2], type=pa.int64()),
                    pa.array([Decimal("1250.5000"), None], type=pa.decimal128(18, 4)),
                    pa.array([t0, None], type=pa.timestamp("us", tz="UTC")),
                    pa.array(["alpha", "beta"], type=pa.string()),
                ],
                schema=schema,
            ),
            pa.RecordBatch.from_arrays(
                [
                    pa.array([3, 4], type=pa.int64()),
                    pa.array([Decimal("-42.1250"), Decimal("0.0001")], type=pa.decimal128(18, 4)),
                    pa.array([t1, t2], type=pa.timestamp("us", tz="UTC")),
                    pa.array(["gamma", None], type=pa.string()),
                ],
                schema=schema,
            ),
            pa.RecordBatch.from_arrays(
                [
                    pa.array([5], type=pa.int64()),
                    pa.array([Decimal("99999999999999.9999")], type=pa.decimal128(18, 4)),
                    pa.array([t2], type=pa.timestamp("us", tz="UTC")),
                    pa.array(["omega"], type=pa.string()),
                ],
                schema=schema,
            ),
        ]
        reader = pa.RecordBatchReader.from_batches(schema, iter(batches))
        out_file = tmp_path / "part-00000.parquet"
        writer = ArrowParquetStagingWriter(
            engine,
            write_options=ParquetWriteOptions(compression="SNAPPY", per_thread_output=False),
        )
        manifest = writer.write(reader, target_uri=out_file)
        assert manifest.total_rows == 5
        table = pq.read_table(out_file)
        assert sorted(table.to_pylist(), key=lambda row: row["ID"]) == [
            {"ID": 1, "AMOUNT": Decimal("1250.5000"), "CREATED_AT": t0, "NAME": "alpha"},
            {"ID": 2, "AMOUNT": None, "CREATED_AT": None, "NAME": "beta"},
            {"ID": 3, "AMOUNT": Decimal("-42.1250"), "CREATED_AT": t1, "NAME": "gamma"},
            {"ID": 4, "AMOUNT": Decimal("0.0001"), "CREATED_AT": t2, "NAME": None},
            {"ID": 5, "AMOUNT": Decimal("99999999999999.9999"), "CREATED_AT": t2, "NAME": "omega"},
        ]
        remaining_tables, _ = client.fetch_rows(
            "SELECT table_name FROM information_schema.tables WHERE table_name LIKE 'goe_arrow_stage_%'"
        )
        assert remaining_tables == []
    finally:
        engine.close()


def test_arrow_parquet_staging_writer_zero_batch_reader_creates_empty_typed_table_and_cleans_up(
    tmp_path: Path,
) -> None:
    """An empty RecordBatchReader creates an empty typed DuckDB table, writes 0-row Parquet, and drops the table."""
    engine = DuckDBEngine(
        DuckDBSessionConfig(
            execution_key="apw_empty",
            parallelism=1,
            temp_directory=str(tmp_path / "spill"),
        )
    )
    client = engine.open()
    try:
        typed_schema = pa.schema(
            [
                pa.field("ID", pa.int64(), nullable=False),
                pa.field("AMOUNT", pa.decimal128(18, 4), nullable=True),
                pa.field("CREATED_AT", pa.timestamp("us", tz="UTC"), nullable=True),
                pa.field("NAME", pa.string(), nullable=True),
            ]
        )
        empty_reader = pa.RecordBatchReader.from_batches(typed_schema, iter([]))
        empty_parquet = tmp_path / "empty_typed.parquet"
        writer = ArrowParquetStagingWriter(
            engine,
            write_options=ParquetWriteOptions(compression="SNAPPY", per_thread_output=False),
        )
        manifest = writer.write(empty_reader, target_uri=empty_parquet)
        assert manifest.total_rows == 0
        assert empty_parquet.is_file()

        pq_table = pq.read_table(empty_parquet)
        assert pq_table.num_rows == 0
        assert [(f.name, str(f.type), f.nullable) for f in pq_table.schema] == [
            ("ID", "int64", False),
            ("AMOUNT", "decimal128(18, 4)", True),
            ("CREATED_AT", "timestamp[us, tz=UTC]", True),
            ("NAME", "string", True),
        ]

        cols = [
            ColumnSpec(ColumnDialect.PARQUET, "ID", PARQUET_TYPE_INT64, nullable=True),
            ColumnSpec(ColumnDialect.PARQUET, "NAME", PARQUET_TYPE_STRING, nullable=True),
        ]
        col_schema = pa.schema([("ID", pa.int64()), ("NAME", pa.string())])
        empty_col_reader = pa.RecordBatchReader.from_batches(col_schema, iter([]))
        empty_col_parquet = tmp_path / "empty_cols.parquet"
        col_manifest = writer.write(empty_col_reader, cols, empty_col_parquet)
        assert col_manifest.total_rows == 0
        col_pq_table = pq.read_table(empty_col_parquet)
        assert col_pq_table.num_rows == 0
        assert [(f.name, str(f.type), f.nullable) for f in col_pq_table.schema] == [
            ("ID", "int64", True),
            ("NAME", "string", True),
        ]

        remaining_tables, _ = client.fetch_rows(
            "SELECT table_name FROM information_schema.tables WHERE table_name LIKE 'goe_arrow_stage_%'"
        )
        assert remaining_tables == []
    finally:
        engine.close()


def test_arrow_parquet_staging_writer_drops_staging_table_and_closes_owned_engine_on_failure(
    tmp_path: Path,
) -> None:
    """Staging table DROP TABLE IF EXISTS and owned engine close execute in finally when Parquet COPY fails."""
    cols = [
        ColumnSpec(ColumnDialect.PARQUET, "ID", PARQUET_TYPE_INT64),
        ColumnSpec(ColumnDialect.PARQUET, "NAME", PARQUET_TYPE_STRING),
    ]
    schema = pa.schema([("ID", pa.int64()), ("NAME", pa.string())])
    batch = pa.RecordBatch.from_arrays(
        [pa.array([1], type=pa.int64()), pa.array(["alpha"], type=pa.string())],
        schema=schema,
    )

    mock_engine = MagicMock()
    mock_client = MagicMock()
    mock_engine.client = mock_client
    mock_cursor = MagicMock()
    mock_cursor.execute.side_effect = OperationalError("simulated write failure")
    cm = MagicMock()
    cm.__enter__.return_value = mock_cursor
    cm.__exit__.return_value = False
    mock_engine.cursor.return_value = cm

    err_writer = ArrowParquetStagingWriter(mock_engine)
    err_reader = pa.RecordBatchReader.from_batches(schema, iter([batch]))
    with pytest.raises(OperationalError, match="simulated write failure"):
        err_writer.write(err_reader, cols, str(tmp_path / "fail.parquet"))

    mock_client.load_from_arrow.assert_called_once()
    staged_name = mock_client.load_from_arrow.call_args.args[0]
    assert staged_name.startswith("goe_arrow_stage_")
    drop_calls = [
        c.args[0]
        for c in mock_client.execute.call_args_list
        if isinstance(c.args[0], str) and c.args[0].startswith("DROP TABLE IF EXISTS ")
    ]
    assert drop_calls == [f"DROP TABLE IF EXISTS {staged_name};"]
    mock_engine.close.assert_not_called()

    owned_writer = ArrowParquetStagingWriter()
    owned_reader = pa.RecordBatchReader.from_batches(schema, iter([batch]))
    with (
        patch.object(owned_writer._writer, "write_relation", side_effect=OperationalError("owned engine failure")),
        patch("goe.offload.staging.arrow_writers.DuckDBEngine.close", autospec=True) as spy_close,
        pytest.raises(OperationalError, match="owned engine failure"),
    ):
        owned_writer.write(owned_reader, cols, str(tmp_path / "owned_fail.parquet"))
    spy_close.assert_called_once()


def test_arrow_parquet_staging_writer_skips_mid_stream_zero_row_batches(tmp_path: Path) -> None:
    """ArrowParquetStagingWriter skips 0-row batches appearing mid-stream and writes all non-empty rows."""
    engine = DuckDBEngine(
        DuckDBSessionConfig(
            execution_key="apw_mid_zero",
            parallelism=1,
            temp_directory=str(tmp_path / "spill"),
        )
    )
    engine.open()
    try:
        schema = pa.schema([pa.field("ID", pa.int64(), nullable=False), pa.field("NAME", pa.string(), nullable=True)])
        batch_one = pa.RecordBatch.from_arrays(
            [pa.array([1, 2], type=pa.int64()), pa.array(["a", "b"], type=pa.string())],
            schema=schema,
        )
        empty_batch = pa.RecordBatch.from_arrays(
            [pa.array([], type=pa.int64()), pa.array([], type=pa.string())],
            schema=schema,
        )
        batch_two = pa.RecordBatch.from_arrays(
            [pa.array([3], type=pa.int64()), pa.array(["c"], type=pa.string())],
            schema=schema,
        )
        reader = pa.RecordBatchReader.from_batches(
            schema, [empty_batch, batch_one, empty_batch, batch_two, empty_batch]
        )
        out_file = tmp_path / "mid_zero.parquet"
        writer = ArrowParquetStagingWriter(
            engine,
            write_options=ParquetWriteOptions(compression="SNAPPY", per_thread_output=False),
        )
        manifest = writer.write(reader, target_uri=out_file)
        assert manifest.total_rows == 3
        table = pq.read_table(out_file)
        assert sorted(table.to_pylist(), key=lambda row: row["ID"]) == [
            {"ID": 1, "NAME": "a"},
            {"ID": 2, "NAME": "b"},
            {"ID": 3, "NAME": "c"},
        ]
    finally:
        engine.close()


def test_arrow_parquet_staging_writer_preserves_primary_error_over_drop_error(tmp_path: Path) -> None:
    """A DROP TABLE error never masks a primary failure, while a standalone DROP TABLE error propagates."""
    cols = [ColumnSpec(ColumnDialect.PARQUET, "ID", PARQUET_TYPE_INT64)]
    schema = pa.schema([("ID", pa.int64())])
    batch = pa.RecordBatch.from_arrays([pa.array([1], type=pa.int64())], schema=schema)

    mock_engine = MagicMock()
    mock_client = MagicMock()
    mock_client.execute.side_effect = OperationalError("drop failed")
    mock_engine.client = mock_client
    mock_cursor = MagicMock()
    cm = MagicMock()
    cm.__enter__.return_value = mock_cursor
    cm.__exit__.return_value = False
    mock_engine.cursor.return_value = cm

    writer = ArrowParquetStagingWriter(mock_engine)
    with (
        patch.object(writer._writer, "write_relation", side_effect=RuntimeError("primary copy failure")),
        pytest.raises(RuntimeError, match="primary copy failure"),
    ):
        writer.write(pa.RecordBatchReader.from_batches(schema, iter([batch])), cols, str(tmp_path / "err.parquet"))

    with (
        patch.object(writer._writer, "write_relation", return_value=MagicMock(total_rows=1)),
        pytest.raises(OperationalError, match="drop failed"),
    ):
        writer.write(pa.RecordBatchReader.from_batches(schema, iter([batch])), cols, str(tmp_path / "drop_err.parquet"))


def test_arrow_avro_staging_writer_streams_batches_with_canonical_goe_schema_and_deflate(
    tmp_path: Path,
) -> None:
    """ArrowAvroStagingWriter writes canonical Avro container files with deflate/null and base64 decoding."""
    avro_schema = {
        "type": "record",
        "name": "orders_stage",
        "namespace": "goe.stage",
        "fields": [
            {"name": "ID", "type": ["null", "long"]},
            {"name": "NAME", "type": ["null", "string"]},
            {"name": "RAW_B64", "type": ["null", "bytes"]},
        ],
    }
    b64_payload = base64.b64encode(b"\x00\x01\x02\xff").decode("ascii")
    pa_schema = pa.schema(
        [
            pa.field("ID", pa.int64()),
            pa.field("NAME", pa.string()),
            pa.field("RAW_B64", pa.string()),
        ]
    )
    batch = pa.RecordBatch.from_arrays(
        [
            pa.array([10, 20], type=pa.int64()),
            pa.array(["row1", None], type=pa.string()),
            pa.array([b64_payload, None], type=pa.string()),
        ],
        schema=pa_schema,
    )
    reader = pa.RecordBatchReader.from_batches(pa_schema, [batch])
    out_path = tmp_path / "part-00000.avro"

    writer = ArrowAvroStagingWriter(
        avro_schema,
        compress=True,
        base64_columns=("RAW_B64",),
    )
    manifest = writer.write(reader, out_path)
    assert manifest.total_rows == 2
    assert manifest.compression == "DEFLATE"
    assert manifest.total_bytes > 0

    records = _read_avro_records(out_path)
    assert records == [
        {"ID": 10, "NAME": "row1", "RAW_B64": b"\x00\x01\x02\xff"},
        {"ID": 20, "NAME": None, "RAW_B64": None},
    ]


def test_arrow_avro_staging_writer_writes_valid_empty_container_for_zero_rows(tmp_path: Path) -> None:
    """A 0-row RecordBatchReader produces a valid 0-record Avro container file with intact header schema."""
    avro_schema = {
        "type": "record",
        "name": "empty_stage",
        "fields": [
            {"name": "ID", "type": ["null", "long"]},
            {"name": "NAME", "type": ["null", "string"]},
        ],
    }
    pa_schema = pa.schema([("ID", pa.int64()), ("NAME", pa.string())])
    reader = pa.RecordBatchReader.from_batches(pa_schema, iter([]))
    out_path = tmp_path / "empty.avro"

    writer = ArrowAvroStagingWriter(avro_schema, compress=False)
    manifest = writer.write(reader, out_path)
    assert manifest.total_rows == 0
    assert manifest.compression == "NULL"
    assert out_path.is_file()
    assert _read_avro_records(out_path) == []


def _read_avro_records(path: Path) -> list[dict[str, Any]]:
    """Read all records from an Avro container file using fastavro or standard avro."""
    fastavro = import_optional("fastavro")
    if fastavro is not None:
        with path.open("rb") as fh:
            return list(fastavro.reader(fh))
    with path.open("rb") as fh:
        with avro.datafile.DataFileReader(fh, avro.io.DatumReader()) as reader:
            return list(reader)
