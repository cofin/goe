# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for ListenerSettings, blank numeric environment parsing, and URL normalization."""

from __future__ import annotations

from pathlib import Path

import pytest

import goe.listener.config.application as app_config_module
from goe.config.orchestration_defaults import (
    listener_heartbeat_interval_default,
    listener_host_default,
    listener_port_default,
)
from goe.listener.config.application import ListenerSettings


@pytest.mark.parametrize("raw_val", ["", "   "])
def test_orchestration_defaults_blank_and_whitespace_env_vars(
    monkeypatch: pytest.MonkeyPatch,
    raw_val: str,
) -> None:
    """Verify listener_*_default helpers in orchestration_defaults.py strip whitespace and fall back to defaults."""
    monkeypatch.setenv("OFFLOAD_LISTENER_HOST", raw_val)
    monkeypatch.setenv("OFFLOAD_LISTENER_PORT", raw_val)
    monkeypatch.setenv("OFFLOAD_LISTENER_HEARTBEAT_INTERVAL", raw_val)

    assert listener_host_default() is None
    assert listener_port_default() == 8000
    assert listener_heartbeat_interval_default() == 60


@pytest.mark.parametrize("raw_val", ["", "   "])
def test_listener_settings_blank_and_whitespace_numeric_env_vars(
    monkeypatch: pytest.MonkeyPatch,
    raw_val: str,
) -> None:
    """Verify ListenerSettings falls back to defaults when numeric environment variables are empty or whitespace."""
    monkeypatch.setenv("OFFLOAD_LISTENER_PORT", raw_val)
    monkeypatch.setenv("OFFLOAD_LISTENER_HEARTBEAT_INTERVAL", raw_val)
    monkeypatch.setenv("OFFLOAD_LISTENER_HTTP_WORKERS", raw_val)
    monkeypatch.setenv("OFFLOAD_LISTENER_MAX_LOG_BYTES", raw_val)
    monkeypatch.setenv("OFFLOAD_LISTENER_THREADS", raw_val)
    monkeypatch.setenv("OFFLOAD_LISTENER_DRAIN_TIMEOUT", raw_val)
    monkeypatch.setenv("OFFLOAD_LISTENER_CONFIRMATION_TTL_SECONDS", raw_val)
    monkeypatch.setenv("OFFLOAD_LISTENER_MCP_TASK_TTL_SECONDS", raw_val)
    monkeypatch.setenv("OFFLOAD_LISTENER_CACHE_URL", raw_val)
    monkeypatch.setenv("OFFLOAD_LISTENER_MCP_TASK_CACHE_URL", raw_val)
    monkeypatch.setenv("OFFLOAD_LISTENER_ENABLE_IAP", raw_val)
    monkeypatch.setenv("OFFLOAD_LISTENER_JWT_AUDIENCE", raw_val)
    monkeypatch.setenv("OFFLOAD_LISTENER_WITH_WORKERS", raw_val)

    cfg = ListenerSettings(global_config=None)
    assert cfg.port == 8000
    assert cfg.heartbeat_interval == 30
    assert cfg.http_workers == 2
    assert cfg.max_log_bytes == 1_048_576
    assert cfg.threads == 1
    assert cfg.drain_timeout_seconds == 30
    assert cfg.shutdown_timeout_seconds == 35
    assert cfg.confirmation_ttl_seconds == 300
    assert cfg.mcp_task_ttl_seconds == 3600
    assert cfg.cache_url == "shm://goe-listener-cache"
    assert cfg.mcp_task_cache_url == "shm://goe-mcp-tasks"
    assert cfg.enable_iap is False
    assert cfg.jwt_audience is None
    assert cfg.with_workers is True


def test_listener_settings_env_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify ListenerSettings applies valid environment overrides for MCP, cache, IAP, worker, and timeout fields."""
    monkeypatch.setenv("OFFLOAD_LISTENER_HTTP_WORKERS", "4")
    monkeypatch.setenv("OFFLOAD_LISTENER_MAX_LOG_BYTES", "2097152")
    monkeypatch.setenv("OFFLOAD_LISTENER_THREADS", "3")
    monkeypatch.setenv("OFFLOAD_LISTENER_DRAIN_TIMEOUT", "45")
    monkeypatch.setenv("OFFLOAD_LISTENER_CONFIRMATION_TTL_SECONDS", "600")
    monkeypatch.setenv("OFFLOAD_LISTENER_MCP_SKILLS_ENABLED", "false")
    monkeypatch.setenv("OFFLOAD_LISTENER_MCP_TASK_TTL_SECONDS", "7200")
    monkeypatch.setenv("OFFLOAD_LISTENER_CACHE_URL", "valkey://127.0.0.1:6379/0")
    monkeypatch.setenv("OFFLOAD_LISTENER_MCP_TASK_CACHE_URL", "valkey://127.0.0.1:6379/1")
    monkeypatch.setenv("OFFLOAD_LISTENER_ENABLE_IAP", "true")
    monkeypatch.setenv("OFFLOAD_LISTENER_JWT_AUDIENCE", "/projects/1/global/backendServices/2")
    monkeypatch.setenv("OFFLOAD_LISTENER_WITH_WORKERS", "false")

    cfg = ListenerSettings(global_config=None)
    assert cfg.http_workers == 4
    assert cfg.max_log_bytes == 2_097_152
    assert cfg.threads == 3
    assert cfg.drain_timeout_seconds == 45
    assert cfg.shutdown_timeout_seconds == 50
    assert cfg.confirmation_ttl_seconds == 600
    assert cfg.mcp_skills_enabled is False
    assert cfg.mcp_task_ttl_seconds == 7200
    assert cfg.cache_url == "valkey://127.0.0.1:6379/0"
    assert cfg.mcp_task_cache_url == "valkey://127.0.0.1:6379/1"
    assert cfg.enable_iap is True
    assert cfg.jwt_audience == "/projects/1/global/backendServices/2"
    assert cfg.with_workers is False


@pytest.mark.parametrize(
    ("host", "ssl_enabled", "expected_client_host", "expected_base_url"),
    [
        ("", False, "127.0.0.1", "http://127.0.0.1:8000"),
        ("0.0.0.0", False, "127.0.0.1", "http://127.0.0.1:8000"),
        ("::", False, "127.0.0.1", "http://127.0.0.1:8000"),
        ("::1", False, "[::1]", "http://[::1]:8000"),
        ("127.0.0.1", False, "127.0.0.1", "http://127.0.0.1:8000"),
        ("goe-listener.internal", True, "goe-listener.internal", "https://goe-listener.internal:8000"),
    ],
)
def test_listener_settings_client_host_and_base_url_normalization(
    monkeypatch: pytest.MonkeyPatch,
    host: str,
    ssl_enabled: bool,
    expected_client_host: str,
    expected_base_url: str,
) -> None:
    """Verify client_host and base_url normalize wildcard bind addresses and respect ssl_enabled."""
    monkeypatch.delenv("OFFLOAD_LISTENER_PORT", raising=False)
    monkeypatch.delenv("OFFLOAD_LISTENER_HOST", raising=False)
    cfg = ListenerSettings(global_config=None, host=host, port=8000, ssl_enabled=ssl_enabled)
    assert cfg.client_host == expected_client_host
    assert cfg.base_url == expected_base_url


def test_listener_settings_removes_unused_scaffold_symbols() -> None:
    """Verify retired symbols including to_vertebra_env are removed from ListenerSettings."""
    cfg = ListenerSettings(global_config=None)
    assert not hasattr(app_config_module, "FRONTEND_DIR")
    assert "FRONTEND_DIR" not in app_config_module.__all__
    assert not hasattr(cfg, "static_url")
    assert not hasattr(cfg, "static_path")
    assert not hasattr(cfg, "background_workers")
    assert not hasattr(cfg, "to_vertebra_env")
    assert cfg.confirmation_ttl_seconds == 300
    assert cfg.mcp_skills_enabled is True
    assert cfg.mcp_task_ttl_seconds == 3600
    assert cfg.cache_url == "shm://goe-listener-cache"
    assert cfg.mcp_task_cache_url == "shm://goe-mcp-tasks"
    assert cfg.enable_iap is False
    assert cfg.jwt_audience is None
    assert cfg.with_workers is True


def test_listener_settings_to_server_env_preserves_caller_and_exports_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify to_server_env preserves caller VERTEBRA_* keys while exporting cache, IAP, and worker fields."""
    monkeypatch.setenv("OFFLOAD_LISTENER_CACHE_URL", "shm://custom-listener-cache")
    monkeypatch.setenv("OFFLOAD_LISTENER_MCP_TASK_CACHE_URL", "shm://custom-mcp-tasks")
    monkeypatch.setenv("OFFLOAD_LISTENER_ENABLE_IAP", "true")
    monkeypatch.setenv("OFFLOAD_LISTENER_JWT_AUDIENCE", "/projects/99/global/backendServices/10")
    monkeypatch.setenv("OFFLOAD_LISTENER_WITH_WORKERS", "false")
    monkeypatch.setenv("OFFLOAD_LISTENER_TOPOLOGY", "embedded")
    monkeypatch.setenv("OFFLOAD_LISTENER_THREADS", "4")
    monkeypatch.setenv("OFFLOAD_LISTENER_DRAIN_TIMEOUT", "40")

    cfg = ListenerSettings(global_config=None, host="127.0.0.1", port=8000, http_workers=3)
    env = cfg.to_server_env(
        {
            "VERTEBRA_PORT": "9999",
            "VERTEBRA_WORKERS": "8",
            "CUSTOM_VAR": "1",
        }
    )

    assert env["VERTEBRA_HOST"] == "127.0.0.1"
    assert env["VERTEBRA_PORT"] == "9999"
    assert env["VERTEBRA_WORKERS"] == "8"
    assert env["VERTEBRA_TOPOLOGY"] == "embedded"
    assert env["VERTEBRA_THREADS"] == "4"
    assert env["VERTEBRA_DRAIN_TIMEOUT"] == "40"
    assert env["VERTEBRA_DRAIN_TIMEOUT_MS"] == "40000"
    assert env["VERTEBRA_SHUTDOWN_TIMEOUT"] == "45"
    assert env["VERTEBRA_SHUTDOWN_TIMEOUT_MS"] == "45000"
    assert env["VERTEBRA_WITH_WORKERS"] == "0"
    assert env["OFFLOAD_LISTENER_CACHE_URL"] == "shm://custom-listener-cache"
    assert env["OFFLOAD_LISTENER_MCP_TASK_CACHE_URL"] == "shm://custom-mcp-tasks"
    assert env["OFFLOAD_LISTENER_ENABLE_IAP"] == "true"
    assert env["OFFLOAD_LISTENER_JWT_AUDIENCE"] == "/projects/99/global/backendServices/10"
    assert env["OFFLOAD_LISTENER_WITH_WORKERS"] == "false"
    assert env["CUSTOM_VAR"] == "1"


def test_listener_settings_constructor_iap_and_worker_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify explicit constructor arguments for IAP, audience, cache URLs, and workers survive __post_init__."""
    monkeypatch.delenv("OFFLOAD_LISTENER_CACHE_URL", raising=False)
    monkeypatch.delenv("OFFLOAD_LISTENER_MCP_TASK_CACHE_URL", raising=False)
    monkeypatch.delenv("OFFLOAD_LISTENER_ENABLE_IAP", raising=False)
    monkeypatch.delenv("OFFLOAD_LISTENER_JWT_AUDIENCE", raising=False)
    monkeypatch.delenv("OFFLOAD_LISTENER_WITH_WORKERS", raising=False)
    monkeypatch.delenv("VERTEBRA_WITH_WORKERS", raising=False)

    cfg = ListenerSettings(
        global_config=None,
        cache_url="memory://listener",
        mcp_task_cache_url="memory://mcp-tasks",
        enable_iap=True,
        jwt_audience="/projects/1/global/backendServices/2",
        with_workers=True,
    )
    assert cfg.cache_url == "memory://listener"
    assert cfg.mcp_task_cache_url == "memory://mcp-tasks"
    assert cfg.enable_iap is True
    assert cfg.jwt_audience == "/projects/1/global/backendServices/2"
    assert cfg.with_workers is True

    env = cfg.to_server_env({})
    assert env["VERTEBRA_WITH_WORKERS"] == "1"
    assert env["OFFLOAD_LISTENER_ENABLE_IAP"] == "true"
    assert env["OFFLOAD_LISTENER_JWT_AUDIENCE"] == "/projects/1/global/backendServices/2"
    assert env["OFFLOAD_LISTENER_WITH_WORKERS"] == "true"


def test_listener_settings_confirmation_secret_and_symlinked_venv_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify confirmation_secret env override and PATH prepending for symlinked virtualenv interpreters."""
    base_dir = tmp_path / "base_python" / "bin"
    venv_dir = tmp_path / "venv" / "bin"
    base_dir.mkdir(parents=True)
    venv_dir.mkdir(parents=True)
    real_py = base_dir / "python3"
    real_py.write_text("#!/bin/sh\n", encoding="utf-8")
    symlink_py = venv_dir / "python"
    symlink_py.symlink_to(real_py)
    (venv_dir / "vtb").write_text("#!/bin/sh\n", encoding="utf-8")

    monkeypatch.setenv("OFFLOAD_LISTENER_CONFIRMATION_SECRET", "shared-hmac-secret")
    monkeypatch.setattr(app_config_module.sys, "executable", str(symlink_py))

    cfg = ListenerSettings(global_config=None)
    assert cfg.confirmation_secret == "shared-hmac-secret"

    env_without_path = cfg.to_server_env({})
    assert env_without_path["OFFLOAD_LISTENER_CONFIRMATION_SECRET"] == "shared-hmac-secret"
    assert env_without_path["PATH"] == str(venv_dir)

    env_with_path = cfg.to_server_env({"PATH": "/usr/bin"})
    assert env_with_path["PATH"].startswith(f"{venv_dir}:")


@pytest.mark.parametrize(
    ("drain_env", "shutdown_env", "expected_shutdown"),
    [
        ("15", None, 30),
        ("45", None, 50),
        ("45", "20", 45),
        ("45", "90", 90),
    ],
)
def test_listener_settings_shutdown_timeout_floor_matches_vertebra(
    monkeypatch: pytest.MonkeyPatch,
    drain_env: str,
    shutdown_env: str | None,
    expected_shutdown: int,
) -> None:
    """Verify shutdown_timeout_seconds defaults to max(30, drain + 5) and clamps explicit values >= drain."""
    monkeypatch.setenv("OFFLOAD_LISTENER_DRAIN_TIMEOUT", drain_env)
    if shutdown_env is None:
        monkeypatch.delenv("VERTEBRA_SHUTDOWN_TIMEOUT", raising=False)
    else:
        monkeypatch.setenv("VERTEBRA_SHUTDOWN_TIMEOUT", shutdown_env)
    cfg = ListenerSettings(global_config=None)
    assert cfg.drain_timeout_seconds == int(drain_env)
    assert cfg.shutdown_timeout_seconds == expected_shutdown
