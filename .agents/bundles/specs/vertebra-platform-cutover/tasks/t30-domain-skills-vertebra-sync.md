---
type: Task
id: "vertebra-platform-cutover:t30"
chapter_id: null
title: "Sync Listener and Dataplane Domain Skills"
description: "Update listener-and-observability,
  review-listener-and-observability, and offload-backends-and-dataplane SKILL.md
  files for native Vertebra, GOE_QUEUE_*, SyncObjectStore, SyncDuckDBClient, and
  SyncBigQueryClient."
worksheet_format: compact
status: stable
state: completed
priority: P2
verification_strategy: documentation_validation
depends_on:
  - "vertebra-platform-cutover:t25"
  - "vertebra-platform-cutover:t27"
  - "vertebra-platform-cutover:t28"
read_set:
  - ".agents/skills/listener-and-observability/SKILL.md:1-50"
  - ".agents/skills/review-listener-and-observability/SKILL.md:1-55"
  - ".agents/skills/offload-backends-and-dataplane/SKILL.md:1-51"
files:
  - .agents/skills/listener-and-observability/SKILL.md
  - .agents/skills/review-listener-and-observability/SKILL.md
  - .agents/skills/offload-backends-and-dataplane/SKILL.md
tests: []
estimated_loc: 140
plan_revision: 1
plan_commit: "930a484"
state_revision: 1
claimed_by: null
claimed_at: null
commit: f7726ae
created_at: "2026-12-02T18:25:00Z"
updated_at: "2026-12-02T18:25:00Z"
sources:
  - id: listener-app
    resource: "repo:src/goe/listener/app.py::create_app"
    title: "GOE Listener Application Factory"
  - id: duckdb-engine
    resource: "repo:src/goe/offload/transport/duckdb/engine.py::DuckDBEngine"
    title: "DuckDB 2.0 Session and Cloud Secret Engine"
tags:
  - skills
  - listener
  - dataplane
  - vertebra
---

# Sync Listener and Dataplane Domain Skills

## Objective & Scope Boundary

Update `.agents/skills/listener-and-observability/SKILL.md`, `.agents/skills/review-listener-and-observability/SKILL.md`, and `.agents/skills/offload-backends-and-dataplane/SKILL.md` so agent truth blocks, descriptions, and guardrails match native `Vertebra`, `AgentPlugin` MCP `2026-07-28`, `GOE_QUEUE_*`, `shm://` `AsyncCacheStore`, `SyncObjectStore`, `SyncDuckDBClient`, `SyncBigQueryClient`, and the seven rules in `tools/verify_architecture.py`.[^listener-app][^duckdb-engine]

## Bounded Read Manifest

- `.agents/skills/listener-and-observability/SKILL.md:1-50`
- `.agents/skills/review-listener-and-observability/SKILL.md:1-55`
- `.agents/skills/offload-backends-and-dataplane/SKILL.md:1-51`

## Contracts & Edge Cases

- Keep frontmatter `description:` starting with `"Use when"` (`<= 500` chars, zero forbidden terms) and preserve `## Workflow`, `## Guardrails`, `## Validation`, and `## Output` headings.
- Update `listener-and-observability/SKILL.md` and `review-listener-and-observability/SKILL.md` to reference native `Vertebra` `create_app`, `runtime.py` (`verify_listener_runtime`), `GOEOracleQueueStore` / `GOEAsyncOracleQueueStore` (`GOE_QUEUE_JOBS`, `GOE_QUEUE_LEASES`, `GOE_QUEUE_UNIQUE_KEYS`), `QueueService` / `WorkerRunner`, `AsyncCacheStore` (`shm://goe-listener-cache`), `AgentPlugin` (`CacheMCPTaskStore` on `shm://goe-mcp-tasks`), and all 7 rules in `tools/verify_architecture.py` (including `retired-sdk-boundary`).
- Update `offload-backends-and-dataplane/SKILL.md` for `SyncDuckDBClient` (`load_from_arrow`, `SyncGcsBearerSecretProvider`), `OracleArrowStreamExtractor` (`VTBARROW` `query_arrow`), `SyncBigQueryClient` (`append_arrow`, `read_table_arrow`), and `SyncObjectStore` + `build_gcp_token_cache`.

## Test Matrix

| Case | Input | Expected Output / Error |
| --- | --- | --- |
| Skill schema and link validation | `bb docs audit .agents/skills/listener-and-observability/SKILL.md .agents/skills/review-listener-and-observability/SKILL.md .agents/skills/offload-backends-and-dataplane/SKILL.md` | Zero errors across all three `SKILL.md` files |
| Prose lint | `bb design check .agents/skills/listener-and-observability/SKILL.md .agents/skills/review-listener-and-observability/SKILL.md .agents/skills/offload-backends-and-dataplane/SKILL.md` | Exits `0` |

## Verification

- `bb docs audit .agents/skills/listener-and-observability/SKILL.md .agents/skills/review-listener-and-observability/SKILL.md .agents/skills/offload-backends-and-dataplane/SKILL.md`
- `bb design check .agents/skills/listener-and-observability/SKILL.md .agents/skills/review-listener-and-observability/SKILL.md .agents/skills/offload-backends-and-dataplane/SKILL.md`

## Acceptance Criteria

- [ ] Maps to R14: All three domain `SKILL.md` files reflect native `Vertebra`, `GOE_QUEUE_*`, `SyncObjectStore`, `SyncDuckDBClient`, `SyncBigQueryClient`, and `retired-sdk-boundary`.
- [ ] `bb docs audit` and `bb design check` exit `0`.

[^listener-app]: `src/goe/listener/app.py::create_app` — Native `Vertebra` Listener application factory.
[^duckdb-engine]: `src/goe/offload/transport/duckdb/engine.py::DuckDBEngine` — DuckDB 2.0 session and secret engine.
