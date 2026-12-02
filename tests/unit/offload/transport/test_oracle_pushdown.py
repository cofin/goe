# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Behavioral unit tests for OracleExtensionTransport pushdown and Arrow fallback routing."""

import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from vertebra._duckdb import SyncDuckDBClient, SyncDuckDBCursor

from goe.offload.schema.column_spec import (
    ORACLE_TYPE_BFILE,
    ORACLE_TYPE_BLOB,
    ORACLE_TYPE_CLOB,
    ORACLE_TYPE_DATE,
    ORACLE_TYPE_INTERVAL_DS,
    ORACLE_TYPE_INTERVAL_YM,
    ORACLE_TYPE_NUMBER,
    ORACLE_TYPE_RAW,
    ORACLE_TYPE_TIMESTAMP,
    ORACLE_TYPE_TIMESTAMP_LOCAL_TZ,
    ORACLE_TYPE_TIMESTAMP_TZ,
    ORACLE_TYPE_VARCHAR2,
    ORACLE_TYPE_XMLTYPE,
    PARQUET_TYPE_INT64,
    PARQUET_TYPE_STRING,
    ColumnDialect,
    ColumnSpec,
)
from goe.offload.transport.duckdb import (
    DuckDBEngine,
    DuckDBParquetWriter,
    DuckDBSessionConfig,
    OracleExtensionTransport,
    OraclePushdownPlan,
    ParquetWriteOptions,
    build_cast_projection,
)


@pytest.mark.parametrize(
    ("data_type", "precision", "scale", "expected_fallback"),
    [
        (ORACLE_TYPE_VARCHAR2, None, None, False),
        (ORACLE_TYPE_DATE, None, None, False),
        (ORACLE_TYPE_TIMESTAMP, None, 6, False),
        (ORACLE_TYPE_RAW, None, None, False),
        (ORACLE_TYPE_NUMBER, 10, 0, False),
        (ORACLE_TYPE_NUMBER, 18, 4, False),
        (ORACLE_TYPE_NUMBER, 19, 0, True),
        (ORACLE_TYPE_NUMBER, 38, 10, True),
        (ORACLE_TYPE_NUMBER, None, None, True),
        (ORACLE_TYPE_INTERVAL_YM, None, None, True),
        (ORACLE_TYPE_INTERVAL_DS, None, None, True),
        (ORACLE_TYPE_TIMESTAMP_TZ, None, 6, True),
        (ORACLE_TYPE_TIMESTAMP_LOCAL_TZ, None, 6, True),
        (ORACLE_TYPE_BFILE, None, None, True),
        (ORACLE_TYPE_XMLTYPE, None, None, True),
        ("SDO_GEOMETRY", None, None, True),
        (ORACLE_TYPE_CLOB, None, None, True),
        (ORACLE_TYPE_BLOB, None, None, True),
        ("JSON", None, None, True),
        ("VECTOR", None, None, True),
    ],
)
def test_assess_oracle_extension_eligibility_routes_unsupported_types_to_arrow(
    data_type: str,
    precision: int | None,
    scale: int | None,
    expected_fallback: bool,
) -> None:
    """assess_table_eligibility routes unsupported Oracle types and >18-digit NUMBER to Arrow."""
    col = SimpleNamespace(name="COL1", data_type=data_type, data_precision=precision, data_scale=scale)
    assessment = OracleExtensionTransport.assess_table_eligibility([col], has_oci_library=True)
    assert assessment.requires_arrow_fallback is expected_fallback
    if expected_fallback:
        assert assessment.reasons
        assert "COL1" in assessment.reasons[0]

    no_oci = OracleExtensionTransport.assess_table_eligibility(
        [SimpleNamespace(name="ID", data_type=ORACLE_TYPE_NUMBER, data_precision=10, data_scale=0)],
        has_oci_library=False,
    )
    assert no_oci.requires_arrow_fallback is True
    assert "libclntsh" in no_oci.reasons[0]


def test_oracle_extension_transport_clears_cache_and_verifies_scn_invariant() -> None:
    """prepare_session executes SELECT oracle_clear_cache() and build_oracle_query_relation_sql enforces SCN."""
    engine = DuckDBEngine(DuckDBSessionConfig(execution_key="push01"))
    transport = OracleExtensionTransport(engine)
    client = MagicMock(spec=SyncDuckDBClient)

    transport.prepare_session(
        client,
        user="goe_app",
        password="secret",
        dsn="dbhost:1521/FREEPDB1",
    )
    executed = [c.args[0] for c in client.execute.call_args_list]
    assert "SELECT oracle_clear_cache();" in executed

    valid_plan = OraclePushdownPlan(
        batch_queries=('SELECT "ID" FROM "SH"."SALES" AS OF SCN 9001 WHERE goe_offload_batch = 0',),
        cast_projection='CAST("ID" AS BIGINT) AS "ID"',
        consistent_read=True,
        snapshot_scn=9001,
    )
    rel_sql = transport.build_oracle_query_relation_sql(valid_plan, 0)
    assert 'FROM oracle_query(\'goe_ora\', \'SELECT "ID" FROM "SH"."SALES" AS OF SCN 9001' in rel_sql

    invalid_plan = OraclePushdownPlan(
        batch_queries=('SELECT "ID" FROM "SH"."SALES" WHERE goe_offload_batch = 0',),
        cast_projection='CAST("ID" AS BIGINT) AS "ID"',
        consistent_read=True,
        snapshot_scn=100,
    )
    client.execute.reset_mock()
    with pytest.raises(ValueError, match="AS OF SCN 100"):
        transport.build_oracle_query_relation_sql(invalid_plan, 0)
    client.execute.assert_not_called()


def test_oracle_extension_transport_shares_single_duckdb_engine_across_parallel_batches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Parallel batches share a single DuckDBEngine across worker cursors without mutating ORA_SDTZ."""
    monkeypatch.delenv("ORA_SDTZ", raising=False)
    cols = [
        ColumnSpec(ColumnDialect.PARQUET, "ID", PARQUET_TYPE_INT64).with_simplified_staging_column_name(0),
        ColumnSpec(ColumnDialect.PARQUET, "NAME", PARQUET_TYPE_STRING).with_simplified_staging_column_name(1),
    ]
    cast_projection = build_cast_projection(cols)
    plan = OraclePushdownPlan(
        batch_queries=tuple(
            f'SELECT "ID", "NAME" FROM "SH"."SALES" AS OF SCN 777888 WHERE goe_offload_batch = {batch}'
            for batch in range(3)
        ),
        cast_projection=cast_projection,
        consistent_read=True,
        snapshot_scn=777888,
    )
    engine = DuckDBEngine(
        DuckDBSessionConfig(
            execution_key="shared01",
            parallelism=3,
            temp_directory=str(tmp_path / "spill"),
        )
    )
    pushdown = OracleExtensionTransport(engine)
    writer = DuckDBParquetWriter(ParquetWriteOptions(compression="SNAPPY", per_thread_output=False))
    out_dir = tmp_path / "batches"
    out_dir.mkdir(parents=True, exist_ok=True)

    engine.open()
    try:
        relation_sqls = [pushdown.build_oracle_query_relation_sql(plan, idx) for idx in range(3)]
        assert all("AS OF SCN 777888" in sql for sql in relation_sqls)

        def run_batch(batch_idx: int) -> int:
            with engine.cursor() as cur:
                assert isinstance(cur, SyncDuckDBCursor)
                manifest = writer.write_relation(
                    cur,
                    f'SELECT {cast_projection} FROM (SELECT i AS "ID", \'row_\' || i::VARCHAR AS "NAME" FROM range(50) t(i))',
                    str(out_dir / f"part-{batch_idx:05d}.parquet"),
                )
                return manifest.total_rows

        with ThreadPoolExecutor(max_workers=3) as executor:
            totals = list(executor.map(run_batch, range(3)))

        assert totals == [50, 50, 50]
        assert sum(totals) == 150
    finally:
        engine.close()

    assert engine.client is None
    assert "ORA_SDTZ" not in os.environ
