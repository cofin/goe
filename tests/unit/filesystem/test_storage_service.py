# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Behavioral unit tests for StagingStorageService and CloudStorageDfsAdapter on SyncObjectStore."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from vertebra.extensions.sqlspec.storage import ObjectStoreBackend
from vertebra.storage import GCSConfig, ObjectMeta, PutResult, SyncGcpTokenCache, SyncObjectStore

from goe.filesystem.goe_dfs import (
    DFS_TYPE_DIRECTORY,
    DFS_TYPE_FILE,
    CloudStorageDfsAdapter,
    GOEDfsException,
    azure_fq_container_name,
    gen_fs_uri,
    uri_component_split,
)
from goe.filesystem.storage_service import (
    DELETE_BATCH_LIMIT,
    OFFLOAD_FS_SCHEME_OCI,
    OFFLOAD_FS_SCHEME_R2,
    StagingStorageService,
)
from goe.observability import runtime
from goe.observability.config import ObservabilitySettings
from goe.offload.offload_messages import OffloadMessages


class RecordingSyncObjectStore:
    """Thin spy delegating to an in-memory SyncObjectStore while recording storage calls."""

    def __init__(self, initial_objects: dict[str, bytes] | None = None, *, scheme: str = "memory") -> None:
        """Seed an in-memory SyncObjectStore and initialize call logs."""
        self._store = SyncObjectStore.from_memory()
        self.scheme = scheme
        for key, payload in (initial_objects or {}).items():
            self._store.put(key, payload)
        self.put_calls: list[tuple[str, bool]] = []
        self.put_kms_calls: list[str | None] = []
        self.put_file_calls: list[tuple[str, str]] = []
        self.put_file_kms_calls: list[str | None] = []
        self.open_writer_calls: list[tuple[str, bool]] = []
        self.open_writer_kms_calls: list[str | None] = []
        self.head_calls: list[str] = []
        self.exists_calls: list[str] = []
        self.list_calls: list[str] = []
        self.list_page_calls: list[tuple[str, str | None, int]] = []
        self.delete_calls: list[str] = []
        self.delete_many_calls: list[tuple[list[str], int]] = []
        self.close_calls: int = 0

    def put(self, path: str, data: bytes, *, if_not_exists: bool = False, **kwargs: Any) -> PutResult:
        """Delegate put to SyncObjectStore and record if_not_exists preconditions."""
        kms_key_name = kwargs.pop("kms_key_name", None)
        self.put_calls.append((path, if_not_exists))
        self.put_kms_calls.append(kms_key_name)
        return self._store.put(path, data, if_not_exists=if_not_exists, **kwargs)

    def put_file(self, path: str, file_path: str | Path, **kwargs: Any) -> PutResult:
        """Delegate put_file to SyncObjectStore and record arguments."""
        kms_key_name = kwargs.pop("kms_key_name", None)
        self.put_file_calls.append((path, str(file_path)))
        self.put_file_kms_calls.append(kms_key_name)
        return self._store.put_file(path, file_path, **kwargs)

    def open_writer(self, path: str, *, if_not_exists: bool = False, **kwargs: Any) -> Any:
        """Delegate open_writer to SyncObjectStore and record preconditions."""
        kms_key_name = kwargs.pop("kms_key_name", None)
        self.open_writer_calls.append((path, if_not_exists))
        self.open_writer_kms_calls.append(kms_key_name)
        return self._store.open_writer(path, if_not_exists=if_not_exists, **kwargs)

    def get(self, path: str, **kwargs: Any) -> bytes:
        """Delegate get to SyncObjectStore."""
        return self._store.get(path, **kwargs)

    def get_file(self, path: str, file_path: str | Path, **kwargs: Any) -> ObjectMeta:
        """Delegate get_file to SyncObjectStore."""
        return self._store.get_file(path, file_path, **kwargs)

    def head(self, path: str) -> ObjectMeta:
        """Delegate head to SyncObjectStore and record inspected key."""
        self.head_calls.append(path)
        return self._store.head(path)

    def exists(self, path: str) -> bool:
        """Delegate exists to SyncObjectStore and record call."""
        self.exists_calls.append(path)
        return self._store.exists(path)

    def list_page(
        self,
        prefix: str = "",
        *,
        cursor: str | None = None,
        limit: int = 1000,
    ) -> tuple[list[ObjectMeta], str | None]:
        """Delegate list_page to SyncObjectStore and record page bounds."""
        self.list_page_calls.append((prefix, cursor, limit))
        return self._store.list_page(prefix, cursor=cursor, limit=limit)

    def delete(self, path: str) -> None:
        """Delegate delete to SyncObjectStore and record deleted key."""
        self.delete_calls.append(path)
        self._store.delete(path)

    def delete_many(self, paths: Sequence[str], *, batch_size: int = 1000) -> int:
        """Delegate delete_many to SyncObjectStore and record batch payload and batch_size."""
        batch = list(paths)
        self.delete_many_calls.append((batch, batch_size))
        return self._store.delete_many(batch, batch_size=batch_size)

    def close(self) -> None:
        """Record close call and close the underlying in-memory SyncObjectStore."""
        self.close_calls += 1
        self._store.close()

    def list(self, prefix: str = "") -> list[ObjectMeta]:
        """Delegate list to SyncObjectStore and record prefix."""
        self.list_calls.append(prefix)
        return self._store.list(prefix)


@pytest.fixture
def memory_runtime() -> Iterator[runtime.ObservabilityRuntime]:
    """Configure an in-memory OpenTelemetry runtime for span assertions."""
    active = runtime.configure_observability(ObservabilitySettings(enabled=True, exporter="memory"), set_global=False)
    yield active
    runtime.shutdown_observability()


def test_local_file_round_trip_operations(tmp_path: Path) -> None:
    """StagingStorageService executes upload, download, read, write, stat, list, and delete on file:// URIs."""
    service = StagingStorageService(messages=OffloadMessages(), dry_run=False, do_not_connect=False)
    assert isinstance(service.sqlspec_store, ObjectStoreBackend)
    stage_root = tmp_path / "staging"
    stage_root.mkdir(parents=True, exist_ok=True)
    assert service.container_exists("file", str(stage_root)) is True
    assert service.container_exists("file", str(tmp_path / "absent")) is False

    source_file = tmp_path / "source.txt"
    source_file.write_bytes(b"hello-goe-storage")

    remote_uri = f"file://{stage_root}/table_a/part-0.txt"
    assert service.upload_file(str(source_file), remote_uri, overwrite=False) is True

    stat_file = service.stat_uri(remote_uri)
    assert stat_file is not None
    assert stat_file.entry_type == DFS_TYPE_FILE
    assert stat_file.length == len(b"hello-goe-storage")

    dir_uri = f"file://{stage_root}/table_a"
    stat_dir = service.stat_uri(dir_uri)
    assert stat_dir is not None
    assert stat_dir.entry_type == DFS_TYPE_DIRECTORY

    assert service.read_bytes(remote_uri) == b"hello-goe-storage"
    assert service.read_bytes(remote_uri, as_str=True) == "hello-goe-storage"

    downloaded = tmp_path / "downloaded.txt"
    service.download_file(remote_uri, str(downloaded), overwrite=False)
    assert downloaded.read_bytes() == b"hello-goe-storage"

    with pytest.raises(GOEDfsException, match="Cannot copy file over existing file"):
        service.download_file(remote_uri, str(downloaded), overwrite=False)

    second_uri = f"file://{stage_root}/table_a/part-1.txt"
    service.write_bytes(second_uri, "second-payload", overwrite=False)
    assert service.read_bytes(second_uri) == b"second-payload"

    listed = service.list_prefix(dir_uri)
    assert listed is not None
    assert len(listed) == 2

    assert service.delete_prefix(second_uri, recursive=False) is True
    assert service.stat_uri(second_uri) is None
    assert service.delete_prefix(second_uri, recursive=False) is None

    assert service.delete_prefix(dir_uri, recursive=True) is True
    assert service.stat_uri(remote_uri) is None
    assert service.stat_uri(dir_uri) is None


@pytest.mark.parametrize(
    ("scheme", "base_uri"),
    [
        ("gs", "gs://stage-bucket"),
        ("s3", "s3://stage-bucket"),
        ("s3a", "s3a://stage-bucket"),
        ("az", "az://stage-container"),
        ("abfs", "abfs://stage-container@acct.dfs.core.windows.net"),
        ("abfss", "abfss://stage-container@acct.dfs.core.windows.net"),
        ("wasb", "wasb://stage-container@acct.blob.core.windows.net"),
        ("wasbs", "wasbs://stage-container@acct.blob.core.windows.net"),
        ("adl", "adl://acct.dfs.core.windows.net/stage-container"),
        (OFFLOAD_FS_SCHEME_OCI, "oci://stage-bucket@my-tenancy"),
        (OFFLOAD_FS_SCHEME_R2, "r2://stage-bucket"),
    ],
)
def test_multicloud_round_trip_via_sync_object_store(tmp_path: Path, scheme: str, base_uri: str) -> None:
    """StagingStorageService executes full staging lifecycle across all supported cloud URI schemes."""
    store = SyncObjectStore.from_memory()
    service = StagingStorageService(
        messages=OffloadMessages(),
        scheme=scheme,
        dry_run=False,
        do_not_connect=True,
        backend_store=store,
    )
    assert isinstance(service.sqlspec_store, ObjectStoreBackend)

    local_src = tmp_path / "chunk.parquet"
    local_src.write_bytes(b"parquet-bytes")
    file_uri = f"{base_uri}/stage/sh_sales/part-0.parquet"
    dir_uri = f"{base_uri}/stage/sh_sales"

    assert service.upload_file(str(local_src), file_uri, overwrite=False) is True
    assert service.read_bytes(file_uri) == b"parquet-bytes"

    local_dst = tmp_path / f"out-{scheme}.parquet"
    service.download_file(file_uri, str(local_dst), overwrite=False)
    assert local_dst.read_bytes() == b"parquet-bytes"

    stat_obj = service.stat_uri(file_uri)
    assert stat_obj is not None
    assert stat_obj.entry_type == DFS_TYPE_FILE
    assert stat_obj.length == len(b"parquet-bytes")

    stat_dir = service.stat_uri(dir_uri)
    assert stat_dir is not None
    assert stat_dir.entry_type == DFS_TYPE_DIRECTORY

    listed = service.list_prefix(dir_uri)
    assert listed == [file_uri]
    assert service.delete_prefix(dir_uri, recursive=True) is True
    assert service.stat_uri(file_uri) is None


def test_overwrite_false_raises_on_existing_target_in_sync_object_store(tmp_path: Path) -> None:
    """upload_file and write_bytes enforce if_not_exists=True and preserve existing payloads on conflict."""
    store = RecordingSyncObjectStore({"stage/existing.parquet": b"initial"})
    service = StagingStorageService(
        messages=OffloadMessages(),
        scheme="gs",
        dry_run=False,
        do_not_connect=True,
        backend_overrides={"gs://my-bucket": store},
    )

    target_uri = "gs://my-bucket/stage/existing.parquet"
    with pytest.raises(GOEDfsException, match="Cannot write to existing file"):
        service.write_bytes(target_uri, b"updated", overwrite=False)
    assert service.read_bytes(target_uri) == b"initial"
    assert store.put_calls[-1] == ("stage/existing.parquet", True)

    local_src = tmp_path / "src.parquet"
    local_src.write_bytes(b"from-local")
    with pytest.raises(GOEDfsException, match="Cannot copy file over existing file"):
        service.upload_file(str(local_src), target_uri, overwrite=False)
    assert service.read_bytes(target_uri) == b"initial"

    assert service.upload_file(str(local_src), target_uri, overwrite=True) is True
    assert service.read_bytes(target_uri) == b"from-local"
    assert store.put_file_calls[-1] == ("stage/existing.parquet", str(local_src))


def test_stat_uri_uses_head_then_bounded_two_key_prefix_probe() -> None:
    """stat_uri probes exact keys with head(key) and bounds directory discovery to list_page(limit=2)."""
    initial = {f"stage/table/part-{i:04d}.parquet": b"abc" for i in range(1200)}
    store = RecordingSyncObjectStore(initial)
    service = StagingStorageService(
        messages=OffloadMessages(),
        scheme="gs",
        dry_run=False,
        do_not_connect=True,
        backend_overrides={"gs://my-bucket": store},
    )

    stat_file = service.stat_uri("gs://my-bucket/stage/table/part-0000.parquet")
    assert stat_file is not None
    assert stat_file.entry_type == DFS_TYPE_FILE
    assert stat_file.length == 3
    assert store.head_calls == ["stage/table/part-0000.parquet"]
    assert store.list_page_calls == []

    stat_dir = service.stat_uri("gs://my-bucket/stage/table")
    assert stat_dir is not None
    assert stat_dir.entry_type == DFS_TYPE_DIRECTORY
    assert stat_dir.length is None
    assert store.head_calls[-1] == "stage/table"
    assert store.list_page_calls == [("stage/table/", None, 2)]

    assert service.stat_uri("gs://my-bucket/stage/missing") is None


def test_delete_prefix_chunks_large_keysets_in_batches_of_1000(tmp_path: Path) -> None:
    """delete_prefix paginates 2,500 keys and invokes native delete_many(batch, batch_size=DELETE_BATCH_LIMIT)."""
    initial = {f"stage/big/part-{i:04d}.parquet": b"x" for i in range(2500)}
    initial["stage/keep/part-0000.parquet"] = b"keep"
    store = RecordingSyncObjectStore(initial)
    service = StagingStorageService(
        messages=OffloadMessages(),
        scheme="s3",
        dry_run=False,
        do_not_connect=True,
        backend_overrides={"s3://my-bucket": store},
    )

    assert DELETE_BATCH_LIMIT == 1000
    assert service.delete_prefix("s3://my-bucket/stage/big", recursive=True) is True
    assert store.delete_calls == []
    assert [(len(batch), batch_size) for batch, batch_size in store.delete_many_calls] == [
        (1000, 1000),
        (1000, 1000),
        (500, 1000),
    ]
    assert [call[2] for call in store.list_page_calls] == [1000, 1000, 1000]
    assert len(store.list("stage/big/")) == 0
    assert service.read_bytes("s3://my-bucket/stage/keep/part-0000.parquet") == b"keep"

    native_store = SyncObjectStore.from_memory()
    for idx in range(1050):
        native_store.put(f"stage/native/part-{idx:04d}.parquet", b"y")
    native_service = StagingStorageService(
        messages=OffloadMessages(),
        scheme="s3",
        dry_run=False,
        do_not_connect=True,
        backend_overrides={"s3://native-bucket": native_store},
    )
    assert native_service.delete_prefix("s3://native-bucket/stage/native", recursive=True) is True
    assert native_store.list("stage/native/") == []

    local_root = tmp_path / "local-delete-many"
    local_root.mkdir(parents=True, exist_ok=True)
    local_store = SyncObjectStore.from_local(local_root)
    for idx in range(15):
        local_store.put(f"stage/tree/sub/part-{idx:02d}.parquet", b"z")
    local_store.put("stage/keep.parquet", b"stay")
    local_store.close()
    with StagingStorageService(messages=OffloadMessages(), local_root=local_root) as local_service:
        assert local_service.delete_prefix(f"file://{local_root}/stage/tree", recursive=True) is True
        assert local_service.stat_uri(f"file://{local_root}/stage/tree") is None
        assert local_service.read_bytes(f"file://{local_root}/stage/keep.parquet") == b"stay"


def test_streaming_conditional_upload_and_container_exists(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Large conditional uploads stream via open_writer(if_not_exists=True) and container_exists probes stores."""
    monkeypatch.setattr("goe.filesystem.storage_service.STREAMING_UPLOAD_THRESHOLD_BYTES", 8)
    store = RecordingSyncObjectStore({"stage/existing.bin": b"0123456789abcdef"})
    service = StagingStorageService(
        messages=OffloadMessages(),
        scheme="r2",
        dry_run=False,
        do_not_connect=True,
        backend_overrides={"r2://bucket-a": store},
    )

    assert service.container_exists("r2", "bucket-a") is True
    assert service.container_exists("r2", "unconfigured-bucket") is False

    large_src = tmp_path / "large.bin"
    large_src.write_bytes(b"0123456789abcdef-new")

    with pytest.raises(GOEDfsException, match="Cannot copy file over existing file"):
        service.upload_file(str(large_src), "r2://bucket-a/stage/existing.bin", overwrite=False)
    assert store.get("stage/existing.bin") == b"0123456789abcdef"

    assert service.upload_file(str(large_src), "r2://bucket-a/stage/fresh.bin", overwrite=False) is True
    assert store.open_writer_calls[-1] == ("stage/fresh.bin", True)
    assert store.get("stage/fresh.bin") == b"0123456789abcdef-new"


def test_dry_run_emits_spans_and_logs_without_mutating_store(
    tmp_path: Path,
    memory_runtime: runtime.ObservabilityRuntime,
) -> None:
    """dry_run=True emits trace spans and debug messages while performing zero store mutations."""
    store = RecordingSyncObjectStore({"stage/seed.parquet": b"seed-bytes"})
    messages = OffloadMessages()
    dry_service = StagingStorageService(
        messages=messages,
        scheme="oci",
        dry_run=True,
        do_not_connect=True,
        backend_overrides={"oci://my-bucket@my-ns": store},
    )

    local_src = tmp_path / "upload.parquet"
    local_src.write_bytes(b"payload")

    assert dry_service.upload_file(str(local_src), "oci://my-bucket@my-ns/stage/new.parquet", overwrite=False) is None
    dry_service.write_bytes("oci://my-bucket@my-ns/stage/written.parquet", b"ignored", overwrite=False)
    assert dry_service.delete_prefix("oci://my-bucket@my-ns/stage/seed.parquet", recursive=False) is True

    assert store.put_calls == []
    assert store.put_file_calls == []
    assert store.delete_calls == []
    assert store.get("stage/seed.parquet") == b"seed-bytes"

    spans = memory_runtime.get_finished_spans()
    assert [span.name for span in spans] == [
        "goe.storage.gs.copy_from_local",
        "goe.storage.gs.write",
        "goe.storage.gs.delete",
    ]
    assert all(span.attributes.get("goe.storage.dry_run") is True for span in spans)
    assert spans[0].attributes.get("goe.storage.uri") == "oci://my-bucket@my-ns/stage/new.parquet"


def test_cloud_storage_dfs_adapter_emits_single_storage_span(
    memory_runtime: runtime.ObservabilityRuntime,
) -> None:
    """CloudStorageDfsAdapter delegates to StagingStorageService and emits exactly one span per call."""
    store = RecordingSyncObjectStore()
    service = StagingStorageService(
        messages=OffloadMessages(),
        scheme="gs",
        dry_run=False,
        do_not_connect=True,
        backend_overrides={"gs://span-bucket": store},
    )
    adapter = CloudStorageDfsAdapter(
        messages=OffloadMessages(),
        dry_run=False,
        do_not_connect=True,
        scheme="gs",
        storage_service=service,
    )

    adapter.write("gs://span-bucket/path/obj.parquet", b"payload", overwrite=True)
    spans = memory_runtime.get_finished_spans()
    assert len(spans) == 1
    assert spans[0].name == "goe.storage.gs.write"


@pytest.mark.parametrize(
    ("uri", "expected_split", "expected_service_split"),
    [
        ("gs://bucket/dir/file.parquet", ("gs", "bucket", "/dir/file.parquet"), ("gs", "bucket", "dir/file.parquet")),
        (
            "s3a://bucket/dir/file.parquet",
            ("s3a", "bucket", "/dir/file.parquet"),
            ("s3a", "bucket", "dir/file.parquet"),
        ),
        (
            "abfss://container@acct.dfs.core.windows.net/p",
            ("abfss", "container@acct.dfs.core.windows.net", "/p"),
            ("abfss", "container", "p"),
        ),
        (
            "oci://bucket@tenancy/stage/part.parquet",
            ("oci", "bucket@tenancy", "/stage/part.parquet"),
            ("oci", "bucket", "stage/part.parquet"),
        ),
        (
            "r2://bucket/stage/part.parquet",
            ("r2", "bucket", "/stage/part.parquet"),
            ("r2", "bucket", "stage/part.parquet"),
        ),
        (
            "file:///tmp/stage/part.parquet",
            ("file", "", "/tmp/stage/part.parquet"),
            ("file", "", "/tmp/stage/part.parquet"),
        ),
    ],
)
def test_multicloud_uri_parsing_and_normalization(
    uri: str,
    expected_split: tuple[str, str, str],
    expected_service_split: tuple[str, str, str],
) -> None:
    """uri_component_split and StagingStorageService._uri_component_split normalize supported schemes."""
    assert OFFLOAD_FS_SCHEME_OCI == "oci"
    assert OFFLOAD_FS_SCHEME_R2 == "r2"
    assert uri_component_split(uri) == expected_split
    service = StagingStorageService(messages=OffloadMessages(), do_not_connect=True)
    assert service._uri_component_split(uri) == expected_service_split


@pytest.mark.parametrize("bad_uri", ["ftp://host/path/file.parquet", "gopher://host/item"])
def test_uri_component_split_rejects_unsupported_schemes(bad_uri: str) -> None:
    """uri_component_split raises GOEDfsException on unsupported schemes such as ftp://."""
    with pytest.raises(GOEDfsException, match="Unsupported URI scheme"):
        uri_component_split(bad_uri)


def test_uri_helpers_and_sqlspec_object_store_backend_resolution(tmp_path: Path) -> None:
    """gen_fs_uri, azure_fq_container_name, and resolve_sqlspec_backend preserve storage contracts."""
    assert gen_fs_uri("stage", scheme="gs", container="bkt", backend_db="db", table_name="tbl") == (
        "gs://bkt/stage/db/tbl"
    )
    assert azure_fq_container_name("acct", "blob.core.windows.net", "cnt", scheme="wasb") == (
        "cnt@acct.blob.core.windows.net"
    )
    assert azure_fq_container_name("acct", "dfs.core.windows.net", "cnt", scheme="abfs") == (
        "cnt@acct.dfs.core.windows.net"
    )
    assert azure_fq_container_name("acct", "dfs.core.windows.net", "cnt", scheme="adl") == (
        "acct.dfs.core.windows.net/cnt"
    )
    backend = StagingStorageService.resolve_sqlspec_backend(f"file://{tmp_path}")
    assert isinstance(backend, ObjectStoreBackend)
    assert backend.protocol == "file"


@pytest.mark.parametrize(
    ("uri", "expected_option_key", "expected_option_value"),
    [
        ("abfss://cnt@myacct.dfs.core.windows.net/stage/orders", "account", "myacct"),
        ("abfs://cnt@myacct.dfs.core.windows.net/stage/orders", "account", "myacct"),
        ("adl://myacct.dfs.core.windows.net/cnt/stage/orders", "account", "myacct"),
        ("az://cnt@myacct.blob.core.windows.net/stage/orders", "account", "myacct"),
        ("azure://cnt@myacct.blob.core.windows.net/stage/orders", "account", "myacct"),
        ("wasb://cnt@myacct.blob.core.windows.net/stage/orders", "account", "myacct"),
        ("wasbs://cnt@myacct.blob.core.windows.net/stage/orders", "account", "myacct"),
        ("oci://stage-bucket@my-tenancy/stage/orders", "namespace", "my-tenancy"),
        (
            "r2://stage-bucket@0123456789abcdef0123456789abcdef/stage/orders",
            "account_id",
            "0123456789abcdef0123456789abcdef",
        ),
    ],
)
def test_resolve_sqlspec_backend_merges_uri_account_into_options(
    uri: str,
    expected_option_key: str,
    expected_option_value: str,
) -> None:
    """resolve_sqlspec_backend delegates URI coordinate normalization and option overrides to ObjectStoreBackend."""
    backend = StagingStorageService.resolve_sqlspec_backend(uri)
    try:
        assert isinstance(backend, ObjectStoreBackend)
        assert backend.base_path == "stage/orders"
        assert backend.sync_store.options.get(expected_option_key) == expected_option_value
    finally:
        backend.close()

    overridden = StagingStorageService.resolve_sqlspec_backend(
        uri,
        options={expected_option_key: "explicit-override"},
    )
    try:
        assert overridden.sync_store.options.get(expected_option_key) == "explicit-override"
    finally:
        overridden.close()


def test_resolve_sqlspec_backend_normalizes_s3a_natively() -> None:
    """resolve_sqlspec_backend delegates s3a:// normalization directly to ObjectStoreBackend."""
    backend = StagingStorageService.resolve_sqlspec_backend("s3a://stage-bucket/stage/orders")
    try:
        assert backend.protocol == "s3"
        assert backend.store_uri == "s3://stage-bucket"
        assert backend.base_path == "stage/orders"
    finally:
        backend.close()


def test_gcs_cmek_kms_key_forwarding_and_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """StagingStorageService forwards kms_key_name onto GCSConfig, validates bad keys, and forwards per-write CMEK."""
    kms_key = "projects/p/locations/us/keyRings/ring-a/cryptoKeys/key-a"
    fake_cache = SyncGcpTokenCache(
        {"allow_ambient_adc": "true", "project_id": "p"},
        ["https://www.googleapis.com/auth/cloud-platform"],
    )
    with (
        patch("goe.filesystem.storage_service.build_gcp_auth_options", return_value={"allow_ambient_adc": "true"}),
        patch("goe.filesystem.storage_service.build_gcp_token_cache", return_value=fake_cache),
    ):
        with StagingStorageService(
            messages=OffloadMessages(),
            scheme="gs",
            container="cmek-bucket",
            google_kms_key_name=kms_key,
        ) as gcs_service:
            assert isinstance(gcs_service.client, SyncObjectStore)
            assert gcs_service.client.options.get("kms_key_name") == kms_key

        split_cfg = SimpleNamespace(
            google_kms_key_ring_project="ring-proj",
            google_kms_key_ring_location="us-central1",
            google_kms_key_ring_name="ring-b",
        )
        captured_cfgs: list[GCSConfig] = []
        mem_store = SyncObjectStore.from_memory()

        def capture_from_config(cfg: GCSConfig, *, token_cache: SyncGcpTokenCache | None = None) -> SyncObjectStore:
            _ = token_cache
            captured_cfgs.append(cfg)
            return mem_store

        with patch.object(SyncObjectStore, "from_config", side_effect=capture_from_config):
            split_service = StagingStorageService(
                messages=OffloadMessages(),
                scheme="gs",
                container="cmek-split",
                google_kms_key_name="key-b",
                config=split_cfg,
            )
            split_service.close()
        assert len(captured_cfgs) == 1
        assert (
            captured_cfgs[0].kms_key_name == "projects/ring-proj/locations/us-central1/keyRings/ring-b/cryptoKeys/key-b"
        )

        with pytest.raises(GOEDfsException, match="invalid GCS kms_key_name"):
            StagingStorageService(
                messages=OffloadMessages(),
                scheme="gs",
                container="cmek-bad",
                google_kms_key_name="bad-key",
            )

    monkeypatch.setattr("goe.filesystem.storage_service.STREAMING_UPLOAD_THRESHOLD_BYTES", 8)
    spy_gcs = RecordingSyncObjectStore(scheme="gs")
    per_write_service = StagingStorageService(
        messages=OffloadMessages(),
        scheme="gs",
        do_not_connect=True,
        google_kms_key_name=kms_key,
        backend_overrides={"gs://cmek-bkt": spy_gcs},
    )
    adapter = CloudStorageDfsAdapter(
        messages=OffloadMessages(),
        scheme="gs",
        do_not_connect=True,
        storage_service=per_write_service,
    )
    adapter.write("gs://cmek-bkt/stage/inline.txt", b"hi", overwrite=False)
    small_file = tmp_path / "small.bin"
    small_file.write_bytes(b"1234")
    adapter.copy_from_local(str(small_file), "gs://cmek-bkt/stage/small.bin", overwrite=False)
    adapter.copy_from_local(str(small_file), "gs://cmek-bkt/stage/over.bin", overwrite=True)
    large_file = tmp_path / "large.bin"
    large_file.write_bytes(b"0123456789abcdef")
    adapter.copy_from_local(str(large_file), "gs://cmek-bkt/stage/large.bin", overwrite=False)

    assert spy_gcs.put_kms_calls == [kms_key, kms_key]
    assert spy_gcs.put_file_kms_calls == [kms_key]
    assert spy_gcs.open_writer_kms_calls == [kms_key]


def test_storage_service_close_and_context_manager_close_only_owned_stores(tmp_path: Path) -> None:
    """close() and context-manager exit idempotently close owned stores while leaving caller-injected stores open."""
    stage_dir = tmp_path / "owned"
    stage_dir.mkdir(parents=True, exist_ok=True)
    owned_extra = MagicMock()
    owned_auto_backend = MagicMock()
    with StagingStorageService(messages=OffloadMessages(), local_root=stage_dir) as service:
        owned_local = service._auto_client
        service._stores[("s3", "dynamic-bucket")] = owned_extra
        service._auto_backend_store = owned_auto_backend
        assert owned_local is not None

    owned_extra.close.assert_called_once_with()
    owned_auto_backend.close.assert_called_once_with()
    assert service._stores == {}
    assert service._auto_client is None
    assert service._auto_backend_store is None
    service.close()
    owned_extra.close.assert_called_once_with()
    owned_auto_backend.close.assert_called_once_with()

    injected_override = RecordingSyncObjectStore()
    injected_client = RecordingSyncObjectStore()
    injected_backend_store = RecordingSyncObjectStore()
    service_injected = StagingStorageService(
        messages=OffloadMessages(),
        scheme="gs",
        do_not_connect=True,
        client=injected_client,
        backend_store=injected_backend_store,
        backend_overrides={"gs://override-bkt": injected_override},
    )
    service_injected.close()
    assert injected_override.close_calls == 0
    assert injected_client.close_calls == 0
    assert injected_backend_store.close_calls == 0

    injected_sync_client = SyncObjectStore.from_memory()
    service_wrapped_client = StagingStorageService(
        messages=OffloadMessages(),
        scheme="gs",
        do_not_connect=True,
        client=injected_sync_client,
    )
    wrapped_backend = service_wrapped_client._auto_backend_store
    assert isinstance(wrapped_backend, ObjectStoreBackend)
    service_wrapped_client.close()
    assert wrapped_backend.closed is True
    injected_sync_client.put("probe/still-open.txt", b"ok")
    assert injected_sync_client.get("probe/still-open.txt") == b"ok"
    injected_sync_client.close()


@pytest.mark.parametrize(
    "outside_suffix",
    [
        "stage2/file.parquet",
        "stage/../stage2/file.parquet",
        "unrelated/file.parquet",
    ],
)
def test_local_relative_path_rejects_prefix_collision_and_outside_paths(
    tmp_path: Path,
    outside_suffix: str,
) -> None:
    """_local_relative_path rejects sibling prefix collisions and paths outside a non-root local_root."""
    local_root = tmp_path / "stage"
    local_root.mkdir(parents=True, exist_ok=True)
    service = StagingStorageService(messages=OffloadMessages(), local_root=local_root)
    try:
        assert service._local_relative_path(str(local_root)) == ""
        assert service._local_relative_path(str(local_root / "sub" / "part-0.parquet")) == "sub/part-0.parquet"
        outside_path = str(tmp_path / outside_suffix)
        with pytest.raises(GOEDfsException, match="outside local storage root"):
            service._local_relative_path(outside_path)
    finally:
        service.close()
