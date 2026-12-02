# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for OracleRepositoryService and 1-RTT offload_metadata_v queries."""

import datetime
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import msgspec
import oracledb
import pytest

import goe.persistence.oracle.oracle_repository as oracle_repository_mod
from goe.offload.offload_constants import (
    BACKEND_DISTRO_CDH,
    BACKEND_DISTRO_GCP,
    BACKEND_DISTRO_MSAZURE,
    BACKEND_DISTRO_SNOWFLAKE,
)
from goe.offload.offload_messages import OffloadMessages
from goe.orchestration import command_steps, orchestration_constants
from goe.orchestration.execution_id import ExecutionId
from goe.orchestration.models import OffloadSourcePartition
from goe.persistence.models import OffloadMetadata
from goe.persistence.oracle.oracle_repository import (
    ORACLE_REPO_SQL_PATH,
    OracleRepositoryService,
)
from goe.persistence.statements import NamedStatements
from goe.serializers import decode_json
from tests.unit.test_functions import FAKE_ORACLE_BQ_ENV, build_mock_options

EXEC_ID = ExecutionId()
STARTED = datetime.datetime(2026, 1, 1, 12, 0, 0)

METADATA_ROW_DICT = {
    "frontend_object_owner": "SH",
    "frontend_object_name": "SALES",
    "backend_object_owner": "sh",
    "backend_object_name": "sales",
    "offload_type": "INCREMENTAL",
    "offload_range_type": "PARTITION",
    "offload_key": "TIME_ID",
    "offload_high_value": "TO_DATE('2026-01-01', 'YYYY-MM-DD')",
    "offload_predicate_type": "RANGE_AND_PREDICATE",
    "offload_predicate_value": '["column(CHANNEL_ID) = numeric(3)"]',
    "offload_snapshot": 1001,
    "offload_hash_column": "PROD_ID",
    "offload_sort_columns": "CUST_ID,TIME_ID",
    "offload_partition_functions": "UDF_BUCKET",
    "command_execution": EXEC_ID.as_bytes(),
}


def test_get_offload_metadata_executes_single_select_without_lob_reads() -> None:
    """Verify get_offload_metadata executes a single SELECT against offload_metadata_v without LOB or gettype calls."""
    service, driver, conn = _build_service(select_rows=[METADATA_ROW_DICT])

    meta = service.get_offload_metadata("sh", "sales")

    assert isinstance(meta, OffloadMetadata)
    assert meta.offloaded_owner == "SH"
    assert meta.offloaded_table == "SALES"
    assert meta.backend_owner == "sh"
    assert meta.backend_table == "sales"
    assert meta.incremental_predicate_value == ["column(CHANNEL_ID) = numeric(3)"]
    assert meta.command_execution == EXEC_ID
    conn.gettype.assert_not_called()
    driver.select.assert_called_once()
    call_args = driver.select.call_args
    assert "offload_metadata_v" in call_args.args[0].lower()
    assert call_args.args[1] == {"frontend_owner": "SH", "frontend_name": "SALES"}

    list_rows = service.list_offload_metadata_by_owner("sh")
    assert len(list_rows) == 1
    assert list_rows[0] == meta


def test_set_offload_metadata_executes_plsql_block_without_gettype() -> None:
    """Verify set_offload_metadata binds scalar attributes including long CLOB predicates without gettype."""
    ttc_calls: list[tuple[str, dict[str, Any], Any]] = []
    commits = 0

    def _execute(sql: str, params: dict[str, Any] | None = None, *, out_binds: Any = None) -> Any:
        ttc_calls.append((sql, dict(params or {}), out_binds))
        return SimpleNamespace(out_binds=None)

    def _commit() -> None:
        nonlocal commits
        commits += 1

    ttc_conn = SimpleNamespace(execute=_execute, commit=_commit)
    assert not hasattr(ttc_conn, "gettype")
    service, _driver, _ = _build_service(connection=ttc_conn)

    long_predicate = f"column(NOTES) = string({'X' * 40_000})"
    meta = OffloadMetadata(
        offloaded_owner="sh",
        offloaded_table="sales",
        backend_owner="sh",
        backend_table="sales",
        offload_type="INCREMENTAL",
        incremental_high_value="TO_DATE('2026-01-01', 'YYYY-MM-DD')",
        incremental_predicate_type="PREDICATE",
        incremental_predicate_value=[long_predicate],
        command_execution=EXEC_ID,
    )

    service.set_offload_metadata(meta)

    assert commits == 1
    assert len(ttc_calls) == 1
    sql, binds, out_binds = ttc_calls[0]
    assert out_binds is None
    assert '"GOE_REPO".offload_metadata_ot(' in sql
    assert '"GOE_REPO".offload_repo.save_offload_metadata(:frontend_owner, :frontend_name, v_meta);' in sql
    assert binds["frontend_owner"] == "SH"
    assert binds["frontend_name"] == "SALES"
    assert binds["FRONTEND_OBJECT_OWNER"] == "SH"
    assert binds["FRONTEND_OBJECT_NAME"] == "SALES"
    assert binds["BACKEND_OBJECT_OWNER"] == "sh"
    assert binds["BACKEND_OBJECT_NAME"] == "sales"
    assert decode_json(binds["OFFLOAD_PREDICATE_VALUE"]) == [long_predicate]
    assert binds["COMMAND_EXECUTION"] == EXEC_ID.as_bytes()


def test_set_and_drop_offload_metadata_skip_db_in_dry_run() -> None:
    """Verify set_offload_metadata and drop_offload_metadata skip PL/SQL execution and commit when dry_run=True."""
    service, _driver, conn = _build_service(dry_run=True)
    cursor = MagicMock()
    conn.cursor.return_value = cursor

    meta = OffloadMetadata(
        offloaded_owner="SH",
        offloaded_table="SALES",
        backend_owner="sh",
        backend_table="sales",
        offload_type="FULL",
        command_execution=EXEC_ID,
    )

    service.set_offload_metadata(meta)
    service.drop_offload_metadata("SH", "SALES")

    conn.gettype.assert_not_called()
    conn.cursor.assert_not_called()
    cursor.execute.assert_not_called()
    conn.commit.assert_not_called()


@pytest.mark.parametrize(
    ("partitions_case", "expected_partition_count"),
    [
        ("empty", 0),
        ("populated", 2),
    ],
)
def test_start_offload_chunk_plsql_json_table_for_ttc_and_oracledb(
    partitions_case: str,
    expected_partition_count: int,
) -> None:
    """Verify start_offload_chunk executes JSON_TABLE PL/SQL blocks for empty and populated partitions."""
    partitions = (
        None
        if partitions_case == "empty"
        else [
            OffloadSourcePartition("P2025", "'2025-01-01'", ("2025-01-01",), ("'2025-01-01'",), 1024, 25, True, None),
            OffloadSourcePartition(
                "P2026",
                f"'{'B' * 8_000}'",
                ("B",),
                ("B",),
                2048,
                50,
                True,
                None,
            ),
        ]
    )
    partition_level = None if partitions is None else 1

    ttc_captured: list[tuple[str, dict[str, Any], Any]] = []

    def _ttc_execute(sql: str, params: dict[str, Any] | None = None, *, out_binds: Any = None) -> Any:
        ttc_captured.append((sql, dict(params or {}), out_binds))
        return SimpleNamespace(out_binds={"out_chunk_id": 77})

    ttc_conn = SimpleNamespace(execute=_ttc_execute, commit=lambda: None)
    ttc_service, _, _ = _build_service(connection=ttc_conn)
    chunk_id = ttc_service.start_offload_chunk(
        EXEC_ID,
        "SH",
        "SALES",
        "sh",
        "sales",
        chunk_number=2,
        offload_partitions=partitions,
        offload_partition_level=partition_level,
    )
    assert chunk_id == 77
    assert len(ttc_captured) == 1
    sql, binds, out_spec = ttc_captured[0]
    assert '"GOE_REPO".offload_partition_ntt()' in sql
    assert "JSON_TABLE(" in sql
    assert "ERROR ON ERROR" in sql
    assert '"GOE_REPO".offload_partition_ot(' in sql
    assert '"GOE_REPO".offload_repo.start_offload_chunk(' in sql
    assert out_spec == {"out_chunk_id": "INTEGER"}
    if expected_partition_count == 0:
        assert binds["partitions_json"] is None
    else:
        decoded = decode_json(binds["partitions_json"])
        assert len(decoded) == 2
        assert decoded[0]["partition_name"] == "P2025"
        assert decoded[0]["partition_bytes"] == 1024
        assert decoded[0]["partition_level"] == 1
        assert decoded[1]["partition_boundary"] == f"'{'B' * 8_000}'"


def test_command_and_step_lifecycle_procedures_over_oracledb_and_ttc() -> None:
    """Verify start/end command, step, chunk, and drop procedures over both cursor.var(int) and TTC out_binds."""
    service, _driver, conn = _build_service()
    cursor = MagicMock()
    out_var = MagicMock()
    out_var.getvalue.return_value = [42]
    cursor.var.return_value = out_var
    conn.cursor.return_value = cursor

    step_code = next(iter(command_steps.STEP_TITLES))
    cmd_code = orchestration_constants.COMMAND_OFFLOAD

    cmd_id = service.start_command(EXEC_ID, cmd_code, {"table": "SH.SALES"}, {"verify": True})
    assert cmd_id == 42
    service.end_command(cmd_id, orchestration_constants.COMMAND_SUCCESS)

    step_id = service.start_command_step(EXEC_ID, cmd_code, step_code)
    assert step_id == 42
    service.end_command_step(step_id, orchestration_constants.COMMAND_SUCCESS, {"rows": 100})

    partition = OffloadSourcePartition(
        "P2026",
        "'2026-01-01'",
        ("2026-01-01",),
        ("'2026-01-01'",),
        2048,
        50,
        True,
        None,
    )
    chunk_id = service.start_offload_chunk(
        EXEC_ID,
        "SH",
        "SALES",
        "sh",
        "sales",
        chunk_number=1,
        offload_partitions=[partition],
        offload_partition_level=1,
    )
    assert chunk_id == 42
    service.end_offload_chunk(
        chunk_id,
        orchestration_constants.COMMAND_SUCCESS,
        row_count=50,
        frontend_bytes=2048,
        transport_bytes=1024,
        backend_bytes=512,
    )

    service.drop_offload_metadata("sh", "sales")
    conn.gettype.assert_not_called()
    cursor.callproc.assert_not_called()
    assert cursor.execute.call_count == 7
    conn.commit.assert_called_once()

    ttc_sqls: list[str] = []

    def _ttc_exec(sql: str, params: dict[str, Any] | None = None, *, out_binds: Any = None) -> Any:
        ttc_sqls.append(sql)
        if out_binds:
            key = next(iter(out_binds))
            return SimpleNamespace(out_binds={key: 99})
        return SimpleNamespace(out_binds=None)

    ttc_commits = 0

    def _ttc_commit() -> None:
        nonlocal ttc_commits
        ttc_commits += 1

    ttc_service, _, _ = _build_service(connection=SimpleNamespace(execute=_ttc_exec, commit=_ttc_commit))
    assert ttc_service.start_command(EXEC_ID, cmd_code, "offload", None) == 99
    ttc_service.end_command(99, orchestration_constants.COMMAND_SUCCESS)
    assert ttc_service.start_command_step(EXEC_ID, cmd_code, step_code) == 99
    ttc_service.end_command_step(99, orchestration_constants.COMMAND_SUCCESS, {"rows": 5})
    assert ttc_service.start_offload_chunk(EXEC_ID, "SH", "SALES", "sh", "sales") == 99
    ttc_service.end_offload_chunk(99, orchestration_constants.COMMAND_SUCCESS, row_count=5)
    ttc_service.drop_offload_metadata("sh", "sales")
    assert len(ttc_sqls) == 7
    assert ttc_commits == 1

    dry_service, _dry_driver, dry_conn = _build_service(dry_run=True)
    assert dry_service.start_command(EXEC_ID, cmd_code, "offload", None) is None
    dry_service.end_command(None, orchestration_constants.COMMAND_SUCCESS)
    assert dry_service.start_command_step(EXEC_ID, cmd_code, step_code) is None
    dry_service.end_command_step(None, orchestration_constants.COMMAND_SUCCESS)
    assert dry_service.start_offload_chunk(EXEC_ID, "SH", "SALES", "sh", "sales") is None
    dry_service.end_offload_chunk(None, orchestration_constants.COMMAND_SUCCESS)
    dry_conn.cursor.assert_not_called()


def test_repository_read_queries_and_slot_validation() -> None:
    """Verify repository read queries across backend distributions and identifier slot validation."""
    schema_row = {
        "schema_name": "SH",
        "hybrid_schema_exists": "False",
        "table_count": 12,
        "schema_size_in_bytes": 1048576,
    }
    service, _driver, _conn = _build_service(select_rows=[schema_row])
    assert service.get_offloadable_schemas() == [schema_row]

    table_row = {
        "table_name": "SALES",
        "table_size_in_bytes": 65536,
        "table_offloaded_size_in_bytes": None,
        "table_reclaimed_size_in_bytes": None,
        "estimated_row_count": 1000,
        "statistics_last_gathered_on": STARTED,
        "partitioning_type": "RANGE",
        "subpartitioning_type": None,
        "table_compression": "DISABLED",
        "table_compress_for": None,
        "is_offloaded": "False",
        "is_partitioned": "True",
        "is_subpartitioned": "False",
        "is_compressed": "False",
        "is_offloadable": "True",
        "reason_not_offloadable": None,
    }
    for distro, expected_pattern in [
        (BACKEND_DISTRO_CDH, "unsupported_col_name_1"),
        (BACKEND_DISTRO_GCP, "unsupported_col_name_2"),
        (BACKEND_DISTRO_SNOWFLAKE, "unsupported_col_name_3"),
        (BACKEND_DISTRO_MSAZURE, "unsupported_col_name_4"),
    ]:
        svc, drv, _ = _build_service(select_rows=[table_row], backend_distribution=distro)
        assert svc.get_schema_tables("SH") == [table_row]
        assert expected_pattern in drv.select.call_args.args[0]

    code_svc, _, _ = _build_service(select_rows=[{"code": "OFFLOAD"}, {"code": "VERIFY"}])
    assert code_svc.get_command_step_codes() == ["OFFLOAD", "VERIFY"]

    exec_row = {
        "execution_id": EXEC_ID.as_bytes(),
        "command_type_code": "OFFLOAD",
        "command_type": "Offload",
        "status_code": "SUCCESS",
        "status": "Success",
        "started_at": STARTED,
        "completed_at": None,
        "command_log_path": "/tmp/offload.log",
        "command_input": "offload -t SH.SALES",
        "command_parameters": '{"owner_table": "SH.SALES"}',
        "goe_version": "1.0.0",
        "goe_build": "abc123",
    }
    exec_svc, _, _ = _build_service(select_rows=[exec_row])
    assert exec_svc.get_command_executions() == [exec_row]
    assert exec_svc.get_command_execution(EXEC_ID) == exec_row
    records = exec_svc.get_command_execution_records()
    assert len(records) == 1
    assert records[0].execution_id == EXEC_ID

    step_row = {
        "execution_id": EXEC_ID.as_bytes(),
        "step_id": 7,
        "step_code": "VERIFY",
        "step_title": "Verify exported data",
        "step_status_code": "SUCCESS",
        "step_status": "Success",
        "started_at": STARTED,
        "completed_at": None,
        "step_details": '{"rows": 10}',
    }
    step_svc, step_drv, _ = _build_service(select_rows=[step_row])
    assert step_svc.get_command_execution_steps(None) == [step_row]
    assert step_svc.get_command_execution_steps(EXEC_ID) == [step_row]
    assert step_drv.select.call_args.args[1] == {"execution_id": EXEC_ID.as_bytes()}
    step_records = step_svc.get_command_step_records(EXEC_ID)
    assert len(step_records) == 1
    assert step_records[0].step_details == {"rows": 10}

    bad_opts = build_mock_options(FAKE_ORACLE_BQ_ENV)
    bad_opts.ora_repo_user = "GOE_REPO; DROP TABLE X"
    bad_svc = OracleRepositoryService(bad_opts, OffloadMessages())
    with pytest.raises(ValueError, match="Invalid Oracle identifier"):
        bad_svc.get_command_step_codes()

    statements = NamedStatements(ORACLE_REPO_SQL_PATH, slots={"repo_user": "GOE_REPO"})
    assert "offload_metadata_v" in statements.text("get_offload_metadata")
    assert "offload_metadata_v" in statements.text("list_offload_metadata_by_owner")


def test_oracledb_plsql_coerces_large_binds_to_clob_and_removes_dead_udt_constants() -> None:
    """Verify oracledb PL/SQL paths coerce >4000-byte strings to CLOB via createlob and omit dead UDT constants."""
    for removed_name in (
        "OFFLOAD_METADATA_ORA_TYPE_NAME",
        "OFFLOAD_PARTITION_ORA_TYPE_NAME",
        "OFFLOAD_PARTITIONS_ORA_TYPE_NAME",
    ):
        assert not hasattr(oracle_repository_mod, removed_name)

    created_lobs: list[tuple[Any, Any]] = []
    executed_calls: list[tuple[str, dict[str, Any]]] = []

    class _FakeClob:
        def __init__(self, db_type: Any, data: str) -> None:
            self.db_type = db_type
            self.data = data

    class _FakeOutVar:
        def getvalue(self) -> int:
            return 123

    class _FakeOracledbCursor:
        def var(self, py_type: Any) -> _FakeOutVar:
            assert py_type is int
            return _FakeOutVar()

        def execute(self, sql: str, binds: dict[str, Any]) -> None:
            executed_calls.append((sql, dict(binds)))

        def close(self) -> None:
            pass

    class _FakeOracledbConnection:
        def __init__(self) -> None:
            self.commits = 0

        def cursor(self) -> _FakeOracledbCursor:
            return _FakeOracledbCursor()

        def createlob(self, db_type: Any, data: Any = None) -> _FakeClob:
            created_lobs.append((db_type, data))
            return _FakeClob(db_type, data)

        def commit(self) -> None:
            self.commits += 1

    ora_conn = _FakeOracledbConnection()
    service, _, _ = _build_service(connection=ora_conn)

    long_predicate = f"column(NOTES) = string({'X' * 5_000})"
    meta = OffloadMetadata(
        offloaded_owner="SH",
        offloaded_table="SALES",
        backend_owner="sh",
        backend_table="sales",
        offload_type="INCREMENTAL",
        incremental_predicate_type="PREDICATE",
        incremental_predicate_value=[long_predicate],
        command_execution=EXEC_ID,
    )
    service.set_offload_metadata(meta)

    large_partition = OffloadSourcePartition(
        "P_LARGE",
        f"'{'Y' * 5_000}'",
        ("Y",),
        ("Y",),
        4096,
        10,
        True,
        None,
    )
    chunk_id = service.start_offload_chunk(
        EXEC_ID,
        "SH",
        "SALES",
        "sh",
        "sales",
        chunk_number=1,
        offload_partitions=[large_partition],
        offload_partition_level=1,
    )

    assert chunk_id == 123
    assert ora_conn.commits == 1
    assert len(executed_calls) == 2
    assert len(created_lobs) == 2
    assert all(db_type == oracledb.DB_TYPE_CLOB for db_type, _ in created_lobs)

    meta_sql, meta_binds = executed_calls[0]
    assert "offload_metadata_ot(" in meta_sql
    assert isinstance(meta_binds["OFFLOAD_PREDICATE_VALUE"], _FakeClob)
    assert decode_json(meta_binds["OFFLOAD_PREDICATE_VALUE"].data) == [long_predicate]

    chunk_sql, chunk_binds = executed_calls[1]
    assert "ERROR ON ERROR" in chunk_sql
    assert isinstance(chunk_binds["partitions_json"], _FakeClob)
    decoded_parts = decode_json(chunk_binds["partitions_json"].data)
    assert decoded_parts[0]["partition_boundary"] == f"'{'Y' * 5_000}'"


@pytest.mark.parametrize(
    "table_name",
    [
        "GOE_QUEUE_JOBS",
        "GOE_QUEUE_LEASES",
        "GOE_QUEUE_UNIQUE_KEYS",
        "GOE_LISTENER_ENDPOINTS",
    ],
)
def test_create_offload_repo_24_sql_grants_dml_before_version_upgrade(table_name: str) -> None:
    """Verify create_offload_repo_24.sql grants DML on Listener/queue tables to adm user before version upgrade."""
    ddl_path = (
        Path(__file__).resolve().parents[3]
        / "src"
        / "goe"
        / "persistence"
        / "oracle"
        / "ddl"
        / "sql"
        / "create_offload_repo_24.sql"
    )
    sql_text = ddl_path.read_text(encoding="utf-8")
    grant_stmt = f"GRANT SELECT, INSERT, UPDATE, DELETE ON &REPO_USER..{table_name} TO &goe_db_adm_user;"
    upgrade_marker = "@@upgrade_offload_repo_version.sql"
    assert grant_stmt in sql_text
    assert upgrade_marker in sql_text
    assert sql_text.index(grant_stmt) < sql_text.index(upgrade_marker)


def _build_service(
    *,
    select_rows: list[dict[str, Any]] | None = None,
    dry_run: bool = False,
    backend_distribution: str = BACKEND_DISTRO_GCP,
    connection: Any = None,
) -> tuple[OracleRepositoryService, MagicMock, Any]:
    """Create an OracleRepositoryService wired to a mock OracleDatabaseRegistry and driver."""
    opts = build_mock_options(FAKE_ORACLE_BQ_ENV)
    opts.ora_repo_user = "GOE_REPO"
    opts.ora_adm_user = "GOE_ADM"
    opts.ora_app_user = "GOE_APP"
    opts.backend_distribution = backend_distribution

    conn = connection if connection is not None else MagicMock()
    driver = MagicMock()
    driver.connection = conn

    raw_rows = list(select_rows or [])

    def _select(sql: str, *args: Any, schema_type: Any = None, **kwargs: Any) -> list[Any]:
        if schema_type is not None:
            return [msgspec.convert(row, type=schema_type) for row in raw_rows]
        return list(raw_rows)

    driver.select.side_effect = _select

    registry = MagicMock()

    @contextmanager
    def _adm_session(action: str | None = None):
        yield driver

    registry.adm_session.side_effect = _adm_session
    messages = OffloadMessages()
    messages.get_log_fh_name = MagicMock(return_value="/tmp/offload.log")
    service = OracleRepositoryService(opts, messages, dry_run=dry_run, registry=registry)
    return service, driver, conn
