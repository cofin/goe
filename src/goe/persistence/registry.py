# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Pooled SQLSpec Oracle configurations for the GOE admin, application, and Listener roles.

``OracleDatabaseRegistry`` defaults its synchronous ``adm`` and ``app`` pools plus its asynchronous ``adm`` Listener
pool to ``vertebra.extensions.sqlspec.adapters.oracle`` over pure-Rust TTC, falling back to
``sqlspec.adapters.oracledb`` when ``thick_mode=True`` or when opening ``[proxy_schema]`` DDL sessions via
``connect_proxy``. Drivers are built with their pool's ``statement_config`` and ``driver_features`` so every driver of
a pool shares one SQLSpec ``StatementCacheHolder`` and one observability runtime.
"""

import inspect
import threading
import weakref
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Any, ClassVar, Final, Literal, cast

import msgspec
import oracledb
from sqlspec.adapters.oracledb import (
    OracleAsyncConfig as OracledbAsyncConfig,
)
from sqlspec.adapters.oracledb import (
    OracleAsyncDriver as OracledbAsyncDriver,
)
from sqlspec.adapters.oracledb import (
    OracleSyncConfig as OracledbSyncConfig,
)
from sqlspec.adapters.oracledb import (
    OracleSyncDriver as OracledbSyncDriver,
)
from sqlspec.adapters.oracledb.core import apply_oracle_session_trace_attributes
from sqlspec.core.sqlcommenter import SQLCommenterContext
from vertebra._oracle import AsyncOracleClient, SyncOracleClient
from vertebra.db.adapters.oracle import (
    AsyncOraclePool,
    SyncOraclePool,
)
from vertebra.db.adapters.oracle import (
    OracleDriverFeatures as NativeOracleDriverFeatures,
)
from vertebra.db.adapters.oracle import (
    SyncOracleDriver as NativeSyncOracleDriver,
)
from vertebra.extensions.sqlspec.adapters.oracle import (
    OracleAsyncConfig,
    OracleAsyncDriver,
    OraclePoolParams,
    OracleSyncConfig,
    OracleSyncDriver,
)

from goe.exceptions import GOEError
from goe.observability.context import get_current_trace_context
from goe.observability.db import build_db_observability_config
from goe.observability.runtime import get_observability_runtime
from goe.offload.frontend_api import FRONTEND_TRACE_ID, FRONTEND_TRACE_MODULE
from goe.typing import FrozenBaseStruct

__all__ = (
    "ADM_DRIVER_FEATURES",
    "APP_DRIVER_FEATURES",
    "POOL_MAX_SESSIONS",
    "POOL_PING_INTERVAL_SECONDS",
    "TRACEFILE_IDENTIFIER_SQL",
    "OracleConnectionSettings",
    "OracleDatabaseRegistry",
    "OracleRegistryError",
    "OracleRole",
)

type OracleRole = Literal["adm", "app"]
type AnyOracleSyncConfig = OracleSyncConfig | OracledbSyncConfig
type AnyOracleAsyncConfig = OracleAsyncConfig | OracledbAsyncConfig
type AnyOracleSyncDriver = OracleSyncDriver | OracledbSyncDriver
type AnyOracleAsyncDriver = OracleAsyncDriver | OracledbAsyncDriver

POOL_MAX_SESSIONS: Final = 8
POOL_PING_INTERVAL_SECONDS: Final = 60
TRACEFILE_IDENTIFIER_SQL: Final = f'ALTER SESSION SET TRACEFILE_IDENTIFIER = "{FRONTEND_TRACE_ID}"'
_SERVER_VERSION_SQL: Final = "SELECT version FROM v$instance"
_WALLET_FILE_SUFFIXES: Final[frozenset[str]] = frozenset({".pem", ".sso"})
ADM_DRIVER_FEATURES: Final[dict[str, Any]] = {
    "enable_session_tracing": True,
    "enable_lowercase_column_names": True,
    "enable_uuid_binary": False,
    "fetch_lobs": False,
}
APP_DRIVER_FEATURES: Final[dict[str, Any]] = {
    "enable_lowercase_column_names": True,
    "enable_uuid_binary": False,
    "fetch_lobs": False,
}


class OracleRegistryError(GOEError):
    """Raised when a registry session cannot be provided for the configured connection mode."""


class OracleConnectionSettings(FrozenBaseStruct, frozen=True, kw_only=True):
    """Oracle connection inputs for one deployment; hashable process cache key."""

    dsn: str
    transport_dsn: str
    adm_user: str | None = None
    adm_password: str | None = None
    app_user: str | None = None
    app_password: str | None = None
    use_wallet: bool = False
    wallet_location: str | None = None
    thick_mode: bool = False

    def __repr__(self) -> str:
        """Return a representation without passwords."""
        return (
            f"OracleConnectionSettings(dsn={self.dsn!r}, transport_dsn={self.transport_dsn!r}, "
            f"adm_user={self.adm_user!r}, app_user={self.app_user!r}, use_wallet={self.use_wallet!r}, "
            f"wallet_location={self.wallet_location!r}, thick_mode={self.thick_mode!r})"
        )

    @classmethod
    def from_options(cls, connection_options: Any) -> "OracleConnectionSettings":
        """Build settings from the GOE settings object (``rdbms_dsn``, ``ora_adm_*``, ``rdbms_app_*``, wallet, Thick)."""
        raw_wallet_location = getattr(connection_options, "oracle_wallet_location", None)
        wallet_location = str(raw_wallet_location) if raw_wallet_location else None
        return cls(
            dsn=connection_options.rdbms_dsn,
            transport_dsn=connection_options.offload_transport_dsn or connection_options.rdbms_dsn,
            adm_user=connection_options.ora_adm_user,
            adm_password=connection_options.ora_adm_pass,
            app_user=connection_options.rdbms_app_user,
            app_password=connection_options.rdbms_app_pass,
            use_wallet=bool(connection_options.use_oracle_wallet),
            wallet_location=wallet_location,
            thick_mode=bool(connection_options.oracledb_thick_mode),
        )


class OracleDatabaseRegistry:
    """Process-cached SQLSpec connection pool registry for Oracle admin, application, and Listener roles."""

    _instances: ClassVar[dict[OracleConnectionSettings, "OracleDatabaseRegistry"]] = {}
    _instances_lock: ClassVar[threading.Lock] = threading.Lock()

    def __init__(self, settings: OracleConnectionSettings) -> None:
        """Initialize role pool configurations without opening database connections."""
        self._settings = settings
        self._observability_config = build_db_observability_config()
        self._adm_config: AnyOracleSyncConfig = self._sync_config("adm")
        self._app_config: AnyOracleSyncConfig = self._sync_config("app")
        self._adm_async_config: AnyOracleAsyncConfig | None = None
        self._server_version: str | None = None
        self._initialized_sync_clients: weakref.WeakSet[Any] = weakref.WeakSet()
        self._initialized_sync_native: set[Any] = set()
        self._initialized_async_clients: weakref.WeakSet[Any] = weakref.WeakSet()
        self._initialized_async_native: set[Any] = set()
        self._lock = threading.Lock()

    @property
    def settings(self) -> OracleConnectionSettings:
        """Return the immutable connection settings for this registry."""
        return self._settings

    @property
    def adm_config(self) -> AnyOracleSyncConfig:
        """Return the synchronous pool configuration for the admin/repository role."""
        return self._adm_config

    @property
    def app_config(self) -> AnyOracleSyncConfig:
        """Return the synchronous pool configuration for the application/transport role."""
        return self._app_config

    @property
    def adm_async_config(self) -> AnyOracleAsyncConfig:
        """Return the lazily constructed Thin/TTC or SEPS-wallet async pool configuration for Listener reads."""
        if self._settings.thick_mode:
            raise OracleRegistryError("Listener async Oracle sessions require Thin mode (thick_mode=False)")
        if self._adm_async_config is None:
            with self._lock:
                if self._adm_async_config is None:
                    if self._uses_seps_wallet("adm"):
                        self._adm_async_config = OracledbAsyncConfig(
                            connection_config=cast("Any", self._async_pool_parameters()),
                            driver_features=dict(ADM_DRIVER_FEATURES),
                            observability_config=self._observability_config,
                        )
                    else:
                        config = OracleAsyncConfig(
                            connection_config=self._async_pool_parameters(),
                            driver_features=dict(ADM_DRIVER_FEATURES),
                            observability_config=self._observability_config,
                            share_pool=False,
                        )
                        self._configure_ttc_driver_config(
                            config,
                            dsn=self._settings.dsn,
                            user=self._settings.adm_user,
                            features=ADM_DRIVER_FEATURES,
                        )
                        self._adm_async_config = config
        return self._adm_async_config

    @classmethod
    def for_options(cls, connection_options: Any) -> "OracleDatabaseRegistry":
        """Return the cached registry for ``connection_options``, creating it on first use."""
        settings = OracleConnectionSettings.from_options(connection_options)
        with cls._instances_lock:
            registry = cls._instances.get(settings)
            if registry is None:
                registry = cls(settings)
                cls._instances[settings] = registry
            return registry

    @classmethod
    def close_all(cls) -> None:
        """Close and evict all cached registries."""
        with cls._instances_lock:
            registries = list(cls._instances.values())
            cls._instances.clear()
        for registry in registries:
            registry.close()

    @classmethod
    async def aclose_all(cls) -> None:
        """Close asynchronous and synchronous pools and evict all cached registries."""
        with cls._instances_lock:
            registries = list(cls._instances.values())
            cls._instances.clear()
        for registry in registries:
            await registry.aclose()
            registry.close()

    @staticmethod
    def initialize_session(connection: Any, requested_tag: str | None = None) -> None:
        """Configure a newly created physical connection in the synchronous pool."""
        del requested_tag
        cursor = connection.cursor()
        try:
            cursor.execute(TRACEFILE_IDENTIFIER_SQL)
        finally:
            cursor.close()

    @staticmethod
    async def initialize_async_session(connection: Any, requested_tag: str | None = None) -> None:
        """Configure a newly created physical connection in the asynchronous pool."""
        del requested_tag
        cursor = connection.cursor()
        try:
            await cursor.execute(TRACEFILE_IDENTIFIER_SQL)
        finally:
            close_result = cursor.close()
            if inspect.isawaitable(close_result):
                await close_result

    def driver_for(self, connection: Any, role: OracleRole = "adm") -> AnyOracleSyncDriver:
        """Build a SQLSpec synchronous driver sharing the role pool's statement cache and observability runtime."""
        config = self._config(role)
        driver: AnyOracleSyncDriver
        if isinstance(connection, SyncOracleClient) and isinstance(config, OracleSyncConfig):
            native = NativeSyncOracleDriver(config.driver_config, client=connection)
            driver = OracleSyncDriver(
                connection=native,
                statement_config=config.statement_config,
                driver_features=config.driver_features,
            )
        elif isinstance(connection, NativeSyncOracleDriver):
            driver = OracleSyncDriver(
                connection=connection,
                statement_config=config.statement_config,
                driver_features=config.driver_features,
            )
        else:
            driver = OracledbSyncDriver(
                connection=connection,
                statement_config=config.statement_config,
                driver_features=config.driver_features,
            )
        driver.attach_observability(config.get_observability_runtime())
        return driver

    @contextmanager
    def adm_session(self, *, action: str = "adm") -> Iterator[AnyOracleSyncDriver]:
        """Yield a pooled synchronous admin driver scoped to ``action``."""
        self._ensure_sync_pool("adm")
        with (
            SQLCommenterContext.scope({"module": FRONTEND_TRACE_MODULE, "action": action}),
            self._adm_config.provide_session() as driver,
        ):
            self._ensure_connection_initialized(driver.connection)
            self._apply_trace_attributes(driver.connection, module=FRONTEND_TRACE_MODULE, action=action)
            yield driver

    @asynccontextmanager
    async def adm_async_session(self, *, action: str = "adm") -> AsyncIterator[AnyOracleAsyncDriver]:
        """Yield a pooled asynchronous admin driver scoped to ``action``."""
        config = self.adm_async_config
        await self._ensure_async_pool(config)
        with SQLCommenterContext.scope({"module": FRONTEND_TRACE_MODULE, "action": action}):
            async with config.provide_session() as driver:
                await self._ensure_async_connection_initialized(driver.connection)
                self._apply_trace_attributes(driver.connection, module=FRONTEND_TRACE_MODULE, action=action)
                yield driver

    def lease(self, role: OracleRole, *, action: str) -> Any:
        """Acquire a connection from the role pool and tag its session trace attributes."""
        pool = self._ensure_sync_pool(role)
        connection = pool.acquire()
        self._ensure_connection_initialized(connection)
        self._apply_trace_attributes(connection, module=FRONTEND_TRACE_MODULE, action=action)
        return connection

    def release(self, role: OracleRole, connection: Any, *, discard: bool = False) -> None:
        """Return a leased connection to the role pool, or drop/evict it when ``discard`` is True."""
        pool = self._ensure_sync_pool(role)
        if discard:
            self._forget_sync_client(connection)
        self._release_to_pool(pool, connection, discard=discard)

    @contextmanager
    def app_transport_session(self, module: str, action: str, *, isolate_session: bool = False) -> Iterator[Any]:
        """Acquire a transport connection, apply module/action and trace identity, and release or drop on exit."""
        pool = self._ensure_sync_pool("app")
        connection = pool.acquire()
        try:
            self._ensure_connection_initialized(connection)
            self._apply_trace_attributes(connection, module=module, action=action)
            yield connection
        finally:
            if isolate_session:
                self._forget_sync_client(connection)
            self._release_to_pool(pool, connection, discard=isolate_session)

    def connect_proxy(self, proxy_schema: str, *, action: str) -> Any:
        """Open a standalone proxy connection for ``proxy_schema`` using admin credentials or Wallet."""
        self._ensure_client_mode()
        connect_kwargs: dict[str, Any] = {"dsn": self._settings.dsn}
        wallet_location = self._resolved_wallet_location()
        if wallet_location is not None:
            connect_kwargs["wallet_location"] = wallet_location
            connect_kwargs["config_dir"] = wallet_location
        if self._settings.use_wallet:
            connect_kwargs["externalauth"] = True
            connection = oracledb.connect(user=f"[{proxy_schema}]", **connect_kwargs)
        else:
            connection = oracledb.connect(
                user=f"{self._settings.adm_user}[{proxy_schema}]",
                password=self._settings.adm_password,
                **connect_kwargs,
            )
        self.initialize_session(connection)
        self._apply_trace_attributes(connection, module=FRONTEND_TRACE_MODULE, action=action)
        return connection

    def connect_user(self, user: str, password: str, *, action: str) -> Any:
        """Open a standalone connection for explicit ``user`` and ``password`` using TTC or oracledb Thick mode."""
        if self._settings.thick_mode:
            self._ensure_client_mode()
            connect_kwargs: dict[str, Any] = {"dsn": self._settings.dsn}
            wallet_location = self._resolved_wallet_location()
            if wallet_location is not None:
                connect_kwargs["wallet_location"] = wallet_location
                connect_kwargs["config_dir"] = wallet_location
            connection = oracledb.connect(user=user, password=password, **connect_kwargs)
            self.initialize_session(connection)
            self._apply_trace_attributes(connection, module=FRONTEND_TRACE_MODULE, action=action)
            return connection
        if isinstance(self._adm_config, OracleSyncConfig):
            driver_cfg = msgspec.structs.replace(self._adm_config.driver_config, user=user, password=password)
        else:
            params: OraclePoolParams = {"dsn": self._settings.dsn, "user": user, "password": password}
            wallet_location = self._resolved_wallet_location()
            if wallet_location is not None:
                params["wallet_location"] = wallet_location
            temp_config = OracleSyncConfig(
                connection_config=params,
                driver_features=dict(ADM_DRIVER_FEATURES),
                observability_config=self._observability_config,
                share_pool=False,
            )
            self._configure_ttc_driver_config(
                temp_config,
                dsn=self._settings.dsn,
                user=user,
                features=ADM_DRIVER_FEATURES,
            )
            driver_cfg = temp_config.driver_config
        client = SyncOracleClient(**driver_cfg.to_client_kwargs())
        client.connect()
        self.initialize_session(client)
        self._apply_trace_attributes(client, module=FRONTEND_TRACE_MODULE, action=action)
        return client

    @contextmanager
    def proxy_ddl_session(self, proxy_schema: str, *, action: str) -> Iterator[AnyOracleSyncDriver]:
        """Yield a standalone proxy driver for ``proxy_schema`` and close the connection on exit."""
        connection = self.connect_proxy(proxy_schema, action=action)
        try:
            with SQLCommenterContext.scope({"module": FRONTEND_TRACE_MODULE, "action": action}):
                yield self.driver_for(connection)
        finally:
            connection.close()

    def server_version(self) -> str:
        """Return the Oracle database server version string, cached once per registry."""
        if self._server_version is None:
            with self._lock:
                if self._server_version is None:
                    pool = self._ensure_sync_pool("adm")
                    connection = pool.acquire()
                    try:
                        self._server_version = self._read_connection_version(connection)
                    finally:
                        self._release_to_pool(pool, connection, discard=False)
        return self._server_version

    def close(self) -> None:
        """Close any initialized synchronous connection pools."""
        for config in (self._adm_config, self._app_config):
            if config.connection_instance is not None:
                config.close_pool()
        with self._lock:
            self._initialized_sync_clients.clear()
            self._initialized_sync_native.clear()

    async def aclose(self) -> None:
        """Close the asynchronous connection pool when initialized."""
        if self._adm_async_config is not None and self._adm_async_config.connection_instance is not None:
            await self._adm_async_config.close_pool()
        with self._lock:
            self._initialized_async_clients.clear()
            self._initialized_async_native.clear()

    def _config(self, role: OracleRole) -> AnyOracleSyncConfig:
        """Return the synchronous pool configuration for ``role``."""
        return self._adm_config if role == "adm" else self._app_config

    def _uses_seps_wallet(self, role: OracleRole) -> bool:
        """Return True when wallet mode omits explicit user/password credentials (SEPS external auth)."""
        if not self._settings.use_wallet:
            return False
        if role == "adm":
            return not (self._settings.adm_user and self._settings.adm_password)
        return not (self._settings.app_user and self._settings.app_password)

    def _sync_config(self, role: OracleRole) -> AnyOracleSyncConfig:
        """Build the synchronous pool configuration for ``role``."""
        features = ADM_DRIVER_FEATURES if role == "adm" else APP_DRIVER_FEATURES
        params = self._pool_parameters(role)
        if self._settings.thick_mode or self._uses_seps_wallet(role):
            return OracledbSyncConfig(
                connection_config=cast("Any", params),
                driver_features=dict(features),
                observability_config=self._observability_config,
            )
        config = OracleSyncConfig(
            connection_config=params,
            driver_features=dict(features),
            observability_config=self._observability_config,
            share_pool=False,
        )
        dsn = self._settings.dsn if role == "adm" else self._settings.transport_dsn
        user = self._settings.adm_user if role == "adm" else self._settings.app_user
        self._configure_ttc_driver_config(config, dsn=dsn, user=user, features=features)
        return config

    def _configure_ttc_driver_config(
        self,
        config: OracleSyncConfig | OracleAsyncConfig,
        *,
        dsn: str,
        user: str | None,
        features: dict[str, Any],
    ) -> None:
        """Synchronize wallet, TNS alias, and codec flags onto ``config.driver_config``."""
        native_features = NativeOracleDriverFeatures(
            enable_lowercase_column_names=bool(features.get("enable_lowercase_column_names", True)),
            enable_uuid_binary=bool(features.get("enable_uuid_binary", False)),
            fetch_lobs=bool(features.get("fetch_lobs", False)),
            enable_session_tracing=bool(features.get("enable_session_tracing", False)),
        )
        updates: dict[str, Any] = {"driver_features": native_features}
        if self._settings.use_wallet and not user:
            updates["user"] = ""
            updates["password"] = ""
        wallet_location = self._resolved_wallet_location()
        if wallet_location is not None and self._is_tns_alias(dsn):
            updates["tns_alias"] = dsn
        config.driver_config = msgspec.structs.replace(config.driver_config, **updates)

    def _pool_parameters(self, role: OracleRole) -> OraclePoolParams:
        """Return typed pool parameters for ``role``."""
        settings = self._settings
        if role == "adm":
            user, password, dsn = settings.adm_user, settings.adm_password, settings.dsn
        else:
            user, password, dsn = settings.app_user, settings.app_password, settings.transport_dsn
        parameters: OraclePoolParams = {
            "dsn": dsn,
            "min": 0,
            "max": POOL_MAX_SESSIONS,
            "increment": 1,
            "getmode": oracledb.POOL_GETMODE_FORCEGET,
            "ping_interval": POOL_PING_INTERVAL_SECONDS,
            "session_callback": OracleDatabaseRegistry.initialize_session,
        }
        if settings.thick_mode:
            parameters["thick_mode"] = True
        wallet_location = self._resolved_wallet_location()
        if wallet_location is not None:
            parameters["wallet_location"] = wallet_location
            parameters["config_dir"] = wallet_location
        if settings.use_wallet:
            if not (user and password):
                parameters["externalauth"] = True
                parameters["homogeneous"] = False
            if user:
                parameters["user"] = user
            if password:
                parameters["password"] = password
        else:
            if user is not None:
                parameters["user"] = user
            if password is not None:
                parameters["password"] = password
        return parameters

    def _async_pool_parameters(self) -> OraclePoolParams:
        """Return Thin/TTC async pool parameters for the admin role."""
        parameters = cast("OraclePoolParams", dict(self._pool_parameters("adm")))
        parameters.pop("thick_mode", None)
        parameters["session_callback"] = OracleDatabaseRegistry.initialize_async_session
        return parameters

    def _resolved_wallet_location(self) -> str | None:
        """Return normalized wallet path, mapping ``ewallet.pem`` / ``cwallet.sso`` files to their directory."""
        raw = self._settings.wallet_location
        if not raw:
            return None
        path = Path(raw)
        if path.suffix.lower() in _WALLET_FILE_SUFFIXES:
            return str(path.parent)
        return raw

    @staticmethod
    def _is_tns_alias(dsn: str) -> bool:
        """Return True when ``dsn`` is a bare TNS service alias rather than EZConnect or a descriptor."""
        stripped = dsn.strip()
        return bool(stripped) and not stripped.startswith("(") and ":" not in stripped and "/" not in stripped

    def _ensure_sync_pool(self, role: OracleRole) -> Any:
        """Return the active synchronous pool for ``role``, lazily creating ``SyncOraclePool`` in TTC mode."""
        config = self._config(role)
        if config.connection_instance is not None:
            return config.connection_instance
        if isinstance(config, OracledbSyncConfig):
            return config.provide_pool()
        with self._lock:
            if config.connection_instance is None:
                config.connection_instance = SyncOraclePool(config.driver_config)
            return config.connection_instance

    async def _ensure_async_pool(self, config: AnyOracleAsyncConfig) -> Any:
        """Return the active asynchronous pool for ``config``, lazily creating it in TTC or oracledb mode."""
        if config.connection_instance is not None:
            return config.connection_instance
        if isinstance(config, OracledbAsyncConfig):
            return await config.provide_pool()
        with self._lock:
            if config.connection_instance is None:
                config.connection_instance = AsyncOraclePool(config.driver_config)
            return config.connection_instance

    def _ensure_connection_initialized(self, connection: Any) -> None:
        """Execute ``TRACEFILE_IDENTIFIER_SQL`` once per newly created native TTC synchronous client."""
        raw_client = getattr(connection, "client", connection)
        if not isinstance(raw_client, SyncOracleClient):
            return
        with self._lock:
            if self._is_client_tracked(raw_client, self._initialized_sync_clients, self._initialized_sync_native):
                return
        self.initialize_session(raw_client)
        with self._lock:
            self._track_client(raw_client, self._initialized_sync_clients, self._initialized_sync_native)

    async def _ensure_async_connection_initialized(self, connection: Any) -> None:
        """Execute ``TRACEFILE_IDENTIFIER_SQL`` once per newly created native TTC asynchronous client."""
        raw_client = getattr(connection, "client", connection)
        if not isinstance(raw_client, AsyncOracleClient):
            return
        with self._lock:
            if self._is_client_tracked(raw_client, self._initialized_async_clients, self._initialized_async_native):
                return
        await self.initialize_async_session(raw_client)
        with self._lock:
            self._track_client(raw_client, self._initialized_async_clients, self._initialized_async_native)

    def _forget_sync_client(self, connection: Any) -> None:
        """Remove a discarded synchronous client from initialization tracking under ``self._lock``."""
        raw_client = getattr(connection, "client", connection)
        with self._lock:
            try:
                self._initialized_sync_clients.discard(raw_client)
            except TypeError:
                pass
            self._initialized_sync_native.discard(raw_client)

    @staticmethod
    def _is_client_tracked(raw_client: Any, weak_clients: weakref.WeakSet[Any], native_clients: set[Any]) -> bool:
        """Check whether ``raw_client`` is tracked as initialized, pruning closed native clients."""
        closed_clients = [client for client in native_clients if getattr(client, "closed", False)]
        for closed_client in closed_clients:
            native_clients.discard(closed_client)
        try:
            if raw_client in weak_clients:
                return True
        except TypeError:
            pass
        return raw_client in native_clients

    @staticmethod
    def _track_client(raw_client: Any, weak_clients: weakref.WeakSet[Any], native_clients: set[Any]) -> None:
        """Record ``raw_client`` in ``weak_clients`` when weakrefable, falling back to ``native_clients``."""
        try:
            weak_clients.add(raw_client)
        except TypeError:
            native_clients.add(raw_client)

    def _ensure_client_mode(self) -> None:
        """Initialize python-oracledb Thick mode on demand when configured."""
        if self._settings.thick_mode and oracledb.is_thin_mode():
            oracledb.init_oracle_client()

    @staticmethod
    def _release_to_pool(pool: Any, connection: Any, *, discard: bool) -> None:
        """Release ``connection`` back to ``pool``, or drop/evict it when ``discard`` is True."""
        if not discard:
            pool.release(connection)
            return
        drop_fn = getattr(pool, "drop", None)
        if callable(drop_fn):
            drop_fn(connection)
            return
        evict_fn = getattr(pool, "evict", None)
        if callable(evict_fn):
            evict_fn(connection)
            return
        pool.release(connection, discard=True)

    @staticmethod
    def _read_connection_version(connection: Any) -> str:
        """Read the Oracle server version from ``connection.version`` or ``v$instance``."""
        version = getattr(connection, "version", None)
        if version is not None:
            return str(version)
        fetch_value = getattr(connection, "fetch_value", None)
        if callable(fetch_value):
            return str(fetch_value(_SERVER_VERSION_SQL))
        cursor = connection.cursor()
        try:
            cursor.execute(_SERVER_VERSION_SQL)
            row = cursor.fetchone()
            return str(row[0]) if row else ""
        finally:
            cursor.close()

    @staticmethod
    def _has_session_attrs_method(connection: Any) -> bool:
        """Return True when ``connection`` implements TTC piggybacked ``set_session_attrs``."""
        return callable(getattr(type(connection), "set_session_attrs", None)) or "set_session_attrs" in getattr(
            connection, "__dict__", {}
        )

    @staticmethod
    def _apply_trace_attributes(connection: Any, *, module: str, action: str) -> None:
        """Set MODULE and ACTION, plus CLIENT_IDENTIFIER and ECID when observability is enabled."""
        if OracleDatabaseRegistry._has_session_attrs_method(connection):
            if not get_observability_runtime().enabled:
                connection.set_session_attrs(module=module, action=action)
                return
            snapshot = get_current_trace_context()
            connection.set_session_attrs(
                module=module,
                action=action,
                client_identifier=snapshot.execution_id or "",
                ecid=snapshot.traceparent or "",
            )
            return
        if not get_observability_runtime().enabled:
            connection.module = module
            connection.action = action
            return
        snapshot = get_current_trace_context()
        apply_oracle_session_trace_attributes(
            connection,
            module=module,
            action=action,
            client_identifier=snapshot.execution_id or "",
            econtext_id=snapshot.traceparent or "",
        )
