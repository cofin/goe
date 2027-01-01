---
type: Task
id: "vertebra-platform-cutover:t26"
chapter_id: null
title: "Sync Listener Overview, ADR-003, and Observability"
description: "Update listener/index.md,
  adr-003-staged-offload-pipeline-and-oracle-durable-listener.md, and
  operations/observability.md for native Vertebra, GOE_QUEUE_*, and
  TelemetryPlugin."
worksheet_format: compact
status: stable
state: completed
priority: P2
verification_strategy: documentation_validation
depends_on:
  - "vertebra-platform-cutover:t21"
  - "vertebra-platform-cutover:t23"
read_set:
  - ".agents/bundles/knowledge/listener/index.md:1-60"
  - ".agents/bundles/knowledge/decisions/adr-003-staged-offload-pipeline-and-or\
    acle-durable-listener.md:1-120"
  - ".agents/bundles/knowledge/operations/observability.md:1-120"
  - ".agents/bundles/knowledge/standards/database-and-sql.md:1-110"
files:
  - .agents/bundles/knowledge/listener/index.md
  - .agents/bundles/knowledge/decisions/adr-003-staged-offload-pipeline-and-oracle-durable-listener.md
  - .agents/bundles/knowledge/operations/observability.md
  - .agents/bundles/knowledge/standards/database-and-sql.md
tests: []
estimated_loc: 135
plan_revision: 1
plan_commit: "930a484"
state_revision: 1
claimed_by: null
claimed_at: null
commit: null
created_at: "2026-12-02T18:25:00Z"
updated_at: "2026-12-02T18:25:00Z"
sources:
  - id: listener-tel
    resource: "repo:src/goe/listener/telemetry.py::build_listener_otel_plugin"
    title: "Listener TelemetryPlugin and MCP Span Hooks"
tags:
  - docs
  - okf
  - adr
  - observability
---

# Sync Listener Overview, ADR-003, and Observability

## Objective & Scope Boundary

Synchronize `.agents/bundles/knowledge/listener/index.md`, `.agents/bundles/knowledge/decisions/adr-003-staged-offload-pipeline-and-oracle-durable-listener.md`, and `.agents/bundles/knowledge/operations/observability.md` with native `Vertebra`, `GOE_QUEUE_JOBS` / `GOE_QUEUE_LEASES` / `GOE_QUEUE_UNIQUE_KEYS`, `QueueService` + `WorkerRunner`, and `vertebra.telemetry.TelemetryPlugin` (replacing `litestar.plugins.opentelemetry` and `opentelemetry-instrumentation-asgi`).[^listener-tel]

## Bounded Read Manifest

- `.agents/bundles/knowledge/listener/index.md:1-60`
- `.agents/bundles/knowledge/decisions/adr-003-staged-offload-pipeline-and-oracle-durable-listener.md:1-120`
- `.agents/bundles/knowledge/operations/observability.md:1-120`

## Contracts & Edge Cases

- Keep `listener/index.md` frontmatter-free per OKF v0.2 `index.md` rules (stripping any existing YAML frontmatter) while updating its summary links and descriptions from Litestar/`GOE_LISTENER_JOBS` to native Vertebra/`GOE_QUEUE_*`.
- Update `adr-003-staged-offload-pipeline-and-oracle-durable-listener.md` and `operations/observability.md` in present tense, replacing `vertebra_gate.py`, `Litestar`, `opentelemetry-instrumentation-asgi`, and `GOE_LISTENER_JOBS` with `runtime.py`, native `Vertebra`, `TelemetryPlugin`, and `GOE_QUEUE_*`.
- In `standards/database-and-sql.md`, fix `../../../../../src/goe/...` links to `../../../../src/goe/...`, update the `CrossDbValidator` provenance source to `src/goe/offload/validation/runner.py::CrossDbValidator`, and reflect `vertebra.extensions.sqlspec.adapters.{oracle,mssql}`.
- Ensure all `sources:` paths exist on disk and match `[^id]:` footnotes.

## Test Matrix

| Case | Input | Expected Output / Error |
| --- | --- | --- |
| OKF doc and link audit | `bb docs audit .agents/bundles/knowledge/listener/index.md .agents/bundles/knowledge/decisions/adr-003-staged-offload-pipeline-and-oracle-durable-listener.md .agents/bundles/knowledge/operations/observability.md .agents/bundles/knowledge/standards/database-and-sql.md` | Zero errors (`listener/index.md` is frontmatter-free and all relative links resolve) |
| Prose lint | `bb design check .agents/bundles/knowledge/listener/index.md .agents/bundles/knowledge/decisions/adr-003-staged-offload-pipeline-and-oracle-durable-listener.md .agents/bundles/knowledge/operations/observability.md .agents/bundles/knowledge/standards/database-and-sql.md` | Exits `0` |

## Verification

- `bb docs audit .agents/bundles/knowledge/listener/index.md .agents/bundles/knowledge/decisions/adr-003-staged-offload-pipeline-and-oracle-durable-listener.md .agents/bundles/knowledge/operations/observability.md .agents/bundles/knowledge/standards/database-and-sql.md`
- `bb design check .agents/bundles/knowledge/listener/index.md .agents/bundles/knowledge/decisions/adr-003-staged-offload-pipeline-and-oracle-durable-listener.md .agents/bundles/knowledge/operations/observability.md .agents/bundles/knowledge/standards/database-and-sql.md`

## Acceptance Criteria

- [ ] Maps to R14: `listener/index.md`, `adr-003`, `operations/observability.md`, and `standards/database-and-sql.md` accurately document native `Vertebra`, `GOE_QUEUE_*`, `TelemetryPlugin`, and valid source links.
- [ ] `bb docs audit` and `bb design check` exit `0`.

[^listener-tel]: `src/goe/listener/telemetry.py::build_listener_otel_plugin` — Listener OpenTelemetry `TelemetryPlugin` integration and MCP span hooks.
