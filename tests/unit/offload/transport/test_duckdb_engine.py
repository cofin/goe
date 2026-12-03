# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Behavioral unit tests for DuckDBSessionConfig and DuckDBEngine over vertebra._duckdb."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from vertebra._duckdb import DatabaseError as NativeDuckDBDatabaseError
from vertebra._duckdb import SyncDuckDBClient, SyncDuckDBCursor
from vertebra.db import OperationalError
from vertebra.db.adapters.duckdb import DuckDBSecretConfig
from vertebra.storage import SyncGcsBearerSecretProvider

from goe.offload.schema.column_spec import (
    PARQUET_TYPE_BINARY,
    PARQUET_TYPE_BOOLEAN,
    PARQUET_TYPE_DOUBLE,
    PARQUET_TYPE_INT32,
    PARQUET_TYPE_INT64,
    PARQUET_TYPE_STRING,
    ColumnDialect,
    ColumnSpec,
)
from goe.offload.transport.duckdb import (
    CloudStorageSecretSpec,
    DuckDBEngine,
    DuckDBSessionConfig,
    OracleEzConnect,
    attach_oracle,
    build_cast_projection,
    load_oracle_extension,
    parse_ezconnect_dsn,
    verify_batch_scn_invariant,
    verify_duckdb_version,
)
from goe.offload.transport.duckdb.engine import DuckDBClientError


class _FakeGcpTokenCache:
    """In-memory SyncGcpTokenCache stand-in exercising SyncGcsBearerSecretProvider rotation."""

    def __init__(self, initial_token: str) -> None:
        self._token = initial_token
        self.generation = 1
        self._refresh_due = False
        self.get_token_calls = 0

    def needs_refresh(self) -> bool:
        """Return True when the current access token is due for rotation."""
        return self._refresh_due

    def invalidate(self, failed_generation: int) -> None:
        """Mark the cached token stale when the active generation is rejected."""
        if failed_generation == self.generation:
            self._refresh_due = True

    def get_token(self) -> SimpleNamespace:
        """Return a token snapshot and advance generation when refreshing."""
        self.get_token_calls += 1
        if self._refresh_due:
            self.generation += 1
            self._refresh_due = False
        return SimpleNamespace(access_token=self._token)

    def rotate_token(self, next_token: str) -> None:
        """Stage a new bearer token and flag the cache for refresh."""
        self._token = next_token
        self._refresh_due = True


def test_duckdb_session_config_clamps_memory_and_threads_to_cgroup_quota() -> None:
    """DuckDBSessionConfig clamps memory_limit to 75% of CgroupQuota memory and threads to effective CPUs."""
    fake_quota = SimpleNamespace(
        available_memory_bytes=4 * 1024 * 1024 * 1024,
        effective_memory_bytes=4 * 1024 * 1024 * 1024,
        effective_cpus=lambda: 3,
    )
    cfg = DuckDBSessionConfig(
        execution_key="exec01",
        parallelism=4,
        configured_memory_bytes=8 * 1024 * 1024 * 1024,
    )
    with patch("goe.offload.transport.duckdb.engine.CgroupQuota.detect", return_value=fake_quota):
        assert cfg.effective_memory_limit() == "3072MiB"
        assert cfg.effective_threads() == 3
    assert cfg.allow_unsigned_extensions is False


def test_duckdb_engine_opens_sync_duckdb_client_without_sqlspec_config(tmp_path: Path) -> None:
    """DuckDBEngine.open opens SyncDuckDBClient on :memory:goe_k1, sets pragmas, and omits _sqlspec_config."""
    cfg = DuckDBSessionConfig(
        execution_key="k1",
        parallelism=2,
        memory_limit_override="512MiB",
        threads_override=2,
        temp_directory=str(tmp_path),
    )
    engine = DuckDBEngine(cfg)
    assert not hasattr(engine, "_sqlspec_config")
    assert not hasattr(engine, "sqlspec_config")

    client = engine.open()
    try:
        assert isinstance(client, SyncDuckDBClient)
        assert engine.client is client
        assert client.database == ":memory:goe_k1"
        assert not hasattr(engine, "_sqlspec_config")
        assert not hasattr(engine, "sqlspec_config")

        with engine.cursor() as cur1, engine.cursor() as cur2:
            assert isinstance(cur1, SyncDuckDBCursor)
            assert isinstance(cur2, SyncDuckDBCursor)
            assert cur1 is not cur2
            row_cache = cur1.execute("SELECT current_setting('parquet_metadata_cache')").fetchone()
            row_order = cur1.execute("SELECT current_setting('preserve_insertion_order')").fetchone()
            row_mem = cur1.execute("SELECT current_setting('memory_limit')").fetchone()
            row_threads = cur1.execute("SELECT current_setting('threads')").fetchone()
            assert row_cache == (True,)
            assert row_order == (False,)
            assert row_mem == ("512.0 MiB",)
            assert row_threads == (2,)
            assert cur1.execute("SELECT 42").fetchone() == (42,)
            assert cur2.execute("SELECT 99").fetchone() == (99,)
    finally:
        engine.close()

    assert engine.client is None
    with pytest.raises(RuntimeError, match="not open"):
        with engine.cursor():
            pass


def test_duckdb_engine_loads_preseeded_oracle_extension_before_community_install() -> None:
    """Air-gapped extension_directory executes LOAD oracle first and only installs from community on error."""
    cfg = DuckDBSessionConfig(
        execution_key="exec03",
        extension_directory="/opt/goe/duckdb_extensions",
        extension_repository="community",
    )
    preseeded_client = MagicMock(spec=SyncDuckDBClient)
    load_oracle_extension(preseeded_client, cfg)
    preseeded_client.execute.assert_called_once_with("LOAD oracle;")

    fallback_client = MagicMock(spec=SyncDuckDBClient)
    fallback_client.execute.side_effect = [OperationalError("not pre-seeded"), 0, 0]
    load_oracle_extension(fallback_client, cfg)
    assert [c.args[0] for c in fallback_client.execute.call_args_list] == [
        "LOAD oracle;",
        "INSTALL oracle FROM community;",
        "LOAD oracle;",
    ]

    local_cfg = DuckDBSessionConfig(
        execution_key="exec04",
        extension_path="/opt/goe/oracle.duckdb_extension",
    )
    assert local_cfg.allow_unsigned_extensions is True
    local_client = MagicMock(spec=SyncDuckDBClient)
    load_oracle_extension(local_client, local_cfg)
    local_client.execute.assert_called_once_with("LOAD '/opt/goe/oracle.duckdb_extension';")


@pytest.mark.parametrize(
    ("spec", "expected_sql"),
    [
        (
            CloudStorageSecretSpec(scheme="gs", bearer_token="tok'1"),
            "CREATE OR REPLACE TEMPORARY SECRET goe_gcs (TYPE gcs, BEARER_TOKEN 'tok''1');",
        ),
        (
            CloudStorageSecretSpec(scheme="gs", bearer_token="tok2"),
            "CREATE OR REPLACE TEMPORARY SECRET goe_gcs (TYPE gcs, BEARER_TOKEN 'tok2');",
        ),
        (
            CloudStorageSecretSpec(
                scheme="s3",
                key_id="AKIA123",
                secret="sec'ret",
                session_token="sess123",
                region="us-east-1",
            ),
            (
                "CREATE OR REPLACE TEMPORARY SECRET goe_s3 "
                "(TYPE s3, KEY_ID 'AKIA123', SECRET 'sec''ret', SESSION_TOKEN 'sess123', REGION 'us-east-1');"
            ),
        ),
        (
            CloudStorageSecretSpec(
                scheme="s3a",
                key_id="AKIA456",
                secret="secret456",
                region="eu-west-1",
            ),
            "CREATE OR REPLACE TEMPORARY SECRET goe_s3 (TYPE s3, KEY_ID 'AKIA456', SECRET 'secret456', REGION 'eu-west-1');",
        ),
        (
            CloudStorageSecretSpec(
                scheme="az",
                connection_string="DefaultEndpointsProtocol=https;AccountName=acct;",
                account_name="acct",
            ),
            (
                "CREATE OR REPLACE TEMPORARY SECRET goe_azure "
                "(TYPE azure, CONNECTION_STRING 'DefaultEndpointsProtocol=https;AccountName=acct;', ACCOUNT_NAME 'acct');"
            ),
        ),
    ],
)
def test_duckdb_engine_creates_and_rotates_gcs_s3_and_azure_temporary_secrets(
    tmp_path: Path,
    spec: CloudStorageSecretSpec,
    expected_sql: str,
) -> None:
    """configure_cloud_secret builds DuckDBSecretConfig and executes CREATE OR REPLACE TEMPORARY SECRET."""
    cfg = DuckDBSessionConfig(execution_key="exec05", temp_directory=str(tmp_path))
    engine = DuckDBEngine(cfg)
    mock_client = MagicMock(spec=SyncDuckDBClient)

    secret_cfg = engine.configure_cloud_secret(spec, client=mock_client)
    assert isinstance(secret_cfg, DuckDBSecretConfig)
    assert DuckDBClientError is NativeDuckDBDatabaseError
    assert secret_cfg.to_create_secret_sql().startswith("CREATE OR REPLACE TEMPORARY SECRET ")
    mock_client.execute.assert_called_once_with(expected_sql)


def test_duckdb_engine_auto_refreshes_gcs_secret_with_bearer_secret_provider(tmp_path: Path) -> None:
    """CloudStorageSecretSpec with SyncGcsBearerSecretProvider provisions and rotates temporary GCS secrets."""
    fake_cache = _FakeGcpTokenCache("tok'initial")
    provider = SyncGcsBearerSecretProvider(fake_cache)  # type: ignore[arg-type]
    spec = CloudStorageSecretSpec(scheme="gs", secret_provider=provider)
    secret_cfg = spec.to_secret_config()
    assert isinstance(secret_cfg, DuckDBSecretConfig)
    assert secret_cfg.name == "goe_gcs"
    assert secret_cfg.secret_type == "gcs"
    assert secret_cfg.value_provider is provider

    engine = DuckDBEngine(DuckDBSessionConfig(execution_key="gcs_dyn", temp_directory=str(tmp_path)))
    with patch.object(CloudStorageSecretSpec, "to_secret_config", wraps=spec.to_secret_config) as spy_secret_cfg:
        engine.open(cloud_secret=spec)
    assert spy_secret_cfg.call_count == 1
    try:
        assert fake_cache.get_token_calls == 1
        with engine.cursor() as cur:
            rows = cur.execute("SELECT name, type, persistent FROM duckdb_secrets() WHERE name = 'goe_gcs'").fetchall()
            assert rows == [("goe_gcs", "gcs", False)]
        assert fake_cache.get_token_calls == 1

        fake_cache.rotate_token("tok_rotated_v2")
        with engine.cursor() as cur:
            rows = cur.execute("SELECT name, type, persistent FROM duckdb_secrets() WHERE name = 'goe_gcs'").fetchall()
            assert rows == [("goe_gcs", "gcs", False)]
        assert fake_cache.get_token_calls == 2
        assert fake_cache.generation == 2
    finally:
        engine.close()

    mock_engine = DuckDBEngine(DuckDBSessionConfig(execution_key="gcs_empty", temp_directory=str(tmp_path)))
    mock_client = MagicMock(spec=SyncDuckDBClient)
    with pytest.raises(ValueError, match="bearer_token"):
        mock_engine.configure_cloud_secret(CloudStorageSecretSpec(scheme="gs"), client=mock_client)


@pytest.mark.parametrize(
    ("case_id", "error_message"),
    [
        ("paren_401", "HTTP Error: Unable to connect to GCS (HTTP 401)"),
        ("paren_403", "HTTP Error: Unable to connect to GCS (HTTP 403)"),
        ("unparen_401", "HTTP Error: HTTP 401 Unauthorized while reading gs://bucket/part-0.parquet"),
        ("http2_403", "IO Error: HTTP/2 403 Forbidden from storage.googleapis.com"),
        ("status_code_401", "IO Error: remote server returned status code: 401"),
        ("bare_403_forbidden", "IO Error: request failed with 403 Forbidden"),
    ],
)
def test_duckdb_engine_invalidates_credentials_on_http_401_403_and_rotates(
    tmp_path: Path,
    case_id: str,
    error_message: str,
) -> None:
    """HTTP 401/403 DuckDBClientError messages inside cursor() invalidate the tracked generation and rotate."""
    fake_cache = _FakeGcpTokenCache("tok-initial")
    provider = SyncGcsBearerSecretProvider(fake_cache)  # type: ignore[arg-type]
    spec = CloudStorageSecretSpec(scheme="gs", secret_provider=provider)
    engine = DuckDBEngine(DuckDBSessionConfig(execution_key=f"gcs_rej_{case_id}", temp_directory=str(tmp_path)))
    engine.open(cloud_secret=spec)
    try:
        assert fake_cache.get_token_calls == 1
        with pytest.raises(OperationalError, match="HTTP 500"):
            with engine.cursor():
                raise OperationalError("HTTP Error: Server failed (HTTP 500)")
        assert fake_cache.needs_refresh() is False

        with pytest.raises(OperationalError):
            with engine.cursor():
                raise OperationalError(error_message)
        assert fake_cache.needs_refresh() is True

        with engine.cursor() as cur:
            assert cur.execute("SELECT 1").fetchone() == (1,)
        assert fake_cache.get_token_calls == 2
        assert fake_cache.generation == 2
    finally:
        engine.close()


@pytest.mark.parametrize(
    ("installed_version", "should_pass"),
    [
        ("2.0.0-dev123", True),
        ("2.0.0-abcdef", True),
        ("2.1.0-rc1", True),
        ("1.9.9-dev456", False),
    ],
)
def test_verify_duckdb_version_strips_dev_suffix(installed_version: str, should_pass: bool) -> None:
    """verify_duckdb_version strips trailing -... dev suffixes identically to duckdb_availability."""
    with patch("goe.offload.transport.duckdb.engine.duckdb_engine_version", return_value=installed_version):
        if should_pass:
            verify_duckdb_version("2.0.0")
        else:
            with pytest.raises(RuntimeError, match=r"DuckDB >= 2\.0\.0"):
                verify_duckdb_version("2.0.0")


def test_parse_ezconnect_and_attach_oracle_supports_wallet_and_tns() -> None:
    """attach_oracle supports EZConnect, TNS aliases, and Oracle Wallet paths."""
    assert parse_ezconnect_dsn("db.example.com:1522/FREEPDB1") == OracleEzConnect(
        host="db.example.com", port=1522, service="FREEPDB1"
    )
    assert parse_ezconnect_dsn("PRODDB_TNS") is None

    client = MagicMock(spec=SyncDuckDBClient)
    attach_oracle(
        client,
        user="goe_app",
        password="pa'ss",
        dsn="db.example.com:1521/FREEPDB1",
    )
    attach_oracle(
        client,
        user=None,
        password=None,
        dsn="PRODDB_TNS",
        wallet_path="/opt/oracle/wallet",
    )
    statements = [c.args[0] for c in client.execute.call_args_list]
    assert statements[0] == (
        "CREATE OR REPLACE TEMPORARY SECRET goe_ora_secret "
        "(TYPE oracle, HOST 'db.example.com', PORT 1521, SERVICE 'FREEPDB1', USER 'goe_app', PASSWORD 'pa''ss');"
    )
    assert statements[1] == "ATTACH IF NOT EXISTS '' AS goe_ora (TYPE oracle, SECRET goe_ora_secret);"
    assert statements[2] == (
        "CREATE OR REPLACE TEMPORARY SECRET goe_ora_secret "
        "(TYPE oracle, SERVICE 'PRODDB_TNS', WALLET_PATH '/opt/oracle/wallet');"
    )


def test_cast_projection_and_scn_invariant(tmp_path: Path) -> None:
    """build_cast_projection supports BINARY/BLOB and verify_batch_scn_invariant enforces AS OF SCN."""
    columns = [
        _column("ID", PARQUET_TYPE_INT64, 0),
        _column("QTY", PARQUET_TYPE_INT32, 1),
        _column("AMOUNT", PARQUET_TYPE_STRING, 2),
        _column("RATIO", PARQUET_TYPE_DOUBLE, 3),
        _column("FLAG", PARQUET_TYPE_BOOLEAN, 4),
        _column("RAW_COL", PARQUET_TYPE_BINARY, 5),
    ]
    projection = build_cast_projection(columns)
    assert 'CAST("RAW_COL" AS BLOB) AS "RAW_COL"' in projection
    target = tmp_path / "part-00000.parquet"
    with SyncDuckDBClient(":memory:") as client:
        source = (
            'SELECT 1 AS "ID", 2 AS "QTY", \'12.50\' AS "AMOUNT", '
            '0.5 AS "RATIO", \'true\' AS "FLAG", \'\\xDEADBEEF\'::BLOB AS "RAW_COL"'
        )
        client.execute(f"COPY (SELECT {projection} FROM ({source})) TO '{target}' (FORMAT PARQUET)")
        rows, _ = client.fetch_rows(f"SELECT column_name, column_type FROM (DESCRIBE SELECT * FROM '{target}')")
        types = dict(rows)
    assert types == {
        "ID": "BIGINT",
        "QTY": "INTEGER",
        "AMOUNT": "VARCHAR",
        "RATIO": "DOUBLE",
        "FLAG": "BOOLEAN",
        "RAW_COL": "BLOB",
    }

    verify_batch_scn_invariant('SELECT 1 FROM "SH"."SALES" AS OF SCN 42', True, 42)
    with pytest.raises(ValueError, match="AS OF SCN 42"):
        verify_batch_scn_invariant('SELECT 1 FROM "SH"."SALES"', True, 42)
    verify_duckdb_version("2.0.0")
    with pytest.raises(RuntimeError, match=r"DuckDB >= 99\.0\.0"):
        verify_duckdb_version("99.0.0")


def _column(name: str, data_type: str, position: int) -> ColumnSpec:
    """Return a staging column with its staging file name assigned."""
    column = ColumnSpec(ColumnDialect.PARQUET, name, data_type)
    return column.with_simplified_staging_column_name(position)
