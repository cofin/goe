# Deploying GOE on Google Cloud Run

This guide shows how to build a GOE container image with Cloud Build and run GOE on Google Cloud Run. The same image supports batch Cloud Run Jobs (`goe connect`, `goe offload`) and long-running Cloud Run Services (`goe listener start`, `goe listener worker`).

## Prerequisites

Prepare the following before building the image:

- Install the GOE repository into the source Oracle database at the same GOE version, including the `GOE_QUEUE_*` durable queue tables (`create_offload_repo_24.sql`).
- Prepare and test your `offload.env` configuration file. Set `OFFLOAD_LOGDIR` to a Google Cloud Storage URI so container logs persist after execution.
- Build a `goe_framework-<version>-py3-none-any.whl` wheel with `uv build --wheel --clear` or download one from the matching GitHub Release. Installing the wheel pulls `vertebra-core>=0.9.0` companion wheels (Oracle TTC, BigQuery, DuckDB 2.0, multicloud storage, and `vtb`) without compiling native code.

## Helper Variables

```sh
GOE_VERSION=1.1.0
PROJECT=your-project
REGION=your-region
NETWORK=your-network
BUCKET=your-bucket
SVC_ACCOUNT="your-goe-service-account@${PROJECT}.iam.gserviceaccount.com"
IAP_AUDIENCE="/projects/123456789012/global/backendServices/9876543210987654321"
```

## Build the Container Image

Run these commands from `docs/google_cloud_run/`.

### Stage the Wheel and Configuration

Copy the built wheel from `dist/` (or download it from a GitHub Release) alongside your `offload.env` file:

```sh
cp ../../dist/goe_framework-${GOE_VERSION}-py3-none-any.whl ./
scp your-goe-vm:/opt/goe/offload/conf/offload.env ./
```

### Submit the Cloud Build

```sh
gcloud builds submit . \
  --tag "gcr.io/${PROJECT}/goe-${GOE_VERSION}" \
  --project="${PROJECT}" \
  --region="${REGION}" \
  --gcs-log-dir="gs://${BUCKET}/gcbr-logs"
```

## Cloud Run Jobs (Batch CLI)

### Example Connect Job

```sh
JOB_NAME="connect-$(date +'%Y%m%d-%H%M%S')"

gcloud run jobs create "${JOB_NAME}" \
  --project="${PROJECT}" --region="${REGION}" \
  --network="${NETWORK}" \
  --service-account="${SVC_ACCOUNT}" \
  --image="gcr.io/${PROJECT}/goe-${GOE_VERSION}" \
  --max-retries=0 \
  --args="connect,--no-ansi"

gcloud run jobs execute "${JOB_NAME}" --wait \
  --project="${PROJECT}" --region="${REGION}"
```

### Example Offload Job

```sh
JOB_NAME="offload-ACME-FACT-$(date +'%Y%m%d-%H%M%S')"

gcloud run jobs create "${JOB_NAME}" \
  --project="${PROJECT}" --region="${REGION}" \
  --network="${NETWORK}" \
  --service-account="${SVC_ACCOUNT}" \
  --image="gcr.io/${PROJECT}/goe-${GOE_VERSION}" \
  --max-retries=0 \
  --args="offload,-t,acme.fact,-x,--no-ansi"

gcloud run jobs execute "${JOB_NAME}" --wait \
  --project="${PROJECT}" --region="${REGION}"
```

## Cloud Run Services (GOE Listener)

The container defaults to port `8080` and uses `CgroupQuota.detect()` to size HTTP workers and clamp DuckDB memory to 75% of the container limit. Enable Google Cloud Identity-Aware Proxy (IAP) verification by setting `OFFLOAD_LISTENER_ENABLE_IAP=true` and `OFFLOAD_LISTENER_JWT_AUDIENCE`.

### Single-Service Deployment (Co-Located Workers)

Run the HTTP API, MCP endpoint, and background worker lanes inside one Cloud Run service with `goe listener start --with-workers`:

```sh
gcloud run deploy goe-listener \
  --project="${PROJECT}" --region="${REGION}" \
  --image="gcr.io/${PROJECT}/goe-${GOE_VERSION}" \
  --network="${NETWORK}" \
  --service-account="${SVC_ACCOUNT}" \
  --port=8080 \
  --min-instances=1 \
  --set-env-vars="OFFLOAD_LISTENER_ENABLE_IAP=true,OFFLOAD_LISTENER_JWT_AUDIENCE=${IAP_AUDIENCE}" \
  --args="listener,start,--with-workers,--port,8080"
```

### Split HTTP and Dedicated Worker Deployment

For independent scaling of API ingress and heavy offload execution, deploy the HTTP service with `--no-workers` and run dedicated worker instances with `goe listener worker`:

```sh
gcloud run deploy goe-listener-api \
  --project="${PROJECT}" --region="${REGION}" \
  --image="gcr.io/${PROJECT}/goe-${GOE_VERSION}" \
  --network="${NETWORK}" \
  --service-account="${SVC_ACCOUNT}" \
  --port=8080 \
  --set-env-vars="OFFLOAD_LISTENER_ENABLE_IAP=true,OFFLOAD_LISTENER_JWT_AUDIENCE=${IAP_AUDIENCE}" \
  --args="listener,start,--no-workers,--port,8080"

gcloud run deploy goe-listener-worker \
  --project="${PROJECT}" --region="${REGION}" \
  --image="gcr.io/${PROJECT}/goe-${GOE_VERSION}" \
  --network="${NETWORK}" \
  --service-account="${SVC_ACCOUNT}" \
  --no-allow-unauthenticated \
  --min-instances=1 \
  --port=8080 \
  --args="listener,worker,--queues,default,--concurrency,2,--health-port,8080"
```

The dedicated worker runs `vtb run goe.listener.app:app --worker-only` and polls `GOE_QUEUE_JOBS` without exposing HTTP API ingress. Setting `--health-port=8080` serves liveness and readiness probes on Cloud Run.

## Oracle Connections and Wallet Support

GOE connects to Oracle through `vertebra-core` pure-Rust TTC pools by default. Pure-Rust TTC supports Oracle Wallets (`.zip` archives and `ewallet.pem` or `cwallet.sso` directories) directly with zero Oracle Instant Client libraries.

To connect with an Oracle Wallet in pure-Rust TTC mode:

- Mount the wallet files into the container (for example via Secret Manager volume mounts).
- Set `USE_ORACLE_WALLET=true` and `ORACLEDB_THICK_MODE=false` in `offload.env` or Cloud Run environment variables.
- Configure the wallet location or `TNS_ADMIN` so GOE resolves your TNS service alias.

### Legacy Thick Mode (Optional)

Reserve `ORACLEDB_THICK_MODE=true` and Oracle Instant Client strictly for legacy OCI features that require native Thick mode. Listener async Oracle sessions require pure-Rust TTC mode (`ORACLEDB_THICK_MODE=false`).

If a batch Cloud Run Job requires legacy OCI Thick mode, install Oracle Instant Client before installing the GOE wheel in your `Dockerfile`:

```dockerfile
# Legacy OCI Thick mode prerequisites (not required for pure-Rust TTC Wallets)
RUN apt-get update && apt-get -y install libaio1 libaio-dev unzip wget
RUN wget -q https://download.oracle.com/otn_software/linux/instantclient/218000/instantclient-sdk-linux.x64-21.8.0.0.0dbru.zip && \
    wget -q https://download.oracle.com/otn_software/linux/instantclient/218000/instantclient-basic-linux.x64-21.8.0.0.0dbru.zip && \
    wget -q https://download.oracle.com/otn_software/linux/instantclient/218000/instantclient-tools-linux.x64-21.8.0.0.0dbru.zip && \
    mkdir /opt/oracle && \
    unzip instantclient-sdk-linux.x64-21.8.0.0.0dbru.zip -d /opt/oracle/ && \
    unzip instantclient-basic-linux.x64-21.8.0.0.0dbru.zip -d /opt/oracle/ && \
    unzip instantclient-tools-linux.x64-21.8.0.0.0dbru.zip -d /opt/oracle/
ENV ORACLE_HOME=/opt/oracle/instantclient_21_8
ENV LD_LIBRARY_PATH=/opt/oracle/instantclient_21_8
```
