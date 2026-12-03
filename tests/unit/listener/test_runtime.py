# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for GOE Listener Vertebra runtime verification and vtb launch command builders."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest
from vertebra import Vertebra
from vertebra.cli.dev import dev as vtb_dev_cmd
from vertebra.cli.run import run as vtb_run_cmd
from vertebra.supervisor._supervisor import resolve_shutdown_timeout_ms
from vertebra.utils.module_loader import import_app

import goe.listener.runtime as runtime_module
from goe.listener.runtime import (
    DEFAULT_APP_TARGET,
    ListenerRuntimeError,
    ListenerRuntimeReport,
    RuntimeCriterionResult,
    build_server_launch_command,
    build_worker_launch_command,
    verify_listener_runtime,
)


def test_default_app_target_imports_vertebra_instance_and_removes_redundant_alias() -> None:
    """Verify DEFAULT_APP_TARGET resolves to a live Vertebra instance via import_app and removes alias bloat."""
    assert DEFAULT_APP_TARGET == "goe.listener.app:app"
    assert not hasattr(runtime_module, "MINIMUM_VERTEBRA_VERSION")
    assert "MINIMUM_VERTEBRA_VERSION" not in runtime_module.__all__
    imported = import_app(DEFAULT_APP_TARGET)
    assert isinstance(imported, Vertebra)


def test_legacy_vertebra_gate_module_is_removed() -> None:
    """Verify the retired goe.listener.vertebra_gate module is no longer importable."""
    assert importlib.util.find_spec("goe.listener.vertebra_gate") is None


def test_verify_listener_runtime_installed_environment_passes() -> None:
    """Verify verify_listener_runtime succeeds against the installed vertebra-core>=0.9.0 runtime."""
    report = verify_listener_runtime(require_passed=True)

    assert isinstance(report, ListenerRuntimeReport)
    assert report.passed is True
    assert report.binary_path is not None
    assert Path(report.binary_path).is_file()
    assert report.failed_ids() == ()
    assert len(report.criteria) == 4
    assert all(isinstance(item, RuntimeCriterionResult) and item.passed for item in report.criteria)


def test_verify_listener_runtime_injected_metadata_and_binary_passes(tmp_path: Path) -> None:
    """Verify verify_listener_runtime accepts injected valid runtime metadata, modules, and server binary."""
    pkg_root = tmp_path / "vertebra"
    bin_dir = pkg_root / "bin"
    bin_dir.mkdir(parents=True)
    server_bin = bin_dir / "vertebra-server"
    server_bin.write_bytes(b"\x7fELF")

    fake_native = SimpleNamespace(BrokerAttachClient=object)
    fake_supervisor = SimpleNamespace(
        __all__=("find_server_binary", "run_supervisor"),
        find_server_binary=lambda: str(server_bin),
        run_supervisor=lambda **_kwargs: 0,
    )

    report = verify_listener_runtime(
        require_passed=True,
        vertebra_version="0.9.2",
        native_module=fake_native,
        package_root=pkg_root,
        supervisor_module=fake_supervisor,
    )

    assert report.passed is True
    assert report.vertebra_version == "0.9.2"
    assert report.binary_path == str(server_bin.resolve())
    assert report.failed_ids() == ()


def test_verify_listener_runtime_honors_vertebra_server_binary_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify VERTEBRA_SERVER_BINARY overrides default binary lookup when pointing to a valid file."""
    custom_bin = tmp_path / "custom-vertebra-server"
    custom_bin.write_bytes(b"\x7fELF")
    monkeypatch.setenv("VERTEBRA_SERVER_BINARY", str(custom_bin))

    report = verify_listener_runtime(require_passed=True)
    assert report.passed is True
    assert report.binary_path == str(custom_bin.resolve())


@pytest.mark.parametrize(
    ("version", "expected_passed"),
    [
        ("0.9.0", True),
        ("0.9.1", True),
        ("0.9.0.post1", True),
        ("0.10.0", True),
        ("1.0.0", True),
        ("0.8.9", False),
        ("0.8.0", False),
        ("0.7.9", False),
        ("0.2.0", False),
        ("0.9.0rc1", False),
        ("0.9.0.dev1", False),
        ("invalid-version", False),
        (None, False),
    ],
)
def test_verify_listener_runtime_version_threshold(version: str | None, expected_passed: bool) -> None:
    """Verify vertebra-core>=0.9.0 version comparison rejects pre-0.9.0, pre-release, and missing metadata."""
    report = verify_listener_runtime(require_passed=False, vertebra_version=version)
    assert report.passed is expected_passed
    if expected_passed:
        assert "vertebra_version" not in report.failed_ids()
    else:
        assert "vertebra_version" in report.failed_ids()


@pytest.mark.parametrize(
    ("vertebra_version", "create_binary", "native_ok", "supervisor_ok", "expected_failed_id"),
    [
        ("0.8.0", True, True, True, "vertebra_version"),
        ("0.9.0", False, True, True, "server_binary"),
        ("0.9.0", True, False, True, "native_extension"),
        ("0.9.0", True, True, False, "supervisor"),
    ],
)
def test_verify_listener_runtime_failures_raise_or_report(
    tmp_path: Path,
    vertebra_version: str,
    create_binary: bool,
    native_ok: bool,
    supervisor_ok: bool,
    expected_failed_id: str,
) -> None:
    """Verify missing binary, old version, or broken modules raise ListenerRuntimeError when require_passed=True."""
    pkg_root = tmp_path / "vertebra"
    bin_dir = pkg_root / "bin"
    bin_dir.mkdir(parents=True)
    if create_binary:
        (bin_dir / "vertebra-server").write_bytes(b"\x7fELF")

    fake_native = SimpleNamespace(BrokerAttachClient=object) if native_ok else None
    fake_supervisor = (
        SimpleNamespace(
            __all__=("run_supervisor",),
            run_supervisor=lambda **_kwargs: 0,
        )
        if supervisor_ok
        else SimpleNamespace(__all__=())
    )

    non_raising = verify_listener_runtime(
        require_passed=False,
        vertebra_version=vertebra_version,
        native_module=fake_native,
        package_root=pkg_root,
        supervisor_module=fake_supervisor,
    )
    assert non_raising.passed is False
    assert expected_failed_id in non_raising.failed_ids()

    with pytest.raises(ListenerRuntimeError) as exc_info:
        verify_listener_runtime(
            require_passed=True,
            vertebra_version=vertebra_version,
            native_module=fake_native,
            package_root=pkg_root,
            supervisor_module=fake_supervisor,
        )
    assert exc_info.value.report == non_raising
    assert expected_failed_id in exc_info.value.report.failed_ids()
    assert expected_failed_id in str(exc_info.value)


def test_verify_listener_runtime_falls_back_to_vtb_executable(tmp_path: Path) -> None:
    """Verify verify_listener_runtime resolves binary_path from vtb_executable when package bin is absent."""
    empty_pkg = tmp_path / "vertebra"
    empty_pkg.mkdir(parents=True)
    vtb_bin = tmp_path / "vtb"
    vtb_bin.write_text("#!/bin/sh\n", encoding="utf-8")

    report = verify_listener_runtime(
        require_passed=True,
        vertebra_version="0.9.0",
        native_module=SimpleNamespace(),
        package_root=empty_pkg,
        vtb_executable=vtb_bin,
        supervisor_module=SimpleNamespace(__all__=("run_supervisor",), run_supervisor=lambda **_kwargs: 0),
    )
    assert report.passed is True
    assert report.binary_path == str(vtb_bin.resolve())


@pytest.mark.parametrize(
    ("with_workers", "expected_worker_flag"),
    [
        (True, "--with-workers"),
        (False, "--no-workers"),
    ],
)
def test_build_server_launch_command_worker_modes(
    with_workers: bool,
    expected_worker_flag: str,
) -> None:
    """Verify build_server_launch_command emits valid vtb run argv parsed cleanly by vertebra.cli.run.run."""
    cmd = build_server_launch_command(
        host="0.0.0.0",
        port=8000,
        workers=4,
        threads=2,
        topology="shm",
        with_workers=with_workers,
        drain_timeout=30,
    )
    assert cmd == [
        "vtb",
        "run",
        "goe.listener.app:app",
        "--host",
        "0.0.0.0",
        "--port",
        "8000",
        "--workers",
        "4",
        "--threads",
        "2",
        "--topology",
        "shm",
        "--drain-timeout",
        "30000",
        expected_worker_flag,
    ]
    assert "--shutdown-timeout" not in cmd
    assert "--interface" not in cmd
    assert "asgi" not in cmd
    assert "--asgi" not in cmd

    ctx = vtb_run_cmd.make_context("run", list(cmd[2:]))
    assert ctx.params["app"] == DEFAULT_APP_TARGET
    assert ctx.params["host"] == "0.0.0.0"
    assert ctx.params["port"] == 8000
    assert ctx.params["workers"] == 4
    assert ctx.params["threads"] == 2
    assert ctx.params["topology"] == "shm"
    assert ctx.params["drain_timeout"] == 30000
    assert ctx.params["shutdown_timeout"] is None
    assert resolve_shutdown_timeout_ms(ctx.params["drain_timeout"], ctx.params["shutdown_timeout"]) == 35000
    assert ctx.params["with_workers"] is with_workers


@pytest.mark.parametrize(
    ("drain_timeout", "shutdown_timeout", "expected_shutdown_ms"),
    [
        (30, 60, 60000),
        (30, 30, 30000),
        (30, 10, 30000),
    ],
)
def test_build_server_launch_command_explicit_shutdown_timeout(
    drain_timeout: int,
    shutdown_timeout: int,
    expected_shutdown_ms: int,
) -> None:
    """Verify explicit shutdown_timeout emits a valid --shutdown-timeout flag >= drain_timeout."""
    cmd = build_server_launch_command(
        host="127.0.0.1",
        port=8000,
        workers=2,
        drain_timeout=drain_timeout,
        shutdown_timeout=shutdown_timeout,
    )
    ctx = vtb_run_cmd.make_context("run", list(cmd[2:]))
    assert ctx.params["drain_timeout"] == drain_timeout * 1000
    assert ctx.params["shutdown_timeout"] == expected_shutdown_ms
    assert (
        resolve_shutdown_timeout_ms(ctx.params["drain_timeout"], ctx.params["shutdown_timeout"]) == expected_shutdown_ms
    )


def test_build_server_launch_command_tls_and_zpages(tmp_path: Path) -> None:
    """Verify build_server_launch_command appends TLS and Z-Pages flags accepted by vertebra.cli.run.run."""
    cert_file = tmp_path / "cert.pem"
    key_file = tmp_path / "key.pem"
    cert_file.write_text("CERT", encoding="utf-8")
    key_file.write_text("KEY", encoding="utf-8")

    cmd = build_server_launch_command(
        host="127.0.0.1",
        port=8443,
        workers=2,
        threads=1,
        topology="embedded",
        with_workers=False,
        drain_timeout=15,
        tls_cert=str(cert_file),
        tls_key=str(key_file),
        zpages=True,
        reload=False,
        app_target="custom.listener:app",
    )
    assert cmd == [
        "vtb",
        "run",
        "custom.listener:app",
        "--host",
        "127.0.0.1",
        "--port",
        "8443",
        "--workers",
        "2",
        "--threads",
        "1",
        "--topology",
        "embedded",
        "--drain-timeout",
        "15000",
        "--no-workers",
        "--tls-cert",
        str(cert_file),
        "--tls-key",
        str(key_file),
        "--zpages",
    ]
    ctx = vtb_run_cmd.make_context("run", list(cmd[2:]))
    assert ctx.params["tls_cert"] == str(cert_file)
    assert ctx.params["tls_key"] == str(key_file)
    assert ctx.params["zpages"] is True
    assert ctx.params["drain_timeout"] == 15000
    assert ctx.params["shutdown_timeout"] is None
    assert resolve_shutdown_timeout_ms(ctx.params["drain_timeout"], ctx.params["shutdown_timeout"]) == 30000


@pytest.mark.parametrize(
    ("with_workers", "expected_worker_flag"),
    [
        (True, "--with-workers"),
        (False, "--no-workers"),
    ],
)
def test_build_server_launch_command_reload_targets_vtb_dev(
    with_workers: bool,
    expected_worker_flag: str,
) -> None:
    """Verify reload=True targets vtb dev and parses cleanly through vertebra.cli.dev.dev."""
    cmd = build_server_launch_command(
        host="127.0.0.1",
        port=8443,
        workers=2,
        threads=1,
        topology="embedded",
        with_workers=with_workers,
        drain_timeout=15,
        zpages=True,
        reload=True,
        app_target="custom.listener:app",
    )
    assert cmd == [
        "vtb",
        "dev",
        "custom.listener:app",
        "--host",
        "127.0.0.1",
        "--port",
        "8443",
        expected_worker_flag,
    ]
    ctx = vtb_dev_cmd.make_context("dev", list(cmd[2:]))
    assert ctx.params["app"] == "custom.listener:app"
    assert ctx.params["host"] == "127.0.0.1"
    assert ctx.params["port"] == 8443
    assert ctx.params["with_workers"] is with_workers
    assert ctx.params["no_reload"] is False


@pytest.mark.parametrize(
    ("queues", "concurrency", "drain_timeout", "health_port", "expected_cmd", "expected_lanes"),
    [
        (
            ("default",),
            2,
            30,
            None,
            [
                "vtb",
                "run",
                "goe.listener.app:app",
                "--worker-only",
                "--queues",
                "default",
                "--lane-concurrency",
                "default=2",
                "--drain-timeout",
                "30000",
            ],
            "default=2",
        ),
        (
            ("default", "priority"),
            4,
            45,
            8081,
            [
                "vtb",
                "run",
                "goe.listener.app:app",
                "--worker-only",
                "--queues",
                "default,priority",
                "--lane-concurrency",
                "default=4,priority=4",
                "--drain-timeout",
                "45000",
                "--port",
                "8081",
            ],
            "default=4,priority=4",
        ),
        (
            ("", "  "),
            1,
            20,
            None,
            [
                "vtb",
                "run",
                "goe.listener.app:app",
                "--worker-only",
                "--queues",
                "default",
                "--lane-concurrency",
                "default=1",
                "--drain-timeout",
                "20000",
            ],
            "default=1",
        ),
    ],
)
def test_build_worker_launch_command(
    queues: tuple[str, ...],
    concurrency: int,
    drain_timeout: int,
    health_port: int | None,
    expected_cmd: list[str],
    expected_lanes: str,
) -> None:
    """Verify build_worker_launch_command emits valid vtb run --worker-only argv parsed by vertebra.cli.run.run."""
    cmd = build_worker_launch_command(
        queues=queues,
        concurrency=concurrency,
        drain_timeout=drain_timeout,
        health_port=health_port,
    )
    assert cmd == expected_cmd

    ctx = vtb_run_cmd.make_context("run", list(cmd[2:]))
    assert ctx.params["app"] == DEFAULT_APP_TARGET
    assert ctx.params["worker_only"] is True
    assert ctx.params["lane_concurrency"] == expected_lanes
    assert ctx.params["drain_timeout"] == drain_timeout * 1000
    if health_port is not None:
        assert ctx.params["port"] == health_port
