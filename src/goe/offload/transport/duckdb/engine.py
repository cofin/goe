# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""DuckDB 2.0 session engine over vertebra._duckdb with httpfs secrets and community oracle extension."""

import inspect
import re
import threading
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import Any, Literal

from packaging.version import Version
from vertebra._duckdb import SyncDuckDBClient, SyncDuckDBCursor
from vertebra.db import DatabaseError as DuckDBClientError
from vertebra.db.adapters.duckdb import DuckDBConfig, DuckDBCore, DuckDBSecretConfig
from vertebra.storage import SyncGcsBearerSecretProvider

from goe.offload.schema.column_spec import (
    PARQUET_TYPE_BINARY,
    PARQUET_TYPE_BOOLEAN,
    PARQUET_TYPE_DOUBLE,
    PARQUET_TYPE_FLOAT,
    PARQUET_TYPE_INT32,
    PARQUET_TYPE_INT64,
    PARQUET_TYPE_STRING,
    ColumnSpec,
)
from goe.offload.transport.duckdb_constants import (
    DUCKDB_AZURE_SECRET_NAME,
    DUCKDB_GCS_SECRET_NAME,
    DUCKDB_ORACLE_ATTACH_ALIAS,
    DUCKDB_ORACLE_SECRET_NAME,
    DUCKDB_S3_SECRET_NAME,
    MIN_SUPPORTED_DUCKDB_VERSION,
)
from goe.platform import CgroupQuota
from goe.typing import FrozenBaseStruct

__all__ = [
    "DEFAULT_ORACLE_PORT",
    "DUCKDB_PARQUET_CAST_TYPES",
    "EZCONNECT_DSN_RE",
    "CloudStorageSecretSpec",
    "DuckDBClientError",
    "DuckDBEngine",
    "DuckDBSessionConfig",
    "OracleEzConnect",
    "attach_oracle",
    "build_cast_projection",
    "duckdb_engine_version",
    "load_oracle_extension",
    "parse_ezconnect_dsn",
    "sql_string_literal",
    "verify_batch_scn_invariant",
    "verify_duckdb_version",
]

DEFAULT_ORACLE_PORT = 1521
EZCONNECT_DSN_RE = re.compile(
    r"^(?://)?(?P<host>[A-Za-z0-9_.\-]+)(?::(?P<port>\d+))?/(?P<service>[A-Za-z0-9_.$\x23\-]+)$"
)
_MEMORY_LIMIT_RE = re.compile(r"^\s*(?P<amount>\d+(?:\.\d+)?)\s*(?P<unit>[A-Za-z]*)\s*$")
_MEMORY_UNIT_MULTIPLIERS: dict[str, int] = {
    "": 1,
    "b": 1,
    "kb": 1_000,
    "k": 1024,
    "kib": 1024,
    "mb": 1_000_000,
    "m": 1024**2,
    "mib": 1024**2,
    "gb": 1_000_000_000,
    "g": 1024**3,
    "gib": 1024**3,
    "tb": 1_000_000_000_000,
    "t": 1024**4,
    "tib": 1024**4,
}
DUCKDB_PARQUET_CAST_TYPES: dict[str, str] = {
    PARQUET_TYPE_STRING: "VARCHAR",
    PARQUET_TYPE_BINARY: "BLOB",
    PARQUET_TYPE_INT32: "INTEGER",
    PARQUET_TYPE_INT64: "BIGINT",
    PARQUET_TYPE_FLOAT: "FLOAT",
    PARQUET_TYPE_DOUBLE: "DOUBLE",
    PARQUET_TYPE_BOOLEAN: "BOOLEAN",
}
_EXTENSION_INSTALL_LOCK = threading.Lock()
_VERSION_PROBE_LOCK = threading.Lock()
_CACHED_DUCKDB_VERSION: str | None = None


class OracleEzConnect(FrozenBaseStruct, frozen=True, kw_only=True):
    """Host, port, and service parsed from an Oracle EZConnect DSN."""

    host: str
    port: int = DEFAULT_ORACLE_PORT
    service: str


class CloudStorageSecretSpec(FrozenBaseStruct, frozen=True, kw_only=True, gc=True):
    """Cloud object store credential specification for DuckDB core httpfs secrets."""

    scheme: Literal["gs", "s3", "s3a", "az", "abfs", "abfss", "wasb", "wasbs"]
    bearer_token: str | None = None
    secret_provider: SyncGcsBearerSecretProvider | None = None
    key_id: str | None = None
    secret: str | None = None
    session_token: str | None = None
    region: str | None = None
    connection_string: str | None = None
    account_name: str | None = None

    def to_secret_config(self) -> DuckDBSecretConfig:
        """Build a DuckDBSecretConfig for the configured cloud storage scheme."""
        if self.scheme == "gs":
            if self.secret_provider is None and not self.bearer_token:
                raise ValueError("GCS secret requires bearer_token or secret_provider")
            gcs_values: dict[str, Any] = {"bearer_token": self.bearer_token} if self.bearer_token else {}
            return DuckDBSecretConfig(
                name=DUCKDB_GCS_SECRET_NAME,
                secret_type="gcs",
                value=gcs_values,
                value_provider=self.secret_provider,
                persistent=False,
                replace=True,
            )
        if self.scheme in ("s3", "s3a"):
            s3_values: dict[str, Any] = {}
            if self.key_id:
                s3_values["key_id"] = self.key_id
            if self.secret:
                s3_values["secret"] = self.secret
            if self.session_token:
                s3_values["session_token"] = self.session_token
            if self.region:
                s3_values["region"] = self.region
            return DuckDBSecretConfig(
                name=DUCKDB_S3_SECRET_NAME,
                secret_type="s3",
                value=s3_values,
                persistent=False,
                replace=True,
            )
        if self.scheme in ("az", "abfs", "abfss", "wasb", "wasbs"):
            az_values: dict[str, Any] = {}
            if self.connection_string:
                az_values["connection_string"] = self.connection_string
            if self.account_name:
                az_values["account_name"] = self.account_name
            return DuckDBSecretConfig(
                name=DUCKDB_AZURE_SECRET_NAME,
                secret_type="azure",
                value=az_values,
                persistent=False,
                replace=True,
            )
        raise ValueError(f"Unsupported cloud storage scheme for DuckDB secret: {self.scheme}")

    def to_temporary_secret_sql(self, *, secret_config: DuckDBSecretConfig | None = None) -> str:
        """Render a CREATE OR REPLACE TEMPORARY SECRET statement from DuckDBSecretConfig."""
        resolved_cfg = secret_config or self.to_secret_config()
        return self._render_temporary_secret_sql(resolved_cfg)

    @staticmethod
    def _render_temporary_secret_sql(secret_config: DuckDBSecretConfig) -> str:
        """Evaluate optional synchronous value_provider and format TEMPORARY SECRET DDL."""
        dynamic_values: Mapping[str, Any] | None = None
        if secret_config.value_provider is not None:
            candidate = secret_config.value_provider()
            if inspect.isawaitable(candidate):
                close_fn = getattr(candidate, "close", None)
                if callable(close_fn):
                    close_fn()
                raise TypeError(f"DuckDB secret {secret_config.name!r} requires a synchronous secret_provider")
            if not isinstance(candidate, Mapping):
                raise TypeError(f"DuckDB secret {secret_config.name!r} provider must return a mapping")
            dynamic_values = candidate
        ddl = secret_config.to_create_secret_sql(dynamic_values)
        return ddl.replace("CREATE OR REPLACE SECRET ", "CREATE OR REPLACE TEMPORARY SECRET ", 1) + ";"


class DuckDBSessionConfig(FrozenBaseStruct, frozen=True, kw_only=True):
    """Immutable resource, spill, and extension settings for a shared DuckDB 2.0 offload session."""

    execution_key: str
    parallelism: int = 1
    configured_memory_bytes: int | None = None
    memory_limit_override: str | None = None
    threads_override: int | None = None
    temp_directory: str = "/tmp/goe_duckdb"
    max_temp_directory_size: str = "90%"
    extension_repository: str = "community"
    extension_directory: str | None = None
    extension_path: str | None = None
    oracle_array_size: int = 10_000
    oracle_call_timeout_ms: int = 0

    @property
    def allow_unsigned_extensions(self) -> bool:
        """Allow unsigned extensions only when an explicit local extension file path is configured."""
        return bool(self.extension_path)

    def effective_memory_limit(self) -> str:
        """Return the DuckDB memory_limit clamped to 75% of container cgroup memory headroom."""
        if self.memory_limit_override and self.configured_memory_bytes is None:
            return self.memory_limit_override
        quota = CgroupQuota.detect()
        avail_mem = getattr(quota, "available_memory_bytes", None)
        if avail_mem is None:
            avail_mem = getattr(quota, "effective_memory_bytes", None)
        cgroup_cap = int(avail_mem * 0.75) if avail_mem else None
        candidates = [v for v in (self.configured_memory_bytes, cgroup_cap) if v is not None and v > 0]
        limit_mib = max(256, min(candidates) // (1024 * 1024)) if candidates else 2048
        return f"{limit_mib}MiB"

    def effective_memory_limit_bytes(self) -> int:
        """Return the effective DuckDB memory limit converted to bytes."""
        return self._parse_memory_limit_bytes(self.effective_memory_limit())

    def effective_threads(self) -> int:
        """Return DuckDB worker thread count clamped to container CPU quota."""
        quota = CgroupQuota.detect()
        raw_cpus = getattr(quota, "effective_cpus", 1)
        cpu_val = raw_cpus() if callable(raw_cpus) else raw_cpus
        cpu_cap = max(1, int(cpu_val))
        requested = (
            self.threads_override if self.threads_override and self.threads_override > 0 else self.parallelism * 2
        )
        return max(1, min(requested, cpu_cap))

    @staticmethod
    def _parse_memory_limit_bytes(limit: str) -> int:
        """Parse a DuckDB memory limit string into a positive integer byte count."""
        match = _MEMORY_LIMIT_RE.match(limit)
        if not match:
            return 2048 * 1024 * 1024
        amount = float(match["amount"])
        multiplier = _MEMORY_UNIT_MULTIPLIERS.get(match["unit"].lower())
        if multiplier is None or amount <= 0:
            return 2048 * 1024 * 1024
        return max(1, int(amount * multiplier))


class DuckDBEngine:
    """Shared execution-scoped DuckDB 2.0 engine backed by vertebra._duckdb.SyncDuckDBClient."""

    def __init__(self, session_config: DuckDBSessionConfig) -> None:
        self._config = session_config
        self._client: SyncDuckDBClient | None = None
        self._secret_config: DuckDBSecretConfig | None = None
        self._secret_generations: dict[str, int] = {}
        self._secret_lock = threading.Lock()

    @property
    def session_config(self) -> DuckDBSessionConfig:
        """Return the immutable session configuration."""
        return self._config

    @property
    def client(self) -> SyncDuckDBClient | None:
        """Return the active SyncDuckDBClient when the session is open."""
        return self._client

    def open(
        self,
        *,
        load_oracle: bool = False,
        cloud_secret: CloudStorageSecretSpec | None = None,
    ) -> SyncDuckDBClient:
        """Open the shared DuckDB 2.0 client, configure pragmas, and install requested extensions."""
        verify_duckdb_version()
        memory_limit = self._config.effective_memory_limit()
        max_memory_bytes = self._config.effective_memory_limit_bytes()
        threads = self._config.effective_threads()
        pool_max_size = max(8, self._config.parallelism + 2)
        duckdb_options: dict[str, str] = {
            "preserve_insertion_order": "false",
        }
        if self._config.extension_directory:
            duckdb_options["extension_directory"] = self._config.extension_directory
        if self._config.allow_unsigned_extensions:
            duckdb_options["allow_unsigned_extensions"] = "true"
        database_uri = f":memory:goe_{self._config.execution_key}"
        duckdb_cfg = DuckDBConfig(
            database=database_uri,
            memory_limit_mb=max(1, max_memory_bytes // (1024 * 1024)),
            threads=threads,
            temp_directory=self._config.temp_directory,
            parquet_metadata_cache=True,
            httpfs_connection_caching=cloud_secret is not None,
            enable_http_metadata_cache=cloud_secret is not None,
            config=duckdb_options,
            init_statements=(
                f"SET memory_limit = {sql_string_literal(memory_limit)}",
                "SET preserve_insertion_order = false",
            ),
            pool_max_size=pool_max_size,
        )
        client = SyncDuckDBClient(
            duckdb_cfg.resolved_path(),
            read_only=duckdb_cfg.read_only,
            max_connections=duckdb_cfg.pool_max_size,
            max_memory_bytes=max_memory_bytes,
            threads=duckdb_cfg.threads,
            temp_directory=duckdb_cfg.temp_directory,
            parquet_metadata_cache=duckdb_cfg.parquet_metadata_cache,
            httpfs_connection_caching=duckdb_cfg.httpfs_connection_caching,
            enable_http_metadata_cache=duckdb_cfg.enable_http_metadata_cache,
            config=duckdb_cfg.config or None,
            init_statements=list(duckdb_cfg.init_statements),
        )
        try:
            client.execute("LOAD parquet;")
            httpfs_loaded = (
                self._try_load_httpfs(client, install_if_missing=True) if cloud_secret is not None else False
            )
            pragma_sql = (
                "SET parquet_metadata_cache = true; "
                "SET preserve_insertion_order = false; "
                f"SET max_temp_directory_size = {sql_string_literal(self._config.max_temp_directory_size)};"
            )
            try:
                client.execute(pragma_sql)
            except DuckDBClientError:
                client.execute("SET parquet_metadata_cache = true; SET preserve_insertion_order = false;")
            if httpfs_loaded:
                try:
                    client.execute(
                        "SET httpfs_connection_caching = true; "
                        "SET enable_http_metadata_cache = true; "
                        "SET http_keep_alive = true;"
                    )
                except DuckDBClientError:
                    pass
            if load_oracle:
                load_oracle_extension(client, self._config)
                conn_limit = max(8, self._config.parallelism + 2)
                client.execute(
                    f"SET oracle_call_timeout_ms = {int(self._config.oracle_call_timeout_ms)}; "
                    f"SET oracle_array_size = {int(self._config.oracle_array_size)}; "
                    f"SET oracle_connection_limit = {conn_limit};"
                )
            if cloud_secret is not None:
                self.configure_cloud_secret(cloud_secret, client=client)
        except BaseException:
            client.close()
            raise
        self._client = client
        return client

    @contextmanager
    def cursor(self) -> Iterator[SyncDuckDBCursor]:
        """Yield a lightweight worker cursor over the shared SyncDuckDBClient."""
        if self._client is None:
            raise RuntimeError("DuckDBEngine session is not open")
        self._refresh_cloud_secret_if_needed()
        cur = self._client.cursor()
        try:
            yield cur
        except DuckDBClientError as exc:
            self.invalidate_cloud_credentials_if_rejected(exc)
            raise
        finally:
            cur.close()

    def configure_cloud_secret(
        self,
        spec: CloudStorageSecretSpec,
        *,
        client: SyncDuckDBClient | None = None,
    ) -> DuckDBSecretConfig:
        """Create or rotate the temporary cloud storage secret in-place using DuckDBSecretConfig."""
        target = client or self._client
        if target is None:
            raise RuntimeError("DuckDBEngine session is not open")
        secret_cfg = spec.to_secret_config()
        with self._secret_lock:
            ddl = spec.to_temporary_secret_sql(secret_config=secret_cfg)
            target.execute(ddl)
            if target is self._client or self._client is None:
                self._secret_config = secret_cfg
                self._secret_generations.clear()
                if secret_cfg.value_provider is not None:
                    gen = DuckDBCore.probe_provider_generation(secret_cfg.value_provider)
                    if gen is not None:
                        self._secret_generations[secret_cfg.name.lower()] = gen
        return secret_cfg

    def invalidate_cloud_credentials_if_rejected(self, exc: BaseException) -> bool:
        """Invalidate tracked dynamic cloud secret generations when DuckDB reports HTTP 401/403 rejection."""
        with self._secret_lock:
            if self._secret_config is None or self._secret_config.value_provider is None:
                return False
            return DuckDBCore.invalidate_rejected_credentials(
                exc,
                (self._secret_config,),
                self._secret_generations,
            )

    def close(self) -> None:
        """Close the shared SyncDuckDBClient cleanly."""
        with self._secret_lock:
            self._secret_config = None
            self._secret_generations.clear()
        if self._client is not None:
            self._client.close()
            self._client = None

    def _refresh_cloud_secret_if_needed(self) -> None:
        """Re-apply the dynamic cloud secret when its provider signals expiration or generation drift."""
        secret_cfg = self._secret_config
        if secret_cfg is None or secret_cfg.value_provider is None or self._client is None:
            return
        provider = secret_cfg.value_provider
        key = secret_cfg.name.lower()
        provider_gen = DuckDBCore.probe_provider_generation(provider)
        if not DuckDBCore.probe_provider_needs_refresh(provider) and (
            provider_gen is None or provider_gen == self._secret_generations.get(key)
        ):
            return
        with self._secret_lock:
            active_cfg = self._secret_config
            active_client = self._client
            if active_cfg is None or active_cfg.value_provider is None or active_client is None:
                return
            active_provider = active_cfg.value_provider
            active_key = active_cfg.name.lower()
            current_gen = DuckDBCore.probe_provider_generation(active_provider)
            if not DuckDBCore.probe_provider_needs_refresh(active_provider) and (
                current_gen is None or current_gen == self._secret_generations.get(active_key)
            ):
                return
            ddl = CloudStorageSecretSpec._render_temporary_secret_sql(active_cfg)
            active_client.execute(ddl)
            refreshed_gen = DuckDBCore.probe_provider_generation(active_provider)
            if refreshed_gen is not None:
                self._secret_generations[active_key] = refreshed_gen
            else:
                self._secret_generations.pop(active_key, None)

    @staticmethod
    def _try_load_httpfs(client: SyncDuckDBClient, *, install_if_missing: bool) -> bool:
        """Load the DuckDB httpfs extension when pre-installed or install it when cloud secrets are requested."""
        try:
            client.execute("LOAD httpfs;")
            return True
        except DuckDBClientError:
            if not install_if_missing:
                return False
            with _EXTENSION_INSTALL_LOCK:
                try:
                    client.execute("INSTALL httpfs; LOAD httpfs;")
                    return True
                except DuckDBClientError:
                    return False


def duckdb_engine_version(*, client: SyncDuckDBClient | None = None) -> str:
    """Return the normalized semantic version of the embedded DuckDB engine in vertebra._duckdb."""
    global _CACHED_DUCKDB_VERSION
    if client is not None:
        raw_val = str(client.fetch_value("SELECT version()") or "").strip().lstrip("vV")
        return raw_val
    if _CACHED_DUCKDB_VERSION is not None:
        return _CACHED_DUCKDB_VERSION
    with _VERSION_PROBE_LOCK:
        if _CACHED_DUCKDB_VERSION is None:
            with SyncDuckDBClient(":memory:", max_connections=1, threads=1) as probe:
                _CACHED_DUCKDB_VERSION = str(probe.fetch_value("SELECT version()") or "").strip().lstrip("vV")
        return _CACHED_DUCKDB_VERSION


def verify_duckdb_version(min_version: str = MIN_SUPPORTED_DUCKDB_VERSION) -> None:
    """Raise RuntimeError if the embedded DuckDB engine version is older than min_version."""
    installed = duckdb_engine_version()
    normalized_installed = installed.split("-", maxsplit=1)[0]
    if Version(normalized_installed) < Version(min_version):
        raise RuntimeError(f"DuckDB >= {min_version} is required, found {installed}")


def parse_ezconnect_dsn(dsn: str | None) -> OracleEzConnect | None:
    """Return host, port, and service from an EZConnect DSN, or None for TNS aliases."""
    match = EZCONNECT_DSN_RE.match((dsn or "").strip())
    if not match:
        return None
    return OracleEzConnect(
        host=match["host"],
        port=int(match["port"] or DEFAULT_ORACLE_PORT),
        service=match["service"],
    )


def sql_string_literal(value: str) -> str:
    """Return value as a single-quoted SQL string literal with embedded quotes doubled."""
    return "'" + value.replace("'", "''") + "'"


def load_oracle_extension(client: SyncDuckDBClient, settings: DuckDBSessionConfig) -> None:
    """Load duckdb-oracle from extension_path, pre-seeded extension_directory, or community repository."""
    if settings.extension_path:
        client.execute(f"LOAD {sql_string_literal(settings.extension_path)};")
        return
    try:
        client.execute("LOAD oracle;")
    except DuckDBClientError:
        with _EXTENSION_INSTALL_LOCK:
            repo = settings.extension_repository or "community"
            repo_clause = "community" if repo == "community" else sql_string_literal(repo)
            client.execute(f"INSTALL oracle FROM {repo_clause};")
            client.execute("LOAD oracle;")


def attach_oracle(
    client: SyncDuckDBClient,
    *,
    user: str | None,
    password: str | None,
    dsn: str,
    wallet_path: str | None = None,
) -> None:
    """Create or replace a temporary oracle secret and attach it under DUCKDB_ORACLE_ATTACH_ALIAS."""
    ezconnect = parse_ezconnect_dsn(dsn)
    clauses = ["TYPE oracle"]
    if ezconnect is not None:
        clauses.extend(
            [
                f"HOST {sql_string_literal(ezconnect.host)}",
                f"PORT {int(ezconnect.port)}",
                f"SERVICE {sql_string_literal(ezconnect.service)}",
            ]
        )
    else:
        clauses.append(f"SERVICE {sql_string_literal(dsn.strip())}")
    if wallet_path:
        clauses.append(f"WALLET_PATH {sql_string_literal(wallet_path)}")
    if user:
        clauses.append(f"USER {sql_string_literal(user)}")
    if password:
        clauses.append(f"PASSWORD {sql_string_literal(password)}")
    client.execute(f"CREATE OR REPLACE TEMPORARY SECRET {DUCKDB_ORACLE_SECRET_NAME} ({', '.join(clauses)});")
    client.execute(
        f"ATTACH IF NOT EXISTS '' AS {DUCKDB_ORACLE_ATTACH_ALIAS} (TYPE oracle, SECRET {DUCKDB_ORACLE_SECRET_NAME});"
    )


def build_cast_projection(staging_columns: Sequence[ColumnSpec]) -> str:
    """Cast each result column to its target DuckDB Parquet staging type."""
    if not staging_columns:
        return "*"
    expressions: list[str] = []
    for column in staging_columns:
        duckdb_type = DUCKDB_PARQUET_CAST_TYPES.get(column.data_type)
        if duckdb_type is None:
            raise ValueError(f"Unsupported Parquet staging type for DuckDB transport: {column.data_type}")
        name = (column.staging_file_column_name or column.name).replace('"', '""')
        expressions.append(f'CAST("{name}" AS {duckdb_type}) AS "{name}"')
    return ", ".join(expressions)


def verify_batch_scn_invariant(batch_sql: str, consistent_read: bool, snapshot_scn: int | None) -> None:
    """Raise ValueError when consistent read is enabled but the batch SQL lacks AS OF SCN."""
    expected = f"AS OF SCN {snapshot_scn}"
    if consistent_read and snapshot_scn is not None and expected not in batch_sql.upper():
        raise ValueError(f"DuckDB transport SCN invariant violated: expected '{expected}' in batch SQL")
