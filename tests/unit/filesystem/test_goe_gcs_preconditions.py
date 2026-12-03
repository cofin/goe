# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Characterization of CloudStorageDfsAdapter (GCS) upload, write, and delete preconditions on SyncObjectStore."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from vertebra.storage import ObjectMeta, PutResult, SyncObjectStore

from goe.filesystem.goe_dfs import CloudStorageDfsAdapter, GOEDfsException
from goe.filesystem.storage_service import StagingStorageService
from goe.offload.offload_messages import OffloadMessages


class PreconditionSpyStore:
    """SyncObjectStore wrapper tracking exists() calls and live object keys."""

    def __init__(self, initial_keys: set[str]) -> None:
        """Seed an in-memory SyncObjectStore with initial keys."""
        self._store = SyncObjectStore.from_memory()
        for key in sorted(initial_keys):
            self._store.put(key, b"seed")
        self.exists_calls = 0

    @property
    def live_keys(self) -> set[str]:
        """Return the set of object keys currently stored."""
        return {meta.path for meta in self._store.list("")}

    def put(self, path: str, data: bytes, *, if_not_exists: bool = False, **kwargs: Any) -> PutResult:
        """Store bytes enforcing if_not_exists preconditions."""
        return self._store.put(path, data, if_not_exists=if_not_exists, **kwargs)

    def put_file(self, path: str, file_path: str | Path, **kwargs: Any) -> PutResult:
        """Upload a local file unconditionally."""
        return self._store.put_file(path, file_path, **kwargs)

    def open_writer(self, path: str, *, if_not_exists: bool = False, **kwargs: Any) -> Any:
        """Open a conditional multipart stream writer."""
        return self._store.open_writer(path, if_not_exists=if_not_exists, **kwargs)

    def get(self, path: str, **kwargs: Any) -> bytes:
        """Read raw bytes for path."""
        return self._store.get(path, **kwargs)

    def get_file(self, path: str, file_path: str | Path, **kwargs: Any) -> ObjectMeta:
        """Download path into file_path."""
        return self._store.get_file(path, file_path, **kwargs)

    def head(self, path: str) -> ObjectMeta:
        """Read object metadata for path."""
        return self._store.head(path)

    def exists(self, path: str) -> bool:
        """Record existence check and delegate to SyncObjectStore."""
        self.exists_calls += 1
        return self._store.exists(path)

    def list_page(
        self,
        prefix: str = "",
        *,
        cursor: str | None = None,
        limit: int = 1000,
    ) -> tuple[list[ObjectMeta], str | None]:
        """List a bounded page of objects matching prefix."""
        return self._store.list_page(prefix, cursor=cursor, limit=limit)

    def delete(self, path: str) -> None:
        """Delete object at path."""
        self._store.delete(path)

    def delete_many(self, paths: Sequence[str], *, batch_size: int = 1000) -> int:
        """Delete multiple objects via SyncObjectStore.delete_many."""
        return self._store.delete_many(paths, batch_size=batch_size)

    def list(self, prefix: str = "") -> list[ObjectMeta]:
        """List objects matching prefix."""
        return self._store.list(prefix)


def test_copy_without_overwrite_onto_existing_raises(tmp_path: Path) -> None:
    """No-overwrite copy onto a live object raises GOEDfsException without overwriting existing bytes."""
    local_file = tmp_path / "part-0.parquet"
    local_file.write_bytes(b"new-bytes")
    gcs, store = _build_gcs_adapter({"stage/part-0.parquet"})
    with pytest.raises(GOEDfsException, match="Cannot copy file over existing file"):
        gcs.copy_from_local(str(local_file), "gs://b/stage/part-0.parquet", overwrite=False)
    assert store.get("stage/part-0.parquet") == b"seed"


def test_copy_creates_and_overwrites(tmp_path: Path) -> None:
    """Copies create new objects and overwrite existing objects when requested."""
    part0 = tmp_path / "part-0.parquet"
    part0.write_bytes(b"replaced")
    part1 = tmp_path / "part-1.parquet"
    part1.write_bytes(b"created")
    gcs, store = _build_gcs_adapter({"stage/part-0.parquet"})
    gcs.copy_from_local(str(part1), "gs://b/stage/part-1.parquet", overwrite=False)
    gcs.copy_from_local(str(part0), "gs://b/stage/part-0.parquet", overwrite=True)
    assert store.live_keys == {"stage/part-0.parquet", "stage/part-1.parquet"}
    assert store.get("stage/part-0.parquet") == b"replaced"
    assert store.get("stage/part-1.parquet") == b"created"


def test_write_without_overwrite_onto_existing_raises() -> None:
    """No-overwrite write onto a live object raises GOEDfsException."""
    gcs, store = _build_gcs_adapter({"stage/ddl.sql"})
    with pytest.raises(GOEDfsException, match="Cannot write to existing file"):
        gcs.write("gs://b/stage/ddl.sql", "SELECT 1", overwrite=False)
    assert store.get("stage/ddl.sql") == b"seed"


def test_single_delete_returns_true_or_none() -> None:
    """Single-object delete returns True when deleted, or None when the object is absent."""
    gcs, store = _build_gcs_adapter({"stage/part-0.parquet"})
    assert gcs.delete("gs://b/stage/part-0.parquet") is True
    assert store.live_keys == set()
    assert gcs.delete("gs://b/stage/part-0.parquet") is None


def test_recursive_delete_removes_prefix() -> None:
    """Recursive delete removes every object under the prefix and returns True."""
    gcs, store = _build_gcs_adapter({"stage/t/part-0.parquet", "stage/t/part-1.parquet", "stage/other.parquet"})
    assert gcs.delete("gs://b/stage/t", recursive=True) is True
    assert store.live_keys == {"stage/other.parquet"}
    assert gcs.delete("gs://b/stage/empty", recursive=True) is True


def test_no_existence_round_trips(tmp_path: Path) -> None:
    """Conditional uploads, writes, and recursive deletes issue zero exists() calls."""
    local_file = tmp_path / "part-1.parquet"
    local_file.write_bytes(b"part-1")
    gcs, store = _build_gcs_adapter({"stage/t/part-0.parquet"})
    gcs.copy_from_local(str(local_file), "gs://b/stage/t/part-1.parquet", overwrite=False)
    gcs.write("gs://b/stage/t/ddl.sql", "SELECT 1", overwrite=False)
    gcs.delete("gs://b/stage/t", recursive=True)
    assert store.exists_calls == 0
    assert store.live_keys == set()


def _build_gcs_adapter(objects: set[str]) -> tuple[CloudStorageDfsAdapter, PreconditionSpyStore]:
    """Return an executing CloudStorageDfsAdapter backed by a PreconditionSpyStore."""
    store = PreconditionSpyStore(objects)
    service = StagingStorageService(
        OffloadMessages(),
        scheme="gs",
        dry_run=False,
        do_not_connect=True,
        backend_overrides={"gs://b": store},
    )
    adapter = CloudStorageDfsAdapter(
        OffloadMessages(),
        scheme="gs",
        dry_run=False,
        do_not_connect=True,
        storage_service=service,
    )
    return adapter, store
