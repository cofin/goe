---
type: Guide
title: Developer Workflow & Commands
description: Verified build, fast chapter check, unit and integration test suites, static checks, OKF v0.3 validation, and Flow task continuity rules for GOE.
status: stable
tags:
  - workflow
  - commands
  - verification
  - flow
generated:
  by: flow/0.40.0
  at: "2026-12-31T21:00:00Z"
verified:
  - by: agent:flow-setup
    at: "2026-12-31T21:00:00Z"
    commit: f8cc78a
sources:
  - id: makefile
    resource: repo:Makefile::lint
    title: Repository Makefile Targets
  - id: verify-arch
    resource: repo:tools/verify_architecture.py::scan_paths
    title: AST Architecture Verification Script
  - id: cli-main
    resource: repo:src/goe/cli/main.py::cli
    title: Unified GOE Rich-Click CLI Entrypoint
---

# Developer Workflow & Commands

<!-- truth: start -->
- Virtual environment bootstrap (primary checkout only): `make install` (or `make setup-env` to configure `uv.toml`). In linked `git worktree` checkouts, reuse the symlinked `.venv` via `uv run --no-sync`.[^makefile]
- Packages and lockfile are managed via `uv` with `pyproject.toml` (`[dependency-groups]`, `uv_build`) and `uv.lock`.
- Always export `GOOGLE_API_USE_CLIENT_CERTIFICATE=false` before running `pytest` (`make test-unit` exports it automatically).
- Fast chapter check (`< 60s`, run once per task group): `make lint` (`ruff check .`, `mypy src/goe`, `tools/verify_architecture.py`) plus focused `GOOGLE_API_USE_CLIENT_CERTIFICATE=false uv run --no-sync pytest <target_tests> -q`.[^verify-arch]
- Full release check (run at `/flow finish` or CI): `make lint && make test-unit` and base CI verification (`UV_PROJECT_ENVIRONMENT=/tmp/ci-venv uv sync --python .venv/bin/python --dev --locked --offline && UV_PROJECT_ENVIRONMENT=/tmp/ci-venv GOOGLE_API_USE_CLIENT_CERTIFICATE=false uv run --no-sync pytest tests/unit -q`).
- Packaging builds: `make build` (wheel and sdist in `dist/`), `make build-wheel` (pure wheel), `make build-onefile` (standalone `scie-jump` binary via `tools/build_scie.py`), and `make spark-listener` (Spark listener JARs).[^makefile]
- Bundle validation: `flow okf validate`, `flow catalog lint`, and `flow setup audit`.
- Operational CLI: `goe connect`, `goe offload -t <owner.table> -x`, `goe listener start`, `goe listener worker`, and `goe listener mcp {stdio,bridge,inspect}`.[^cli-main]
- Specifications (`specs/<flow_id>/spec.md`), chapter specs (`chapters/<ch_id>/spec.md`), and task worksheets (`tasks/<id>-<slug>.md`) are the sole authority for Flow state and commits. Edit worktree `.agents/` when `ignore_policy` is `shared` and the primary checkout's `.agents/` when `local-only`.
- Never mark chapters or tasks `deferred` or `skipped` without `deferred_by: user`, never mutate Git tags, and never push or open PRs without explicit user instruction.
<!-- truth: end -->

## Verification Checks

Prefer verified repository Makefile targets and `uv run --no-sync` commands:

```bash
# bootstrap (primary checkout only; symlinked automatically in worktrees)
make setup-env
make install
make upgrade

# fast chapter check (< 60s — run once per chapter group)
make lint && GOOGLE_API_USE_CLIENT_CERTIFICATE=false uv run --no-sync pytest tests/unit/offload/test_column_metadata.py -q

# scoped module check (cross-module interface changes only)
GOOGLE_API_USE_CLIENT_CERTIFICATE=false uv run --no-sync pytest tests/unit/offload/ -q

# full release check (run once at /flow finish or CI)
make lint
make test-unit

# parallel integration tests (requires active Oracle & GCP credentials)
export GOOGLE_API_USE_CLIENT_CERTIFICATE=false GOE_TEST_USER_PASS="<db_password>" GOOGLE_CLOUD_PROJECT="<gcp_project_id>"
make test-integration
make test-integration-oracle
make test-integration-gcp

# formatting, linting, strict typechecking & architecture boundary verification
make format
make lint
uv run --no-sync python tools/verify_architecture.py

# OKF v0.3 bundle validation and setup audit
flow okf validate
flow catalog lint
flow setup audit

# distribution, standalone scie-jump executable & Spark listener builds
make build
make build-wheel
make build-onefile
make spark-listener

# pre-flight & operational CLI checks
uv run --no-sync goe connect
uv run --no-sync goe offload -t SH.SALES -x
uv run --no-sync goe validate -t SH.SALES --verify-row-count aggregate
```

## Direct Markdown Continuity and Chapter Loop

1. Resolve `.agents/setup-state.json` (or linked main-worktree `.agents/` when `local-only`), read `.agents/bundles/index.md`, and load only the active chapter's `spec.md` and `tasks/*.md`.
2. Run preflight (`chapter_dependencies_closed_and_reviewed`, `chapter_planning_status_complete`, `dependencies_closed`, `worksheet_complete`, `verification_strategy_declared`, `plan_identity_matches`, `target_symbols_exist`).
3. Implement the chapter's tasks in grouped passes (`<= 4` tasks per worker) or parallel steps on separate files, placing unit tests in the canonical `tests/unit/` module for the code under test.
4. Run the **Fast Chapter Check** (`exit 0`), commit owned code and test paths first to capture `<CODE_SHA>`, then record `<CODE_SHA>` and present-tense Markdown and OKF updates in the sync commit before independent review.
5. Run `/flow learn` at any time to sync drift, capture discoveries, and update `.agents/bundles/knowledge/**`, `.agents/skills/`, and `.agents/agents/`.

## Verification Strategies

| Strategy | Select For | Required Evidence |
| :--- | :--- | :--- |
| `behavior_tdd` | New observable behavior | Focused test fails because behavior is absent (`Red`); minimal implementation makes it pass (`Green`). |
| `regression_tdd` | Defect correction | Focused test reproduces the defect (`Red`); narrow fix makes it pass (`Green`). |
| `characterization` | Behavior-preserving refactor or deletion | Focused baseline passes before and unchanged behavior passes after. |
| `static_validation` | Config, typing, or AST boundary check | Native parser, `ruff`, `mypy src/goe`, and `tools/verify_architecture.py` pass; isolated violation proves check failure when adding a rule. |
| `documentation_validation` | Docs, OKF chapters, skills, or links | `flow okf validate`, `flow catalog lint`, and `flow setup audit` pass with zero broken links. |
| `integration_acceptance` | Multi-component contract composition | End-to-end scenario plus negative/refusal path tests pass. |

## Knowledge & Archive Lifecycle

1. **Capture**: Record mid-task discoveries in `## Notes & Discoveries` and flow-level insights in `.agents/bundles/specs/<flow_id>/learnings.md`.
2. **Update Knowledge**: On `/flow learn` or `/flow archive`, promote durable truths into `.agents/bundles/knowledge/**/*.md` and update `.agents/skills/` and `.agents/agents/`.
3. **Archive**: Record the summary in `.agents/bundles/log.md` and `.agents/bundles/specs/index.md`, then delete the completed spec directory from `.agents/bundles/specs/`.

[^makefile]: `Makefile::lint` — Repository build, test, format, and lint orchestration targets.
[^verify-arch]: `tools/verify_architecture.py::scan_paths` — AST and token boundary checker enforcing all 7 GOE architectural invariants.
[^cli-main]: `src/goe/cli/main.py::cli` — Root `goe` Click group and lazy command loader.
