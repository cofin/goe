# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Unified multicloud and local staging storage service backed by Vertebra SyncObjectStore."""

from __future__ import annotations

import logging
import os
import shutil
from os.path import basename
from os.path import exists as file_exists
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from sqlspec.storage.backends import ObjectStoreBase
from vertebra.extensions.sqlspec.storage import ObjectStoreBackend, ObjectStoreRegistry, get_object_store_registry
from vertebra.storage import (
    AzureConfig,
    GCSConfig,
    LocalConfig,
    ObjectMeta,
    OCIConfig,
    PreconditionError,
    R2Config,
    S3Config,
    SyncGcpTokenCache,
    SyncObjectStore,
)
from vertebra.typing import ImproperConfigurationError

from goe.config.gcp_credentials import build_gcp_auth_options, build_gcp_token_cache
from goe.observability.storage import traced_storage_call
from goe.typing import FrozenBaseStruct
from goe.util.string_utils import add_suffix_in_same_case

__all__ = [
    "AZURE_STORAGE_SCHEMES",
    "CLOUD_STORAGE_SCHEMES",
    "DELETE_BATCH_LIMIT",
    "DFS_RETRY_TIMEOUT",
    "DFS_TYPE_DIRECTORY",
    "DFS_TYPE_FILE",
    "GOE_DFS_AZURE",
    "GOE_DFS_GCS",
    "GOE_DFS_LOCAL",
    "GOE_DFS_OCI",
    "GOE_DFS_R2",
    "GOE_DFS_S3",
    "OBJECT_STORE_SCHEMES",
    "OFFLOAD_FS_SCHEME_ABFS",
    "OFFLOAD_FS_SCHEME_ABFSS",
    "OFFLOAD_FS_SCHEME_ADL",
    "OFFLOAD_FS_SCHEME_AZ",
    "OFFLOAD_FS_SCHEME_AZURE",
    "OFFLOAD_FS_SCHEME_FILE",
    "OFFLOAD_FS_SCHEME_GS",
    "OFFLOAD_FS_SCHEME_HDFS",
    "OFFLOAD_FS_SCHEME_INHERIT",
    "OFFLOAD_FS_SCHEME_OCI",
    "OFFLOAD_FS_SCHEME_R2",
    "OFFLOAD_FS_SCHEME_S3",
    "OFFLOAD_FS_SCHEME_S3A",
    "OFFLOAD_FS_SCHEME_WASB",
    "OFFLOAD_FS_SCHEME_WASBS",
    "S3_STORAGE_SCHEMES",
    "STREAMING_UPLOAD_THRESHOLD_BYTES",
    "UNSUPPORTED_URI_SCHEME_EXCEPTION_TEXT",
    "URI_SEP",
    "VALID_OFFLOAD_FS_SCHEMES",
    "AzureConfig",
    "GCSConfig",
    "GOEAzureTryAgainException",
    "GOEDfsDeleteError",
    "GOEDfsDeleteNotComplete",
    "GOEDfsException",
    "GOEDfsFilesNotVisible",
    "LocalConfig",
    "OCIConfig",
    "ObjectStoreBackend",
    "ObjectStoreBase",
    "ObjectStoreRegistry",
    "PreconditionError",
    "R2Config",
    "S3Config",
    "StagingStorageService",
    "StorageObjectStat",
    "SyncObjectStore",
    "azure_fq_container_name",
    "gen_fs_uri",
    "get_object_store_registry",
    "uri_component_split",
]

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())

DELETE_BATCH_LIMIT = 1000
DFS_RETRY_TIMEOUT = 60
STREAMING_UPLOAD_THRESHOLD_BYTES = 8 * 1024 * 1024

GOE_DFS_GCS = "GOEGcs"
GOE_DFS_S3 = "GOES3"
GOE_DFS_AZURE = "GOEAzure"
GOE_DFS_OCI = "GOEOci"
GOE_DFS_R2 = "GOER2"
GOE_DFS_LOCAL = "GOELocal"

OFFLOAD_FS_SCHEME_GS = "gs"
OFFLOAD_FS_SCHEME_S3 = "s3"
OFFLOAD_FS_SCHEME_S3A = "s3a"
OFFLOAD_FS_SCHEME_ADL = "adl"
OFFLOAD_FS_SCHEME_WASB = "wasb"
OFFLOAD_FS_SCHEME_WASBS = "wasbs"
OFFLOAD_FS_SCHEME_ABFS = "abfs"
OFFLOAD_FS_SCHEME_ABFSS = "abfss"
OFFLOAD_FS_SCHEME_AZ = "az"
OFFLOAD_FS_SCHEME_AZURE = "azure"
OFFLOAD_FS_SCHEME_OCI = "oci"
OFFLOAD_FS_SCHEME_R2 = "r2"
OFFLOAD_FS_SCHEME_FILE = "file"
OFFLOAD_FS_SCHEME_HDFS = "hdfs"
OFFLOAD_FS_SCHEME_INHERIT = "inherit"

UNSUPPORTED_URI_SCHEME_EXCEPTION_TEXT = "Unsupported URI scheme"

VALID_OFFLOAD_FS_SCHEMES = [
    OFFLOAD_FS_SCHEME_INHERIT,
    OFFLOAD_FS_SCHEME_GS,
    OFFLOAD_FS_SCHEME_HDFS,
    OFFLOAD_FS_SCHEME_S3A,
    OFFLOAD_FS_SCHEME_S3,
    OFFLOAD_FS_SCHEME_WASB,
    OFFLOAD_FS_SCHEME_WASBS,
    OFFLOAD_FS_SCHEME_ADL,
    OFFLOAD_FS_SCHEME_ABFS,
    OFFLOAD_FS_SCHEME_ABFSS,
    OFFLOAD_FS_SCHEME_OCI,
    OFFLOAD_FS_SCHEME_R2,
]

AZURE_STORAGE_SCHEMES: frozenset[str] = frozenset(
    {
        OFFLOAD_FS_SCHEME_ADL,
        OFFLOAD_FS_SCHEME_WASB,
        OFFLOAD_FS_SCHEME_WASBS,
        OFFLOAD_FS_SCHEME_ABFS,
        OFFLOAD_FS_SCHEME_ABFSS,
        OFFLOAD_FS_SCHEME_AZ,
        OFFLOAD_FS_SCHEME_AZURE,
    }
)

S3_STORAGE_SCHEMES: frozenset[str] = frozenset(
    {
        OFFLOAD_FS_SCHEME_S3,
        OFFLOAD_FS_SCHEME_S3A,
    }
)

OBJECT_STORE_SCHEMES: frozenset[str] = frozenset(
    {
        OFFLOAD_FS_SCHEME_GS,
        *S3_STORAGE_SCHEMES,
        *AZURE_STORAGE_SCHEMES,
        OFFLOAD_FS_SCHEME_OCI,
        OFFLOAD_FS_SCHEME_R2,
    }
)

CLOUD_STORAGE_SCHEMES: frozenset[str] = frozenset(
    {
        *OBJECT_STORE_SCHEMES,
        OFFLOAD_FS_SCHEME_FILE,
    }
)

SUPPORTED_URI_SCHEMES: frozenset[str] = frozenset(
    {
        *VALID_OFFLOAD_FS_SCHEMES,
        *CLOUD_STORAGE_SCHEMES,
    }
)

URI_SEP = "/"
DFS_TYPE_FILE = "FILE"
DFS_TYPE_DIRECTORY = "DIRECTORY"


class GOEDfsException(Exception):
    """Base exception raised by GOE filesystem and staging storage operations."""


class GOEDfsDeleteError(Exception):
    """Exception raised when a filesystem delete operation fails."""


class GOEDfsDeleteNotComplete(Exception):
    """Transient exception raised when cloud object deletion is still propagating."""


class GOEDfsFilesNotVisible(Exception):
    """Transient exception raised when staged files are not yet visible due to eventual consistency."""


class GOEAzureTryAgainException(Exception):
    """Transient exception raised when Azure Blob listing times out."""


def uri_component_split(dfs_path: str) -> tuple[str, str, str]:
    """Split a filesystem URI into (scheme, container/netloc, path) and validate supported schemes."""
    assert dfs_path
    assert isinstance(dfs_path, str)
    tokens = urlparse(dfs_path, allow_fragments=False)
    scheme = tokens.scheme.lower()
    if scheme and scheme not in SUPPORTED_URI_SCHEMES:
        raise GOEDfsException(f"{UNSUPPORTED_URI_SCHEME_EXCEPTION_TEXT}: {scheme}")
    return scheme, tokens.netloc, tokens.path


def gen_fs_uri(
    path_prefix: str,
    db_path_suffix: str | None = None,
    scheme: str | None = None,
    container: str | None = None,
    backend_db: str | None = None,
    table_name: str | None = None,
) -> str:
    """Construct a storage URI from scheme, container, prefix, database, and table components."""
    assert path_prefix is not None
    assert isinstance(path_prefix, str)
    if container:
        assert isinstance(container, str)
    if backend_db:
        assert isinstance(backend_db, str)
    if table_name:
        assert isinstance(table_name, str)
    scheme_prefix = f"{scheme}://" if scheme else ""
    container_str = container or ""
    if scheme and not path_prefix.startswith("/"):
        path_prefix = "/" + path_prefix
    if backend_db and db_path_suffix:
        backend_db = add_suffix_in_same_case(backend_db, db_path_suffix)
    uri_elements = [el.strip(URI_SEP) for el in [backend_db, table_name] if el is not None and el != ""]
    path = URI_SEP.join(uri_elements)
    if path_prefix.endswith(URI_SEP):
        path = path_prefix + path
    elif path:
        path = path_prefix + URI_SEP + path
    else:
        path = path_prefix
    return scheme_prefix + container_str + path


def azure_fq_container_name(
    azure_account_name: str | None,
    azure_account_domain: str | None,
    container: str,
    account_in_path: bool = False,
    scheme: str | None = None,
) -> str:
    """Return a fully qualified Azure container name (container@account.domain or account.domain/container)."""
    assert azure_account_name
    assert azure_account_domain
    domain = azure_account_domain if azure_account_domain.startswith(".") else "." + azure_account_domain
    fq_account = azure_account_name + domain
    if account_in_path or (scheme and scheme.lower() == OFFLOAD_FS_SCHEME_ADL):
        return fq_account + URI_SEP + container
    return container + "@" + fq_account


class StorageObjectStat(FrozenBaseStruct, frozen=True):
    """Metadata stat record for a staged storage object or directory prefix."""

    uri: str
    object_type: str
    length: int | None = None
    permission: str | None = None

    @property
    def entry_type(self) -> str:
        """Return the normalized entry type (DIRECTORY or FILE)."""
        return self.object_type

    def to_stat_dict(self) -> dict[str, Any]:
        """Convert to the dictionary contract returned by GOEDfs.stat()."""
        return {
            "length": self.length,
            "permission": self.permission,
            "type": self.object_type,
        }

    def get(self, key: str, default: Any = None) -> Any:
        """Look up a stat key with dict compatibility."""
        return self.to_stat_dict().get(key, default)

    def __getitem__(self, key: str) -> Any:
        """Index a stat key with dict compatibility."""
        return self.to_stat_dict()[key]


class StagingStorageService:
    """Unified cloud and local staging storage service backed by Vertebra SyncObjectStore."""

    def __init__(
        self,
        messages: Any,
        *,
        scheme: str = OFFLOAD_FS_SCHEME_FILE,
        container: str | None = None,
        dry_run: bool = False,
        do_not_connect: bool = False,
        db_path_suffix: str | None = None,
        google_kms_key_name: str | None = None,
        azure_account_name: str | None = None,
        azure_account_key: str | None = None,
        azure_account_domain: str | None = None,
        config: Any = None,
        client: Any = None,
        backend_store: SyncObjectStore | ObjectStoreBackend | ObjectStoreBase | Any | None = None,
        backend_overrides: dict[str, Any] | None = None,
        local_root: str | Path | None = None,
    ) -> None:
        assert messages is not None
        self._messages = messages
        self._scheme = (scheme or OFFLOAD_FS_SCHEME_FILE).lower()
        self._container = container
        self._dry_run = bool(dry_run)
        self._do_not_connect = bool(do_not_connect)
        self._db_path_suffix = db_path_suffix
        self._google_kms_key_name = google_kms_key_name
        self._azure_account_name = azure_account_name
        self._azure_account_key = azure_account_key
        if azure_account_domain and not azure_account_domain.startswith("."):
            azure_account_domain = "." + azure_account_domain
        self._azure_account_domain = azure_account_domain
        self._config = config
        self._backend_overrides: dict[str, Any] = dict(backend_overrides or {})
        self._local_root = Path(local_root) if local_root is not None else Path("/")
        self._stores: dict[tuple[str, str], SyncObjectStore] = {}
        self._gcp_token_cache: SyncGcpTokenCache | None = None
        self._client: Any = None
        self._auto_client: Any = None
        self._auto_backend_store: ObjectStoreBackend | None = None

        if self._scheme == OFFLOAD_FS_SCHEME_GS:
            self.dfs_mechanism = GOE_DFS_GCS
            self.backend_dfs = "GCS"
        elif self._scheme in S3_STORAGE_SCHEMES:
            self.dfs_mechanism = GOE_DFS_S3
            self.backend_dfs = "S3"
        elif self._scheme in AZURE_STORAGE_SCHEMES:
            self.dfs_mechanism = GOE_DFS_AZURE
            self.backend_dfs = "Azure"
        elif self._scheme == OFFLOAD_FS_SCHEME_OCI:
            self.dfs_mechanism = GOE_DFS_OCI
            self.backend_dfs = "OCI"
        elif self._scheme == OFFLOAD_FS_SCHEME_R2:
            self.dfs_mechanism = GOE_DFS_R2
            self.backend_dfs = "R2"
        else:
            self.dfs_mechanism = GOE_DFS_LOCAL
            self.backend_dfs = "Local"

        self._backend_store: SyncObjectStore | ObjectStoreBackend | ObjectStoreBase | Any | None = backend_store
        if isinstance(backend_store, SyncObjectStore):
            wrapped_backend = ObjectStoreBackend(store=backend_store)
            self._backend_store = wrapped_backend
            self._auto_backend_store = None

        if client is not None:
            self._client = client
        elif self._do_not_connect or self._backend_overrides:
            self._client = None
        elif self._scheme == OFFLOAD_FS_SCHEME_FILE:
            local_store = self._get_or_create_local_store()
            self._client = local_store
            self._auto_client = local_store
        else:
            self._client = self._initialize_default_store()
            self._auto_client = self._client

        if self._backend_store is None and self._scheme == OFFLOAD_FS_SCHEME_FILE:
            local_backend = ObjectStoreBackend(store=self._get_or_create_local_store())
            self._backend_store = local_backend
            self._auto_backend_store = local_backend
        elif self._backend_store is None and isinstance(self._client, SyncObjectStore):
            default_backend = ObjectStoreBackend(store=self._client)
            self._backend_store = default_backend
            self._auto_backend_store = default_backend

    def __enter__(self) -> StagingStorageService:
        """Return self so StagingStorageService can be used as a context manager."""
        return self

    def __exit__(self, exc_type: object, exc_value: object, traceback_obj: object) -> None:
        """Close all owned object stores on context exit."""
        self.close()

    @property
    def client(self) -> Any:
        """Return the active SyncObjectStore or SQLSpec storage backend."""
        return self._client if self._client is not None else self._backend_store

    @property
    def sqlspec_store(self) -> ObjectStoreBackend | ObjectStoreBase | Any | None:
        """Return the SQLSpec ObjectStoreBackend when configured."""
        return self._backend_store

    @property
    def token_cache(self) -> SyncGcpTokenCache | None:
        """Return the shared Google Cloud OAuth2 token cache when resolved."""
        return self._gcp_token_cache

    @staticmethod
    def normalize_object_store_uri(uri: str) -> str:
        """Normalize GOE staging URIs (such as s3a://, r2://bucket@acct, or abfss://container@account...) for SyncObjectStore."""
        scheme, raw_netloc, path = uri_component_split(uri)
        norm_scheme = scheme.lower()
        if norm_scheme in ("", OFFLOAD_FS_SCHEME_FILE):
            resolved_root = Path(path or "/").resolve()
            return f"file://{resolved_root.as_posix()}"
        if norm_scheme == OFFLOAD_FS_SCHEME_S3A:
            return f"s3://{raw_netloc}{path}"
        if norm_scheme in AZURE_STORAGE_SCHEMES:
            if norm_scheme == OFFLOAD_FS_SCHEME_ADL and "@" not in raw_netloc and "." in raw_netloc:
                stripped = path.lstrip(URI_SEP)
                container, _, remainder = stripped.partition(URI_SEP)
                suffix = f"/{remainder}" if remainder else ""
                return f"az://{container}{suffix}"
            container = raw_netloc.split("@", maxsplit=1)[0] if "@" in raw_netloc else raw_netloc
            return f"az://{container}{path}"
        if norm_scheme == OFFLOAD_FS_SCHEME_R2 and "@" in raw_netloc:
            bucket = raw_netloc.split("@", maxsplit=1)[0]
            return f"r2://{bucket}{path}"
        return f"{norm_scheme}://{raw_netloc}{path}"

    @staticmethod
    def resolve_sqlspec_backend(uri: str, **kwargs: Any) -> ObjectStoreBackend:
        """Resolve a Vertebra ObjectStoreBackend for a given staging URI."""
        scheme, raw_netloc, path = uri_component_split(uri)
        norm_scheme = scheme.lower()
        if norm_scheme in ("", OFFLOAD_FS_SCHEME_FILE):
            base_dir = path or "/"
            return ObjectStoreBackend(LocalConfig(root=base_dir, create_dirs=False), **kwargs)
        token_cache = kwargs.pop("token_cache", None)
        if norm_scheme == OFFLOAD_FS_SCHEME_GS and token_cache is None:
            token_cache = build_gcp_token_cache()
        options_raw = kwargs.pop("options", None)
        merged_options: dict[str, str] = dict(options_raw or {})
        uri_account = StagingStorageService._extract_uri_account(norm_scheme, raw_netloc)
        if uri_account:
            if norm_scheme in AZURE_STORAGE_SCHEMES:
                merged_options.setdefault("account", uri_account)
            elif norm_scheme == OFFLOAD_FS_SCHEME_OCI:
                merged_options.setdefault("namespace", uri_account)
            elif norm_scheme == OFFLOAD_FS_SCHEME_R2:
                merged_options.setdefault("account_id", uri_account)
        norm_uri = StagingStorageService.normalize_object_store_uri(uri)
        if merged_options:
            kwargs["options"] = merged_options
        return ObjectStoreBackend(norm_uri, token_cache=token_cache, **kwargs)

    def close(self) -> None:
        """Idempotently close every owned SyncObjectStore while leaving caller-injected stores untouched."""
        auto_client = self._auto_client
        auto_backend = self._auto_backend_store
        injected_ids: set[int] = set()
        for override in self._backend_overrides.values():
            injected_ids.add(id(override))
            override_sync = getattr(override, "sync_store", None)
            if override_sync is not None:
                injected_ids.add(id(override_sync))
        if self._client is not None and self._client is not auto_client:
            injected_ids.add(id(self._client))
            client_sync = getattr(self._client, "sync_store", None)
            if client_sync is not None:
                injected_ids.add(id(client_sync))
        if self._backend_store is not None and self._backend_store is not auto_backend:
            injected_ids.add(id(self._backend_store))
            backend_sync = getattr(self._backend_store, "sync_store", None)
            if backend_sync is not None:
                injected_ids.add(id(backend_sync))

        owned_stores: list[Any] = list(self._stores.values())
        self._stores.clear()
        self._auto_client = None
        self._auto_backend_store = None
        if self._client is auto_client:
            self._client = None
        if self._backend_store is auto_backend:
            self._backend_store = None
        if auto_client is not None:
            owned_stores.append(auto_client)
        if auto_backend is not None:
            owned_stores.append(auto_backend)
            sync_store = getattr(auto_backend, "sync_store", None)
            if sync_store is not None:
                owned_stores.append(sync_store)

        seen_ids: set[int] = set()
        first_error: Exception | None = None
        for store in owned_stores:
            store_id = id(store)
            if store_id in seen_ids or store_id in injected_ids:
                continue
            seen_ids.add(store_id)
            close_fn = getattr(store, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception as exc:
                    if first_error is None:
                        first_error = exc
        if first_error is not None:
            raise first_error

    def debug(self, msg: str) -> None:
        """Log a debug message through OffloadMessages."""
        self._messages.debug(msg)

    def log(self, msg: str, detail: Any = None) -> None:
        """Log an informational message through OffloadMessages."""
        self._messages.log(msg, detail=detail)

    def container_exists(self, scheme: str, container: str) -> bool:
        """Return True if the target cloud bucket or container exists and responds to listing."""
        assert container
        norm_scheme = (scheme or self._scheme).lower()
        if norm_scheme == OFFLOAD_FS_SCHEME_FILE:
            return Path(container).exists() if container else True
        if norm_scheme not in OBJECT_STORE_SCHEMES:
            return False
        raw_netloc = container
        uri_account: str | None = None
        if norm_scheme in AZURE_STORAGE_SCHEMES and "@" in container:
            clean_container, _, fq_host = container.partition("@")
            uri_account = fq_host.split(".", maxsplit=1)[0] or None
        elif norm_scheme in (OFFLOAD_FS_SCHEME_OCI, OFFLOAD_FS_SCHEME_R2) and "@" in container:
            clean_container, _, extra = container.partition("@")
            uri_account = extra or None
        else:
            clean_container = container
        try:
            store = self._resolve_store(
                norm_scheme,
                clean_container,
                raw_netloc=raw_netloc,
                uri_account=uri_account,
                create_if_missing=not self._do_not_connect,
            )
        except GOEDfsException:
            return False
        if store is None:
            return False
        try:
            self._probe_store_root(store)
        except (FileNotFoundError, PermissionError, PreconditionError, GOEDfsException):
            return False
        except (OSError, RuntimeError) as exc:
            message = str(exc).lower()
            if any(
                marker in message
                for marker in ("not found", "nosuchbucket", "containernotfound", "404", "403", "forbidden", "denied")
            ):
                return False
            raise
        return True

    @traced_storage_call("copy_from_local", "remote_uri")
    def upload_file(self, local_path: str, remote_uri: str, *, overwrite: bool = False) -> bool | None:
        """Upload a local file to a remote staging URI."""
        return self._upload_file_impl(local_path, remote_uri, overwrite=overwrite)

    @traced_storage_call("copy_to_local", "remote_uri")
    def download_file(self, remote_uri: str, local_path: str, *, overwrite: bool = False) -> None:
        """Download a remote staging URI to a local file path."""
        self._download_file_impl(remote_uri, local_path, overwrite=overwrite)

    @traced_storage_call("read", "remote_uri")
    def read_bytes(self, remote_uri: str, *, as_str: bool = False) -> bytes | str | None:
        """Read the payload of a remote staging URI as bytes or UTF-8 string."""
        return self._read_bytes_impl(remote_uri, as_str=as_str)

    @traced_storage_call("write", "remote_uri")
    def write_bytes(self, remote_uri: str, data: str | bytes, *, overwrite: bool = False) -> None:
        """Write bytes or text data directly to a remote staging URI."""
        self._write_bytes_impl(remote_uri, data, overwrite=overwrite)

    @traced_storage_call("stat", "remote_uri")
    def stat_uri(self, remote_uri: str) -> StorageObjectStat | None:
        """Return StorageObjectStat metadata for a remote file or directory URI, or None when absent."""
        raw = self._stat_uri_impl(remote_uri)
        if raw is None:
            return None
        if isinstance(raw, StorageObjectStat):
            return raw
        return StorageObjectStat(
            uri=remote_uri,
            object_type=raw.get("type", DFS_TYPE_FILE),
            length=raw.get("length"),
            permission=raw.get("permission"),
        )

    @traced_storage_call("list_dir", "remote_uri")
    def list_prefix(self, remote_uri: str) -> list[str] | None:
        """List child URIs beneath remote_uri."""
        return self._list_prefix_impl(remote_uri)

    @traced_storage_call("delete", "remote_uri")
    def delete_prefix(self, remote_uri: str, *, recursive: bool = False) -> bool | None:
        """Delete a single object or recursively delete a directory prefix in 1,000-key batches."""
        return self._delete_prefix_impl(remote_uri, recursive=recursive)

    def gen_uri(
        self,
        scheme: str,
        container: str,
        path_prefix: str,
        backend_db: str | None = None,
        table_name: str | None = None,
        container_override: str | None = None,
    ) -> str:
        """Generate a normalized URI for the configured storage scheme."""
        norm_scheme = (scheme or self._scheme).lower()
        if (
            norm_scheme in AZURE_STORAGE_SCHEMES
            and self._azure_account_name
            and self._azure_account_domain
            and "@" not in (container_override or container)
        ):
            fq_container = container_override or azure_fq_container_name(
                self._azure_account_name,
                self._azure_account_domain,
                container,
                scheme=norm_scheme,
            )
            return gen_fs_uri(
                path_prefix,
                self._db_path_suffix,
                scheme=scheme,
                container=fq_container,
                backend_db=backend_db,
                table_name=table_name,
            )
        return gen_fs_uri(
            path_prefix,
            self._db_path_suffix,
            scheme=scheme,
            container=container_override or container,
            backend_db=backend_db,
            table_name=table_name,
        )

    def _initialize_default_store(self) -> SyncObjectStore | None:
        """Initialize shared credentials and any default container store on startup."""
        if self._scheme == OFFLOAD_FS_SCHEME_GS:
            self._ensure_gcp_token_cache()
            if self._container:
                return self._resolve_store(self._scheme, self._container, create_if_missing=True)
            return None
        if self._scheme in OBJECT_STORE_SCHEMES and self._container and not self._dry_run:
            return self._resolve_store(self._scheme, self._container, create_if_missing=True)
        return None

    def _uri_component_split(self, dfs_path: str) -> tuple[str, str, str]:
        """Split a staging URI into normalized (scheme, container, key_or_path)."""
        scheme, container, path, _, _ = self._split_target_uri(dfs_path)
        return scheme, container, path

    def _split_target_uri(self, dfs_path: str) -> tuple[str, str, str, str, str | None]:
        """Return (scheme, container, normalized_path, raw_netloc, uri_account_or_namespace)."""
        raw_scheme, raw_netloc, path = uri_component_split(dfs_path)
        resolved_scheme = raw_scheme or self._scheme
        norm_scheme = resolved_scheme.lower()
        container = raw_netloc
        uri_account: str | None = None

        if norm_scheme in OBJECT_STORE_SCHEMES and path.startswith(URI_SEP):
            path = path.lstrip(URI_SEP)

        if norm_scheme in AZURE_STORAGE_SCHEMES:
            if norm_scheme == OFFLOAD_FS_SCHEME_ADL and container and "@" not in container and "." in container:
                uri_account = container.split(".", maxsplit=1)[0] or None
                first_seg, _, remainder = path.partition(URI_SEP)
                raw_netloc = f"{container}/{first_seg}" if first_seg else container
                container = first_seg
                path = remainder
            elif container and "@" in container:
                container, _, fq_host = container.partition("@")
                uri_account = fq_host.split(".", maxsplit=1)[0] or None
        elif norm_scheme in (OFFLOAD_FS_SCHEME_OCI, OFFLOAD_FS_SCHEME_R2) and container and "@" in container:
            container, _, extra = container.partition("@")
            uri_account = extra or None

        return resolved_scheme, container, path, raw_netloc, uri_account

    def _upload_file_impl(self, local_path: str, dfs_path: str, *, overwrite: bool = False) -> bool | None:
        """Upload local_path to dfs_path via SyncObjectStore, enforcing conditional overwrite."""
        assert local_path
        assert dfs_path
        assert isinstance(local_path, str)
        assert isinstance(dfs_path, str)
        logger.info("copy_from_local(%s, %s)", local_path, dfs_path)
        scheme, container, path, raw_netloc, uri_account = self._split_target_uri(dfs_path)
        norm_scheme = scheme.lower()

        if norm_scheme == OFFLOAD_FS_SCHEME_FILE:
            rel_target = self._local_relative_path(path)
            if path.endswith(URI_SEP):
                rel_target = f"{rel_target.rstrip(URI_SEP)}/{basename(local_path)}".lstrip("/")
            self.debug(f"Copying to target scheme/container/path: {[scheme, container, rel_target]!s}")
            if self._dry_run:
                return None
            local_store = self._get_or_create_local_store()
            self._put_file_payload(local_store, rel_target, local_path, overwrite=overwrite, conflict_label=path)
            return True

        target_path = (path + basename(local_path)) if path.endswith(URI_SEP) else path
        self.debug(f"Copying to target scheme/container/path: {[scheme, container, target_path]!s}")
        if self._dry_run:
            return None

        store = self._require_store(norm_scheme, container, raw_netloc=raw_netloc, uri_account=uri_account)
        self._put_file_payload(store, target_path, local_path, overwrite=overwrite, conflict_label=target_path)
        return True

    def _download_file_impl(self, dfs_path: str, local_path: str, *, overwrite: bool = False) -> None:
        """Download dfs_path into local_path via SyncObjectStore.get_file."""
        assert dfs_path
        assert local_path
        assert isinstance(dfs_path, str)
        assert isinstance(local_path, str)
        logger.info("copy_to_local(%s, %s)", dfs_path, local_path)
        scheme, container, path, raw_netloc, uri_account = self._split_target_uri(dfs_path)
        norm_scheme = scheme.lower()
        self.debug(f"Copying from scheme/container/path: {[scheme, container, path]!s}")
        if self._dry_run:
            return

        if file_exists(local_path) and not overwrite:
            raise GOEDfsException(f"Cannot copy file over existing file: {local_path}")

        Path(local_path).parent.mkdir(parents=True, exist_ok=True)
        if norm_scheme == OFFLOAD_FS_SCHEME_FILE:
            local_store = self._get_or_create_local_store()
            rel_source = self._local_relative_path(path)
            self._download_from_store(local_store, rel_source, local_path, missing_label=path)
            return

        store = self._require_store(norm_scheme, container, raw_netloc=raw_netloc, uri_account=uri_account)
        self._download_from_store(store, path, local_path, missing_label=path)

    def _read_bytes_impl(self, dfs_path: str, *, as_str: bool = False) -> bytes | str | None:
        """Read full payload bytes or UTF-8 string via SyncObjectStore.get."""
        assert dfs_path
        assert isinstance(dfs_path, str)
        logger.info("read(%s)", dfs_path)
        scheme, container, path, raw_netloc, uri_account = self._split_target_uri(dfs_path)
        norm_scheme = scheme.lower()
        self.debug(f"Downloading contents of scheme/container/path: {[scheme, container, path]!s}")
        if self._dry_run:
            return None

        if norm_scheme == OFFLOAD_FS_SCHEME_FILE:
            local_store = self._get_or_create_local_store()
            rel_key = self._local_relative_path(path)
            raw_bytes = self._get_bytes_from_store(local_store, rel_key, missing_label=path)
            return raw_bytes.decode("utf-8") if as_str else raw_bytes

        store = self._require_store(norm_scheme, container, raw_netloc=raw_netloc, uri_account=uri_account)
        raw_bytes = self._get_bytes_from_store(store, path, missing_label=path)
        return raw_bytes.decode("utf-8") if as_str else raw_bytes

    def _write_bytes_impl(self, dfs_path: str, data: str | bytes, *, overwrite: bool = False) -> None:
        """Write raw bytes or UTF-8 text via SyncObjectStore.put with conditional preconditions."""
        assert dfs_path
        assert isinstance(dfs_path, str)
        logger.info("write(%s)", dfs_path)
        scheme, container, path, raw_netloc, uri_account = self._split_target_uri(dfs_path)
        norm_scheme = scheme.lower()
        self.debug(f"Writing contents of scheme/container/path: {[scheme, container, path]!s}")
        if self._dry_run:
            return

        payload = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        if norm_scheme == OFFLOAD_FS_SCHEME_FILE:
            local_store = self._get_or_create_local_store()
            rel_key = self._local_relative_path(path)
            self._put_bytes_payload(local_store, rel_key, payload, overwrite=overwrite, conflict_label=path)
            return

        store = self._require_store(norm_scheme, container, raw_netloc=raw_netloc, uri_account=uri_account)
        self._put_bytes_payload(store, path, payload, overwrite=overwrite, conflict_label=path)

    def _stat_uri_impl(self, dfs_path: str) -> dict[str, Any] | None:
        """Stat an exact object via head(key), falling back to a bounded 2-key prefix probe."""
        assert dfs_path
        assert isinstance(dfs_path, str)
        logger.info("stat(%s)", dfs_path)
        scheme, container, path, raw_netloc, uri_account = self._split_target_uri(dfs_path)
        norm_scheme = scheme.lower()

        if norm_scheme == OFFLOAD_FS_SCHEME_FILE:
            return self._local_stat(dfs_path, path)

        self.debug(f"Checking status of scheme/container/path: {[scheme, container, path]!s}")
        store = self._resolve_store(
            norm_scheme,
            container,
            raw_netloc=raw_netloc,
            uri_account=uri_account,
            create_if_missing=not self._do_not_connect,
        )
        if store is None:
            return None

        clean_key = path.rstrip(URI_SEP)
        if clean_key and not path.endswith(URI_SEP):
            exact_size = self._head_size(store, clean_key)
            if exact_size is not None:
                return StorageObjectStat(uri=dfs_path, object_type=DFS_TYPE_FILE, length=exact_size).to_stat_dict()

        dir_prefix = f"{clean_key}{URI_SEP}" if clean_key else ""
        if self._has_prefix_entries(store, dir_prefix, limit=2):
            return StorageObjectStat(uri=dfs_path, object_type=DFS_TYPE_DIRECTORY, length=None).to_stat_dict()
        return None

    def _list_prefix_impl(self, dfs_path: str) -> list[str] | None:
        """List URIs beneath dfs_path via SyncObjectStore.list."""
        assert dfs_path
        assert isinstance(dfs_path, str)
        logger.info("list_dir(%s)", dfs_path)
        scheme, container, path, raw_netloc, uri_account = self._split_target_uri(dfs_path)
        norm_scheme = scheme.lower()

        if norm_scheme == OFFLOAD_FS_SCHEME_FILE:
            return self._local_list_dir(path)

        prefix = path if (not path or path.endswith(URI_SEP)) else path + URI_SEP
        self.debug(f"Listing contents of scheme/container/path: {[scheme, container, prefix]!s}")
        store = self._resolve_store(
            norm_scheme,
            container,
            raw_netloc=raw_netloc,
            uri_account=uri_account,
            create_if_missing=not self._do_not_connect,
        )
        if store is None:
            return None

        keys = self._list_all_keys(store, prefix)
        container_override = raw_netloc if raw_netloc and ("@" in raw_netloc or "/" in raw_netloc) else None
        return [
            self.gen_uri(scheme, container, key, container_override=container_override) for key in keys if key != prefix
        ]

    def _delete_prefix_impl(self, dfs_path: str, *, recursive: bool = False) -> bool | None:
        """Delete a single object or recursively delete a prefix in 1,000-key batches."""
        assert dfs_path
        assert isinstance(dfs_path, str)
        logger.info("delete(%s, %s)", dfs_path, recursive)
        scheme, container, path, raw_netloc, uri_account = self._split_target_uri(dfs_path)
        norm_scheme = scheme.lower()
        self.debug(f"Delete scheme/container/path: {[scheme, container, path]!s}")

        if self._dry_run:
            return True

        if norm_scheme == OFFLOAD_FS_SCHEME_FILE:
            return self._local_delete(path, recursive=recursive)

        store = self._resolve_store(
            norm_scheme,
            container,
            raw_netloc=raw_netloc,
            uri_account=uri_account,
            create_if_missing=not self._do_not_connect,
        )
        if store is None:
            return None

        clean_key = path.rstrip(URI_SEP)
        if not recursive:
            if not clean_key or self._head_size(store, clean_key) is None:
                return None
            self._delete_single_key(store, clean_key)
            return True

        prefix = f"{clean_key}{URI_SEP}" if clean_key else ""
        keys = self._collect_prefix_keys(store, prefix)
        if norm_scheme in (OFFLOAD_FS_SCHEME_ABFS, OFFLOAD_FS_SCHEME_ABFSS):
            keys.sort(key=lambda item: item.count(URI_SEP), reverse=True)
        if keys:
            for offset in range(0, len(keys), DELETE_BATCH_LIMIT):
                batch = keys[offset : offset + DELETE_BATCH_LIMIT]
                self._delete_batch(store, batch)
            return True
        if clean_key:
            self._delete_single_key(store, clean_key)
        return True

    def _local_stat(self, dfs_path: str, target_uri_path: str) -> dict[str, Any] | None:
        """Stat a local file:// URI through SyncObjectStore and directory inspection."""
        local_store = self._get_or_create_local_store()
        rel_key = self._local_relative_path(target_uri_path).rstrip(URI_SEP)
        if rel_key and not target_uri_path.endswith(URI_SEP):
            exact_size = self._head_size(local_store, rel_key)
            if exact_size is not None:
                return StorageObjectStat(uri=dfs_path, object_type=DFS_TYPE_FILE, length=exact_size).to_stat_dict()
        dir_prefix = f"{rel_key}{URI_SEP}" if rel_key else ""
        if self._has_prefix_entries(local_store, dir_prefix, limit=2) or Path(target_uri_path).is_dir():
            return StorageObjectStat(uri=dfs_path, object_type=DFS_TYPE_DIRECTORY, length=None).to_stat_dict()
        return None

    def _local_list_dir(self, target_uri_path: str) -> list[str] | None:
        """List direct child entries of a local directory path."""
        fs_path = Path(target_uri_path)
        if not fs_path.exists() or not fs_path.is_dir():
            return None
        local_store = self._get_or_create_local_store()
        rel_prefix = self._local_relative_path(target_uri_path).rstrip(URI_SEP)
        prefix = f"{rel_prefix}{URI_SEP}" if rel_prefix else ""
        objects, subprefixes = local_store.list_with_delimiter(prefix)
        entries: set[str] = {f"file://{(self._local_root / obj.path).as_posix()}" for obj in objects}
        entries.update(f"file://{(self._local_root / sub.rstrip(URI_SEP)).as_posix()}" for sub in subprefixes)
        entries.update(f"file://{child}" for child in fs_path.iterdir())
        return sorted(entries)

    def _local_delete(self, target_uri_path: str, *, recursive: bool = False) -> bool | None:
        """Delete a local file or directory tree in 1,000-key batches via SyncObjectStore."""
        local_store = self._get_or_create_local_store()
        fs_path = Path(target_uri_path)
        if not fs_path.exists():
            return True if recursive else None
        if fs_path.is_file():
            local_store.delete(self._local_relative_path(target_uri_path))
            return True
        if not recursive:
            raise GOEDfsException(f"Cannot delete directory without recursive=True: {target_uri_path}")
        rel_prefix = self._local_relative_path(target_uri_path).rstrip(URI_SEP)
        prefix = f"{rel_prefix}{URI_SEP}" if rel_prefix else ""
        rel_keys = self._collect_prefix_keys(local_store, prefix)
        for offset in range(0, len(rel_keys), DELETE_BATCH_LIMIT):
            batch = rel_keys[offset : offset + DELETE_BATCH_LIMIT]
            self._delete_batch(local_store, batch)
        for dir_path in sorted((p for p in fs_path.rglob("*") if p.is_dir()), reverse=True):
            if dir_path.exists():
                dir_path.rmdir()
        if fs_path.exists():
            fs_path.rmdir()
        return True

    def _local_relative_path(self, raw_path: str) -> str:
        """Convert an absolute filesystem path into a LocalConfig root-relative key."""
        resolved_root = self._local_root.resolve()
        resolved_target = Path(raw_path).resolve()
        try:
            rel_posix = resolved_target.relative_to(resolved_root).as_posix()
        except ValueError as exc:
            raise GOEDfsException(f"Path {raw_path!r} lies outside local storage root {self._local_root}") from exc
        return "" if rel_posix == "." else rel_posix

    def _put_bytes_payload(
        self,
        store: Any,
        key: str,
        payload: bytes,
        *,
        overwrite: bool,
        conflict_label: str,
    ) -> None:
        """Write bytes to store, raising GOEDfsException when overwrite=False conflicts."""
        target_store, qualified_key = self._unwrap_store_and_key(store, key)
        if isinstance(target_store, ObjectStoreBase):
            try:
                target_store.write_bytes_sync(qualified_key, payload, overwrite=overwrite)
            except (PreconditionError, FileExistsError) as exc:
                raise GOEDfsException(f"Cannot write to existing file: {conflict_label}") from exc
            return
        try:
            target_store.put(qualified_key, payload, if_not_exists=not overwrite)
        except (PreconditionError, FileExistsError) as exc:
            raise GOEDfsException(f"Cannot write to existing file: {conflict_label}") from exc

    def _put_file_payload(
        self,
        store: Any,
        key: str,
        local_path: str,
        *,
        overwrite: bool,
        conflict_label: str,
    ) -> None:
        """Upload local_path to store using put_file or conditional put/open_writer when overwrite=False."""
        target_store, qualified_key = self._unwrap_store_and_key(store, key)
        source = Path(local_path)
        if isinstance(target_store, ObjectStoreBase):
            try:
                target_store.write_bytes_sync(qualified_key, source.read_bytes(), overwrite=overwrite)
            except (PreconditionError, FileExistsError) as exc:
                raise GOEDfsException(f"Cannot copy file over existing file: {conflict_label}") from exc
            return
        if overwrite:
            target_store.put_file(qualified_key, source)
            return
        try:
            if source.stat().st_size <= STREAMING_UPLOAD_THRESHOLD_BYTES:
                target_store.put(qualified_key, source.read_bytes(), if_not_exists=True)
            else:
                with (
                    source.open("rb") as reader,
                    target_store.open_writer(qualified_key, if_not_exists=True) as writer,
                ):
                    shutil.copyfileobj(reader, writer, length=STREAMING_UPLOAD_THRESHOLD_BYTES)
        except (PreconditionError, FileExistsError) as exc:
            raise GOEDfsException(f"Cannot copy file over existing file: {conflict_label}") from exc

    def _download_from_store(self, store: Any, key: str, local_path: str, *, missing_label: str) -> None:
        """Download key from store into local_path via get_file."""
        target_store, qualified_key = self._unwrap_store_and_key(store, key)
        try:
            if isinstance(target_store, ObjectStoreBase):
                Path(local_path).write_bytes(target_store.read_bytes_sync(qualified_key))
            else:
                target_store.get_file(qualified_key, local_path)
        except FileNotFoundError as exc:
            raise GOEDfsException(f"Cannot download non-existent file: {missing_label}") from exc

    def _get_bytes_from_store(self, store: Any, key: str, *, missing_label: str) -> bytes:
        """Read bytes for key from store via get."""
        target_store, qualified_key = self._unwrap_store_and_key(store, key)
        try:
            if isinstance(target_store, ObjectStoreBase):
                return target_store.read_bytes_sync(qualified_key)
            raw: bytes = target_store.get(qualified_key)
            return raw
        except FileNotFoundError as exc:
            raise GOEDfsException(f"Cannot download non-existent file: {missing_label}") from exc

    def _head_size(self, store: Any, key: str) -> int | None:
        """Return exact object byte length via head(key), or None when absent."""
        target_store, qualified_key = self._unwrap_store_and_key(store, key)
        try:
            if isinstance(target_store, ObjectStoreBase):
                meta_dict = target_store.get_metadata_sync(qualified_key)
                raw_size = meta_dict.get("size", 0)
                return int(raw_size) if isinstance(raw_size, (int, float, str)) else 0
            meta: ObjectMeta = target_store.head(qualified_key)
            return int(meta.size)
        except FileNotFoundError:
            return None

    def _has_prefix_entries(self, store: Any, prefix: str, *, limit: int = 2) -> bool:
        """Probe whether at least one object exists beneath prefix using bounded list_page(limit=2)."""
        target_store, qualified_prefix = self._unwrap_store_and_key(store, prefix)
        if isinstance(target_store, ObjectStoreBase):
            return bool(target_store.list_objects_sync(prefix=qualified_prefix, max_results=limit)[:limit])
        items, _ = target_store.list_page(qualified_prefix, limit=limit)
        return bool(items)

    def _list_all_keys(self, store: Any, prefix: str) -> list[str]:
        """List all object keys matching prefix."""
        target_store, qualified_prefix, base_prefix = self._unwrap_store_with_base(store, prefix)
        if isinstance(target_store, ObjectStoreBase):
            return [str(item) for item in target_store.list_objects_sync(prefix=qualified_prefix)]
        items: list[ObjectMeta] = target_store.list(qualified_prefix)
        return [self._strip_base_prefix(item.path, base_prefix) for item in items]

    def _collect_prefix_keys(self, store: Any, prefix: str) -> list[str]:
        """Paginate matching object keys in DELETE_BATCH_LIMIT pages."""
        target_store, qualified_prefix, base_prefix = self._unwrap_store_with_base(store, prefix)
        if isinstance(target_store, ObjectStoreBase):
            return [str(item) for item in target_store.list_objects_sync(prefix=qualified_prefix)]
        collected: list[str] = []
        cursor: str | None = None
        while True:
            page, cursor = target_store.list_page(qualified_prefix, cursor=cursor, limit=DELETE_BATCH_LIMIT)
            if not page:
                break
            collected.extend(self._strip_base_prefix(item.path, base_prefix) for item in page)
            if cursor is None:
                break
        return collected

    def _delete_single_key(self, store: Any, key: str) -> None:
        """Delete a single object key from store."""
        target_store, qualified_key = self._unwrap_store_and_key(store, key)
        if isinstance(target_store, ObjectStoreBase):
            target_store.delete_sync(qualified_key)
            return
        target_store.delete(qualified_key)

    def _delete_batch(self, store: Any, batch: list[str]) -> None:
        """Delete a bounded batch of at most DELETE_BATCH_LIMIT keys via SyncObjectStore.delete."""
        target_store, _, base_prefix = self._unwrap_store_with_base(store, "")
        qualified_batch = [f"{base_prefix}/{item}".strip("/") if base_prefix else item for item in batch]
        if isinstance(target_store, ObjectStoreBase):
            for key in qualified_batch:
                target_store.delete_sync(key)
            return
        for key in qualified_batch:
            target_store.delete(key)

    def _probe_store_root(self, store: Any) -> None:
        """Issue a single-key root page probe to verify container reachability."""
        target_store, qualified_prefix = self._unwrap_store_and_key(store, "")
        if isinstance(target_store, ObjectStoreBase):
            target_store.list_objects_sync(prefix=qualified_prefix, max_results=1)
            return
        target_store.list_page(qualified_prefix, limit=1)

    def _require_store(
        self,
        scheme: str,
        container: str,
        *,
        raw_netloc: str = "",
        uri_account: str | None = None,
    ) -> Any:
        """Resolve an active store or raise GOEDfsException if disconnected or unsupported."""
        norm_scheme = scheme.lower()
        if norm_scheme not in OBJECT_STORE_SCHEMES:
            raise GOEDfsException(f"Unsupported storage scheme: {scheme}")
        store = self._resolve_store(
            norm_scheme,
            container,
            raw_netloc=raw_netloc,
            uri_account=uri_account,
            create_if_missing=not self._do_not_connect,
        )
        if store is None:
            raise GOEDfsException(f"Storage service is not connected for {scheme}://{raw_netloc or container}")
        return store

    def _resolve_store(
        self,
        scheme: str,
        container: str,
        *,
        raw_netloc: str = "",
        uri_account: str | None = None,
        create_if_missing: bool = True,
    ) -> Any:
        """Resolve an injected override, explicit store, or cached SyncObjectStore for (scheme, container)."""
        norm_scheme = scheme.lower()
        if raw_netloc:
            raw_key = f"{norm_scheme}://{raw_netloc}"
            if raw_key in self._backend_overrides:
                return self._backend_overrides[raw_key]
        if container:
            uri_key = f"{norm_scheme}://{container}"
            if uri_key in self._backend_overrides:
                return self._backend_overrides[uri_key]
        if norm_scheme in self._backend_overrides:
            return self._backend_overrides[norm_scheme]

        if (
            self._client is not None
            and self._client is not self._auto_client
            and self._client is not self._backend_store
        ):
            return self._client

        if (
            norm_scheme != OFFLOAD_FS_SCHEME_FILE
            and self._backend_store is not None
            and self._backend_store is not self._auto_backend_store
        ):
            return self._backend_store

        if norm_scheme not in OBJECT_STORE_SCHEMES or not container:
            return None

        canonical = self._canonical_store_scheme(norm_scheme)
        cache_id = f"{container}@{uri_account}" if uri_account else container
        cached = self._stores.get((canonical, cache_id))
        if cached is not None or not create_if_missing:
            return cached

        built = self._build_sync_store(norm_scheme, container, uri_account=uri_account)
        self._stores[(canonical, cache_id)] = built
        return built

    def _get_or_create_local_store(self) -> SyncObjectStore:
        """Return the cached LocalConfig SyncObjectStore rooted at self._local_root."""
        cache_key = ("file", str(self._local_root))
        existing = self._stores.get(cache_key)
        if existing is not None:
            return existing
        store = SyncObjectStore.from_config(LocalConfig(root=self._local_root, create_dirs=False))
        self._stores[cache_key] = store
        return store

    def _build_sync_store(
        self,
        scheme: str,
        container: str,
        *,
        uri_account: str | None = None,
    ) -> SyncObjectStore:
        """Construct a provider-typed SyncObjectStore for scheme and container."""
        try:
            if scheme == OFFLOAD_FS_SCHEME_GS:
                auth_opts = build_gcp_auth_options(self._config)
                token_cache = self._ensure_gcp_token_cache()
                gcs_cfg = GCSConfig(
                    bucket=container,
                    application_credentials=auth_opts.get("application_credentials_path"),
                    target_service_account=auth_opts.get("target_service_account"),
                    quota_project_id=auth_opts.get("quota_project_id"),
                    endpoint=self._config_only("gcs_endpoint"),
                )
                return SyncObjectStore.from_config(gcs_cfg, token_cache=token_cache)

            if scheme in S3_STORAGE_SCHEMES:
                region = (
                    self._config_or_env("aws_region", "AWS_REGION")
                    or self._config_or_env("s3_region", "AWS_DEFAULT_REGION")
                    or "us-east-1"
                )
                endpoint = self._config_or_env("s3_endpoint", "AWS_ENDPOINT_URL_S3") or self._config_or_env(
                    "aws_endpoint_url", "AWS_ENDPOINT_URL"
                )
                s3_cfg = S3Config(
                    bucket=container,
                    region=region,
                    endpoint=endpoint,
                    access_key_id=self._config_or_env("aws_access_key_id", "AWS_ACCESS_KEY_ID"),
                    secret_access_key=self._config_or_env("aws_secret_access_key", "AWS_SECRET_ACCESS_KEY"),
                    session_token=self._config_or_env("aws_session_token", "AWS_SESSION_TOKEN"),
                    allow_http=bool(endpoint and endpoint.startswith("http://")),
                )
                return SyncObjectStore.from_config(s3_cfg)

            if scheme in AZURE_STORAGE_SCHEMES:
                account = (
                    uri_account
                    or self._azure_account_name
                    or self._config_or_env("offload_fs_azure_account_name", "OFFLOAD_FS_AZURE_ACCOUNT_NAME")
                    or self._config_or_env("azure_storage_account", "AZURE_STORAGE_ACCOUNT_NAME")
                    or os.environ.get("AZURE_STORAGE_ACCOUNT")
                )
                if not account:
                    raise GOEDfsException("Azure storage account name is required")
                access_key = (
                    self._azure_account_key
                    or self._config_or_env("offload_fs_azure_account_key", "OFFLOAD_FS_AZURE_ACCOUNT_KEY")
                    or os.environ.get("AZURE_STORAGE_ACCESS_KEY")
                    or os.environ.get("AZURE_STORAGE_KEY")
                )
                endpoint = self._config_or_env("azure_endpoint", "AZURE_STORAGE_ENDPOINT")
                if (
                    endpoint is None
                    and self._azure_account_domain
                    and self._azure_account_domain
                    not in (
                        ".blob.core.windows.net",
                        ".dfs.core.windows.net",
                    )
                ):
                    endpoint = f"https://{account}{self._azure_account_domain}"
                az_cfg = AzureConfig(
                    container=container,
                    account=account,
                    access_key=access_key,
                    sas_token=self._config_or_env("azure_sas_token", "AZURE_STORAGE_SAS_TOKEN"),
                    tenant_id=self._config_or_env("azure_tenant_id", "AZURE_TENANT_ID"),
                    client_id=self._config_or_env("azure_client_id", "AZURE_CLIENT_ID"),
                    client_secret=self._config_or_env("azure_client_secret", "AZURE_CLIENT_SECRET"),
                    endpoint=endpoint,
                )
                return SyncObjectStore.from_config(az_cfg)

            if scheme == OFFLOAD_FS_SCHEME_OCI:
                namespace = uri_account or self._config_or_env("oci_namespace", "OCI_NAMESPACE")
                region = self._config_or_env("oci_region", "OCI_REGION") or "us-ashburn-1"
                endpoint = self._config_or_env("oci_endpoint", "OCI_ENDPOINT")
                par_token = self._config_or_env("oci_par_token", "OCI_PAR_TOKEN")
                par_url_prefix = self._config_or_env("oci_par_url_prefix", "OCI_PAR_URL_PREFIX")
                if namespace:
                    oci_cfg = OCIConfig(
                        bucket=container,
                        namespace=namespace,
                        region=region,
                        tenancy_ocid=self._config_or_env("oci_tenancy_ocid", "OCI_TENANCY_OCID"),
                        user_ocid=self._config_or_env("oci_user_ocid", "OCI_USER_OCID"),
                        fingerprint=self._config_or_env("oci_fingerprint", "OCI_FINGERPRINT"),
                        private_key_pem=self._config_or_env("oci_private_key_pem", "OCI_PRIVATE_KEY_PEM"),
                        private_key_path=self._config_or_env("oci_private_key_path", "OCI_PRIVATE_KEY_PATH"),
                        par_token=par_token,
                        par_url_prefix=par_url_prefix,
                        endpoint=endpoint,
                    )
                    return SyncObjectStore.from_config(oci_cfg)
                oci_opts: dict[str, str] = {"region": region}
                if endpoint:
                    oci_opts["endpoint"] = endpoint
                if par_token:
                    oci_opts["par_token"] = par_token
                if par_url_prefix:
                    oci_opts["par_url_prefix"] = par_url_prefix
                return SyncObjectStore(f"oci://{container}", options=oci_opts)

            if scheme == OFFLOAD_FS_SCHEME_R2:
                account_id = (
                    uri_account
                    or self._config_or_env("r2_account_id", "R2_ACCOUNT_ID")
                    or os.environ.get("CLOUDFLARE_ACCOUNT_ID")
                )
                access_key_id = self._config_or_env("r2_access_key_id", "R2_ACCESS_KEY_ID")
                secret_access_key = self._config_or_env("r2_secret_access_key", "R2_SECRET_ACCESS_KEY")
                endpoint = self._config_or_env("r2_endpoint", "R2_ENDPOINT")
                if account_id:
                    r2_cfg = R2Config(
                        bucket=container,
                        account_id=account_id,
                        access_key_id=access_key_id,
                        secret_access_key=secret_access_key,
                        jurisdiction=self._config_or_env("r2_jurisdiction", "R2_JURISDICTION"),
                        custom_domain=self._config_or_env("r2_custom_domain", "R2_CUSTOM_DOMAIN"),
                        endpoint=endpoint,
                        allow_http=bool(endpoint and endpoint.startswith("http://")),
                    )
                    return SyncObjectStore.from_config(r2_cfg)
                r2_opts: dict[str, str] = {}
                if access_key_id:
                    r2_opts["access_key_id"] = access_key_id
                if secret_access_key:
                    r2_opts["secret_access_key"] = secret_access_key
                if endpoint:
                    r2_opts["endpoint"] = endpoint
                    if endpoint.startswith("http://"):
                        r2_opts["allow_http"] = "true"
                return SyncObjectStore(f"r2://{container}", options=r2_opts or None)
        except GOEDfsException:
            raise
        except (ImproperConfigurationError, RuntimeError, ValueError, OSError) as exc:
            raise GOEDfsException(str(exc)) from exc

        raise GOEDfsException(f"Unsupported storage scheme: {scheme}")

    def _ensure_gcp_token_cache(self) -> SyncGcpTokenCache:
        """Resolve and memoize the shared SyncGcpTokenCache for GCS operations."""
        if self._gcp_token_cache is None:
            self._gcp_token_cache = build_gcp_token_cache(self._config)
        return self._gcp_token_cache

    def _config_only(self, attribute: str) -> str | None:
        """Read an optional string attribute from self._config."""
        raw = getattr(self._config, attribute, None) if self._config is not None else None
        return raw if isinstance(raw, str) and raw else None

    def _config_or_env(self, attribute: str, env_name: str) -> str | None:
        """Read an optional string setting from self._config or os.environ."""
        configured = self._config_only(attribute)
        if configured is not None:
            return configured
        env_val = os.environ.get(env_name)
        return env_val if env_val else None

    @staticmethod
    def _extract_uri_account(norm_scheme: str, raw_netloc: str) -> str | None:
        """Extract an embedded account or namespace identifier from an Azure, OCI, or R2 URI netloc."""
        if not raw_netloc:
            return None
        if norm_scheme in AZURE_STORAGE_SCHEMES:
            if norm_scheme == OFFLOAD_FS_SCHEME_ADL and "@" not in raw_netloc and "." in raw_netloc:
                return raw_netloc.split(".", maxsplit=1)[0] or None
            if "@" in raw_netloc:
                _, _, fq_host = raw_netloc.partition("@")
                return fq_host.split(".", maxsplit=1)[0] or None
        elif norm_scheme in (OFFLOAD_FS_SCHEME_OCI, OFFLOAD_FS_SCHEME_R2) and "@" in raw_netloc:
            _, _, extra = raw_netloc.partition("@")
            return extra or None
        return None

    @staticmethod
    def _canonical_store_scheme(scheme: str) -> str:
        """Map GOE scheme aliases onto canonical SyncObjectStore scheme names."""
        if scheme in S3_STORAGE_SCHEMES:
            return OFFLOAD_FS_SCHEME_S3
        if scheme in AZURE_STORAGE_SCHEMES:
            return OFFLOAD_FS_SCHEME_AZ
        return scheme

    @staticmethod
    def _unwrap_store_and_key(store: Any, key: str) -> tuple[Any, str]:
        """Unwrap ObjectStoreBackend into its underlying SyncObjectStore and base_path-qualified key."""
        if isinstance(store, ObjectStoreBackend):
            base = store.base_path
            if base:
                qualified = f"{base}/{key.lstrip('/')}".rstrip("/")
                if key.endswith(URI_SEP) and qualified:
                    qualified += URI_SEP
                return store.sync_store, qualified
            return store.sync_store, key
        return store, key

    @staticmethod
    def _unwrap_store_with_base(store: Any, prefix: str) -> tuple[Any, str, str]:
        """Unwrap ObjectStoreBackend returning (underlying_store, qualified_prefix, base_path)."""
        if isinstance(store, ObjectStoreBackend):
            base = store.base_path
            if base:
                if not prefix:
                    return store.sync_store, f"{base}/", base
                qualified = f"{base}/{prefix.lstrip('/')}"
                return store.sync_store, qualified, base
            return store.sync_store, prefix, ""
        return store, prefix, ""

    @staticmethod
    def _strip_base_prefix(path: str, base_prefix: str) -> str:
        """Strip a configured ObjectStoreBackend base_path prefix from a listed key."""
        if base_prefix and path.startswith(f"{base_prefix}/"):
            return path[len(base_prefix) + 1 :]
        return path
