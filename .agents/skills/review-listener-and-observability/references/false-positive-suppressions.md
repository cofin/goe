# False-Positive Suppressions: Native Vertebra Listener, Durable Jobs, MCP & OpenTelemetry (`FP-LST`)

## `FP-LST-01`: DO NOT FLAG `_LAZY_IMPORTS` for `SyncHttpClient` and `vertebra.agent` in `src/goe/cli/commands/listener.py`

- **Directive**: DO NOT FLAG `bind_lazy_imports(__name__, _LAZY_IMPORTS)` in `src/goe/cli/commands/listener.py` for `SyncHttpClient`, `AgentPlugin`, and `run_stdio_server`.
- **Rationale**: Deferring Vertebra listener and HTTP client imports via `_LAZY_IMPORTS` keeps `goe --help` fast while honoring `@patch("goe.cli.commands.listener.<symbol>")` in unit tests.

## `FP-LST-02`: DO NOT FLAG direct HTTP REST `POST /api/orchestration/*` endpoints for omitting `ConfirmationGate` tokens

- **Directive**: DO NOT FLAG direct HTTP REST `POST /api/orchestration/*` endpoints for omitting `ConfirmationGate` tokens.
- **Rationale**: `ConfirmationGate` (`MCPInputRequired` + `confirmation_token`) is intentionally scoped to MCP tool invocations inside an active `AgentContext` to guard AI agent mutations; direct REST API callers authenticate with `x-goe-console-key` or `Authorization: Bearer` without interactive MRTR challenges.

## `FP-LST-03`: DO NOT FLAG ephemeral HMAC secret generation in `ConfirmationGate` when `OFFLOAD_LISTENER_SHARED_TOKEN` is unset

- **Directive**: DO NOT FLAG ephemeral HMAC secret generation in `ConfirmationGate` when `OFFLOAD_LISTENER_SHARED_TOKEN` is unset.
- **Rationale**: In local unauthenticated mode (`OFFLOAD_LISTENER_SHARED_TOKEN` unset), `ConfirmationGate` generates a per-process `secrets.token_hex(32)` signing key so MCP confirmation tokens still cryptographically bind the tool name and canonical arguments.

## `FP-LST-04`: DO NOT FLAG `GOEOracleQueueStore` using `cursor.fetchmany(limit)` after `SELECT ... FOR UPDATE SKIP LOCKED`

- **Directive**: DO NOT FLAG `GOEOracleQueueStore` using `cursor.fetchmany(limit)` after `SELECT ... FOR UPDATE SKIP LOCKED`.
- **Rationale**: Oracle does not allow combining `FETCH FIRST :limit ROWS ONLY` with `FOR UPDATE SKIP LOCKED` in all supported versions; bounding row fetches via `cursor.fetchmany(limit)` on the open cursor is the required Oracle pattern.
