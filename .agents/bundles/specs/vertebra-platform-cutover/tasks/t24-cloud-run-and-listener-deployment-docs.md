---
type: Task
id: "vertebra-platform-cutover:t24"
chapter_id: null
title: "Update Cloud Run Container and Deployment Docs"
description: "Update docs/google_cloud_run/Dockerfile,
  docs/google_cloud_run/README.md, and cloud-run-deployment.md for vertebra-core
  wheels, goe listener start, and goe listener worker."
worksheet_format: compact
status: stable
state: completed
priority: P2
verification_strategy: documentation_validation
depends_on:
  - "vertebra-platform-cutover:t21"
  - "vertebra-platform-cutover:t23"
read_set:
  - "docs/google_cloud_run/Dockerfile:1-18"
  - "docs/google_cloud_run/README.md:1-105"
  - ".agents/bundles/knowledge/operations/cloud-run-deployment.md:1-90"
  - ".agents/bundles/knowledge/operations/cli-tools.md:1-40"
  - ".agents/bundles/knowledge/operations/database-installation.md:1-40"
files:
  - docs/google_cloud_run/Dockerfile
  - docs/google_cloud_run/README.md
  - .agents/bundles/knowledge/operations/cloud-run-deployment.md
  - .agents/bundles/knowledge/operations/cli-tools.md
  - .agents/bundles/knowledge/operations/database-installation.md
tests: []
estimated_loc: 110
plan_revision: 1
plan_commit: "930a484"
state_revision: 1
claimed_by: null
claimed_at: null
commit: null
created_at: "2026-12-02T18:25:00Z"
updated_at: "2026-12-02T18:25:00Z"
sources:
  - id: listener-cli
    resource: "repo:src/goe/cli/commands/listener.py::listener"
    title: "Listener CLI Command Group"
tags:
  - docs
  - cloud-run
  - deployment
  - vertebra
---

# Update Cloud Run Container and Deployment Docs

## Objective & Scope Boundary

Update `docs/google_cloud_run/Dockerfile`, `docs/google_cloud_run/README.md`, and `.agents/bundles/knowledge/operations/cloud-run-deployment.md` for `vertebra-core>=0.8.0` wheels, pure-Rust Oracle TTC Wallet support without Instant Client, single-service `goe listener start --with-workers`, and split Cloud Run HTTP (`goe listener start --no-workers`) plus worker (`goe listener worker`) deployments.[^listener-cli]

## Bounded Read Manifest

- `docs/google_cloud_run/Dockerfile:1-18`
- `docs/google_cloud_run/README.md:1-105`
- `.agents/bundles/knowledge/operations/cloud-run-deployment.md:1-90`

## Contracts & Edge Cases

- Update `docs/google_cloud_run/Dockerfile` and `README.md` to reflect `vertebra-core` pure-Rust Oracle TTC (including `.zip`/`ewallet.pem` wallet support without Oracle Instant Client, reserving `ORACLEDB_THICK_MODE=true` + Instant Client strictly for legacy OCI features), `OFFLOAD_LISTENER_ENABLE_IAP=true`, `OFFLOAD_LISTENER_JWT_AUDIENCE`, `goe listener start`, and `goe listener worker`.
- Rewrite `.agents/bundles/knowledge/operations/cloud-run-deployment.md` in present tense with `<= 40`-line `<!-- truth: start --> ... <!-- truth: end -->`, valid `sources:` and `[^id]:` footnotes, zero standalone `---` body rules, and zero retired `Litestar` or `GOE_LISTENER_JOBS` references.
- Update `sources:` in `operations/cli-tools.md` to `src/goe/report/service.py::StatusReportService` and in `operations/database-installation.md` to `src/goe/persistence/oracle/oracle_repository.py::OracleRepositoryService` (plus `GOE_QUEUE_*` table names).

## Test Matrix

| Case | Input | Expected Output / Error |
| --- | --- | --- |
| OKF v0.2 doc audit | `bb docs audit .agents/bundles/knowledge/operations/cloud-run-deployment.md .agents/bundles/knowledge/operations/cli-tools.md .agents/bundles/knowledge/operations/database-installation.md docs/google_cloud_run/README.md` | Zero errors across all four Markdown files |
| Prose and link check | `bb design check .agents/bundles/knowledge/operations/cloud-run-deployment.md .agents/bundles/knowledge/operations/cli-tools.md .agents/bundles/knowledge/operations/database-installation.md docs/google_cloud_run/README.md` | Exits `0` with zero retired terms, broken links, or long sentences |

## Verification

- `bb docs audit .agents/bundles/knowledge/operations/cloud-run-deployment.md .agents/bundles/knowledge/operations/cli-tools.md .agents/bundles/knowledge/operations/database-installation.md docs/google_cloud_run/README.md`
- `bb design check .agents/bundles/knowledge/operations/cloud-run-deployment.md .agents/bundles/knowledge/operations/cli-tools.md .agents/bundles/knowledge/operations/database-installation.md docs/google_cloud_run/README.md`

## Acceptance Criteria

- [ ] Maps to R14: `docs/google_cloud_run/Dockerfile`, `docs/google_cloud_run/README.md`, and `operations/*.md` document `goe listener start`, `goe listener worker`, IAP, pure-Rust TTC Wallet support, and valid provenance paths.
- [ ] `bb docs audit` and `bb design check` exit `0`.

[^listener-cli]: `src/goe/cli/commands/listener.py::listener` — `goe listener` server and dedicated worker CLI entrypoints.
