---
type: concept
title: HDFS & WebHDFS Storage Adapter
description: Consolidated HdfsClient supporting CLI and WebHDFS modes, optional
  hdfs/requests_kerberos loading, and active NameNode discovery.
status: stable
tags:
  - reference
  - storage
  - hdfs
  - hadoop
generated:
  by: flow/0.30.1
  at: "2026-12-02T22:30:00Z"
verified:
  - by: agent:bb-executor
    at: "2026-12-02T22:30:00Z"
    commit: 930a484
sources:
  - id: hdfs-client
    resource: repo:src/goe/filesystem/hdfs_client.py::HdfsClient
    title: HDFS and WebHDFS Storage Client
---

# HDFS & WebHDFS Storage Adapter

<!-- truth: start -->
- `HdfsClient` (`src/goe/filesystem/hdfs_client.py`) manages `hdfs://` and WebHDFS staging files in both `cli` and `webhdfs` modes with optional `hdfs` and `requests_kerberos` import guards.[^hdfs-client]
<!-- truth: end -->

`HdfsClient` (`src/goe/filesystem/hdfs_client.py`) implements the `GOEDfs` interface for on-premises Hadoop clusters across both SSH CLI and REST WebHDFS transports.[^hdfs-client]

## Key Features

- **Class**: `HdfsClient(GOEDfs)` supports `mode="cli"` (`hdfs dfs` over local execution or SSH) and `mode="webhdfs"` (REST WebHDFS via `hdfs.ext.kerberos.KerberosClient` and `get_hdfs_session`).
- **Optional Dependency Isolation**: Loads `hdfs.ext.kerberos` and `requests_kerberos` on demand via `goe.util.module_loader.import_optional()` under the `hadoop` extra. Google Cloud, Snowflake, and Synapse installations do not require Hadoop client packages at import time.
- **Scheme**: `hdfs://<namenode>:8020/<prefix>/<load_db>/<load_table>/part*`.
- **Security**: Supports Kerberos SPNEGO authentication via `requests_kerberos.HTTPKerberosAuth` (using keytab or ticket cache `KRB5CCNAME`) and configurable TLS verification (`verify_ssl`).
- **High Availability**: Discovers the active NameNode across comma-delimited NameNode hosts by querying `/jmx?qry=Hadoop:service=NameNode,name=NameNodeStatus` for `State == "active"`, falling back to the first configured host if none responds.

[^hdfs-client]: `src/goe/filesystem/hdfs_client.py::HdfsClient` — HDFS and WebHDFS Storage Client.
