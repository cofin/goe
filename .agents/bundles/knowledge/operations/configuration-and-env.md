---
type: concept
title: Configuration & Environment Variables
description: Comprehensive inventory of GOE configuration parameters, defaults,
  and validation rules.
status: stable
tags:
  - reference
  - operations
  - configuration
generated:
  by: flow/0.26.0
  at: "2026-11-01T15:25:00Z"
verified:
  - by: agent:flow-setup
    at: "2026-11-01T15:25:00Z"
    commit: 02b9409
sources:
  - id: settings
    resource: repo:src/goe/config/settings.py::GOESettings
    title: Declarative GOESettings and 4-Tier dotenv Loader
  - id: listener-settings
    resource: repo:src/goe/listener/config/application.py::ListenerSettings
    title: Listener Application Settings
---

# Configuration & Environment Variables

<!-- truth: start -->
- `load_env()` and `GOESettings.from_env()` (`src/goe/config/settings.py`) resolve `offload.env` across 4 tiers (`GOE_CONFIG_FILE`/`OFFLOAD_ENV_FILE`, `$OFFLOAD_HOME/conf/offload.env`, upward `find_dotenv`, and `/opt/goe/offload/conf/offload.env` / `/u01/app/goe/offload/conf/offload.env`) with `interpolate=True, override=False`.[^settings]
- Automatic dotenv discovery is skipped when `PYTEST_CURRENT_TEST` or `GOE_NO_AUTOLOAD_ENV` is set so unit tests remain isolated from host environment files.[^settings]
- `ListenerSettings` (`src/goe/listener/config/application.py`) normalizes wildcard bind hosts (`0.0.0.0`, `::`) to `127.0.0.1` on `client_host`/`base_url` and projects Vertebra runtime env vars via `to_vertebra_env()`.[^listener-settings]
<!-- truth: end -->

GOE loads environment variables using a 4-tier discovery architecture via `python-dotenv` (`src/goe/config/settings.py`), merged and validated by `GOESettings` and `OrchestrationConfig`.

## Multi-Tier Configuration Discovery (`src/goe/config/settings.py`)

1. **Tier 1 (Explicit Environment Override)**: Paths specified in `GOE_CONFIG_FILE` or `OFFLOAD_ENV_FILE`.
2. **Tier 2 (Configured Installation Root)**: `$OFFLOAD_HOME/conf/offload.env`.
3. **Tier 3 (Dynamic Workspace Hierarchy)**: Upward directory tree discovery using `find_dotenv("conf/offload.env", usecwd=True)` followed by `find_dotenv("offload.env", usecwd=True)`.
4. **Tier 4 (Standard Production System Paths)**: `/opt/goe/offload/conf/offload.env` and `/u01/app/goe/offload/conf/offload.env`.

### Variable Interpolation & Precedence Rules
- `load_env(override=False, interpolate=True)` preserves ambient container/shell environment variables while resolving `${VAR}` POSIX parameter expansions in definition order.
- **Auto-Export `OFFLOAD_HOME`**: When `OFFLOAD_HOME` is unset and the discovered configuration resides in a `conf/` directory, `load_env()` automatically exports `OFFLOAD_HOME` pointing to the parent installation root.
- **Test Isolation Guard**: Automatic discovery is skipped when `PYTEST_CURRENT_TEST` is present or `GOE_NO_AUTOLOAD_ENV` is set to `"1"`, `"true"`, or `"TRUE"`.

## Core Configuration Parameters

### Common Settings
- `OFFLOAD_HOME`: Absolute path to installation root (must contain `conf/` and `lib/`).
- `LOG_LEVEL`: Logging verbosity (`info`, `detail`, `debug`).
- `OFFLOAD_LOGDIR`: Directory for execution log files (local directory or GCS `gs://` URI).
- `PASSWORD_KEY_FILE`: AES key file used to decrypt encrypted database passwords or tokens.

### Frontend (Oracle & SQL Server) Settings
- `FRONTEND_DISTRIBUTION`: Source DB type (`ORACLE`, `MSSQL`). Default `ORACLE`.
- `ORA_CONN`: Oracle TNS connect descriptor (e.g. `host:1521/service`).
- `ORA_ADM_USER` / `ORA_ADM_PASS`: Administrative user (default `goe_adm`).
- `ORA_APP_USER` / `ORA_APP_PASS`: Operational user (default `goe_app`).
- `ORA_REPO_USER`: Repository schema owner (default `goe_repo`).
- `USE_ORACLE_WALLET`: `true` to authenticate via Oracle Wallet instead of plaintext passwords.
- `ORACLEDB_THICK_MODE`: Enables Oracle Instant Client for thick mode features.

### Backend (Google BigQuery & GCP Auth) Settings
- `BACKEND_DISTRIBUTION`: Target cloud distribution (`GCP`, `SNOWFLAKE`, `MSAZURE`, `CDH`).
- `QUERY_ENGINE`: Target engine (`BIGQUERY`, `IMPALA`, `HIVE`).
- `BIGQUERY_DATASET_PROJECT`: GCP Project ID hosting BigQuery datasets.
- `BIGQUERY_DATASET_LOCATION`: Region for dataset creation (e.g. `US`, `EU`, `us-central1`).
- `GOOGLE_CLOUD_PROJECT`: Explicit Google Cloud project ID for API calls and BigQuery job billing (precedence: `GOOGLE_CLOUD_PROJECT` -> ADC default project -> `BIGQUERY_DATASET_PROJECT`).
- `GOOGLE_CLOUD_QUOTA_PROJECT`: Optional Google Cloud quota/billing project override applied to resolved ADC credentials.
- `GOOGLE_IMPERSONATE_SERVICE_ACCOUNT`: Optional target service account email (or comma-separated chain) for keyless Application Default Credentials (`impersonated_credentials.Credentials`) and `gcloud` control-plane impersonation.
- `GOOGLE_APPLICATION_CREDENTIALS`: Optional ADC override pointing to Workload Identity Federation external account configuration JSON (avoid static service account private key JSON files).
- `GOOGLE_KMS_KEY_NAME`: Cloud KMS key resource ID for CMEK encryption.

### Cloud Storage Settings
- `OFFLOAD_FS_SCHEME`: Cloud storage scheme (`gs`, `s3a`, `abfss`, `hdfs`). Default `gs`.
- `OFFLOAD_FS_CONTAINER`: Cloud storage bucket name for staging.
- `OFFLOAD_FS_PREFIX`: Root prefix folder inside the staging container (default `goe`).
- `OFFLOAD_STAGING_FORMAT`: Intermediate staging file format (`PARQUET` or `AVRO`).

### Transport & Spark Settings
- `OFFLOAD_TRANSPORT`: Transport method (`AUTO`, `GOE`, `GCP`).
- `OFFLOAD_TRANSPORT_PARALLELISM`: Degree of transport query parallelism / executors (default `2`).
- `OFFLOAD_TRANSPORT_FETCH_SIZE`: JDBC fetch size for batch extraction from Oracle (default `5000`).
- `OFFLOAD_TRANSPORT_CONSISTENT_READ`: `true` to enforce consistent Flashback SCN snapshot.
- `GOOGLE_DATAPROC_CLUSTER`: Dataproc cluster name for persistent cluster execution.
- `GOOGLE_DATAPROC_BATCHES_VERSION`: Dataproc Serverless runtime version (e.g. `2.0`, `2.1`).
- `GOOGLE_DATAPROC_BATCHES_SUBNET`: Subnet URI with Private Google Access enabled.
- `GOOGLE_DATAPROC_SERVICE_ACCOUNT`: Workload runtime service account attached to Dataproc Serverless batches (`gcloud dataproc batches submit pyspark --service-account=...`). Does not control `gcloud` caller impersonation.
- `GOOGLE_DATAPROC_IMPERSONATE_SERVICE_ACCOUNT`: Optional service account email for `gcloud dataproc` control-plane caller impersonation (`--impersonate-service-account`, falling back to `GOOGLE_IMPERSONATE_SERVICE_ACCOUNT`).

### Listener Settings (Vertebra & Durable Job Queue Architecture)
- `OFFLOAD_LISTENER_HOST` / `OFFLOAD_LISTENER_PORT` (and `PORT` Cloud Run override): Bind host and port (default `0.0.0.0:8000`).
- `OFFLOAD_LISTENER_SHARED_TOKEN`: API key required in `x-goe-console-key` header across `/api/*` and `/mcp` (when unset, allows unauthenticated local access).
- `OFFLOAD_LISTENER_HEARTBEAT_INTERVAL`: Periodic node heartbeat and job lease renewal interval in seconds (default `30`).
- `OFFLOAD_LISTENER_HTTP_WORKERS` (fallback `OFFLOAD_LISTENER_WORKERS`): Number of Vertebra HTTP worker processes (default resolved from `CgroupQuota.detect().recommended_workers`).
- `OFFLOAD_LISTENER_TOPOLOGY`: Vertebra multi-worker socket/shared-memory topology (`shm` default, or `reuseport`).
- `OFFLOAD_LISTENER_THREADS`: Blocking worker threads per Vertebra worker process (default `1`).
- `OFFLOAD_LISTENER_DRAIN_TIMEOUT`: Graceful lame-duck drain timeout in seconds on `SIGTERM`/`SIGINT` (default `30`).
- `ListenerSettings.to_vertebra_env()` (`src/goe/listener/config/application.py`): Projects `VERTEBRA_HOST`, `VERTEBRA_PORT`, `VERTEBRA_WORKERS`, `VERTEBRA_THREADS`, `VERTEBRA_TOPOLOGY`, and `VERTEBRA_DRAIN_TIMEOUT` into the child process environment.

[^settings]: `src/goe/config/settings.py::GOESettings` — Declarative GOESettings and 4-Tier dotenv Loader.
[^listener-settings]: `src/goe/listener/config/application.py::ListenerSettings` — Listener Application Settings.
