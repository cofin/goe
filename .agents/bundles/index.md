---
okf_version: "0.3"
bundle: "goe"
title: "GOE Knowledge Bundle"
description: "OKF v0.3 knowledge bundle, product charter, architectural decisions, and active workflows for the Gluent Offload Engine (GOE)."
---

# GOE Knowledge Bundle

This bundle follows the Open Knowledge Format (OKF v0.3) and serves as the single source of truth for the Gluent Offload Engine (GOE) architecture, engineering standards, active feature plans, and verification checks.

## Navigation Index

- [Product Charter & Strategy](product/index.md) — Core vision, operational guidelines, and runtime technology stack.
- [System Knowledge Base](knowledge/index.md) — Domain glossary, ADRs, architecture, frontends, backends, transports, storage, listener, operations, patterns, standards, testing, and gotchas.
- [Developer Workflow & Commands](knowledge/workflow.md) — Canonical `uv` CLI invocations, fast chapter checks, lint/architecture checks, and Flow task lifecycle rules.
- [Specifications Registry](specs/index.md) — Active feature plans, task worksheets, and archived roadmap history.
- [Research Registry](research/index.md) — Primary-source technical evaluations and promoted architectural findings.
- [Change Log](log.md) — Append-only operational and structural log for this knowledge bundle.
- [Project-Local Skills & Subagents](../skills/index.md) — Stack-specific implementation skills, review checklists, and paired subagents.

## Product Chapters

- [Product Definition](product/product.md)
- [Product Guidelines & Invariants](product/product-guidelines.md)
- [Technology Stack](product/tech-stack.md)

## Knowledge Base Chapters

- **Architecture & Domains**: [Offload Domain Glossary](knowledge/domains/offload-domain-glossary.md) · [Orchestration Core](knowledge/architecture/orchestration.md) · [Offload Lifecycle](knowledge/architecture/offload-lifecycle.md) · [Canonical Type Mapping](knowledge/architecture/type-mapping.md) · [Schema Evolution](knowledge/architecture/schema-evolution.md)
- **Decisions (ADRs)**: [ADR-001 SQLSpec Oracle & SQLGlot AST](knowledge/decisions/adr-001-sqlspec-oracle-and-sqlglot-ast-seam.md) · [ADR-002 DuckDB 2.0 & Direct BigQuery Loads](knowledge/decisions/adr-002-duckdb2-dataplane-and-target-typed-bigquery-loads.md) · [ADR-003 Staged Pipeline & Native Vertebra Listener](knowledge/decisions/adr-003-staged-offload-pipeline-and-oracle-durable-listener.md)
- **Frontends**: [Oracle Frontend](knowledge/frontends/oracle.md) · [SQL Server Frontend](knowledge/frontends/sqlserver.md)
- **Backends**: [BigQuery](knowledge/backends/bigquery.md) · [Snowflake](knowledge/backends/snowflake.md) · [Azure Synapse](knowledge/backends/synapse.md) · [Hadoop (Hive/Impala)](knowledge/backends/hadoop.md)
- **Transports & Storage**: [DuckDB 2.0 Transport](knowledge/transport/duckdb.md) · [Spark & Dataproc](knowledge/transport/spark-dataproc.md) · [Spark Listener](knowledge/transport/spark-listener.md) · [Staging Serialization](knowledge/transport/staging-serialization.md) · [GCS](knowledge/storage/gcs.md) · [S3](knowledge/storage/s3.md) · [Azure Blob](knowledge/storage/azure-blob.md) · [HDFS](knowledge/storage/hdfs.md)
- **Listener & Operations**: [REST API & MCP](knowledge/listener/rest-api.md) · [Durable Queue & SHM Cache](knowledge/listener/worker-and-redis.md) · [CLI Tools](knowledge/operations/cli-tools.md) · [Cloud Run Deployment](knowledge/operations/cloud-run-deployment.md) · [Configuration & Env](knowledge/operations/configuration-and-env.md) · [Database Installation](knowledge/operations/database-installation.md) · [Observability](knowledge/operations/observability.md) · [Offload Home & Packaging](knowledge/operations/offload-home.md)
- **Patterns, Standards, Testing & Gotchas**: [CLI Architecture](knowledge/patterns/cli-architecture.md) · [Offload & Typing Patterns](knowledge/patterns/offload-and-typing.md) · [Serialization & Utils](knowledge/patterns/serialization-and-utils.md) · [Python Standards](knowledge/standards/python.md) · [Database & SQL Standards](knowledge/standards/database-and-sql.md) · [Shell & Tooling Standards](knowledge/standards/shell-and-tooling.md) · [Testing Standards](knowledge/standards/testing.md) · [Public-Seam TDD & Test Matrix](knowledge/testing/public-seam-tdd-and-test-matrix.md) · [Runtime & Adapter Gotchas](knowledge/gotchas/runtime-and-adapter-gotchas.md)
