---
type: Task
id: "vertebra-platform-cutover:t02"
chapter_id: null
title: "Add Google Cloud Token Cache and Log Streaming"
description: "Add SyncGcpTokenCache helpers in gcp_credentials.py and migrate
  GOELogFileHandle remote URI streaming onto
  vertebra.storage.SyncObjectStore.open_writer."
worksheet_format: compact
status: stable
state: completed
priority: P1
verification_strategy: behavior_tdd
depends_on:
  - "vertebra-platform-cutover:t01"
read_set:
  - "src/goe/config/gcp_credentials.py:22-174"
  - "src/goe/util/goe_log_fh.py:1-109"
  - "tests/unit/config/test_gcp_credentials.py:1-120"
  - "tests/unit/util/test_goe_log_fh.py:1-120"
files:
  - src/goe/config/gcp_credentials.py
  - src/goe/util/goe_log_fh.py
tests:
  - tests/unit/config/test_gcp_credentials.py
  - tests/unit/util/test_goe_log_fh.py
estimated_loc: 150
plan_revision: 1
plan_commit: "930a484"
state_revision: 1
claimed_by: null
claimed_at: null
commit: f7726ae
created_at: "2026-12-02T18:25:00Z"
updated_at: "2026-12-02T18:25:00Z"
sources:
  - id: gcp-creds
    resource: "repo:src/goe/config/gcp_credentials.py::resolve_gcp_credentials"
    title: "Unified Google Cloud Credential Resolver"
  - id: log-fh
    resource: "repo:src/goe/util/goe_log_fh.py::GOELogFileHandle"
    title: "Filesystem and Cloud Log File Handle"
tags:
  - storage
  - credentials
  - logging
  - vertebra
---

# Add Google Cloud Token Cache and Log Streaming

## Objective & Scope Boundary

Add Vertebra Google Cloud token cache builders in `src/goe/config/gcp_credentials.py` while keeping `resolve_gcp_credentials` intact for BigQuery and KMS clients. Remove `from google.cloud import storage` from `src/goe/util/goe_log_fh.py` and stream remote logs (`gs://`, `s3://`, `az://`, `oci://`, `r2://`) through `vertebra.storage.SyncObjectStore.open_writer`.[^gcp-creds][^log-fh]

## Bounded Read Manifest

- `src/goe/config/gcp_credentials.py:22-174`
- `src/goe/util/goe_log_fh.py:1-109`
- `tests/unit/config/test_gcp_credentials.py:1-120`
- `tests/unit/util/test_goe_log_fh.py:1-120`

## Contracts & Edge Cases

- Export `build_gcp_auth_options(connection_options: object | None = None, *, scopes: Sequence[str] | None = None) -> dict[str, str]` and `build_gcp_token_cache(connection_options: object | None = None, *, scopes: Sequence[str] | None = None) -> SyncGcpTokenCache` in `src/goe/config/gcp_credentials.py`.
- Translate ADC (`GOOGLE_APPLICATION_CREDENTIALS`), `google_cloud_project` / `bigquery_dataset_project`, `google_cloud_quota_project`, and `google_impersonate_service_account` settings into `SyncGcpTokenCache` and `SyncGcsBearerSecretProvider` configuration keys; raise `OffloadOptionError` on conflicting ADC impersonation principals.
- In `src/goe/util/goe_log_fh.py`, support remote schemes `("gs://", "s3://", "az://", "oci://", "r2://")` in `is_valid_path_for_logs` (preserving `is_gcs_path` for `gs://`).
- Wrap `SyncObjectStore.open_writer(object_key, part_size=8 * 1024 * 1024)` inside `io.TextIOWrapper(..., encoding="utf-8")` so `write()`, `flush()`, and `close()` (including `.jsonl` sidecars) finalize multipart uploads cleanly and remain idempotent on repeated `close()`.

## Test Matrix

| Case | Input | Expected Output / Error |
| --- | --- | --- |
| Impersonated token cache options | `google_impersonate_service_account="sa@proj.iam.gserviceaccount.com"`, `quota_project="qp"` | `build_gcp_auth_options` and `build_gcp_token_cache` bind impersonation target, scopes, and quota project |
| Conflicting ADC impersonation | Source credentials already impersonating a different principal | Raises `OffloadOptionError` |
| Remote log text and JSONL sidecar | `GOELogFileHandle("gs://bucket/logs/run.log", json_sidecar=True)` | Streams UTF-8 text and `.jsonl` sidecar via `SyncObjectStore.open_writer` without `google.cloud.storage` |
| Multicloud log URI validation | `is_valid_path_for_logs` across `gs://`, `s3://`, `az://`, `oci://`, `r2://`, `/var/log/goe.log`, `relative/path` | Returns `True` for supported remote URIs and absolute paths, `False` for relative paths |

## Verification

- `GOOGLE_API_USE_CLIENT_CERTIFICATE=false uv run pytest tests/unit/config/test_gcp_credentials.py tests/unit/util/test_goe_log_fh.py -q --tb=short`
- `uv run ruff check src/goe/config/gcp_credentials.py src/goe/util/goe_log_fh.py tests/unit/config/test_gcp_credentials.py tests/unit/util/test_goe_log_fh.py`
- `uv run mypy src/goe/config/gcp_credentials.py src/goe/util/goe_log_fh.py`

## Acceptance Criteria

- [ ] Maps to R3: `build_gcp_auth_options` and `build_gcp_token_cache` are exported and strict-typed in `src/goe/config/gcp_credentials.py`.
- [ ] `src/goe/util/goe_log_fh.py` contains zero `google.cloud.storage` imports and streams remote URI logs via `SyncObjectStore.open_writer`.
- [ ] Unit tests and strict `mypy` checks pass with zero inline `#` comments inside function or method bodies.

[^gcp-creds]: `src/goe/config/gcp_credentials.py::resolve_gcp_credentials` — Google Cloud ADC and service-account impersonation resolver.
[^log-fh]: `src/goe/util/goe_log_fh.py::GOELogFileHandle` — Text and JSONL sidecar log file handle.
