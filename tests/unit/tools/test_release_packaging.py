# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Static validation tests for release workflows, CI packaging, and Makefile targets."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml

from tools.build_scie import TARGET_SPECS

REPO_ROOT = Path(__file__).resolve().parents[3]
RELEASE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "release.yaml"
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yaml"
MAKEFILE = REPO_ROOT / "Makefile"
PYPROJECT = REPO_ROOT / "pyproject.toml"

RETIRED_TOKENS: tuple[str, ...] = (
    "ofek/pyapp",
    "pyapp",
    "setup-zig",
    "rust-toolchain",
    "cargo-zigbuild",
    "cargo zigbuild",
    "bundle_python.py",
)

EXPECTED_RELEASE_TARGETS: tuple[tuple[str, str], ...] = (
    ("linux-x86_64", "goe-linux-x86_64"),
    ("linux-aarch64", "goe-linux-aarch64"),
    ("macos-aarch64", "goe-macos-aarch64"),
)


@pytest.mark.parametrize(
    "file_path",
    [RELEASE_WORKFLOW, CI_WORKFLOW, MAKEFILE],
    ids=["release.yaml", "ci.yaml", "Makefile"],
)
@pytest.mark.parametrize("retired_token", RETIRED_TOKENS)
def test_packaging_files_exclude_retired_toolchains(file_path: Path, retired_token: str) -> None:
    """Release workflow, CI workflow, and Makefile contain zero PyApp, Zig, Rust, or bundle_python references."""
    content = file_path.read_text(encoding="utf-8").lower()
    assert retired_token.lower() not in content


def test_pyproject_uses_uv_build_backend() -> None:
    """pyproject.toml configures uv_build with module-name='goe' for wheel and sdist builds."""
    data = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    build_system = data["build-system"]
    assert build_system["build-backend"] == "uv_build"
    assert any(req.startswith("uv_build") for req in build_system["requires"])
    assert data["tool"]["uv"]["build-backend"]["module-name"] == "goe"


def test_release_workflow_builds_scie_matrix_with_checksums_and_smoke_check() -> None:
    """release.yaml builds three scie-jump targets, checks sha256 sidecars, runs linux-x86_64 smoke check, and uploads both."""
    workflow = _load_yaml(RELEASE_WORKFLOW)
    jobs = workflow["jobs"]

    wheel_job = jobs["pure-python-wheel-and-sdist"]
    wheel_runs = _step_runs(wheel_job["steps"])
    assert any("uv build" in cmd for cmd in wheel_runs)

    binary_job = jobs["build-binaries"]
    assert binary_job["needs"] == ["pure-python-wheel-and-sdist"]
    assert binary_job["strategy"]["fail-fast"] is False
    assert "env" not in binary_job

    matrix_jobs = binary_job["strategy"]["matrix"]["job"]
    observed_targets = tuple((entry["target"], entry["artifact"]) for entry in matrix_jobs)
    assert observed_targets == EXPECTED_RELEASE_TARGETS

    steps: list[dict[str, Any]] = binary_job["steps"]
    build_idx = _find_step_index(
        steps,
        lambda step: (
            "uv run python tools/build_scie.py build --target ${{ matrix.job.target }}" in str(step.get("run", ""))
        ),
    )
    checksum_idx = _find_step_index(
        steps,
        lambda step: "sha256sum -c" in str(step.get("run", "")) and ".sha256" in str(step.get("run", "")),
    )
    smoke_idx = _find_step_index(
        steps,
        lambda step: (
            'env -i HOME="$RUNNER_TEMP/smoke" PATH="/usr/bin:/bin" ./dist/goe-linux-x86_64 --help'
            in str(step.get("run", ""))
        ),
    )
    upload_idx = _find_step_index(
        steps,
        lambda step: str(step.get("uses", "")).startswith("actions/upload-artifact@"),
    )

    assert build_idx < checksum_idx < smoke_idx < upload_idx

    smoke_step = steps[smoke_idx]
    assert "linux-x86_64" in str(smoke_step.get("if", ""))
    smoke_run = str(smoke_step["run"])
    assert 'env -i HOME="$RUNNER_TEMP/smoke" PATH="/usr/bin:/bin" ./dist/goe-linux-x86_64 --help' in smoke_run
    assert (
        'env -i HOME="$RUNNER_TEMP/smoke" PATH="/usr/bin:/bin" SCIE_BOOT=listener ./dist/goe-linux-x86_64 --help'
        in smoke_run
    )
    assert (
        'env -i HOME="$RUNNER_TEMP/smoke" PATH="/usr/bin:/bin" SCIE_BOOT=worker ./dist/goe-linux-x86_64 --help'
        in smoke_run
    )
    assert (
        'env -i HOME="$RUNNER_TEMP/smoke" PATH="/usr/bin:/bin" ./dist/goe-linux-x86_64 listener mcp inspect'
        in smoke_run
    )

    upload_with = steps[upload_idx]["with"]
    upload_paths = [line.strip() for line in str(upload_with["path"]).splitlines() if line.strip()]
    assert "dist/${{ matrix.job.artifact }}" in upload_paths
    assert "dist/${{ matrix.job.artifact }}.sha256" in upload_paths
    assert upload_with["if-no-files-found"] == "error"

    publish_job = jobs["publish"]
    assert set(publish_job["needs"]) == {"release-please", "pure-python-wheel-and-sdist", "build-binaries"}


@pytest.mark.parametrize(("target_name", "expected_artifact"), EXPECTED_RELEASE_TARGETS)
def test_release_matrix_targets_match_build_scie_specs(target_name: str, expected_artifact: str) -> None:
    """Every release matrix target resolves to a pinned TargetSpec with matching output filename."""
    assert target_name in TARGET_SPECS
    assert TARGET_SPECS[target_name].output_filename == expected_artifact


def test_ci_workflow_builds_and_uploads_uv_build_distributions() -> None:
    """ci.yaml build-wheel job depends on test-linux, runs uv build, verifies outputs, and uploads dist/*."""
    workflow = _load_yaml(CI_WORKFLOW)
    build_job = workflow["jobs"]["build-wheel"]
    assert build_job["needs"] == ["test-linux"]

    steps: list[dict[str, Any]] = build_job["steps"]
    runs = _step_runs(steps)
    assert any("uv build" in cmd for cmd in runs)
    assert any("goe_framework-*.whl" in cmd and "goe_framework-*.tar.gz" in cmd for cmd in runs)

    upload_idx = _find_step_index(
        steps,
        lambda step: str(step.get("uses", "")).startswith("actions/upload-artifact@"),
    )
    upload_with = steps[upload_idx]["with"]
    assert upload_with["name"] == "wheels"
    assert upload_with["path"] == "dist/*"
    assert upload_with["if-no-files-found"] == "error"


@pytest.mark.parametrize("target_name", ["build", "build-wheel", "build-onefile"])
def test_makefile_declares_packaging_phony_targets(target_name: str) -> None:
    """Makefile marks build, build-wheel, and build-onefile as .PHONY targets."""
    phony_targets = _extract_phony_targets(MAKEFILE.read_text(encoding="utf-8"))
    assert target_name in phony_targets


def test_makefile_packaging_rules_wire_uv_build_and_build_scie() -> None:
    """Makefile defines build-wheel and build-onefile depending on build-wheel."""
    makefile_text = MAKEFILE.read_text(encoding="utf-8")

    build_wheel_deps, build_wheel_recipe = _extract_target_rule(makefile_text, "build-wheel")
    assert build_wheel_deps == []
    assert any("uv build --wheel --clear" in line for line in build_wheel_recipe)

    build_onefile_deps, build_onefile_recipe = _extract_target_rule(makefile_text, "build-onefile")
    assert "build-wheel" in build_onefile_deps
    assert any("uv run python tools/build_scie.py build" in line for line in build_onefile_recipe)


def _load_yaml(path: Path) -> dict[str, Any]:
    """Parse a YAML file into a mapping."""
    loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return loaded


def _step_runs(steps: list[dict[str, Any]]) -> list[str]:
    """Return all shell run payloads from a GitHub Actions step list."""
    return [str(step["run"]) for step in steps if "run" in step]


def _find_step_index(steps: list[dict[str, Any]], predicate: Any) -> int:
    """Return the first step index matching predicate or fail with a clear assertion."""
    for idx, step in enumerate(steps):
        if predicate(step):
            return idx
    msg = "Expected workflow step matching predicate was not found"
    raise AssertionError(msg)


def _extract_phony_targets(makefile_text: str) -> set[str]:
    """Collect all target names listed on .PHONY directives in a Makefile."""
    targets: set[str] = set()
    for match in re.finditer(r"^\.PHONY:\s*(.+)$", makefile_text, flags=re.MULTILINE):
        targets.update(match.group(1).split())
    return targets


def _extract_target_rule(makefile_text: str, target_name: str) -> tuple[list[str], list[str]]:
    """Extract prerequisite names and indented recipe lines for a single Makefile target."""
    lines = makefile_text.splitlines()
    pattern = re.compile(rf"^{re.escape(target_name)}:\s*([^#]*?)(?:\s*##.*)?$")
    for idx, line in enumerate(lines):
        match = pattern.match(line)
        if match is None:
            continue
        deps = [token for token in match.group(1).strip().split() if token]
        recipe: list[str] = []
        for next_line in lines[idx + 1 :]:
            if next_line.startswith("\t"):
                recipe.append(next_line.lstrip("\t"))
            elif next_line.strip() == "":
                break
            else:
                break
        return deps, recipe
    msg = f"Makefile target {target_name!r} not found"
    raise AssertionError(msg)
