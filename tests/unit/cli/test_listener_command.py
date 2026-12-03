# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the goe listener CLI command group."""

from __future__ import annotations

import logging
import subprocess
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import msgspec
import pytest
from click.testing import CliRunner
from vertebra.agent import AgentContext, AgentPlugin
from vertebra.agent.mcp.bridge import OidcTokenSource, StaticTokenSource
from vertebra.utils.http_client import HttpConnectError, HttpResponse

from goe.cli.main import cli
from goe.listener.config import settings
from goe.serializers import decode_json


def test_listener_help() -> None:
    """Verify goe listener --help lists server, worker, status, and MCP subcommands."""
    runner = CliRunner()
    result = runner.invoke(cli, ["listener", "--help"])
    assert result.exit_code == 0
    assert "start" in result.output
    assert "worker" in result.output
    assert "status" in result.output
    assert "mcp" in result.output


def test_listener_start_and_worker_help() -> None:
    """Verify start and worker subcommands expose all Vertebra server and queue options."""
    runner = CliRunner()
    start_result = runner.invoke(cli, ["listener", "start", "--help"])
    assert start_result.exit_code == 0
    assert "--host" in start_result.output
    assert "--port" in start_result.output
    assert "--workers" in start_result.output
    assert "--topology" in start_result.output
    assert "--with-workers" in start_result.output
    assert "--no-workers" in start_result.output
    assert "--drain-timeout" in start_result.output
    assert "--tls-cert" in start_result.output
    assert "--tls-key" in start_result.output
    assert "--zpages" in start_result.output
    assert "--reload" in start_result.output

    worker_result = runner.invoke(cli, ["listener", "worker", "--help"])
    assert worker_result.exit_code == 0
    assert "--queues" in worker_result.output
    assert "--concurrency" in worker_result.output
    assert "--drain-timeout" in worker_result.output
    assert "--health-port" in worker_result.output

    bridge_help = runner.invoke(cli, ["listener", "mcp", "bridge", "--help"])
    assert bridge_help.exit_code == 0
    assert "--oidc-audience" in bridge_help.output
    assert "--bearer-env" in bridge_help.output

    stdio_help = runner.invoke(cli, ["listener", "mcp", "stdio", "--help"])
    assert stdio_help.exit_code == 0
    assert "--client-id" in stdio_help.output
    assert "--owner-id" in stdio_help.output


@pytest.mark.parametrize(
    ("worker_flag", "expected_vtb_flag", "expected_env_flag"),
    [
        ("--with-workers", "--with-workers", "1"),
        ("--no-workers", "--no-workers", "0"),
    ],
)
@patch("goe.cli.commands.listener.os.execvpe")
@patch("goe.cli.commands.listener.verify_listener_runtime")
def test_listener_start_execvpe_flags_and_server_env(
    mock_verify: MagicMock,
    mock_execvpe: MagicMock,
    worker_flag: str,
    expected_vtb_flag: str,
    expected_env_flag: str,
) -> None:
    """Verify goe listener start verifies runtime, exports to_server_env, and calls os.execvpe on vtb run."""
    runner = CliRunner()
    result = runner.invoke(
        cli,
        [
            "listener",
            "start",
            "--host",
            "127.0.0.1",
            "--port",
            "9000",
            "--workers",
            "3",
            "--topology",
            "embedded",
            worker_flag,
            "--drain-timeout",
            "45",
            "--tls-cert",
            "/etc/goe/cert.pem",
            "--tls-key",
            "/etc/goe/key.pem",
            "--zpages",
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
        "--host",
        "127.0.0.1",
        "--port",
        "9000",
        "--workers",
        "3",
        "--threads",
        str(settings.threads),
        "--topology",
        "embedded",
        "--drain-timeout",
        "45000",
        expected_vtb_flag,
        "--tls-cert",
        "/etc/goe/cert.pem",
        "--tls-key",
        "/etc/goe/key.pem",
        "--zpages",
    ]
    assert env["VERTEBRA_HOST"] == "127.0.0.1"
    assert env["VERTEBRA_PORT"] == "9000"
    assert env["VERTEBRA_WORKERS"] == "3"
    assert env["VERTEBRA_TOPOLOGY"] == "embedded"
    assert env["VERTEBRA_DRAIN_TIMEOUT"] == "45"
    assert env["VERTEBRA_DRAIN_TIMEOUT_MS"] == "45000"
    assert env["VERTEBRA_SHUTDOWN_TIMEOUT"] == "50"
    assert env["VERTEBRA_SHUTDOWN_TIMEOUT_MS"] == "50000"
    assert env["VERTEBRA_WITH_WORKERS"] == expected_env_flag
    assert env["OFFLOAD_LISTENER_CACHE_URL"] == settings.cache_url
    assert env["OFFLOAD_LISTENER_MCP_TASK_CACHE_URL"] == settings.mcp_task_cache_url


@pytest.mark.parametrize(
    ("env_shutdown", "drain", "expected_ms", "expected_env"),
    [
        ("75", "45", "75000", "75"),
        ("20", "45", "45000", "45"),
    ],
)
@patch("goe.cli.commands.listener.os.execvpe")
@patch("goe.cli.commands.listener.verify_listener_runtime")
def test_listener_start_explicit_shutdown_timeout_env(
    mock_verify: MagicMock,
    mock_execvpe: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    env_shutdown: str,
    drain: str,
    expected_ms: str,
    expected_env: str,
) -> None:
    """Verify explicit VERTEBRA_SHUTDOWN_TIMEOUT forwards a valid --shutdown-timeout flag >= drain timeout."""
    monkeypatch.setenv("VERTEBRA_SHUTDOWN_TIMEOUT", env_shutdown)
    runner = CliRunner()
    result = runner.invoke(cli, ["listener", "start", "--drain-timeout", drain])
    assert result.exit_code == 0, result.output
    mock_verify.assert_called_once_with(require_passed=True)
    _exe, cmd, env = mock_execvpe.call_args.args
    assert cmd[cmd.index("--shutdown-timeout") + 1] == expected_ms
    assert env["VERTEBRA_SHUTDOWN_TIMEOUT"] == expected_env


@patch("goe.cli.commands.listener.os.execvpe")
@patch("goe.cli.commands.listener.verify_listener_runtime")
def test_listener_start_reload_uses_vtb_dev_and_reads_vertebra_env(
    mock_verify: MagicMock,
    mock_execvpe: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify --reload routes to vtb dev and VERTEBRA_HOST/PORT/WORKERS are honored when CLI flags are omitted."""
    monkeypatch.setenv("VERTEBRA_HOST", "10.0.0.5")
    monkeypatch.setenv("VERTEBRA_PORT", "9100")
    monkeypatch.setenv("VERTEBRA_WORKERS", "5")
    runner = CliRunner()
    result = runner.invoke(cli, ["listener", "start", "--reload"])
    assert result.exit_code == 0, result.output
    mock_verify.assert_called_once_with(require_passed=True)
    exe, cmd, env = mock_execvpe.call_args.args
    assert exe == "vtb"
    assert cmd == [
        "vtb",
        "dev",
        "goe.listener.app:app",
        "--host",
        "10.0.0.5",
        "--port",
        "9100",
        "--with-workers",
    ]
    assert env["VERTEBRA_HOST"] == "10.0.0.5"
    assert env["VERTEBRA_PORT"] == "9100"
    assert env["VERTEBRA_WORKERS"] == "5"


@pytest.mark.parametrize(
    ("argv", "expected_port", "expected_worker_flag"),
    [
        (["listener", "--port", "9090", "-v"], "9090", "--with-workers"),
        (["listener", "--port", "9091", "--no-workers", "start"], "9091", "--no-workers"),
    ],
)
@patch("goe.cli.commands.listener.os.execvpe")
@patch("goe.cli.commands.listener.verify_listener_runtime")
def test_listener_bare_and_group_options_forwarded_to_start(
    mock_verify: MagicMock,
    mock_execvpe: MagicMock,
    argv: list[str],
    expected_port: str,
    expected_worker_flag: str,
) -> None:
    """Verify bare goe listener and pre-subcommand group options forward cleanly to vtb run."""
    runner = CliRunner()
    result = runner.invoke(cli, argv)
    assert result.exit_code == 0, result.output
    mock_verify.assert_called_once_with(require_passed=True)
    mock_execvpe.assert_called_once()
    exe, cmd, _env = mock_execvpe.call_args.args
    assert exe == "vtb"
    assert cmd[:3] == ["vtb", "run", "goe.listener.app:app"]
    assert cmd[cmd.index("--port") + 1] == expected_port
    assert expected_worker_flag in cmd


@patch("goe.cli.commands.listener.os.execvpe")
@patch("goe.cli.commands.listener.verify_listener_runtime")
def test_listener_worker_execvpe_and_parent_options(
    mock_verify: MagicMock,
    mock_execvpe: MagicMock,
) -> None:
    """Verify goe listener worker uses --lane-concurrency/--port and forwards parent group options."""
    runner = CliRunner()
    result = runner.invoke(
        cli,
        [
            "listener",
            "--port",
            "8081",
            "--drain-timeout",
            "40",
            "worker",
            "--queues",
            "default,priority",
            "--concurrency",
            "4",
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
        "default,priority",
        "--lane-concurrency",
        "default=4,priority=4",
        "--drain-timeout",
        "40000",
        "--port",
        "8081",
    ]
    assert env["VERTEBRA_DRAIN_TIMEOUT"] == "40"
    assert env["VERTEBRA_DRAIN_TIMEOUT_MS"] == "40000"
    assert env["VERTEBRA_SHUTDOWN_TIMEOUT"] == "45"
    assert env["OFFLOAD_LISTENER_CACHE_URL"] == settings.cache_url


@patch("goe.cli.commands.listener.SyncHttpClient")
def test_listener_status_healthy(mock_client_cls: MagicMock) -> None:
    """Verify goe listener status probes /api/system/status/ via SyncHttpClient and exits 0."""
    fake_client = MagicMock()
    fake_client.request.return_value = HttpResponse(200, content=b'{"status":"OK"}')
    mock_client_cls.return_value = fake_client
    runner = CliRunner()
    result = runner.invoke(cli, ["listener", "status"])
    assert result.exit_code == 0, result.output
    assert "healthy" in result.output.lower()
    mock_client_cls.assert_called_once_with(timeout_s=2.0)
    fake_client.request.assert_called_once_with("GET", f"{settings.base_url}/api/system/status/", timeout_s=2.0)
    fake_client.close.assert_called_once()


@pytest.mark.parametrize(
    ("config_status", "expected_exit"),
    [
        (200, 0),
        (401, 1),
    ],
)
@patch("goe.cli.commands.listener.SyncHttpClient")
def test_listener_status_with_shared_token_probes_config(
    mock_client_cls: MagicMock,
    config_status: int,
    expected_exit: int,
) -> None:
    """Verify goe listener status sends x-goe-console-key to /api/system/config/ and honors 200 vs 401."""
    fake_client = MagicMock()
    fake_client.request.side_effect = [
        HttpResponse(200, content=b'{"status":"OK"}'),
        HttpResponse(config_status, content=b'{"host":"127.0.0.1"}'),
    ]
    mock_client_cls.return_value = fake_client
    secured = msgspec.structs.replace(settings, host="0.0.0.0", port=8443, ssl_enabled=True, shared_token="tok-123")
    runner = CliRunner()
    with patch("goe.cli.commands.listener.settings", secured):
        result = runner.invoke(cli, ["listener", "status"])
    assert result.exit_code == expected_exit
    assert fake_client.request.call_count == 2
    assert fake_client.request.call_args_list[0].args == ("GET", "https://127.0.0.1:8443/api/system/status/")
    assert fake_client.request.call_args_list[0].kwargs == {"timeout_s": 2.0}
    assert fake_client.request.call_args_list[1].args == ("GET", "https://127.0.0.1:8443/api/system/config/")
    assert fake_client.request.call_args_list[1].kwargs == {
        "headers": {"x-goe-console-key": "tok-123"},
        "timeout_s": 2.0,
    }
    fake_client.close.assert_called_once()


@pytest.mark.parametrize(
    ("side_effect", "expected_substring"),
    [
        ([HttpResponse(503, content=b"Service Unavailable")], "503"),
        (HttpConnectError("connection refused"), "not reachable"),
        (OSError("connection refused"), "not reachable"),
    ],
)
@patch("goe.cli.commands.listener.SyncHttpClient")
def test_listener_status_non_200_or_network_error_exits_nonzero(
    mock_client_cls: MagicMock,
    side_effect: object,
    expected_substring: str,
) -> None:
    """Verify goe listener status exits 1 and closes SyncHttpClient on non-200 or connection errors."""
    fake_client = MagicMock()
    fake_client.request.side_effect = side_effect
    mock_client_cls.return_value = fake_client
    runner = CliRunner()
    result = runner.invoke(cli, ["listener", "status"])
    assert result.exit_code == 1
    assert expected_substring in result.output.lower()
    fake_client.close.assert_called_once()


@patch("goe.cli.commands.listener.SyncHttpClient")
def test_listener_status_forwards_parent_group_options(mock_client_cls: MagicMock) -> None:
    """Verify goe listener --host/--port/--tls-cert status probes the overridden base URL."""
    fake_client = MagicMock()
    fake_client.request.return_value = HttpResponse(200, content=b'{"status":"OK"}')
    mock_client_cls.return_value = fake_client
    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["listener", "--host", "0.0.0.0", "--port", "9443", "--tls-cert", "/tmp/c.pem", "status"],
    )
    assert result.exit_code == 0, result.output
    fake_client.request.assert_called_once_with("GET", "https://127.0.0.1:9443/api/system/status/", timeout_s=2.0)


@patch("goe.cli.commands.listener.run_stdio_server", new_callable=AsyncMock, return_value=0)
@patch("goe.cli.commands.listener.create_app")
def test_listener_mcp_stdio_deduplicates_header_name_case_insensitively(
    mock_create_app: MagicMock,
    mock_run_stdio: AsyncMock,
) -> None:
    """Verify --header X-Goe-Console-Key overrides settings.shared_token without duplicate casing keys."""
    fake_plugin = MagicMock()
    fake_plugin.mcp_service = MagicMock()
    fake_app = MagicMock()
    fake_app.startup = AsyncMock(return_value=None)
    fake_app.shutdown = AsyncMock(return_value=None)
    fake_app.plugins.get.return_value = fake_plugin
    mock_create_app.return_value = fake_app

    secured = msgspec.structs.replace(settings, shared_token="default-secret")
    runner = CliRunner()
    with patch("goe.cli.commands.listener.settings", secured):
        result = runner.invoke(
            cli,
            [
                "listener",
                "mcp",
                "stdio",
                "--header",
                "X-GOE-Console-Key: custom-override",
            ],
        )
    assert result.exit_code == 0, result.output
    stdio_ctx = mock_run_stdio.call_args.kwargs["context"]
    assert stdio_ctx.metadata["headers"] == {"X-GOE-Console-Key": "custom-override"}


@patch("goe.cli.commands.listener.run_stdio_server", new_callable=AsyncMock, return_value=0)
@patch("goe.cli.commands.listener.create_app")
def test_listener_mcp_stdio_forwards_context_and_redirects_stdout_handlers(
    mock_create_app: MagicMock,
    mock_run_stdio: AsyncMock,
) -> None:
    """Verify goe listener mcp stdio starts app lifecycle, redirects stdout logs, and invokes run_stdio_server."""
    fake_service = MagicMock(name="mcp_service")
    fake_plugin = MagicMock()
    fake_plugin.mcp_service = fake_service
    fake_app = MagicMock()
    fake_app.startup = AsyncMock(return_value=None)
    fake_app.shutdown = AsyncMock(return_value=None)
    fake_app.plugins.get.return_value = fake_plugin
    mock_create_app.return_value = fake_app

    stdout_handler = logging.StreamHandler(sys.stdout)
    original_stream = stdout_handler.stream
    root_logger = logging.getLogger()
    root_logger.addHandler(stdout_handler)
    secured = msgspec.structs.replace(settings, shared_token="stdio-secret")
    try:
        runner = CliRunner()
        with patch("goe.cli.commands.listener.settings", secured):
            result = runner.invoke(
                cli,
                ["listener", "mcp", "stdio", "--client-id", "claude-code", "--owner-id", "dba-1"],
            )
        assert result.exit_code == 0, result.output
        assert stdout_handler.stream is not original_stream
        assert getattr(stdout_handler.stream, "name", "") == "<stderr>"
        mock_create_app.assert_called_once_with()
        fake_app.startup.assert_awaited_once()
        fake_app.shutdown.assert_awaited_once()
        fake_app.plugins.get.assert_called_once_with(AgentPlugin)
        mock_run_stdio.assert_awaited_once()
        assert mock_run_stdio.call_args.args == (fake_service,)
        kwargs = mock_run_stdio.call_args.kwargs
        assert kwargs["max_message_bytes"] == 16_777_216
        stdio_ctx = kwargs["context"]
        assert isinstance(stdio_ctx, AgentContext)
        assert stdio_ctx.session_id == "stdio-claude-code"
        assert stdio_ctx.identity is not None
        assert stdio_ctx.identity.user_id == "dba-1"
        assert stdio_ctx.identity.auth_scheme == "connection"
        assert stdio_ctx.metadata["client_id"] == "claude-code"
        assert stdio_ctx.metadata["owner_id"] == "dba-1"
        assert stdio_ctx.metadata["headers"] == {"x-goe-console-key": "stdio-secret"}
    finally:
        root_logger.removeHandler(stdout_handler)


@pytest.mark.parametrize(
    ("env_overrides", "expected_token"),
    [
        ({"OFFLOAD_LISTENER_SHARED_TOKEN": "env-bridge-tok"}, "env-bridge-tok"),
        ({}, "bridge-tok"),
    ],
)
@patch("goe.cli.commands.listener.run_stdio_http_bridge", return_value=0)
def test_listener_mcp_bridge_static_token_source(
    mock_bridge: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    env_overrides: dict[str, str],
    expected_token: str,
) -> None:
    """Verify goe listener mcp bridge constructs StaticTokenSource from env or settings.shared_token."""
    monkeypatch.delenv("OFFLOAD_LISTENER_SHARED_TOKEN", raising=False)
    for key, value in env_overrides.items():
        monkeypatch.setenv(key, value)
    secured = msgspec.structs.replace(settings, host="0.0.0.0", port=8088, ssl_enabled=False, shared_token="bridge-tok")
    runner = CliRunner()
    with patch("goe.cli.commands.listener.settings", secured):
        result = runner.invoke(cli, ["listener", "mcp", "bridge"])
    assert result.exit_code == 0, result.output
    mock_bridge.assert_called_once()
    kwargs = mock_bridge.call_args.kwargs
    assert kwargs["url"] == "http://127.0.0.1:8088/mcp"
    assert kwargs["timeout_s"] == 30.0
    assert kwargs["max_message_bytes"] == 16_777_216
    assert kwargs["reconnect_base_delay_s"] == 0.5
    token_source = kwargs["token_source"]
    assert isinstance(token_source, StaticTokenSource)
    assert token_source.get_token() == expected_token


@patch("goe.cli.commands.listener.run_stdio_http_bridge", return_value=0)
def test_listener_mcp_bridge_oidc_token_source(mock_bridge: MagicMock) -> None:
    """Verify goe listener mcp bridge passes OidcTokenSource when --oidc-audience is specified."""
    runner = CliRunner()
    result = runner.invoke(
        cli,
        [
            "listener",
            "mcp",
            "bridge",
            "--endpoint",
            "https://goe-listener.a.run.app/mcp",
            "--oidc-audience",
            "https://goe-listener.a.run.app",
            "--timeout",
            "45",
        ],
    )
    assert result.exit_code == 0, result.output
    mock_bridge.assert_called_once()
    kwargs = mock_bridge.call_args.kwargs
    assert kwargs["url"] == "https://goe-listener.a.run.app/mcp"
    assert kwargs["timeout_s"] == 45.0
    token_source = kwargs["token_source"]
    assert isinstance(token_source, OidcTokenSource)
    assert token_source.audience == "https://goe-listener.a.run.app"


def test_listener_mcp_inspect_json_and_table() -> None:
    """Verify goe listener mcp inspect emits sorted tools, resources, templates, prompts, and skills."""
    runner = CliRunner()
    json_result = runner.invoke(cli, ["listener", "mcp", "inspect", "--json"])
    assert json_result.exit_code == 0, json_result.output
    payload = decode_json(json_result.stdout)
    assert payload["tools"] == sorted(payload["tools"])
    assert payload["resources"] == sorted(payload["resources"])
    assert payload["resource_templates"] == sorted(payload["resource_templates"])
    assert payload["prompts"] == sorted(payload["prompts"])
    assert payload["skills"] == sorted(payload["skills"])
    assert "check_connectivity" in payload["tools"]
    assert "preview_offload_plan" in payload["tools"]
    assert "execute_offload" in payload["tools"]
    assert "goe://system/connectivity" in payload["resources"]
    assert "goe://schemas/{schema_name}/{table_name}/status" in payload["resource_templates"]
    assert "plan_table_offload" in payload["prompts"]
    assert "skill://goe-offload-operations/SKILL.md" in payload["skills"]

    table_result = runner.invoke(cli, ["listener", "mcp", "inspect"])
    assert table_result.exit_code == 0, table_result.output
    assert "check_connectivity" in table_result.output
    assert "plan_table_offload" in table_result.output


def test_cli_help_lazy_imports_do_not_load_vertebra_runtime() -> None:
    """Verify goe --help and listener help commands do not eagerly import Vertebra runtime or listener app."""
    script = (
        "import sys; "
        "from click.testing import CliRunner; "
        "from goe.cli.main import cli; "
        "runner = CliRunner(); "
        "assert runner.invoke(cli, ['--help']).exit_code == 0; "
        "assert runner.invoke(cli, ['listener', '--help']).exit_code == 0; "
        "assert runner.invoke(cli, ['listener', 'start', '--help']).exit_code == 0; "
        "assert runner.invoke(cli, ['listener', 'worker', '--help']).exit_code == 0; "
        "assert runner.invoke(cli, ['listener', 'mcp', '--help']).exit_code == 0; "
        "loaded = [m for m in ('vertebra.agent', 'vertebra.supervisor', 'goe.listener.app') if m in sys.modules]; "
        "assert not loaded, f'Eagerly imported: {loaded}'"
    )
    proc = subprocess.run([sys.executable, "-c", script], check=False, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr or proc.stdout
