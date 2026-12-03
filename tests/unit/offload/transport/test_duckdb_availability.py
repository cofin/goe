# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for DuckDB 2.0 availability and static eligibility checks over vertebra._duckdb."""

from unittest.mock import MagicMock

import pytest

from goe.offload.offload_messages import VVERBOSE
from goe.offload.schema.column_spec import ORACLE_TYPE_NUMBER, ORACLE_TYPE_RAW, ORACLE_TYPE_VARCHAR2
from goe.offload.transport.duckdb_availability import duckdb_unavailable_reason, is_duckdb_available
from tests.unit.test_functions import FAKE_ORACLE_BQ_ENV, build_mock_options


def test_duckdb_availability_accepts_duckdb2_wallet_tns_and_raw(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """duckdb_unavailable_reason accepts DuckDB >= 2.0.0, Oracle Wallet, TNS aliases, RAW, and gs scheme."""
    monkeypatch.setattr("goe.offload.transport.duckdb_availability.duckdb_engine_version", lambda: "2.0.0")
    config = build_mock_options(FAKE_ORACLE_BQ_ENV)
    config.use_oracle_wallet = True
    config.offload_transport_auth_using_oracle_wallet = True
    config.offload_transport_dsn = "PRODDB_TNS_ALIAS"
    config.offload_fs_scheme = "gs"

    table = MagicMock(size_in_bytes=10 * 1024**3)
    table.data_types_in_use.return_value = {ORACLE_TYPE_NUMBER, ORACLE_TYPE_VARCHAR2, ORACLE_TYPE_RAW}

    assert duckdb_unavailable_reason(config, table) is None
    assert is_duckdb_available(MagicMock(), config, offload_source_table=table) is True


@pytest.mark.parametrize("scheme", ["s3", "s3a", "az", "abfs", "abfss", "wasb", "wasbs", "hdfs"])
def test_duckdb_availability_rejects_unsupported_fs_schemes(
    monkeypatch: pytest.MonkeyPatch,
    scheme: str,
) -> None:
    """duckdb_unavailable_reason rejects cloud schemes without wired DuckDB transport secret support."""
    monkeypatch.setattr("goe.offload.transport.duckdb_availability.duckdb_engine_version", lambda: "2.0.0")
    config = build_mock_options(FAKE_ORACLE_BQ_ENV)
    config.offload_fs_scheme = scheme

    reason = duckdb_unavailable_reason(config)
    assert reason is not None
    assert "OFFLOAD_FS_SCHEME" in reason
    assert is_duckdb_available(MagicMock(), config) is False


@pytest.mark.parametrize(
    ("installed_version", "required_version", "expected_available"),
    [
        ("1.5.5", None, False),
        ("1.9.9", "2.0.0", False),
        ("2.0.0", None, True),
        ("2.0.1", "2.0.0", True),
        ("2.0.1", "2.1.0", False),
        ("2.0.1", "1.5.0", False),
    ],
)
def test_duckdb_availability_enforces_minimum_and_configured_duckdb_version(
    monkeypatch: pytest.MonkeyPatch,
    installed_version: str,
    required_version: str | None,
    expected_available: bool,
) -> None:
    """duckdb_unavailable_reason enforces MIN_SUPPORTED_DUCKDB_VERSION and configured version bounds."""
    monkeypatch.setattr("goe.offload.transport.duckdb_availability.duckdb_engine_version", lambda: installed_version)
    config = build_mock_options(FAKE_ORACLE_BQ_ENV)
    config.offload_transport_duckdb_version = required_version
    messages = MagicMock()

    reason = duckdb_unavailable_reason(config)
    available = is_duckdb_available(MagicMock(), config, messages=messages)

    assert available is expected_available
    if expected_available:
        assert reason is None
        messages.log.assert_not_called()
    else:
        assert reason is not None
        assert "OFFLOAD_TRANSPORT_DUCKDB_VERSION" in reason
        assert installed_version in reason
        messages.log.assert_called_once_with(reason, detail=VVERBOSE)


def test_duckdb_availability_uses_embedded_vertebra_duckdb_version() -> None:
    """duckdb_unavailable_reason inspects the live embedded DuckDB engine version from vertebra._duckdb."""
    config = build_mock_options(FAKE_ORACLE_BQ_ENV)
    assert duckdb_unavailable_reason(config) is None
