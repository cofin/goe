---
type: concept
title: Staging Serialization & Encoders
description: OracleArrowStreamExtractor over VTBARROW query_arrow and
  fetch_df_batches, ArrowParquetStagingWriter streaming via
  SyncDuckDBClient.load_from_arrow, ArrowAvroStagingWriter, and Parquet/Avro
  staging file contracts.
status: stable
tags:
  - transport
  - serialization
  - arrow
  - parquet
  - avro
  - duckdb
  - vertebra
generated:
  by: flow/0.30.1
  at: "2026-12-02T22:30:00Z"
verified:
  - by: agent:bb-executor
    at: "2026-12-02T22:30:00Z"
    commit: 930a484
sources:
  - id: arrow-writers
    resource: repo:src/goe/offload/staging/arrow_writers.py::ArrowParquetStagingWriter
    title: Streaming Arrow-to-Parquet Staging Writer
  - id: arrow-extractor
    resource: repo:src/goe/offload/transport/arrow_extractor.py::OracleArrowStreamExtractor
    title: Lazy Oracle Arrow Stream Extractor
  - id: parquet-writer
    resource: repo:src/goe/offload/transport/duckdb/parquet_writer.py::DuckDBParquetWriter
    title: DuckDB Parquet COPY Writer and Manifest Verifier
  - id: staging-file
    resource: repo:src/goe/offload/staging/staging_file.py::OffloadStagingFileInterface
    title: Abstract Staging File Schema Contract
---

# Staging Serialization & Encoders

<!-- truth: start -->
- `OracleArrowStreamExtractor` (`src/goe/offload/transport/arrow_extractor.py`) streams Oracle queries into a lazy `pyarrow.RecordBatchReader`, preferring `vertebra._oracle` `VTBARROW` `query_arrow` with `fetch_df_batches` and DB-API cursor fallbacks.[^arrow-extractor]
- `ArrowParquetStagingWriter` (`src/goe/offload/staging/arrow_writers.py`) loads Arrow batches into a scoped DuckDB staging table via `SyncDuckDBClient.load_from_arrow`, emits Parquet through `DuckDBParquetWriter`, handles 0-batch empty tables, and drops the staging table in `finally`.[^arrow-writers][^parquet-writer]
- `OffloadStagingFileInterface` (`src/goe/offload/staging/staging_file.py`), `OffloadStagingParquetFile`, and `OffloadStagingAvroFile` define canonical-to-staging column mappings through `TYPE_REGISTRY`.[^staging-file]
<!-- truth: end -->

## Streaming Arrow Extraction (`src/goe/offload/transport/arrow_extractor.py`)

`OffloadTransportQueryImport` (`src/goe/offload/transport/query_import.py`) streams source queries through `OracleOffloadTransportRdbmsApi.arrow_batch_extraction` and `OracleArrowStreamExtractor` (`ArrowExtractionConfig`, default `batch_size = 65_536`).[^arrow-extractor]

- **Primary Path (`VTBARROW` `query_arrow`)**: `extract_record_batch_reader` checks the connection and its wrapped client (`_client`, `client`, `raw_connection`) for `query_arrow`. It invokes `query_arrow(sql_text, params=..., batch_size=...)`, normalizes yielded batches lazily, and closes the Arrow result resource in `finally`.
- **Fallback Paths (`fetch_df_batches` and DB-API Cursor)**: When `query_arrow` is absent, `extract_record_batch_reader` streams Arrow PyCapsule frames from `conn.fetch_df_batches(..., fetch_decimals=True)`. Connections without Arrow batch support fall back to `from_cursor` (`fetchmany(batch_size)`), with `output_type_handler` handling LOBs, intervals, and high-precision `NUMBER` values.
- **Schema Alignment & Normalization**: `build_expected_arrow_schema(staging_columns)` maps `ColumnSpec` Parquet and Avro types (`STAGING_TO_ARROW_TYPE`) to a `pyarrow.Schema`. `normalize_batch` scrubs `NaN`/`Inf` floats when `nan_values_as_null=True`, applies vectorized `pyarrow.compute.cast`, and handles Base64 binary values and Oracle `TIMESTAMP WITH LOCAL TIME ZONE` strings.

## Arrow-to-Parquet & Arrow-to-Avro Writers (`src/goe/offload/staging/arrow_writers.py`)

### `ArrowParquetStagingWriter`
- **Scoped DuckDB Table Loading**: `write(reader, staging_columns, target_uri)` allocates a unique table name (`goe_arrow_stage_<uuid>`) on the supplied or ephemeral `DuckDBEngine`. It pulls the first non-empty batch and streams the full `pa.RecordBatchReader` into DuckDB via `SyncDuckDBClient.load_from_arrow(table_name, stream_reader)`.[^arrow-writers]
- **Zero-Batch Empty Staging**: When `reader` yields zero rows or batches, `write` executes `CREATE TABLE` DDL derived from `reader.schema` and `effective_columns` (`_build_empty_stage_table_ddl`) so valid typed Parquet output is still produced.
- **Parquet Export & Cleanup**: `DuckDBParquetWriter.write_relation` executes `COPY (SELECT <cast_projection> FROM <table_name>) TO ... (FORMAT PARQUET, COMPRESSION ..., RETURN_FILES true)` and verifies footer row counts via `parquet_file_metadata(...)`, returning a `StagedFileManifest`. A `finally` block always runs `DROP TABLE IF EXISTS <table_name>;` and closes any self-owned `DuckDBEngine`.[^parquet-writer]

### `ArrowAvroStagingWriter`
- Streams `pa.RecordBatchReader` chunks into an Avro container file using `fastavro` (with `avro.datafile` fallback) and `deflate` or `null` compression, returning a `StagedFileManifest`.
- Coerces `Decimal`, `bytes`, and Base64-encoded binary columns to match target Avro primitive types.

## Staging File Contracts (`src/goe/offload/staging/`)

- **`OffloadStagingFileInterface` (`src/goe/offload/staging/staging_file.py`)**: Abstract interface mapping canonical `ColumnSpec` lists to staging columns, simplified staging names, file schema representations, and Spark Java primitive hints.[^staging-file]
- **`OffloadStagingParquetFile` (`src/goe/offload/staging/parquet/parquet_staging_file.py`)**: Translates canonical columns via `TYPE_REGISTRY` (`MappingTarget.PARQUET`) for Google Cloud BigQuery, Snowflake, and Synapse staging.
- **`OffloadStagingAvroFile` & `OffloadStagingAvroImpalaFile` (`src/goe/offload/staging/avro/avro_staging_file.py`)**: Translate canonical columns via `TYPE_REGISTRY` (`MappingTarget.AVRO` and `MappingTarget.AVRO_IMPALA`) for Hadoop and Impala staging.

## Special Type Handling

- **Base64 Binary Encoding**: Binary columns (`RAW`, `BLOB`, `VARBINARY`) encode to Base64 strings when `transport_binary_data_in_base64()` is enabled, and `ArrowAvroStagingWriter` decodes Base64 strings back to raw bytes when targeting Avro `bytes` fields.
- **Nullability & Cast Parity**: `_build_arrow_parquet_projection` wraps nullable column casts in `CASE WHEN ... IS NULL THEN NULL ELSE CAST(...) END` using `DUCKDB_PARQUET_CAST_TYPES`, keeping Query Import and DuckDB Parquet physical schemas aligned.

[^arrow-writers]: `src/goe/offload/staging/arrow_writers.py::ArrowParquetStagingWriter` — Streaming Arrow-to-Parquet staging writer backed by `SyncDuckDBClient.load_from_arrow`.
[^arrow-extractor]: `src/goe/offload/transport/arrow_extractor.py::OracleArrowStreamExtractor` — Lazy Oracle Arrow batch extractor over `VTBARROW` `query_arrow`, `fetch_df_batches`, and DB-API cursors.
[^parquet-writer]: `src/goe/offload/transport/duckdb/parquet_writer.py::DuckDBParquetWriter` — DuckDB Parquet `COPY` writer and footer-verified `StagedFileManifest` builder.
[^staging-file]: `src/goe/offload/staging/staging_file.py::OffloadStagingFileInterface` — Abstract staging file schema interface.
