# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the scie-jump standalone executable builder."""

from __future__ import annotations

import gzip
import hashlib
import http.client
import io
import os
import stat
import subprocess
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

import pytest

from goe.serializers import decode_json
from tools.build_scie import (
    DEFAULT_SCIE_BASE,
    SCIE_JUMP_VERSION,
    TARGET_SPECS,
    ScieBuildError,
    TargetSpec,
    build_scie,
    compute_sha256,
    detect_host_target,
    download_verified_file,
    extract_python_archive,
    main,
    pack_python_distribution,
    parse_sha256_text,
    render_lift_manifest,
    resolve_scie_jump_binary,
    resolve_target,
    resolve_wheel_path,
    stage_site_packages,
    verify_sha256,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
SAMPLE_HASH = "a" * 64


def test_legacy_bundle_python_deleted() -> None:
    """Legacy PyApp tools/bundle_python.py bundler is removed."""
    assert not (REPO_ROOT / "tools" / "bundle_python.py").exists()


@pytest.mark.parametrize(
    ("target_name", "expected_os", "expected_arch", "expected_archive", "expected_suffix"),
    [
        ("linux-x86_64", "linux", "x86_64", "tar.gz", ""),
        ("linux-aarch64", "linux", "aarch64", "tar.gz", ""),
        ("macos-aarch64", "darwin", "aarch64", "tar.gz", ""),
        ("macos-x86_64", "darwin", "x86_64", "tar.gz", ""),
        ("windows-x86_64", "windows", "x86_64", "zip", ".exe"),
    ],
)
def test_target_specs_pin_scie_jump_and_cpython_metadata(
    target_name: str,
    expected_os: str,
    expected_arch: str,
    expected_archive: str,
    expected_suffix: str,
) -> None:
    """Every canonical TargetSpec pins scie-jump v1.13.0 and CPython 3.13 install_only_stripped metadata."""
    spec = resolve_target(target_name)
    assert isinstance(spec, TargetSpec)
    assert spec.os_name == expected_os
    assert spec.arch == expected_arch
    assert spec.archive_format == expected_archive
    assert spec.executable_suffix == expected_suffix
    assert spec.python_version == "3.13"
    assert "/v1.13.0/" in spec.scie_jump_url
    assert spec.scie_jump_sha256_url == f"{spec.scie_jump_url}.sha256"
    assert "cpython-3.13." in spec.python_url
    assert "install_only_stripped.tar.gz" in spec.python_url
    assert len(spec.python_sha256) == 64
    assert spec.scie_jump_sha256 is not None
    assert len(spec.scie_jump_sha256) == 64


@pytest.mark.parametrize(
    ("system", "machine", "expected_target"),
    [
        ("linux", "x86_64", "linux-x86_64"),
        ("linux", "aarch64", "linux-aarch64"),
        ("darwin", "arm64", "macos-aarch64"),
        ("darwin", "x86_64", "macos-x86_64"),
        ("win32", "AMD64", "windows-x86_64"),
    ],
)
def test_detect_host_target_maps_supported_platforms(
    system: str,
    machine: str,
    expected_target: str,
) -> None:
    """detect_host_target maps OS and CPU identifiers to canonical TargetSpec names."""
    assert detect_host_target(system=system, machine=machine).name == expected_target


def test_resolve_target_rejects_unknown_name() -> None:
    """resolve_target raises ScieBuildError for unsupported targets."""
    with pytest.raises(ScieBuildError, match="Unsupported scie target"):
        resolve_target("solaris-sparc")


@pytest.mark.parametrize(
    ("target_name", "expected_exe", "expected_lib_var", "forbidden_lib_var", "expected_certifi", "expected_archive"),
    [
        (
            "linux-x86_64",
            "{python-dist}/python/bin/python3",
            "LD_LIBRARY_PATH",
            "DYLD_FALLBACK_LIBRARY_PATH",
            "{python-dist}/python/lib/python3.13/site-packages/certifi/cacert.pem",
            "python-dist.tar.gz",
        ),
        (
            "macos-aarch64",
            "{python-dist}/python/bin/python3",
            "DYLD_FALLBACK_LIBRARY_PATH",
            "LD_LIBRARY_PATH",
            "{python-dist}/python/lib/python3.13/site-packages/certifi/cacert.pem",
            "python-dist.tar.gz",
        ),
        (
            "windows-x86_64",
            "{python-dist}/python/python.exe",
            None,
            "LD_LIBRARY_PATH",
            "{python-dist}/python/Lib/site-packages/certifi/cacert.pem",
            "python-dist.zip",
        ),
    ],
)
def test_render_lift_manifest_isolation_and_boot_commands(
    target_name: str,
    expected_exe: str,
    expected_lib_var: str | None,
    forbidden_lib_var: str,
    expected_certifi: str,
    expected_archive: str,
) -> None:
    """render_lift_manifest configures isolation, SCIE_BASE, TLS certs, library paths, and 3 boot commands."""
    spec = TARGET_SPECS[target_name]
    manifest = render_lift_manifest(
        spec,
        archive_size=4096,
        archive_sha256=SAMPLE_HASH,
        scie_jump_size=1024,
    )

    assert manifest["scie"]["jump"] == {"size": 1024, "version": SCIE_JUMP_VERSION}
    lift = manifest["scie"]["lift"]
    assert lift["name"] == "goe"
    assert lift["load_dotenv"] is False
    assert lift["base"] == DEFAULT_SCIE_BASE
    assert lift["files"] == [
        {
            "name": expected_archive,
            "key": "python-dist",
            "size": 4096,
            "hash": SAMPLE_HASH,
            "type": spec.archive_format,
        }
    ]

    commands = lift["boot"]["commands"]
    assert set(commands) == {"", "listener", "worker"}
    assert commands[""]["exe"] == expected_exe
    assert commands["listener"]["args"][-2:] == ["listener", "start"]
    assert commands["worker"]["args"][-2:] == ["listener", "worker"]

    default_env = commands[""]["env"]
    assert default_env["=PYTHONNOUSERSITE"] == "1"
    assert default_env["=PYTHONPATH"] == ""
    assert default_env["=PYTHONHOME"] == "{python-dist}/python"
    assert default_env["SSL_CERT_FILE"] == expected_certifi
    assert forbidden_lib_var not in default_env
    if expected_lib_var is not None:
        assert default_env[expected_lib_var] == "{python-dist}/python/lib"


def test_extract_python_archive_verifies_sha256_and_uses_data_filter(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """extract_python_archive succeeds on exact digest match and forwards filter='data'."""
    archive_path = _create_fixture_python_tarball(tmp_path / "cpython.tar.gz", is_windows=False)
    digest = compute_sha256(archive_path)

    captured_filters: list[str | None] = []
    original_extractall = tarfile.TarFile.extractall

    def _spy_extractall(self: tarfile.TarFile, path: Any = ".", members: Any = None, **kwargs: Any) -> None:
        captured_filters.append(kwargs.get("filter"))
        original_extractall(self, path=path, members=members, **kwargs)

    monkeypatch.setattr(tarfile.TarFile, "extractall", _spy_extractall)

    python_root = extract_python_archive(archive_path, tmp_path / "out", expected_sha256=digest)
    assert python_root == tmp_path / "out" / "python"
    assert (python_root / "bin" / "python3").is_file()
    assert captured_filters == ["data"]


def test_extract_python_archive_rejects_corrupted_digest_before_extraction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """extract_python_archive raises ScieBuildError before tarfile.extractall when digest mismatches."""
    archive_path = _create_fixture_python_tarball(tmp_path / "cpython.tar.gz", is_windows=False)
    expected_digest = compute_sha256(archive_path)
    archive_path.write_bytes(archive_path.read_bytes() + b"tampered")

    extract_called = False

    def _forbid_extractall(*args: Any, **kwargs: Any) -> None:
        nonlocal extract_called
        extract_called = True

    monkeypatch.setattr(tarfile.TarFile, "extractall", _forbid_extractall)

    with pytest.raises(ScieBuildError, match="SHA-256 digest mismatch"):
        extract_python_archive(archive_path, tmp_path / "out", expected_sha256=expected_digest)
    assert extract_called is False


def test_verify_sha256_and_scie_jump_mismatch_raise_error(tmp_path: Path) -> None:
    """verify_sha256 and resolve_scie_jump_binary reject corrupted binary bytes."""
    stub = tmp_path / "scie-jump-linux-x86_64"
    stub.write_bytes(b"real-stub-bytes")
    real_digest = compute_sha256(stub)
    assert verify_sha256(stub, f"sha256:{real_digest.upper()}") == real_digest

    stub.write_bytes(b"corrupted-stub-bytes")
    with pytest.raises(ScieBuildError, match="SHA-256 digest mismatch"):
        resolve_scie_jump_binary(
            TARGET_SPECS["linux-x86_64"],
            tmp_path / "cache",
            local_path=stub,
            expected_sha256=real_digest,
        )


@pytest.mark.parametrize(
    ("raw_text", "expected_name", "should_fail"),
    [
        (f"{SAMPLE_HASH}  scie-jump-linux-x86_64\n", "scie-jump-linux-x86_64", False),
        (f"{SAMPLE_HASH} *scie-jump-linux-x86_64\n", "scie-jump-linux-x86_64", False),
        (f"{SAMPLE_HASH}\n", "scie-jump-linux-x86_64", False),
        ("<!DOCTYPE html><html>rate limited</html>", "scie-jump-linux-x86_64", True),
        (f"{SAMPLE_HASH}  other-file\n", "scie-jump-linux-x86_64", True),
    ],
)
def test_parse_sha256_text_validation(raw_text: str, expected_name: str, should_fail: bool) -> None:
    """parse_sha256_text accepts valid sidecars and rejects malformed or mismatched payloads."""
    if should_fail:
        with pytest.raises(ScieBuildError):
            parse_sha256_text(raw_text, expected_filename=expected_name)
    else:
        assert parse_sha256_text(raw_text, expected_filename=expected_name) == SAMPLE_HASH


@pytest.mark.parametrize(
    ("target_name", "host_name", "expect_native", "expected_archive_type"),
    [
        ("macos-aarch64", "linux-x86_64", False, "tar.gz"),
        ("windows-x86_64", "linux-x86_64", False, "zip"),
        ("linux-x86_64", "linux-x86_64", True, "tar.gz"),
    ],
)
def test_build_scie_end_to_end_pipeline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    target_name: str,
    host_name: str,
    expect_native: bool,
    expected_archive_type: str,
) -> None:
    """build_scie exports deps, stages site-packages, renders lift.json, assembles scie, and writes .sha256."""
    target_spec = TARGET_SPECS[target_name]
    host_spec = TARGET_SPECS[host_name]
    project_dir = tmp_path / "repo"
    output_dir = tmp_path / "dist"
    work_dir = tmp_path / "work"
    project_dir.mkdir()
    output_dir.mkdir()

    wheel_path = output_dir / "goe_framework-1.1.0-py3-none-any.whl"
    wheel_path.write_bytes(b"fake-wheel-payload")
    archive_path = _create_fixture_python_tarball(
        tmp_path / f"cpython-{target_name}.tar.gz",
        is_windows=target_spec.is_windows,
    )
    archive_sha = compute_sha256(archive_path)

    target_jump_dir = tmp_path / "target-jump"
    host_jump_dir = tmp_path / "host-jump"
    target_jump_dir.mkdir()
    host_jump_dir.mkdir()

    target_jump = target_jump_dir / target_spec.scie_jump_asset
    target_jump.write_bytes(f"target-stub-{target_name}".encode())
    target_jump_sha = compute_sha256(target_jump)

    host_jump: Path | None
    host_jump_sha: str | None
    if expect_native:
        host_jump = None
        host_jump_sha = None
        expected_host_jump = target_jump
    else:
        host_jump = host_jump_dir / host_spec.scie_jump_asset
        host_jump.write_bytes(f"host-stub-{host_name}".encode())
        host_jump_sha = compute_sha256(host_jump)
        expected_host_jump = host_jump

    recorded_commands: list[list[str]] = []
    captured_manifest: dict[str, Any] = {}

    def _fake_run(
        cmd: list[str],
        *,
        cwd: Path,
        check: bool = False,
        capture_output: bool = False,
        text: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        recorded_commands.append(list(cmd))
        if cmd[:2] == ["uv", "export"]:
            out_idx = cmd.index("-o") + 1
            Path(cmd[out_idx]).write_text("certifi==2026.1.1\n", encoding="utf-8")
        elif cmd[:3] == ["uv", "pip", "install"]:
            target_idx = cmd.index("--target") + 1
            site_packages = Path(cmd[target_idx])
            (site_packages / "certifi").mkdir(parents=True, exist_ok=True)
            (site_packages / "certifi" / "cacert.pem").write_text("CA", encoding="utf-8")
            if not target_spec.is_windows:
                scripts_dir = site_packages / "bin"
                scripts_dir.mkdir(parents=True, exist_ok=True)
                staging_python = (work_dir / "staging" / "python").resolve()
                interpreter = f"{staging_python}/bin/python3" if expect_native else "/home/runner/.venv/bin/python3"
                (scripts_dir / "vtb").write_text(f"#!{interpreter}\nprint('vtb')\n", encoding="utf-8")
                (scripts_dir / "vtb-wrap").write_text(
                    f"#!/bin/sh\n'''exec' '{interpreter}' \"$0\" \"$@\"\n' '''\nprint('wrapped')\n",
                    encoding="utf-8",
                )
                (scripts_dir / "native-bin").write_bytes(b"\x7fELF\x02\x01\x01\x00binary")
        elif "--scie-jump" in cmd:
            lift_path = Path(cwd) / cmd[-1]
            captured_manifest.update(decode_json(lift_path.read_text(encoding="utf-8")))
            packed_name = captured_manifest["scie"]["lift"]["files"][0]["name"]
            assert (Path(cwd) / packed_name).is_file()
            assembled_name = f"goe{target_spec.executable_suffix}"
            (Path(cwd) / assembled_name).write_bytes(f"assembled-{target_name}".encode())
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)

    result = build_scie(
        target=target_name,
        output_dir=output_dir,
        project_dir=project_dir,
        work_dir=work_dir,
        python_archive=archive_path,
        python_sha256=archive_sha,
        target_scie_jump=target_jump,
        scie_jump_sha256=target_jump_sha,
        host_scie_jump=host_jump,
        host_scie_jump_sha256=host_jump_sha,
        host_target=host_spec,
        keep_temp=True,
    )

    assert len(recorded_commands) == 3
    export_cmd, install_cmd, assemble_cmd = recorded_commands
    assert export_cmd[:2] == ["uv", "export"]
    assert {"--frozen", "--no-dev", "--no-emit-project"}.issubset(export_cmd)
    for expected_extra in ("mssql", "otel", "snowflake"):
        idx = export_cmd.index(expected_extra)
        assert export_cmd[idx - 1] == "--extra"

    assert install_cmd[:3] == ["uv", "pip", "install"]
    assert "--only-binary=:all:" in install_cmd
    assert str(wheel_path) in install_cmd
    if expect_native:
        assert "--compile-bytecode" in install_cmd
        assert "--python" in install_cmd
        assert "--python-platform" not in install_cmd
    else:
        assert "--compile-bytecode" not in install_cmd
        assert "--python-platform" in install_cmd
        assert target_spec.uv_platform in install_cmd

    assert assemble_cmd == [str(expected_host_jump), "--scie-jump", str(target_jump), "lift.json"]

    expected_binary = output_dir / target_spec.output_filename
    expected_sidecar = output_dir / f"{target_spec.output_filename}.sha256"
    assert result.binary_path == expected_binary
    assert result.sha256_path == expected_sidecar
    assert expected_binary.is_file()
    assert expected_sidecar.is_file()
    expected_digest = hashlib.sha256(f"assembled-{target_name}".encode()).hexdigest()
    assert result.sha256 == expected_digest
    assert expected_sidecar.read_text(encoding="utf-8") == f"{expected_digest}  {target_spec.output_filename}\n"

    if not target_spec.is_windows:
        assert bool(expected_binary.stat().st_mode & stat.S_IXUSR)
        scripts_dir = work_dir / "staging" / target_spec.site_packages_relpath / "bin"
        assert (scripts_dir / "vtb").read_text(encoding="utf-8") == "#!/usr/bin/env python3\nprint('vtb')\n"
        assert (scripts_dir / "vtb-wrap").read_text(encoding="utf-8") == "#!/usr/bin/env python3\nprint('wrapped')\n"
        assert (scripts_dir / "native-bin").read_bytes() == b"\x7fELF\x02\x01\x01\x00binary"
    else:
        with zipfile.ZipFile(work_dir / "python-dist.zip", "r") as zf:
            assert "python/Lib/site-packages/certifi/cacert.pem" in zf.namelist()

    assert captured_manifest["scie"]["lift"]["files"][0]["type"] == expected_archive_type
    assert captured_manifest["scie"]["lift"]["load_dotenv"] is False


@pytest.mark.parametrize(
    ("script_name", "initial_bytes", "expected_bytes"),
    [
        (
            "host-shebang",
            b"#!/home/runner/.venv/bin/python3\nprint('host')\n",
            b"#!/usr/bin/env python3\nprint('host')\n",
        ),
        (
            "staging-shebang-flags",
            b"#!/tmp/goe-scie/staging/python/bin/python3.13 -s\nprint('staging')\n",
            b"#!/usr/bin/env python3\nprint('staging')\n",
        ),
        (
            "sh-exec-wrapper",
            b"#!/bin/sh\n'''exec' '/home/runner/work/very/long/path/.venv/bin/python3' \"$0\" \"$@\"\n' '''\nprint('wrap')\n",
            b"#!/usr/bin/env python3\nprint('wrap')\n",
        ),
        (
            "plain-shell",
            b"#!/bin/sh\necho hello\n",
            b"#!/bin/sh\necho hello\n",
        ),
        (
            "elf-binary",
            b"\x7fELF\x02\x01\x01\x00payload",
            b"\x7fELF\x02\x01\x01\x00payload",
        ),
    ],
)
def test_stage_site_packages_relocates_python_shebangs_and_sh_exec_wrappers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    script_name: str,
    initial_bytes: bytes,
    expected_bytes: bytes,
) -> None:
    """stage_site_packages rewrites single-line Python shebangs and /bin/sh exec wrappers while preserving binaries."""
    python_root = tmp_path / "staging" / "python"
    python_root.mkdir(parents=True)
    req_path = tmp_path / "requirements.txt"
    req_path.write_text("certifi==2026.1.1\n", encoding="utf-8")
    wheel_path = tmp_path / "goe_framework-1.1.0-py3-none-any.whl"
    wheel_path.write_bytes(b"wheel")

    def _fake_run(
        cmd: list[str],
        *,
        cwd: Path,
        check: bool = False,
        capture_output: bool = False,
        text: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        site_packages = Path(cmd[cmd.index("--target") + 1])
        scripts_dir = site_packages / "bin"
        scripts_dir.mkdir(parents=True, exist_ok=True)
        (scripts_dir / script_name).write_bytes(initial_bytes)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)

    site_packages = stage_site_packages(
        python_root,
        TARGET_SPECS["linux-aarch64"],
        req_path,
        wheel_path,
        host_target=TARGET_SPECS["linux-x86_64"],
    )
    assert (site_packages / "bin" / script_name).read_bytes() == expected_bytes


def test_build_scie_resolves_default_mkdtemp_work_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """build_scie resolves symlinked mkdtemp directories when --work-dir is omitted."""
    target_spec = TARGET_SPECS["linux-x86_64"]
    project_dir = tmp_path / "repo"
    output_dir = tmp_path / "dist"
    real_tmp_root = tmp_path / "real-tmp"
    symlink_tmp_root = tmp_path / "link-tmp"
    project_dir.mkdir()
    output_dir.mkdir()
    real_tmp_root.mkdir()
    symlink_tmp_root.symlink_to(real_tmp_root, target_is_directory=True)

    (output_dir / "goe_framework-1.1.0-py3-none-any.whl").write_bytes(b"wheel")
    archive_path = _create_fixture_python_tarball(tmp_path / "cpython.tar.gz", is_windows=False)
    archive_sha = compute_sha256(archive_path)
    jump_bin = tmp_path / target_spec.scie_jump_asset
    jump_bin.write_bytes(b"stub")
    jump_sha = compute_sha256(jump_bin)

    created_work_dir = real_tmp_root / "goe-scie-linux-x86_64-abc"
    symlinked_work_dir = symlink_tmp_root / "goe-scie-linux-x86_64-abc"
    observed_cwds: list[Path] = []

    def _fake_mkdtemp(*, prefix: str) -> str:
        assert prefix == "goe-scie-linux-x86_64-"
        created_work_dir.mkdir()
        return str(symlinked_work_dir)

    def _fake_run(
        cmd: list[str],
        *,
        cwd: Path,
        check: bool = False,
        capture_output: bool = False,
        text: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        observed_cwds.append(cwd)
        if cmd[:2] == ["uv", "export"]:
            Path(cmd[cmd.index("-o") + 1]).write_text("", encoding="utf-8")
        elif "--scie-jump" in cmd:
            (Path(cwd) / "goe").write_bytes(b"assembled")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(tempfile, "mkdtemp", _fake_mkdtemp)
    monkeypatch.setattr(subprocess, "run", _fake_run)

    result = build_scie(
        target="linux-x86_64",
        output_dir=output_dir,
        project_dir=project_dir,
        python_archive=archive_path,
        python_sha256=archive_sha,
        target_scie_jump=jump_bin,
        scie_jump_sha256=jump_sha,
        host_target=target_spec,
    )
    assert result.binary_path.is_file()
    assert observed_cwds[-1] == created_work_dir.resolve()
    assert not created_work_dir.exists()


@pytest.mark.parametrize(
    "case_name",
    [
        "project_equal",
        "project_ancestor",
        "output_equal",
        "output_ancestor",
        "cache_equal",
        "cache_ancestor",
        "wheel_parent_equal",
        "wheel_parent_ancestor",
        "existing_non_empty",
        "existing_file",
    ],
)
def test_build_scie_rejects_unsafe_or_non_empty_work_dir(tmp_path: Path, case_name: str) -> None:
    """build_scie rejects --work-dir matching/containing protected paths or existing non-empty directories."""
    project_dir = tmp_path / "workspace" / "repo"
    output_dir = tmp_path / "artifacts" / "dist"
    cache_dir = tmp_path / "caches" / "scie"
    wheel_dir = tmp_path / "wheels" / "release"
    for directory in (project_dir, output_dir, cache_dir, wheel_dir):
        directory.mkdir(parents=True)
    wheel_path = wheel_dir / "goe_framework-1.1.0-py3-none-any.whl"
    wheel_path.write_bytes(b"wheel")

    non_empty_work = tmp_path / "non-empty-work"
    non_empty_work.mkdir()
    sentinel_file = non_empty_work / "keep.txt"
    sentinel_file.write_text("do-not-delete", encoding="utf-8")

    existing_file_work = tmp_path / "work-file"
    existing_file_work.write_text("file", encoding="utf-8")

    work_dir_by_case = {
        "project_equal": project_dir,
        "project_ancestor": project_dir.parent,
        "output_equal": output_dir,
        "output_ancestor": output_dir.parent,
        "cache_equal": cache_dir,
        "cache_ancestor": cache_dir.parent,
        "wheel_parent_equal": wheel_dir,
        "wheel_parent_ancestor": wheel_dir.parent,
        "existing_non_empty": non_empty_work,
        "existing_file": existing_file_work,
    }

    with pytest.raises(ScieBuildError):
        build_scie(
            target="linux-x86_64",
            wheel=wheel_path,
            output_dir=output_dir,
            project_dir=project_dir,
            cache_dir=cache_dir,
            work_dir=work_dir_by_case[case_name],
            host_target=TARGET_SPECS["linux-x86_64"],
        )

    assert sentinel_file.read_text(encoding="utf-8") == "do-not-delete"
    assert wheel_path.is_file()


def test_pack_python_distribution_tar_gz_is_deterministic(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """pack_python_distribution writes deterministic gzip headers and sorted tar members."""
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1700000000")
    python_root = tmp_path / "staging" / "python"
    (python_root / "bin").mkdir(parents=True)
    (python_root / "lib").mkdir(parents=True)
    (python_root / "bin" / "python3").write_bytes(b"#!/bin/sh\n")
    (python_root / "lib" / "a.txt").write_bytes(b"alpha")
    (python_root / "lib" / "b.txt").write_bytes(b"beta")

    first_archive, first_size, first_sha = pack_python_distribution(
        python_root,
        TARGET_SPECS["linux-x86_64"],
        tmp_path / "out-1",
    )
    os.utime(python_root / "lib" / "a.txt", (1700001234, 1700001234))
    second_archive, second_size, second_sha = pack_python_distribution(
        python_root,
        TARGET_SPECS["linux-x86_64"],
        tmp_path / "out-2",
    )

    assert first_size == second_size
    assert first_sha == second_sha
    assert first_archive.read_bytes() == second_archive.read_bytes()

    with first_archive.open("rb") as raw_fh:
        header = raw_fh.read(10)
    assert header[:2] == b"\x1f\x8b"
    assert int.from_bytes(header[4:8], "little") == 1700000000
    assert (header[3] & 0x08) == 0

    with gzip.open(first_archive, "rb") as gz_fh, tarfile.open(fileobj=gz_fh, mode="r") as tar:
        names = [member.name for member in tar.getmembers()]
        assert names == [
            "python",
            "python/bin",
            "python/bin/python3",
            "python/lib",
            "python/lib/a.txt",
            "python/lib/b.txt",
        ]


def test_download_verified_file_retries_http_exception_without_leaking_part_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """download_verified_file retries transient http.client.HTTPException failures and removes temp part files."""
    payload = b"verified-release-artifact"
    expected_sha = hashlib.sha256(payload).hexdigest()
    dest = tmp_path / "cache" / "artifact.bin"
    attempts = 0

    class _FailingThenGoodResponse:
        def __init__(self, should_fail: bool) -> None:
            self._should_fail = should_fail
            self._stream = io.BytesIO(payload)

        def __enter__(self) -> _FailingThenGoodResponse:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def read(self, size: int = -1) -> bytes:
            if self._should_fail:
                raise http.client.IncompleteRead(b"partial")
            return self._stream.read(size)

    def _fake_urlopen(url: str, *, timeout: int = 120) -> _FailingThenGoodResponse:
        nonlocal attempts
        attempts += 1
        return _FailingThenGoodResponse(should_fail=attempts == 1)

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)

    downloaded = download_verified_file(
        "https://example.com/artifact.bin",
        dest,
        expected_sha256=expected_sha,
        max_retries=3,
    )
    assert downloaded == dest
    assert dest.read_bytes() == payload
    assert attempts == 2
    assert list(dest.parent.glob("*.part")) == []

    def _always_fail(url: str, *, timeout: int = 120) -> _FailingThenGoodResponse:
        return _FailingThenGoodResponse(should_fail=True)

    monkeypatch.setattr(urllib.request, "urlopen", _always_fail)
    fail_dest = tmp_path / "cache" / "failed.bin"
    with pytest.raises(ScieBuildError, match="Failed to download"):
        download_verified_file(
            "https://example.com/failed.bin",
            fail_dest,
            expected_sha256=expected_sha,
            max_retries=2,
        )
    assert not fail_dest.exists()
    assert list(fail_dest.parent.glob("*.part")) == []


def test_resolve_wheel_path_errors_when_missing_or_ambiguous(tmp_path: Path) -> None:
    """resolve_wheel_path requires exactly one goe_framework-*.whl when --wheel is omitted."""
    with pytest.raises(ScieBuildError, match="No goe_framework"):
        resolve_wheel_path(None, output_dir=tmp_path)

    (tmp_path / "goe_framework-1.0.0-py3-none-any.whl").write_bytes(b"a")
    (tmp_path / "goe_framework-1.1.0-py3-none-any.whl").write_bytes(b"b")
    with pytest.raises(ScieBuildError, match="Multiple GOE wheels"):
        resolve_wheel_path(None, output_dir=tmp_path)


def test_cli_targets_and_error_exit_codes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """CLI lists all canonical targets and returns exit code 1 on build errors."""
    assert main(["targets"]) == 0
    stdout = capsys.readouterr().out
    assert "linux-x86_64" in stdout
    assert "macos-aarch64" in stdout
    assert "windows-x86_64" in stdout

    assert main(["build", "--project-dir", str(tmp_path), "--output-dir", str(tmp_path / "empty")]) == 1
    stderr = capsys.readouterr().err
    assert "No goe_framework" in stderr


def _create_fixture_python_tarball(dest: Path, *, is_windows: bool) -> Path:
    """Create a minimal python-build-standalone-shaped .tar.gz archive for tests."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(dest, "w:gz") as tar:
        if is_windows:
            entries = [
                ("python/python.exe", b"MZ-stub", 0o755),
                ("python/Lib/site-packages/.keep", b"", 0o644),
            ]
        else:
            entries = [
                ("python/bin/python3", b"#!/bin/sh\n", 0o755),
                ("python/lib/python3.13/site-packages/.keep", b"", 0o644),
                ("python/lib/libpython3.13.so", b"ELF", 0o644),
            ]
        for arcname, payload, mode in entries:
            info = tarfile.TarInfo(name=arcname)
            info.size = len(payload)
            info.mode = mode
            info.mtime = int(os.environ.get("SOURCE_DATE_EPOCH", "0"))
            tar.addfile(info, io.BytesIO(payload))
    return dest
