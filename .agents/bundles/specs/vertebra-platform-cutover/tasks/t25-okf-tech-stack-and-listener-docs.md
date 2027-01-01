---
type: Task
id: "vertebra-platform-cutover:t25"
chapter_id: null
title: "Sync OKF Tech Stack and Listener Docs"
description: "Update tech-stack.md, listener/rest-api.md, and
  listener/worker-and-redis.md to document native Vertebra, AgentPlugin MCP
  2026-07-28, shm:// AsyncCacheStore, GOE_QUEUE_*, uv_build, and scie-jump."
worksheet_format: compact
status: stable
state: completed
priority: P2
verification_strategy: documentation_validation
depends_on:
  - "vertebra-platform-cutover:t21"
  - "vertebra-platform-cutover:t23"
read_set:
  - ".agents/bundles/product/tech-stack.md:1-68"
  - ".agents/bundles/knowledge/listener/rest-api.md:1-105"
  - ".agents/bundles/knowledge/listener/worker-and-redis.md:1-120"
files:
  - .agents/bundles/product/tech-stack.md
  - .agents/bundles/knowledge/listener/rest-api.md
  - .agents/bundles/knowledge/listener/worker-and-redis.md
tests: []
estimated_loc: 165
plan_revision: 1
plan_commit: "930a484"
state_revision: 1
claimed_by: null
claimed_at: null
commit: null
created_at: "2026-12-02T18:25:00Z"
updated_at: "2026-12-02T18:25:00Z"
sources:
  - id: pyproject
    resource: "repo:pyproject.toml::project"
    title: "GOE Build System and Dependency Manifest"
  - id: listener-app
    resource: "repo:src/goe/listener/app.py::create_app"
    title: "GOE Listener Application Factory"
  - id: listener-store
    resource: "repo:src/goe/listener/jobs/store.py::create_job_store"
    title: "Oracle Durable Job Queue Store"
tags:
  - docs
  - okf
  - listener
  - vertebra
---

# Sync OKF Tech Stack and Listener Docs

## Objective & Scope Boundary

Update `.agents/bundles/product/tech-stack.md`, `.agents/bundles/knowledge/listener/rest-api.md`, and `.agents/bundles/knowledge/listener/worker-and-redis.md` in present tense to reflect `uv_build`, `vertebra-core>=0.8.0`, `sqlspec>=0.74.2`, native `Vertebra` `create_app`, `AgentPlugin` MCP `2026-07-28` (`CacheMCPTaskStore` on `shm://goe-mcp-tasks`), `AsyncCacheStore` (`shm://goe-listener-cache`), `GOE_QUEUE_*` schema, and `tools/build_scie.py`.[^pyproject][^listener-app][^listener-store]

## Bounded Read Manifest

- `.agents/bundles/product/tech-stack.md:1-68`
- `.agents/bundles/knowledge/listener/rest-api.md:1-105`
- `.agents/bundles/knowledge/listener/worker-and-redis.md:1-120`

## Contracts & Edge Cases

- Remove stale references to `hatchling`, `Litestar`, `litestar-security`, `litestar-autowire`, `litestar-mcp`, `httpx2`, `vertebra_gate.py`, `goe.listener.asgi`, `GOE_LISTENER_JOBS`, `OrderedDict` `ListenerCache`, `mssql-python`, `pyodbc`, `boto3`, `google-cloud-storage`, `azure-storage-blob`, and `bundle_python.py`.
- Update `sources:` and `[^id]:` footnotes in `listener/rest-api.md` and `listener/worker-and-redis.md` so every cited file (`src/goe/listener/runtime.py`, `src/goe/listener/app.py`, `src/goe/listener/mcp.py`, `src/goe/listener/jobs/store.py`) exists on disk after `t21`.
- Keep every `<!-- truth: start --> ... <!-- truth: end -->` block within 40 lines, zero standalone `---` body rules, and `tags:` free of lifecycle words.

## Test Matrix

| Case | Input | Expected Output / Error |
| --- | --- | --- |
| OKF frontmatter, truth blocks, and source links | `bb docs audit .agents/bundles/product/tech-stack.md .agents/bundles/knowledge/listener/rest-api.md .agents/bundles/knowledge/listener/worker-and-redis.md` | Zero errors across all three OKF Markdown files |
| Prose and vocabulary check | `bb design check .agents/bundles/product/tech-stack.md .agents/bundles/knowledge/listener/rest-api.md .agents/bundles/knowledge/listener/worker-and-redis.md` | Exits `0` |

## Verification

- `bb docs audit .agents/bundles/product/tech-stack.md .agents/bundles/knowledge/listener/rest-api.md .agents/bundles/knowledge/listener/worker-and-redis.md`
- `bb design check .agents/bundles/product/tech-stack.md .agents/bundles/knowledge/listener/rest-api.md .agents/bundles/knowledge/listener/worker-and-redis.md`

## Acceptance Criteria

- [ ] Maps to R14: `tech-stack.md`, `listener/rest-api.md`, and `listener/worker-and-redis.md` reflect the Vertebra platform architecture in present tense.
- [ ] `bb docs audit` and `bb design check` exit `0`.

[^pyproject]: `pyproject.toml::project` — Build backend, runtime dependencies, and optional extras.
[^listener-app]: `src/goe/listener/app.py::create_app` — Native `Vertebra` Listener application factory.
[^listener-store]: `src/goe/listener/jobs/store.py::create_job_store` — `GOE_QUEUE_*` Oracle queue store factory.
