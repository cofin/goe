---
type: concept
title: Offload Home Runtime & Packaging
description: OFFLOAD_HOME directory layout, build targets, Makefile automation,
  and virtualenv management.
status: stable
tags:
  - reference
  - operations
  - packaging
  - makefile
generated:
  by: flow/0.40.0
  at: "2026-12-31T21:00:00Z"
verified:
  - by: agent:flow-setup
    at: "2026-12-31T21:00:00Z"
    commit: f8cc78a
sources:
  - id: settings
    resource: repo:src/goe/config/config_file.py::find_environment_file
    title: OFFLOAD_HOME and Environment File Discovery
  - id: locking
    resource: repo:src/goe/platform/locking.py::orchestration_lock_for_table
    title: Run Directory Table Lock
---

# Offload Home Runtime & Packaging

<!-- truth: start -->
- `$OFFLOAD_HOME` roots runtime configuration (`conf/offload.env`), execution logs (`log/`), and table lock files (`run/orchestration_<owner>_<table>.lock`).[^settings][^locking]
- Packaged Oracle DDL (`src/goe/persistence/oracle/ddl/`) and HTML report templates (`src/goe/report/templates/`) ship inside the `goe` Python wheel.
<!-- truth: end -->

GOE separates development source trees from the operational runtime environment identified by `$OFFLOAD_HOME`.

## `$OFFLOAD_HOME` Directory Layout

```
$OFFLOAD_HOME/
├── .venv/               # Isolated Python virtual environment
├── conf/                # Configuration (offload.env)
├── lib/                 # Packaged Python wheel (goe_framework-*.whl)
├── log/                 # Active execution log directory
│   └── archive/         # Rotated logs (YYYY.MM.DD/)
├── run/                 # Runtime PID and table lock files
├── cache/               # Local cache storage
├── setup/               # Database SQL scripts (install_offload.sql, etc.)
├── tools/               # Shell helper scripts (goe-shell-functions.sh)
└── version_build        # Version identifier and short commit hash
```

## Build & Packaging Automation (`Makefile`)

- **`make install`** (aliases `make install-dev`, `make install-dev-extras`): Configures `uv.toml` via `make setup-env` and syncs all extras and dev dependencies (`uv sync --all-extras --dev`).
- **`make build`** / **`make build-wheel`**: Builds pure Python wheels (and sdist) into `dist/` using `uv_build`, packaging `src/goe/report/templates/` and `src/goe/persistence/oracle/ddl/`.
- **`make build-onefile`**: Builds standalone `a-scie/jump` single-file executables (`tools/build_scie.py`) into `dist/` with `.sha256` sidecars and `goe`/`listener`/`worker` boot commands.
- **`make spark-listener`**: Compiles the Scala Spark listener JARs under `tools/spark-listener/`.

[^settings]: `src/goe/config/config_file.py::find_environment_file` — OFFLOAD_HOME and Environment File Discovery.
[^locking]: `src/goe/platform/locking.py::orchestration_lock_for_table` — Run Directory Table Lock.
