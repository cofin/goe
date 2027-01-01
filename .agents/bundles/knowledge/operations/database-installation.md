---
type: concept
title: Database Installation & Object Lifecycle
description: Oracle DDL scripts, user security grants, repository and durable
  queue tables, PL/SQL packages, and migration deltas.
status: stable
tags:
  - reference
  - operations
  - oracle
  - database
generated:
  by: flow/0.30.1
  at: "2026-12-02T22:25:00Z"
verified:
  - by: agent:bb-executor
    at: "2026-12-02T22:25:00Z"
    commit: 930a484
sources:
  - id: ora-repo
    resource: repo:src/goe/persistence/oracle/oracle_repository.py::OracleRepositoryService
    title: Oracle Repository Service
  - id: queue-store
    resource: repo:src/goe/listener/jobs/store.py::create_job_store
    title: Oracle Durable Job Queue Store
---

# Database Installation & Object Lifecycle

<!-- truth: start -->
- Oracle repository DDL and PL/SQL package scripts (`install_offload.sql`, `upgrade_offload.sql`, `uninstall_offload.sql`) ship inside the wheel at `src/goe/persistence/oracle/ddl/`.[^ora-repo]
- Listener durable job queues use `&REPO_USER..GOE_QUEUE_JOBS`, `&REPO_USER..GOE_QUEUE_LEASES`, `&REPO_USER..GOE_QUEUE_UNIQUE_KEYS`, and `&REPO_USER..GOE_LISTENER_ENDPOINTS` (`create_offload_repo_24.sql`).[^queue-store]
- CI Oracle Free container bootstrap is automated via `tools/scripts/bootstrap_oracle_ci.sh` (`gvenzl/oracle-free:23-slim-faststart`).
<!-- truth: end -->

The database setup scripts in `src/goe/persistence/oracle/ddl/` manage the installation, upgrade, and maintenance of GOE repository and Listener queue objects in Oracle.

## Schemas & User Privileges

- `goe_adm`: Administrative schema owner of packages and repository tables.
- `goe_app`: Runtime user granted `SELECT ANY TABLE`, `FLASHBACK ANY TABLE`, `SELECT ANY DICTIONARY`, and `EXECUTE` on GOE packages.
- `goe_repo`: Owner of repository views, durable queue tables, and public synonyms.

## Repository Tables (`create_offload_repo_100.sql`)

- `backend_object`: Registry of target tables created on BigQuery and cloud storage backends.
- `command_execution`: Audit log of executions with UUID, timestamps, status, log paths, and JSON options.
- `command_execution_step`: Detailed timings, statuses, and exceptions for individual command steps.
- `hybrid_view`: Metadata definitions linking source Oracle tables to backend offloaded datasets.

## Listener Queue Tables (`create_offload_repo_24.sql`)

- `&REPO_USER..GOE_QUEUE_JOBS`: Durable job queue records storing payloads, attempt counts, lease expiry timestamps, worker claims, results, and cooperative cancellation flags.[^queue-store]
- `&REPO_USER..GOE_QUEUE_LEASES`: Distributed worker and scheduler leases keyed by `LEASE_KEY`.
- `&REPO_USER..GOE_QUEUE_UNIQUE_KEYS`: Atomic table exclusivity locks preventing concurrent active offloads on the same `OWNER.TABLE`.
- `&REPO_USER..GOE_LISTENER_ENDPOINTS`: Active Listener server and worker heartbeat registry.

## Core Lifecycle Scripts

- `install_offload.sql`: Installs schemas, tables, views, sequences, packages, and grants.
- `upgrade_offload.sql`: Applies schema deltas (`upgrade_offload_repo_deltas.sql`, including `create_offload_repo_24.sql`), recompiles updated packages, and stamps the new version.
- `uninstall_offload.sql`: Drops packages, synonyms, and repository structures upon confirmation.

[^ora-repo]: `src/goe/persistence/oracle/oracle_repository.py::OracleRepositoryService` — Oracle Repository Service.
[^queue-store]: `src/goe/listener/jobs/store.py::create_job_store` — Oracle Durable Job Queue Store.
