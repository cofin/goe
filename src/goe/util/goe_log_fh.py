# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Filesystem and cloud object-store log file handle backed by vertebra.storage.SyncObjectStore."""

from __future__ import annotations

import io
from collections.abc import Iterator
from pathlib import Path
from types import TracebackType
from typing import Any, Self, cast

from vertebra.storage import SyncObjectStore

from goe.config.gcp_credentials import build_gcp_token_cache
from goe.observability.config import ObservabilitySettings
from goe.observability.log_correlation import encode_structured_log_line
from goe.observability.runtime import get_observability_runtime, is_observability_configured

__all__ = [
    "LOG_PART_SIZE_BYTES",
    "REMOTE_LOG_SCHEMES",
    "GOELogFileHandle",
    "is_gcs_path",
    "is_remote_log_path",
    "is_valid_path_for_logs",
]

REMOTE_LOG_SCHEMES: tuple[str, ...] = ("gs://", "s3://", "az://", "oci://", "r2://")
LOG_PART_SIZE_BYTES = 8 * 1024 * 1024


def is_gcs_path(path: str | None) -> bool:
    """Return True if path is a gs:// URI."""
    return bool(path and path.startswith("gs://"))


def is_remote_log_path(path: str | None) -> bool:
    """Return True if path uses a supported remote object-store URI scheme."""
    return bool(path and path.startswith(REMOTE_LOG_SCHEMES))


def is_valid_path_for_logs(path: str | None) -> bool:
    """Return True if path is an absolute local path or a supported remote object-store URI."""
    return bool(path and (path.startswith("/") or is_remote_log_path(path)))


class GOELogFileHandle:
    """Log file handle writing text or structured JSON lines to local disk or remote object storage."""

    name: str | None = None

    def __init__(
        self,
        path: str,
        mode: str = "w",
        log_format: str | None = None,
        json_sidecar: bool | None = None,
    ) -> None:
        """Open path; log_format and json_sidecar default to active observability settings."""
        settings = (
            get_observability_runtime().settings
            if is_observability_configured()
            else ObservabilitySettings.from_env_and_config()
        )
        self.name = path
        self._closed = False
        self._stores: list[SyncObjectStore] = []
        self._fh = self._open(path, mode=mode)
        self._log_format = log_format or settings.log_format
        self._sidecar_fh: Any = None
        use_sidecar = settings.log_json_sidecar if json_sidecar is None else json_sidecar
        writable = "w" in mode or "a" in mode
        if use_sidecar and writable and self._log_format == "text":
            try:
                self._sidecar_fh = self._open(f"{path}.jsonl", mode=mode)
            except BaseException:
                self.close()
                raise

    @property
    def closed(self) -> bool:
        """Return True once the log file handle and any sidecar have been closed."""
        return self._closed

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.close()

    def __iter__(self) -> Iterator[str]:
        """Iterate over lines from the underlying file handle."""
        return cast(Iterator[str], iter(self._fh))

    def close(self) -> Any:
        """Close the primary handle, optional JSONL sidecar, and backing stores idempotently."""
        if self._closed:
            return None
        self._closed = True
        first_error: BaseException | None = None
        result: Any = None
        stores = list(self._stores)
        self._stores.clear()
        try:
            if not getattr(self._fh, "closed", False):
                try:
                    result = self._fh.close()
                except BaseException as exc:
                    if first_error is None:
                        first_error = exc
        finally:
            try:
                if self._sidecar_fh is not None and not getattr(self._sidecar_fh, "closed", False):
                    try:
                        self._sidecar_fh.close()
                    except BaseException as exc:
                        if first_error is None:
                            first_error = exc
            finally:
                for store in stores:
                    try:
                        store.close()
                    except BaseException as exc:
                        if first_error is None:
                            first_error = exc
        if first_error is not None:
            raise first_error
        return result

    def flush(self) -> None:
        """Flush buffered log output to the underlying file handle."""
        if self._closed:
            return
        self._fh.flush()
        if self._sidecar_fh is not None and not getattr(self._sidecar_fh, "closed", False):
            self._sidecar_fh.flush()

    def read(self, size: int | None = -1) -> str:
        """Read up to size characters from the underlying file handle."""
        return cast(str, self._fh.read(size))

    def readline(self, size: int = -1) -> str:
        """Read a single line from the underlying file handle."""
        return cast(str, self._fh.readline(size))

    def readlines(self, hint: int = -1) -> list[str]:
        """Read a list of lines from the underlying file handle."""
        return cast(list[str], self._fh.readlines(hint))

    def write(self, data: str) -> int:
        """Write data as text or JSON line; mirror JSON to the sidecar when enabled."""
        if self._log_format == "json":
            return int(self._fh.write(encode_structured_log_line(data)))
        written = int(self._fh.write(data))
        if self._sidecar_fh is not None:
            self._sidecar_fh.write(encode_structured_log_line(data))
        return written

    def _open(self, path: str, mode: str = "w") -> Any:
        if is_remote_log_path(path):
            scheme, _, remainder = path.partition("://")
            container, _, object_key = remainder.partition("/")
            if not container or not object_key:
                raise ValueError(f"Remote log URI must include container and object key: {path}")
            target_uri = f"{scheme}://{container}"
            if scheme == "gs":
                store = SyncObjectStore(target_uri, token_cache=build_gcp_token_cache())
            else:
                store = SyncObjectStore(target_uri)
            try:
                if "r" in mode and "w" not in mode and "a" not in mode:
                    handle: Any = io.TextIOWrapper(store.open_reader(object_key), encoding="utf-8")
                else:
                    raw_writer = store.open_writer(object_key, part_size=LOG_PART_SIZE_BYTES)
                    handle = io.TextIOWrapper(raw_writer, encoding="utf-8")
            except BaseException:
                store.close()
                raise
            self._stores.append(store)
            return handle
        return Path(path).open(mode=mode, encoding="utf-8")
