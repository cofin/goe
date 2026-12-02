# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for StatusReportService."""

from typing import Any

import pytest
from vertebra._duckdb import SyncDuckDBClient

import goe.report.service as report_service_mod
from goe.report.service import StatusReportService


def test_collect_report_concurrent_and_duckdb_rollup() -> None:
    """Verify source and target fetchers run and DuckDB ROLLUP aggregates metrics accurately."""

    def src_fetch(schema: str | None, table: str | None) -> list[dict[str, Any]]:
        return [
            {
                "schema_name": "SH",
                "table_name": "SALES",
                "target_schema": "sh",
                "target_table": "sales",
                "offload_type": "INCREMENTAL",
                "incremental_key": "TIME_ID",
                "incremental_high_value": "2025-01-01",
                "incremental_predicate_type": "RANGE",
                "partition_name": "P2024",
                "high_value": "2025-01-01",
                "offloaded": True,
                "source_rows": 1000,
                "source_bytes": 50000,
            },
            {
                "schema_name": "SH",
                "table_name": "SALES",
                "target_schema": "sh",
                "target_table": "sales",
                "offload_type": "INCREMENTAL",
                "incremental_key": "TIME_ID",
                "incremental_high_value": "2025-01-01",
                "incremental_predicate_type": "RANGE",
                "partition_name": "P2025",
                "high_value": "2026-01-01",
                "offloaded": False,
                "source_rows": 500,
                "source_bytes": 25000,
            },
        ]

    def tgt_fetch(schema: str | None, table: str | None) -> list[dict[str, Any]]:
        return [
            {
                "schema_name": "SH",
                "table_name": "SALES",
                "partition_name": "P2024",
                "target_rows": 1000,
                "target_bytes": 12000,
            }
        ]

    svc = StatusReportService(source_fetcher=src_fetch, target_fetcher=tgt_fetch)
    env = svc.collect_report(schema="SH", table="SALES", database_name="ORCL")

    assert env.total_tables == 1
    assert env.total_source_bytes == 75000
    assert env.total_offloaded_bytes == 12000
    assert env.total_reclaimable_bytes == 50000

    tbl = env.tables[0]
    assert tbl.source_rows == 1500
    assert tbl.offloaded_rows == 1000
    assert tbl.reclaimable_rows == 1000
    assert len(tbl.partitions) == 2

    as_dict = env.to_report_dict()
    assert as_dict["database_name"] == "ORCL"
    assert as_dict["total_tables"] == 1


def test_aggregate_in_duckdb_multi_schema_rollup_and_client_close(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify _aggregate_in_duckdb computes multi-schema table and grand totals on SyncDuckDBClient."""
    created_clients: list[SyncDuckDBClient] = []

    def tracking_client(*args: Any, **kwargs: Any) -> SyncDuckDBClient:
        client = SyncDuckDBClient(*args, **kwargs)
        created_clients.append(client)
        return client

    monkeypatch.setattr(report_service_mod, "SyncDuckDBClient", tracking_client)

    source_rows = [
        {
            "schema_name": "SH",
            "table_name": "SALES",
            "partition_name": "P1",
            "offloaded": True,
            "source_rows": 1000,
            "source_bytes": 50000,
        },
        {
            "schema_name": "SH",
            "table_name": "SALES",
            "partition_name": "P2",
            "offloaded": False,
            "source_rows": 400,
            "source_bytes": 20000,
        },
        {
            "schema_name": "SH",
            "table_name": "COSTS",
            "partition_name": "P1",
            "offloaded": True,
            "source_rows": 300,
            "source_bytes": 15000,
        },
        {
            "schema_name": "HR",
            "table_name": "EMPLOYEES",
            "partition_name": "ALL",
            "offloaded": True,
            "source_rows": 200,
            "source_bytes": 8000,
        },
    ]
    target_rows = [
        {
            "schema_name": "SH",
            "table_name": "SALES",
            "partition_name": "P1",
            "target_rows": 1000,
            "target_bytes": 12000,
        },
        {"schema_name": "SH", "table_name": "COSTS", "partition_name": "P1", "target_rows": 300, "target_bytes": 4500},
        {
            "schema_name": "HR",
            "table_name": "EMPLOYEES",
            "partition_name": "ALL",
            "target_rows": 200,
            "target_bytes": 2500,
        },
    ]

    env = StatusReportService._aggregate_in_duckdb(
        source_rows=source_rows,
        target_rows=target_rows,
        database_name="MULTI_DB",
    )

    assert len(created_clients) == 1
    assert created_clients[0].closed is True
    assert env.total_tables == 3
    assert env.total_source_bytes == 93000
    assert env.total_offloaded_bytes == 19000
    assert env.total_reclaimable_bytes == 73000

    by_table = {(t.schema_name, t.table_name): t for t in env.tables}
    assert by_table[("HR", "EMPLOYEES")].source_rows == 200
    assert by_table[("HR", "EMPLOYEES")].offloaded_bytes == 2500
    assert by_table[("SH", "COSTS")].source_rows == 300
    assert by_table[("SH", "COSTS")].reclaimable_bytes == 15000
    assert by_table[("SH", "SALES")].source_rows == 1400
    assert by_table[("SH", "SALES")].reclaimable_rows == 1000
    assert by_table[("SH", "SALES")].reclaimable_bytes == 50000


def test_aggregate_in_duckdb_empty_source_rows_returns_zero_envelope() -> None:
    """Verify _aggregate_in_duckdb returns an empty StatusReportEnvelope when source_rows is empty."""
    env = StatusReportService._aggregate_in_duckdb(source_rows=[], target_rows=[], database_name="EMPTY_DB")
    assert env.database_name == "EMPTY_DB"
    assert env.total_tables == 0
    assert env.total_source_bytes == 0
    assert env.total_offloaded_bytes == 0
    assert env.total_reclaimable_bytes == 0
    assert env.tables == ()
