# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for MSSQLFrontendApi on Vertebra MSSQLSyncConfig, named SQL, Arrow sampling, and catalog caching."""

from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pyarrow as pa
import pytest
from sqlspec.loader import SQLFileLoader
from vertebra.extensions.sqlspec.adapters.mssql import MSSQLPoolParams, MSSQLSyncConfig
from vertebra.typing import ImproperConfigurationError

from goe.offload.frontend_api import FRONTEND_TRACE_MODULE, QueryParameter
from goe.offload.frontend_cache import FrontendCatalogCache
from goe.offload.microsoft import mssql_frontend_api
from goe.offload.microsoft.mssql_frontend_api import (
    MSSQLFrontendApi,
    build_mssql_config,
    setup_mssql_session,
)
from goe.offload.offload_constants import DBTYPE_MSSQL
from goe.offload.schema.column_spec import ColumnDialect, ColumnSpec
from goe.util import module_loader
from goe.util.module_loader import MissingOptionalDependencyError


class _FakeDriverSession:
    """Fake MSSQLSyncDriver session recording executed SQL, parameters, and Arrow reads."""

    def __init__(
        self,
        responses: dict[str, list[tuple[Any, ...]]] | None = None,
        arrow_payload: Any = None,
    ) -> None:
        self.executed: list[tuple[str, Any]] = []
        self.arrow_calls: list[tuple[str, Any, dict[str, Any]]] = []
        self._responses = responses or {}
        self._arrow_payload = arrow_payload

    def select_value_or_none(self, sql: str, *params: Any) -> Any:
        rows = self._dispatch(sql, params)
        if not rows:
            return None
        return rows[0][0]

    def select_one_or_none(self, sql: str, *params: Any) -> Any:
        rows = self._dispatch(sql, params)
        return rows[0] if rows else None

    def select(self, sql: str, *params: Any) -> list[Any]:
        return self._dispatch(sql, params)

    def select_to_arrow(self, sql: str, *params: Any, **kwargs: Any) -> Any:
        bind_params = params[0] if len(params) == 1 and isinstance(params[0], (tuple, list)) else params
        self.arrow_calls.append((sql, bind_params, kwargs))
        return SimpleNamespace(data=self._arrow_payload)

    def _dispatch(self, sql: str, params: tuple[Any, ...]) -> list[tuple[Any, ...]]:
        bind_params = params[0] if len(params) == 1 and isinstance(params[0], (tuple, list)) else params
        self.executed.append((sql, bind_params))
        for key, result in self._responses.items():
            if key in sql:
                return result
        return []


class _FakeMssqlConfig:
    """Fake MSSQLSyncConfig yielding a _FakeDriverSession from provide_session."""

    def __init__(self, session: _FakeDriverSession) -> None:
        self._session = session

    @contextmanager
    def provide_session(self) -> Any:
        yield self._session


def test_build_mssql_config_returns_vertebra_mssql_sync_config() -> None:
    cfg = build_mssql_config("sqlhost", "1433", "salesdb", "sa", "secret")
    assert isinstance(cfg, MSSQLSyncConfig)
    assert cfg.share_pool is False
    assert cfg.connection_config["host"] == "sqlhost"
    assert cfg.connection_config["port"] == 1433
    assert cfg.connection_config["database"] == "salesdb"
    assert cfg.connection_config["user"] == "sa"
    assert cfg.connection_config["password"] == "secret"
    assert cfg.connection_config["trust_server_certificate"] is True
    assert cfg.connection_config["application_name"] == FRONTEND_TRACE_MODULE
    assert cfg.driver_config.host == "sqlhost"
    assert cfg.driver_config.port == 1433
    assert cfg.driver_config.trust_server_certificate is True
    assert cfg.driver_config.application_name == FRONTEND_TRACE_MODULE

    standalone_1 = cfg.create_connection()
    standalone_2 = cfg.create_connection()
    try:
        assert standalone_1 is not standalone_2
        assert cfg.connection_instance is None
    finally:
        standalone_1.close()
        standalone_2.close()


@pytest.mark.parametrize(("encrypt_flag", "expected_mode"), [(True, "required"), (False, "off")])
def test_mssql_sync_config_strict_validation_and_boolean_encrypt_coercion(
    encrypt_flag: bool,
    expected_mode: str,
) -> None:
    """Verify vertebra 0.9.0 MSSQLSyncConfig coerces boolean encrypt and rejects unknown parameters."""
    cfg = MSSQLSyncConfig(
        connection_config=MSSQLPoolParams(host="sqlhost", encrypt=encrypt_flag),
        share_pool=False,
    )
    assert cfg.driver_config.encryption == expected_mode
    with pytest.raises(ImproperConfigurationError, match="Unsupported MSSQL"):
        MSSQLSyncConfig(connection_config={"host": "sqlhost", "unsupported_param": True}, share_pool=False)


def test_setup_mssql_session_passes_application_name_and_creates_connection() -> None:
    fake_conn = object()
    fake_config = MagicMock()
    fake_config.create_connection.return_value = fake_conn

    with patch.object(mssql_frontend_api, "build_mssql_config", return_value=fake_config) as mock_build:
        conn = setup_mssql_session("sqlhost", 1433, "salesdb", "sa", "secret", appname="GOE-Custom")

    assert conn is fake_conn
    mock_build.assert_called_once_with("sqlhost", 1433, "salesdb", "sa", "secret", appname="GOE-Custom")
    fake_config.create_connection.assert_called_once_with()


def test_build_mssql_config_raises_missing_optional_dependency_citing_sql_server_extra() -> None:
    module_loader.ensure_module.cache_clear()
    try:
        with (
            patch.object(module_loader.importlib, "import_module", side_effect=ImportError("No module named _mssql")),
            pytest.raises(MissingOptionalDependencyError) as exc_info,
        ):
            build_mssql_config("sqlhost", 1433, "salesdb", "sa", "secret")
        assert exc_info.value.extra == "sql_server"
        assert "sql_server" in str(exc_info.value)
    finally:
        module_loader.ensure_module.cache_clear()


@pytest.mark.parametrize(
    "query_name",
    [
        "fetch_server_version",
        "check_schema_exists",
        "check_table_exists",
        "check_view_exists",
        "fetch_table_columns",
        "fetch_primary_key_columns",
        "fetch_table_details",
        "fetch_table_size_bytes",
        "fetch_hash_bucket_candidate",
    ],
)
def test_mssql_catalog_sql_loads_all_named_queries_without_quoted_placeholders(query_name: str) -> None:
    sql_path = (
        Path(__file__).resolve().parents[4] / "src" / "goe" / "offload" / "microsoft" / "sql" / "mssql_catalog.sql"
    )
    assert sql_path.is_file()
    loader = SQLFileLoader()
    loader.load_sql(sql_path)

    assert loader.has_query(query_name)
    sql_text = loader.get_query_text(query_name)
    assert "'%s'" not in sql_text
    assert "%s" not in sql_text
    if query_name != "fetch_server_version":
        assert "?" in sql_text


def test_exists_queries_use_qmark_binds_without_quoted_percent_s() -> None:
    session = _FakeDriverSession(
        responses={
            "information_schema.schemata": [("sales",)],
            "BASE TABLE": [("orders",)],
            "VIEW": [("orders_v",)],
        }
    )
    options = SimpleNamespace(
        rdbms_dsn="server=sqlhost;port=1433;database=salesdb",
        rdbms_app_user="app_user",
        rdbms_app_pass="secret",
    )
    api = MSSQLFrontendApi(
        options,
        DBTYPE_MSSQL,
        MagicMock(),
        do_not_connect=True,
    )
    api._mssql_config = _FakeMssqlConfig(session)

    assert api.schema_exists("sales") is True
    assert api.table_exists("sales", "orders") is True
    assert api.view_exists("sales", "orders_v") is True

    assert len(session.executed) == 3
    schema_sql, schema_params = session.executed[0]
    assert "?" in schema_sql
    assert "'%s'" not in schema_sql
    assert schema_params == ("sales",)

    table_sql, table_params = session.executed[1]
    assert "?" in table_sql
    assert "'%s'" not in table_sql
    assert table_params == ("sales", "orders")

    view_sql, view_params = session.executed[2]
    assert "?" in view_sql
    assert "'%s'" not in view_sql
    assert view_params == ("sales", "orders_v")


def test_get_columns_and_table_size_use_named_catalog_sql_and_cache() -> None:
    session = _FakeDriverSession(
        responses={
            "sys.partitions": [(None, 250, "NO", None)],
            "sys.dm_db_partition_stats": [(65536,)],
            "information_schema.columns": [
                ("order_id", 1, "NO", "bigint", 19, 0, None, None, None, None),
                ("amount", 2, "YES", "decimal", 18, 2, None, None, None, None),
            ],
            "i.is_primary_key = 1": [("order_id",)],
            "sys.dm_db_stats_properties": [("order_id",)],
        }
    )
    options = SimpleNamespace(
        rdbms_dsn="server=sqlhost;port=1433;database=salesdb",
        rdbms_app_user="app_user",
        rdbms_app_pass="secret",
    )
    cache = FrontendCatalogCache(ttl_seconds=60.0)
    api = MSSQLFrontendApi(
        options,
        DBTYPE_MSSQL,
        MagicMock(),
        do_not_connect=True,
        catalog_cache=cache,
    )
    api._mssql_config = _FakeMssqlConfig(session)

    columns = api.get_columns("sales", "orders")
    assert len(columns) == 2
    assert all((isinstance(col, ColumnSpec) and col.dialect is ColumnDialect.MSSQL) for col in columns)
    assert [col.name for col in columns] == ["order_id", "amount"]

    first_query_count = len(session.executed)
    assert first_query_count > 0

    pk_cols = api.get_primary_key_column_names("sales", "orders")
    assert pk_cols == ["order_id"]

    size_bytes = api.get_table_size("sales", "orders")
    assert size_bytes == 65536

    snapshot = api.get_table_snapshot("sales", "orders")
    assert snapshot.num_rows == 250
    assert snapshot.hash_bucket_candidate == "order_id"
    assert len(session.executed) == first_query_count


def test_select_to_arrow_executes_numeric_sampling_batches() -> None:
    batch = pa.record_batch({"amount": [10.25, 999.50]})
    session = _FakeDriverSession(arrow_payload=[batch])
    options = SimpleNamespace(
        rdbms_dsn="server=sqlhost;port=1433;database=salesdb",
        rdbms_app_user="app_user",
        rdbms_app_pass="secret",
    )
    api = MSSQLFrontendApi(
        options,
        DBTYPE_MSSQL,
        MagicMock(),
        do_not_connect=True,
    )
    api._mssql_config = _FakeMssqlConfig(session)

    batches = api.select_to_arrow(
        "SELECT amount FROM [sales].[orders] WHERE tenant_id = ?",
        query_params=[QueryParameter("p1", 42)],
        return_format="batches",
        batch_size=5000,
    )
    assert batches == [batch]
    assert session.arrow_calls == [
        (
            "SELECT amount FROM [sales].[orders] WHERE tenant_id = ?",
            (42,),
            {"return_format": "batches", "batch_size": 5000},
        )
    ]


def test_format_query_parameter_returns_qmark() -> None:
    options = SimpleNamespace(
        rdbms_dsn="server=sqlhost;port=1433;database=salesdb",
        rdbms_app_user="app_user",
        rdbms_app_pass="secret",
    )
    api = MSSQLFrontendApi(
        options,
        DBTYPE_MSSQL,
        MagicMock(),
        do_not_connect=True,
    )
    assert api.format_query_parameter("p1") == "?"


def test_existing_connection_fetch_honors_as_dict_and_empty_fetch_one_returns_none() -> None:
    """Verify existing_connection query execution honors as_dict=True and returns None for empty FETCH_ACTION_ONE."""
    cursor = MagicMock()
    cursor.description = [("ID",), ("NAME",)]
    cursor.fetchall.return_value = [(1, "alpha"), (2, "beta")]
    cursor.fetchone.side_effect = [(1, "alpha"), None]
    existing_conn = MagicMock()
    existing_conn.cursor.return_value = cursor

    options = SimpleNamespace(
        rdbms_dsn="server=sqlhost;port=1433;database=salesdb",
        rdbms_app_user="app_user",
        rdbms_app_pass="secret",
    )
    api = MSSQLFrontendApi(
        options,
        DBTYPE_MSSQL,
        MagicMock(),
        existing_connection=existing_conn,
    )

    assert api.execute_query_fetch_all("SELECT id, name FROM sales.orders", as_dict=True) == [
        {"id": 1, "name": "alpha"},
        {"id": 2, "name": "beta"},
    ]
    assert api.execute_query_fetch_one("SELECT id, name FROM sales.orders WHERE id = 1", as_dict=True) == {
        "id": 1,
        "name": "alpha",
    }
    assert api.execute_query_fetch_one("SELECT id, name FROM sales.orders WHERE 1 = 0", as_dict=True) is None
