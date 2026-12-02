# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Assemble standalone GOE executables with a-scie/jump and python-build-standalone."""

from __future__ import annotations

import argparse
import gzip
import hashlib
import http.client
import os
import platform as host_platform
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from goe.serializers import encode_json, format_json

if TYPE_CHECKING:
    from msgspec import Struct as FrozenBaseStruct
else:
    from goe.typing import FrozenBaseStruct

__all__ = (
    "DEFAULT_CACHE_DIRNAME",
    "DEFAULT_SCIE_BASE",
    "DEFAULT_SCIE_EXTRAS",
    "PBS_BASE_URL",
    "PBS_RELEASE_TAG",
    "PYTHON_FULL_VERSION",
    "PYTHON_VERSION",
    "SCIE_JUMP_BASE_URL",
    "SCIE_JUMP_TAG",
    "SCIE_JUMP_VERSION",
    "TARGET_SPECS",
    "ScieBuildError",
    "ScieBuildResult",
    "TargetSpec",
    "assemble_scie",
    "build_parser",
    "build_scie",
    "compute_sha256",
    "detect_host_target",
    "download_verified_file",
    "export_locked_requirements",
    "extract_python_archive",
    "main",
    "pack_python_distribution",
    "parse_sha256_text",
    "render_lift_manifest",
    "resolve_scie_jump_binary",
    "resolve_target",
    "resolve_wheel_path",
    "stage_site_packages",
    "verify_sha256",
    "write_sha256_sidecar",
)

SCIE_JUMP_VERSION: str = "1.13.0"
SCIE_JUMP_TAG: str = f"v{SCIE_JUMP_VERSION}"
SCIE_JUMP_BASE_URL: str = f"https://github.com/a-scie/jump/releases/download/{SCIE_JUMP_TAG}"
PYTHON_VERSION: str = "3.13"
PYTHON_FULL_VERSION: str = "3.13.12"
PBS_RELEASE_TAG: str = "20260211"
PBS_BASE_URL: str = f"https://github.com/astral-sh/python-build-standalone/releases/download/{PBS_RELEASE_TAG}"
DEFAULT_SCIE_BASE: str = "{scie.env.SCIE_BASE={scie.user.home}/.goe/runtime}"
DEFAULT_CACHE_DIRNAME: str = ".cache/scie-builder"
DEFAULT_SCIE_EXTRAS: tuple[str, ...] = ("mssql", "otel", "snowflake")

_SHA256_HEX_RE: re.Pattern[str] = re.compile(r"^[0-9a-f]{64}$")
_GOE_BOOTSTRAP_CODE: str = "import sys; from goe.cli.main import main; sys.argv[0] = 'goe'; main()"
_PYTHON_SHEBANG_RE: re.Pattern[bytes] = re.compile(
    rb"^#!(?:[^\r\n]*[/ \t])?python(?:\d+(?:\.\d+)*)?(?:[ \t][^\r\n]*)?(?:\r?\n|\Z)",
    re.IGNORECASE,
)
_SH_EXEC_WRAPPER_RE: re.Pattern[bytes] = re.compile(
    rb"^#!(?:/usr/bin/env[ \t]+sh|/bin/sh)[ \t]*\r?\n'''exec'[ \t]+[^\r\n]*python[^\r\n]*\r?\n'[ \t]*'''[ \t]*\r?\n",
    re.IGNORECASE,
)


class ScieBuildError(RuntimeError):
    """Raised when downloading, verifying, staging, or assembling a GOE scie fails."""


class TargetSpec(FrozenBaseStruct, frozen=True):
    """Pinned platform coordinates, URLs, and SHA-256 digests for a GOE scie target."""

    name: str
    os_name: Literal["linux", "darwin", "windows"]
    arch: Literal["x86_64", "aarch64"]
    uv_platform: str
    python_triple: str
    python_version: str
    python_url: str
    python_sha256: str
    scie_jump_asset: str
    scie_jump_url: str
    scie_jump_sha256_url: str
    scie_jump_sha256: str | None = None
    archive_format: Literal["tar.gz", "zip"] = "tar.gz"
    executable_suffix: str = ""

    @property
    def is_windows(self) -> bool:
        """Return True when the target operating system is Windows."""
        return self.os_name == "windows"

    @property
    def is_macos(self) -> bool:
        """Return True when the target operating system is macOS."""
        return self.os_name == "darwin"

    @property
    def is_linux(self) -> bool:
        """Return True when the target operating system is Linux."""
        return self.os_name == "linux"

    @property
    def python_executable_relpath(self) -> str:
        """Return the Python interpreter path relative to the extracted python-dist root."""
        return "python/python.exe" if self.is_windows else "python/bin/python3"

    @property
    def site_packages_relpath(self) -> str:
        """Return the site-packages directory path relative to the extracted python-dist root."""
        if self.is_windows:
            return "python/Lib/site-packages"
        return f"python/lib/python{self.python_version}/site-packages"

    @property
    def certifi_ca_relpath(self) -> str:
        """Return the bundled certifi CA certificate path relative to the extracted python-dist root."""
        return f"{self.site_packages_relpath}/certifi/cacert.pem"

    @property
    def library_path_env_var(self) -> str | None:
        """Return the dynamic loader library path environment variable for the target OS."""
        if self.is_linux:
            return "LD_LIBRARY_PATH"
        if self.is_macos:
            return "DYLD_FALLBACK_LIBRARY_PATH"
        return None

    @property
    def output_filename(self) -> str:
        """Return the standalone executable filename for this target."""
        return f"goe-{self.name}{self.executable_suffix}"

    @property
    def packed_archive_name(self) -> str:
        """Return the packed Python distribution filename referenced by lift.json."""
        return f"python-dist.{self.archive_format}"


class ScieBuildResult(FrozenBaseStruct, frozen=True):
    """Completed scie executable build metadata and checksum sidecar paths."""

    target: TargetSpec
    binary_path: Path
    sha256_path: Path
    sha256: str
    python_archive_sha256: str
    packed_archive_sha256: str


TARGET_SPECS: Mapping[str, TargetSpec] = {
    "linux-x86_64": TargetSpec(
        name="linux-x86_64",
        os_name="linux",
        arch="x86_64",
        uv_platform="x86_64-manylinux_2_28",
        python_triple="x86_64-unknown-linux-gnu",
        python_version=PYTHON_VERSION,
        python_url=(
            f"{PBS_BASE_URL}/cpython-{PYTHON_FULL_VERSION}%2B{PBS_RELEASE_TAG}"
            "-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz"
        ),
        python_sha256="bab0e2aeec8a32a7f5cb62240d088d50ea468ef6d7522681bc171d527a5ba6f8",
        scie_jump_asset="scie-jump-linux-x86_64",
        scie_jump_url=f"{SCIE_JUMP_BASE_URL}/scie-jump-linux-x86_64",
        scie_jump_sha256_url=f"{SCIE_JUMP_BASE_URL}/scie-jump-linux-x86_64.sha256",
        scie_jump_sha256="da6d8f18fef078452e4b4942039fcb068e3571cf24f4c40c6cc6ec8dd67eb7fb",
        archive_format="tar.gz",
        executable_suffix="",
    ),
    "linux-aarch64": TargetSpec(
        name="linux-aarch64",
        os_name="linux",
        arch="aarch64",
        uv_platform="aarch64-manylinux_2_28",
        python_triple="aarch64-unknown-linux-gnu",
        python_version=PYTHON_VERSION,
        python_url=(
            f"{PBS_BASE_URL}/cpython-{PYTHON_FULL_VERSION}%2B{PBS_RELEASE_TAG}"
            "-aarch64-unknown-linux-gnu-install_only_stripped.tar.gz"
        ),
        python_sha256="180918f7fe5384bc09cf836103a5318a94a15725fa64df2005caedd56c36d64c",
        scie_jump_asset="scie-jump-linux-aarch64",
        scie_jump_url=f"{SCIE_JUMP_BASE_URL}/scie-jump-linux-aarch64",
        scie_jump_sha256_url=f"{SCIE_JUMP_BASE_URL}/scie-jump-linux-aarch64.sha256",
        scie_jump_sha256="08855450bc52b04f70f1e9b838b2f16e27655034989a44a74b6e062d6d8492c2",
        archive_format="tar.gz",
        executable_suffix="",
    ),
    "macos-aarch64": TargetSpec(
        name="macos-aarch64",
        os_name="darwin",
        arch="aarch64",
        uv_platform="aarch64-apple-darwin",
        python_triple="aarch64-apple-darwin",
        python_version=PYTHON_VERSION,
        python_url=(
            f"{PBS_BASE_URL}/cpython-{PYTHON_FULL_VERSION}%2B{PBS_RELEASE_TAG}"
            "-aarch64-apple-darwin-install_only_stripped.tar.gz"
        ),
        python_sha256="fdf98aad59d6fb99a0fc42a0392956bd7f246793003c1789b798f20e38b8ae75",
        scie_jump_asset="scie-jump-macos-aarch64",
        scie_jump_url=f"{SCIE_JUMP_BASE_URL}/scie-jump-macos-aarch64",
        scie_jump_sha256_url=f"{SCIE_JUMP_BASE_URL}/scie-jump-macos-aarch64.sha256",
        scie_jump_sha256="a17ccad392ca4437f0c9040da9c8fc98552de4c452fc4f64b21f7d1f8099829b",
        archive_format="tar.gz",
        executable_suffix="",
    ),
    "macos-x86_64": TargetSpec(
        name="macos-x86_64",
        os_name="darwin",
        arch="x86_64",
        uv_platform="x86_64-apple-darwin",
        python_triple="x86_64-apple-darwin",
        python_version=PYTHON_VERSION,
        python_url=(
            f"{PBS_BASE_URL}/cpython-{PYTHON_FULL_VERSION}%2B{PBS_RELEASE_TAG}"
            "-x86_64-apple-darwin-install_only_stripped.tar.gz"
        ),
        python_sha256="a43f811568fba89d788fa822d85b7f18822f695d76f96709dca017dc9b86b263",
        scie_jump_asset="scie-jump-macos-x86_64",
        scie_jump_url=f"{SCIE_JUMP_BASE_URL}/scie-jump-macos-x86_64",
        scie_jump_sha256_url=f"{SCIE_JUMP_BASE_URL}/scie-jump-macos-x86_64.sha256",
        scie_jump_sha256="1226dbf8fc6c0e045b684b816eb407433c118e0555b1cde08c5df7492b1e88e7",
        archive_format="tar.gz",
        executable_suffix="",
    ),
    "windows-x86_64": TargetSpec(
        name="windows-x86_64",
        os_name="windows",
        arch="x86_64",
        uv_platform="x86_64-pc-windows-msvc",
        python_triple="x86_64-pc-windows-msvc",
        python_version=PYTHON_VERSION,
        python_url=(
            f"{PBS_BASE_URL}/cpython-{PYTHON_FULL_VERSION}%2B{PBS_RELEASE_TAG}"
            "-x86_64-pc-windows-msvc-install_only_stripped.tar.gz"
        ),
        python_sha256="b73415a86dcf298a2f4a585c5371fb1cf003576d2bdc2b80a34d5321284b2ed4",
        scie_jump_asset="scie-jump-windows-x86_64.exe",
        scie_jump_url=f"{SCIE_JUMP_BASE_URL}/scie-jump-windows-x86_64.exe",
        scie_jump_sha256_url=f"{SCIE_JUMP_BASE_URL}/scie-jump-windows-x86_64.exe.sha256",
        scie_jump_sha256="813d53ede4099518153edcbc97023a2afd003cad3d15d7b7af2910e797781221",
        archive_format="zip",
        executable_suffix=".exe",
    ),
}


def detect_host_target(*, system: str | None = None, machine: str | None = None) -> TargetSpec:
    """Detect the host operating system and architecture as a canonical TargetSpec."""
    resolved_system = (system if system is not None else sys.platform).lower()
    resolved_machine = (machine if machine is not None else host_platform.machine()).lower()

    if resolved_machine in {"x86_64", "amd64"}:
        arch = "x86_64"
    elif resolved_machine in {"aarch64", "arm64"}:
        arch = "aarch64"
    else:
        msg = f"Unsupported host architecture: {resolved_machine!r}"
        raise ScieBuildError(msg)

    if resolved_system.startswith("linux"):
        name = f"linux-{arch}"
    elif resolved_system == "darwin":
        name = f"macos-{arch}"
    elif resolved_system.startswith(("win", "cygwin")):
        name = f"windows-{arch}"
    else:
        msg = f"Unsupported host operating system: {resolved_system!r}"
        raise ScieBuildError(msg)

    return resolve_target(name)


def resolve_target(target_name: str | None) -> TargetSpec:
    """Resolve a target name into its pinned TargetSpec, defaulting to the host platform."""
    if not target_name:
        return detect_host_target()
    spec = TARGET_SPECS.get(target_name)
    if spec is None:
        supported = ", ".join(sorted(TARGET_SPECS))
        msg = f"Unsupported scie target {target_name!r}; expected one of: {supported}"
        raise ScieBuildError(msg)
    return spec


def compute_sha256(path: Path) -> str:
    """Stream a file from disk and return its lowercase hexadecimal SHA-256 digest."""
    try:
        with path.open("rb") as handle:
            return hashlib.file_digest(handle, "sha256").hexdigest()
    except OSError as exc:
        msg = f"Failed to hash {path}: {exc}"
        raise ScieBuildError(msg) from exc


def parse_sha256_text(text: str, *, expected_filename: str | None = None) -> str:
    """Parse a SHA-256 sidecar text payload and validate optional filename metadata."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        msg = "SHA-256 checksum payload is empty"
        raise ScieBuildError(msg)
    parts = lines[0].split(maxsplit=1)
    digest = _normalize_sha256(parts[0])
    if expected_filename is not None and len(parts) == 2:
        recorded_name = Path(parts[1].strip().lstrip("*")).name
        if recorded_name != expected_filename:
            msg = f"SHA-256 sidecar references {recorded_name!r}, expected {expected_filename!r}"
            raise ScieBuildError(msg)
    return digest


def verify_sha256(path: Path, expected_digest: str) -> str:
    """Verify a file against an expected SHA-256 hex digest, raising ScieBuildError on mismatch."""
    expected = _normalize_sha256(expected_digest)
    actual = compute_sha256(path)
    if actual != expected:
        msg = f"SHA-256 digest mismatch for {path.name}: expected {expected}, got {actual}"
        raise ScieBuildError(msg)
    return actual


def write_sha256_sidecar(artifact_path: Path, *, digest: str | None = None) -> Path:
    """Write a standard '<digest>  <filename>' SHA-256 sidecar file next to artifact_path."""
    resolved_digest = _normalize_sha256(digest) if digest is not None else compute_sha256(artifact_path)
    sidecar_path = artifact_path.with_name(f"{artifact_path.name}.sha256")
    sidecar_path.write_text(f"{resolved_digest}  {artifact_path.name}\n", encoding="utf-8")
    return sidecar_path


def download_verified_file(
    url: str,
    dest: Path,
    *,
    expected_sha256: str,
    refresh: bool = False,
    max_retries: int = 3,
) -> Path:
    """Download a file into dest with atomic replacement and mandatory SHA-256 verification."""
    expected = _normalize_sha256(expected_sha256)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_file() and not refresh:
        if compute_sha256(dest) == expected:
            return dest
        dest.unlink()

    _validate_download_url(url)
    last_error: Exception | None = None
    for _ in range(max_retries):
        part_path: Path | None = None
        replaced = False
        try:
            with (
                urllib.request.urlopen(url, timeout=120) as response,
                tempfile.NamedTemporaryFile(
                    mode="wb",
                    dir=dest.parent,
                    prefix=f".{dest.name}.",
                    suffix=".part",
                    delete=False,
                ) as handle,
            ):
                part_path = Path(handle.name)
                shutil.copyfileobj(response, handle)
            if part_path.stat().st_size == 0:
                msg = f"Downloaded empty payload from {url}"
                raise ScieBuildError(msg)
            verify_sha256(part_path, expected)
            part_path.replace(dest)
            replaced = True
            return dest
        except ScieBuildError:
            raise
        except (urllib.error.URLError, http.client.HTTPException, OSError) as exc:
            last_error = exc
        finally:
            if not replaced and part_path is not None:
                part_path.unlink(missing_ok=True)

    msg = f"Failed to download {url} after {max_retries} attempt(s): {last_error}"
    raise ScieBuildError(msg) from last_error


def resolve_scie_jump_binary(
    target: TargetSpec,
    cache_dir: Path,
    *,
    local_path: Path | None = None,
    expected_sha256: str | None = None,
    refresh: bool = False,
) -> Path:
    """Resolve and SHA-256-verify the scie-jump binary for target from a local file or cache."""
    if local_path is not None:
        resolved = local_path.expanduser().resolve()
        if not resolved.is_file():
            msg = f"Local scie-jump binary not found: {resolved}"
            raise ScieBuildError(msg)
        digest = _resolve_local_scie_jump_digest(resolved, target, expected_sha256)
        verify_sha256(resolved, digest)
        return resolved

    digest = (
        expected_sha256
        or target.scie_jump_sha256
        or _fetch_remote_sha256(
            target.scie_jump_sha256_url,
            expected_filename=target.scie_jump_asset,
        )
    )
    dest = cache_dir / "scie-jump" / SCIE_JUMP_TAG / target.scie_jump_asset
    downloaded = download_verified_file(
        target.scie_jump_url,
        dest,
        expected_sha256=digest,
        refresh=refresh,
    )
    if not target.is_windows:
        downloaded.chmod(downloaded.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return downloaded


def extract_python_archive(archive_path: Path, extract_dir: Path, *, expected_sha256: str) -> Path:
    """Verify a CPython archive's SHA-256 digest before extracting safely with filter='data'."""
    if not archive_path.is_file():
        msg = f"Python runtime archive not found: {archive_path}"
        raise ScieBuildError(msg)
    verify_sha256(archive_path, expected_sha256)
    extract_dir.mkdir(parents=True, exist_ok=True)
    try:
        with tarfile.open(archive_path, "r:gz") as archive:
            archive.extractall(extract_dir, filter="data")
    except (tarfile.TarError, OSError) as exc:
        msg = f"Failed to extract Python archive {archive_path.name}: {exc}"
        raise ScieBuildError(msg) from exc

    python_root = extract_dir / "python"
    if not python_root.is_dir():
        msg = f"Extracted archive {archive_path.name} does not contain a top-level python/ directory"
        raise ScieBuildError(msg)
    return python_root


def resolve_wheel_path(wheel: Path | None, *, output_dir: Path) -> Path:
    """Resolve an explicit GOE wheel path or discover the single built wheel inside output_dir."""
    if wheel is not None:
        resolved = wheel.expanduser().resolve()
        if not resolved.is_file() or resolved.suffix != ".whl":
            msg = f"Wheel path does not exist or is not a .whl file: {resolved}"
            raise ScieBuildError(msg)
        return resolved

    candidates = sorted(output_dir.glob("goe_framework-*.whl")) if output_dir.is_dir() else []
    if not candidates:
        msg = f"No goe_framework-*.whl found in {output_dir}; run 'uv build --wheel --clear' or pass --wheel"
        raise ScieBuildError(msg)
    if len(candidates) > 1:
        names = ", ".join(item.name for item in candidates)
        msg = f"Multiple GOE wheels found in {output_dir} ({names}); pass --wheel or rebuild with --clear"
        raise ScieBuildError(msg)
    return candidates[0].resolve()


def export_locked_requirements(
    project_dir: Path,
    output_path: Path,
    *,
    uv_bin: str = "uv",
    extras: Sequence[str] = DEFAULT_SCIE_EXTRAS,
) -> Path:
    """Export locked runtime requirements for binary-wheel extras from uv.lock without the project entry."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        uv_bin,
        "export",
        "--format",
        "requirements.txt",
        "--color",
        "never",
        "--no-annotate",
        "--frozen",
        "--no-dev",
        "--no-editable",
        "--no-hashes",
        "--no-header",
        "--no-emit-project",
    ]
    for extra in extras:
        cmd.extend(["--extra", extra])
    cmd.extend(["-o", str(output_path)])
    _run_command(cmd, cwd=project_dir, step_label="uv export")
    return output_path


def stage_site_packages(
    python_root: Path,
    target: TargetSpec,
    requirements_path: Path,
    wheel_path: Path,
    *,
    host_target: TargetSpec | None = None,
    uv_bin: str = "uv",
    index_url: str | None = None,
    extra_index_urls: Sequence[str] = (),
) -> Path:
    """Install locked requirements and the GOE wheel into the target runtime's site-packages."""
    site_packages = _resolve_site_packages_dir(python_root, target)
    site_packages.mkdir(parents=True, exist_ok=True)
    is_native = host_target is not None and host_target.name == target.name

    cmd: list[str] = [
        uv_bin,
        "pip",
        "install",
        "--target",
        str(site_packages),
        "--only-binary=:all:",
        "--reinstall",
    ]
    if is_native:
        staged_python = python_root.parent / target.python_executable_relpath
        cmd.extend(["--python", str(staged_python), "--compile-bytecode"])
    else:
        cmd.extend(["--python-platform", target.uv_platform, "--python-version", target.python_version])

    if index_url:
        cmd.extend(["--index-url", index_url])
    for extra_url in extra_index_urls:
        cmd.extend(["--extra-index-url", extra_url])

    cmd.extend(["-r", str(requirements_path), str(wheel_path)])
    _run_command(cmd, cwd=python_root.parent, step_label="uv pip install")
    if not target.is_windows:
        _relocate_script_shebangs(site_packages)
    return site_packages


def pack_python_distribution(python_root: Path, target: TargetSpec, dest_dir: Path) -> tuple[Path, int, str]:
    """Pack the staged python/ directory into a deterministic tar.gz or zip payload for scie-jump."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    archive_path = dest_dir / target.packed_archive_name
    if target.archive_format == "tar.gz":
        epoch = _resolve_source_date_epoch()
        with (
            archive_path.open("wb") as raw_fh,
            gzip.GzipFile(filename="", mode="wb", fileobj=raw_fh, mtime=epoch) as gz_fh,
            tarfile.open(fileobj=gz_fh, mode="w") as tar,
        ):
            tar.add(python_root, arcname="python", recursive=False, filter=_normalize_tar_info)
            for entry_path in sorted(python_root.rglob("*")):
                arcname = (Path("python") / entry_path.relative_to(python_root)).as_posix()
                tar.add(entry_path, arcname=arcname, recursive=False, filter=_normalize_tar_info)
    else:
        zip_timestamp = _resolve_zip_timestamp()
        with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for file_path in sorted(python_root.rglob("*")):
                if file_path.is_file():
                    arcname = (Path("python") / file_path.relative_to(python_root)).as_posix()
                    info = zipfile.ZipInfo(filename=arcname, date_time=zip_timestamp)
                    info.compress_type = zipfile.ZIP_DEFLATED
                    info.external_attr = (stat.S_IMODE(file_path.stat().st_mode) & 0xFFFF) << 16
                    zf.writestr(info, file_path.read_bytes())

    size = archive_path.stat().st_size
    digest = compute_sha256(archive_path)
    return archive_path, size, digest


def render_lift_manifest(
    target: TargetSpec,
    *,
    archive_size: int,
    archive_sha256: str,
    scie_jump_size: int,
    scie_jump_version: str = SCIE_JUMP_VERSION,
    name: str = "goe",
    base: str = DEFAULT_SCIE_BASE,
) -> dict[str, Any]:
    """Render the scie-jump lift.json manifest with isolated Python env and multi-command boots."""
    normalized_hash = _normalize_sha256(archive_sha256)
    python_exe = f"{{python-dist}}/{target.python_executable_relpath}"
    certifi_ca = f"{{python-dist}}/{target.certifi_ca_relpath}"

    common_env: dict[str, str] = {
        "=PYTHONNOUSERSITE": "1",
        "=PYTHONPATH": "",
        "=PYTHONHOME": "{python-dist}/python",
        "=PATH": _build_runtime_path_env(target),
        "SSL_CERT_FILE": certifi_ca,
    }
    library_env_var = target.library_path_env_var
    if library_env_var is not None:
        common_env[library_env_var] = "{python-dist}/python/lib"

    commands: dict[str, dict[str, Any]] = {
        "": {
            "exe": python_exe,
            "args": ["-s", "-c", _GOE_BOOTSTRAP_CODE],
            "env": dict(common_env),
        },
        "listener": {
            "exe": python_exe,
            "args": ["-s", "-c", _GOE_BOOTSTRAP_CODE, "listener", "start"],
            "env": dict(common_env),
        },
        "worker": {
            "exe": python_exe,
            "args": ["-s", "-c", _GOE_BOOTSTRAP_CODE, "listener", "worker"],
            "env": dict(common_env),
        },
    }

    return {
        "scie": {
            "jump": {
                "size": scie_jump_size,
                "version": scie_jump_version,
            },
            "lift": {
                "name": name,
                "description": "Gluent Offload Engine (GOE) standalone executable",
                "load_dotenv": False,
                "base": base,
                "files": [
                    {
                        "name": target.packed_archive_name,
                        "key": "python-dist",
                        "size": archive_size,
                        "hash": normalized_hash,
                        "type": target.archive_format,
                    }
                ],
                "boot": {
                    "commands": commands,
                },
            },
        }
    }


def assemble_scie(
    host_scie_jump: Path,
    target_scie_jump: Path,
    lift_manifest_path: Path,
    target: TargetSpec,
    output_dir: Path,
    *,
    lift_name: str = "goe",
) -> tuple[Path, Path, str]:
    """Assemble the standalone executable via scie-jump and write its .sha256 sidecar."""
    work_dir = lift_manifest_path.parent
    cmd = [
        str(host_scie_jump),
        "--scie-jump",
        str(target_scie_jump),
        lift_manifest_path.name,
    ]
    _run_command(cmd, cwd=work_dir, step_label="scie-jump assemble")

    produced = _locate_assembled_binary(work_dir, target, lift_name)
    output_dir.mkdir(parents=True, exist_ok=True)
    final_binary = output_dir / target.output_filename
    if final_binary.exists():
        final_binary.unlink()
    shutil.move(str(produced), str(final_binary))
    if not target.is_windows:
        final_binary.chmod(0o755)
    digest = compute_sha256(final_binary)
    sidecar = write_sha256_sidecar(final_binary, digest=digest)
    return final_binary, sidecar, digest


def build_scie(
    *,
    target: str | None = None,
    wheel: Path | None = None,
    output_dir: Path | None = None,
    project_dir: Path | None = None,
    cache_dir: Path | None = None,
    work_dir: Path | None = None,
    python_archive: Path | None = None,
    python_sha256: str | None = None,
    target_scie_jump: Path | None = None,
    scie_jump_sha256: str | None = None,
    host_scie_jump: Path | None = None,
    host_scie_jump_sha256: str | None = None,
    host_target: TargetSpec | None = None,
    uv_bin: str = "uv",
    extras: Sequence[str] = DEFAULT_SCIE_EXTRAS,
    index_url: str | None = None,
    extra_index_urls: Sequence[str] = (),
    refresh: bool = False,
    keep_temp: bool = False,
) -> ScieBuildResult:
    """Execute the full GOE scie-jump build pipeline from wheel and lockfile to verified binary."""
    resolved_project = (project_dir or Path.cwd()).expanduser().resolve()
    if not resolved_project.is_dir():
        msg = f"Project directory not found: {resolved_project}"
        raise ScieBuildError(msg)

    target_spec = resolve_target(target)
    resolved_host = host_target if host_target is not None else detect_host_target()
    resolved_output_dir = (output_dir or (resolved_project / "dist")).expanduser().resolve()
    resolved_cache_dir = (cache_dir or (resolved_project / DEFAULT_CACHE_DIRNAME)).expanduser().resolve()
    resolved_wheel = resolve_wheel_path(wheel, output_dir=resolved_output_dir)
    protected_paths = (resolved_project, resolved_output_dir, resolved_cache_dir, resolved_wheel.parent)
    validated_work_dir = _validate_work_dir(work_dir, protected_paths=protected_paths) if work_dir is not None else None

    expected_python_sha = _normalize_sha256(python_sha256 or target_spec.python_sha256)
    if python_archive is not None:
        resolved_python_archive = python_archive.expanduser().resolve()
    else:
        archive_dest = (
            resolved_cache_dir
            / "python-build-standalone"
            / PBS_RELEASE_TAG
            / _filename_from_url(target_spec.python_url)
        )
        resolved_python_archive = download_verified_file(
            target_spec.python_url,
            archive_dest,
            expected_sha256=expected_python_sha,
            refresh=refresh,
        )

    target_jump_path = resolve_scie_jump_binary(
        target_spec,
        resolved_cache_dir,
        local_path=target_scie_jump,
        expected_sha256=scie_jump_sha256,
        refresh=refresh,
    )
    if resolved_host.name == target_spec.name and host_scie_jump is None and host_scie_jump_sha256 is None:
        host_jump_path = target_jump_path
    else:
        host_jump_path = resolve_scie_jump_binary(
            resolved_host,
            resolved_cache_dir,
            local_path=host_scie_jump,
            expected_sha256=host_scie_jump_sha256,
            refresh=refresh,
        )

    if validated_work_dir is not None:
        resolved_work_dir = validated_work_dir
        resolved_work_dir.mkdir(parents=True, exist_ok=True)
    else:
        resolved_work_dir = Path(tempfile.mkdtemp(prefix=f"goe-scie-{target_spec.name}-")).resolve()

    try:
        extract_dir = resolved_work_dir / "staging"
        python_root = extract_python_archive(
            resolved_python_archive,
            extract_dir,
            expected_sha256=expected_python_sha,
        )
        requirements_path = export_locked_requirements(
            resolved_project,
            resolved_work_dir / "requirements.txt",
            uv_bin=uv_bin,
            extras=extras,
        )
        stage_site_packages(
            python_root,
            target_spec,
            requirements_path,
            resolved_wheel,
            host_target=resolved_host,
            uv_bin=uv_bin,
            index_url=index_url,
            extra_index_urls=extra_index_urls,
        )
        _, packed_size, packed_sha256 = pack_python_distribution(
            python_root,
            target_spec,
            resolved_work_dir,
        )
        lift_manifest = render_lift_manifest(
            target_spec,
            archive_size=packed_size,
            archive_sha256=packed_sha256,
            scie_jump_size=target_jump_path.stat().st_size,
        )
        lift_manifest_path = resolved_work_dir / "lift.json"
        lift_manifest_path.write_text(f"{format_json(encode_json(lift_manifest), indent=2)}\n", encoding="utf-8")

        binary_path, sha256_path, binary_sha256 = assemble_scie(
            host_jump_path,
            target_jump_path,
            lift_manifest_path,
            target_spec,
            resolved_output_dir,
        )
        return ScieBuildResult(
            target=target_spec,
            binary_path=binary_path,
            sha256_path=sha256_path,
            sha256=binary_sha256,
            python_archive_sha256=expected_python_sha,
            packed_archive_sha256=packed_sha256,
        )
    finally:
        if not keep_temp and resolved_work_dir.exists():
            shutil.rmtree(resolved_work_dir)


def build_parser() -> argparse.ArgumentParser:
    """Create the CLI argument parser for tools/build_scie.py."""
    parser = argparse.ArgumentParser(
        prog="build_scie",
        description="Build standalone GOE executables using scie-jump and python-build-standalone.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("targets", help="List supported standalone scie target platforms.")

    build_cmd = subparsers.add_parser("build", help="Assemble a standalone GOE executable.")
    build_cmd.add_argument(
        "--target",
        choices=tuple(TARGET_SPECS),
        default=None,
        help="Target platform name (defaults to host platform).",
    )
    build_cmd.add_argument(
        "--wheel",
        type=Path,
        default=None,
        help="Path to built goe_framework-*.whl (defaults to dist/goe_framework-*.whl).",
    )
    build_cmd.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Directory for output executable and .sha256 sidecar (default: dist).",
    )
    build_cmd.add_argument(
        "--project-dir",
        type=Path,
        default=None,
        help="GOE repository root containing pyproject.toml and uv.lock.",
    )
    build_cmd.add_argument(
        "--cache-dir",
        type=Path,
        default=None,
        help="Download cache directory for scie-jump binaries and CPython archives.",
    )
    build_cmd.add_argument(
        "--work-dir",
        type=Path,
        default=None,
        help="Explicit temporary staging directory.",
    )
    build_cmd.add_argument(
        "--python-archive",
        type=Path,
        default=None,
        help="Use a local python-build-standalone .tar.gz archive instead of downloading.",
    )
    build_cmd.add_argument(
        "--python-sha256",
        default=None,
        help="Override expected SHA-256 digest for the CPython archive.",
    )
    build_cmd.add_argument(
        "--scie-jump",
        type=Path,
        default=None,
        help="Use a local target scie-jump binary instead of downloading.",
    )
    build_cmd.add_argument(
        "--scie-jump-sha256",
        default=None,
        help="Expected SHA-256 digest for the target scie-jump binary.",
    )
    build_cmd.add_argument(
        "--host-scie-jump",
        type=Path,
        default=None,
        help="Use a local host scie-jump binary for cross-target assembly.",
    )
    build_cmd.add_argument(
        "--host-scie-jump-sha256",
        default=None,
        help="Expected SHA-256 digest for the host scie-jump binary.",
    )
    build_cmd.add_argument(
        "--uv-bin",
        default="uv",
        help="Path to the uv executable (default: uv).",
    )
    build_cmd.add_argument(
        "--extra",
        action="append",
        default=None,
        help="Optional project extra to bundle (repeatable; defaults to mssql, otel, snowflake).",
    )
    build_cmd.add_argument(
        "--index-url",
        default=None,
        help="Optional Python package index URL passed to uv pip install.",
    )
    build_cmd.add_argument(
        "--extra-index-url",
        action="append",
        default=[],
        help="Optional additional package index URL (repeatable).",
    )
    build_cmd.add_argument(
        "--refresh",
        action="store_true",
        help="Force re-downloading cached scie-jump and CPython artifacts.",
    )
    build_cmd.add_argument(
        "--keep-temp",
        action="store_true",
        help="Retain the temporary staging work directory after assembly.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for building standalone GOE executables."""
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.command == "targets":
        for name, spec in TARGET_SPECS.items():
            sys.stdout.write(f"{name}\t{spec.uv_platform}\t{spec.python_triple}\t{spec.scie_jump_asset}\n")
        return 0

    try:
        result = build_scie(
            target=args.target,
            wheel=args.wheel,
            output_dir=args.output_dir,
            project_dir=args.project_dir,
            cache_dir=args.cache_dir,
            work_dir=args.work_dir,
            python_archive=args.python_archive,
            python_sha256=args.python_sha256,
            target_scie_jump=args.scie_jump,
            scie_jump_sha256=args.scie_jump_sha256,
            host_scie_jump=args.host_scie_jump,
            host_scie_jump_sha256=args.host_scie_jump_sha256,
            uv_bin=args.uv_bin,
            extras=tuple(args.extra) if args.extra is not None else DEFAULT_SCIE_EXTRAS,
            index_url=args.index_url,
            extra_index_urls=tuple(args.extra_index_url),
            refresh=bool(args.refresh),
            keep_temp=bool(args.keep_temp),
        )
    except ScieBuildError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 1

    sys.stdout.write(f"Built {result.binary_path} ({result.sha256})\n")
    sys.stdout.write(f"Wrote {result.sha256_path}\n")
    return 0


def _normalize_sha256(raw_digest: str) -> str:
    """Validate and normalize a 64-character lowercase hexadecimal SHA-256 digest."""
    cleaned = raw_digest.strip().lower().removeprefix("sha256:")
    if not _SHA256_HEX_RE.fullmatch(cleaned):
        msg = f"Invalid SHA-256 digest {raw_digest!r}; expected 64 hexadecimal characters"
        raise ScieBuildError(msg)
    return cleaned


def _validate_download_url(url: str) -> None:
    """Allow only HTTPS or HTTP URLs for remote artifact downloads."""
    scheme = urllib.parse.urlparse(url).scheme.lower()
    if scheme not in {"https", "http"}:
        msg = f"Unsupported download URL scheme {scheme!r} for {url!r}"
        raise ScieBuildError(msg)


def _filename_from_url(url: str) -> str:
    """Extract and URL-decode the terminal filename component from a download URL."""
    name = urllib.parse.unquote(Path(urllib.parse.urlparse(url).path).name)
    if not name:
        msg = f"Could not determine filename from URL {url!r}"
        raise ScieBuildError(msg)
    return name


def _fetch_remote_sha256(url: str, *, expected_filename: str) -> str:
    """Fetch and parse a remote .sha256 sidecar file."""
    _validate_download_url(url)
    try:
        with urllib.request.urlopen(url, timeout=60) as response:
            payload = response.read().decode("utf-8")
    except (urllib.error.URLError, http.client.HTTPException, OSError, UnicodeDecodeError) as exc:
        msg = f"Failed to fetch SHA-256 sidecar {url}: {exc}"
        raise ScieBuildError(msg) from exc
    return parse_sha256_text(payload, expected_filename=expected_filename)


def _validate_work_dir(work_dir: Path, *, protected_paths: Sequence[Path]) -> Path:
    """Resolve and validate a user-supplied work_dir against protected paths and non-empty directories."""
    resolved = work_dir.expanduser().resolve()
    for protected in protected_paths:
        if protected.is_relative_to(resolved):
            msg = f"Refusing --work-dir {resolved} because it equals or contains protected path {protected}"
            raise ScieBuildError(msg)
    if resolved.exists():
        if not resolved.is_dir():
            msg = f"Work directory path exists and is not a directory: {resolved}"
            raise ScieBuildError(msg)
        if any(resolved.iterdir()):
            msg = f"Refusing to overwrite non-empty --work-dir {resolved}; pass an empty or new directory"
            raise ScieBuildError(msg)
    return resolved


def _resolve_local_scie_jump_digest(
    local_path: Path,
    target: TargetSpec,
    expected_sha256: str | None,
) -> str:
    """Resolve the expected SHA-256 digest for a local scie-jump binary."""
    if expected_sha256 is not None:
        return _normalize_sha256(expected_sha256)
    if target.scie_jump_sha256 is not None:
        return _normalize_sha256(target.scie_jump_sha256)
    sidecar = local_path.with_name(f"{local_path.name}.sha256")
    if sidecar.is_file():
        return parse_sha256_text(sidecar.read_text(encoding="utf-8"), expected_filename=local_path.name)
    msg = (
        f"Missing SHA-256 digest for local scie-jump binary {local_path.name}; "
        f"pass --scie-jump-sha256 or provide {sidecar.name}"
    )
    raise ScieBuildError(msg)


def _resolve_site_packages_dir(python_root: Path, target: TargetSpec) -> Path:
    """Return the site-packages directory path under an extracted python/ runtime root."""
    if target.is_windows:
        return python_root / "Lib" / "site-packages"
    return python_root / "lib" / f"python{target.python_version}" / "site-packages"


def _build_runtime_path_env(target: TargetSpec) -> str:
    """Build the isolated PATH override exposing bundled Python and installed CLI scripts."""
    if target.is_windows:
        return (
            "{python-dist}/python;"
            "{python-dist}/python/Scripts;"
            "{python-dist}/python/Lib/site-packages/bin;"
            "{scie.env.PATH}"
        )
    return (
        f"{{python-dist}}/python/bin:"
        f"{{python-dist}}/python/lib/python{target.python_version}/site-packages/bin:"
        "{scie.env.PATH=/usr/bin:/bin}"
    )


def _relocate_script_shebangs(site_packages: Path) -> None:
    """Rewrite POSIX Python console script shebangs and /bin/sh exec wrappers to env python3."""
    scripts_dir = site_packages / "bin"
    if not scripts_dir.is_dir():
        return
    for entry in scripts_dir.iterdir():
        if entry.is_symlink() or not entry.is_file():
            continue
        raw = entry.read_bytes()
        if not raw.startswith(b"#!"):
            continue
        rewritten, count = _SH_EXEC_WRAPPER_RE.subn(b"#!/usr/bin/env python3\n", raw, count=1)
        if count == 0:
            rewritten, count = _PYTHON_SHEBANG_RE.subn(b"#!/usr/bin/env python3\n", raw, count=1)
        if count > 0 and rewritten != raw:
            entry.write_bytes(rewritten)


def _resolve_source_date_epoch() -> int:
    """Return SOURCE_DATE_EPOCH as a non-negative integer Unix timestamp, defaulting to 0."""
    raw_epoch = os.environ.get("SOURCE_DATE_EPOCH", "").strip()
    return int(raw_epoch) if raw_epoch.isdigit() else 0


def _normalize_tar_info(info: tarfile.TarInfo) -> tarfile.TarInfo:
    """Normalize archive ownership and mtime for deterministic tar.gz output."""
    info.uid = 0
    info.gid = 0
    info.uname = ""
    info.gname = ""
    info.mtime = _resolve_source_date_epoch()
    return info


def _resolve_zip_timestamp() -> tuple[int, int, int, int, int, int]:
    """Return a deterministic ZIP-compatible UTC timestamp clamped to >= 1980-01-01."""
    epoch = _resolve_source_date_epoch()
    if epoch > 0:
        gm = time.gmtime(epoch)
        if gm.tm_year >= 1980:
            return (gm.tm_year, gm.tm_mon, gm.tm_mday, gm.tm_hour, gm.tm_min, gm.tm_sec)
    return (1980, 1, 1, 0, 0, 0)


def _locate_assembled_binary(work_dir: Path, target: TargetSpec, lift_name: str) -> Path:
    """Find the executable written by scie-jump inside work_dir."""
    candidates = [
        work_dir / f"{lift_name}{target.executable_suffix}",
        work_dir / lift_name,
        work_dir / target.output_filename,
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    msg = f"scie-jump did not produce expected executable for {target.name} in {work_dir}"
    raise ScieBuildError(msg)


def _run_command(cmd: Sequence[str], *, cwd: Path, step_label: str) -> subprocess.CompletedProcess[str]:
    """Execute a subprocess command and convert failures into ScieBuildError."""
    try:
        completed = subprocess.run(
            list(cmd),
            cwd=cwd,
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError as exc:
        msg = f"{step_label} failed to launch ({cmd[0]}): {exc}"
        raise ScieBuildError(msg) from exc

    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip() or f"exit status {completed.returncode}"
        msg = f"{step_label} failed with exit code {completed.returncode}: {detail}"
        raise ScieBuildError(msg)
    return completed


if __name__ == "__main__":
    raise SystemExit(main())
