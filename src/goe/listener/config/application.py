# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Listener Configuration Settings."""

from __future__ import annotations

import importlib
import os
import sys
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Literal

import msgspec

from goe.config.config_file import load_env
from goe.typing import FrozenBaseStruct

if TYPE_CHECKING:
    from goe.config.orchestration_config import OrchestrationConfig

__all__ = (
    "APP_DIR",
    "BASE_DIR",
    "CONFIG_DIR",
    "ListenerSettings",
    "get_listener_settings",
    "settings",
)

BASE_DIR: Path = Path(__file__).resolve().parent.parent.parent.parent
APP_DIR: Path = Path(BASE_DIR / "listener")
CONFIG_DIR: Path = Path(APP_DIR / "config")


class ListenerSettings(FrozenBaseStruct, frozen=True):
    """Immutable Listener runtime, HTTP, shared-memory cache, IAP, and MCP settings."""

    global_config: OrchestrationConfig | None = msgspec.field(default_factory=lambda: _get_default_global_config())

    host: str = "0.0.0.0"
    port: int = 8000
    http_workers: int = 2
    reload: bool = False
    shared_token: str | None = None
    certfile: str | None = None
    keyfile: str | None = None
    ssl_enabled: bool = False
    heartbeat_interval: int = 30
    max_log_bytes: int = 1_048_576
    topology: Literal["shm", "embedded"] = "shm"
    threads: int = 1
    drain_timeout_seconds: int = 30
    shutdown_timeout_seconds: int = 35
    confirmation_ttl_seconds: int = 300
    confirmation_secret: str | None = None
    mcp_skills_enabled: bool = True
    mcp_task_ttl_seconds: int = 3600
    cache_url: str = "shm://goe-listener-cache"
    mcp_task_cache_url: str = "shm://goe-mcp-tasks"
    enable_iap: bool = False
    jwt_audience: str | None = None
    with_workers: bool = True

    def __post_init__(self) -> None:
        if self.global_config:
            if self.global_config.listener_host:
                msgspec.structs.force_setattr(self, "host", str(self.global_config.listener_host).strip())
            if self.global_config.listener_port is not None:
                msgspec.structs.force_setattr(self, "port", int(self.global_config.listener_port))
            if self.global_config.listener_shared_token:
                msgspec.structs.force_setattr(self, "shared_token", str(self.global_config.listener_shared_token))
            if self.global_config.listener_heartbeat_interval:
                msgspec.structs.force_setattr(
                    self,
                    "heartbeat_interval",
                    int(self.global_config.listener_heartbeat_interval),
                )

        msgspec.structs.force_setattr(
            self,
            "http_workers",
            _parse_int_env("OFFLOAD_LISTENER_HTTP_WORKERS", self.http_workers, minimum=1),
        )
        msgspec.structs.force_setattr(
            self,
            "max_log_bytes",
            _parse_int_env("OFFLOAD_LISTENER_MAX_LOG_BYTES", self.max_log_bytes, minimum=1024),
        )

        env_topology = (os.environ.get("OFFLOAD_LISTENER_TOPOLOGY") or "").strip().lower()
        if env_topology in ("shm", "embedded"):
            msgspec.structs.force_setattr(self, "topology", env_topology)

        threads_val = _parse_int_env(
            "OFFLOAD_LISTENER_THREADS",
            _parse_int_env("VERTEBRA_THREADS", self.threads, minimum=1),
            minimum=1,
        )
        msgspec.structs.force_setattr(self, "threads", threads_val)

        raw_drain = (os.environ.get("OFFLOAD_LISTENER_DRAIN_TIMEOUT") or "").strip()
        raw_vtb_drain = (os.environ.get("VERTEBRA_DRAIN_TIMEOUT") or "").strip()
        raw_vtb_drain_ms = (os.environ.get("VERTEBRA_DRAIN_TIMEOUT_MS") or "").strip()
        if raw_drain.isdigit() or raw_vtb_drain.isdigit():
            drain_val = _parse_int_env(
                "OFFLOAD_LISTENER_DRAIN_TIMEOUT",
                _parse_int_env("VERTEBRA_DRAIN_TIMEOUT", self.drain_timeout_seconds, minimum=1),
                minimum=1,
            )
            msgspec.structs.force_setattr(self, "drain_timeout_seconds", drain_val)
            msgspec.structs.force_setattr(
                self,
                "shutdown_timeout_seconds",
                _parse_int_env("VERTEBRA_SHUTDOWN_TIMEOUT", max(30, drain_val + 5), minimum=drain_val),
            )
        elif raw_vtb_drain_ms.isdigit():
            drain_val = max(1, int(raw_vtb_drain_ms) // 1000)
            msgspec.structs.force_setattr(self, "drain_timeout_seconds", drain_val)
            msgspec.structs.force_setattr(
                self,
                "shutdown_timeout_seconds",
                _parse_int_env("VERTEBRA_SHUTDOWN_TIMEOUT", max(30, drain_val + 5), minimum=drain_val),
            )
        else:
            msgspec.structs.force_setattr(
                self,
                "shutdown_timeout_seconds",
                _parse_int_env(
                    "VERTEBRA_SHUTDOWN_TIMEOUT",
                    max(self.drain_timeout_seconds, self.shutdown_timeout_seconds),
                    minimum=self.drain_timeout_seconds,
                ),
            )

        msgspec.structs.force_setattr(
            self,
            "confirmation_ttl_seconds",
            _parse_int_env("OFFLOAD_LISTENER_CONFIRMATION_TTL_SECONDS", self.confirmation_ttl_seconds, minimum=30),
        )
        msgspec.structs.force_setattr(
            self,
            "confirmation_secret",
            _parse_optional_str_env("OFFLOAD_LISTENER_CONFIRMATION_SECRET", self.confirmation_secret),
        )
        msgspec.structs.force_setattr(
            self,
            "mcp_skills_enabled",
            _parse_bool_env("OFFLOAD_LISTENER_MCP_SKILLS_ENABLED", self.mcp_skills_enabled),
        )
        msgspec.structs.force_setattr(
            self,
            "mcp_task_ttl_seconds",
            _parse_int_env("OFFLOAD_LISTENER_MCP_TASK_TTL_SECONDS", self.mcp_task_ttl_seconds, minimum=60),
        )
        msgspec.structs.force_setattr(
            self,
            "cache_url",
            _parse_str_env("OFFLOAD_LISTENER_CACHE_URL", self.cache_url, fallback="shm://goe-listener-cache"),
        )
        msgspec.structs.force_setattr(
            self,
            "mcp_task_cache_url",
            _parse_str_env(
                "OFFLOAD_LISTENER_MCP_TASK_CACHE_URL",
                self.mcp_task_cache_url,
                fallback="shm://goe-mcp-tasks",
            ),
        )
        msgspec.structs.force_setattr(
            self,
            "enable_iap",
            _parse_bool_env("OFFLOAD_LISTENER_ENABLE_IAP", self.enable_iap),
        )
        msgspec.structs.force_setattr(
            self,
            "jwt_audience",
            _parse_optional_str_env("OFFLOAD_LISTENER_JWT_AUDIENCE", self.jwt_audience),
        )
        msgspec.structs.force_setattr(
            self,
            "with_workers",
            _parse_bool_env(
                "OFFLOAD_LISTENER_WITH_WORKERS",
                _parse_bool_env("VERTEBRA_WITH_WORKERS", self.with_workers),
            ),
        )

    @property
    def client_host(self) -> str:
        """Return a client-connectable host derived from the configured bind address."""
        normalized = (self.host or "").strip()
        if normalized in ("", "0.0.0.0", "::", "[::]"):
            return "127.0.0.1"
        if ":" in normalized and not normalized.startswith("["):
            return f"[{normalized}]"
        return normalized

    @property
    def base_url(self) -> str:
        """Return the base HTTP(S) URL for local probes and MCP Streamable HTTP bridging."""
        scheme = "https" if self.ssl_enabled else "http"
        return f"{scheme}://{self.client_host}:{self.port}"

    def to_server_env(self, base_env: Mapping[str, str] | None = None) -> dict[str, str]:
        """Export Vertebra server and Listener environment variables while preserving caller VERTEBRA_* keys."""
        source = dict(os.environ) if base_env is None else dict(base_env)
        vertebra_defaults: dict[str, str] = {
            "VERTEBRA_HOST": str(self.host),
            "VERTEBRA_PORT": str(self.port),
            "VERTEBRA_TOPOLOGY": str(self.topology),
            "VERTEBRA_WORKERS": str(self.http_workers),
            "VERTEBRA_THREADS": str(self.threads),
            "VERTEBRA_DRAIN_TIMEOUT": str(self.drain_timeout_seconds),
            "VERTEBRA_DRAIN_TIMEOUT_MS": str(self.drain_timeout_seconds * 1000),
            "VERTEBRA_SHUTDOWN_TIMEOUT": str(self.shutdown_timeout_seconds),
            "VERTEBRA_SHUTDOWN_TIMEOUT_MS": str(self.shutdown_timeout_seconds * 1000),
            "VERTEBRA_WITH_WORKERS": "1" if self.with_workers else "0",
        }
        for key, val in vertebra_defaults.items():
            if not source.get(key, "").strip():
                source[key] = val

        source["OFFLOAD_LISTENER_CACHE_URL"] = str(self.cache_url)
        source["OFFLOAD_LISTENER_MCP_TASK_CACHE_URL"] = str(self.mcp_task_cache_url)
        source["OFFLOAD_LISTENER_ENABLE_IAP"] = "true" if self.enable_iap else "false"
        source["OFFLOAD_LISTENER_WITH_WORKERS"] = "true" if self.with_workers else "false"
        if self.jwt_audience is not None:
            source["OFFLOAD_LISTENER_JWT_AUDIENCE"] = str(self.jwt_audience)
        if self.confirmation_secret is not None:
            source["OFFLOAD_LISTENER_CONFIRMATION_SECRET"] = str(self.confirmation_secret)

        updated_path = _prepend_executable_bin_to_path(source.get("PATH", ""))
        if updated_path or "PATH" in source:
            source["PATH"] = updated_path
        return source


@lru_cache
def get_listener_settings() -> ListenerSettings:
    """Get cached ListenerSettings."""
    return ListenerSettings()


def _parse_int_env(name: str, default: int, *, minimum: int | None = None) -> int:
    """Parse an integer environment variable, falling back to default when unset, blank, or invalid."""
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        parsed = int(raw)
    except ValueError:
        return default
    if minimum is not None:
        return max(minimum, parsed)
    return parsed


def _parse_bool_env(name: str, default: bool) -> bool:
    """Parse a boolean environment variable, falling back to default when unset or blank."""
    raw = (os.environ.get(name) or "").strip().lower()
    if not raw:
        return default
    if raw in ("1", "true", "yes", "y", "on"):
        return True
    if raw in ("0", "false", "no", "n", "off"):
        return False
    return default


def _parse_str_env(name: str, current: str, *, fallback: str) -> str:
    """Parse a non-empty string environment variable, falling back to current or fallback when blank."""
    raw = (os.environ.get(name) or "").strip()
    if raw:
        return raw
    cleaned_current = (current or "").strip()
    return cleaned_current or fallback


def _parse_optional_str_env(name: str, current: str | None) -> str | None:
    """Parse an optional string environment variable, returning None when both env and current are blank."""
    raw = (os.environ.get(name) or "").strip()
    if raw:
        return raw
    if current is None:
        return None
    cleaned_current = current.strip()
    return cleaned_current or None


def _prepend_executable_bin_to_path(existing_path: str) -> str:
    """Ensure the active Python environment bin directory is on PATH when vtb resides there.

    Inspects ``Path(sys.executable).parent`` before ``Path(sys.executable).resolve().parent``
    so symlinked virtualenv interpreters still discover ``vtb`` inside ``.venv/bin``.
    """
    candidates = [Path(sys.executable).parent]
    resolved_parent = Path(sys.executable).resolve().parent
    if resolved_parent not in candidates:
        candidates.append(resolved_parent)
    bin_dir: Path | None = None
    for candidate in candidates:
        if (candidate / "vtb").is_file() or (candidate / "vtb.exe").is_file():
            bin_dir = candidate
            break
    if bin_dir is None:
        return existing_path
    bin_str = str(bin_dir)
    parts = [part for part in existing_path.split(os.pathsep) if part]
    if bin_str in parts:
        return existing_path
    return os.pathsep.join([bin_str, *parts])


def _get_default_global_config() -> OrchestrationConfig | None:
    """Load default OrchestrationConfig without opening database connections."""
    try:
        load_env()
        mod = importlib.import_module("goe.config.orchestration_config")
        config_cls = getattr(mod, "OrchestrationConfig", None)
        if config_cls is None:
            return None
        globals().setdefault("OrchestrationConfig", config_cls)
        resolved: OrchestrationConfig = config_cls.as_defaults(do_not_connect=True)
        return resolved
    except Exception:
        return None


settings: ListenerSettings = get_listener_settings()
