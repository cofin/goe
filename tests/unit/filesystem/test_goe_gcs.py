# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Unit tests proving GCS StagingStorageService and CloudStorageDfsAdapter bind SyncGcpTokenCache and GCSConfig."""

from __future__ import annotations

from unittest import mock

from vertebra.storage import GCSConfig, SyncGcpTokenCache, SyncObjectStore

from goe.filesystem import storage_service
from goe.filesystem.goe_dfs import CloudStorageDfsAdapter
from goe.filesystem.goe_dfs_factory import get_dfs_from_options
from goe.offload.offload_messages import OffloadMessages
from tests.unit.test_functions import FAKE_ORACLE_BQ_ENV, build_mock_options


def make_token_cache() -> SyncGcpTokenCache:
    """Return a real SyncGcpTokenCache configured with synthetic non-network options."""
    return SyncGcpTokenCache(
        {"allow_ambient_adc": "true", "project_id": "job-project"},
        ["https://www.googleapis.com/auth/cloud-platform"],
        allow_ambient_adc=True,
    )


def test_gcs_storage_service_uses_resolved_auth_options_and_token_cache() -> None:
    """CloudStorageDfsAdapter builds GCSConfig and SyncObjectStore with resolved auth options and token cache."""
    config = build_mock_options(FAKE_ORACLE_BQ_ENV)
    fake_cache = make_token_cache()
    mem_store = SyncObjectStore("memory://")
    auth_options = {
        "allow_ambient_adc": "true",
        "project_id": "job-project",
        "quota_project_id": "quota-project",
        "target_service_account": "sa@job-project.iam.gserviceaccount.com",
        "application_credentials_path": "/etc/gcp/adc.json",
    }
    captured: list[tuple[GCSConfig, SyncGcpTokenCache | None]] = []

    def capture_from_config(cfg: GCSConfig, *, token_cache: SyncGcpTokenCache | None = None) -> SyncObjectStore:
        captured.append((cfg, token_cache))
        return mem_store

    with (
        mock.patch.object(storage_service, "build_gcp_auth_options", return_value=auth_options) as build_opts,
        mock.patch.object(storage_service, "build_gcp_token_cache", return_value=fake_cache) as build_cache,
        mock.patch.object(storage_service.SyncObjectStore, "from_config", side_effect=capture_from_config),
    ):
        adapter = CloudStorageDfsAdapter(OffloadMessages(), scheme="gs", container="stage-bkt", config=config)

    build_opts.assert_called_once_with(config)
    build_cache.assert_called_once_with(config)
    assert adapter.storage_service.token_cache is fake_cache
    assert len(captured) == 1
    gcs_cfg, bound_cache = captured[0]
    assert isinstance(gcs_cfg, GCSConfig)
    assert gcs_cfg.bucket == "stage-bkt"
    assert gcs_cfg.application_credentials == "/etc/gcp/adc.json"
    assert gcs_cfg.target_service_account == "sa@job-project.iam.gserviceaccount.com"
    assert gcs_cfg.quota_project_id == "quota-project"
    assert gcs_cfg.kms_key_name is None
    assert bound_cache is fake_cache


def test_gcs_adapter_without_default_container_binds_token_cache_and_resolves_bucket_lazily() -> None:
    """CloudStorageDfsAdapter without initial container resolves bucket SyncObjectStore on first URI access."""
    fake_cache = make_token_cache()
    mem_store = SyncObjectStore("memory://")
    auth_options = {"allow_ambient_adc": "true"}
    captured_buckets: list[str] = []

    def capture_from_config(cfg: GCSConfig, *, token_cache: SyncGcpTokenCache | None = None) -> SyncObjectStore:
        assert token_cache is fake_cache
        captured_buckets.append(cfg.bucket)
        return mem_store

    with (
        mock.patch.object(storage_service, "build_gcp_auth_options", return_value=auth_options),
        mock.patch.object(storage_service, "build_gcp_token_cache", return_value=fake_cache) as build_cache,
        mock.patch.object(storage_service.SyncObjectStore, "from_config", side_effect=capture_from_config),
    ):
        adapter = CloudStorageDfsAdapter(OffloadMessages(), scheme="gs")
        assert captured_buckets == []
        adapter.write("gs://dynamic-bucket/stage/file.txt", b"hello", overwrite=True)
        assert adapter.read("gs://dynamic-bucket/stage/file.txt") == b"hello"

    build_cache.assert_called_once_with(None)
    assert captured_buckets == ["dynamic-bucket"]


def test_dfs_factory_forwards_config_to_gcp_token_cache_builder() -> None:
    """get_dfs_from_options forwards config to build_gcp_token_cache when constructing the GCS adapter."""
    config = build_mock_options(FAKE_ORACLE_BQ_ENV)
    fake_cache = make_token_cache()
    mem_store = SyncObjectStore("memory://")
    captured_cfgs: list[GCSConfig] = []

    def capture_from_config(cfg: GCSConfig, *, token_cache: SyncGcpTokenCache | None = None) -> SyncObjectStore:
        _ = token_cache
        captured_cfgs.append(cfg)
        return mem_store

    with (
        mock.patch.object(storage_service, "build_gcp_auth_options", return_value={"allow_ambient_adc": "true"}),
        mock.patch.object(storage_service, "build_gcp_token_cache", return_value=fake_cache) as build_cache,
        mock.patch.object(storage_service.SyncObjectStore, "from_config", side_effect=capture_from_config),
    ):
        dfs = get_dfs_from_options(config, OffloadMessages(), dry_run=True)

    assert isinstance(dfs, CloudStorageDfsAdapter)
    build_cache.assert_called_once_with(config)
    assert len(captured_cfgs) == 1
    assert captured_cfgs[0].kms_key_name == "projects/kms-project/locations/US/keyRings/ring-name/cryptoKeys/key-name"
