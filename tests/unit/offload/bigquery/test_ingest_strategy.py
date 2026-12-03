# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for BigQuery ingest strategies (GCS load job, Direct Arrow upload, Storage Write stream)."""

from unittest.mock import MagicMock, patch

import pyarrow as pa
import pytest
from google.cloud import bigquery
from vertebra._vertebra import BigQueryError

from goe.offload.backend_api import BackendApiException
from goe.offload.bigquery.ingest_strategy import (
    DIRECT_ARROW_UPLOAD_THRESHOLD_BYTES,
    BigQueryIngestStrategyProtocol,
    BigQueryLoadRequest,
    DirectArrowUploadStrategy,
    GcsLoadJobStrategy,
    StorageWriteStreamStrategy,
    select_bigquery_ingest_strategy,
)
from goe.offload.offload_constants import FILE_STORAGE_FORMAT_AVRO, FILE_STORAGE_FORMAT_PARQUET

KMS_KEY = "projects/kms-project/locations/US/keyRings/ring-name/cryptoKeys/key-name"


def test_gcs_load_job_strategy_executes_and_formats_golden_command() -> None:
    """GcsLoadJobStrategy formats the golden command, configures LoadJobConfig, and supports dry_run."""
    strategy = GcsLoadJobStrategy()
    assert isinstance(strategy, BigQueryIngestStrategyProtocol)

    request = BigQueryLoadRequest(
        project="bq-project",
        dataset="target_ds_load",
        table="sales_rbo",
        staging_format=FILE_STORAGE_FORMAT_AVRO,
        source_uri="gs://b/target_ds_load/sales_rbo/part*",
        write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE,
        kms_key_name=KMS_KEY,
        labels={"goe_version": "2_0"},
        dry_run=True,
    )
    bq_client = MagicMock(project="bq-project")
    logged: list[str] = []
    dry_result = strategy.execute(request, bq_client=bq_client, log_fn=lambda msg, **_kw: logged.append(msg))
    assert dry_result.strategy_name == "GCS_LOAD_JOB"
    assert dry_result.commands == (
        "BigQuery load job: gs://b/target_ds_load/sales_rbo/part* -> "
        "bq-project.target_ds_load.sales_rbo (format=AVRO, write_disposition=WRITE_TRUNCATE)",
    )
    assert logged == list(dry_result.commands)
    bq_client.load_table_from_uri.assert_not_called()

    exec_request = BigQueryLoadRequest(
        project="bq-project",
        dataset="target_ds",
        table="sales_rbo",
        staging_format=FILE_STORAGE_FORMAT_PARQUET,
        source_uri="gs://b/target_ds_load/sales_rbo/part*",
        write_disposition=bigquery.WriteDisposition.WRITE_APPEND,
        kms_key_name=KMS_KEY,
        labels={"goe_version": "2_0"},
        dry_run=False,
    )
    load_job = MagicMock(job_id="job-load-1", output_rows=42, output_bytes=4096)
    bq_client.load_table_from_uri.return_value = load_job
    result = strategy.execute(exec_request, bq_client=bq_client)
    assert result.job_id == "job-load-1"
    assert result.output_rows == 42
    assert result.output_bytes == 4096
    uri, dest = bq_client.load_table_from_uri.call_args.args[:2]
    job_config = bq_client.load_table_from_uri.call_args.kwargs["job_config"]
    assert uri == "gs://b/target_ds_load/sales_rbo/part*"
    assert dest == "bq-project.target_ds.sales_rbo"
    assert job_config.write_disposition == bigquery.WriteDisposition.WRITE_APPEND
    assert set(job_config.decimal_target_types) == {"NUMERIC", "BIGNUMERIC", "STRING"}
    assert job_config.destination_encryption_configuration.kms_key_name == KMS_KEY


@pytest.mark.parametrize("source_kind", ["table", "reader", "batch"])
def test_direct_arrow_upload_strategy_streams_via_sync_bigquery_client(source_kind: str) -> None:
    """DirectArrowUploadStrategy streams Table, RecordBatchReader, and RecordBatch via append_arrow(mode='pending')."""
    strategy = DirectArrowUploadStrategy()
    assert isinstance(strategy, BigQueryIngestStrategyProtocol)

    arrow_source = _build_arrow_source(source_kind)
    bq_client = MagicMock(project="bq-project")
    write_client = MagicMock()
    stream_path = "projects/bq-project/datasets/target_ds/tables/orders/streams/direct-1"
    write_client.append_arrow.return_value = {
        "appended_rows": 3,
        "write_stream": stream_path,
    }

    request = BigQueryLoadRequest(
        project="bq-project",
        dataset="target_ds",
        table="orders",
        arrow_source=arrow_source,
        payload_bytes=128,
        write_disposition=bigquery.WriteDisposition.WRITE_APPEND,
        labels={"goe_command": "offload"},
    )
    result = strategy.execute(request, bq_client=bq_client, write_client=write_client)
    assert result.strategy_name == "DIRECT_ARROW"
    assert result.output_rows == 3
    assert result.output_bytes is not None and result.output_bytes > 0
    assert result.stream_names == (stream_path,)
    bq_client.load_table_from_uri.assert_not_called()
    bq_client.load_table_from_dataframe.assert_not_called()

    parent_arg, ipc_arg = write_client.append_arrow.call_args.args[:2]
    assert parent_arg == "projects/bq-project/datasets/target_ds/tables/orders"
    assert write_client.append_arrow.call_args.kwargs == {"mode": "pending"}
    decoded = pa.ipc.open_stream(ipc_arg).read_all()
    assert decoded.to_pydict() == {"id": [1, 2, 3], "name": ["a", "b", "c"]}


def test_storage_write_stream_strategy_pending_commit_and_error_wrapping() -> None:
    """StorageWriteStreamStrategy streams Arrow IPC batches via append_arrow(mode='pending') and wraps errors."""
    strategy = StorageWriteStreamStrategy()
    assert isinstance(strategy, BigQueryIngestStrategyProtocol)

    schema = pa.schema([("id", pa.int64()), ("amount", pa.dictionary(pa.int8(), pa.string()))])
    batch1 = pa.record_batch(
        [pa.array([1, 2], type=pa.int64()), pa.array(["10.00", "20.00"]).dictionary_encode()],
        schema=schema,
    )
    batch2 = pa.record_batch(
        [pa.array([3], type=pa.int64()), pa.array(["30.00"]).dictionary_encode()],
        schema=schema,
    )
    reader = pa.RecordBatchReader.from_batches(schema, [batch1, batch2])

    stream_path = "projects/bq-project/datasets/target_ds/tables/orders/streams/s1"
    write_client = MagicMock()
    write_client.append_arrow.return_value = {
        "appended_rows": 3,
        "write_stream": stream_path,
    }
    bq_client = MagicMock(project="bq-project")

    request = BigQueryLoadRequest(
        project="bq-project",
        dataset="target_ds",
        table="orders",
        arrow_source=reader,
        write_disposition=bigquery.WriteDisposition.WRITE_APPEND,
    )
    result = strategy.execute(request, bq_client=bq_client, write_client=write_client)

    assert result.strategy_name == "STORAGE_WRITE"
    assert result.output_rows == 3
    assert result.output_bytes is not None and result.output_bytes > 0
    assert result.stream_names == (stream_path,)
    parent_arg, ipc_arg = write_client.append_arrow.call_args.args[:2]
    assert parent_arg == "projects/bq-project/datasets/target_ds/tables/orders"
    assert write_client.append_arrow.call_args.kwargs == {"mode": "pending"}
    decoded = pa.ipc.open_stream(ipc_arg).read_all()
    assert decoded.to_pydict() == {"id": [1, 2, 3], "amount": ["10.00", "20.00", "30.00"]}
    write_client.close.assert_not_called()

    write_client.append_arrow.side_effect = BigQueryError("stream already committed")
    with pytest.raises(BackendApiException, match="stream already committed"):
        strategy.execute(
            BigQueryLoadRequest(
                project="bq-project",
                dataset="target_ds",
                table="orders",
                arrow_source=pa.Table.from_batches([batch1]),
                write_disposition=bigquery.WriteDisposition.WRITE_APPEND,
            ),
            bq_client=bq_client,
            write_client=write_client,
        )


@pytest.mark.parametrize(
    ("strategy_cls", "expected_prefix"),
    [
        (DirectArrowUploadStrategy, "BigQuery direct Arrow load: arrow_stream -> bq-project.target_ds.orders"),
        (StorageWriteStreamStrategy, "BigQuery Storage Write PENDING stream: arrow_ipc -> bq-project.target_ds.orders"),
    ],
)
def test_arrow_strategies_dry_run_and_invalid_arrow_source(
    strategy_cls: type[DirectArrowUploadStrategy | StorageWriteStreamStrategy],
    expected_prefix: str,
) -> None:
    """Arrow ingest strategies honor dry_run without network calls and reject None or invalid arrow_source."""
    strategy = strategy_cls()
    bq_client = MagicMock(project="bq-project")
    write_client = MagicMock()

    with pytest.raises(BackendApiException, match="non-None arrow_source"):
        strategy.execute(
            BigQueryLoadRequest(project="bq-project", dataset="target_ds", table="orders", arrow_source=None),
            bq_client=bq_client,
            write_client=write_client,
        )

    with pytest.raises(BackendApiException, match="Unsupported Arrow source type"):
        strategy.execute(
            BigQueryLoadRequest(project="bq-project", dataset="target_ds", table="orders", arrow_source={"id": [1]}),
            bq_client=bq_client,
            write_client=write_client,
        )

    dry_res = strategy.execute(
        BigQueryLoadRequest(
            project="bq-project",
            dataset="target_ds",
            table="orders",
            arrow_source=pa.table({"id": [1]}),
            write_disposition=bigquery.WriteDisposition.WRITE_APPEND,
            dry_run=True,
        ),
        bq_client=bq_client,
        write_client=write_client,
    )
    assert len(dry_res.commands) == 1
    assert dry_res.commands[0].startswith(expected_prefix)
    write_client.append_arrow.assert_not_called()


@pytest.mark.parametrize("strategy_cls", [DirectArrowUploadStrategy, StorageWriteStreamStrategy])
@pytest.mark.parametrize(
    "disposition",
    [bigquery.WriteDisposition.WRITE_TRUNCATE, bigquery.WriteDisposition.WRITE_EMPTY],
)
def test_arrow_strategies_reject_non_append_write_disposition(
    strategy_cls: type[DirectArrowUploadStrategy | StorageWriteStreamStrategy],
    disposition: str,
) -> None:
    """Arrow Storage Write strategies reject non-append write dispositions instead of silently appending."""
    strategy = strategy_cls()
    write_client = MagicMock()
    with (
        patch("goe.offload.bigquery.ingest_strategy.SyncBigQueryClient") as client_cls,
        pytest.raises(BackendApiException, match="WRITE_APPEND"),
    ):
        strategy.execute(
            BigQueryLoadRequest(
                project="bq-project",
                dataset="target_ds",
                table="orders",
                arrow_source=pa.table({"id": [1]}),
                write_disposition=disposition,
            ),
            bq_client=None,
            write_client=write_client,
        )
    write_client.append_arrow.assert_not_called()
    client_cls.assert_not_called()


@pytest.mark.parametrize("strategy_cls", [DirectArrowUploadStrategy, StorageWriteStreamStrategy])
@pytest.mark.parametrize("empty_kind", ["table", "reader", "batch", "zero_row_batches"])
def test_arrow_strategies_short_circuit_zero_row_payload_without_client(
    strategy_cls: type[DirectArrowUploadStrategy | StorageWriteStreamStrategy],
    empty_kind: str,
) -> None:
    """Zero-row Arrow sources return a 0-row/0-byte result before constructing or calling SyncBigQueryClient."""
    strategy = strategy_cls()
    empty_source = _build_empty_arrow_source(empty_kind)
    write_client = MagicMock()

    with patch("goe.offload.bigquery.ingest_strategy.SyncBigQueryClient") as client_cls:
        result_ephemeral = strategy.execute(
            BigQueryLoadRequest(
                project="bq-project",
                dataset="target_ds",
                table="orders",
                arrow_source=empty_source,
                write_disposition=bigquery.WriteDisposition.WRITE_APPEND,
            ),
            bq_client=None,
            write_client=None,
        )
    assert result_ephemeral.strategy_name == strategy.strategy_name
    assert result_ephemeral.output_rows == 0
    assert result_ephemeral.output_bytes == 0
    assert result_ephemeral.stream_names == ()
    client_cls.assert_not_called()

    result_injected = strategy.execute(
        BigQueryLoadRequest(
            project="bq-project",
            dataset="target_ds",
            table="orders",
            arrow_source=_build_empty_arrow_source(empty_kind),
            write_disposition=bigquery.WriteDisposition.WRITE_APPEND,
        ),
        bq_client=None,
        write_client=write_client,
    )
    assert result_injected.output_rows == 0
    assert result_injected.output_bytes == 0
    assert result_injected.stream_names == ()
    write_client.append_arrow.assert_not_called()


@pytest.mark.parametrize(
    ("request_labels", "expected_labels"),
    [
        ({"goe_command": "offload", "goe_version": "2_0"}, {"goe_command": "offload", "goe_version": "2_0"}),
        ({}, None),
    ],
)
def test_arrow_strategy_creates_and_closes_ephemeral_sync_client_when_omitted(
    request_labels: dict[str, str],
    expected_labels: dict[str, str] | None,
) -> None:
    """When write_client is None, Arrow ingest strategies forward labels to SyncBigQueryClient and close it."""
    ephemeral_client = MagicMock()
    ephemeral_client.append_arrow.return_value = {
        "appended_rows": 2,
        "write_stream": "projects/bq-project/datasets/target_ds/tables/orders/streams/ephemeral",
    }
    shared_cache = object()
    with (
        patch(
            "goe.offload.bigquery.ingest_strategy.build_gcp_auth_options",
            return_value={"allow_ambient_adc": "true"},
        ) as auth_mock,
        patch(
            "goe.offload.bigquery.ingest_strategy.build_gcp_token_cache",
            return_value=shared_cache,
        ) as token_cache_mock,
        patch(
            "goe.offload.bigquery.ingest_strategy.SyncBigQueryClient",
            return_value=ephemeral_client,
        ) as client_cls,
    ):
        result = DirectArrowUploadStrategy().execute(
            BigQueryLoadRequest(
                project="bq-project",
                dataset="target_ds",
                table="orders",
                arrow_source=pa.table({"id": [1, 2]}),
                write_disposition=bigquery.WriteDisposition.WRITE_APPEND,
                labels=request_labels,
            ),
            bq_client=None,
        )
    assert result.output_rows == 2
    auth_mock.assert_called_once_with()
    token_cache_mock.assert_called_once_with()
    client_cls.assert_called_once_with(
        project_id="bq-project",
        labels=expected_labels,
        auth_options={"allow_ambient_adc": "true"},
        token_cache=shared_cache,
    )
    ephemeral_client.close.assert_called_once_with()


@pytest.mark.parametrize("strategy_cls", [DirectArrowUploadStrategy, StorageWriteStreamStrategy])
def test_arrow_strategies_forward_explicit_token_cache_to_ephemeral_client(
    strategy_cls: type[DirectArrowUploadStrategy | StorageWriteStreamStrategy],
) -> None:
    """Explicit token_cache is forwarded directly to SyncBigQueryClient without calling build_gcp_token_cache()."""
    ephemeral_client = MagicMock()
    ephemeral_client.append_arrow.return_value = {
        "appended_rows": 1,
        "write_stream": "projects/bq-project/datasets/target_ds/tables/orders/streams/explicit-tc",
    }
    explicit_cache = object()
    with (
        patch(
            "goe.offload.bigquery.ingest_strategy.build_gcp_auth_options",
            return_value={"allow_ambient_adc": "true"},
        ),
        patch("goe.offload.bigquery.ingest_strategy.build_gcp_token_cache") as token_cache_mock,
        patch(
            "goe.offload.bigquery.ingest_strategy.SyncBigQueryClient",
            return_value=ephemeral_client,
        ) as client_cls,
    ):
        result = strategy_cls().execute(
            BigQueryLoadRequest(
                project="bq-project",
                dataset="target_ds",
                table="orders",
                arrow_source=pa.table({"id": [99]}),
                write_disposition=bigquery.WriteDisposition.WRITE_APPEND,
            ),
            bq_client=None,
            token_cache=explicit_cache,
        )
    assert result.output_rows == 1
    token_cache_mock.assert_not_called()
    assert client_cls.call_args.kwargs["token_cache"] is explicit_cache
    ephemeral_client.close.assert_called_once_with()


def test_strategy_selection_by_mode_and_payload_size() -> None:
    """select_bigquery_ingest_strategy routes by ingest_mode, Arrow availability, and 10 MiB cutoff."""
    s_small = select_bigquery_ingest_strategy(
        ingest_mode="AUTO",
        payload_bytes=512 * 1024,
        has_arrow_source=True,
    )
    assert isinstance(s_small, DirectArrowUploadStrategy)

    s_exact_threshold = select_bigquery_ingest_strategy(
        ingest_mode="AUTO",
        payload_bytes=DIRECT_ARROW_UPLOAD_THRESHOLD_BYTES,
        has_arrow_source=True,
    )
    assert isinstance(s_exact_threshold, GcsLoadJobStrategy)

    s_large = select_bigquery_ingest_strategy(
        ingest_mode="AUTO",
        payload_bytes=25 * 1024 * 1024,
        has_arrow_source=True,
    )
    assert isinstance(s_large, GcsLoadJobStrategy)

    s_uri_only = select_bigquery_ingest_strategy(
        ingest_mode="AUTO",
        payload_bytes=1024,
        has_arrow_source=False,
    )
    assert isinstance(s_uri_only, GcsLoadJobStrategy)

    s_storage_write = select_bigquery_ingest_strategy(
        ingest_mode="STORAGE_WRITE",
        payload_bytes=50 * 1024 * 1024,
        has_arrow_source=True,
    )
    assert isinstance(s_storage_write, StorageWriteStreamStrategy)


def test_observability_spans_recorded() -> None:
    """GCS load and Arrow Storage Write strategies invoke traced_bigquery_job and record metadata."""
    bq_client = MagicMock(project="bq-project")
    bq_client.load_table_from_uri.return_value = MagicMock(job_id="j1", output_rows=5, output_bytes=100)
    with patch("goe.offload.bigquery.ingest_strategy.traced_bigquery_job") as traced_mock:
        GcsLoadJobStrategy().execute(
            BigQueryLoadRequest(
                project="bq-project",
                dataset="ds",
                table="tbl",
                source_uri="gs://b/p/part*",
            ),
            bq_client=bq_client,
        )
    traced_mock.assert_called_once_with("load", "bq-project")

    write_client = MagicMock()
    write_client.append_arrow.return_value = {
        "appended_rows": 2,
        "write_stream": "projects/bq-project/datasets/ds/tables/tbl/streams/s1",
    }
    with (
        patch("goe.offload.bigquery.ingest_strategy.traced_bigquery_job") as traced_stream_mock,
        patch("goe.offload.bigquery.ingest_strategy.record_bigquery_stream_metadata") as record_stream_mock,
    ):
        StorageWriteStreamStrategy().execute(
            BigQueryLoadRequest(
                project="bq-project",
                dataset="ds",
                table="tbl",
                arrow_source=pa.table({"id": [1, 2]}),
                write_disposition=bigquery.WriteDisposition.WRITE_APPEND,
            ),
            bq_client=bq_client,
            write_client=write_client,
        )
    traced_stream_mock.assert_called_once_with("storage_write", "bq-project")
    assert record_stream_mock.call_count == 1


def _build_arrow_source(kind: str) -> pa.Table | pa.RecordBatchReader | pa.RecordBatch:
    """Construct a 3-row PyArrow Table, RecordBatchReader, or RecordBatch for parameterized tests."""
    table = pa.table({"id": [1, 2, 3], "name": ["a", "b", "c"]})
    if kind == "table":
        return table
    if kind == "reader":
        return pa.RecordBatchReader.from_batches(table.schema, table.to_batches())
    return table.combine_chunks().to_batches()[0]


def _build_empty_arrow_source(kind: str) -> pa.Table | pa.RecordBatchReader | pa.RecordBatch:
    """Construct a 0-row PyArrow Table, RecordBatchReader, or RecordBatch for parameterized tests."""
    schema = pa.schema([("id", pa.int64()), ("name", pa.string())])
    empty_batch = pa.record_batch([pa.array([], type=pa.int64()), pa.array([], type=pa.string())], schema=schema)
    if kind == "table":
        return pa.Table.from_batches([], schema=schema)
    if kind == "reader":
        return pa.RecordBatchReader.from_batches(schema, iter(()))
    if kind == "batch":
        return empty_batch
    return pa.RecordBatchReader.from_batches(schema, [empty_batch, empty_batch])
