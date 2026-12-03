# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Pluggable BigQuery data ingestion strategies (GCS Load Job, Direct Arrow Upload, Storage Write API)."""

from collections.abc import Callable, Iterator
from typing import Any, Literal, Protocol, runtime_checkable

import pyarrow as pa
from google.cloud import bigquery
from vertebra._bigquery import SyncBigQueryClient
from vertebra._vertebra import BigQueryError

from goe.config.gcp_credentials import build_gcp_auth_options, build_gcp_token_cache
from goe.observability.bigquery import (
    record_bigquery_job_metadata,
    record_bigquery_stream_metadata,
    traced_bigquery_job,
)
from goe.offload.backend_api import BackendApiException
from goe.offload.bigquery.bigquery_load_job import build_staging_load_job_config
from goe.offload.offload_constants import FILE_STORAGE_FORMAT_PARQUET
from goe.offload.offload_messages import VERBOSE, VVERBOSE
from goe.typing import FrozenBaseStruct

__all__ = [
    "DIRECT_ARROW_UPLOAD_THRESHOLD_BYTES",
    "BigQueryIngestMode",
    "BigQueryIngestStrategyProtocol",
    "BigQueryLoadRequest",
    "BigQueryLoadResult",
    "DirectArrowUploadStrategy",
    "GcsLoadJobStrategy",
    "StorageWriteStreamStrategy",
    "select_bigquery_ingest_strategy",
]

DIRECT_ARROW_UPLOAD_THRESHOLD_BYTES = 10 * 1024 * 1024
_MAX_APPEND_ROWS_BATCH_BYTES = 9 * 1024 * 1024
_APPEND_ROWS_FRAME_HEADROOM_BYTES = 64 * 1024

type BigQueryIngestMode = Literal["AUTO", "GCS_LOAD_JOB", "DIRECT_ARROW", "STORAGE_WRITE"]


class BigQueryLoadRequest(FrozenBaseStruct, frozen=True):
    """Immutable parameters describing a BigQuery load operation."""

    project: str
    dataset: str
    table: str
    staging_format: str = FILE_STORAGE_FORMAT_PARQUET
    source_uri: str | None = None
    arrow_source: Any = None
    payload_bytes: int | None = None
    write_disposition: str = bigquery.WriteDisposition.WRITE_TRUNCATE
    kms_key_name: str | None = None
    labels: dict[str, str] = {}
    dry_run: bool = False

    @property
    def destination(self) -> str:
        """Return the fully qualified project.dataset.table identifier."""
        return f"{self.project}.{self.dataset}.{self.table}"

    @property
    def table_path(self) -> str:
        """Return the Storage Write API resource path for the destination table."""
        return f"projects/{self.project}/datasets/{self.dataset}/tables/{self.table}"


class BigQueryLoadResult(FrozenBaseStruct, frozen=True):
    """Immutable execution summary returned by a BigQueryIngestStrategyProtocol."""

    strategy_name: str
    destination: str
    commands: tuple[str, ...]
    job_id: str | None = None
    output_rows: int | None = None
    output_bytes: int | None = None
    stream_names: tuple[str, ...] = ()


@runtime_checkable
class BigQueryIngestStrategyProtocol(Protocol):
    """Protocol implemented by all BigQuery data ingestion strategies."""

    strategy_name: str

    def execute(
        self,
        request: BigQueryLoadRequest,
        *,
        bq_client: Any,
        log_fn: Callable[..., None] | None = None,
        write_client: Any = None,
        token_cache: object | None = None,
    ) -> BigQueryLoadResult:
        """Execute or dry-run the BigQuery ingestion request and return a BigQueryLoadResult."""


class GcsLoadJobStrategy:
    """Loads >= 10 MiB multi-file GCS Parquet or Avro objects via BigQuery batch load_table_from_uri."""

    strategy_name = "GCS_LOAD_JOB"

    @staticmethod
    def format_log_command(request: BigQueryLoadRequest) -> str:
        """Return the canonical log message for a GCS batch load job."""
        return (
            f"BigQuery load job: {request.source_uri} -> {request.destination} "
            f"(format={request.staging_format}, write_disposition={request.write_disposition})"
        )

    def execute(
        self,
        request: BigQueryLoadRequest,
        *,
        bq_client: Any,
        log_fn: Callable[..., None] | None = None,
        write_client: Any = None,
        token_cache: object | None = None,
    ) -> BigQueryLoadResult:
        """Run a BigQuery load_table_from_uri job for staged GCS files."""
        _ = (write_client, token_cache)
        if not request.source_uri:
            raise BackendApiException("GcsLoadJobStrategy requires a non-empty source_uri")
        job_config = build_staging_load_job_config(
            request.staging_format,
            request.kms_key_name,
            dict(request.labels),
            write_disposition=request.write_disposition,
        )
        cmd = self.format_log_command(request)
        if log_fn is not None:
            log_fn(cmd, detail=VERBOSE)
        if request.dry_run:
            return BigQueryLoadResult(
                strategy_name=self.strategy_name,
                destination=request.destination,
                commands=(cmd,),
            )
        assert bq_client is not None
        with traced_bigquery_job("load", bq_client.project) as bq_job:
            load_job = bq_client.load_table_from_uri(
                request.source_uri,
                request.destination,
                job_config=job_config,
            )
            load_job.result()
            record_bigquery_job_metadata(bq_job, load_job, "load")
            if log_fn is not None:
                log_fn(
                    f"BigQuery load job {load_job.job_id} loaded {load_job.output_rows} rows",
                    detail=VVERBOSE,
                )
            return BigQueryLoadResult(
                strategy_name=self.strategy_name,
                destination=request.destination,
                commands=(cmd,),
                job_id=getattr(load_job, "job_id", None),
                output_rows=getattr(load_job, "output_rows", None),
                output_bytes=getattr(load_job, "output_bytes", None),
            )


class DirectArrowUploadStrategy:
    """Uploads < 10 MiB Arrow tables or RecordBatchReaders directly via SyncBigQueryClient.append_arrow."""

    strategy_name = "DIRECT_ARROW"

    @staticmethod
    def format_log_command(request: BigQueryLoadRequest) -> str:
        """Return the canonical log message for a direct Arrow upload job."""
        return (
            f"BigQuery direct Arrow load: arrow_stream -> {request.destination} "
            f"(write_disposition={request.write_disposition})"
        )

    def execute(
        self,
        request: BigQueryLoadRequest,
        *,
        bq_client: Any,
        log_fn: Callable[..., None] | None = None,
        write_client: Any = None,
        token_cache: object | None = None,
    ) -> BigQueryLoadResult:
        """Stream an in-memory Arrow Table, RecordBatchReader, or RecordBatch via SyncBigQueryClient.append_arrow."""
        _ = bq_client
        if request.arrow_source is None:
            raise BackendApiException("DirectArrowUploadStrategy requires a non-None arrow_source")
        _validate_arrow_source(request.arrow_source)
        _validate_arrow_write_disposition(request.write_disposition, self.strategy_name)
        cmd = self.format_log_command(request)
        if log_fn is not None:
            log_fn(cmd, detail=VERBOSE)
        if request.dry_run:
            return BigQueryLoadResult(
                strategy_name=self.strategy_name,
                destination=request.destination,
                commands=(cmd,),
            )
        return _execute_arrow_stream_append(
            request=request,
            strategy_name=self.strategy_name,
            operation="direct_arrow_load",
            cmd=cmd,
            write_client=write_client,
            token_cache=token_cache,
            log_fn=log_fn,
            completion_prefix="BigQuery direct Arrow stream",
        )


class StorageWriteStreamStrategy:
    """Streams Arrow IPC batches via SyncBigQueryClient.append_arrow PENDING streams with atomic commit."""

    strategy_name = "STORAGE_WRITE"

    @staticmethod
    def format_log_command(request: BigQueryLoadRequest) -> str:
        """Return the canonical log message for a Storage Write API stream commit."""
        return f"BigQuery Storage Write PENDING stream: arrow_ipc -> {request.destination}"

    def execute(
        self,
        request: BigQueryLoadRequest,
        *,
        bq_client: Any,
        log_fn: Callable[..., None] | None = None,
        write_client: Any = None,
        token_cache: object | None = None,
    ) -> BigQueryLoadResult:
        """Stream Arrow IPC batches into a PENDING stream, finalize, and atomically commit via SyncBigQueryClient."""
        _ = bq_client
        if request.arrow_source is None:
            raise BackendApiException("StorageWriteStreamStrategy requires a non-None arrow_source")
        _validate_arrow_source(request.arrow_source)
        _validate_arrow_write_disposition(request.write_disposition, self.strategy_name)
        cmd = self.format_log_command(request)
        if log_fn is not None:
            log_fn(cmd, detail=VERBOSE)
        if request.dry_run:
            return BigQueryLoadResult(
                strategy_name=self.strategy_name,
                destination=request.destination,
                commands=(cmd,),
            )
        return _execute_arrow_stream_append(
            request=request,
            strategy_name=self.strategy_name,
            operation="storage_write",
            cmd=cmd,
            write_client=write_client,
            token_cache=token_cache,
            log_fn=log_fn,
            completion_prefix="BigQuery Storage Write stream",
        )


def select_bigquery_ingest_strategy(
    *,
    ingest_mode: str = "AUTO",
    payload_bytes: int | None = None,
    has_arrow_source: bool = False,
    threshold_bytes: int = DIRECT_ARROW_UPLOAD_THRESHOLD_BYTES,
) -> BigQueryIngestStrategyProtocol:
    """Select the BigQuery ingest strategy based on configured mode, Arrow availability, and payload size."""
    normalized_mode = (ingest_mode or "AUTO").upper()
    if normalized_mode == "STORAGE_WRITE" and has_arrow_source:
        return StorageWriteStreamStrategy()
    if normalized_mode == "DIRECT_ARROW" and has_arrow_source:
        return DirectArrowUploadStrategy()
    if normalized_mode == "GCS_LOAD_JOB":
        return GcsLoadJobStrategy()
    if has_arrow_source and payload_bytes is not None and 0 <= payload_bytes < threshold_bytes:
        return DirectArrowUploadStrategy()
    return GcsLoadJobStrategy()


def _validate_arrow_source(source: Any) -> None:
    """Raise BackendApiException when source is not a supported PyArrow tabular container."""
    if not isinstance(source, (pa.Table, pa.RecordBatchReader, pa.RecordBatch)):
        raise BackendApiException(f"Unsupported Arrow source type: {type(source)}")


def _validate_arrow_write_disposition(write_disposition: str, strategy_name: str) -> None:
    """Raise BackendApiException when an Arrow Storage Write strategy receives a non-append write_disposition."""
    if write_disposition != bigquery.WriteDisposition.WRITE_APPEND:
        raise BackendApiException(
            f"{strategy_name} only supports WRITE_APPEND write_disposition, got {write_disposition}"
        )


def _iter_arrow_batches(source: Any) -> tuple[pa.Schema, Iterator[pa.RecordBatch]]:
    """Return the Arrow schema and an iterator of RecordBatches for source."""
    if isinstance(source, pa.Table):
        return source.schema, iter(source.to_batches())
    if isinstance(source, pa.RecordBatchReader):
        return source.schema, iter(source)
    if isinstance(source, pa.RecordBatch):
        return source.schema, iter((source,))
    raise BackendApiException(f"Unsupported Arrow source type: {type(source)}")


def _encode_arrow_ipc_stream(source: Any) -> tuple[bytes, int]:
    """Serialize a PyArrow Table, RecordBatchReader, or RecordBatch into Arrow IPC stream bytes and row count."""
    raw_schema, batches = _iter_arrow_batches(source)
    has_dictionary = any(pa.types.is_dictionary(field.type) for field in raw_schema)
    schema = (
        pa.schema(
            [
                field.with_type(field.type.value_type) if pa.types.is_dictionary(field.type) else field
                for field in raw_schema
            ]
        )
        if has_dictionary
        else raw_schema
    )
    safe_limit = _MAX_APPEND_ROWS_BATCH_BYTES - _APPEND_ROWS_FRAME_HEADROOM_BYTES
    sink = pa.BufferOutputStream()
    total_rows = 0
    with pa.ipc.new_stream(sink, schema) as writer:
        for raw_batch in batches:
            if raw_batch.num_rows == 0:
                continue
            batch = raw_batch.cast(schema) if has_dictionary else raw_batch
            total_rows += int(batch.num_rows)
            if batch.num_rows > 1 and batch.nbytes > safe_limit:
                for sub_batch in _split_oversized_arrow_batch(batch, schema):
                    writer.write_batch(sub_batch)
            else:
                writer.write_batch(batch)
    if total_rows == 0:
        return b"", 0
    return sink.getvalue().to_pybytes(), total_rows


def _split_oversized_arrow_batch(batch: pa.RecordBatch, schema: pa.Schema) -> list[pa.RecordBatch]:
    """Split a large RecordBatch into slices safely below the 9 MiB Storage Write gRPC frame cap."""
    safe_limit = _MAX_APPEND_ROWS_BATCH_BYTES - _APPEND_ROWS_FRAME_HEADROOM_BYTES
    chunk_rows = max(1, (batch.num_rows * safe_limit) // max(1, int(batch.nbytes)))
    chunks: list[pa.RecordBatch] = []
    offset = 0
    while offset < batch.num_rows:
        step = min(chunk_rows, batch.num_rows - offset)
        candidate = batch.slice(offset, step)
        while step > 1 and _serialized_batch_stream_size(candidate, schema) > _MAX_APPEND_ROWS_BATCH_BYTES:
            step = max(1, step // 2)
            candidate = batch.slice(offset, step)
        chunks.append(candidate)
        offset += step
    return chunks


def _serialized_batch_stream_size(batch: pa.RecordBatch, schema: pa.Schema) -> int:
    """Return the serialized Arrow IPC stream byte size of a single RecordBatch."""
    sink = pa.BufferOutputStream()
    with pa.ipc.new_stream(sink, schema) as writer:
        writer.write_batch(batch)
    return int(sink.getvalue().size)


def _execute_arrow_stream_append(
    *,
    request: BigQueryLoadRequest,
    strategy_name: str,
    operation: str,
    cmd: str,
    write_client: Any,
    token_cache: object | None,
    log_fn: Callable[..., None] | None,
    completion_prefix: str,
) -> BigQueryLoadResult:
    """Encode Arrow IPC bytes and commit them atomically via SyncBigQueryClient.append_arrow(mode='pending')."""
    ipc_bytes, row_count = _encode_arrow_ipc_stream(request.arrow_source)
    if row_count == 0 or not ipc_bytes:
        if log_fn is not None:
            log_fn(f"{completion_prefix} skipped empty payload (0 rows)", detail=VVERBOSE)
        return BigQueryLoadResult(
            strategy_name=strategy_name,
            destination=request.destination,
            commands=(cmd,),
            output_rows=0,
            output_bytes=0,
            stream_names=(),
        )
    output_bytes = len(ipc_bytes)
    owns_client = write_client is None
    if owns_client:
        resolved_token_cache = token_cache if token_cache is not None else build_gcp_token_cache()
        client: Any = SyncBigQueryClient(
            project_id=request.project,
            labels=dict(request.labels) or None,
            auth_options=build_gcp_auth_options(),
            token_cache=resolved_token_cache,
        )
    else:
        client = write_client
    try:
        with traced_bigquery_job(operation, request.project) as bq_job:
            try:
                append_result = client.append_arrow(
                    request.table_path,
                    ipc_bytes,
                    mode="pending",
                )
            except BackendApiException:
                raise
            except (BigQueryError, RuntimeError, OSError, ValueError) as exc:
                raise BackendApiException(
                    f"BigQuery Storage Write append_arrow failed on {request.table_path}: {exc}"
                ) from exc
            appended_rows = int(append_result.get("appended_rows", row_count))
            stream_name = str(append_result.get("write_stream", "") or "")
            record_bigquery_stream_metadata(
                bq_job,
                request.project,
                stream_name,
                appended_rows,
                output_bytes,
            )
            if log_fn is not None:
                log_fn(
                    f"{completion_prefix} {stream_name} committed {appended_rows} rows",
                    detail=VVERBOSE,
                )
            return BigQueryLoadResult(
                strategy_name=strategy_name,
                destination=request.destination,
                commands=(cmd,),
                output_rows=appended_rows,
                output_bytes=output_bytes,
                stream_names=(stream_name,) if stream_name else (),
            )
    finally:
        if owns_client:
            client.close()
