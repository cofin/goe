# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for Azure Synapse backend API, Vertebra MSSQLSyncConfig, catalog cache, and table operations."""

from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pyarrow as pa
import pytest
from vertebra.db.adapters.mssql import AzureEntraTokenProvider as DbMssqlAzureEntraTokenProvider
from vertebra.extensions.sqlspec.adapters.mssql import AzureEntraTokenProvider, MSSQLSyncConfig

from goe.offload.backend_api import BackendApiException
from goe.offload.backend_capabilities import BackendCapabilities
from goe.offload.microsoft.synapse_backend_api import (
    SYNAPSE_CAPABILITIES,
    build_synapse_mssql_config,
)
from goe.offload.microsoft.synapse_constants import (
    SYNAPSE_AUTH_MECHANISM_AD_MSI,
    SYNAPSE_AUTH_MECHANISM_AD_PASSWORD,
    SYNAPSE_AUTH_MECHANISM_AD_SERVICE_PRINCIPAL,
    SYNAPSE_AUTH_MECHANISM_SQL_PASSWORD,
)
from goe.offload.offload_constants import DBTYPE_SYNAPSE, OFFLOAD_STATS_METHOD_NATIVE
from goe.offload.offload_messages import OffloadMessages
from goe.offload.registry import create_backend_api, create_backend_table
from goe.offload.schema.column_spec import (
    GOE_TYPE_DECIMAL,
    GOE_TYPE_INTEGER_8,
    GOE_TYPE_VARIABLE_STRING,
    SYNAPSE_TYPE_BIGINT,
    SYNAPSE_TYPE_NUMERIC,
    SYNAPSE_TYPE_VARCHAR,
    ColumnDialect,
    ColumnSpec,
)
from goe.util import module_loader
from goe.util.module_loader import MissingOptionalDependencyError
from tests.unit.test_functions import FAKE_ORACLE_SYNAPSE_ENV, build_mock_options


def test_synapse_sql_password_config_with_decryptor() -> None:
    """Verify SqlPassword Synapse config sets driver_config fields, disables share_pool, and omits dead keys."""
    sql_opts = build_mock_options(FAKE_ORACLE_SYNAPSE_ENV)
    sql_opts.synapse_database = "SYNAPSE_DB"
    sql_opts.synapse_server = "synapse.sql.azuresynapse.net"
    sql_opts.synapse_port = 1433
    sql_opts.synapse_auth_mechanism = SYNAPSE_AUTH_MECHANISM_SQL_PASSWORD
    sql_opts.synapse_user = "sql_admin"
    sql_opts.synapse_pass = "secret_pw"

    cfg_sql = build_synapse_mssql_config(sql_opts, password_decryptor=lambda p: f"dec:{p}")
    assert isinstance(cfg_sql, MSSQLSyncConfig)
    assert cfg_sql.share_pool is False
    for dead_key in ("authentication", "fedauth", "client_id", "client_secret", "autocommit"):
        assert dead_key not in cfg_sql.connection_config
    assert cfg_sql.driver_config.host == "synapse.sql.azuresynapse.net"
    assert cfg_sql.driver_config.port == 1433
    assert cfg_sql.driver_config.database == "SYNAPSE_DB"
    assert cfg_sql.driver_config.user == "sql_admin"
    assert cfg_sql.driver_config.password == "dec:secret_pw"
    assert cfg_sql.driver_config.encryption == "required"
    assert cfg_sql.driver_config.trust_server_certificate is False
    assert cfg_sql.driver_config.connect_timeout_ms == 30_000
    assert cfg_sql.driver_config.token_provider is None


def test_synapse_ad_password_raises_backend_api_exception() -> None:
    """Verify ActiveDirectoryPassword raises BackendApiException rather than falling back to SQL login."""
    ad_opts = build_mock_options(FAKE_ORACLE_SYNAPSE_ENV)
    ad_opts.synapse_database = "SYNAPSE_DB"
    ad_opts.synapse_server = "synapse.sql.azuresynapse.net"
    ad_opts.synapse_port = 1433
    ad_opts.synapse_auth_mechanism = SYNAPSE_AUTH_MECHANISM_AD_PASSWORD
    ad_opts.synapse_user = "ad_user@contoso.com"
    ad_opts.synapse_pass = "secret_pw"

    with pytest.raises(BackendApiException, match=SYNAPSE_AUTH_MECHANISM_AD_PASSWORD):
        build_synapse_mssql_config(ad_opts)


def test_synapse_entra_service_principal_and_msi_fedauth_config() -> None:
    """Verify Entra Service Principal secret decryption, concrete tenant, MSI config, and driver_config fields."""
    sp_opts = build_mock_options(FAKE_ORACLE_SYNAPSE_ENV)
    sp_opts.synapse_database = "SYNAPSE_DB"
    sp_opts.synapse_server = "synapse.sql.azuresynapse.net"
    sp_opts.synapse_port = 1433
    sp_opts.synapse_auth_mechanism = SYNAPSE_AUTH_MECHANISM_AD_SERVICE_PRINCIPAL
    sp_opts.synapse_service_principal_id = "app-client-id@contoso.onmicrosoft.com"
    sp_opts.synapse_service_principal_secret = "app-client-secret"

    cfg_sp = build_synapse_mssql_config(sp_opts, password_decryptor=lambda p: f"dec:{p}")
    assert isinstance(cfg_sp, MSSQLSyncConfig)
    assert cfg_sp.share_pool is False
    for dead_key in ("authentication", "fedauth", "client_id", "client_secret", "autocommit"):
        assert dead_key not in cfg_sp.connection_config
    assert cfg_sp.driver_config.host == "synapse.sql.azuresynapse.net"
    assert cfg_sp.driver_config.port == 1433
    assert cfg_sp.driver_config.database == "SYNAPSE_DB"
    assert cfg_sp.driver_config.encryption == "required"
    assert cfg_sp.driver_config.trust_server_certificate is False
    assert cfg_sp.driver_config.connect_timeout_ms == 30_000
    assert isinstance(cfg_sp.driver_config.token_provider, AzureEntraTokenProvider)
    assert AzureEntraTokenProvider is DbMssqlAzureEntraTokenProvider
    assert cfg_sp.driver_config.token_provider.client_id == "app-client-id"
    assert cfg_sp.driver_config.token_provider.client_secret == "dec:app-client-secret"
    assert cfg_sp.driver_config.token_provider.tenant_id == "contoso.onmicrosoft.com"
    assert cfg_sp.driver_config.token_provider.scope == "https://database.windows.net/.default"

    msi_opts = build_mock_options(FAKE_ORACLE_SYNAPSE_ENV)
    msi_opts.synapse_database = "SYNAPSE_DB"
    msi_opts.synapse_server = "synapse.sql.azuresynapse.net"
    msi_opts.synapse_port = 1433
    msi_opts.synapse_auth_mechanism = SYNAPSE_AUTH_MECHANISM_AD_MSI
    msi_opts.synapse_msi_client_id = "msi-client-id"

    cfg_msi = build_synapse_mssql_config(msi_opts)
    assert isinstance(cfg_msi, MSSQLSyncConfig)
    assert cfg_msi.share_pool is False
    for dead_key in ("authentication", "fedauth", "client_id", "client_secret", "autocommit"):
        assert dead_key not in cfg_msi.connection_config
    assert cfg_msi.driver_config.host == "synapse.sql.azuresynapse.net"
    assert cfg_msi.driver_config.database == "SYNAPSE_DB"
    assert isinstance(cfg_msi.driver_config.token_provider, AzureEntraTokenProvider)
    assert cfg_msi.driver_config.token_provider.client_id == "msi-client-id"
    assert cfg_msi.driver_config.token_provider.scope == "https://database.windows.net/.default"


@pytest.mark.parametrize(
    ("principal_id", "secret", "tenant_id"),
    [
        (None, "secret", "contoso.onmicrosoft.com"),
        ("app-client-id@contoso.onmicrosoft.com", None, None),
        ("app-client-id", "secret", None),
        ("app-client-id@organizations", "secret", None),
        ("app-client-id", "secret", "common"),
    ],
)
def test_synapse_service_principal_rejects_missing_credentials_or_concrete_tenant(
    monkeypatch: pytest.MonkeyPatch,
    principal_id: str | None,
    secret: str | None,
    tenant_id: str | None,
) -> None:
    """Verify ActiveDirectoryServicePrincipal requires client_id, client_secret, and a concrete tenant_id."""
    monkeypatch.delenv("AZURE_TENANT_ID", raising=False)
    opts = build_mock_options(FAKE_ORACLE_SYNAPSE_ENV)
    opts.synapse_database = "SYNAPSE_DB"
    opts.synapse_server = "synapse.sql.azuresynapse.net"
    opts.synapse_port = 1433
    opts.synapse_auth_mechanism = SYNAPSE_AUTH_MECHANISM_AD_SERVICE_PRINCIPAL
    opts.synapse_service_principal_id = principal_id
    opts.synapse_service_principal_secret = secret
    opts.synapse_tenant_id = tenant_id

    with pytest.raises(BackendApiException):
        build_synapse_mssql_config(opts)


def test_synapse_close_and_close_cursor_lifecycle() -> None:
    """Verify BackendSynapseApi.close closes decoupled create_connection clients and pool without double-closing."""
    api = _make_synapse_api(dry_run=False)
    fake_cfg = MagicMock()
    fake_cfg.connection_instance = None
    fake_client = MagicMock()
    api._mssql_config = fake_cfg
    api._client = fake_client

    api.close()
    fake_client.close.assert_called_once_with()
    fake_cfg.close_pool.assert_called_once_with()
    assert api._client is None

    shared_client = MagicMock()
    shared_cfg = MagicMock()
    shared_cfg.connection_instance = shared_client
    api._mssql_config = shared_cfg
    api._client = shared_client
    api.close()
    shared_cfg.close_pool.assert_called_once_with()
    shared_client.close.assert_not_called()
    assert api._client is None

    standalone_client = MagicMock()
    api._mssql_config = None
    api._client = standalone_client
    api.close()
    standalone_client.close.assert_called_once_with()
    assert api._client is None

    ddl_cursor = MagicMock()
    ddl_cursor.description = None
    api._cursor = ddl_cursor
    api._close_cursor()
    ddl_cursor.close.assert_called_once_with()
    assert api._cursor is None


def test_synapse_missing_vertebra_mssql_extra_raises_citing_synapse() -> None:
    opts = build_mock_options(FAKE_ORACLE_SYNAPSE_ENV)
    opts.synapse_database = "SYNAPSE_DB"
    opts.synapse_server = "synapse.sql.azuresynapse.net"
    opts.synapse_auth_mechanism = SYNAPSE_AUTH_MECHANISM_SQL_PASSWORD
    opts.synapse_user = "sql_admin"
    opts.synapse_pass = "secret_pw"

    module_loader.ensure_module.cache_clear()
    try:
        with (
            patch.object(module_loader.importlib, "import_module", side_effect=ImportError("No module named _mssql")),
            pytest.raises(MissingOptionalDependencyError) as exc_info,
        ):
            build_synapse_mssql_config(opts)
        assert exc_info.value.extra == "synapse"
        assert "synapse" in str(exc_info.value)
    finally:
        module_loader.ensure_module.cache_clear()


def test_synapse_select_to_arrow_and_parameterized_cursor_execution() -> None:
    api = _make_synapse_api(dry_run=False)
    expected_table = pa.table({"ID": [1, 2]})

    @contextmanager
    def _fake_provide_session() -> Any:
        session = MagicMock()
        session.select_to_arrow.return_value = SimpleNamespace(data=expected_table)
        yield session

    fake_cfg = MagicMock()
    fake_cfg.provide_session = _fake_provide_session
    api._mssql_config = fake_cfg

    result = api.select_to_arrow("SELECT ID FROM [dbo].[SALES] WHERE ID > ?", query_params=[0])
    assert result == expected_table

    fake_cursor = MagicMock()
    fake_cursor.description = [("table_name",)]
    fake_cursor.fetchone.return_value = ("SALES",)
    fake_client = MagicMock()
    fake_client.cursor.return_value = fake_cursor
    api._client = fake_client

    row = api.execute_query_fetch_one(
        "SELECT table_name FROM INFORMATION_SCHEMA.TABLES WHERE table_catalog = ? AND table_schema = ?",
        query_params=["SYNAPSE_DB", "dbo"],
    )
    assert row == ("SALES",)
    fake_cursor.execute.assert_called_once_with(
        "SELECT table_name FROM INFORMATION_SCHEMA.TABLES WHERE table_catalog = ? AND table_schema = ?",
        ("SYNAPSE_DB", "dbo"),
    )


def test_synapse_capabilities_and_type_mapping_roundtrip() -> None:
    api = _make_synapse_api()
    assert isinstance(api.capabilities, BackendCapabilities)
    assert api.capabilities == SYNAPSE_CAPABILITIES
    assert api.max_decimal_precision() == 38
    assert api.max_decimal_scale() == 38
    assert api.max_table_name_length() == 128

    canonical_dec = ColumnSpec(
        ColumnDialect.CANONICAL,
        "PRICE",
        GOE_TYPE_DECIMAL,
        data_precision=18,
        data_scale=4,
    )
    syn_col = api.from_canonical_column(canonical_dec)
    assert syn_col.dialect is ColumnDialect.SYNAPSE
    assert syn_col.data_type == SYNAPSE_TYPE_NUMERIC
    assert syn_col.data_precision == 18
    assert syn_col.data_scale == 4

    round_trip = api.to_canonical_column(syn_col)
    assert round_trip.dialect is ColumnDialect.CANONICAL
    assert round_trip.data_type == GOE_TYPE_DECIMAL
    assert round_trip.data_precision == 18
    assert round_trip.data_scale == 4


def test_synapse_catalog_cache_and_write_through_invalidation() -> None:
    api = _make_synapse_api(dry_run=False)
    col = ColumnSpec(ColumnDialect.SYNAPSE, "ID", SYNAPSE_TYPE_BIGINT)
    api.execute_ddl = MagicMock(return_value=["DDL"])
    api._fetch_table_exists = MagicMock(return_value=True)
    api._fetch_columns = MagicMock(return_value=[col])
    api._fetch_table_size_and_row_count = MagicMock(return_value=(16384, 500))

    assert api.table_exists("dbo", "SALES") is True
    assert api.table_exists("dbo", "SALES") is True
    assert api._fetch_table_exists.call_count == 1

    assert api.get_columns("dbo", "SALES") == [col]
    assert api.get_columns("dbo", "SALES") == [col]
    assert api._fetch_columns.call_count == 1

    assert api.get_table_size("dbo", "SALES") == 16384
    assert api.get_table_row_count_from_metadata("dbo", "SALES") == 500
    assert api._fetch_table_size_and_row_count.call_count == 1

    api.add_columns("dbo", "SALES", [("EXTRA", "VARCHAR(50)")])
    assert api.get_columns("dbo", "SALES") == [col]
    assert api._fetch_columns.call_count == 2

    api._fetch_table_exists.return_value = False
    api.drop_table("dbo", "SALES", if_exists=False)
    assert api.table_exists("dbo", "SALES") is False
    assert api._fetch_table_exists.call_count == 2


def test_synapse_warm_schema_two_queries() -> None:
    api = _make_synapse_api(dry_run=False)
    queries: list[tuple[str, list[Any]]] = []

    def _fake_fetch_all(sql: str, log_level=None, query_params=None, **kwargs):
        queries.append((sql, list(query_params or [])))
        if "information_schema.tables" in sql.lower():
            return [
                ("SALES", "BASE TABLE"),
                ("SALES_V", "VIEW"),
            ]
        return [
            ("SALES", "ID", "bigint", "NO", None, None, 19, 0, None, None),
            ("SALES", "NAME", "varchar", "YES", 100, 100, None, None, None, "SQL_Latin1_General_CP1_CI_AS"),
        ]

    api.execute_query_fetch_all = _fake_fetch_all
    api._fetch_table_exists = MagicMock(side_effect=AssertionError("Should hit warmed cache"))
    api._fetch_columns = MagicMock(side_effect=AssertionError("Should hit warmed cache"))

    warmed = api.warm_schema("dbo")
    assert warmed == 2
    assert len(queries) == 2
    assert api.table_exists("dbo", "SALES") is True
    assert api.table_exists("dbo", "SALES_V") is False
    cols = api.get_columns("dbo", "SALES")
    assert [c.name for c in cols] == ["ID", "NAME"]


def test_synapse_table_create_distribution_and_staged_ingest() -> None:
    table = _make_synapse_table()
    cols = [
        ColumnSpec(ColumnDialect.SYNAPSE, "CUST_ID", SYNAPSE_TYPE_BIGINT),
        ColumnSpec(ColumnDialect.SYNAPSE, "NAME", SYNAPSE_TYPE_VARCHAR, data_length=100, char_length=100),
    ]
    table.set_columns(cols)
    table._bucket_hash_col = "CUST_ID"
    table._sort_columns = ["CUST_ID"]
    table._offload_stats_method = OFFLOAD_STATS_METHOD_NATIVE

    ddl_cmds = table.create_backend_table()
    assert any("DISTRIBUTION=HASH([CUST_ID])" in cmd for cmd in ddl_cmds)
    assert any("CLUSTERED COLUMNSTORE INDEX ORDER ([CUST_ID])" in cmd for cmd in ddl_cmds)

    rdbms_cols = [
        ColumnSpec(ColumnDialect.CANONICAL, "CUST_ID", GOE_TYPE_INTEGER_8),
        ColumnSpec(ColumnDialect.CANONICAL, "NAME", GOE_TYPE_VARIABLE_STRING, data_length=100),
    ]
    staging_cols = [
        ColumnSpec(ColumnDialect.SYNAPSE, "CUST_ID", SYNAPSE_TYPE_BIGINT),
        ColumnSpec(ColumnDialect.SYNAPSE, "NAME", SYNAPSE_TYPE_VARCHAR, data_length=100),
    ]
    table.set_final_table_casts(rdbms_cols, staging_cols)
    executed_dml: list[str] = []
    table._execute_dml = lambda sqls, **kwargs: executed_dml.extend(sqls) or sqls
    table.load_final_table()
    assert len(executed_dml) == 1
    assert "INSERT INTO [d].[dbo].[SALES]" in executed_dml[0]


def _make_synapse_api(dry_run: bool = True):
    messages = OffloadMessages()
    config = build_mock_options(FAKE_ORACLE_SYNAPSE_ENV)
    if config.synapse_database is None:
        config.synapse_database = "SYNAPSE_DB"
    return create_backend_api(
        DBTYPE_SYNAPSE,
        config,
        messages,
        dry_run=dry_run,
        do_not_connect=True,
    )


def _make_synapse_table(dry_run: bool = True):
    messages = OffloadMessages()
    config = build_mock_options(FAKE_ORACLE_SYNAPSE_ENV)
    if config.synapse_database is None:
        config.synapse_database = "SYNAPSE_DB"
    return create_backend_table(
        "dbo",
        "SALES",
        DBTYPE_SYNAPSE,
        config,
        messages,
        dry_run=dry_run,
        do_not_connect=True,
    )
