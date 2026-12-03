# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for OracleConnectionSettings and OracleDatabaseRegistry."""

import asyncio
import gc
import weakref
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import oracledb
import pytest
from sqlspec.adapters.oracledb import OracleSyncConfig as OracledbSyncConfig
from sqlspec.core.sqlcommenter import SQLCommenterContext
from vertebra._oracle import AsyncOracleClient, SyncOracleClient
from vertebra.db.adapters.oracle import AsyncOraclePool, SyncOraclePool
from vertebra.extensions.sqlspec.adapters.oracle import (
    OracleAsyncConfig as VertebraOracleAsyncConfig,
)
from vertebra.extensions.sqlspec.adapters.oracle import (
    OracleSyncConfig as VertebraOracleSyncConfig,
)

import goe.persistence.registry as registry_module
from goe.observability import runtime
from goe.observability.config import ObservabilitySettings
from goe.observability.spans import traced_command
from goe.persistence.registry import (
    POOL_MAX_SESSIONS,
    POOL_PING_INTERVAL_SECONDS,
    OracleConnectionSettings,
    OracleDatabaseRegistry,
    OracleRegistryError,
)
from tests.unit.test_functions import FAKE_ORACLE_ENV, build_mock_options


class FakeTTCConnection:
    """In-memory stand-in for a native Vertebra TTC Oracle client."""

    def __init__(self, version: str = "23.4.0.24.05") -> None:
        self._version = version
        self.session_attrs: dict[str, str | None] = {}
        self.executed_sql: list[str] = []
        self.closed = False

    def set_session_attrs(
        self,
        *,
        client_identifier: str | None = None,
        module: str | None = None,
        action: str | None = None,
        ecid: str | None = None,
    ) -> None:
        """Record piggybacked TTC session attributes."""
        if client_identifier is not None:
            self.session_attrs["client_identifier"] = client_identifier
        if module is not None:
            self.session_attrs["module"] = module
        if action is not None:
            self.session_attrs["action"] = action
        if ecid is not None:
            self.session_attrs["ecid"] = ecid

    def fetch_value(self, sql: str) -> str:
        """Return the configured server version for v$instance probes."""
        self.executed_sql.append(sql)
        return self._version

    def cursor(self) -> MagicMock:
        """Return a mock cursor recording executed SQL."""
        cur = MagicMock()
        cur.execute.side_effect = lambda sql, *_args, **_kwargs: self.executed_sql.append(sql)
        return cur

    def close(self) -> None:
        """Mark the client closed."""
        self.closed = True


class FakeTTCPool:
    """In-memory stand-in for a Vertebra SyncOraclePool."""

    def __init__(self, version: str = "23.4.0.24.05") -> None:
        self.version = version
        self.acquired: list[FakeTTCConnection] = []
        self.released: list[FakeTTCConnection] = []
        self.evicted: list[FakeTTCConnection] = []
        self.closed = False

    def acquire(self) -> FakeTTCConnection:
        """Acquire a stand-in TTC client."""
        conn = FakeTTCConnection(version=self.version)
        self.acquired.append(conn)
        return conn

    def release(self, conn: FakeTTCConnection, *, discard: bool = False) -> None:
        """Release or discard a stand-in TTC client."""
        if discard:
            self.evicted.append(conn)
        else:
            self.released.append(conn)

    def evict(self, conn: FakeTTCConnection) -> None:
        """Evict a broken or isolated TTC client."""
        self.evicted.append(conn)

    def close(self) -> None:
        """Mark the TTC pool closed."""
        self.closed = True


class FakePool:
    """In-memory stand-in for an oracledb synchronous connection pool."""

    def __init__(self, version: str = "19.3.0.0.0") -> None:
        self.version = version
        self.acquired: list[MagicMock] = []
        self.released: list[MagicMock] = []
        self.dropped: list[MagicMock] = []
        self.closed = False

    def acquire(self) -> MagicMock:
        """Acquire a mock connection."""
        conn = MagicMock()
        conn.version = self.version
        self.acquired.append(conn)
        return conn

    def release(self, conn: MagicMock) -> None:
        """Release a mock connection back to the pool."""
        self.released.append(conn)

    def drop(self, conn: MagicMock) -> None:
        """Drop a mock connection from the pool."""
        self.dropped.append(conn)

    def close(self, *args: Any, **kwargs: Any) -> None:
        """Mark the pool closed."""
        del args, kwargs
        self.closed = True


class FakeAsyncPool:
    """In-memory stand-in for an oracledb asynchronous connection pool."""

    def __init__(self) -> None:
        self.acquired: list[MagicMock] = []
        self.released: list[MagicMock] = []
        self.closed = False

    async def acquire(self) -> MagicMock:
        """Acquire a mock async connection."""
        conn = MagicMock()
        self.acquired.append(conn)
        return conn

    async def release(self, conn: MagicMock, **kwargs: Any) -> None:
        """Release a mock async connection."""
        del kwargs
        self.released.append(conn)

    async def close(self, *args: Any, **kwargs: Any) -> None:
        """Mark the async pool closed."""
        del args, kwargs
        self.closed = True


@pytest.fixture(autouse=True)
def clear_registries() -> Iterator[None]:
    """Ensure every test starts and ends with an empty registry cache."""
    OracleDatabaseRegistry.close_all()
    yield
    OracleDatabaseRegistry.close_all()


@pytest.fixture
def settings() -> OracleConnectionSettings:
    """Return sample password-authenticated Oracle connection settings."""
    return OracleConnectionSettings(
        dsn="db:1521/svc",
        transport_dsn="tx:1521/svc",
        adm_user="GOE_ADM",
        adm_password="adm-secret",
        app_user="GOE_APP",
        app_password="app-secret",
    )


@pytest.fixture
def memory_runtime() -> Iterator[runtime.ObservabilityRuntime]:
    """Configure an in-memory observability runtime with SQLCommenter enabled."""
    obs_settings = ObservabilitySettings(enabled=True, exporter="memory", sqlcommenter=True)
    active = runtime.configure_observability(obs_settings, set_global=False)
    yield active
    runtime.shutdown_observability()


def test_settings_repr_hides_passwords(settings: OracleConnectionSettings) -> None:
    """Passwords never appear in repr(OracleConnectionSettings)."""
    rendered = repr(settings)
    assert "secret" not in rendered
    assert "GOE_ADM" in rendered
    assert "GOE_APP" in rendered


def test_settings_from_options_reads_connection_attributes() -> None:
    """OracleConnectionSettings.from_options reads canonical offload.env attributes including wallet_location."""
    opts = build_mock_options(FAKE_ORACLE_ENV)
    opts.oracle_wallet_location = "/etc/oracle/wallet"
    derived = OracleConnectionSettings.from_options(opts)
    assert derived.dsn == "hostname:1521/service"
    assert derived.transport_dsn == "hostname:1521/service"
    assert derived.adm_user == "a"
    assert derived.app_user == "a"
    assert derived.use_wallet is False
    assert derived.wallet_location == "/etc/oracle/wallet"
    assert derived.thick_mode is False


def test_default_ttc_pool_selection(settings: OracleConnectionSettings) -> None:
    """Default thin/TTC settings instantiate Vertebra OracleSyncConfig and OracleAsyncConfig."""
    registry = OracleDatabaseRegistry(settings)
    assert isinstance(registry.adm_config, VertebraOracleSyncConfig)
    assert isinstance(registry.app_config, VertebraOracleSyncConfig)
    assert isinstance(registry.adm_async_config, VertebraOracleAsyncConfig)


def test_wallet_async_support_on_ttc() -> None:
    """mTLS wallet configurations with explicit credentials and thick_mode=False build Vertebra TTC sync and async configs."""
    wallet_settings = OracleConnectionSettings(
        dsn="mydb_high",
        transport_dsn="mydb_tp",
        adm_user="GOE_ADM",
        adm_password="adm-secret",
        app_user="GOE_APP",
        app_password="app-secret",
        use_wallet=True,
        wallet_location="/etc/wallet",
        thick_mode=False,
    )
    registry = OracleDatabaseRegistry(wallet_settings)
    assert isinstance(registry.adm_config, VertebraOracleSyncConfig)
    assert isinstance(registry.adm_async_config, VertebraOracleAsyncConfig)
    assert registry.adm_async_config.connection_config["wallet_location"] == "/etc/wallet"
    assert registry.adm_async_config.connection_config["config_dir"] == "/etc/wallet"
    assert "externalauth" not in registry.adm_async_config.connection_config
    assert registry.adm_async_config.driver_config.wallet_path == "/etc/wallet"
    assert registry.adm_async_config.driver_config.tns_alias == "mydb_high"
    assert registry.adm_async_config.driver_config.user == "GOE_ADM"


def test_seps_wallet_without_credentials_routes_to_ttc_sync_and_async(tmp_path: Path) -> None:
    """SEPS external-auth wallets without user/password route to pure-Rust Vertebra TTC sync and async configs."""
    wallet_dir = str(tmp_path)
    seps_settings = OracleConnectionSettings(
        dsn="mydb_high",
        transport_dsn="mydb_tp",
        use_wallet=True,
        wallet_location=wallet_dir,
        wallet_password="wallet-secret",
        thick_mode=False,
    )
    assert "wallet-secret" not in repr(seps_settings)
    registry = OracleDatabaseRegistry(seps_settings)
    assert isinstance(registry.adm_config, VertebraOracleSyncConfig)
    assert isinstance(registry.app_config, VertebraOracleSyncConfig)
    assert isinstance(registry.adm_async_config, VertebraOracleAsyncConfig)
    for config, expected_alias in (
        (registry.adm_config, "mydb_high"),
        (registry.app_config, "mydb_tp"),
        (registry.adm_async_config, "mydb_high"),
    ):
        params = config.connection_config
        assert params["externalauth"] is True
        assert params["wallet_location"] == wallet_dir
        assert params["config_dir"] == wallet_dir
        assert params["wallet_password"] == "wallet-secret"
        assert "homogeneous" not in params
        assert "getmode" not in params
        assert "increment" not in params
        assert "user" not in params
        assert "password" not in params
        assert config.driver_config.auth_mode == "external"
        assert config.driver_config.externalauth is True
        assert config.driver_config.wallet_path == wallet_dir
        assert config.driver_config.tns_admin == wallet_dir
        assert config.driver_config.wallet_password == "wallet-secret"
        assert config.driver_config.tns_alias == expected_alias
        client_kwargs = config.driver_config.to_client_kwargs()
        assert client_kwargs["auth_mode"] == "external"
        assert client_kwargs["externalauth"] is True
        assert client_kwargs["user"] is None
        assert client_kwargs["password"] is None
        assert client_kwargs["wallet_location"] == wallet_dir
        assert client_kwargs["tns_admin"] == wallet_dir
        assert client_kwargs["wallet_password"] == "wallet-secret"
        assert client_kwargs["dsn"] == expected_alias


@pytest.mark.parametrize("filename", ["ewallet.pem", "cwallet.sso", "ewallet.p12"])
def test_wallet_file_location_normalizes_to_directory(filename: str) -> None:
    """Pointing wallet_location at ewallet.pem, cwallet.sso, or ewallet.p12 normalizes to its containing directory."""
    pem_settings = OracleConnectionSettings(
        dsn="db:1521/svc",
        transport_dsn="tx:1521/svc",
        adm_user="GOE_ADM",
        adm_password="adm-secret",
        app_user="GOE_APP",
        app_password="app-secret",
        use_wallet=True,
        wallet_location=f"/etc/wallet/{filename}",
        thick_mode=False,
    )
    registry = OracleDatabaseRegistry(pem_settings)
    assert isinstance(registry.adm_config, VertebraOracleSyncConfig)
    assert registry.adm_config.connection_config["wallet_location"] == "/etc/wallet"
    assert registry.adm_config.connection_config["config_dir"] == "/etc/wallet"
    assert registry.adm_config.driver_config.wallet_path == "/etc/wallet"
    assert registry.adm_config.driver_config.tns_admin == "/etc/wallet"


def test_pool_parameters_for_password_authentication(settings: OracleConnectionSettings) -> None:
    """TTC pools pass strict Vertebra parameters without oracledb-only getmode, increment, or homogeneous keys."""
    registry = OracleDatabaseRegistry(settings)
    adm = registry.adm_config.connection_config
    assert adm["dsn"] == "db:1521/svc"
    assert adm["user"] == "GOE_ADM"
    assert adm["password"] == "adm-secret"
    assert adm["min"] == 0
    assert adm["max"] == POOL_MAX_SESSIONS
    assert adm["ping_interval"] == POOL_PING_INTERVAL_SECONDS
    assert adm["session_callback"] is OracleDatabaseRegistry.initialize_session
    assert "getmode" not in adm
    assert "increment" not in adm
    assert "homogeneous" not in adm
    assert "thick_mode" not in adm
    assert registry.adm_config.driver_config.session_callback is OracleDatabaseRegistry.initialize_session
    assert registry.adm_async_config.driver_config.session_callback is OracleDatabaseRegistry.initialize_async_session
    assert registry.app_config.connection_config["dsn"] == "tx:1521/svc"
    assert registry.app_config.connection_config["user"] == "GOE_APP"


def test_pool_parameters_for_wallet_and_thick_mode() -> None:
    """Thick mode falls back to sqlspec.adapters.oracledb with oracledb-only pool parameters and thick_mode=True."""
    wallet_settings = OracleConnectionSettings(
        dsn="db:1521/svc",
        transport_dsn="tx:1521/svc",
        use_wallet=True,
        thick_mode=True,
    )
    registry = OracleDatabaseRegistry(wallet_settings)
    for config in (registry.adm_config, registry.app_config):
        assert isinstance(config, OracledbSyncConfig)
        params = config.connection_config
        assert params["externalauth"] is True
        assert params["homogeneous"] is False
        assert params["increment"] == 1
        assert params["getmode"] == oracledb.POOL_GETMODE_FORCEGET
        assert "user" not in params
        assert "password" not in params
        assert params["thick_mode"] is True


def test_session_tracing_only_on_admin_pool(settings: OracleConnectionSettings) -> None:
    """Session tracing is enabled on the admin pool and disabled on the application pool."""
    registry = OracleDatabaseRegistry(settings)
    assert registry.adm_config.driver_features["enable_session_tracing"] is True
    assert registry.app_config.driver_features.get("enable_session_tracing", False) is False
    assert registry.adm_config.statement_config.enable_sqlcommenter is False
    assert registry.app_config.statement_config.enable_sqlcommenter is False
    assert registry.adm_config.driver_features["enable_uuid_binary"] is False
    assert registry.app_config.driver_features["enable_uuid_binary"] is False
    assert registry.adm_config.driver_features["fetch_lobs"] is False
    assert registry.app_config.driver_features["fetch_lobs"] is False


def test_initialize_session_sets_tracefile_identifier_once() -> None:
    """The pool session callbacks set TRACEFILE_IDENTIFIER and close sync and async cursors."""
    conn = MagicMock()
    OracleDatabaseRegistry.initialize_session(conn, None)
    conn.cursor.return_value.execute.assert_called_once_with('ALTER SESSION SET TRACEFILE_IDENTIFIER = "GOE"')
    conn.cursor.return_value.close.assert_called_once_with()

    closed_async = False

    class _AsyncCursor:
        def __init__(self) -> None:
            self.sql: list[str] = []

        async def execute(self, sql: str) -> None:
            self.sql.append(sql)

        async def close(self) -> None:
            nonlocal closed_async
            closed_async = True

    async_cur = _AsyncCursor()
    async_conn = MagicMock()
    async_conn.cursor.return_value = async_cur
    asyncio.run(OracleDatabaseRegistry.initialize_async_session(async_conn, None))
    assert async_cur.sql == ['ALTER SESSION SET TRACEFILE_IDENTIFIER = "GOE"']
    assert closed_async is True


def test_drivers_share_pool_statement_cache(settings: OracleConnectionSettings) -> None:
    """Every driver built by driver_for shares the pool StatementCacheHolder."""
    registry = OracleDatabaseRegistry(settings)
    d1 = registry.driver_for(MagicMock())
    d2 = registry.driver_for(MagicMock())
    holder = registry.adm_config.driver_features["_statement_cache_holder"]
    assert d1._cache_holder is holder
    assert d2._cache_holder is holder


def test_adm_session_defaults_action_to_adm(settings: OracleConnectionSettings) -> None:
    """adm_session defaults action to 'adm' when omitted and propagates TTC session attributes."""
    registry = OracleDatabaseRegistry(settings)
    pool = FakeTTCPool()
    registry.adm_config.connection_instance = pool
    with registry.adm_session():
        assert SQLCommenterContext.get() == {"module": "GOE", "action": "adm"}
    assert len(pool.acquired) == 1
    assert pool.acquired[0].session_attrs["module"] == "GOE"
    assert pool.acquired[0].session_attrs["action"] == "adm"
    assert len(pool.released) == 1


def test_adm_session_scopes_module_and_action(settings: OracleConnectionSettings) -> None:
    """adm_session scopes SQLCommenterContext and sets conn.module and conn.action on oracledb connections."""
    runtime.shutdown_observability()
    registry = OracleDatabaseRegistry(settings)
    pool = FakePool()
    registry.adm_config.connection_instance = pool
    holder = registry.adm_config.driver_features["_statement_cache_holder"]
    with registry.adm_session(action="get_columns") as driver:
        assert SQLCommenterContext.get() == {"module": "GOE", "action": "get_columns"}
        assert driver._cache_holder is holder
        assert driver.connection.module == "GOE"
        assert driver.connection.action == "get_columns"
    assert len(pool.released) == 1


def test_adm_session_applies_trace_attributes_in_thick_mode() -> None:
    """adm_session applies module and action attributes on thick_mode=True oracledb connections."""
    runtime.shutdown_observability()
    thick_settings = OracleConnectionSettings(
        dsn="db:1521/svc",
        transport_dsn="tx:1521/svc",
        adm_user="GOE_ADM",
        adm_password="adm-secret",
        thick_mode=True,
    )
    registry = OracleDatabaseRegistry(thick_settings)
    pool = FakePool()
    registry.adm_config.connection_instance = pool
    with registry.adm_session(action="thick_meta") as driver:
        assert driver.connection.module == "GOE"
        assert driver.connection.action == "thick_meta"
    assert len(pool.released) == 1


def test_ttc_transport_session_piggybacks_session_attrs_and_evicts_isolated(
    settings: OracleConnectionSettings,
    memory_runtime: runtime.ObservabilityRuntime,
) -> None:
    """TTC transport sessions piggyback set_session_attrs and evict isolated sessions."""
    del memory_runtime
    registry = OracleDatabaseRegistry(settings)
    pool = FakeTTCPool(version="23.4.0.24.05")
    registry.app_config.connection_instance = pool
    registry.adm_config.connection_instance = pool
    with (
        traced_command("OFFLOAD", "2f1b7c1e-0000-4000-8000-000000000040"),
        registry.app_transport_session("GOE", "A1B2C3_sales", isolate_session=True) as conn,
    ):
        assert conn.session_attrs["module"] == "GOE"
        assert conn.session_attrs["action"] == "A1B2C3_sales"
        assert conn.session_attrs["client_identifier"] == "2f1b7c1e-0000-4000-8000-000000000040"
        assert (conn.session_attrs["ecid"] or "").startswith("00-")
    assert pool.evicted == [conn]
    assert pool.released == []
    assert registry.server_version() == "23.4.0.24.05"


def test_app_transport_session_keeps_module_without_observability(settings: OracleConnectionSettings) -> None:
    """Transport sessions set module and action without writing trace attributes when observability is off."""
    runtime.shutdown_observability()
    registry = OracleDatabaseRegistry(settings)
    pool = FakePool()
    registry.app_config.connection_instance = pool
    with registry.app_transport_session("GOE", "A1B2C3_sales") as conn:
        assert conn.module == "GOE"
        assert conn.action == "A1B2C3_sales"
        assert "client_identifier" not in vars(conn)
    assert pool.released == [conn]


def test_app_transport_session_adds_trace_identity(
    settings: OracleConnectionSettings,
    memory_runtime: runtime.ObservabilityRuntime,
) -> None:
    """Transport sessions add client_identifier and econtext_id when observability is enabled, and drop isolated sessions."""
    del memory_runtime
    registry = OracleDatabaseRegistry(settings)
    pool = FakePool()
    registry.app_config.connection_instance = pool
    with (
        traced_command("OFFLOAD", "2f1b7c1e-0000-4000-8000-000000000040"),
        registry.app_transport_session("GOE", "A1B2C3_sales", isolate_session=True) as conn,
    ):
        assert conn.module == "GOE"
        assert conn.action == "A1B2C3_sales"
        assert conn.client_identifier == "2f1b7c1e-0000-4000-8000-000000000040"
        assert conn.econtext_id.startswith("00-")
    assert pool.dropped == [conn]
    assert pool.released == []


def test_proxy_ddl_session_uses_admin_password(
    settings: OracleConnectionSettings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Proxy DDL sessions authenticate as adm_user[proxy_schema] with the admin password."""
    recorded: dict[str, Any] = {}
    proxy_conn = MagicMock()

    def fake_connect(**kwargs: Any) -> MagicMock:
        recorded.update(kwargs)
        return proxy_conn

    monkeypatch.setattr(registry_module.oracledb, "connect", fake_connect)
    registry = OracleDatabaseRegistry(settings)
    with registry.proxy_ddl_session("SH_H", action="AddColumn") as driver:
        assert recorded == {"user": "GOE_ADM[SH_H]", "password": "adm-secret", "dsn": "db:1521/svc"}
        assert driver.connection is proxy_conn
        proxy_conn.cursor.return_value.execute.assert_called_once_with('ALTER SESSION SET TRACEFILE_IDENTIFIER = "GOE"')
    proxy_conn.close.assert_called_once_with()


def test_proxy_ddl_session_with_wallet(monkeypatch: pytest.MonkeyPatch) -> None:
    """Wallet proxy DDL sessions pass externalauth=True and config_dir/wallet_location when configured."""
    recorded: dict[str, Any] = {}
    proxy_conn = MagicMock()

    def fake_connect(**kwargs: Any) -> MagicMock:
        recorded.update(kwargs)
        return proxy_conn

    monkeypatch.setattr(registry_module.oracledb, "connect", fake_connect)
    wallet_settings = OracleConnectionSettings(
        dsn="db:1521/svc",
        transport_dsn="tx:1521/svc",
        use_wallet=True,
        wallet_location="/etc/wallet/cwallet.sso",
    )
    registry = OracleDatabaseRegistry(wallet_settings)
    with registry.proxy_ddl_session("SH_H", action="AddColumn"):
        assert recorded == {
            "user": "[SH_H]",
            "dsn": "db:1521/svc",
            "wallet_location": "/etc/wallet",
            "config_dir": "/etc/wallet",
            "externalauth": True,
        }
    proxy_conn.close.assert_called_once_with()


def test_sync_and_async_client_initialization_tracking_and_aclose_all(
    settings: OracleConnectionSettings,
) -> None:
    """Sync and async client WeakSet tracking stay isolated across close()/aclose(), GC cleanly, and aclose_all resets."""
    registry = OracleDatabaseRegistry(settings)
    sync_pool = FakeTTCPool()
    async_pool = FakeAsyncPool()
    registry.adm_config.connection_instance = sync_pool
    registry.adm_async_config.connection_instance = async_pool

    sync_client = SyncOracleClient()
    async_client = AsyncOracleClient()
    assert weakref.ref(sync_client)() is sync_client
    assert weakref.ref(async_client)() is async_client
    registry._initialized_sync_clients.add(sync_client)
    registry._initialized_async_clients.add(async_client)

    registry.close()
    assert sync_pool.closed is True
    assert async_pool.closed is False
    assert sync_client not in registry._initialized_sync_clients
    assert async_client in registry._initialized_async_clients

    registry._initialized_sync_clients.add(sync_client)
    asyncio.run(registry.aclose())
    assert async_pool.closed is True
    assert sync_client in registry._initialized_sync_clients
    assert async_client not in registry._initialized_async_clients

    del sync_client, async_client
    gc.collect()
    assert len(registry._initialized_sync_clients) == 0
    assert len(registry._initialized_async_clients) == 0

    opts = build_mock_options(FAKE_ORACLE_ENV)
    cached = OracleDatabaseRegistry.for_options(opts)
    cached_sync_pool = FakeTTCPool()
    cached_async_pool = FakeAsyncPool()
    cached.adm_config.connection_instance = cached_sync_pool
    cached.adm_async_config.connection_instance = cached_async_pool

    asyncio.run(OracleDatabaseRegistry.aclose_all())
    assert cached_sync_pool.closed is True
    assert cached_async_pool.closed is True
    assert OracleDatabaseRegistry.for_options(opts) is not cached


def test_native_pool_session_callback_runs_once_per_created_client(settings: OracleConnectionSettings) -> None:
    """Native SyncOraclePool and AsyncOraclePool invoke session_callback once on newly created sessions only."""
    registry = OracleDatabaseRegistry(settings)

    class _NativeSyncPool:
        def __init__(self) -> None:
            self.client = FakeTTCConnection()
            self.client.was_created = True
            self.client.requested_tag = None
            self.client.tag_matched = False
            self.client.connection_tag = None

        def acquire(self, **kwargs: Any) -> FakeTTCConnection:
            del kwargs
            return self.client

        def release(self, client: FakeTTCConnection, **kwargs: Any) -> None:
            del kwargs
            client.was_created = False

        def close(self) -> None:
            pass

    native_adm = _NativeSyncPool()
    registry.adm_config.connection_instance = SyncOraclePool(registry.adm_config.driver_config, native_pool=native_adm)
    with registry.adm_session(action="first"):
        pass
    with registry.adm_session(action="second"):
        pass
    leased = registry.lease("adm", action="third")
    registry.release("adm", leased)
    assert native_adm.client.executed_sql == ['ALTER SESSION SET TRACEFILE_IDENTIFIER = "GOE"']

    native_app = _NativeSyncPool()
    registry.app_config.connection_instance = SyncOraclePool(registry.app_config.driver_config, native_pool=native_app)
    with registry.app_transport_session("GOE", "tx1"):
        pass
    with registry.app_transport_session("GOE", "tx2"):
        pass
    assert native_app.client.executed_sql == ['ALTER SESSION SET TRACEFILE_IDENTIFIER = "GOE"']

    class _AsyncCursor:
        def __init__(self, log: list[str]) -> None:
            self._log = log

        async def execute(self, sql: str) -> None:
            self._log.append(sql)

        async def close(self) -> None:
            pass

    class _AsyncClient:
        def __init__(self) -> None:
            self.executed_sql: list[str] = []
            self.was_created = True
            self.requested_tag = None
            self.tag_matched = False
            self.connection_tag = None
            self.closed = False

        def cursor(self) -> _AsyncCursor:
            return _AsyncCursor(self.executed_sql)

        def set_session_attrs(self, **kwargs: Any) -> None:
            del kwargs

    class _NativeAsyncPool:
        def __init__(self) -> None:
            self.client = _AsyncClient()

        async def acquire(self, **kwargs: Any) -> _AsyncClient:
            del kwargs
            return self.client

        async def release(self, client: _AsyncClient, **kwargs: Any) -> None:
            del kwargs
            client.was_created = False

        async def close(self) -> None:
            pass

    native_async = _NativeAsyncPool()
    registry.adm_async_config.connection_instance = AsyncOraclePool(
        registry.adm_async_config.driver_config, native_pool=native_async
    )

    async def exercise_async() -> None:
        async with registry.adm_async_session(action="a1"):
            pass
        async with registry.adm_async_session(action="a2"):
            pass

    asyncio.run(exercise_async())
    assert native_async.client.executed_sql == ['ALTER SESSION SET TRACEFILE_IDENTIFIER = "GOE"']


def test_connect_user_routes_ttc_and_thick_mode(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """connect_user opens a standalone password-auth TTC client (even on SEPS registries) and oracledb in Thick mode."""
    connected_kwargs: list[dict[str, Any]] = []
    created_ttc = FakeTTCConnection()
    created_ttc.connect = MagicMock()

    def fake_ttc_client(**kwargs: Any) -> FakeTTCConnection:
        connected_kwargs.append(kwargs)
        return created_ttc

    monkeypatch.setattr(registry_module, "SyncOracleClient", fake_ttc_client)
    seps_settings = OracleConnectionSettings(
        dsn="db:1521/svc",
        transport_dsn="tx:1521/svc",
        use_wallet=True,
        wallet_location=str(tmp_path),
        thick_mode=False,
    )
    seps_reg = OracleDatabaseRegistry(seps_settings)
    client = seps_reg.connect_user("TEST_USR", "test-pw", action="CreateTest")
    assert client is created_ttc
    assert connected_kwargs[0]["user"] == "TEST_USR"
    assert connected_kwargs[0]["password"] == "test-pw"
    assert connected_kwargs[0]["auth_mode"] == "password"
    assert connected_kwargs[0]["externalauth"] is False
    created_ttc.connect.assert_called_once_with()
    assert created_ttc.session_attrs["module"] == "GOE"
    assert created_ttc.session_attrs["action"] == "CreateTest"

    thick_recorded: dict[str, Any] = {}
    thick_conn = MagicMock()

    def fake_ora_connect(**kwargs: Any) -> MagicMock:
        thick_recorded.update(kwargs)
        return thick_conn

    monkeypatch.setattr(registry_module.oracledb, "connect", fake_ora_connect)
    monkeypatch.setattr(registry_module.oracledb, "is_thin_mode", lambda: False)
    thick_settings = OracleConnectionSettings(
        dsn="db:1521/svc",
        transport_dsn="tx:1521/svc",
        wallet_location="/etc/wallet",
        thick_mode=True,
    )
    thick_reg = OracleDatabaseRegistry(thick_settings)
    conn = thick_reg.connect_user("TEST_USR", "test-pw", action="ThickTest")
    assert conn is thick_conn
    assert thick_recorded == {
        "user": "TEST_USR",
        "password": "test-pw",
        "dsn": "db:1521/svc",
        "wallet_location": "/etc/wallet",
        "config_dir": "/etc/wallet",
    }
    assert thick_conn.module == "GOE"
    assert thick_conn.action == "ThickTest"


def test_server_version_is_cached(settings: OracleConnectionSettings) -> None:
    """server_version acquires a pooled connection once and caches the version string."""
    registry = OracleDatabaseRegistry(settings)
    pool = FakePool(version="19.3.0.0.0")
    registry.adm_config.connection_instance = pool
    assert registry.server_version() == "19.3.0.0.0"
    assert registry.server_version() == "19.3.0.0.0"
    assert len(pool.acquired) == 1
    assert len(pool.released) == 1


def test_for_options_returns_one_registry_per_settings() -> None:
    """for_options caches one registry per connection settings until close_all is called."""
    opts = build_mock_options(FAKE_ORACLE_ENV)
    first = OracleDatabaseRegistry.for_options(opts)
    second = OracleDatabaseRegistry.for_options(opts)
    assert first is second
    OracleDatabaseRegistry.close_all()
    third = OracleDatabaseRegistry.for_options(opts)
    assert third is not first


def test_adm_async_session_scopes_module_and_action(settings: OracleConnectionSettings) -> None:
    """adm_async_session defaults action to 'adm', accepts explicit actions, and yields an OracleAsyncDriver."""
    registry = OracleDatabaseRegistry(settings)
    registry.adm_async_config.connection_instance = FakeAsyncPool()

    async def exercise() -> tuple[dict[str, str], dict[str, str], str]:
        async with registry.adm_async_session() as default_driver:
            default_ctx = SQLCommenterContext.get()
            assert type(default_driver).__name__ == "OracleAsyncDriver"
        async with registry.adm_async_session(action="get_schema_tables") as driver:
            return default_ctx, SQLCommenterContext.get(), type(driver).__name__

    default_ctx, ctx, driver_type = asyncio.run(exercise())
    assert default_ctx == {"module": "GOE", "action": "adm"}
    assert ctx == {"module": "GOE", "action": "get_schema_tables"}
    assert driver_type == "OracleAsyncDriver"


def test_adm_async_config_rejects_thick_mode() -> None:
    """adm_async_config raises OracleRegistryError when Thick mode is enabled."""
    thick_settings = OracleConnectionSettings(dsn="db:1521/svc", transport_dsn="tx:1521/svc", thick_mode=True)
    registry = OracleDatabaseRegistry(thick_settings)
    with pytest.raises(OracleRegistryError, match="Thin mode"):
        _ = registry.adm_async_config
