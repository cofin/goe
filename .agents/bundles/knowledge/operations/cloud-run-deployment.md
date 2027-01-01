---
type: concept
title: Google Cloud Run & Container Deployment
description: Container packaging with vertebra-core wheels, Cloud Run Jobs and
  Listener topologies, IAP auth, and pure-Rust Oracle TTC Wallet support.
status: stable
tags:
  - reference
  - operations
  - container
  - cloud-run
  - vertebra
generated:
  by: flow/0.30.1
  at: "2026-12-02T22:25:00Z"
verified:
  - by: agent:bb-executor
    at: "2026-12-02T22:25:00Z"
    commit: 930a484
sources:
  - id: listener-cmd
    resource: repo:src/goe/cli/commands/listener.py::listener
    title: Listener CLI and Worker Topology Commands
  - id: server-cmd
    resource: repo:src/goe/listener/runtime.py::build_server_launch_command
    title: Vertebra Listener Server Command Builder
  - id: worker-cmd
    resource: repo:src/goe/listener/runtime.py::build_worker_launch_command
    title: Vertebra Listener Worker Command Builder
  - id: listener-settings
    resource: repo:src/goe/listener/config/application.py::ListenerSettings
    title: Listener Runtime and IAP Settings
  - id: cgroup-quota
    resource: repo:src/goe/platform/worker.py::CgroupQuota
    title: Container Cgroup CPU and Memory Quota Detector
  - id: oracle-registry
    resource: repo:src/goe/persistence/registry.py::OracleDatabaseRegistry
    title: Pooled SQLSpec Oracle Database Registry
---

# Google Cloud Run & Container Deployment

<!-- truth: start -->
- Cloud Run images install the `uv_build` wheel (`goe_framework-<version>-py3-none-any.whl`) and `vertebra-core>=0.9.0` companion wheels into Python 3.12 with `uv` on `google/cloud-sdk:slim`.
- Single-service deployments run `goe listener start --with-workers` (`vtb run goe.listener.app:create_app --with-workers`), while split topologies run HTTP ingress with `goe listener start --no-workers` and dedicated workers with `goe listener worker` (`vtb run goe.listener.app:create_app --worker-only`).[^listener-cmd][^server-cmd][^worker-cmd]
- Cloud Run IAP authentication is enabled with `OFFLOAD_LISTENER_ENABLE_IAP=true` and `OFFLOAD_LISTENER_JWT_AUDIENCE`, alongside constant-time `x-goe-console-key` or `Authorization: Bearer` tokens.[^listener-settings]
- `CgroupQuota.detect()` sizes default HTTP worker counts from Linux cgroup CPU limits and clamps DuckDB memory to 75% of the container memory limit.[^cgroup-quota]
- `OracleDatabaseRegistry` defaults to `vertebra-core` pure-Rust Oracle TTC pools supporting `.zip` and `ewallet.pem` Wallets without Oracle Instant Client; `ORACLEDB_THICK_MODE=true` is reserved strictly for legacy OCI features.[^oracle-registry]
<!-- truth: end -->

GOE runs in Google Cloud Run both as batch **Cloud Run Jobs** (`goe connect`, `goe offload`) and as long-running **Cloud Run Services** serving the native Vertebra GOE Listener REST API, MCP endpoint, and Oracle-backed worker lanes.

## Container Image Architecture

- **Base Image**: `google/cloud-sdk:slim` with `uv` and Python 3.12 (`docs/google_cloud_run/Dockerfile`).
- **Wheel Installation**: Installs `goe_framework-<version>-py3-none-any.whl` into `${OFFLOAD_HOME}/.venv` and places `${OFFLOAD_HOME}/.venv/bin` on `PATH`.
- **Vertebra Companion Wheels**: `vertebra-core[oracle,bigquery,duckdb,storage,uvloop]>=0.9.0` supplies pure-Rust Oracle TTC, BigQuery Arrow ingest, DuckDB 2.0, multicloud object storage, and the bundled `vtb` server runtime with no build toolchain in the container.
- **Entrypoint**: Uses `ENTRYPOINT ["goe"]` with default `CMD ["listener", "start", "--with-workers"]` on port `8080`.

## Listener Deployment Topologies

### Single-Service Deployment

Use `goe listener start --with-workers` when one Cloud Run service handles both HTTP/MCP requests and background job execution. `vtb` supervises HTTP workers and background queue lanes under one process tree, sharing `shm://goe-listener-cache` and `shm://goe-mcp-tasks`.[^server-cmd][^listener-settings]

### Split HTTP and Worker Deployment

Separate ingress scaling from heavy data movement across two Cloud Run deployments sharing the Oracle repository queue tables (`GOE_QUEUE_JOBS`, `GOE_QUEUE_LEASES`, `GOE_QUEUE_UNIQUE_KEYS`):

- **HTTP Service**: Runs `goe listener start --no-workers --port 8080`. It handles REST, OpenAPI, and Streamable HTTP `/mcp` traffic without running background worker lanes.[^listener-cmd][^server-cmd]
- **Worker Service or Pool**: Runs `goe listener worker --queues default --concurrency 2 --health-port 8080`. It invokes `vtb run goe.listener.app:create_app --worker-only` and polls `GOE_QUEUE_JOBS` while exposing liveness and readiness probes on the health port.[^listener-cmd][^worker-cmd]

## Authentication & Resource Sizing

- **Cloud Run IAP**: Set `OFFLOAD_LISTENER_ENABLE_IAP=true` and `OFFLOAD_LISTENER_JWT_AUDIENCE` to verify `X-Goog-IAP-JWT-Assertion` headers in `SecurityPlugin`.[^listener-settings]
- **Shared Token**: Set `OFFLOAD_LISTENER_SHARED_TOKEN` for constant-time `x-goe-console-key` or `Authorization: Bearer` validation on automation and `goe listener mcp bridge` clients.
- **Cgroup Resource Clamping**: `CgroupQuota.detect()` reads `/sys/fs/cgroup/cpu.max` and `/sys/fs/cgroup/memory.max` to compute default HTTP workers and cap DuckDB memory at 75% of the container budget.[^cgroup-quota]

## Oracle Client Modes

- **Pure-Rust TTC (Default)**: Connects directly to Oracle over TTC with full `.zip`, `ewallet.pem`, and `cwallet.sso` Wallet support and zero native Instant Client libraries. Set `USE_ORACLE_WALLET=true` and `ORACLEDB_THICK_MODE=false` when mounting a Wallet.[^oracle-registry]
- **Legacy Thick Mode**: Install Oracle Instant Client and set `ORACLEDB_THICK_MODE=true` strictly when a batch job requires legacy OCI Thick behavior. Async Listener sessions always require pure-Rust TTC mode.

## Batch Cloud Run Jobs

```bash
gcloud run jobs create offload-sales-job \
  --image "gcr.io/${PROJECT_ID}/goe-${VERSION}" \
  --network="${VPC_NETWORK}" \
  --subnet="${VPC_SUBNET}" \
  --service-account="${SERVICE_ACCOUNT}" \
  --args="offload,-t,SH.SALES,-x,--no-ansi"
```

## Networking & IAM Requirements

- **VPC Access**: Configure Direct VPC egress or a Serverless VPC Access Connector so containers reach private Oracle databases over internal IP addresses.
- **Private Google Access**: Enable Private Google Access on the egress subnet so Cloud Run workloads reach BigQuery and Cloud Storage APIs without external IP addresses.

[^listener-cmd]: `src/goe/cli/commands/listener.py::listener` — Listener CLI and Worker Topology Commands.
[^server-cmd]: `src/goe/listener/runtime.py::build_server_launch_command` — Vertebra Listener Server Command Builder.
[^worker-cmd]: `src/goe/listener/runtime.py::build_worker_launch_command` — Vertebra Listener Worker Command Builder.
[^listener-settings]: `src/goe/listener/config/application.py::ListenerSettings` — Listener Runtime and IAP Settings.
[^cgroup-quota]: `src/goe/platform/worker.py::CgroupQuota` — Container Cgroup CPU and Memory Quota Detector.
[^oracle-registry]: `src/goe/persistence/registry.py::OracleDatabaseRegistry` — Pooled SQLSpec Oracle Database Registry.
