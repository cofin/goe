---
type: Task
id: "vertebra-platform-cutover:t18"
chapter_id: null
title: "Configure AgentPlugin MCP, Resources, and Prompts"
description: "Migrate GOEResourcesController, GOEPromptController, and mcp.py
  onto vertebra.agent (AgentPlugin, MCPConfig, CacheMCPTaskStore on
  shm://goe-mcp-tasks, FilesystemSkillSource, and
  MRTRManager/ConfirmationGate)."
worksheet_format: compact
status: stable
state: completed
priority: P1
verification_strategy: behavior_tdd
depends_on:
  - "vertebra-platform-cutover:t16"
  - "vertebra-platform-cutover:t17"
read_set:
  - "src/goe/listener/controllers/resources.py:1-120"
  - "src/goe/listener/controllers/prompts.py:1-127"
  - "src/goe/listener/mcp.py:1-291"
  - "tests/unit/listener/test_mcp.py:1-180"
files:
  - src/goe/listener/controllers/resources.py
  - src/goe/listener/controllers/prompts.py
  - src/goe/listener/mcp.py
tests:
  - tests/unit/listener/test_mcp.py
estimated_loc: 235
plan_revision: 1
plan_commit: "930a484"
state_revision: 1
claimed_by: null
claimed_at: null
commit: f7726ae
created_at: "2026-12-02T18:25:00Z"
updated_at: "2026-12-02T18:25:00Z"
sources:
  - id: mcp-cfg
    resource: "repo:src/goe/listener/mcp.py::ConfirmationGate"
    title: "Listener MCP Configuration and Confirmation Gate"
  - id: res-ctrl
    resource: "repo:src/goe/listener/controllers/resources.py::GOEResourcesController"
    title: "goe:// Static and Templated MCP Resources Controller"
  - id: prm-ctrl
    resource: "repo:src/goe/listener/controllers/prompts.py::GOEPromptController"
    title: "Guided DBA Workflow MCP Prompts Controller"
tags:
  - listener
  - mcp
  - agent-plugin
  - vertebra
---

# Configure AgentPlugin MCP, Resources, and Prompts

## Objective & Scope Boundary

Migrate `GOEResourcesController`, `GOEPromptController`, and `src/goe/listener/mcp.py` from `litestar` and `litestar_mcp` onto `vertebra` and `vertebra.agent` (`AgentPlugin`, `AgentPluginConfig`, `MCPConfig`, `MCPTaskConfig`, `CacheMCPTaskStore`, `MCPSkillsConfig`, `FilesystemSkillSource`, `MRTRManager`, `@mcp_resource`, `PromptController`, and `@mcp_prompt`).[^mcp-cfg][^res-ctrl][^prm-ctrl]

## Bounded Read Manifest

- `src/goe/listener/controllers/resources.py:1-120`
- `src/goe/listener/controllers/prompts.py:1-127`
- `src/goe/listener/mcp.py:1-291`
- `tests/unit/listener/test_mcp.py:1-180`

## Contracts & Edge Cases

- Migrate `GOEResourcesController` (`src/goe/listener/controllers/resources.py`) to `vertebra` `Controller`, `get`, `FromPath`, `NamedDependency`, and `vertebra.agent.mcp.mcp_resource` (`include_in_schema = False`), preserving all static and RFC 6570 templated `goe://` URIs.
- Migrate `GOEPromptController` (`src/goe/listener/controllers/prompts.py`) to `vertebra.agent.mcp` `PromptController` and `@mcp_prompt` (`plan_table_offload`, `diagnose_failed_execution`, `reconcile_schema_drift`, `audit_schema_readiness`).
- In `src/goe/listener/mcp.py`, build `CacheMCPTaskStore` over `AsyncCacheStore` (`settings.mcp_task_cache_url`, defaulting to `"shm://goe-mcp-tasks"` with `memory://` fallback when POSIX SHM is unavailable) and expose `build_mcp_task_store`, `build_mcp_config`, and `build_agent_plugin`.
- Configure `AgentPluginConfig` with `MCPConfig(server_name="goe-listener", path="/mcp", expose_well_known=True, instructions=_SERVER_INSTRUCTIONS, tasks=MCPTaskConfig(enabled=True, store=CacheMCPTaskStore(mcp_task_cache), ttl_seconds=cfg.mcp_task_ttl_seconds), skills=MCPSkillsConfig(sources=[FilesystemSkillSource(SKILLS_DIR)]) if cfg.mcp_skills_enabled else None, before_tool_call=before_mcp_tool_call, after_tool_call=after_mcp_tool_call)`, plus `ListenerIdentitySource` and `ConfirmationGate` / `MRTRManager` caller-scoped confirmation continuations.

## Test Matrix

| Case | Input | Expected Output / Error |
| --- | --- | --- |
| `MCPConfig` & `/.well-known/mcp.json` | `build_agent_plugin` mounted on `Vertebra` test app | `server_name == "goe-listener"`, `path == "/mcp"`, `expose_well_known == True`, and `2026-07-28` discovery response |
| `CacheMCPTaskStore` continuity | Async MCP `tools/call` creating a task on instance A, polled via `tasks/get` on instance B sharing `AsyncCacheStore` | Returns matching task state and result across instances |
| Skills, prompts, and `goe://` resources | `resources/list`, `resources/templates/list`, `prompts/list`, and `skill://goe-*/SKILL.md` reads | Lists all static/templated `goe://` URIs, four DBA prompts, and packaged skills |
| `ConfirmationGate` + `MRTRManager` | Mutating tool call without token, with mismatched caller continuation, and with valid signed `confirmation_token` | Challenges unconfirmed call, rejects cross-caller/tampered token, and authorizes valid confirmation |

## Verification

- `GOOGLE_API_USE_CLIENT_CERTIFICATE=false uv run pytest tests/unit/listener/test_mcp.py -q --tb=short`
- `uv run ruff check src/goe/listener/controllers/resources.py src/goe/listener/controllers/prompts.py src/goe/listener/mcp.py tests/unit/listener/test_mcp.py`
- `uv run mypy src/goe/listener/controllers/resources.py src/goe/listener/controllers/prompts.py src/goe/listener/mcp.py`

## Acceptance Criteria

- [ ] Maps to R12: `resources.py`, `prompts.py`, and `mcp.py` contain zero `litestar*` imports and configure `AgentPlugin`, `CacheMCPTaskStore`, `FilesystemSkillSource`, and `MRTRManager` / `ConfirmationGate`.
- [ ] `tests/unit/listener/test_mcp.py`, `ruff`, and strict `mypy` exit `0`.

[^mcp-cfg]: `src/goe/listener/mcp.py::ConfirmationGate` — Listener MCP configuration, task store, and confirmation challenge manager.
[^res-ctrl]: `src/goe/listener/controllers/resources.py::GOEResourcesController` — Static and templated `goe://` MCP resource endpoints.
[^prm-ctrl]: `src/goe/listener/controllers/prompts.py::GOEPromptController` — Guided DBA workflow MCP prompts.
