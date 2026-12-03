# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Unit tests proving GOELogFileHandle streams remote logs via vertebra.storage.SyncObjectStore."""

from pathlib import Path
from unittest import mock

import pytest
from vertebra.storage import SyncObjectStore

from goe.util import goe_log_fh
from goe.util.goe_log_fh import GOELogFileHandle, is_gcs_path, is_valid_path_for_logs


@pytest.mark.parametrize(
    ("uri", "expected"),
    [
        ("gs://bucket-a/logs/offload.log", True),
        ("s3://bucket-a/logs/offload.log", True),
        ("az://container-a/logs/offload.log", True),
        ("oci://bucket-a/logs/offload.log", True),
        ("r2://bucket-a/logs/offload.log", True),
        ("/var/log/goe/offload.log", True),
        ("relative/offload.log", False),
        ("", False),
        (None, False),
    ],
)
def test_is_valid_path_for_logs_supports_multicloud_and_absolute_paths(uri: str | None, expected: bool) -> None:
    assert is_valid_path_for_logs(uri) is expected


def test_is_gcs_path_matches_only_gs_scheme() -> None:
    assert is_gcs_path("gs://bucket-a/logs/offload.log") is True
    assert is_gcs_path("s3://bucket-a/logs/offload.log") is False


def test_gcs_log_path_streams_text_and_jsonl_sidecar_via_sync_object_store(tmp_path: Path) -> None:
    fake_token_cache = object()

    def build_store(target: str, *, token_cache: object | None = None) -> SyncObjectStore:
        assert target == "gs://bucket-a"
        assert token_cache is fake_token_cache
        return SyncObjectStore.from_local(tmp_path)

    with (
        mock.patch.object(goe_log_fh, "build_gcp_token_cache", return_value=fake_token_cache) as token_builder,
        mock.patch.object(goe_log_fh, "SyncObjectStore", side_effect=build_store),
    ):
        with GOELogFileHandle("gs://bucket-a/logs/offload.log", json_sidecar=True) as fh:
            fh.write("step complete\n")
            fh.flush()
        fh.close()

    assert token_builder.call_count == 2
    assert (tmp_path / "logs" / "offload.log").read_text(encoding="utf-8") == "step complete\n"
    sidecar_payload = (tmp_path / "logs" / "offload.log.jsonl").read_text(encoding="utf-8")
    assert "step complete" in sidecar_payload


def test_non_gcs_remote_log_path_skips_gcp_token_cache(tmp_path: Path) -> None:
    def build_store(target: str, *, token_cache: object | None = None) -> SyncObjectStore:
        assert target == "s3://archive-bucket"
        assert token_cache is None
        return SyncObjectStore.from_local(tmp_path)

    with (
        mock.patch.object(goe_log_fh, "build_gcp_token_cache") as token_builder,
        mock.patch.object(goe_log_fh, "SyncObjectStore", side_effect=build_store),
    ):
        with GOELogFileHandle("s3://archive-bucket/runs/job.log") as fh:
            fh.write("done\n")

    token_builder.assert_not_called()
    assert (tmp_path / "runs" / "job.log").read_text(encoding="utf-8") == "done\n"


def test_local_log_path_does_not_build_token_cache(tmp_path: Path) -> None:
    log_path = tmp_path / "offload.log"
    with mock.patch.object(goe_log_fh, "build_gcp_token_cache") as token_builder:
        with GOELogFileHandle(str(log_path)) as fh:
            fh.write("line\n")
    token_builder.assert_not_called()
    assert log_path.read_text(encoding="utf-8") == "line\n"


@pytest.mark.parametrize("use_remote", [False, True], ids=["local", "remote"])
def test_log_handle_mode_r_delegates_read_methods_and_iteration(tmp_path: Path, use_remote: bool) -> None:
    """GOELogFileHandle opened with mode='r' supports read, readline, readlines, and line iteration."""
    if use_remote:
        (tmp_path / "logs").mkdir(parents=True, exist_ok=True)
        (tmp_path / "logs" / "readback.log").write_text("alpha\nbeta\ngamma\n", encoding="utf-8")
        target = "s3://archive-bucket/logs/readback.log"
    else:
        log_path = tmp_path / "readback.log"
        log_path.write_text("alpha\nbeta\ngamma\n", encoding="utf-8")
        target = str(log_path)

    def build_store(store_uri: str, *, token_cache: object | None = None) -> SyncObjectStore:
        return SyncObjectStore.from_local(tmp_path)

    with mock.patch.object(goe_log_fh, "SyncObjectStore", side_effect=build_store):
        with GOELogFileHandle(target, mode="r") as fh:
            assert fh.read(5) == "alpha"
            assert fh.readline() == "\n"
            assert fh.readlines() == ["beta\n", "gamma\n"]

        with GOELogFileHandle(target, mode="r") as fh:
            assert list(fh) == ["alpha\n", "beta\n", "gamma\n"]

        with GOELogFileHandle(target, mode="r") as fh:
            assert fh.read() == "alpha\nbeta\ngamma\n"


@pytest.mark.parametrize(
    ("mode", "failing_method"),
    [("r", "open_reader"), ("w", "open_writer")],
)
def test_remote_open_closes_store_when_stream_open_fails(mode: str, failing_method: str) -> None:
    """_open closes SyncObjectStore immediately if open_reader or open_writer raises."""
    fake_store = mock.MagicMock()
    getattr(fake_store, failing_method).side_effect = OSError(f"{failing_method} boom")

    with (
        mock.patch.object(goe_log_fh, "SyncObjectStore", return_value=fake_store),
        pytest.raises(OSError, match=f"{failing_method} boom"),
    ):
        GOELogFileHandle("s3://bucket-a/logs/fail.log", mode=mode, json_sidecar=False)

    fake_store.close.assert_called_once()


def test_init_closes_primary_handle_and_stores_when_sidecar_open_fails(tmp_path: Path) -> None:
    """When opening the JSONL sidecar fails, __init__ closes the primary handle and every opened store."""
    primary_store = mock.MagicMock()
    primary_writer = mock.MagicMock()
    primary_writer.closed = False
    primary_writer.readable.return_value = False
    primary_writer.writable.return_value = True
    primary_writer.seekable.return_value = False
    primary_store.open_writer.return_value = primary_writer

    sidecar_store = mock.MagicMock()
    sidecar_store.open_writer.side_effect = OSError("sidecar open failed")

    with (
        mock.patch.object(goe_log_fh, "SyncObjectStore", side_effect=[primary_store, sidecar_store]),
        pytest.raises(OSError, match="sidecar open failed"),
    ):
        GOELogFileHandle("s3://bucket-a/logs/job.log", mode="w", json_sidecar=True)

    primary_writer.close.assert_called_once()
    primary_store.close.assert_called_once()
    sidecar_store.close.assert_called_once()


def test_close_runs_independent_cleanup_and_reraises_first_error(tmp_path: Path) -> None:
    """A failing sidecar or store close never skips primary close or leaks remaining stores."""
    primary_handle = mock.MagicMock()
    primary_handle.closed = False
    sidecar_handle = mock.MagicMock()
    sidecar_handle.closed = False
    sidecar_handle.close.side_effect = OSError("sidecar close boom")
    store_one = mock.MagicMock()
    store_one.close.side_effect = RuntimeError("store one boom")
    store_two = mock.MagicMock()

    log_path = tmp_path / "dummy.log"
    fh = GOELogFileHandle(str(log_path), mode="w", json_sidecar=False)
    fh._fh.close()
    fh._fh = primary_handle
    fh._sidecar_fh = sidecar_handle
    fh._stores = [store_one, store_two]

    with pytest.raises(OSError, match="sidecar close boom"):
        fh.close()

    primary_handle.close.assert_called_once()
    sidecar_handle.close.assert_called_once()
    store_one.close.assert_called_once()
    store_two.close.assert_called_once()
    assert fh._stores == []
    assert fh.closed is True
    assert fh.close() is None


def test_close_prioritizes_primary_error_while_closing_sidecar_and_stores(tmp_path: Path) -> None:
    """When both primary and sidecar closes raise, close finishes cleanup and re-raises the first error."""
    primary_handle = mock.MagicMock()
    primary_handle.closed = False
    primary_handle.close.side_effect = OSError("primary close boom")
    sidecar_handle = mock.MagicMock()
    sidecar_handle.closed = False
    sidecar_handle.close.side_effect = RuntimeError("sidecar close boom")
    store = mock.MagicMock()

    log_path = tmp_path / "dummy_primary.log"
    fh = GOELogFileHandle(str(log_path), mode="w", json_sidecar=False)
    fh._fh.close()
    fh._fh = primary_handle
    fh._sidecar_fh = sidecar_handle
    fh._stores = [store]

    with pytest.raises(OSError, match="primary close boom"):
        fh.close()

    primary_handle.close.assert_called_once()
    sidecar_handle.close.assert_called_once()
    store.close.assert_called_once()
    assert fh._stores == []
