# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Vertebra runtime readiness verifier and vtb launch command builders for the GOE Listener."""

from __future__ import annotations

import importlib
import os
import re
import shutil
import sys
from collections.abc import Sequence
from importlib import metadata
from pathlib import Path
from types import ModuleType
from typing import ClassVar, Final

from goe.exceptions import GOEError
from goe.typing import UNSET, FrozenBaseStruct, UnsetType

__all__ = (
    "DEFAULT_APP_TARGET",
    "MIN_VERTEBRA_VERSION",
    "ListenerRuntimeError",
    "ListenerRuntimeReport",
    "RuntimeCriterionResult",
    "build_server_launch_command",
    "build_worker_launch_command",
    "verify_listener_runtime",
)

DEFAULT_APP_TARGET: Final[str] = "goe.listener.app:app"
MIN_VERTEBRA_VERSION: Final[tuple[int, int, int]] = (0, 9, 0)
_VERSION_RE: Final[re.Pattern[str]] = re.compile(
    r"^v?(?P<release>\d+(?:\.\d+)*)"
    r"(?:(?P<pre>a|b|rc|alpha|beta|c|pre|preview|\.dev|dev)\d*)?"
    r"(?:\.post\d+)?"
    r"(?:\+[A-Za-z0-9._-]+)?$",
    re.IGNORECASE,
)


class RuntimeCriterionResult(FrozenBaseStruct, frozen=True):
    """Verification outcome for a single Vertebra Listener runtime criterion."""

    criterion_id: str
    title: str
    passed: bool
    detail: str


class ListenerRuntimeReport(FrozenBaseStruct, frozen=True):
    """Aggregate readiness report for the Vertebra Listener server and worker runtime."""

    vertebra_version: str
    passed: bool
    binary_path: str | None
    criteria: tuple[RuntimeCriterionResult, ...]

    def failed_ids(self) -> tuple[str, ...]:
        """Return tuple of criterion IDs that did not pass."""
        return tuple(item.criterion_id for item in self.criteria if not item.passed)


class ListenerRuntimeError(GOEError):
    """Raised when the installed Vertebra runtime fails one or more readiness checks."""

    default_code: ClassVar[str] = "LISTENER_RUNTIME_ERROR"

    def __init__(self, report: ListenerRuntimeReport) -> None:
        self.report = report
        failed = ", ".join(f"{item.criterion_id} ({item.detail})" for item in report.criteria if not item.passed)
        super().__init__(
            f"Vertebra Listener runtime verification failed: {failed}",
            details={
                "vertebra_version": report.vertebra_version,
                "failed_ids": list(report.failed_ids()),
            },
        )


def verify_listener_runtime(
    *,
    require_passed: bool = True,
    vertebra_version: str | None | UnsetType = UNSET,
    native_module: object | None | UnsetType = UNSET,
    package_root: Path | None | UnsetType = UNSET,
    vtb_executable: str | Path | None | UnsetType = UNSET,
    supervisor_module: object | None | UnsetType = UNSET,
) -> ListenerRuntimeReport:
    """Verify vertebra-core>=0.9.0 metadata, native extension, server binary, and supervisor exports."""
    version_criterion, resolved_version = _check_vertebra_version(vertebra_version)
    native_criterion = _check_native_extension(native_module)
    binary_criterion, binary_path = _check_server_binary(
        package_root=package_root,
        vtb_executable=vtb_executable,
    )
    supervisor_criterion = _check_supervisor_module(supervisor_module)

    criteria = (
        version_criterion,
        native_criterion,
        binary_criterion,
        supervisor_criterion,
    )
    overall_passed = all(item.passed for item in criteria)
    report = ListenerRuntimeReport(
        vertebra_version=resolved_version,
        passed=overall_passed,
        binary_path=binary_path,
        criteria=criteria,
    )
    if require_passed and not overall_passed:
        raise ListenerRuntimeError(report)
    return report


def build_server_launch_command(
    *,
    host: str,
    port: int,
    workers: int,
    threads: int = 1,
    topology: str = "shm",
    with_workers: bool = True,
    drain_timeout: int = 30,
    shutdown_timeout: int | None = None,
    tls_cert: str | None = None,
    tls_key: str | None = None,
    zpages: bool = False,
    reload: bool = False,
    app_target: str = DEFAULT_APP_TARGET,
) -> list[str]:
    """Build the native vtb run or vtb dev argv list for the GOE Listener HTTP server.

    ``drain_timeout`` and ``shutdown_timeout`` are specified in seconds and converted to
    milliseconds for ``vtb run`` (``--drain-timeout`` / ``--shutdown-timeout``). When
    ``shutdown_timeout`` is omitted, ``--shutdown-timeout`` is not passed so ``vtb run``
    applies its native ``max(30000, drain_timeout + 5000)`` default. Explicit values below
    ``drain_timeout`` are clamped to ``drain_timeout`` so ``vtb run`` validation passes.
    When ``reload=True``, the builder targets ``vtb dev`` because ``vtb run`` does not accept
    a ``--reload`` flag.
    """
    if reload:
        return [
            "vtb",
            "dev",
            app_target,
            "--host",
            str(host),
            "--port",
            str(port),
            "--with-workers" if with_workers else "--no-workers",
        ]
    resolved_drain = max(1, int(drain_timeout))
    cmd: list[str] = [
        "vtb",
        "run",
        app_target,
        "--host",
        str(host),
        "--port",
        str(port),
        "--workers",
        str(workers),
        "--threads",
        str(threads),
        "--topology",
        str(topology),
        "--drain-timeout",
        str(resolved_drain * 1000),
    ]
    if shutdown_timeout is not None:
        resolved_shutdown = max(resolved_drain, int(shutdown_timeout))
        cmd.extend(["--shutdown-timeout", str(resolved_shutdown * 1000)])
    cmd.append("--with-workers" if with_workers else "--no-workers")
    if tls_cert:
        cmd.extend(["--tls-cert", str(tls_cert)])
    if tls_key:
        cmd.extend(["--tls-key", str(tls_key)])
    if zpages:
        cmd.append("--zpages")
    return cmd


def build_worker_launch_command(
    *,
    queues: Sequence[str] = ("default",),
    concurrency: int = 2,
    drain_timeout: int = 30,
    health_port: int | None = None,
    app_target: str = DEFAULT_APP_TARGET,
) -> list[str]:
    """Build the vtb run --worker-only argv list for dedicated GOE Listener worker lanes.

    Maps queue concurrency to ``--lane-concurrency`` (``<queue>=<concurrency>`` per lane),
    converts ``drain_timeout`` from seconds to milliseconds for ``--drain-timeout``, and
    binds ``health_port`` via ``--port``.
    """
    normalized_queues: list[str] = []
    for item in queues:
        cleaned = item.strip() if item else ""
        if cleaned and cleaned not in normalized_queues:
            normalized_queues.append(cleaned)
    if not normalized_queues:
        normalized_queues = ["default"]
    resolved_concurrency = max(1, int(concurrency))
    resolved_drain = max(1, int(drain_timeout))
    lane_concurrency = ",".join(f"{queue}={resolved_concurrency}" for queue in normalized_queues)
    cmd: list[str] = [
        "vtb",
        "run",
        app_target,
        "--worker-only",
        "--queues",
        ",".join(normalized_queues),
        "--lane-concurrency",
        lane_concurrency,
        "--drain-timeout",
        str(resolved_drain * 1000),
    ]
    if health_port is not None:
        cmd.extend(["--port", str(health_port)])
    return cmd


def _check_vertebra_version(
    version_override: str | None | UnsetType,
) -> tuple[RuntimeCriterionResult, str]:
    """Verify vertebra-core>=0.9.0 package metadata is installed."""
    resolved = _resolve_vertebra_version() if isinstance(version_override, UnsetType) else version_override
    min_str = ".".join(str(part) for part in MIN_VERTEBRA_VERSION)
    if resolved is None:
        return (
            RuntimeCriterionResult(
                criterion_id="vertebra_version",
                title=f"vertebra-core>={min_str} package metadata",
                passed=False,
                detail="vertebra-core distribution metadata not found",
            ),
            "uninstalled",
        )
    passed = _is_version_at_least(resolved, MIN_VERTEBRA_VERSION)
    return (
        RuntimeCriterionResult(
            criterion_id="vertebra_version",
            title=f"vertebra-core>={min_str} package metadata",
            passed=passed,
            detail=(
                f"vertebra-core=={resolved} satisfies >={min_str}"
                if passed
                else f"vertebra-core=={resolved} is below minimum {min_str}"
            ),
        ),
        resolved,
    )


def _check_native_extension(native_override: object | None | UnsetType) -> RuntimeCriterionResult:
    """Verify vertebra._vertebra Rust extension module can be imported."""
    mod = _import_module_optional("vertebra._vertebra") if isinstance(native_override, UnsetType) else native_override
    passed = mod is not None
    return RuntimeCriterionResult(
        criterion_id="native_extension",
        title="Vertebra Rust extension (vertebra._vertebra)",
        passed=passed,
        detail=(
            "vertebra._vertebra native extension loaded"
            if passed
            else "vertebra._vertebra native extension could not be imported"
        ),
    )


def _check_server_binary(
    *,
    package_root: Path | None | UnsetType,
    vtb_executable: str | Path | None | UnsetType,
) -> tuple[RuntimeCriterionResult, str | None]:
    """Verify bundled vertebra/bin/vertebra-server or vtb CLI executable exists."""
    resolved = _resolve_runtime_binary(package_root=package_root, vtb_executable=vtb_executable)
    passed = resolved is not None
    criterion = RuntimeCriterionResult(
        criterion_id="server_binary",
        title="Bundled vertebra-server binary or vtb executable",
        passed=passed,
        detail=(
            f"Resolved runtime binary at {resolved}"
            if resolved is not None
            else "Missing bundled vertebra/bin/vertebra-server (or vtb) executable"
        ),
    )
    return criterion, resolved


def _check_supervisor_module(supervisor_override: object | None | UnsetType) -> RuntimeCriterionResult:
    """Verify vertebra.supervisor exports public process supervision entrypoints."""
    mod = (
        _import_module_optional("vertebra.supervisor")
        if isinstance(supervisor_override, UnsetType)
        else supervisor_override
    )
    if mod is None:
        return RuntimeCriterionResult(
            criterion_id="supervisor",
            title="Public vertebra.supervisor runtime exports",
            passed=False,
            detail="vertebra.supervisor could not be imported",
        )
    exported = tuple(getattr(mod, "__all__", ()))
    has_supervisor = callable(getattr(mod, "run_supervisor", None))
    return RuntimeCriterionResult(
        criterion_id="supervisor",
        title="Public vertebra.supervisor runtime exports",
        passed=has_supervisor,
        detail=(
            f"Exported symbols: {exported}"
            if has_supervisor
            else "vertebra.supervisor lacks callable run_supervisor export"
        ),
    )


def _resolve_runtime_binary(
    *,
    package_root: Path | None | UnsetType,
    vtb_executable: str | Path | None | UnsetType,
) -> str | None:
    """Locate vertebra-server inside the package root, VERTEBRA_SERVER_BINARY, or vtb on PATH."""
    if isinstance(package_root, UnsetType) and isinstance(vtb_executable, UnsetType):
        env_binary = (os.environ.get("VERTEBRA_SERVER_BINARY") or "").strip()
        if env_binary:
            env_path = Path(env_binary)
            if env_path.is_file():
                return str(env_path.resolve())

    root = _locate_vertebra_package_root() if isinstance(package_root, UnsetType) else package_root
    if root is not None:
        bundled = _find_bundled_server_binary(root)
        if bundled is not None:
            return bundled

    if not isinstance(vtb_executable, UnsetType):
        if vtb_executable is None:
            return None
        return _resolve_vtb_candidate(vtb_executable)

    if not isinstance(package_root, UnsetType):
        return None

    candidate_dirs: list[str] = [str(Path(sys.executable).parent)]
    resolved_parent = str(Path(sys.executable).resolve().parent)
    if resolved_parent not in candidate_dirs:
        candidate_dirs.append(resolved_parent)
    system_path = os.environ.get("PATH", "")
    if system_path:
        candidate_dirs.append(system_path)
    search_path = os.pathsep.join(candidate_dirs)
    discovered = shutil.which("vtb", path=search_path)
    return str(Path(discovered).resolve()) if discovered else None


def _find_bundled_server_binary(root: Path) -> str | None:
    """Check root/bin/vertebra-server and root/bin/vertebra-server.exe."""
    for binary_name in ("vertebra-server", "vertebra-server.exe"):
        candidate = root / "bin" / binary_name
        if candidate.is_file():
            return str(candidate.resolve())
    return None


def _resolve_vtb_candidate(vtb_executable: str | Path) -> str | None:
    """Resolve an explicit vtb path or executable name."""
    candidate_path = Path(vtb_executable)
    if candidate_path.is_file():
        return str(candidate_path.resolve())
    discovered = shutil.which(str(vtb_executable))
    return str(Path(discovered).resolve()) if discovered else None


def _locate_vertebra_package_root() -> Path | None:
    """Return the installed vertebra package directory when importable."""
    mod = _import_module_optional("vertebra")
    mod_file = getattr(mod, "__file__", None) if mod is not None else None
    return Path(mod_file).resolve().parent if isinstance(mod_file, str) and mod_file else None


def _resolve_vertebra_version() -> str | None:
    """Resolve the installed vertebra-core (or vertebra) distribution version."""
    for dist_name in ("vertebra-core", "vertebra"):
        try:
            return metadata.version(dist_name)
        except metadata.PackageNotFoundError:
            continue
    return None


def _import_module_optional(module_name: str) -> ModuleType | None:
    """Import module_name dynamically without caching failures across calls."""
    try:
        return importlib.import_module(module_name)
    except ImportError:
        return None


def _is_version_at_least(raw_version: str, minimum: tuple[int, int, int]) -> bool:
    """Return True when PEP 440 version string raw_version is greater than or equal to minimum."""
    match = _VERSION_RE.match(raw_version.strip())
    if match is None:
        return False
    parts = [int(token) for token in match.group("release").split(".")]
    while len(parts) < len(minimum):
        parts.append(0)
    release_tuple = tuple(parts)
    min_padded = minimum + (0,) * (len(release_tuple) - len(minimum))
    if match.group("pre"):
        return release_tuple > min_padded
    return release_tuple >= min_padded
