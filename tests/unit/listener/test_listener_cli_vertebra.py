# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Unit tests verifying Vertebra CLI process launch contracts and legacy ASGI removal."""

from __future__ import annotations

import importlib.util
import inspect
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from click.testing import CliRunner

import goe.cli.commands.listener as listener_cmd
import goe.listener.app as listener_app_module
from goe.cli.main import cli
from goe.listener.runtime import ListenerRuntimeError, ListenerRuntimeReport, RuntimeCriterionResult


def test_retired_asgi_and_legacy_listener_modules_removed() -> None:
    """Verify retired asgi.py, server.py, __main__.py, and vertebra_gate.py modules and references are removed."""
    assert importlib.util.find_spec("goe.listener.asgi") is None

    listener_root = Path(listener_app_module.__file__).resolve().parent
    assert not (listener_root / "asgi.py").exists()
    assert not (listener_root / "server.py").exists()
    assert not (listener_root / "__main__.py").exists()
    assert not (listener_root / "vertebra_gate.py").exists()

    app_source = inspect.getsource(listener_app_module).lower()
    cmd_source = inspect.getsource(listener_cmd).lower()
    assert "granian" not in app_source
    assert "granian" not in cmd_source
    assert "httpx2" not in cmd_source
    assert "litestar_mcp" not in cmd_source
    assert "goe.listener.asgi" not in cmd_source
    assert "vertebra_gate" not in cmd_source


@patch("goe.cli.commands.listener.os.execvpe")
@patch("goe.cli.commands.listener.verify_listener_runtime")
def test_listener_start_uses_native_vtb_launch_command(
    mock_verify: MagicMock,
    mock_execvpe: MagicMock,
) -> None:
    """Verify goe listener start emits native vtb run argv without ASGI flags and exports to_server_env."""
    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["listener", "start", "--host", "0.0.0.0", "--port", "8080", "--workers", "2", "--no-workers"],
    )
    assert result.exit_code == 0, result.output
    mock_verify.assert_called_once_with(require_passed=True)
    mock_execvpe.assert_called_once()
    exe, cmd, env = mock_execvpe.call_args.args
    assert exe == "vtb"
    assert cmd[:3] == ["vtb", "run", "goe.listener.app:app"]
    assert "--interface" not in cmd
    assert "--asgi" not in cmd
    assert "asgi" not in cmd
    assert "--no-workers" in cmd
    assert env["VERTEBRA_WITH_WORKERS"] == "0"
    assert env["OFFLOAD_LISTENER_WITH_WORKERS"] == "false"


@patch("goe.cli.commands.listener.os.execvpe")
@patch("goe.cli.commands.listener.verify_listener_runtime")
def test_listener_worker_launches_worker_only_vtb_command(
    mock_verify: MagicMock,
    mock_execvpe: MagicMock,
) -> None:
    """Verify goe listener worker launches vtb run --worker-only with normalized queues and health port."""
    runner = CliRunner()
    result = runner.invoke(
        cli,
        [
            "listener",
            "worker",
            "--queues",
            "default, priority",
            "--queues",
            "priority,bulk",
            "--concurrency",
            "6",
            "--drain-timeout",
            "60",
            "--health-port",
            "8082",
        ],
    )
    assert result.exit_code == 0, result.output
    mock_verify.assert_called_once_with(require_passed=True)
    mock_execvpe.assert_called_once()
    exe, cmd, env = mock_execvpe.call_args.args
    assert exe == "vtb"
    assert cmd == [
        "vtb",
        "run",
        "goe.listener.app:app",
        "--worker-only",
        "--queues",
        "default,priority,bulk",
        "--lane-concurrency",
        "default=6,priority=6,bulk=6",
        "--drain-timeout",
        "60000",
        "--port",
        "8082",
    ]
    assert env["VERTEBRA_DRAIN_TIMEOUT"] == "60"
    assert env["VERTEBRA_DRAIN_TIMEOUT_MS"] == "60000"
    assert env["VERTEBRA_SHUTDOWN_TIMEOUT"] == "65"
    assert env["VERTEBRA_SHUTDOWN_TIMEOUT_MS"] == "65000"


@pytest.mark.parametrize("subcommand", [["listener", "start"], ["listener", "worker"]])
@patch("goe.cli.commands.listener.os.execvpe")
@patch("goe.cli.commands.listener.verify_listener_runtime")
def test_listener_commands_abort_when_runtime_verification_fails(
    mock_verify: MagicMock,
    mock_execvpe: MagicMock,
    subcommand: list[str],
) -> None:
    """Verify ListenerRuntimeError prevents os.execvpe and terminates the CLI with a non-zero exit code."""
    report = ListenerRuntimeReport(
        vertebra_version="0.7.0",
        passed=False,
        binary_path=None,
        criteria=(
            RuntimeCriterionResult(
                criterion_id="vertebra_version",
                title="vertebra-core>=0.8.0",
                passed=False,
                detail="too old",
            ),
        ),
    )
    mock_verify.side_effect = ListenerRuntimeError(report)
    runner = CliRunner()
    result = runner.invoke(cli, subcommand)
    assert result.exit_code != 0
    mock_execvpe.assert_not_called()


@pytest.mark.parametrize(
    ("subcommand", "patch_target", "is_async"),
    [
        (["listener", "mcp", "stdio"], "goe.cli.commands.listener.run_stdio_server", True),
        (["listener", "mcp", "bridge"], "goe.cli.commands.listener.run_stdio_http_bridge", False),
    ],
)
def test_listener_mcp_runners_propagate_nonzero_exit_code(
    subcommand: list[str],
    patch_target: str,
    is_async: bool,
) -> None:
    """Verify non-zero exit codes from run_stdio_server and run_stdio_http_bridge propagate to CLI exit."""
    fake_plugin = MagicMock()
    fake_plugin.mcp_service = MagicMock()
    fake_app = MagicMock()
    fake_app.startup = AsyncMock(return_value=None)
    fake_app.shutdown = AsyncMock(return_value=None)
    fake_app.plugins.get.return_value = fake_plugin
    runner_mock: MagicMock | AsyncMock = AsyncMock(return_value=3) if is_async else MagicMock(return_value=3)

    runner = CliRunner()
    with (
        patch("goe.cli.commands.listener.create_app", return_value=fake_app),
        patch(patch_target, runner_mock),
    ):
        result = runner.invoke(cli, subcommand)
    assert result.exit_code == 3
