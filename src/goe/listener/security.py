# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Native Vertebra SecurityPlugin, shared-token, IAP, and AgentPlugin identity configuration."""

from __future__ import annotations

import contextvars
import hmac
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import anyio
from vertebra import NotAuthorizedException
from vertebra._vertebra import Request
from vertebra.agent import CallerIdentity
from vertebra.agent.core.identity import (
    IAP_ASSERTION_HEADER,
    IapIdentitySource,
    IdentityRequest,
    extract_bearer_token,
)
from vertebra.framework.security import (
    Principal,
    RateLimitConfig,
    SecurityConfig,
    SecurityContext,
    SecurityPlugin,
)

from goe.listener.config import ListenerSettings, settings

__all__ = (
    "API_KEY_HEADER",
    "DEFAULT_RATE_LIMIT_REQUESTS",
    "DEFAULT_RATE_LIMIT_WINDOW_SECONDS",
    "PUBLIC_EXCLUDE_PATHS",
    "ListenerIdentitySource",
    "build_security_config",
    "build_security_plugin",
    "settings",
)

API_KEY_HEADER = "x-goe-console-key"
DEFAULT_RATE_LIMIT_REQUESTS = 600
DEFAULT_RATE_LIMIT_WINDOW_SECONDS = 60
_LISTENER_IDENTITY_ATTR = "_goe_listener_identity"
_REQUEST_IDENTITY: contextvars.ContextVar[tuple[Any, CallerIdentity] | None] = contextvars.ContextVar(
    "goe_listener_request_identity",
    default=None,
)
PUBLIC_EXCLUDE_PATHS: tuple[str, ...] = (
    "/api/system/status",
    "/api/system/status/",
    "/docs",
    "/schema",
    "/schema/swagger",
    "/schema/openapi.json",
    "/health",
    "/healthz",
    "/readyz",
    "/.well-known/mcp.json",
)


class ListenerIdentitySource:
    """Resolve CallerIdentity from x-goe-console-key, Bearer token, IAP assertion, or local anonymous mode."""

    def __init__(
        self,
        active_settings: ListenerSettings | None = None,
        *,
        iap_source: Any | None = None,
    ) -> None:
        """Bind optional explicit settings and Cloud Run IAP verifier."""
        self._active_settings = active_settings
        self._explicit_iap_source = iap_source
        self._cached_iap_audience: str | None = None
        self._cached_iap_source: Any | None = None

    def resolve(self, request: IdentityRequest) -> CallerIdentity | None:
        """Resolve a CallerIdentity synchronously using constant-time shared-token or IAP verification."""
        cfg = self._current_settings()
        headers = _lower_headers(request.headers)

        if cfg.enable_iap and IAP_ASSERTION_HEADER in headers:
            iap = self._resolve_iap_source(cfg)
            if iap is not None:
                iap_identity: CallerIdentity | None = iap.resolve(
                    IdentityRequest(headers=headers, peer=request.peer),
                )
                if iap_identity is not None:
                    return iap_identity
            if not cfg.shared_token:
                return None

        expected_token = cfg.shared_token
        if expected_token:
            if _matches_shared_token(headers, str(expected_token)):
                return CallerIdentity(user_id="console-client", auth_scheme="connection")
            return None

        if cfg.enable_iap:
            return None

        return CallerIdentity(user_id="local-anonymous", auth_scheme="anonymous")

    async def resolve_async(self, request: IdentityRequest) -> CallerIdentity | None:
        """Resolve a CallerIdentity asynchronously, offloading blocking IAP verification to a worker thread."""
        cfg = self._current_settings()
        headers = _lower_headers(request.headers)
        if cfg.enable_iap and IAP_ASSERTION_HEADER in headers:
            return await anyio.to_thread.run_sync(self.resolve, request)
        return self.resolve(request)

    def _current_settings(self) -> ListenerSettings:
        """Return explicit settings when provided, otherwise the active module-level listener settings."""
        return self._active_settings if self._active_settings is not None else settings

    def _resolve_iap_source(self, cfg: ListenerSettings) -> Any | None:
        """Return the configured or lazily instantiated IapIdentitySource for the active audience."""
        if self._explicit_iap_source is not None:
            return self._explicit_iap_source
        audience = cfg.jwt_audience
        if not audience:
            return None
        if self._cached_iap_source is None or self._cached_iap_audience != audience:
            self._cached_iap_source = IapIdentitySource(audience)
            self._cached_iap_audience = audience
        return self._cached_iap_source


def build_security_config(
    active_settings: ListenerSettings | None = None,
    *,
    rate_limit: RateLimitConfig | None = None,
) -> SecurityConfig:
    """Create the native Vertebra SecurityConfig for the GOE Listener application."""
    cfg = active_settings if active_settings is not None else settings
    resolved_rate_limit = (
        rate_limit
        if rate_limit is not None
        else RateLimitConfig(
            requests_per_window=DEFAULT_RATE_LIMIT_REQUESTS,
            window_seconds=DEFAULT_RATE_LIMIT_WINDOW_SECONDS,
            exclude_paths=PUBLIC_EXCLUDE_PATHS,
        )
    )
    return SecurityConfig(
        enable_iap=cfg.enable_iap,
        jwt_audience=cfg.jwt_audience,
        rate_limit=resolved_rate_limit,
        exclude_paths=PUBLIC_EXCLUDE_PATHS,
    )


def build_security_plugin(
    active_settings: ListenerSettings | None = None,
    *,
    config: SecurityConfig | None = None,
    iap_source: Any | None = None,
) -> SecurityPlugin:
    """Create the native Vertebra SecurityPlugin enforcing shared-token, IAP, rate limits, and exclusions."""
    sec_config = config if config is not None else build_security_config(active_settings)
    resolved_iap_source = iap_source
    if resolved_iap_source is None and sec_config.enable_iap:
        if not sec_config.jwt_audience:
            msg = "SecurityConfig.enable_iap requires SecurityConfig.jwt_audience"
            raise ValueError(msg)
        resolved_iap_source = IapIdentitySource(sec_config.jwt_audience)

    identity_source = ListenerIdentitySource(active_settings, iap_source=resolved_iap_source)
    auth_guard = _make_listener_auth_guard(identity_source, sec_config.exclude_paths)
    context_provider = _make_security_context_provider(identity_source)
    return SecurityPlugin(
        sec_config,
        guards=(auth_guard,),
        iap_source=resolved_iap_source,
        security_context_provider=context_provider,
    )


def _lower_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """Return a copy of HTTP headers with lowercase keys."""
    return {str(key).lower(): str(value) for key, value in headers.items()}


def _matches_shared_token(headers: Mapping[str, str], expected_token: str) -> bool:
    """Verify x-goe-console-key or Authorization: Bearer against expected_token in constant time."""
    if API_KEY_HEADER in headers:
        presented = headers[API_KEY_HEADER].strip()
        return bool(presented) and hmac.compare_digest(presented, expected_token)
    bearer_token = extract_bearer_token(headers)
    if not bearer_token:
        return False
    return hmac.compare_digest(bearer_token, expected_token)


def _is_excluded_path(path: str, exclude_paths: tuple[str, ...]) -> bool:
    """Return True when path matches an excluded route, tolerating trailing slashes and wildcard prefixes."""
    if not path or not exclude_paths:
        return False
    normalized = path.rstrip("/") or "/"
    for pattern in exclude_paths:
        if pattern.endswith("*"):
            if path.startswith(pattern[:-1]):
                return True
        elif path == pattern or normalized == (pattern.rstrip("/") or "/"):
            return True
    return False


def _principal_from_identity(identity: CallerIdentity | None) -> Principal | None:
    """Project a resolved CallerIdentity onto a Vertebra SecurityContext Principal."""
    if identity is None:
        return None
    subject = identity.user_id or identity.email or identity.client_cert_subject or "local-anonymous"
    return Principal(
        subject=subject,
        email=identity.email,
        tenant_id=identity.tenant_id,
        roles=frozenset(identity.roles),
        scopes=frozenset(identity.scopes),
        claims={"auth_scheme": identity.auth_scheme},
    )


def _store_request_identity(request: Any, identity: CallerIdentity) -> None:
    """Cache resolved CallerIdentity on request state or task-local context for single-pass request reuse."""
    _REQUEST_IDENTITY.set((request, identity))
    state = getattr(request, "state", None)
    if state is not None:
        try:
            setattr(state, _LISTENER_IDENTITY_ATTR, identity)
        except AttributeError:
            pass


def _get_cached_request_identity(request: Any) -> CallerIdentity | None:
    """Return a previously resolved CallerIdentity for the exact request object, or None on cache miss."""
    state = getattr(request, "state", None)
    if state is not None:
        state_identity = getattr(state, _LISTENER_IDENTITY_ATTR, None)
        if isinstance(state_identity, CallerIdentity):
            return state_identity
    cached = _REQUEST_IDENTITY.get()
    if cached is not None and cached[0] is request:
        return cached[1]
    return None


def _make_listener_auth_guard(
    identity_source: ListenerIdentitySource,
    exclude_paths: tuple[str, ...],
) -> Callable[[Request | None], Awaitable[bool]]:
    """Build an async request guard enforcing constant-time shared-token or IAP auth outside excluded paths."""

    async def enforce_listener_auth(request: Request | None = None) -> bool:
        """Allow OPTIONS and excluded paths; reject unauthenticated callers with HTTP 401."""
        if request is None:
            return True
        if request.method == "OPTIONS" or _is_excluded_path(request.path, exclude_paths):
            return True
        identity = await identity_source.resolve_async(IdentityRequest(headers=request.headers_dict()))
        if identity is None:
            raise NotAuthorizedException(
                detail="Could not validate credentials",
                headers={"WWW-Authenticate": "Bearer"},
            )
        _store_request_identity(request, identity)
        return True

    return enforce_listener_auth


def _make_security_context_provider(
    identity_source: ListenerIdentitySource,
) -> Callable[[Request | None], Awaitable[SecurityContext]]:
    """Build an async request-scoped SecurityContext provider reusing the guard-resolved identity."""

    async def resolve_security_context(request: Request | None = None) -> SecurityContext:
        """Construct a SecurityContext carrying the resolved Principal and request headers."""
        if request is None:
            return SecurityContext()
        headers = request.headers_dict()
        identity = _get_cached_request_identity(request)
        if identity is None:
            identity = await identity_source.resolve_async(IdentityRequest(headers=headers))
            if identity is not None:
                _store_request_identity(request, identity)
        return SecurityContext(
            principal=_principal_from_identity(identity),
            headers=headers,
        )

    return resolve_security_context
