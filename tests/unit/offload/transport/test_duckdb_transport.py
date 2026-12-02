# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""OffloadTransportDuckDB batch planning, GCS bearer secret refresh, and error translation behavior."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from vertebra.db import OperationalError
from vertebra.storage import SyncGcsBearerSecretProvider

from goe.offload.offload_transport_rdbms_api import (
    TRANSPORT_ROW_SOURCE_QUERY_SPLIT_BY_EXTENT,
    TRANSPORT_ROW_SOURCE_QUERY_SPLIT_BY_ID_RANGE,
    TRANSPORT_ROW_SOURCE_QUERY_SPLIT_BY_MOD,
    TRANSPORT_ROW_SOURCE_QUERY_SPLIT_BY_PARTITION,
    TRANSPORT_ROW_SOURCE_QUERY_SPLIT_BY_SUBPARTITION,
)
from goe.offload.schema.column_spec import PARQUET_TYPE_INT64, PARQUET_TYPE_STRING, ColumnDialect, ColumnSpec
from goe.offload.transport.constants import TRANSPORT_CXT_BYTES, TRANSPORT_CXT_ROWS
from goe.offload.transport.duckdb import DuckDBEngine, DuckDBParquetWriter, DuckDBSessionConfig, ParquetWriteOptions
from goe.offload.transport.duckdb_constants import DUCKDB_GCS_SCOPE
from goe.offload.transport.duckdb_transport import OffloadTransportDuckDB
from goe.offload.transport.protocol import OffloadTransportException

MODULE = "goe.offload.transport.duckdb_transport"
SCN = 555666777
PASSWORD = "SuperSecretPass123!"


class _FakeGcpTokenCache:
    """In-memory SyncGcpTokenCache double tracking token fetches and rotation across batches."""

    def __init__(self, initial_token: str) -> None:
        self._token = initial_token
        self.generation = 1
        self._refresh_due = False
        self.get_token_calls = 0

    def needs_refresh(self) -> bool:
        """Return True when the cached bearer token requires refresh."""
        return self._refresh_due

    def invalidate(self, failed_generation: int) -> None:
        """Flag the active generation for refresh."""
        if failed_generation == self.generation:
            self._refresh_due = True

    def get_token(self) -> SimpleNamespace:
        """Return the current access token snapshot and advance generation when refreshing."""
        self.get_token_calls += 1
        if self._refresh_due:
            self.generation += 1
            self._refresh_due = False
        return SimpleNamespace(access_token=self._token)

    def rotate_token(self, next_token: str) -> None:
        """Stage a rotated OAuth2 bearer token."""
        self._token = next_token
        self._refresh_due = True


@pytest.mark.parametrize(
    "split_type",
    [
        TRANSPORT_ROW_SOURCE_QUERY_SPLIT_BY_PARTITION,
        TRANSPORT_ROW_SOURCE_QUERY_SPLIT_BY_SUBPARTITION,
        TRANSPORT_ROW_SOURCE_QUERY_SPLIT_BY_EXTENT,
        TRANSPORT_ROW_SOURCE_QUERY_SPLIT_BY_MOD,
        TRANSPORT_ROW_SOURCE_QUERY_SPLIT_BY_ID_RANGE,
    ],
)
def test_batch_queries_cover_every_batch_and_keep_scn(tmp_path: Path, split_type: str) -> None:
    """Every split type yields one SCN-pinned query per batch filtered on goe_offload_batch."""
    transport = _transport(tmp_path, split_type)
    queries = transport._batch_oracle_queries(None)
    assert len(queries) == 2
    assert f"AS OF SCN {SCN}" in queries[0]
    assert queries[0].endswith('WHERE "SALES".goe_offload_batch = 0')
    assert queries[0].startswith("SELECT /*+ NO_PARALLEL */ /* Offload_SALES */")
    assert f"AS OF SCN {SCN}" in queries[1]
    assert queries[1].endswith('WHERE "SALES".goe_offload_batch = 1')
    assert queries[1].startswith("SELECT /*+ NO_PARALLEL */ /* Offload_SALES */")
    if split_type == TRANSPORT_ROW_SOURCE_QUERY_SPLIT_BY_ID_RANGE:
        assert transport._get_transport_row_source_query.call_args.kwargs == {"id_col_min": 1, "id_col_max": 1000}


def test_empty_id_range_falls_back_to_mod(tmp_path: Path) -> None:
    """A blank id range switches the split to MOD like the Spark transports."""
    transport = _transport(tmp_path, TRANSPORT_ROW_SOURCE_QUERY_SPLIT_BY_ID_RANGE)
    transport._rdbms_api.get_id_range.return_value = (None, None)
    transport._batch_oracle_queries(None)
    assert transport._get_transport_row_source_query.call_args.args[0] == TRANSPORT_ROW_SOURCE_QUERY_SPLIT_BY_MOD


def test_missing_scn_fails_before_any_connection(tmp_path: Path) -> None:
    """A row source without AS OF SCN raises before DuckDB or credentials are touched."""
    transport = _transport(tmp_path)
    transport._get_transport_row_source_query.return_value = 'SELECT "ID" FROM "SH"."SALES"'
    with patch.object(transport, "_open_shared_engine") as open_eng, pytest.raises(ValueError, match="AS OF SCN"):
        transport.transport()
    open_eng.assert_not_called()


def test_dry_run_logs_and_runs_post_transport_without_duckdb(tmp_path: Path) -> None:
    """Dry-run logs extraction SQL, opens no connection and still runs post-transport tasks."""
    transport = _transport(tmp_path, dry_run=True)
    with (
        patch.object(transport, "_open_shared_engine") as open_eng,
        patch(f"{MODULE}.build_gcp_token_cache") as token_cache_fn,
    ):
        assert transport.transport() is None
    open_eng.assert_not_called()
    token_cache_fn.assert_not_called()
    transport._target_table.post_transport_tasks.assert_called_once_with(transport._staging_file)
    logged = " ".join(str(c.args[0]) for c in transport._messages.log.call_args_list)
    assert "gs://bucket/goe/sales_load/orders/part-00000.parquet" in logged


def test_execute_streams_batches_to_gcs_and_cleans_up(tmp_path: Path) -> None:
    """Execute mode wires SyncGcsBearerSecretProvider and runs one COPY per batch over a shared DuckDBEngine."""
    transport = _transport(tmp_path)
    cursors: list[MagicMock] = []
    engine = MagicMock()

    def make_cursor() -> MagicMock:
        cur = MagicMock()
        cur.execute.return_value.fetchone.return_value = (125,)
        cursors.append(cur)
        cm = MagicMock()
        cm.__enter__.return_value = cur
        cm.__exit__.return_value = False
        return cm

    engine.cursor.side_effect = make_cursor
    fake_cache = _FakeGcpTokenCache("test-access-token")
    with (
        patch.object(transport, "_open_shared_engine", return_value=engine) as open_eng,
        patch(f"{MODULE}.build_gcp_token_cache", return_value=fake_cache) as token_cache_fn,
    ):
        assert transport.transport() == 250

    token_cache_fn.assert_called_once_with(transport._offload_options, scopes=[DUCKDB_GCS_SCOPE])
    open_eng.assert_called_once()
    provider_arg = open_eng.call_args.args[1]
    assert isinstance(provider_arg, SyncGcsBearerSecretProvider)
    assert provider_arg.token_cache is fake_cache

    copies = sorted(c.args[0] for cur in cursors for c in cur.execute.call_args_list if c.args[0].startswith("COPY"))
    assert "TO 'gs://bucket/goe/sales_load/orders/part-00000.parquet'" in copies[0]
    assert "TO 'gs://bucket/goe/sales_load/orders/part-00001.parquet'" in copies[1]
    assert transport._transport_context == {TRANSPORT_CXT_ROWS: 250, TRANSPORT_CXT_BYTES: 4096}
    logged = " ".join(str(c.args[0]) for c in transport._messages.log.call_args_list)
    assert PASSWORD not in logged and "test-access-token" not in logged
    engine.close.assert_called_once()
    assert list(Path(transport._duckdb_temp_root).iterdir()) == []


def test_open_shared_engine_refreshes_gcs_bearer_secret_across_multi_batch_exports(tmp_path: Path) -> None:
    """Shared DuckDBEngine rotates temporary GCS bearer secrets across batches via SyncGcsBearerSecretProvider."""
    transport = _transport(tmp_path)
    fake_cache = _FakeGcpTokenCache("tok-batch-0")
    run_dir = tmp_path / "run_live"
    run_dir.mkdir(parents=True, exist_ok=True)
    out_dir = tmp_path / "parquet_out"
    out_dir.mkdir(parents=True, exist_ok=True)

    orig_open = DuckDBEngine.open

    def open_without_oracle(self_eng: DuckDBEngine, *, load_oracle: bool = False, cloud_secret=None):
        del load_oracle
        return orig_open(self_eng, load_oracle=False, cloud_secret=cloud_secret)

    with (
        patch(f"{MODULE}.build_gcp_token_cache", return_value=fake_cache),
        patch.object(DuckDBEngine, "open", open_without_oracle),
        patch(f"{MODULE}.OracleExtensionTransport.prepare_session"),
    ):
        provider = transport._gcs_secret_provider()
        engine = transport._open_shared_engine(run_dir, provider)
        transport._shared_engine = engine
        try:
            assert fake_cache.get_token_calls == 1
            writer = DuckDBParquetWriter(ParquetWriteOptions(compression="SNAPPY", per_thread_output=False))
            sql_0 = writer.build_copy_sql("SELECT i AS id FROM range(125) t(i)", str(out_dir / "part-00000.parquet"))
            sql_1 = writer.build_copy_sql("SELECT i AS id FROM range(75) t(i)", str(out_dir / "part-00001.parquet"))

            rows_0 = transport._run_batch(0, sql_0)
            fake_cache.rotate_token("tok-batch-1")
            rows_1 = transport._run_batch(1, sql_1)

            assert rows_0 == 125
            assert rows_1 == 75
            assert fake_cache.get_token_calls == 2
            assert fake_cache.generation == 2
        finally:
            engine.close()
            transport._shared_engine = None


def test_batch_failure_raises_transport_exception_and_cleans_up(tmp_path: Path) -> None:
    """A DuckDBClientError in any batch surfaces as OffloadTransportException and cleans up engine and spill dirs."""
    transport = _transport(tmp_path)
    engine = MagicMock()
    cur = MagicMock()
    cur.execute.side_effect = OperationalError("ORA-01555: snapshot too old")
    cm = MagicMock()
    cm.__enter__.return_value = cur
    cm.__exit__.return_value = False
    engine.cursor.return_value = cm
    fake_cache = _FakeGcpTokenCache("t")
    with (
        patch.object(transport, "_open_shared_engine", return_value=engine),
        patch(f"{MODULE}.build_gcp_token_cache", return_value=fake_cache),
        pytest.raises(OffloadTransportException, match="ORA-01555"),
    ):
        transport.transport()
    engine.close.assert_called_once()
    assert list(Path(transport._duckdb_temp_root).iterdir()) == []


def test_open_shared_engine_translates_duckdb_client_error_and_closes_engine(tmp_path: Path) -> None:
    """A DuckDBClientError during session preparation wraps into OffloadTransportException and closes engine."""
    transport = _transport(tmp_path)
    run_dir = tmp_path / "init_err"
    run_dir.mkdir(parents=True, exist_ok=True)

    with (
        patch.object(
            DuckDBEngine,
            "open",
            side_effect=OperationalError("ORA-12541: TNS:no listener"),
        ),
        patch.object(DuckDBEngine, "close") as close_mock,
        pytest.raises(OffloadTransportException, match="ORA-12541"),
    ):
        transport._open_shared_engine(run_dir)
    close_mock.assert_called()


def test_open_shared_engine_closes_engine_on_non_duckdb_base_exception(tmp_path: Path) -> None:
    """Any non-DuckDBClientError BaseException during _open_shared_engine still closes the opened engine."""
    transport = _transport(tmp_path)
    run_dir = tmp_path / "init_base_err"
    run_dir.mkdir(parents=True, exist_ok=True)

    with (
        patch.object(DuckDBEngine, "open", return_value=MagicMock()),
        patch(
            f"{MODULE}.OracleExtensionTransport.prepare_session",
            side_effect=RuntimeError("unexpected setup failure"),
        ),
        patch.object(DuckDBEngine, "close") as close_mock,
        pytest.raises(RuntimeError, match="unexpected setup failure"),
    ):
        transport._open_shared_engine(run_dir)
    close_mock.assert_called_once()


def test_run_batch_uses_public_read_footer_row_count_fallback(tmp_path: Path) -> None:
    """_run_batch falls back to DuckDBParquetWriter.read_footer_row_count when COPY returns a file URI."""
    transport = _transport(tmp_path)
    engine = MagicMock()
    cursor = MagicMock()
    cursor.rowcount = -1
    cursor.execute.return_value.fetchone.return_value = ("gs://bucket/goe/sales_load/orders/part-00000.parquet",)
    cm = MagicMock()
    cm.__enter__.return_value = cursor
    cm.__exit__.return_value = False
    engine.cursor.return_value = cm
    transport._shared_engine = engine
    copy_sql = (
        "COPY (SELECT 1) TO 'gs://bucket/goe/sales_load/orders/part-00000.parquet' "
        "(FORMAT PARQUET, COMPRESSION SNAPPY, RETURN_FILES true);"
    )
    with patch.object(DuckDBParquetWriter, "read_footer_row_count", return_value=42) as footer_mock:
        rows = transport._run_batch(0, copy_sql)
    assert rows == 42
    footer_mock.assert_called_once_with(cursor, "gs://bucket/goe/sales_load/orders/part-00000.parquet")


def _staging_columns() -> list[ColumnSpec]:
    """Return staged ID/NAME columns with staging file names assigned."""
    columns = [
        ColumnSpec(ColumnDialect.PARQUET, "ID", PARQUET_TYPE_INT64),
        ColumnSpec(ColumnDialect.PARQUET, "NAME", PARQUET_TYPE_STRING),
    ]
    return [column.with_simplified_staging_column_name(position) for position, column in enumerate(columns)]


def _transport(
    tmp_path: Path,
    split_type: str = TRANSPORT_ROW_SOURCE_QUERY_SPLIT_BY_MOD,
    dry_run: bool = False,
) -> OffloadTransportDuckDB:
    """Build an OffloadTransportDuckDB with collaborators replaced by mocks."""
    transport = object.__new__(OffloadTransportDuckDB)
    transport._dry_run = dry_run
    transport._offload_transport_method = "DUCKDB"
    transport._offload_transport_parallelism = 2
    transport._offload_transport_consistent_read = True
    transport._offload_transport_snapshot = SCN
    transport._offload_transport_rdbms_session_parameters = {}
    transport._offload_transport_dsn = "dbhost:1521/FREEPDB1"
    transport._offload_options = MagicMock(
        rdbms_app_user="goe_app",
        rdbms_app_pass=PASSWORD,
        google_cloud_project="my-project",
        offload_fs_scheme="gs",
    )
    transport._compress_load_table = True
    transport._staging_table_location = "gs://bucket/goe/sales_load/orders"
    transport._staging_file = MagicMock()
    transport._staging_file.get_staging_columns.return_value = _staging_columns()
    transport._rdbms_table_name = "SALES"
    transport._rdbms_table = MagicMock()
    transport._rdbms_table.enclose_identifier.return_value = '"SALES"'
    transport._rdbms_table.predicate_to_where_clause.return_value = None
    transport._rdbms_offload_predicate = None
    transport._rdbms_action = "Offload_SALES"
    transport._rdbms_api = MagicMock()
    transport._rdbms_api.generate_transport_action.return_value = "Offload_SALES"
    transport._rdbms_api.get_rdbms_session_setup_hint.return_value = "/*+ NO_PARALLEL */"
    transport._rdbms_api.get_id_range.return_value = (1, 1000)
    transport._get_max_ts_scale = MagicMock(return_value=6)
    transport._get_transport_split_type = MagicMock(return_value=split_type)
    transport._build_offload_query_lists = MagicMock(return_value=(['"ID"', 'TO_CHAR("NAME")'], ["ID", "NAME"]))
    transport._get_transport_row_source_query = MagicMock(
        return_value=f'SELECT "ID", "NAME", MOD(ORA_HASH("ID"), 2) AS goe_offload_batch FROM "SH"."SALES" AS OF SCN {SCN}'
    )
    transport._check_and_log_transported_files = MagicMock(return_value=4096)
    transport._target_table = MagicMock()
    transport._messages = MagicMock()
    transport._messages.offload_step.side_effect = lambda _step, fn, execute=True: fn()
    transport._duckdb_temp_root = str(tmp_path / "duckdb")
    transport._session_config = DuckDBSessionConfig(
        execution_key="test01",
        parallelism=2,
        temp_directory=transport._duckdb_temp_root,
    )
    return transport
