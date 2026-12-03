# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for ValidationSqlEngine and CrossDbValidator filter/query construction."""

from typing import Any

import pytest
from vertebra._duckdb import SyncDuckDBClient

import goe.offload.offload_validation as offload_validation_mod
from goe.offload.offload_validation import (
    CrossDbValidatorException,
    OffloadValidationException,
    combine_validation_filters,
    diff_rows_in_duckdb,
    get_validation_query_engine,
    validate_raw_filter_clause,
)
from goe.offload.predicates import PredicateOffloadException
from goe.offload.sql_engine import ValidationQueryEngineProtocol, ValidationQuerySpec


def test_validation_query_engine_satisfies_protocol() -> None:
    """Verify get_validation_query_engine returns a ValidationQueryEngineProtocol instance."""
    engine = get_validation_query_engine("bigquery")
    assert isinstance(engine, ValidationQueryEngineProtocol)
    assert OffloadValidationException is CrossDbValidatorException


def test_validate_raw_filter_clause_accepts_valid_conditions() -> None:
    """Verify safe SQL filter strings (including binds and 3-arg TO_DATE) pass AST allowlist validation."""
    cleaned = validate_raw_filter_clause("ID >= 100 AND REGION IN ('US', 'EU')", dialect="oracle")
    assert cleaned == "ID >= 100 AND REGION IN ('US', 'EU')"

    to_date_filter = "TIME_ID < TO_DATE(' 2012-01-01 00:00:00', 'SYYYY-MM-DD HH24:MI:SS', 'NLS_CALENDAR=GREGORIAN')"
    assert validate_raw_filter_clause(to_date_filter, dialect="oracle") == to_date_filter

    bind_filter = "((col1 <= :year and col2 < :month) or (col1 < :year))"
    assert validate_raw_filter_clause(bind_filter, dialect="oracle") == bind_filter


@pytest.mark.parametrize(
    "bad_filter",
    [
        "ID = 1 OR (SELECT COUNT(*) FROM user_tables) > 0",
        "ID = 1 OR EXISTS (SELECT 1 FROM dual)",
        "1 = 1; DROP TABLE sales",
        "DBMS_LOCK.SLEEP(5) = 0",
    ],
)
def test_validate_raw_filter_clause_rejects_subquery_and_stacked_sql(bad_filter: str) -> None:
    """Verify subquery injection, EXISTS, stacked statements, and disallowed functions are rejected."""
    with pytest.raises((CrossDbValidatorException, PredicateOffloadException)):
        validate_raw_filter_clause(bad_filter, dialect="oracle")


def test_build_aggregate_query_preserves_hints_scn_and_aliases() -> None:
    """Verify build_aggregate_query preserves Oracle hints, AS OF SCN, and projection aliases."""
    engine = get_validation_query_engine("oracle")
    spec = ValidationQuerySpec(
        table_identifier='"SH"."SALES"',
        select_items=["COUNT(*) AS CNT", 'MIN("ID") AS "ID_MIN"'],
        where_clauses=["1 = 1", '"ID" > 10', "\"REGION\" = 'US'"],
        group_by_cols=['"REGION"'],
        order_by_cols=["1"],
        query_hints="/*+ PARALLEL(t, 4) */",
        prior_to_where="AS OF SCN 987654",
        dialect="oracle",
    )
    sql = engine.build_aggregate_query(spec)
    assert sql.startswith('SELECT /*+ PARALLEL(t, 4) */ COUNT(*) AS CNT, MIN("ID") AS "ID_MIN"')
    assert 'FROM "SH"."SALES" AS OF SCN 987654' in sql
    assert 'WHERE ("ID" > 10) AND ("REGION" = \'US\')' in sql
    assert 'GROUP BY "REGION"' in sql
    assert "ORDER BY 1" in sql


def test_combine_validation_filters_wraps_and_simplifies() -> None:
    """Verify multiple filter clauses are combined into a parenthesized conjunction dropping 1=1."""
    where_sql = combine_validation_filters(["1 = 1", "ID > 10", "REGION = 'US'"], dialect="bigquery")
    assert where_sql == "(ID > 10) AND (REGION = 'US')"


@pytest.mark.parametrize(
    ("source_rows", "target_rows", "expected_diffs"),
    [
        (
            [{"P1": "2026-01", "CNT": 100}, {"P1": "2026-02", "CNT": 250}],
            [{"p1": "2026-01", "cnt": 100}, {"p1": "2026-02", "cnt": 249}],
            [{"P1": "2026-02", "CNT": "250"}],
        ),
        (
            [
                {"P1": "2026-01", "CNT": None},
                {"P1": "2026-02", "CNT": None},
                {"P1": "2026-03", "CNT": 5},
            ],
            [
                {"p1": "2026-01", "cnt": None},
                {"p1": "2026-02", "cnt": 10},
                {"p1": "2026-03", "cnt": None},
            ],
            [
                {"P1": "2026-02", "CNT": None},
                {"P1": "2026-03", "CNT": "5"},
            ],
        ),
        (
            [{"p1": "2026-01", "cnt": 0}],
            [],
            [{"P1": "2026-01", "CNT": "0"}],
        ),
        (
            [{"OrderId": 1, "TotalAmount": 50}, {"OrderId": 2, "TotalAmount": 75}],
            [{"orderId": 1, "totalAmount": 50}, {"orderId": 2, "totalAmount": 70}],
            [{"ORDERID": "2", "TOTALAMOUNT": "75"}],
        ),
        ([], [{"P1": "2026-01", "CNT": 100}], []),
        ([{}], [{"P1": "2026-01"}], []),
    ],
)
def test_diff_rows_in_duckdb_returns_differing_source_rows(
    source_rows: list[dict[str, Any]],
    target_rows: list[dict[str, Any]],
    expected_diffs: list[dict[str, Any]],
) -> None:
    """Verify diff_rows_in_duckdb handles NULLs, case normalization, and empty inputs via SyncDuckDBClient."""
    diffs = diff_rows_in_duckdb(source_rows, target_rows)
    sorted_diffs = sorted(diffs, key=lambda item: str(item.get("P1", "")))
    sorted_expected = sorted(expected_diffs, key=lambda item: str(item.get("P1", "")))
    assert sorted_diffs == sorted_expected


def test_diff_rows_in_duckdb_closes_sync_duckdb_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify diff_rows_in_duckdb opens SyncDuckDBClient and closes it in finally."""
    created_clients: list[SyncDuckDBClient] = []

    def tracking_client(*args: Any, **kwargs: Any) -> SyncDuckDBClient:
        client = SyncDuckDBClient(*args, **kwargs)
        created_clients.append(client)
        return client

    monkeypatch.setattr(offload_validation_mod, "SyncDuckDBClient", tracking_client)
    diffs = diff_rows_in_duckdb([{"ID": 1, "VAL": None}], [{"id": 1, "val": "other"}])
    assert diffs == [{"ID": "1", "VAL": None}]
    assert len(created_clients) == 1
    assert created_clients[0].closed is True
