# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Streaming Arrow-to-Parquet (DuckDB 2.0) and Arrow-to-Avro staging writers."""

import base64
import itertools
import uuid
from collections.abc import Iterator, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any

import pyarrow as pa

from goe.offload.schema.column_spec import ColumnDialect, ColumnSpec
from goe.offload.transport.arrow_extractor import ArrowExtractionConfig, OracleArrowStreamExtractor
from goe.offload.transport.duckdb.engine import (
    DUCKDB_PARQUET_CAST_TYPES,
    DuckDBClientError,
    DuckDBEngine,
    DuckDBSessionConfig,
    build_cast_projection,
)
from goe.offload.transport.duckdb.parquet_writer import (
    DuckDBParquetWriter,
    ParquetWriteOptions,
    StagedFileManifest,
    StagedParquetFile,
)
from goe.serializers import decode_json, encode_json
from goe.util.module_loader import import_optional

__all__ = [
    "ArrowAvroStagingWriter",
    "ArrowParquetStagingWriter",
]

_avro_datafile = import_optional("avro.datafile")
_avro_io = import_optional("avro.io")
_avro_schema = import_optional("avro.schema")
_fastavro = import_optional("fastavro")


class ArrowParquetStagingWriter:
    """Streams a pyarrow.RecordBatchReader through SyncDuckDBClient.load_from_arrow into Parquet files."""

    def __init__(
        self,
        engine: DuckDBEngine | Sequence[Any] | None = None,
        messages: Any = None,
        *,
        write_options: ParquetWriteOptions | None = None,
        compression: bool = False,
        staging_columns: Sequence[ColumnSpec] = (),
        base64_columns: Sequence[Any] | None = (),
    ) -> None:
        self._engine: Any = engine if hasattr(engine, "cursor") else None
        self._messages = messages
        resolved_options = write_options or ParquetWriteOptions(
            compression="SNAPPY" if compression else "UNCOMPRESSED",
            per_thread_output=False,
        )
        self._writer = DuckDBParquetWriter(resolved_options)
        if staging_columns:
            self._staging_columns: tuple[ColumnSpec, ...] = tuple(staging_columns)
        elif isinstance(engine, Sequence) and not isinstance(engine, (str, bytes)):
            self._staging_columns = _staging_parquet_columns_from_schema(engine)
        else:
            self._staging_columns = ()
        self._base64_columns = _normalize_base64_column_names(base64_columns)

    @property
    def writer(self) -> DuckDBParquetWriter:
        """Return the underlying DuckDBParquetWriter."""
        return self._writer

    def write(
        self,
        reader: pa.RecordBatchReader,
        staging_columns: Sequence[ColumnSpec] | str | Path | None = None,
        target_uri: str | Path = "",
    ) -> StagedFileManifest:
        """Stream reader into a temporary DuckDB staging table, emit Parquet, and always drop the table."""
        if isinstance(staging_columns, (str, Path)) and not target_uri:
            resolved_uri = str(staging_columns)
            effective_columns: Sequence[ColumnSpec] = self._staging_columns
        else:
            resolved_uri = str(target_uri)
            effective_columns = (
                staging_columns
                if isinstance(staging_columns, Sequence) and not isinstance(staging_columns, (str, bytes))
                else self._staging_columns
            )
        table_name = f"goe_arrow_stage_{uuid.uuid4().hex}"
        cast_projection = _build_arrow_parquet_projection(effective_columns, reader.schema)
        owns_engine = self._engine is None
        engine = self._engine or DuckDBEngine(DuckDBSessionConfig(execution_key=uuid.uuid4().hex[:12]))
        if owns_engine:
            engine.open()
        try:
            client = engine.client
            if client is None:
                raise RuntimeError("DuckDBEngine session is not open")
            primary_error = False
            try:
                batch_iter = iter(reader)
                first_batch = _next_non_empty_batch(batch_iter)
                if first_batch is None:
                    client.execute(_build_empty_stage_table_ddl(table_name, reader.schema, effective_columns))
                else:
                    non_empty_tail = (b for b in batch_iter if b.num_rows > 0)
                    stream_reader = pa.RecordBatchReader.from_batches(
                        reader.schema,
                        itertools.chain((first_batch,), non_empty_tail),
                    )
                    client.load_from_arrow(table_name, stream_reader)
                with engine.cursor() as cursor:
                    return self._writer.write_relation(
                        cursor, f"SELECT {cast_projection} FROM {table_name}", resolved_uri
                    )
            except BaseException:
                primary_error = True
                raise
            finally:
                try:
                    client.execute(f"DROP TABLE IF EXISTS {table_name};")
                except DuckDBClientError:
                    if not primary_error:
                        raise
        finally:
            if owns_engine:
                engine.close()

    def write_from_cursor(
        self,
        local_output_path: str,
        extraction_cursor: Any,
        source_columns: Sequence[ColumnSpec],
        fetch_size: int | None = None,
    ) -> int:
        """Stream rows from a DB-API cursor into local_output_path and return the staged row count."""
        effective_staging_columns = self._staging_columns or tuple(source_columns)
        extractor = OracleArrowStreamExtractor(
            ArrowExtractionConfig(
                batch_size=int(fetch_size or 65_536),
                base64_columns=self._base64_columns,
            )
        )
        reader = extractor.from_cursor(
            extraction_cursor,
            effective_staging_columns,
            source_columns=source_columns,
        )
        manifest = self.write(reader, effective_staging_columns, local_output_path)
        return manifest.total_rows


class ArrowAvroStagingWriter:
    """Streams a pyarrow.RecordBatchReader into an Avro container file."""

    def __init__(
        self,
        schema_json: str | dict[str, Any],
        messages: Any = None,
        *,
        compress: bool | None = None,
        compression: bool = False,
        base64_columns: Sequence[Any] | None = (),
        staging_columns: Sequence[ColumnSpec] = (),
    ) -> None:
        self._raw_schema: dict[str, Any] = (
            decode_json(schema_json) if isinstance(schema_json, str) else dict(schema_json)
        )
        self._messages = messages
        self._compress = compression if compress is None else compress
        self._base64_columns = _normalize_base64_column_names(base64_columns)
        self._field_types = self._extract_field_primitives(self._raw_schema)
        self._staging_columns: tuple[ColumnSpec, ...] = (
            tuple(staging_columns) if staging_columns else _staging_avro_columns_from_fields(self._field_types)
        )

    def write(self, reader: pa.RecordBatchReader, target_path: str | Path) -> StagedFileManifest:
        """Stream all RecordBatches from reader into target_path and return a StagedFileManifest."""
        codec = "deflate" if self._compress else "null"
        out_path = Path(target_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        row_count = 0
        b64_upper = {col.upper() for col in self._base64_columns}

        def _record_iterator() -> Iterator[dict[str, Any]]:
            nonlocal row_count
            for batch in reader:
                records = batch.to_pylist()
                for record in records:
                    normalized = self._normalize_record(record, b64_upper)
                    row_count += 1
                    yield normalized

        fastavro_mod = import_optional("fastavro") or _fastavro
        if fastavro_mod is not None:
            parsed_schema = fastavro_mod.parse_schema(self._raw_schema)
            with out_path.open("wb") as fh:
                fastavro_mod.writer(fh, parsed_schema, _record_iterator(), codec=codec)
        else:
            if _avro_schema is None or _avro_datafile is None or _avro_io is None:
                raise RuntimeError("Neither fastavro nor avro is installed in the current environment")
            parsed_schema = _avro_schema.parse(encode_json(self._raw_schema))
            with out_path.open("wb") as fh:
                with _avro_datafile.DataFileWriter(fh, _avro_io.DatumWriter(), parsed_schema, codec=codec) as writer:
                    for record in _record_iterator():
                        writer.append(record)

        size_bytes = out_path.stat().st_size if out_path.is_file() else 0
        return StagedFileManifest(
            target_uri=str(out_path),
            compression=codec.upper(),
            files=(StagedParquetFile(uri=str(out_path), row_count=row_count, size_bytes=size_bytes),),
            total_rows=row_count,
            total_bytes=size_bytes,
        )

    def write_from_cursor(
        self,
        local_output_path: str,
        extraction_cursor: Any,
        source_columns: Sequence[ColumnSpec],
        fetch_size: int | None = None,
    ) -> int:
        """Stream rows from a DB-API cursor into local_output_path and return the staged row count."""
        effective_staging_columns = self._staging_columns or tuple(source_columns)
        extractor = OracleArrowStreamExtractor(
            ArrowExtractionConfig(
                batch_size=int(fetch_size or 65_536),
                base64_columns=self._base64_columns,
            )
        )
        reader = extractor.from_cursor(
            extraction_cursor,
            effective_staging_columns,
            source_columns=source_columns,
        )
        manifest = self.write(reader, local_output_path)
        return manifest.total_rows

    @staticmethod
    def _extract_field_primitives(schema_dict: dict[str, Any]) -> dict[str, str]:
        """Map each Avro field name in schema_dict to its non-null primitive type name."""
        primitives: dict[str, str] = {}
        for field in schema_dict.get("fields", []):
            name = field.get("name", "")
            ftype = field.get("type")
            if isinstance(ftype, list):
                non_null = [t for t in ftype if t != "null"]
                prim = non_null[0] if non_null else "string"
            else:
                prim = ftype
            if isinstance(prim, dict):
                prim = prim.get("type", "string")
            primitives[name] = str(prim).lower()
        return primitives

    def _normalize_record(self, record: dict[str, Any], b64_upper: set[str]) -> dict[str, Any]:
        """Coerce Arrow Python values (Decimal, base64 strings) to match the target Avro field primitives."""
        out: dict[str, Any] = {}
        for key, val in record.items():
            if val is None:
                out[key] = None
                continue
            if b64_upper and key.upper() in b64_upper and isinstance(val, (str, bytes)):
                val = base64.b64decode(val)
            prim = self._field_types.get(key)
            if prim == "string" and not isinstance(val, str):
                out[key] = val.decode("utf-8") if isinstance(val, bytes) else str(val)
            elif prim in ("int", "long") and isinstance(val, (Decimal, str)):
                out[key] = int(val)
            elif prim in ("float", "double") and isinstance(val, Decimal):
                out[key] = float(val)
            else:
                out[key] = val
        return out


def _next_non_empty_batch(batch_iter: Iterator[pa.RecordBatch]) -> pa.RecordBatch | None:
    """Return the first RecordBatch in batch_iter with at least one row, or None when empty."""
    for batch in batch_iter:
        if batch.num_rows > 0:
            return batch
    return None


def _arrow_type_to_duckdb_type(dtype: pa.DataType) -> str:
    """Map a PyArrow DataType to its corresponding DuckDB SQL column type."""
    if pa.types.is_boolean(dtype):
        return "BOOLEAN"
    if pa.types.is_int8(dtype):
        return "TINYINT"
    if pa.types.is_int16(dtype):
        return "SMALLINT"
    if pa.types.is_int32(dtype):
        return "INTEGER"
    if pa.types.is_int64(dtype):
        return "BIGINT"
    if pa.types.is_uint8(dtype):
        return "UTINYINT"
    if pa.types.is_uint16(dtype):
        return "USMALLINT"
    if pa.types.is_uint32(dtype):
        return "UINTEGER"
    if pa.types.is_uint64(dtype):
        return "UBIGINT"
    if pa.types.is_float16(dtype) or pa.types.is_float32(dtype):
        return "FLOAT"
    if pa.types.is_float64(dtype):
        return "DOUBLE"
    if pa.types.is_decimal(dtype):
        precision = int(dtype.precision)
        scale = int(dtype.scale)
        if precision <= 38:
            return f"DECIMAL({precision}, {scale})"
        return "VARCHAR"
    if pa.types.is_date(dtype):
        return "DATE"
    if pa.types.is_time(dtype):
        return "TIME"
    if pa.types.is_timestamp(dtype):
        if dtype.tz:
            return "TIMESTAMPTZ"
        unit = getattr(dtype, "unit", "us")
        if unit == "ns":
            return "TIMESTAMP_NS"
        if unit == "ms":
            return "TIMESTAMP_MS"
        if unit == "s":
            return "TIMESTAMP_S"
        return "TIMESTAMP"
    if pa.types.is_binary(dtype) or pa.types.is_large_binary(dtype) or pa.types.is_fixed_size_binary(dtype):
        return "BLOB"
    return "VARCHAR"


def _build_empty_stage_table_ddl(
    table_name: str,
    arrow_schema: pa.Schema,
    effective_columns: Sequence[ColumnSpec],
) -> str:
    """Build CREATE TABLE DDL for a 0-row staging table matching arrow_schema and effective_columns."""
    spec_by_name = {(col.staging_file_column_name or col.name): col for col in effective_columns}
    column_defs: list[str] = []
    if len(arrow_schema) > 0:
        for field in arrow_schema:
            col_spec = spec_by_name.get(field.name)
            if col_spec is not None and col_spec.data_type in DUCKDB_PARQUET_CAST_TYPES:
                duckdb_type = DUCKDB_PARQUET_CAST_TYPES[col_spec.data_type]
            else:
                duckdb_type = _arrow_type_to_duckdb_type(field.type)
            nullable = field.nullable if col_spec is None or col_spec.nullable is None else bool(col_spec.nullable)
            escaped = field.name.replace('"', '""')
            null_clause = "" if nullable else " NOT NULL"
            column_defs.append(f'"{escaped}" {duckdb_type}{null_clause}')
    else:
        for col in effective_columns:
            duckdb_type = DUCKDB_PARQUET_CAST_TYPES.get(col.data_type, "VARCHAR")
            col_name = (col.staging_file_column_name or col.name).replace('"', '""')
            null_clause = " NOT NULL" if col.nullable is False else ""
            column_defs.append(f'"{col_name}" {duckdb_type}{null_clause}')
    if not column_defs:
        column_defs.append('"__empty" VARCHAR')
    return f"CREATE TABLE {table_name} ({', '.join(column_defs)});"


def _build_arrow_parquet_projection(effective_columns: Sequence[ColumnSpec], arrow_schema: pa.Schema) -> str:
    """Build a SELECT projection preserving target DuckDB types and Parquet column nullability."""
    if effective_columns:
        build_cast_projection(effective_columns)
        field_nullable = {field.name: bool(field.nullable) for field in arrow_schema}
        expressions: list[str] = []
        for column in effective_columns:
            duckdb_type = DUCKDB_PARQUET_CAST_TYPES[column.data_type]
            raw_name = column.staging_file_column_name or column.name
            escaped = raw_name.replace('"', '""')
            cast_expr = f'CAST("{escaped}" AS {duckdb_type})'
            nullable = field_nullable.get(raw_name, True) if column.nullable is None else bool(column.nullable)
            if nullable:
                expressions.append(f'CASE WHEN "{escaped}" IS NULL THEN NULL ELSE {cast_expr} END AS "{escaped}"')
            else:
                expressions.append(f'{cast_expr} AS "{escaped}"')
        return ", ".join(expressions)
    if len(arrow_schema) > 0:
        schema_exprs: list[str] = []
        for field in arrow_schema:
            escaped = field.name.replace('"', '""')
            if field.nullable:
                schema_exprs.append(f'CASE WHEN "{escaped}" IS NULL THEN NULL ELSE "{escaped}" END AS "{escaped}"')
            else:
                schema_exprs.append(f'"{escaped}"')
        return ", ".join(schema_exprs)
    return "*"


def _normalize_base64_column_names(base64_columns: Sequence[Any] | None) -> frozenset[str]:
    """Normalize a sequence of column metadata objects or string names into a frozenset of column names."""
    if not base64_columns:
        return frozenset()
    return frozenset(getattr(col, "name", str(col)) for col in base64_columns if col is not None)


def _staging_parquet_columns_from_schema(schema_tuples: Sequence[Any]) -> tuple[ColumnSpec, ...]:
    """Construct ColumnSpec objects from (name, data_type, nullable) schema tuples."""
    cols: list[ColumnSpec] = []
    for item in schema_tuples:
        if isinstance(item, ColumnSpec):
            cols.append(item)
        elif isinstance(item, (tuple, list)) and len(item) >= 2:
            name = str(item[0])
            dtype = str(item[1])
            nullable = bool(item[2]) if len(item) >= 3 else True
            col = ColumnSpec(ColumnDialect.PARQUET, name, dtype, nullable=nullable, staging_file_column_name=name)
            cols.append(col)
    return tuple(cols)


def _staging_avro_columns_from_fields(field_types: dict[str, str]) -> tuple[ColumnSpec, ...]:
    """Construct ColumnSpec objects from extracted Avro field primitive types."""
    cols: list[ColumnSpec] = []
    for name, prim in field_types.items():
        col = ColumnSpec(ColumnDialect.AVRO, name, prim, nullable=True, staging_file_column_name=name)
        cols.append(col)
    return tuple(cols)
