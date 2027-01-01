---
type: Task
id: "vertebra-platform-cutover:t31"
chapter_id: null
title: "Sync SQLSpec Skill and Listener Checklists"
description: "Update sqlspec-and-sql-ast/SKILL.md,
  listener-and-observability/references/patterns-and-seams.md, and
  review-listener-and-observability/references/checklist.md for Vertebra Oracle
  TTC, PL/SQL UDTs, MSSQL TDS, and native Listener checks."
worksheet_format: compact
status: stable
state: completed
priority: P2
verification_strategy: documentation_validation
depends_on:
  - "vertebra-platform-cutover:t25"
  - "vertebra-platform-cutover:t27"
read_set:
  - ".agents/skills/sqlspec-and-sql-ast/SKILL.md:1-50"
  - ".agents/skills/listener-and-observability/references/patterns-and-seams.md\
    :1-90"
  - ".agents/skills/review-listener-and-observability/references/checklist.md:1\
    -90"
files:
  - .agents/skills/sqlspec-and-sql-ast/SKILL.md
  - .agents/skills/listener-and-observability/references/patterns-and-seams.md
  - .agents/skills/review-listener-and-observability/references/checklist.md
tests: []
estimated_loc: 135
plan_revision: 1
plan_commit: "930a484"
state_revision: 1
claimed_by: null
claimed_at: null
commit: f7726ae
created_at: "2026-12-02T18:25:00Z"
updated_at: "2026-12-02T18:25:00Z"
sources:
  - id: oracle-registry
    resource: "repo:src/goe/persistence/registry.py::OracleDatabaseRegistry"
    title: "Pooled SQLSpec Oracle Database Registry"
  - id: mssql-fe
    resource: "repo:src/goe/offload/microsoft/mssql_frontend_api.py::MSSQLFrontendApi"
    title: "Microsoft SQL Server Frontend API"
tags:
  - skills
  - sqlspec
  - review
  - vertebra
---

# Sync SQLSpec Skill and Listener Checklists

## Objective & Scope Boundary

Update `.agents/skills/sqlspec-and-sql-ast/SKILL.md`, `.agents/skills/listener-and-observability/references/patterns-and-seams.md`, and `.agents/skills/review-listener-and-observability/references/checklist.md` to match Vertebra pure-Rust Oracle TTC + PL/SQL UDT blocks, pure-Rust `MSSQLSyncConfig`, updated `oracledb-boundary` + `retired-sdk-boundary`, and native `Vertebra` / `GOE_QUEUE_*` review invariants.[^oracle-registry][^mssql-fe]

## Bounded Read Manifest

- `.agents/skills/sqlspec-and-sql-ast/SKILL.md:1-50`
- `.agents/skills/listener-and-observability/references/patterns-and-seams.md:1-90`
- `.agents/skills/review-listener-and-observability/references/checklist.md:1-90`

## Contracts & Edge Cases

- Update `sqlspec-and-sql-ast/SKILL.md` to replace `MssqlPythonConfig` with `MSSQLSyncConfig` and document `OracleDatabaseRegistry` defaulting to `vertebra.extensions.sqlspec.adapters.oracle` (`oracledb` fallback for `thick_mode=True` and `connect_proxy`). Document PL/SQL UDT blocks in `OracleRepositoryService`, `retired-sdk-boundary`, and `oracledb-boundary` governing `oracledb` and `vertebra._oracle` (including `arrow_extractor.py`).
- Update `listener-and-observability/references/patterns-and-seams.md` and `review-listener-and-observability/references/checklist.md` to replace `Litestar`, `litestar-mcp`, `vertebra_gate.py`, and `GOE_LISTENER_JOBS` with native `Vertebra`, `AgentPlugin`, `runtime.py`, `GOE_QUEUE_*`, `release_job` on `SIGTERM` drain, and zero per-HTTP-worker background tasks.

## Test Matrix

| Case | Input | Expected Output / Error |
| --- | --- | --- |
| Skill and reference validation | `bb docs audit .agents/skills/sqlspec-and-sql-ast/SKILL.md .agents/skills/listener-and-observability/references/patterns-and-seams.md .agents/skills/review-listener-and-observability/references/checklist.md` | Zero errors across `sqlspec-and-sql-ast/SKILL.md` and Listener skill reference files |
| Prose lint | `bb design check .agents/skills/sqlspec-and-sql-ast/SKILL.md .agents/skills/listener-and-observability/references/patterns-and-seams.md .agents/skills/review-listener-and-observability/references/checklist.md` | Exits `0` |

## Verification

- `bb docs audit .agents/skills/sqlspec-and-sql-ast/SKILL.md .agents/skills/listener-and-observability/references/patterns-and-seams.md .agents/skills/review-listener-and-observability/references/checklist.md`
- `bb design check .agents/skills/sqlspec-and-sql-ast/SKILL.md .agents/skills/listener-and-observability/references/patterns-and-seams.md .agents/skills/review-listener-and-observability/references/checklist.md`

## Acceptance Criteria

- [ ] Maps to R14: `sqlspec-and-sql-ast/SKILL.md` and Listener skill reference checklists reflect Vertebra TTC/TDS drivers, `GOE_QUEUE_*`, and native `Vertebra` Listener invariants.
- [ ] `bb docs audit` and `bb design check` exit `0`.

[^oracle-registry]: `src/goe/persistence/registry.py::OracleDatabaseRegistry` — Pooled Oracle database registry.
[^mssql-fe]: `src/goe/offload/microsoft/mssql_frontend_api.py::MSSQLFrontendApi` — SQL Server frontend adapter on Vertebra TDS.
