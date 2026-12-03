# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for OracleFrontendApi delegation to FrontendCatalogCache and OracleCatalogService."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import numpy as np
import oracledb as cxo
import pytest
from vertebra._oracle import OracleOutBindVar, SyncOracleClient

from goe.offload.frontend_api import FrontendApiException, QueryParameter
from goe.offload.frontend_cache import FrontendCatalogCache
from goe.offload.oracle.catalog import (
    OracleCatalogService,
    OracleColumnMeta,
    OracleConstraintMeta,
    OraclePartitionMeta,
    OracleSessionContext,
    OracleStorageStats,
    OracleSubpartitionMeta,
    OracleTableSnapshot,
)
from goe.offload.oracle.oracle_frontend_api import OracleFrontendApi


class _DummyMessages:
    def log(self, *args: Any, **kwargs: Any) -> None:
        pass

    def debug(self, *args: Any, **kwargs: Any) -> None:
        pass

    def warning(self, *args: Any, **kwargs: Any) -> None:
        pass


class _FakeDriver:
    def __init__(self) -> None:
        self.executed: list[str] = []

    def execute(self, sql: str, params: Any = None, **kwargs: Any) -> Any:
        self.executed.append(sql)
        return None


class _FakeRegistry:
    def __init__(self, driver: _FakeDriver | None = None) -> None:
        self.driver = driver or _FakeDriver()
        self.actions: list[str] = []

    @contextmanager
    def adm_session(self, *, action: str = "adm") -> Any:
        self.actions.append(action)
        yield self.driver


class _StubCatalogService(OracleCatalogService):
    def __init__(self) -> None:
        super().__init__()
        self.table_calls = 0
        self.ctx_calls = 0

    def fetch_table_snapshot(self, driver: Any, owner: str, table_name: str) -> OracleTableSnapshot:
        self.table_calls += 1
        return OracleTableSnapshot(
            owner=owner.upper(),
            table_name=table_name.upper(),
            iot_type=None,
            partitioned=True,
            partitioning_type="RANGE",
            subpartitioning_type="LIST",
            degree="4",
            compression="ENABLED",
            compress_for="QUERY HIGH",
            stats=OracleStorageStats(num_rows=500, blocks=20, avg_row_len=40, size_in_bytes=163840),
            columns=(
                OracleColumnMeta(
                    column_id=1,
                    name="ID",
                    data_type="NUMBER",
                    data_length=22,
                    data_precision=10,
                    data_scale=0,
                    nullable=False,
                    partition_position=1,
                ),
                OracleColumnMeta(
                    column_id=2,
                    name="REGION",
                    data_type="VARCHAR2",
                    data_length=10,
                    char_length=10,
                    char_used="B",
                    nullable=True,
                    subpartition_position=1,
                ),
            ),
            constraints=(
                OracleConstraintMeta(
                    constraint_name="PK_SALES",
                    constraint_type="P",
                    status="ENABLED",
                    validated="VALIDATED",
                    column_names=("ID",),
                ),
            ),
            indexes=(),
            partitions=(
                OraclePartitionMeta(
                    partition_name="P1",
                    partition_position=1,
                    high_value_csv="100",
                    high_value_literals=(100,),
                    subpartition_count=1,
                    num_rows=500,
                    blocks=20,
                    avg_row_len=40,
                    size_in_bytes=163840,
                ),
            ),
            subpartitions=(
                OracleSubpartitionMeta(
                    partition_name="P1",
                    partition_position=1,
                    subpartition_name="P1_US",
                    subpartition_position=1,
                    high_value_csv="'US'",
                    high_value_literals=("US",),
                    num_rows=500,
                    blocks=20,
                    avg_row_len=40,
                    size_in_bytes=163840,
                ),
            ),
        )

    def fetch_session_context(self, driver: Any) -> OracleSessionContext:
        self.ctx_calls += 1
        return OracleSessionContext(
            version="23.4.0.24.05",
            db_unique_name="FREE",
            current_scn=55555,
            compatible="23.0.0",
            db_block_size=8192,
            max_string_size="STANDARD",
            cell_offload_processing=False,
            current_user="GOE_ADM",
        )


def test_oracle_frontend_api_catalog_methods_use_cached_snapshot() -> None:
    svc = _StubCatalogService()
    cache = FrontendCatalogCache(catalog_service=svc)
    reg = _FakeRegistry()
    api = OracleFrontendApi(
        _dummy_options(),
        "ORACLE",
        _DummyMessages(),
        do_not_connect=True,
        registry=reg,
        catalog_cache=cache,
        catalog_service=svc,
    )

    cols = api.get_columns("SH", "SALES")
    pcols = api.get_partition_columns("SH", "SALES")
    spcols = api.get_subpartition_columns("SH", "SALES")
    pk_cols = api.get_primary_key_column_names("SH", "SALES")
    row_cnt = api.get_table_row_count_from_metadata("SH", "SALES")
    tab_size = api.get_table_size("SH", "SALES")
    exists = api.table_exists("SH", "SALES")
    is_iot = api.is_iot("SH", "SALES")

    assert len(cols) == 2
    assert [c.name for c in pcols] == ["ID"]
    assert [c.name for c in spcols] == ["REGION"]
    assert pk_cols == ["ID"]
    assert row_cnt == 500
    assert tab_size == 163840
    assert exists is True
    assert is_iot is False
    assert svc.table_calls == 1

    assert api.frontend_version() == "23.4.0.24.05"
    assert api.get_db_unique_name() == "FREE"
    assert api.get_current_scn() == 55555
    assert api.get_session_user() == "GOE_ADM"
    assert svc.ctx_calls == 1


def test_oracle_frontend_api_ddl_invalidates_cache() -> None:
    svc = _StubCatalogService()
    cache = FrontendCatalogCache(catalog_service=svc)
    reg = _FakeRegistry()
    api = OracleFrontendApi(
        _dummy_options(),
        "ORACLE",
        _DummyMessages(),
        do_not_connect=True,
        trace_action="DdlCacheCheck",
        registry=reg,
        catalog_cache=cache,
        catalog_service=svc,
    )

    api.get_columns("SH", "SALES")
    assert svc.table_calls == 1

    api.execute_ddl('DROP TABLE "SH"."SALES"', log_level=None)
    api.get_columns("SH", "SALES")
    assert svc.table_calls == 2
    assert reg.actions == ["DdlCacheCheck", "DdlCacheCheck", "DdlCacheCheck"]


def test_oracle_frontend_api_ttc_lease_uses_set_session_attrs() -> None:
    class _TTCLeaseClient:
        def __init__(self) -> None:
            self.attrs: list[dict[str, Any]] = []

        def set_session_attrs(self, **kwargs: Any) -> None:
            self.attrs.append(kwargs)

        def cursor(self) -> Any:
            class _Cur:
                def execute(self, sql: str, params: Any = None) -> None:
                    del sql, params

                def close(self) -> None:
                    pass

            return _Cur()

        def ping(self) -> None:
            pass

    leased = _TTCLeaseClient()

    class _LeaseRegistry:
        def __init__(self) -> None:
            self.released: list[Any] = []

        def lease(self, role: str, *, action: str) -> Any:
            assert role == "adm"
            leased.set_session_attrs(module="GOE", action=action)
            return leased

        def release(self, role: str, conn: Any, *, discard: bool = False) -> None:
            del role, discard
            self.released.append(conn)

        def driver_for(self, conn: Any, role: str = "adm") -> Any:
            del conn, role
            return _FakeDriver()

    reg: Any = _LeaseRegistry()
    api = OracleFrontendApi(
        _dummy_options(),
        "ORACLE",
        _DummyMessages(),
        do_not_connect=False,
        trace_action="TTCFrontend",
        registry=reg,
        catalog_cache=FrontendCatalogCache(catalog_service=_StubCatalogService()),
        catalog_service=_StubCatalogService(),
    )
    api.execute_ddl('DROP TABLE "SH"."SALES"', log_level=None, trace_action="DropTable")
    api.close()
    assert reg.released == [leased]
    assert any(item.get("action") == "DropTable" for item in leased.attrs)


class _StrictTTCCursor:
    """Test double mirroring vertebra 0.9.0 SyncOracleCursor with callfunc, callproc, var, and rowfactory."""

    def __init__(
        self,
        *,
        description: list[tuple[Any, ...]] | None = None,
        rows: list[tuple[Any, ...]] | None = None,
        out_binds: dict[str, Any] | None = None,
        callfunc_result: Any = None,
        callproc_out_values: list[Any] | None = None,
        fail_on_execute: BaseException | None = None,
    ) -> None:
        self.description = description
        self._rows = list(rows or [])
        self._out_binds_template = out_binds
        self._callfunc_result = callfunc_result
        self._callproc_out_values = list(callproc_out_values or [])
        self._fail_on_execute = fail_on_execute
        self.rowfactory: Any = None
        self.out_binds: dict[str, Any] | None = None
        self.executed: list[tuple[str, Any, Any]] = []
        self.executemany_calls: list[tuple[str, list[Any]]] = []
        self.callfunc_calls: list[tuple[str, Any, list[Any] | None]] = []
        self.callproc_calls: list[tuple[str, list[Any] | None]] = []
        self.var_calls: list[Any] = []
        self.closed = False

    def execute(self, sql: str, params: Any = None, *, out_binds: Any = None) -> "_StrictTTCCursor":
        self.executed.append((sql, params, out_binds))
        if self._fail_on_execute is not None:
            raise self._fail_on_execute
        if out_binds is not None and self._out_binds_template is not None:
            self.out_binds = dict(self._out_binds_template)
        return self

    def executemany(self, sql: str, seq_of_params: list[Any]) -> "_StrictTTCCursor":
        self.executemany_calls.append((sql, list(seq_of_params)))
        return self

    def var(self, type_code: Any, size: int = 0, arraysize: int = 1, outconverter: Any = None) -> OracleOutBindVar:
        self.var_calls.append(type_code)
        return OracleOutBindVar(type_code, size=size, arraysize=arraysize, outconverter=outconverter)

    def callfunc(
        self,
        name: str,
        return_type: Any,
        parameters: list[Any] | None = None,
        keyword_parameters: dict[str, Any] | None = None,
    ) -> Any:
        del keyword_parameters
        self.callfunc_calls.append((name, return_type, list(parameters) if parameters is not None else None))
        return self._callfunc_result

    def callproc(
        self,
        name: str,
        parameters: list[Any] | None = None,
        keyword_parameters: dict[str, Any] | None = None,
    ) -> list[Any]:
        del keyword_parameters
        params_list = list(parameters) if parameters is not None else []
        self.callproc_calls.append((name, list(parameters) if parameters is not None else None))
        out_iter = iter(self._callproc_out_values)
        for param in params_list:
            if isinstance(param, OracleOutBindVar):
                param.setvalue(0, next(out_iter, None))
        return params_list

    def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self._rows)

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._rows[0] if self._rows else None

    def close(self) -> None:
        self.closed = True


class _StrictTTCClient:
    """Test double mirroring SyncOracleClient without gettype."""

    def __init__(self, cursor: _StrictTTCCursor) -> None:
        self._cursor = cursor
        self.attrs: list[dict[str, Any]] = []
        self.commits = 0

    def set_session_attrs(self, **kwargs: Any) -> None:
        self.attrs.append(kwargs)

    def cursor(self) -> _StrictTTCCursor:
        return self._cursor

    def commit(self) -> None:
        self.commits += 1

    def ping(self) -> None:
        pass


def test_ttc_query_as_dict_maps_rows_without_rowfactory() -> None:
    """Verify as_dict=True maps fetchall and fetchone rows via _cursor_row_to_dict without mutating rowfactory."""
    cursor = _StrictTTCCursor(
        description=[("ID", None, None, None, None, None, None), ("NAME", None, None, None, None, None, None)],
        rows=[(1, "alpha"), (2, "beta")],
    )
    client = _StrictTTCClient(cursor)
    api = OracleFrontendApi(
        _dummy_options(),
        "ORACLE",
        _DummyMessages(),
        existing_connection=client,
        trace_action="TTCDict",
        registry=_FakeRegistry(),
    )

    all_rows = api.execute_query_fetch_all("SELECT id, name FROM sh.sales", as_dict=True)
    one_row = api.execute_query_fetch_one("SELECT id, name FROM sh.sales WHERE id = 1", as_dict=True)
    assert all_rows == [{"id": 1, "name": "alpha"}, {"id": 2, "name": "beta"}]
    assert one_row == {"id": 1, "name": "alpha"}
    assert cursor.rowfactory is None
    assert cursor.closed is True

    empty_cursor = _StrictTTCCursor(description=[("ID", None, None, None, None, None, None)], rows=[])
    api._db_conn = _StrictTTCClient(empty_cursor)
    assert api.execute_query_fetch_one("SELECT id FROM sh.sales WHERE 1 = 0", as_dict=True) is None


def test_native_sync_oracle_cursor_exposes_callfunc_callproc_and_rowfactory() -> None:
    """Verify vertebra 0.9.0 SyncOracleCursor natively exposes callfunc, callproc, rowfactory, and var."""
    native_cursor = SyncOracleClient().cursor()
    assert callable(native_cursor.callfunc)
    assert callable(native_cursor.callproc)
    assert callable(native_cursor.var)
    assert native_cursor.rowfactory is None
    native_cursor.rowfactory = lambda *vals: vals
    assert callable(native_cursor.rowfactory)
    native_cursor.rowfactory = None


def test_ttc_executemany_passes_sql_without_prepare() -> None:
    """Verify _executemany_dml passes SQL directly to cursor.executemany without cursor.prepare."""
    cursor = _StrictTTCCursor()
    client = _StrictTTCClient(cursor)
    api = OracleFrontendApi(
        _dummy_options(),
        "ORACLE",
        _DummyMessages(),
        existing_connection=client,
        trace_action="BaseAction",
        registry=_FakeRegistry(),
    )
    sql = "INSERT INTO sh.t (id) VALUES (:id)"
    batches = [
        [QueryParameter("id", 1)],
        [QueryParameter("id", 2)],
        [QueryParameter("id", 3)],
    ]
    api.executemany_dml(sql, query_params=batches, batch_size=2, trace_action="BatchInsert")
    assert cursor.executemany_calls == [
        (sql, [{"id": 1}, {"id": 2}]),
        (sql, [{"id": 3}]),
    ]
    assert cursor.closed is True
    assert client.attrs[-1]["action"] == "BaseAction"


def test_ttc_plsql_function_low_high_dates_ddl_and_type_object() -> None:
    """Verify native callfunc/callproc for execute_function and low/high dates, out_binds for _get_ddl, and gettype."""
    fn_cursor = _StrictTTCCursor(callfunc_result="23.0.0")
    fn_client = _StrictTTCClient(fn_cursor)
    api = OracleFrontendApi(
        _dummy_options(),
        "ORACLE",
        _DummyMessages(),
        existing_connection=fn_client,
        trace_action="TTCOps",
        registry=_FakeRegistry(),
    )

    version = api.execute_function("offload.get_init_param", return_type=str, arg_list=["compatible"], commit=True)
    assert version == "23.0.0"
    assert fn_client.commits == 1
    assert fn_cursor.callfunc_calls == [("offload.get_init_param", "VARCHAR2", ["compatible"])]

    no_arg_cursor = _StrictTTCCursor(callfunc_result=125)
    api._db_conn = _StrictTTCClient(no_arg_cursor)
    assert api.execute_function("DBMS_UTILITY.GET_CPU_TIME", return_type=cxo.DB_TYPE_NUMBER) == 125
    assert no_arg_cursor.callfunc_calls == [("DBMS_UTILITY.GET_CPU_TIME", "NUMBER", None)]

    proc_cursor = _StrictTTCCursor()
    api._db_conn = _StrictTTCClient(proc_cursor)
    assert api.execute_function("offload.noop_proc", arg_list=["x"]) is None
    assert proc_cursor.callproc_calls == [("offload.noop_proc", ["x"])]

    with pytest.raises(FrontendApiException, match="not supported on TTC"):
        api.execute_function("offload.obj_fn", return_type=cxo.DB_TYPE_OBJECT, return_type_name="MY_OBJ")

    low_dt = datetime(2025, 1, 1, 0, 0, 0)
    high_dt = datetime(2025, 12, 31, 0, 0, 0)
    date_cursor = _StrictTTCCursor(callproc_out_values=[low_dt, high_dt])
    api._db_conn = _StrictTTCClient(date_cursor)
    low_val, high_val = api.oracle_get_column_low_high_dates("SH", "SALES", "TIME_ID")
    assert low_val == np.datetime64(low_dt)
    assert high_val == np.datetime64(high_dt)
    assert date_cursor.var_calls == ["DATE", "DATE"]
    proc_name, proc_args = date_cursor.callproc_calls[0]
    assert proc_name == "offload.get_column_low_high_dates"
    assert proc_args is not None
    assert proc_args[:3] == ["SH", "SALES", "TIME_ID"]
    assert isinstance(proc_args[3], OracleOutBindVar)
    assert isinstance(proc_args[4], OracleOutBindVar)

    ddl_cursor = _StrictTTCCursor(out_binds={"ddl": "CREATE TABLE sh.sales (id NUMBER)\n"})
    api._db_conn = _StrictTTCClient(ddl_cursor)
    ddl_lines = api.get_object_ddl("sh", "sales", "TABLE", as_list=True, terminate_sql=True)
    assert ddl_lines == ["CREATE TABLE sh.sales (id NUMBER)", ";"]
    assert ddl_cursor.executed[0][2] == {"ddl": "CLOB"}

    with pytest.raises(FrontendApiException, match="gettype"):
        api.oracle_get_type_object("GOE_REPO.OFFLOAD_METADATA_OT")


def test_oracledb_get_ddl_and_ddl_error_cleanup_and_create_new_connection() -> None:
    """Verify oracledb LOB DDL read, try/finally cleanup on DDL error, and create_new_connection registry routing."""
    lob = MagicMock()
    lob.read.return_value = "CREATE TABLE sh.sales (id NUMBER)"
    ddl_var = MagicMock()
    ddl_var.getvalue.return_value = lob
    ora_cursor = MagicMock()
    ora_cursor.var.return_value = ddl_var
    ora_conn = MagicMock()
    ora_conn.cursor.return_value = ora_cursor

    reg = MagicMock()
    new_conn_sentinel = object()
    reg.connect_user.return_value = new_conn_sentinel

    api = OracleFrontendApi(
        _dummy_options(),
        "ORACLE",
        _DummyMessages(),
        existing_connection=ora_conn,
        trace_action="BaseTrace",
        registry=reg,
    )
    assert api.get_object_ddl("sh", "sales", "TABLE", terminate_sql=True) == "CREATE TABLE sh.sales (id NUMBER);"
    ora_cursor.var.assert_called_once_with(cxo.DB_TYPE_CLOB)

    created = api.create_new_connection("ALT_USER", "alt-pass", trace_action_override="AltAction")
    assert created is new_conn_sentinel
    reg.connect_user.assert_called_once_with("ALT_USER", "alt-pass", action="AltAction")

    failing_cursor = _StrictTTCCursor(fail_on_execute=RuntimeError("ORA-00942"))
    failing_client = _StrictTTCClient(failing_cursor)
    api._db_conn = failing_client
    with pytest.raises(RuntimeError, match="ORA-00942"):
        api.execute_ddl('DROP TABLE "SH"."MISSING"', log_level=None, trace_action="FailAction")
    assert failing_cursor.closed is True
    assert failing_client.attrs[-2]["action"] == "FailAction"
    assert failing_client.attrs[-1]["action"] == "BaseTrace"


def _dummy_options() -> Any:
    return SimpleNamespace(
        ora_adm_user="GOE_ADM",
        ora_adm_pass="secret",
        ora_app_user="GOE_APP",
        ora_app_pass="secret",
        rdbms_dsn="ora-dsn",
    )
