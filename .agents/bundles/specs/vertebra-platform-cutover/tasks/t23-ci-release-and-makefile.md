---
type: Task
id: "vertebra-platform-cutover:t23"
chapter_id: null
title: "Update Release Workflows, CI, and Makefile"
description: "Remove PyApp, Zig, Rust, and cargo-zigbuild from release.yaml,
  build scie-jump standalone binaries with smoke checks, update ci.yaml, and add
  build-wheel and build-onefile Makefile targets."
worksheet_format: compact
status: stable
state: completed
priority: P2
verification_strategy: static_validation
depends_on:
  - "vertebra-platform-cutover:t22"
read_set:
  - ".github/workflows/release.yaml:44-213"
  - ".github/workflows/ci.yaml:1-66"
  - "Makefile:118-135"
files:
  - .github/workflows/release.yaml
  - .github/workflows/ci.yaml
  - Makefile
tests:
  - tests/unit/tools/test_release_packaging.py
estimated_loc: 160
plan_revision: 1
plan_commit: "930a484"
state_revision: 1
claimed_by: null
claimed_at: null
commit: f7726ae
created_at: "2026-12-02T18:25:00Z"
updated_at: "2026-12-02T18:25:00Z"
sources:
  - id: makefile
    resource: "repo:Makefile::lint"
    title: "Repository Build, Lint, and Packaging Targets"
tags:
  - packaging
  - ci
  - release
  - scie-jump
---

# Update Release Workflows, CI, and Makefile

## Objective & Scope Boundary

Remove `ofek/pyapp`, `goto-bus-stop/setup-zig`, `dtolnay/rust-toolchain`, `cargo-zigbuild`, and `tools/bundle_python.py` from `.github/workflows/release.yaml` and `Makefile`, cutting binary builds over to `tools/build_scie.py`. Update `.github/workflows/ci.yaml` and `Makefile` with `build-wheel` and `build-onefile` targets, and add workflow/Makefile checks in `tests/unit/tools/test_release_packaging.py`.[^makefile]

## Bounded Read Manifest

- `.github/workflows/release.yaml:44-213`
- `.github/workflows/ci.yaml:1-66`
- `Makefile:118-135`

## Contracts & Edge Cases

- `.github/workflows/release.yaml` `build-binaries` matrix builds `goe-linux-x86_64`, `goe-linux-aarch64`, and `goe-macos-aarch64` (plus `.sha256` checksums) via `uv run python tools/build_scie.py build --target ${{ matrix.job.target }}` without cloning PyApp or installing Zig/Rust.
- On `linux-x86_64` in `release.yaml`, execute an isolated smoke check (`env -i HOME="$RUNNER_TEMP/smoke" PATH="/usr/bin:/bin" ./dist/goe-linux-x86_64 --help` and `SCIE_BOOT=listener ./dist/goe-linux-x86_64 --help`) before uploading release artifacts.
- `.github/workflows/ci.yaml` `build-wheel` builds wheel and sdist with `uv build` under `uv_build`.
- `Makefile` replaces `bundle` (`tools/bundle_python.py`) with `build-wheel` (`uv build --wheel --clear`) and `build-onefile` (`uv run python tools/build_scie.py build`), keeping `bundle: build-onefile` as a convenience alias.

## Test Matrix

| Case | Input | Expected Output / Error |
| --- | --- | --- |
| Retired PyApp/Zig/Rust absence | Scan `.github/workflows/release.yaml`, `.github/workflows/ci.yaml`, and `Makefile` | Zero references to `ofek/pyapp`, `setup-zig`, `rust-toolchain`, `cargo-zigbuild`, or `bundle_python.py` |
| Release binary matrix & smoke check | Parse `release.yaml` targets and steps | Builds `linux-x86_64`, `linux-aarch64`, `macos-aarch64` via `tools/build_scie.py`, uploads `.sha256` sidecars, and runs isolated `--help` smoke check |
| `Makefile` packaging targets | Inspect `.PHONY` and target rules in `Makefile` | Defines `build-wheel` and `build-onefile` invoking `uv build --wheel --clear` and `tools/build_scie.py` |

## Verification

- `GOOGLE_API_USE_CLIENT_CERTIFICATE=false uv run pytest tests/unit/tools/test_release_packaging.py -q --tb=short`
- `uv run ruff check tests/unit/tools/test_release_packaging.py`

## Acceptance Criteria

- [ ] Maps to R14: `release.yaml`, `ci.yaml`, and `Makefile` use `uv_build` and `tools/build_scie.py` with zero PyApp, Zig, or Rust toolchain steps.
- [ ] `Makefile` exposes `build-wheel` and `build-onefile`.
- [ ] `tests/unit/tools/test_release_packaging.py` and `ruff` exit `0`.

[^makefile]: `Makefile::lint` — Developer build, test, lint, and standalone packaging Makefile targets.
