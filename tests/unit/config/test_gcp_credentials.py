# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for goe.config.gcp_credentials ADC, impersonation, and project resolution."""

from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from google.auth import impersonated_credentials
from google.oauth2 import credentials as user_credentials
from google.oauth2 import service_account
from vertebra.storage import SyncGcpTokenCache

from goe.config import gcp_credentials
from goe.config.gcp_credentials import (
    CREDENTIAL_TYPE_AUTHORIZED_USER,
    CREDENTIAL_TYPE_IMPERSONATED,
    CREDENTIAL_TYPE_SERVICE_ACCOUNT_KEY,
    DEFAULT_GCP_SCOPES,
    build_gcp_auth_options,
    build_gcp_token_cache,
    clear_gcp_credentials_cache,
    resolve_gcloud_impersonation_principal,
    resolve_gcp_credentials,
)
from goe.exceptions import OffloadOptionError
from goe.serializers import encode_json

GCP_ENV_VARS = (
    "GOOGLE_APPLICATION_CREDENTIALS",
    "GOOGLE_CLOUD_PROJECT",
    "GOOGLE_CLOUD_QUOTA_PROJECT",
    "GOOGLE_IMPERSONATE_SERVICE_ACCOUNT",
    "GOOGLE_DATAPROC_IMPERSONATE_SERVICE_ACCOUNT",
    "BIGQUERY_DATASET_PROJECT",
)
TARGET_SA = "goe-sa@target-proj.iam.gserviceaccount.com"


@pytest.fixture(autouse=True)
def isolated_gcp_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Remove ambient GCP variables and cached bundles so every test controls its own inputs."""
    for name in GCP_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    clear_gcp_credentials_cache()
    yield
    clear_gcp_credentials_cache()


def make_config(**overrides: str | None) -> SimpleNamespace:
    """Build an OrchestrationConfig stand-in exposing only the attributes the resolver reads."""
    values: dict[str, str | None] = {
        "google_cloud_project": None,
        "google_cloud_quota_project": None,
        "google_impersonate_service_account": None,
        "google_dataproc_impersonate_service_account": None,
        "bigquery_dataset_project": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def user_creds() -> user_credentials.Credentials:
    """Return an offline authorized_user credential with a known account."""
    return user_credentials.Credentials(token="token", account="dev@example.com")


def test_direct_adc_uses_explicit_project_and_quota() -> None:
    source = user_creds()
    config = make_config(google_cloud_project="cfg-proj", google_cloud_quota_project="quota-proj")
    with mock.patch.object(gcp_credentials.google.auth, "default", return_value=(source, "adc-proj")) as adc:
        bundle = resolve_gcp_credentials(config)
    adc.assert_called_once_with(scopes=list(DEFAULT_GCP_SCOPES), quota_project_id="quota-proj")
    assert bundle.credentials is source
    assert bundle.project == "cfg-proj"
    assert bundle.quota_project == "quota-proj"
    assert bundle.principal == "dev@example.com"
    assert bundle.impersonated_principal is None
    assert bundle.credential_type == CREDENTIAL_TYPE_AUTHORIZED_USER
    assert bundle.using_service_account_key is False


@pytest.mark.parametrize(
    ("config_project", "adc_project", "dataset_project", "expected"),
    [
        ("cfg-proj", "adc-proj", "bq-proj", "cfg-proj"),
        (None, "adc-proj", "bq-proj", "adc-proj"),
        (None, None, "bq-proj", "bq-proj"),
        (None, None, None, None),
    ],
)
def test_project_precedence(
    config_project: str | None, adc_project: str | None, dataset_project: str | None, expected: str | None
) -> None:
    config = make_config(google_cloud_project=config_project, bigquery_dataset_project=dataset_project)
    with mock.patch.object(gcp_credentials.google.auth, "default", return_value=(user_creds(), adc_project)):
        assert resolve_gcp_credentials(config).project == expected


def test_impersonation_wraps_source_credentials() -> None:
    config = make_config(google_impersonate_service_account=TARGET_SA, google_cloud_quota_project="quota-proj")
    with mock.patch.object(gcp_credentials.google.auth, "default", return_value=(user_creds(), "adc-proj")):
        bundle = resolve_gcp_credentials(config)
    assert isinstance(bundle.credentials, impersonated_credentials.Credentials)
    assert bundle.credentials.service_account_email == TARGET_SA
    assert bundle.credentials.quota_project_id == "quota-proj"
    assert bundle.principal == TARGET_SA
    assert bundle.impersonated_principal == TARGET_SA
    assert bundle.credential_type == CREDENTIAL_TYPE_IMPERSONATED


def test_impersonation_reads_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GOOGLE_IMPERSONATE_SERVICE_ACCOUNT", TARGET_SA)
    with mock.patch.object(gcp_credentials.google.auth, "default", return_value=(user_creds(), "adc-proj")):
        bundle = resolve_gcp_credentials()
    assert bundle.impersonated_principal == TARGET_SA


def test_already_impersonated_adc_is_not_wrapped_twice() -> None:
    adc = impersonated_credentials.Credentials(
        source_credentials=user_creds(), target_principal=TARGET_SA, target_scopes=list(DEFAULT_GCP_SCOPES)
    )
    config = make_config(google_impersonate_service_account=TARGET_SA)
    with mock.patch.object(gcp_credentials.google.auth, "default", return_value=(adc, "adc-proj")):
        bundle = resolve_gcp_credentials(config)
    assert bundle.credentials is adc


def test_already_impersonated_adc_with_different_target_raises() -> None:
    adc = impersonated_credentials.Credentials(
        source_credentials=user_creds(),
        target_principal="other-sa@proj.iam.gserviceaccount.com",
        target_scopes=list(DEFAULT_GCP_SCOPES),
    )
    config = make_config(google_impersonate_service_account=TARGET_SA)
    with (
        mock.patch.object(gcp_credentials.google.auth, "default", return_value=(adc, "adc-proj")),
        pytest.raises(OffloadOptionError, match="already impersonating"),
    ):
        resolve_gcp_credentials(config)


def test_service_account_key_is_flagged() -> None:
    key_creds = mock.Mock(spec=service_account.Credentials)
    key_creds.service_account_email = "key-sa@proj.iam.gserviceaccount.com"
    with mock.patch.object(gcp_credentials.google.auth, "default", return_value=(key_creds, "proj")):
        bundle = resolve_gcp_credentials(make_config())
    assert bundle.using_service_account_key is True
    assert bundle.credential_type == CREDENTIAL_TYPE_SERVICE_ACCOUNT_KEY
    assert bundle.principal == "key-sa@proj.iam.gserviceaccount.com"


def test_bundles_are_cached_per_inputs() -> None:
    config = make_config(google_cloud_project="cfg-proj")
    with mock.patch.object(gcp_credentials.google.auth, "default", return_value=(user_creds(), None)) as adc:
        first = resolve_gcp_credentials(config)
        second = resolve_gcp_credentials(config)
        resolve_gcp_credentials(make_config(google_cloud_project="other-proj"))
    assert first is second
    assert adc.call_count == 2


@pytest.mark.parametrize(
    ("dataproc_sa", "general_sa", "expected"),
    [
        ("dp-caller@p.iam.gserviceaccount.com", TARGET_SA, "dp-caller@p.iam.gserviceaccount.com"),
        (None, TARGET_SA, TARGET_SA),
        (None, None, None),
    ],
)
def test_resolve_gcloud_impersonation_principal(
    dataproc_sa: str | None, general_sa: str | None, expected: str | None
) -> None:
    config = make_config(
        google_dataproc_impersonate_service_account=dataproc_sa, google_impersonate_service_account=general_sa
    )
    assert resolve_gcloud_impersonation_principal(config) == expected


def test_build_gcp_auth_options_and_token_cache_bind_impersonation_and_quota(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    adc_path = tmp_path / "adc.json"
    adc_path.write_text(
        encode_json({"type": "authorized_user", "client_id": "cid", "client_secret": "csec", "refresh_token": "rtok"}),
        encoding="utf-8",
    )
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(adc_path))
    config = make_config(
        google_cloud_project="cfg-proj",
        google_cloud_quota_project="quota-proj",
        google_impersonate_service_account=TARGET_SA,
    )
    with mock.patch.object(gcp_credentials.google.auth, "default") as adc:
        options = build_gcp_auth_options(config)
        cache_one = build_gcp_token_cache(config)
        cache_two = build_gcp_token_cache(config)
    adc.assert_not_called()
    assert options == {
        "allow_ambient_adc": "true",
        "application_credentials_path": str(adc_path),
        "target_service_account": TARGET_SA,
        "quota_project_id": "quota-proj",
        "project_id": "cfg-proj",
        "scopes": DEFAULT_GCP_SCOPES[0],
    }
    assert cache_one is cache_two
    assert cache_one.project_id == "cfg-proj"
    assert cache_one.quota_project_id == "quota-proj"
    assert cache_one.target_service_account == TARGET_SA
    assert cache_one.principal == TARGET_SA


def test_build_gcp_auth_options_skips_adc_when_explicit_project_and_no_impersonation() -> None:
    """Explicit project without impersonation avoids probing ADC or calling google.auth.default()."""
    config = make_config(google_cloud_project="cfg-proj", google_cloud_quota_project="quota-proj")
    with mock.patch.object(gcp_credentials.google.auth, "default") as adc:
        options = build_gcp_auth_options(config)
        cache_one = build_gcp_token_cache(config)
        cache_two = build_gcp_token_cache(config)
    adc.assert_not_called()
    assert options == {
        "allow_ambient_adc": "true",
        "quota_project_id": "quota-proj",
        "project_id": "cfg-proj",
        "scopes": DEFAULT_GCP_SCOPES[0],
    }
    assert cache_one is cache_two


def test_build_gcp_auth_options_and_token_cache_omit_target_sa_when_adc_already_impersonates(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Real impersonated_service_account ADC omits redundant target_service_account and exposes native metadata."""
    adc_path = _write_impersonated_adc(
        tmp_path / "impersonated_adc.json",
        target_sa=TARGET_SA,
        delegates=["projects/-/serviceAccounts/delegate-sa@target-proj.iam.gserviceaccount.com"],
        quota_project_id="adc-quota-proj",
        project_id="adc-proj",
    )
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(adc_path))
    config = make_config(google_cloud_project="cfg-proj", google_impersonate_service_account=TARGET_SA)
    with mock.patch.object(gcp_credentials.google.auth, "default") as adc_default:
        options = build_gcp_auth_options(config)
        options["mutated"] = "should-not-stick"
        cached_options = build_gcp_auth_options(config)
        cache_one = build_gcp_token_cache(config)
        cache_two = build_gcp_token_cache(config)
    adc_default.assert_not_called()
    assert "target_service_account" not in cached_options
    assert cached_options == {
        "allow_ambient_adc": "true",
        "application_credentials_path": str(adc_path),
        "project_id": "cfg-proj",
        "scopes": DEFAULT_GCP_SCOPES[0],
    }
    assert cache_one is cache_two
    assert cache_one.project_id == "cfg-proj"
    assert cache_one.quota_project_id == "adc-quota-proj"
    assert cache_one.target_service_account == TARGET_SA
    assert cache_one.principal == TARGET_SA


def test_auth_options_and_bundle_caches_key_on_app_creds_and_clear_completely(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Changing GOOGLE_APPLICATION_CREDENTIALS or clearing caches forces fresh ADC resolution."""
    creds_a = _write_impersonated_adc(tmp_path / "adc_a.json", target_sa=TARGET_SA, project_id="proj-a")
    creds_b = _write_impersonated_adc(tmp_path / "adc_b.json", target_sa=TARGET_SA, project_id="proj-b")
    config = make_config(bigquery_dataset_project="bq-proj")

    with mock.patch.object(gcp_credentials.google.auth, "default", return_value=(user_creds(), "adc-proj")) as adc:
        monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(creds_a))
        opts_a = build_gcp_auth_options(config)
        opts_a_repeat = build_gcp_auth_options(config)
        bundle_a = resolve_gcp_credentials(config)
        bundle_a_repeat = resolve_gcp_credentials(config)
        assert adc.call_count == 1
        assert opts_a["project_id"] == "proj-a"
        assert opts_a == opts_a_repeat
        assert bundle_a is bundle_a_repeat

        monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(creds_b))
        opts_b = build_gcp_auth_options(config)
        bundle_b = resolve_gcp_credentials(config)
        assert adc.call_count == 2
        assert opts_b["application_credentials_path"] == str(creds_b)
        assert opts_b["project_id"] == "proj-b"
        assert bundle_b is not bundle_a

        clear_gcp_credentials_cache()
        assert resolve_gcp_credentials(config) is not bundle_b
        assert adc.call_count == 3


def test_build_gcp_token_cache_rejects_conflicting_impersonated_adc(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Conflicting GOOGLE_IMPERSONATE_SERVICE_ACCOUNT against an impersonated ADC file raises OffloadOptionError."""
    adc_path = _write_impersonated_adc(
        tmp_path / "conflict_adc.json",
        target_sa="other-sa@proj.iam.gserviceaccount.com",
    )
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(adc_path))
    config = make_config(google_impersonate_service_account=TARGET_SA)
    with pytest.raises(OffloadOptionError, match="already impersonating"):
        build_gcp_token_cache(config)


def test_sync_gcp_token_cache_native_impersonated_adc_metadata_and_conflict(tmp_path: Path) -> None:
    """SyncGcpTokenCache natively parses impersonated_service_account ADC, accepts match, and rejects conflict."""
    adc_path = _write_impersonated_adc(
        tmp_path / "native_imp.json",
        target_sa=TARGET_SA,
        delegates=["projects/-/serviceAccounts/hop-sa@target-proj.iam.gserviceaccount.com"],
        quota_project_id="qp-native",
        project_id="proj-native",
    )
    cache = SyncGcpTokenCache(
        {"application_credentials_path": str(adc_path)},
        list(DEFAULT_GCP_SCOPES),
        allow_ambient_adc=False,
    )
    assert cache.project_id == "proj-native"
    assert cache.quota_project_id == "qp-native"
    assert cache.target_service_account == TARGET_SA
    assert cache.principal == TARGET_SA

    matching = SyncGcpTokenCache(
        {"application_credentials_path": str(adc_path), "target_service_account": TARGET_SA},
        list(DEFAULT_GCP_SCOPES),
        allow_ambient_adc=False,
    )
    assert matching.target_service_account == TARGET_SA
    assert matching.principal == TARGET_SA

    with pytest.raises(ValueError, match="conflicting impersonation"):
        SyncGcpTokenCache(
            {
                "application_credentials_path": str(adc_path),
                "target_service_account": "other-sa@proj.iam.gserviceaccount.com",
            },
            list(DEFAULT_GCP_SCOPES),
            allow_ambient_adc=False,
        )


@pytest.mark.parametrize(
    ("bad_url", "expected_error"),
    [
        (
            f"https://evil.example.com/v1/projects/-/serviceAccounts/{TARGET_SA}:generateAccessToken",
            "iamcredentials.googleapis.com",
        ),
        (
            f"http://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/{TARGET_SA}:generateAccessToken",
            "requires https",
        ),
        (
            f"https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/{TARGET_SA}:signBlob",
            ":generateAccessToken",
        ),
    ],
)
def test_sync_gcp_token_cache_rejects_invalid_impersonation_url(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    bad_url: str,
    expected_error: str,
) -> None:
    """SyncGcpTokenCache enforces origin, HTTPS, and :generateAccessToken suffix on impersonation URLs."""
    adc_path = _write_impersonated_adc(tmp_path / "bad_url.json", target_sa=TARGET_SA, impersonation_url=bad_url)
    with pytest.raises(ValueError, match=expected_error):
        SyncGcpTokenCache(
            {"application_credentials_path": str(adc_path)},
            list(DEFAULT_GCP_SCOPES),
            allow_ambient_adc=False,
        )

    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(adc_path))
    with pytest.raises(OffloadOptionError, match=expected_error):
        build_gcp_token_cache(make_config(google_cloud_project="cfg-proj"))


def test_sync_gcp_token_cache_rejects_service_account_self_impersonation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """SyncGcpTokenCache and build_gcp_token_cache reject self-impersonation of a service account key."""
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = private_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("ascii")
    sa_email = "bot@sa-proj.iam.gserviceaccount.com"
    sa_path = tmp_path / "sa.json"
    sa_path.write_text(
        encode_json(
            {
                "type": "service_account",
                "project_id": "sa-proj",
                "private_key_id": "kid-1",
                "private_key": pem,
                "client_email": sa_email,
                "token_uri": "https://oauth2.googleapis.com/token",
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="cannot impersonate itself"):
        SyncGcpTokenCache(
            {"application_credentials_path": str(sa_path), "target_service_account": sa_email},
            list(DEFAULT_GCP_SCOPES),
            allow_ambient_adc=False,
        )

    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(sa_path))
    with pytest.raises(OffloadOptionError, match="cannot impersonate itself"):
        build_gcp_token_cache(make_config(google_impersonate_service_account=sa_email))


def _write_impersonated_adc(
    path: Path,
    *,
    target_sa: str,
    delegates: list[str] | None = None,
    quota_project_id: str | None = None,
    project_id: str | None = None,
    impersonation_url: str | None = None,
) -> Path:
    """Write a type=impersonated_service_account ADC JSON fixture file and return its path."""
    payload: dict[str, object] = {
        "type": "impersonated_service_account",
        "service_account_impersonation_url": impersonation_url
        or f"https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/{target_sa}:generateAccessToken",
        "source_credentials": {
            "type": "authorized_user",
            "client_id": "cid",
            "client_secret": "csec",
            "refresh_token": "rtok",
        },
    }
    if delegates is not None:
        payload["delegates"] = delegates
    if quota_project_id is not None:
        payload["quota_project_id"] = quota_project_id
    if project_id is not None:
        payload["project_id"] = project_id
    path.write_text(encode_json(payload), encoding="utf-8")
    return path
