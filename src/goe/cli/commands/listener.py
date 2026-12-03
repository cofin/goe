# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""'goe listener' subcommand group for native Vertebra server, worker lanes, probes, and MCP transports."""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from typing import TYPE_CHECKING, Any

import rich_click as click
from rich.table import Table

from goe.cli._lazy import LazyImportMap, bind_lazy_imports, resolve_lazy_attribute
from goe.cli.common import common_options, extract_common_options
from goe.cli.console import console, print_info, print_success, print_warning

if TYPE_CHECKING:
    from vertebra.agent import AgentContext, AgentPlugin, CallerIdentity
    from vertebra.agent.mcp import run_stdio_http_bridge, run_stdio_server
    from vertebra.agent.mcp.bridge import BridgeTokenSource, OidcTokenSource, StaticTokenSource
    from vertebra.utils.http_client import SyncHttpClient

    from goe.listener.app import create_app
    from goe.listener.config import settings
    from goe.listener.runtime import (
        build_server_launch_command,
        build_worker_launch_command,
        verify_listener_runtime,
    )
    from goe.platform.worker import CgroupQuota
    from goe.serializers import encode_json

__all__ = (
    "bridge",
    "inspect",
    "listener",
    "mcp",
    "start",
    "status",
    "stdio",
    "worker",
)

_LAZY_IMPORTS: LazyImportMap = {
    "AgentContext": ("vertebra.agent", "AgentContext"),
    "AgentPlugin": ("vertebra.agent", "AgentPlugin"),
    "CallerIdentity": ("vertebra.agent", "CallerIdentity"),
    "CgroupQuota": ("goe.platform.worker", "CgroupQuota"),
    "OidcTokenSource": ("vertebra.agent.mcp.bridge", "OidcTokenSource"),
    "StaticTokenSource": ("vertebra.agent.mcp.bridge", "StaticTokenSource"),
    "SyncHttpClient": ("vertebra.utils.http_client", "SyncHttpClient"),
    "build_server_launch_command": ("goe.listener.runtime", "build_server_launch_command"),
    "build_worker_launch_command": ("goe.listener.runtime", "build_worker_launch_command"),
    "create_app": ("goe.listener.app", "create_app"),
    "encode_json": ("goe.serializers", "encode_json"),
    "run_stdio_http_bridge": ("vertebra.agent.mcp", "run_stdio_http_bridge"),
    "run_stdio_server": ("vertebra.agent.mcp", "run_stdio_server"),
    "settings": ("goe.listener.config", "settings"),
    "verify_listener_runtime": ("goe.listener.runtime", "verify_listener_runtime"),
}


@click.group(
    name="listener",
    help="Manage GOE Listener REST service, MCP transports, and background worker lanes.",
    context_settings={"help_option_names": ["-h", "--help"]},
    invoke_without_command=True,
)
@click.option(
    "--host",
    default=None,
    help="Bind host interface (defaults to OFFLOAD_LISTENER_HOST or 0.0.0.0).",
)
@click.option(
    "-p",
    "--port",
    type=int,
    default=None,
    help="Bind TCP port (defaults to OFFLOAD_LISTENER_PORT or 8000).",
)
@click.option(
    "-w",
    "--workers",
    type=int,
    default=None,
    help="Number of HTTP worker processes (defaults to OFFLOAD_LISTENER_HTTP_WORKERS or CgroupQuota).",
)
@click.option(
    "--threads",
    type=int,
    default=None,
    help="Worker threads per process (defaults to OFFLOAD_LISTENER_THREADS or 1).",
)
@click.option(
    "--topology",
    type=click.Choice(["shm", "embedded"], case_sensitive=False),
    default=None,
    help="Vertebra runtime topology (defaults to OFFLOAD_LISTENER_TOPOLOGY or shm).",
)
@click.option(
    "--with-workers/--no-workers",
    default=None,
    help="Co-locate or disable background worker lanes inside the HTTP server process.",
)
@click.option(
    "--drain-timeout",
    type=int,
    default=None,
    help="Graceful shutdown drain timeout in seconds (defaults to OFFLOAD_LISTENER_DRAIN_TIMEOUT or 30).",
)
@click.option(
    "--tls-cert",
    default=None,
    help="Path to PEM TLS certificate (defaults to configured certfile when SSL is enabled).",
)
@click.option(
    "--tls-key",
    default=None,
    help="Path to PEM TLS private key (defaults to configured keyfile when SSL is enabled).",
)
@click.option(
    "--zpages",
    is_flag=True,
    help="Enable Vertebra diagnostic Z-Pages endpoints.",
)
@click.option(
    "--reload",
    is_flag=True,
    help="Enable auto-reload for development.",
)
@common_options
@click.pass_context
def listener(
    ctx: click.Context,
    host: str | None = None,
    port: int | None = None,
    workers: int | None = None,
    threads: int | None = None,
    topology: str | None = None,
    with_workers: bool | None = None,
    drain_timeout: int | None = None,
    tls_cert: str | None = None,
    tls_key: str | None = None,
    zpages: bool = False,
    reload: bool = False,
    **kwargs: Any,
) -> None:
    """Listener service control group."""
    extract_common_options(ctx, kwargs)
    ctx.ensure_object(dict)
    ctx.obj["listener_host"] = host
    ctx.obj["listener_port"] = port
    ctx.obj["listener_workers"] = workers
    ctx.obj["listener_threads"] = threads
    ctx.obj["listener_topology"] = topology
    ctx.obj["listener_with_workers"] = with_workers
    ctx.obj["listener_drain_timeout"] = drain_timeout
    ctx.obj["listener_tls_cert"] = tls_cert
    ctx.obj["listener_tls_key"] = tls_key
    ctx.obj["listener_zpages"] = zpages
    ctx.obj["listener_reload"] = reload
    if ctx.invoked_subcommand is None:
        _start_listener_server(
            host=host,
            port=port,
            workers=workers,
            threads=threads,
            topology=topology,
            with_workers=with_workers,
            drain_timeout=drain_timeout,
            tls_cert=tls_cert,
            tls_key=tls_key,
            zpages=zpages,
            reload=reload,
        )


@listener.command(
    name="start",
    help="Start the native Vertebra GOE Listener HTTP server.",
    context_settings={"help_option_names": ["-h", "--help"]},
)
@click.option(
    "--host",
    default=None,
    help="Bind host interface (defaults to OFFLOAD_LISTENER_HOST or 0.0.0.0).",
)
@click.option(
    "-p",
    "--port",
    type=int,
    default=None,
    help="Bind TCP port (defaults to OFFLOAD_LISTENER_PORT or 8000).",
)
@click.option(
    "-w",
    "--workers",
    type=int,
    default=None,
    help="Number of HTTP worker processes (defaults to OFFLOAD_LISTENER_HTTP_WORKERS or CgroupQuota).",
)
@click.option(
    "--threads",
    type=int,
    default=None,
    help="Worker threads per process (defaults to OFFLOAD_LISTENER_THREADS or 1).",
)
@click.option(
    "--topology",
    type=click.Choice(["shm", "embedded"], case_sensitive=False),
    default=None,
    help="Vertebra runtime topology (defaults to OFFLOAD_LISTENER_TOPOLOGY or shm).",
)
@click.option(
    "--with-workers/--no-workers",
    default=None,
    help="Co-locate or disable background worker lanes inside the HTTP server process.",
)
@click.option(
    "--drain-timeout",
    type=int,
    default=None,
    help="Graceful shutdown drain timeout in seconds (defaults to OFFLOAD_LISTENER_DRAIN_TIMEOUT or 30).",
)
@click.option(
    "--tls-cert",
    default=None,
    help="Path to PEM TLS certificate (defaults to configured certfile when SSL is enabled).",
)
@click.option(
    "--tls-key",
    default=None,
    help="Path to PEM TLS private key (defaults to configured keyfile when SSL is enabled).",
)
@click.option(
    "--zpages",
    is_flag=True,
    help="Enable Vertebra diagnostic Z-Pages endpoints.",
)
@click.option(
    "--reload",
    is_flag=True,
    help="Enable auto-reload for development.",
)
@common_options
@click.pass_context
def start(
    ctx: click.Context,
    host: str | None = None,
    port: int | None = None,
    workers: int | None = None,
    threads: int | None = None,
    topology: str | None = None,
    with_workers: bool | None = None,
    drain_timeout: int | None = None,
    tls_cert: str | None = None,
    tls_key: str | None = None,
    zpages: bool = False,
    reload: bool = False,
    **kwargs: Any,
) -> None:
    """Start the GOE Listener HTTP server via vtb run."""
    extract_common_options(ctx, kwargs)
    parent_obj = ctx.obj if isinstance(ctx.obj, dict) else {}
    _start_listener_server(
        host=host if host is not None else parent_obj.get("listener_host"),
        port=port if port is not None else parent_obj.get("listener_port"),
        workers=workers if workers is not None else parent_obj.get("listener_workers"),
        threads=threads if threads is not None else parent_obj.get("listener_threads"),
        topology=topology if topology is not None else parent_obj.get("listener_topology"),
        with_workers=with_workers if with_workers is not None else parent_obj.get("listener_with_workers"),
        drain_timeout=drain_timeout if drain_timeout is not None else parent_obj.get("listener_drain_timeout"),
        tls_cert=tls_cert if tls_cert is not None else parent_obj.get("listener_tls_cert"),
        tls_key=tls_key if tls_key is not None else parent_obj.get("listener_tls_key"),
        zpages=bool(zpages or parent_obj.get("listener_zpages", False)),
        reload=bool(reload or parent_obj.get("listener_reload", False)),
    )


@listener.command(
    name="worker",
    help="Start dedicated GOE Listener durable job worker lanes via vtb run --worker-only.",
    context_settings={"help_option_names": ["-h", "--help"]},
)
@click.option(
    "--queues",
    "queue_values",
    multiple=True,
    help="Comma-separated queue lane names to poll (defaults to default).",
)
@click.option(
    "--concurrency",
    type=int,
    default=2,
    show_default=True,
    help="Maximum concurrent jobs executed per worker process.",
)
@click.option(
    "--drain-timeout",
    type=int,
    default=None,
    help="Graceful shutdown drain timeout in seconds (defaults to OFFLOAD_LISTENER_DRAIN_TIMEOUT or 30).",
)
@click.option(
    "--health-port",
    type=int,
    default=None,
    help="Optional TCP port for the worker health probe HTTP server.",
)
@common_options
@click.pass_context
def worker(
    ctx: click.Context,
    queue_values: tuple[str, ...] = (),
    concurrency: int = 2,
    drain_timeout: int | None = None,
    health_port: int | None = None,
    **kwargs: Any,
) -> None:
    """Start dedicated GOE Listener worker lanes without HTTP API ingress."""
    extract_common_options(ctx, kwargs)
    parent_obj = ctx.obj if isinstance(ctx.obj, dict) else {}
    _start_listener_worker(
        queue_values=queue_values,
        concurrency=concurrency,
        drain_timeout=drain_timeout if drain_timeout is not None else parent_obj.get("listener_drain_timeout"),
        health_port=health_port if health_port is not None else parent_obj.get("listener_port"),
    )


@listener.command(
    name="status",
    help="Check status of running GOE Listener service.",
    context_settings={"help_option_names": ["-h", "--help"]},
)
@common_options
@click.pass_context
def status(ctx: click.Context, **kwargs: Any) -> None:
    """Check listener operational status via the health and authenticated config endpoints."""
    bind_lazy_imports(__name__, _LAZY_IMPORTS)
    extract_common_options(ctx, kwargs)
    parent_obj = ctx.obj if isinstance(ctx.obj, dict) else {}
    parent_host = parent_obj.get("listener_host")
    parent_port = parent_obj.get("listener_port")
    parent_tls_cert = parent_obj.get("listener_tls_cert")
    if parent_host is not None or parent_port is not None or parent_tls_cert is not None:
        resolved_host = _normalize_client_host(str(parent_host)) if parent_host is not None else settings.client_host
        resolved_port = int(parent_port) if parent_port is not None else int(settings.port)
        scheme = "https" if (parent_tls_cert or settings.ssl_enabled) else "http"
        base_url = f"{scheme}://{resolved_host}:{resolved_port}"
    else:
        base_url = settings.base_url.rstrip("/")
    url = f"{base_url}/api/system/status/"
    print_info(f"Checking GOE Listener status at {url}...")
    client = SyncHttpClient(timeout_s=2.0)
    try:
        response = client.request("GET", url, timeout_s=2.0)
        config_status = 200
        if response.status == 200 and settings.shared_token:
            config_url = f"{base_url}/api/system/config/"
            config_resp = client.request(
                "GET",
                config_url,
                headers={"x-goe-console-key": settings.shared_token},
                timeout_s=2.0,
            )
            config_status = config_resp.status
    except Exception:
        print_warning("GOE Listener is not reachable.")
        ctx.exit(1)
    finally:
        client.close()

    if response.status != 200:
        print_warning(f"GOE Listener returned status {response.status}.")
        ctx.exit(1)
    if config_status != 200:
        print_warning(f"GOE Listener authenticated probe returned status {config_status}.")
        ctx.exit(1)
    body_text = response.content.decode("utf-8", errors="replace")
    print_success(f"GOE Listener is healthy ({body_text}).")


@listener.group(
    name="mcp",
    help="Model Context Protocol (MCP) transports and catalog inspection.",
    context_settings={"help_option_names": ["-h", "--help"]},
)
@common_options
@click.pass_context
def mcp(ctx: click.Context, **kwargs: Any) -> None:
    """Model Context Protocol transport and catalog commands."""
    extract_common_options(ctx, kwargs)


@mcp.command(
    name="stdio",
    help="Serve the GOE Listener MCP endpoint in-process over stdio.",
    context_settings={"help_option_names": ["-h", "--help"]},
)
@click.option(
    "--client-id",
    default="goe-cli-stdio",
    show_default=True,
    help="MCP client identity reported to the in-process Vertebra MCP session.",
)
@click.option(
    "--owner-id",
    default=None,
    help="Optional owner identifier bound to in-process MCP tasks and confirmation state.",
)
@click.option(
    "--header",
    "header_values",
    multiple=True,
    help="Additional static HTTP header in 'Name: value' format.",
)
@click.option(
    "--bearer-env",
    default=None,
    help="Environment variable containing the console key token.",
)
@click.option(
    "--header-name",
    default="x-goe-console-key",
    show_default=True,
    help="Authentication header name forwarded into AgentContext metadata.",
)
@click.option(
    "--token-prefix",
    default="",
    show_default=True,
    help="Prefix prepended to authentication token values.",
)
@click.option(
    "--max-message-size",
    type=int,
    default=16_777_216,
    show_default=True,
    help="Maximum bytes allowed per JSON-RPC message.",
)
@common_options
@click.pass_context
def stdio(
    ctx: click.Context,
    client_id: str = "goe-cli-stdio",
    owner_id: str | None = None,
    header_values: tuple[str, ...] = (),
    bearer_env: str | None = None,
    header_name: str = "x-goe-console-key",
    token_prefix: str = "",
    max_message_size: int = 16_777_216,
    **kwargs: Any,
) -> None:
    """Run an in-process MCP stdio session backed by the native Vertebra GOE Listener app."""
    bind_lazy_imports(__name__, _LAZY_IMPORTS)
    extract_common_options(ctx, kwargs)
    _redirect_stdout_log_handlers()
    headers = _parse_header_options(header_values)
    token = os.getenv(bearer_env) if bearer_env else settings.shared_token
    if token and not any(existing.lower() == header_name.lower() for existing in headers):
        headers[header_name] = f"{token_prefix}{token}"
    metadata: dict[str, Any] = {
        "client_id": client_id,
        "headers": headers,
    }
    if owner_id:
        metadata["owner_id"] = owner_id
    stdio_context = AgentContext(
        identity=CallerIdentity(
            user_id=owner_id or client_id,
            auth_scheme="connection",
        ),
        session_id=f"stdio-{client_id}",
        metadata=metadata,
    )
    exit_code = asyncio.run(
        _run_stdio_session(
            context=stdio_context,
            max_message_bytes=max_message_size,
        )
    )
    if exit_code != 0:
        ctx.exit(exit_code)


@mcp.command(
    name="bridge",
    help="Bridge local stdio JSON-RPC to a remote GOE Listener Streamable HTTP /mcp endpoint.",
    context_settings={"help_option_names": ["-h", "--help"]},
)
@click.option(
    "--endpoint",
    default=None,
    help="Full Streamable HTTP MCP endpoint URL (defaults to <settings.base_url>/mcp).",
)
@click.option(
    "--bearer-env",
    default="OFFLOAD_LISTENER_SHARED_TOKEN",
    show_default=True,
    help="Environment variable containing the bearer token for StaticTokenSource.",
)
@click.option(
    "--oidc-audience",
    default=None,
    help="Cloud Run or IAP OIDC audience URL for OidcTokenSource authentication.",
)
@click.option(
    "--timeout",
    type=float,
    default=30.0,
    show_default=True,
    help="HTTP request timeout in seconds.",
)
@click.option(
    "--max-message-size",
    type=int,
    default=16_777_216,
    show_default=True,
    help="Maximum bytes allowed per JSON-RPC message.",
)
@click.option(
    "--reconnect-delay",
    type=float,
    default=0.5,
    show_default=True,
    help="Base delay in seconds before reconnecting dropped SSE streams.",
)
@common_options
@click.pass_context
def bridge(
    ctx: click.Context,
    endpoint: str | None = None,
    bearer_env: str | None = "OFFLOAD_LISTENER_SHARED_TOKEN",
    oidc_audience: str | None = None,
    timeout: float = 30.0,
    max_message_size: int = 16_777_216,
    reconnect_delay: float = 0.5,
    **kwargs: Any,
) -> None:
    """Bridge stdio JSON-RPC frames to a running GOE Listener /mcp endpoint."""
    bind_lazy_imports(__name__, _LAZY_IMPORTS)
    extract_common_options(ctx, kwargs)
    _redirect_stdout_log_handlers()
    resolved_endpoint = endpoint or f"{settings.base_url.rstrip('/')}/mcp"
    token_source = _resolve_bridge_token_source(
        oidc_audience=oidc_audience,
        bearer_env=bearer_env,
        fallback_token=settings.shared_token,
    )
    exit_code = run_stdio_http_bridge(
        url=resolved_endpoint,
        token_source=token_source,
        timeout_s=timeout,
        max_message_bytes=max_message_size,
        reconnect_base_delay_s=reconnect_delay,
    )
    if exit_code != 0:
        ctx.exit(exit_code)


@mcp.command(
    name="inspect",
    help="Inspect registered GOE Listener MCP tools, resources, templates, prompts, and skills.",
    context_settings={"help_option_names": ["-h", "--help"]},
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    help="Emit the MCP catalog summary as JSON.",
)
@common_options
@click.pass_context
def inspect(ctx: click.Context, as_json: bool = False, **kwargs: Any) -> None:
    """Display the registered GOE Listener MCP catalog in Rich table or JSON format."""
    bind_lazy_imports(__name__, _LAZY_IMPORTS)
    extract_common_options(ctx, kwargs)
    summary = _build_mcp_catalog_summary()
    if as_json:
        sys.stdout.write(f"{encode_json(summary)}\n")
        return

    table = Table(box=None, show_header=True, pad_edge=False)
    table.add_column("Category", style="bold #4285F4")
    table.add_column("Identifier / URI", style="cyan")
    for name in summary["tools"]:
        table.add_row("Tool", name)
    for uri in summary["resources"]:
        table.add_row("Resource", uri)
    for template in summary["resource_templates"]:
        table.add_row("Template", template)
    for prompt_name in summary["prompts"]:
        table.add_row("Prompt", prompt_name)
    for skill_uri in summary["skills"]:
        table.add_row("Skill", skill_uri)
    console.print(table)


def __getattr__(name: str) -> Any:
    """Lazily import runtime dependencies and listener settings on first attribute access."""
    return resolve_lazy_attribute(__name__, _LAZY_IMPORTS, name)


def _start_listener_server(
    *,
    host: str | None = None,
    port: int | None = None,
    workers: int | None = None,
    threads: int | None = None,
    topology: str | None = None,
    with_workers: bool | None = None,
    drain_timeout: int | None = None,
    tls_cert: str | None = None,
    tls_key: str | None = None,
    zpages: bool = False,
    reload: bool = False,
) -> None:
    """Verify the Vertebra runtime and execvpe into vtb run or vtb dev for the native GOE Listener server."""
    bind_lazy_imports(__name__, _LAZY_IMPORTS)
    verify_listener_runtime(require_passed=True)
    env_host = (os.environ.get("VERTEBRA_HOST") or "").strip()
    resolved_host = host if host is not None else (env_host or settings.host)
    env_port = _parse_positive_int(os.environ.get("VERTEBRA_PORT"))
    resolved_port = int(port) if port is not None else (env_port if env_port is not None else int(settings.port))
    env_workers = _parse_positive_int(os.environ.get("VERTEBRA_WORKERS"))
    if workers is not None:
        resolved_workers = int(workers)
    elif env_workers is not None:
        resolved_workers = env_workers
    elif "OFFLOAD_LISTENER_HTTP_WORKERS" in os.environ:
        resolved_workers = int(settings.http_workers)
    else:
        resolved_workers = int(CgroupQuota.detect().recommended_workers)
    resolved_threads = int(threads) if threads is not None else int(settings.threads)
    resolved_topology = topology.lower() if topology is not None else str(settings.topology)
    resolved_with_workers = bool(settings.with_workers) if with_workers is None else bool(with_workers)
    resolved_drain_timeout = int(drain_timeout) if drain_timeout is not None else int(settings.drain_timeout_seconds)
    caller_shutdown = _parse_positive_int(os.environ.get("VERTEBRA_SHUTDOWN_TIMEOUT"))
    explicit_shutdown = max(resolved_drain_timeout, caller_shutdown) if caller_shutdown is not None else None
    env_shutdown_timeout = explicit_shutdown if explicit_shutdown is not None else max(30, resolved_drain_timeout + 5)
    resolved_tls_cert = tls_cert if tls_cert is not None else (settings.certfile if settings.ssl_enabled else None)
    resolved_tls_key = tls_key if tls_key is not None else (settings.keyfile if settings.ssl_enabled else None)
    resolved_reload = bool(reload or settings.reload)

    cmd = build_server_launch_command(
        host=resolved_host,
        port=resolved_port,
        workers=resolved_workers,
        threads=resolved_threads,
        topology=resolved_topology,
        with_workers=resolved_with_workers,
        drain_timeout=resolved_drain_timeout,
        shutdown_timeout=explicit_shutdown,
        tls_cert=resolved_tls_cert,
        tls_key=resolved_tls_key,
        zpages=bool(zpages),
        reload=resolved_reload,
    )
    env = settings.to_server_env(os.environ)
    if host is not None or not env_host:
        env["VERTEBRA_HOST"] = str(resolved_host)
    if port is not None or env_port is None:
        env["VERTEBRA_PORT"] = str(resolved_port)
    if workers is not None or env_workers is None:
        env["VERTEBRA_WORKERS"] = str(resolved_workers)
    if threads is not None:
        env["VERTEBRA_THREADS"] = str(resolved_threads)
    if topology is not None:
        env["VERTEBRA_TOPOLOGY"] = resolved_topology
    if drain_timeout is not None:
        env["VERTEBRA_DRAIN_TIMEOUT"] = str(resolved_drain_timeout)
        env["VERTEBRA_DRAIN_TIMEOUT_MS"] = str(resolved_drain_timeout * 1000)
    elif not os.environ.get("VERTEBRA_DRAIN_TIMEOUT_MS", "").strip():
        env["VERTEBRA_DRAIN_TIMEOUT_MS"] = str(resolved_drain_timeout * 1000)
    if caller_shutdown is None or caller_shutdown < resolved_drain_timeout:
        env["VERTEBRA_SHUTDOWN_TIMEOUT"] = str(env_shutdown_timeout)
        env["VERTEBRA_SHUTDOWN_TIMEOUT_MS"] = str(env_shutdown_timeout * 1000)
    if with_workers is not None:
        env["VERTEBRA_WITH_WORKERS"] = "1" if resolved_with_workers else "0"
        env["OFFLOAD_LISTENER_WITH_WORKERS"] = "true" if resolved_with_workers else "false"

    scheme = "https" if (resolved_tls_cert or settings.ssl_enabled) else "http"
    print_info(
        f"Starting GOE Listener on {scheme}://{resolved_host}:{resolved_port} with {resolved_workers} worker(s)..."
    )
    os.execvpe(cmd[0], cmd, env)


def _start_listener_worker(
    *,
    queue_values: tuple[str, ...] = (),
    concurrency: int = 2,
    drain_timeout: int | None = None,
    health_port: int | None = None,
) -> None:
    """Verify the Vertebra runtime and execvpe into vtb run --worker-only for dedicated worker lanes."""
    bind_lazy_imports(__name__, _LAZY_IMPORTS)
    verify_listener_runtime(require_passed=True)
    resolved_queues = _parse_queue_options(queue_values)
    resolved_drain_timeout = int(drain_timeout) if drain_timeout is not None else int(settings.drain_timeout_seconds)
    caller_shutdown = _parse_positive_int(os.environ.get("VERTEBRA_SHUTDOWN_TIMEOUT"))
    resolved_shutdown_timeout = (
        max(resolved_drain_timeout, caller_shutdown)
        if caller_shutdown is not None
        else max(30, resolved_drain_timeout + 5)
    )
    cmd = build_worker_launch_command(
        queues=resolved_queues,
        concurrency=int(concurrency),
        drain_timeout=resolved_drain_timeout,
        health_port=health_port,
    )
    env = settings.to_server_env(os.environ)
    if drain_timeout is not None:
        env["VERTEBRA_DRAIN_TIMEOUT"] = str(resolved_drain_timeout)
        env["VERTEBRA_DRAIN_TIMEOUT_MS"] = str(resolved_drain_timeout * 1000)
    elif not os.environ.get("VERTEBRA_DRAIN_TIMEOUT_MS", "").strip():
        env["VERTEBRA_DRAIN_TIMEOUT_MS"] = str(resolved_drain_timeout * 1000)
    if caller_shutdown is None or caller_shutdown < resolved_drain_timeout:
        env["VERTEBRA_SHUTDOWN_TIMEOUT"] = str(resolved_shutdown_timeout)
        env["VERTEBRA_SHUTDOWN_TIMEOUT_MS"] = str(resolved_shutdown_timeout * 1000)

    print_info(f"Starting GOE Listener worker lanes ({','.join(resolved_queues)}) with concurrency={concurrency}...")
    os.execvpe(cmd[0], cmd, env)


async def _run_stdio_session(
    *,
    context: AgentContext,
    max_message_bytes: int,
) -> int:
    """Start the native Vertebra app lifecycle, serve MCP over stdio, and shut down cleanly."""
    app = create_app()
    await app.startup()
    try:
        plugin = app.plugins.get(AgentPlugin)
        service = plugin.mcp_service
        if service is None:
            msg = "GOE Listener MCP service is not enabled on the Vertebra application."
            raise click.ClickException(msg)
        return await run_stdio_server(
            service,
            max_message_bytes=max_message_bytes,
            context=context,
        )
    finally:
        await app.shutdown()


def _redirect_stdout_log_handlers() -> None:
    """Redirect any stdlib StreamHandler targeting stdout to sys.stderr to keep stdio JSON-RPC frames pure."""
    root = logging.getLogger()
    for handler in root.handlers:
        if type(handler) is logging.StreamHandler and getattr(handler, "stream", None) is not sys.stderr:
            handler.setStream(sys.stderr)


def _parse_header_options(header_values: tuple[str, ...]) -> dict[str, str]:
    """Parse 'Name: value' CLI options into a case-insensitively deduplicated dictionary of HTTP headers."""
    headers: dict[str, str] = {}
    seen_lower: dict[str, str] = {}
    for item in header_values:
        if ":" not in item:
            msg = f"Invalid header {item!r}; expected 'Name: value'."
            raise click.BadParameter(msg)
        key, val = item.split(":", 1)
        key = key.strip()
        if not key:
            msg = f"Invalid header {item!r}; header name cannot be empty."
            raise click.BadParameter(msg)
        lowered = key.lower()
        prior = seen_lower.get(lowered)
        if prior is not None and prior != key:
            headers.pop(prior, None)
        headers[key] = val.strip()
        seen_lower[lowered] = key
    return headers


def _normalize_client_host(host: str) -> str:
    """Normalize bind host addresses into client-connectable host tokens."""
    normalized = host.strip()
    if normalized in ("", "0.0.0.0", "::", "[::]"):
        return "127.0.0.1"
    if ":" in normalized and not normalized.startswith("["):
        return f"[{normalized}]"
    return normalized


def _parse_positive_int(raw: str | None) -> int | None:
    """Parse a positive integer string or return None when blank or invalid."""
    cleaned = (raw or "").strip()
    if not cleaned:
        return None
    try:
        parsed = int(cleaned)
    except ValueError:
        return None
    return parsed if parsed > 0 else None


def _parse_queue_options(queue_values: tuple[str, ...]) -> tuple[str, ...]:
    """Parse repeated or comma-separated --queues values into a normalized non-empty queue tuple."""
    parsed: list[str] = []
    for raw in queue_values:
        for item in raw.split(","):
            cleaned = item.strip()
            if cleaned and cleaned not in parsed:
                parsed.append(cleaned)
    return tuple(parsed) if parsed else ("default",)


def _resolve_bridge_token_source(
    *,
    oidc_audience: str | None,
    bearer_env: str | None,
    fallback_token: str | None,
) -> BridgeTokenSource:
    """Resolve an OidcTokenSource for Cloud Run/IAP or a StaticTokenSource from env or settings."""
    if oidc_audience is not None:
        cleaned_audience = oidc_audience.strip()
        if not cleaned_audience:
            msg = "--oidc-audience cannot be empty."
            raise click.BadParameter(msg)
        return OidcTokenSource(cleaned_audience)
    env_value = os.getenv(bearer_env) if bearer_env else None
    resolved_token = (env_value or fallback_token or "").strip() or None
    return StaticTokenSource(resolved_token)


def _build_mcp_catalog_summary() -> dict[str, list[str]]:
    """Construct the native Vertebra app and extract sorted MCP tools, resources, templates, prompts, and skills."""
    app = create_app()
    try:
        plugin = app.plugins.get(AgentPlugin)
        registry = plugin.mcp_registry
        tools = sorted(tool.name for tool in registry.list_tools())
        resources = sorted(resource.uri for resource in registry.list_resources())
        resource_templates = sorted(template.uriTemplate for template in registry.list_resource_templates())
        prompts = sorted(prompt.name for prompt in registry.list_prompts())
        skills: list[str] = []
        if plugin.skill_catalog is not None:
            skills = sorted(entry.uri for entry in plugin.skill_catalog.resource_entries())
        return {
            "tools": tools,
            "resources": resources,
            "resource_templates": resource_templates,
            "prompts": prompts,
            "skills": skills,
        }
    finally:
        asyncio.run(app.shutdown())
