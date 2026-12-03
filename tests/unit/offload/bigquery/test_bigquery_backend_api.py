# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for BackendBigQueryApi capabilities, CachedBackendCatalog, warm_schema, execute_ingest, and read_table_arrow."""

import os
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pyarrow as pa
import pytest
from google.cloud import bigquery
from vertebra._bigquery import SyncBigQueryClient
from vertebra._vertebra import ArrowCursor as RustArrowCursor
from vertebra._vertebra import BigQueryError
from vertebra.storage import SyncGcpTokenCache

from goe.config.gcp_credentials import clear_gcp_credentials_cache
from goe.offload.backend_api import BackendApiException
from goe.offload.backend_cache import BackendTableSnapshot
from goe.offload.backend_capabilities import BackendCapabilities
from goe.offload.bigquery.bigquery_backend_api import BackendBigQueryApi
from goe.offload.bigquery.ingest_strategy import (
    BigQueryLoadRequest,
    DirectArrowUploadStrategy,
    GcsLoadJobStrategy,
    StorageWriteStreamStrategy,
)
from goe.offload.offload_constants import DBTYPE_BIGQUERY, FILE_STORAGE_FORMAT_PARQUET
from goe.offload.offload_messages import OffloadMessages
from goe.offload.schema.column_spec import BIGQUERY_TYPE_INT64, BIGQUERY_TYPE_NUMERIC, ColumnDialect, ColumnSpec
from goe.serializers import encode_json
from tests.unit.test_functions import FAKE_ORACLE_BQ_ENV, build_mock_options


def test_bigquery_api_uses_backend_capabilities_and_cached_catalog() -> None:
    """BackendBigQueryApi exposes BackendCapabilities.for_bigquery() and caches/evicts native handles via catalog."""
    options = build_mock_options(FAKE_ORACLE_BQ_ENV)
    messages = OffloadMessages()
    api = BackendBigQueryApi(options, DBTYPE_BIGQUERY, messages, dry_run=True, do_not_connect=True)
    api._client = MagicMock(project="bq-project")

    assert api.capabilities == BackendCapabilities.for_bigquery()

    fake_table = MagicMock(
        schema=[SimpleNamespace(name="ID", field_type="INT64", is_nullable=False)],
        clustering_fields=["ID"],
    )
    api._client.get_table.return_value = fake_table

    first = api._get_bq_table("PROD_DS", "ORDERS")
    second = api._get_bq_table("PROD_DS", "ORDERS")
    assert first is fake_table
    assert second is fake_table
    api._client.get_table.assert_called_once_with("bq-project.PROD_DS.ORDERS")
    assert api.catalog.get_snapshot("PROD_DS", "ORDERS") is not None

    api.add_columns("PROD_DS", "ORDERS", [("AMOUNT", "NUMERIC")])
    assert api.catalog.get_snapshot("PROD_DS", "ORDERS") is None

    api._get_bq_table("PROD_DS", "ORDERS")
    assert api.catalog.get_snapshot("PROD_DS", "ORDERS") is not None
    api.alter_sort_columns("PROD_DS", "ORDERS", ["ID", "AMOUNT"])
    assert api.catalog.get_snapshot("PROD_DS", "ORDERS") is None

    api._get_bq_table("PROD_DS", "ORDERS")
    assert api.catalog.get_snapshot("PROD_DS", "ORDERS") is not None
    api.drop_table("PROD_DS", "ORDERS")
    assert api.catalog.get_snapshot("PROD_DS", "ORDERS") is None


def test_bigquery_api_warm_schema_populates_catalog_in_two_queries() -> None:
    """warm_schema batch-loads dataset tables and columns in two INFORMATION_SCHEMA queries."""
    options = build_mock_options(FAKE_ORACLE_BQ_ENV)
    messages = OffloadMessages()
    api = BackendBigQueryApi(options, DBTYPE_BIGQUERY, messages, dry_run=False, do_not_connect=True)
    api._client = MagicMock(project="bq-project")

    tables_rows = [
        ("ORDERS", "BASE TABLE"),
        ("ORDERS_VW", "VIEW"),
    ]
    columns_rows = [
        ("ORDERS", "ID", "INT64", "NO"),
        ("ORDERS", "AMOUNT", "NUMERIC(12, 2)", "YES"),
        ("ORDERS_VW", "ID", "INT64", "YES"),
    ]

    with patch.object(api, "execute_query_fetch_all", side_effect=[tables_rows, columns_rows]) as fetch_mock:
        warmed = api.warm_schema("PROD_DS")

    assert warmed == 2
    assert fetch_mock.call_count == 2
    assert "INFORMATION_SCHEMA.TABLES" in fetch_mock.call_args_list[0].args[0]
    assert "INFORMATION_SCHEMA.COLUMNS" in fetch_mock.call_args_list[1].args[0]

    assert api.table_exists("PROD_DS", "ORDERS") is True
    assert api.table_exists("PROD_DS", "ORDERS_VW") is False
    cols = api.get_columns("PROD_DS", "ORDERS")
    assert len(cols) == 2
    assert cols[0].name == "ID"
    assert cols[0].data_type == BIGQUERY_TYPE_INT64
    assert cols[0].nullable is False
    assert cols[1].name == "AMOUNT"
    assert cols[1].data_type == BIGQUERY_TYPE_NUMERIC
    assert cols[1].data_precision == 12
    assert cols[1].data_scale == 2
    api._client.get_table.assert_not_called()


def test_bigquery_api_execute_ingest_invalidates_table_size_cache() -> None:
    """execute_ingest runs the strategy and resets size_calculated while keeping cached column definitions."""
    options = build_mock_options(FAKE_ORACLE_BQ_ENV)
    messages = OffloadMessages()
    api = BackendBigQueryApi(options, DBTYPE_BIGQUERY, messages, dry_run=False, do_not_connect=True)
    api._client = MagicMock(project="bq-project")
    api._client.load_table_from_uri.return_value = MagicMock(job_id="job-99", output_rows=10, output_bytes=2048)

    cached_col = ColumnSpec(ColumnDialect.BIGQUERY, "ID", data_type=BIGQUERY_TYPE_INT64, nullable=False)
    api.catalog.put_snapshot(
        BackendTableSnapshot(
            db_name="PROD_DS",
            table_name="ORDERS",
            exists=True,
            columns=(cached_col,),
            size_bytes=1024,
            size_calculated=True,
            row_count=5,
            row_count_calculated=True,
            fetched_at=time.monotonic(),
        )
    )

    request = BigQueryLoadRequest(
        project="bq-project",
        dataset="PROD_DS",
        table="ORDERS",
        staging_format=FILE_STORAGE_FORMAT_PARQUET,
        source_uri="gs://b/prod_ds_load/orders/part*",
    )
    result = api.execute_ingest(request, strategy=GcsLoadJobStrategy())
    assert result.job_id == "job-99"
    assert result.output_rows == 10

    snap = api.catalog.get_snapshot("PROD_DS", "ORDERS")
    assert snap is not None
    assert snap.columns == (cached_col,)
    assert snap.size_calculated is False
    assert snap.size_bytes is None
    assert snap.row_count_calculated is False


def test_bigquery_api_lazily_wires_sync_bigquery_client_for_arrow_ingest_and_close() -> None:
    """BackendBigQueryApi lazily initializes SyncBigQueryClient with resolved auth_options and closes it on close()."""
    options = build_mock_options(FAKE_ORACLE_BQ_ENV)
    messages = OffloadMessages()
    rest_client = MagicMock(project="bq-project")
    storage_client = MagicMock()
    storage_client.append_arrow.return_value = {
        "appended_rows": 2,
        "write_stream": "projects/bq-project/datasets/PROD_DS/tables/ORDERS/streams/s1",
    }

    with patch.object(BackendBigQueryApi, "_get_bq_client", return_value=rest_client):
        api = BackendBigQueryApi(options, DBTYPE_BIGQUERY, messages, dry_run=False, do_not_connect=False)

    assert api._storage_client is None
    assert not hasattr(api, "_gcp_token_cache")

    request = BigQueryLoadRequest(
        project="bq-project",
        dataset="PROD_DS",
        table="ORDERS",
        arrow_source=pa.table({"ID": [10, 20]}),
        payload_bytes=64,
        write_disposition=bigquery.WriteDisposition.WRITE_APPEND,
    )
    fake_token_cache = SyncGcpTokenCache(
        {"allow_ambient_adc": "true", "project_id": "bq-project"},
        ["https://www.googleapis.com/auth/cloud-platform"],
    )
    with (
        patch(
            "goe.offload.bigquery.bigquery_backend_api.build_gcp_auth_options",
            return_value={"allow_ambient_adc": "true", "quota_project_id": "quota-proj"},
        ) as auth_opts_mock,
        patch(
            "goe.offload.bigquery.bigquery_backend_api.build_gcp_token_cache",
            return_value=fake_token_cache,
        ) as token_cache_mock,
        patch(
            "goe.offload.bigquery.bigquery_backend_api.SyncBigQueryClient",
            return_value=storage_client,
        ) as sync_client_cls,
    ):
        first = api.execute_ingest(request, strategy=DirectArrowUploadStrategy())
        second = api.execute_ingest(request, strategy=DirectArrowUploadStrategy())

    assert first.output_rows == 2
    assert second.output_rows == 2
    auth_opts_mock.assert_called_once_with(options)
    token_cache_mock.assert_called_once_with(options)
    sync_client_cls.assert_called_once()
    assert sync_client_cls.call_args.kwargs["project_id"] == "bq-project"
    assert sync_client_cls.call_args.kwargs["auth_options"] == {
        "allow_ambient_adc": "true",
        "quota_project_id": "quota-proj",
    }
    assert sync_client_cls.call_args.kwargs["token_cache"] is fake_token_cache
    assert storage_client.append_arrow.call_count == 2

    api.close()
    storage_client.close.assert_called_once_with()
    rest_client.close.assert_called_once_with()
    assert api._storage_client is None
    assert api._client is None


def test_bigquery_api_constructs_real_sync_bigquery_client_with_shared_token_cache(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """_get_storage_client builds a real native SyncBigQueryClient accepting a shared SyncGcpTokenCache."""
    adc_path = tmp_path / "adc.json"
    adc_path.write_text(
        encode_json({"type": "authorized_user", "client_id": "cid", "client_secret": "csec", "refresh_token": "rtok"}),
        encoding="utf-8",
    )
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(adc_path))
    monkeypatch.delenv("GOOGLE_IMPERSONATE_SERVICE_ACCOUNT", raising=False)
    clear_gcp_credentials_cache()
    options = build_mock_options(FAKE_ORACLE_BQ_ENV)
    rest_client = MagicMock(project="bq-project")
    try:
        with patch.object(BackendBigQueryApi, "_get_bq_client", return_value=rest_client):
            api = BackendBigQueryApi(options, DBTYPE_BIGQUERY, OffloadMessages(), dry_run=False, do_not_connect=False)
        try:
            client = api._get_storage_client()
            assert isinstance(client, SyncBigQueryClient)
            assert client is api._get_storage_client()
        finally:
            api.close()
    finally:
        clear_gcp_credentials_cache()


@pytest.mark.parametrize("strategy_cls", [DirectArrowUploadStrategy, StorageWriteStreamStrategy])
def test_bigquery_api_execute_ingest_rejects_arrow_when_do_not_connect_is_true(
    strategy_cls: type[DirectArrowUploadStrategy | StorageWriteStreamStrategy],
) -> None:
    """execute_ingest raises BackendApiException on live Arrow ingest when do_not_connect=True."""
    options = build_mock_options(FAKE_ORACLE_BQ_ENV)
    messages = OffloadMessages()
    api = BackendBigQueryApi(options, DBTYPE_BIGQUERY, messages, dry_run=False, do_not_connect=True)

    live_request = BigQueryLoadRequest(
        project="bq-project",
        dataset="PROD_DS",
        table="ORDERS",
        arrow_source=pa.table({"ID": [10, 20]}),
        payload_bytes=64,
        write_disposition=bigquery.WriteDisposition.WRITE_APPEND,
        dry_run=False,
    )
    with (
        patch("goe.offload.bigquery.ingest_strategy.SyncBigQueryClient") as ephemeral_cls,
        pytest.raises(BackendApiException, match="BigQuery Storage Write client is not connected"),
    ):
        api.execute_ingest(live_request, strategy=strategy_cls())
    ephemeral_cls.assert_not_called()

    dry_request = BigQueryLoadRequest(
        project="bq-project",
        dataset="PROD_DS",
        table="ORDERS",
        arrow_source=pa.table({"ID": [10, 20]}),
        payload_bytes=64,
        write_disposition=bigquery.WriteDisposition.WRITE_APPEND,
        dry_run=True,
    )
    dry_result = api.execute_ingest(dry_request, strategy=strategy_cls())
    assert dry_result.strategy_name == strategy_cls.strategy_name


def test_bigquery_api_read_table_arrow_streams_vtbarrow_and_handles_errors() -> None:
    """BackendBigQueryApi.read_table_arrow delegates to SyncBigQueryClient.read_table_arrow and unlinks VTBARROW SHM."""
    options = build_mock_options(FAKE_ORACLE_BQ_ENV)
    messages = OffloadMessages()
    api = BackendBigQueryApi(options, DBTYPE_BIGQUERY, messages, dry_run=False, do_not_connect=True)
    api._client = MagicMock(project="bq-project")

    with pytest.raises(BackendApiException, match="not connected"):
        api.read_table_arrow("PROD_DS", "ORDERS")

    source_table = pa.table({"ID": [11, 12], "AMOUNT": ["100.50", "250.75"]})
    sink = pa.BufferOutputStream()
    with pa.ipc.new_stream(sink, source_table.schema) as writer:
        writer.write_table(source_table)
    ipc_bytes = sink.getvalue().to_pybytes()
    shm_name = f"/vtb-bq-api-test-{os.getpid()}"
    shm_cursor = RustArrowCursor.write_ipc_to_shm(shm_name, ipc_bytes, 2)

    storage_client = MagicMock()
    storage_client.read_table_arrow.return_value = shm_cursor
    api._storage_client = storage_client

    reader = api.read_table_arrow(
        "PROD_DS",
        "ORDERS",
        columns=["ID", "AMOUNT"],
        row_restriction="ID > 10",
    )
    assert isinstance(reader, pa.RecordBatchReader)
    assert not os.path.exists(f"/dev/shm{shm_name}")
    assert reader.read_all().to_pydict() == {"ID": [11, 12], "AMOUNT": ["100.50", "250.75"]}
    storage_client.read_table_arrow.assert_called_once_with(
        project_id="bq-project",
        dataset_id="PROD_DS",
        table_id="ORDERS",
        selected_fields=["ID", "AMOUNT"],
        row_restriction="ID > 10",
    )

    closed_count = 0

    class _ClosableStreamCursor:
        def __arrow_c_stream__(self, requested_schema: object = None) -> object:
            return source_table.__arrow_c_stream__(requested_schema)

        def close(self) -> None:
            nonlocal closed_count
            closed_count += 1

    storage_client.read_table_arrow.return_value = _ClosableStreamCursor()
    custom_reader = api.read_table_arrow("PROD_DS", "ORDERS")
    assert closed_count == 1
    assert custom_reader.read_all().to_pydict() == {"ID": [11, 12], "AMOUNT": ["100.50", "250.75"]}

    storage_client.read_table_arrow.side_effect = BigQueryError("storage read permission denied")
    with pytest.raises(BackendApiException, match="storage read permission denied"):
        api.read_table_arrow("PROD_DS", "ORDERS")
