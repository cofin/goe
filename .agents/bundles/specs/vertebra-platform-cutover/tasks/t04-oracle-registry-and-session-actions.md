---
type: Task
id: "vertebra-platform-cutover:t04"
chapter_id: null
title: "Default OracleDatabaseRegistry to Vertebra TTC"
description: "Default OracleDatabaseRegistry sync and async pools to
  vertebra.extensions.sqlspec.adapters.oracle with thick/proxy oracledb fallback
  and explicit adm_session(action=...) arguments."
worksheet_format: compact
status: stable
state: completed
priority: P1
verification_strategy: behavior_tdd
depends_on:
  - "vertebra-platform-cutover:t02"
read_set:
  - "src/goe/persistence/registry.py:1-357"
  - "src/goe/offload/oracle/oracle_frontend_api.py:605-625"
  - "src/goe/offload/oracle/oracle_offload_source_table.py:750-780"
  - "tests/unit/persistence/test_registry.py:1-160"
files:
  - src/goe/persistence/registry.py
  - src/goe/offload/oracle/oracle_frontend_api.py
  - src/goe/offload/oracle/oracle_offload_source_table.py
tests:
  - tests/unit/persistence/test_registry.py
  - tests/unit/offload/oracle/test_oracle_frontend_api.py
  - tests/unit/offload/oracle/test_oracle_source_table.py
estimated_loc: 185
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
  - id: oracle-fe
    resource: "repo:src/goe/offload/oracle/oracle_frontend_api.py::OracleFrontendApi"
    title: "Oracle Frontend API"
tags:
  - oracle
  - persistence
  - sqlspec
  - vertebra
---

# Default OracleDatabaseRegistry to Vertebra TTC

## Objective & Scope Boundary

Default `OracleDatabaseRegistry` (`_adm_config`, `_app_config`, and `adm_async_config`) to `vertebra.extensions.sqlspec.adapters.oracle` over pure-Rust TTC while keeping `sqlspec.adapters.oracledb` for `thick_mode=True` and `connect_proxy`. Add default `action: str = "adm"` to `adm_session` and `adm_async_session`, and pass explicit `action=` values at `oracle_frontend_api.py:615` and `oracle_offload_source_table.py:754,774`.[^oracle-registry][^oracle-fe]

## Bounded Read Manifest

- `src/goe/persistence/registry.py:1-357`
- `src/goe/offload/oracle/oracle_frontend_api.py:605-625`
- `src/goe/offload/oracle/oracle_offload_source_table.py:750-780`
- `tests/unit/persistence/test_registry.py:1-160`

## Contracts & Edge Cases

- Extend `OracleConnectionSettings` with `wallet_location: str | None = None` populated from `getattr(connection_options, "oracle_wallet_location", None)` in `from_options`.
- When `settings.thick_mode` is `False`, build `_adm_config`, `_app_config`, and `adm_async_config` using `vertebra.extensions.sqlspec.adapters.oracle` (`OracleSyncConfig`, `OracleAsyncConfig`, `OraclePoolParams`) supporting Wallet `.zip`/`ewallet.pem` (`wallet_location`), `TRACEFILE_IDENTIFIER` session init, `ADM_DRIVER_FEATURES` / `APP_DRIVER_FEATURES` (`fetch_lobs=False`), and piggybacked `connection.set_session_attrs(module=module, action=action, client_identifier=..., econtext_id=...)`.
- When `settings.thick_mode` is `True`, build sync pools with `sqlspec.adapters.oracledb.OracleSyncConfig`, keep `connect_proxy` on `oracledb.connect`, and raise `OracleRegistryError` if `adm_async_config` is requested under `thick_mode=True`.
- Change signatures to `def adm_session(self, *, action: str = "adm")` and `async def adm_async_session(self, *, action: str = "adm")`.
- Update `oracle_frontend_api.py:615` to `self._registry.adm_session(action="OracleFrontendApi")` and `oracle_offload_source_table.py:754,774` to `reg.adm_session(action="arrow_sample_probe")` and `reg.adm_session(action="arrow_sample")`.

## Test Matrix

| Case | Input | Expected Output / Error |
| --- | --- | --- |
| Default TTC pool selection | `OracleConnectionSettings(dsn="host/svc", transport_dsn="host/svc", thick_mode=False)` | Instantiates `vertebra.extensions.sqlspec.adapters.oracle` `OracleSyncConfig` and `OracleAsyncConfig` |
| Wallet async support on TTC | `use_wallet=True, wallet_location="/etc/wallet", thick_mode=False` | `adm_async_config` succeeds using Vertebra TTC wallet configuration |
| Thick-mode fallback and async refusal | `thick_mode=True` | Sync configs use `sqlspec.adapters.oracledb`; `adm_async_config` raises `OracleRegistryError` |
| Session action defaults and callers | `adm_session()` with no args and `OracleFrontendApi._with_driver` / Arrow numeric sampling | Propagates `action="adm"` by default and explicit `action` labels from callers |

## Verification

- `GOOGLE_API_USE_CLIENT_CERTIFICATE=false uv run pytest tests/unit/persistence/test_registry.py tests/unit/offload/oracle/test_oracle_frontend_api.py tests/unit/offload/oracle/test_oracle_source_table.py -q --tb=short`
- `uv run ruff check src/goe/persistence/registry.py src/goe/offload/oracle/oracle_frontend_api.py src/goe/offload/oracle/oracle_offload_source_table.py`
- `uv run mypy src/goe/persistence/registry.py src/goe/offload/oracle/oracle_frontend_api.py src/goe/offload/oracle/oracle_offload_source_table.py`

## Acceptance Criteria

- [ ] Maps to R4: `OracleDatabaseRegistry` defaults to `vertebra.extensions.sqlspec.adapters.oracle` and falls back to `sqlspec.adapters.oracledb` for `thick_mode=True` and `connect_proxy`.
- [ ] `adm_session` and `adm_async_session` default `action="adm"`, and `oracle_frontend_api.py` plus `oracle_offload_source_table.py` pass explicit `action=` values.
- [ ] Persistence and Oracle frontend unit tests, `ruff`, and `mypy` exit `0`.

[^oracle-registry]: `src/goe/persistence/registry.py::OracleDatabaseRegistry` — Pooled Oracle connection registry for admin, transport, and async Listener sessions.
[^oracle-fe]: `src/goe/offload/oracle/oracle_frontend_api.py::OracleFrontendApi` — Oracle frontend catalog and DDL execution facade.
