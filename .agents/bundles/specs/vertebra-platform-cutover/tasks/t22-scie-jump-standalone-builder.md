---
type: Task
id: "vertebra-platform-cutover:t22"
chapter_id: null
title: "Replace PyApp Bundler with scie-jump Builder"
description: "Delete tools/bundle_python.py and implement tools/build_scie.py using a-scie/jump v1.13.0 and python-build-standalone 3.13 with SHA-256 verification and multi-command lift.json boot entrypoints."
worksheet_format: compact
status: stable
state: completed
priority: P1
verification_strategy: behavior_tdd
depends_on:
  - "vertebra-platform-cutover:t01"
read_set:
  - "tools/bundle_python.py:1-120"
  - "pyproject.toml:1-110"
files:
  - tools/bundle_python.py
  - tools/build_scie.py
tests:
  - tests/unit/tools/test_build_scie.py
estimated_loc: 240
plan_revision: 1
plan_commit: "930a484"
state_revision: 1
claimed_by: null
claimed_at: null
commit: f7726ae
created_at: "2026-12-02T18:25:00Z"
updated_at: "2026-12-02T18:25:00Z"
sources:
  - id: legacy-bundler
    resource: "tools/bundle_python.py::DEFAULT_PYTHON_VERSION"
    title: "Legacy PyApp Python Distribution Bundler"
tags:
  - packaging
  - scie-jump
  - tooling
  - vertebra
---

# Replace PyApp Bundler with scie-jump Builder

## Objective & Scope Boundary

Delete `tools/bundle_python.py` and implement `tools/build_scie.py` to assemble standalone GOE executables using `a-scie/jump` (`v1.13.0`) and `python-build-standalone` (`3.13`, `install_only_stripped`). Eliminate Rust, Zig, `cargo-zigbuild`, and `pyapp/src/app.rs` patching while enforcing SHA-256 verification and `lift.json` isolation.[^legacy-bundler]

## Bounded Read Manifest

- `tools/bundle_python.py:1-120`
- `pyproject.toml:1-110`

## Contracts & Edge Cases

- Define `TargetSpec(FrozenBaseStruct, frozen=True)` entries for `linux-x86_64`, `linux-aarch64`, `macos-aarch64`, `macos-x86_64`, and `windows-x86_64`, pinning URLs and SHA-256 digests for `scie-jump` `v1.13.0` and `python-build-standalone` `3.13` `install_only_stripped` archives.
- Verify `hashlib.sha256` digests on every downloaded `scie-jump` binary and CPython archive before extracting with `tarfile.extractall(..., filter="data")` (raising `ScieBuildError` on digest mismatch).
- Export locked dependencies via `uv export --frozen --no-dev --all-extras --no-emit-project` and install them alongside the built `goe_framework-*.whl` into `<staging>/python/lib/python3.13/site-packages` (or `Lib/site-packages` on Windows) via `uv pip install --target ... --only-binary=:all:` (compiling bytecode on native-arch builds).
- Render `lift.json` with `load_dotenv: false`, `base: "{scie.env.SCIE_BASE={scie.user.home}/.goe/runtime}"`, `"=PYTHONNOUSERSITE": "1"`, `"=PYTHONPATH": ""`, and `"=PYTHONHOME": "{python-dist}/python"`. Set `LD_LIBRARY_PATH` / `DYLD_FALLBACK_LIBRARY_PATH` to `"{python-dist}/python/lib"`, set `SSL_CERT_FILE` to bundled `certifi/cacert.pem`, and define boot commands `""` (`goe`), `"listener"` (`goe listener start`), and `"worker"` (`goe listener worker`).
- Assemble the executable via `<host-scie-jump> --scie-jump <target-scie-jump> lift.json` and write `<binary>.sha256`.

## Test Matrix

| Case | Input | Expected Output / Error |
| --- | --- | --- |
| `lift.json` manifest rendering | `render_lift_manifest` for `linux-x86_64` and `macos-aarch64` | Sets `load_dotenv: false`, `SCIE_BASE` fallback, `""`/`"listener"`/`"worker"` commands, `LD_LIBRARY_PATH` vs `DYLD_FALLBACK_LIBRARY_PATH`, and `SSL_CERT_FILE` |
| SHA-256 digest verification | Matching archive vs corrupted archive bytes | Succeeds on exact SHA-256 match; raises `ScieBuildError` before `tarfile.extractall` on mismatch |
| Cross-target assembly pipeline | Mocked `subprocess.run` and local fixture tarball/wheel | Runs `uv export`, `uv pip install --target ... --only-binary=:all:`, `scie-jump` assembly, and writes `.sha256` sidecar |

## Verification

- `GOOGLE_API_USE_CLIENT_CERTIFICATE=false uv run pytest tests/unit/tools/test_build_scie.py -q --tb=short`
- `uv run ruff check tools/build_scie.py tests/unit/tools/test_build_scie.py`
- `uv run mypy tools/build_scie.py`

## Acceptance Criteria

- [ ] Maps to R14: `tools/bundle_python.py` is deleted and replaced by typed `tools/build_scie.py` targeting `scie-jump` `v1.13.0` and CPython `3.13`.
- [ ] `tools/build_scie.py` enforces SHA-256 verification, `filter="data"` extraction, and multi-command `lift.json` generation.
- [ ] `tests/unit/tools/test_build_scie.py`, `ruff`, and `mypy` exit `0`.

[^legacy-bundler]: `tools/bundle_python.py::DEFAULT_PYTHON_VERSION` — Legacy PyApp standalone bundler removed in this task.
