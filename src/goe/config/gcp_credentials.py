# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Unified Google Cloud Application Default Credentials (ADC) and service account impersonation resolver."""

from __future__ import annotations

import os
import threading
from collections.abc import Sequence
from typing import Any, cast

import google.auth
from google.auth import compute_engine, external_account, external_account_authorized_user, impersonated_credentials
from google.auth.credentials import Credentials
from google.oauth2 import credentials as user_credentials
from google.oauth2 import service_account
from vertebra.storage import SyncGcpTokenCache

from goe.exceptions import OffloadOptionError
from goe.typing import FrozenBaseStruct

__all__ = (
    "CREDENTIAL_TYPE_AUTHORIZED_USER",
    "CREDENTIAL_TYPE_COMPUTE_ENGINE",
    "CREDENTIAL_TYPE_EXTERNAL_ACCOUNT",
    "CREDENTIAL_TYPE_IMPERSONATED",
    "CREDENTIAL_TYPE_SERVICE_ACCOUNT_KEY",
    "DEFAULT_GCP_SCOPES",
    "IMPERSONATION_LIFETIME_SECONDS",
    "GcpCredentialBundle",
    "build_gcp_auth_options",
    "build_gcp_token_cache",
    "classify_credentials",
    "clear_gcp_credentials_cache",
    "credential_principal",
    "resolve_gcloud_impersonation_principal",
    "resolve_gcp_credentials",
)

DEFAULT_GCP_SCOPES: tuple[str, ...] = ("https://www.googleapis.com/auth/cloud-platform",)
IMPERSONATION_LIFETIME_SECONDS = 3600

CREDENTIAL_TYPE_AUTHORIZED_USER = "authorized_user"
CREDENTIAL_TYPE_COMPUTE_ENGINE = "compute_engine"
CREDENTIAL_TYPE_EXTERNAL_ACCOUNT = "external_account"
CREDENTIAL_TYPE_IMPERSONATED = "impersonated_service_account"
CREDENTIAL_TYPE_SERVICE_ACCOUNT_KEY = "service_account_key"


class GcpCredentialBundle(FrozenBaseStruct, frozen=True):
    """Resolved Google Cloud credentials plus project bindings and identity metadata."""

    credentials: Credentials
    project: str | None
    quota_project: str | None
    principal: str | None
    impersonated_principal: str | None
    credential_type: str
    using_service_account_key: bool


_CacheKey = tuple[str | None, str | None, str | None, str | None, str | None, tuple[str, ...]]
_TokenCacheKey = tuple[tuple[tuple[str, str], ...], tuple[str, ...]]
_BUNDLE_CACHE: dict[_CacheKey, GcpCredentialBundle] = {}
_AUTH_OPTIONS_CACHE: dict[_CacheKey, dict[str, str]] = {}
_TOKEN_CACHE_REGISTRY: dict[_TokenCacheKey, SyncGcpTokenCache] = {}
_BUNDLE_CACHE_LOCK = threading.Lock()


def build_gcp_auth_options(
    connection_options: object | None = None,
    *,
    scopes: Sequence[str] | None = None,
) -> dict[str, str]:
    """Build Vertebra Google Cloud auth options from GOE config and environment variables."""
    target_scopes = tuple(scopes) if scopes else DEFAULT_GCP_SCOPES
    explicit_project = _config_or_env(connection_options, "google_cloud_project", "GOOGLE_CLOUD_PROJECT")
    fallback_project = _config_or_env(connection_options, "bigquery_dataset_project", "BIGQUERY_DATASET_PROJECT")
    quota_project = _config_or_env(connection_options, "google_cloud_quota_project", "GOOGLE_CLOUD_QUOTA_PROJECT")
    target_principal = _config_or_env(
        connection_options, "google_impersonate_service_account", "GOOGLE_IMPERSONATE_SERVICE_ACCOUNT"
    )
    app_creds = _config_or_env(connection_options, "google_application_credentials", "GOOGLE_APPLICATION_CREDENTIALS")
    cache_key: _CacheKey = (
        explicit_project,
        fallback_project,
        quota_project,
        target_principal,
        app_creds,
        target_scopes,
    )
    with _BUNDLE_CACHE_LOCK:
        cached = _AUTH_OPTIONS_CACHE.get(cache_key)
        if cached is not None:
            return dict(cached)
        options = _build_auth_options(
            explicit_project,
            fallback_project,
            quota_project,
            target_principal,
            app_creds,
            target_scopes,
        )
        _AUTH_OPTIONS_CACHE[cache_key] = options
        return dict(options)


def build_gcp_token_cache(
    connection_options: object | None = None,
    *,
    scopes: Sequence[str] | None = None,
) -> SyncGcpTokenCache:
    """Return a shared process-wide SyncGcpTokenCache keyed by resolved auth options and scopes."""
    target_scopes = tuple(scopes) if scopes else DEFAULT_GCP_SCOPES
    options = build_gcp_auth_options(connection_options, scopes=target_scopes)
    cache_key: _TokenCacheKey = (tuple(sorted(options.items())), target_scopes)
    with _BUNDLE_CACHE_LOCK:
        token_cache = _TOKEN_CACHE_REGISTRY.get(cache_key)
        if token_cache is None:
            try:
                token_cache = SyncGcpTokenCache(options, list(target_scopes), allow_ambient_adc=True)
            except ValueError as exc:
                if _is_impersonation_config_error(exc):
                    raise OffloadOptionError(str(exc)) from exc
                raise
            _TOKEN_CACHE_REGISTRY[cache_key] = token_cache
    return token_cache


def resolve_gcp_credentials(config: object | None = None, scopes: Sequence[str] | None = None) -> GcpCredentialBundle:
    """Resolve process-wide Google Cloud credentials from ADC with optional service account impersonation."""
    target_scopes = tuple(scopes) if scopes else DEFAULT_GCP_SCOPES
    explicit_project = _config_or_env(config, "google_cloud_project", "GOOGLE_CLOUD_PROJECT")
    fallback_project = _config_or_env(config, "bigquery_dataset_project", "BIGQUERY_DATASET_PROJECT")
    quota_project = _config_or_env(config, "google_cloud_quota_project", "GOOGLE_CLOUD_QUOTA_PROJECT")
    target_principal = _config_or_env(
        config, "google_impersonate_service_account", "GOOGLE_IMPERSONATE_SERVICE_ACCOUNT"
    )
    app_creds = _config_or_env(config, "google_application_credentials", "GOOGLE_APPLICATION_CREDENTIALS")
    cache_key: _CacheKey = (
        explicit_project,
        fallback_project,
        quota_project,
        target_principal,
        app_creds,
        target_scopes,
    )
    with _BUNDLE_CACHE_LOCK:
        bundle = _BUNDLE_CACHE.get(cache_key)
        if bundle is None:
            bundle = _build_bundle(explicit_project, fallback_project, quota_project, target_principal, target_scopes)
            _BUNDLE_CACHE[cache_key] = bundle
    return bundle


def resolve_gcloud_impersonation_principal(config: object | None = None) -> str | None:
    """Return the service account gcloud subprocesses impersonate, or None to use the active gcloud account."""
    return _config_or_env(
        config, "google_dataproc_impersonate_service_account", "GOOGLE_DATAPROC_IMPERSONATE_SERVICE_ACCOUNT"
    ) or _config_or_env(config, "google_impersonate_service_account", "GOOGLE_IMPERSONATE_SERVICE_ACCOUNT")


def clear_gcp_credentials_cache() -> None:
    """Drop every cached credential bundle, auth options mapping, and token cache."""
    with _BUNDLE_CACHE_LOCK:
        _BUNDLE_CACHE.clear()
        _AUTH_OPTIONS_CACHE.clear()
        _TOKEN_CACHE_REGISTRY.clear()


def classify_credentials(credentials: Credentials) -> str:
    """Return a stable credential type label for diagnostics, matching the ADC file type vocabulary."""
    if isinstance(credentials, impersonated_credentials.Credentials):
        return CREDENTIAL_TYPE_IMPERSONATED
    if isinstance(credentials, service_account.Credentials):
        return CREDENTIAL_TYPE_SERVICE_ACCOUNT_KEY
    if isinstance(credentials, user_credentials.Credentials):
        return CREDENTIAL_TYPE_AUTHORIZED_USER
    if isinstance(credentials, external_account.Credentials | external_account_authorized_user.Credentials):
        return CREDENTIAL_TYPE_EXTERNAL_ACCOUNT
    if isinstance(credentials, compute_engine.Credentials):
        return CREDENTIAL_TYPE_COMPUTE_ENGINE
    return type(credentials).__name__


def credential_principal(credentials: Credentials) -> str | None:
    """Return the human-readable identity behind a credential, or None when google-auth does not expose one."""
    if isinstance(credentials, user_credentials.Credentials):
        return str(credentials.account) if credentials.account else None
    email = getattr(credentials, "service_account_email", None)
    return email if isinstance(email, str) and email else None


def _build_bundle(
    explicit_project: str | None,
    fallback_project: str | None,
    quota_project: str | None,
    target_principal: str | None,
    target_scopes: tuple[str, ...],
) -> GcpCredentialBundle:
    source_credentials, adc_project = google.auth.default(scopes=list(target_scopes), quota_project_id=quota_project)
    project = explicit_project or adc_project or fallback_project
    using_key = isinstance(source_credentials, service_account.Credentials)
    if not target_principal:
        return GcpCredentialBundle(
            credentials=source_credentials,
            project=project,
            quota_project=quota_project,
            principal=credential_principal(source_credentials),
            impersonated_principal=None,
            credential_type=classify_credentials(source_credentials),
            using_service_account_key=using_key,
        )
    if isinstance(source_credentials, impersonated_credentials.Credentials):
        existing_principal = source_credentials.service_account_email
        if existing_principal != target_principal:
            raise OffloadOptionError(
                f"ADC credentials are already impersonating {existing_principal}, which conflicts with "
                f"GOOGLE_IMPERSONATE_SERVICE_ACCOUNT={target_principal}"
            )
        credentials: Credentials = source_credentials
    else:
        impersonated_cls: Any = impersonated_credentials.Credentials
        credentials = cast(
            Credentials,
            impersonated_cls(
                source_credentials=source_credentials,
                target_principal=target_principal,
                target_scopes=list(target_scopes),
                lifetime=IMPERSONATION_LIFETIME_SECONDS,
                quota_project_id=quota_project,
            ),
        )
    return GcpCredentialBundle(
        credentials=credentials,
        project=project,
        quota_project=quota_project,
        principal=target_principal,
        impersonated_principal=target_principal,
        credential_type=CREDENTIAL_TYPE_IMPERSONATED,
        using_service_account_key=using_key,
    )


def _build_auth_options(
    explicit_project: str | None,
    fallback_project: str | None,
    quota_project: str | None,
    target_principal: str | None,
    app_creds: str | None,
    target_scopes: tuple[str, ...],
) -> dict[str, str]:
    options: dict[str, str] = {"allow_ambient_adc": "true"}
    if app_creds:
        options["application_credentials_path"] = app_creds
    if quota_project:
        options["quota_project_id"] = quota_project
    if target_scopes:
        options["scopes"] = ",".join(target_scopes)
    adc_project, effective_target_principal = _probe_token_cache_metadata(
        options,
        explicit_project=explicit_project,
        target_principal=target_principal,
        target_scopes=target_scopes,
    )
    project = explicit_project or adc_project or fallback_project
    if effective_target_principal:
        options["target_service_account"] = effective_target_principal
    if project:
        options["project_id"] = project
    return options


def _probe_token_cache_metadata(
    base_options: dict[str, str],
    *,
    explicit_project: str | None,
    target_principal: str | None,
    target_scopes: tuple[str, ...],
) -> tuple[str | None, str | None]:
    if explicit_project is not None and target_principal is None:
        return None, None
    try:
        base_cache = SyncGcpTokenCache(base_options, list(target_scopes), allow_ambient_adc=True)
    except ValueError as exc:
        if _is_impersonation_config_error(exc):
            raise OffloadOptionError(str(exc)) from exc
        return None, target_principal
    resolved_project = base_cache.project_id or None
    existing_target = base_cache.target_service_account
    effective_target_principal = target_principal
    if target_principal:
        if existing_target:
            if existing_target != target_principal:
                raise OffloadOptionError(
                    f"ADC credentials are already impersonating {existing_target}, which conflicts with "
                    f"GOOGLE_IMPERSONATE_SERVICE_ACCOUNT={target_principal}"
                )
            effective_target_principal = None
        elif base_cache.has_service_account_key and base_cache.service_account_email == target_principal:
            raise OffloadOptionError(f"Service account '{target_principal}' cannot impersonate itself")
    return resolved_project, effective_target_principal


def _is_impersonation_config_error(exc: ValueError) -> bool:
    message = str(exc)
    return (
        "conflicting impersonation" in message
        or "cannot impersonate itself" in message
        or "service_account_impersonation_url" in message
    )


def _config_or_env(config: object | None, attribute: str, env_name: str) -> str | None:
    value = getattr(config, attribute, None) if config is not None else None
    if isinstance(value, str) and value:
        return value
    return os.environ.get(env_name) or None
