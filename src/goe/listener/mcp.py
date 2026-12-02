# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Native Vertebra AgentPlugin MCP 2026-07-28 configuration, CacheMCPTaskStore, and ConfirmationGate."""

from __future__ import annotations

import hashlib
import hmac
import importlib
import importlib.resources
import inspect
import logging
import os
import secrets
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import msgspec
from vertebra import DIContext, Route, Vertebra
from vertebra.agent import (
    AgentContext,
    AgentPlugin,
    AgentPluginConfig,
    AgentRuntime,
    AgentTelemetryRecorder,
    ToolSpec,
    current_agent_context,
)
from vertebra.agent import ConfirmationGate as VertebraConfirmationGate
from vertebra.agent.core.schema import SchemaBuilder
from vertebra.agent.mcp import (
    FilesystemSkillSource,
    MCPConfig,
    MCPInputRequest,
    MCPInputRequired,
    MCPSkillsConfig,
    MCPStepContinuation,
    MCPTaskConfig,
    MRTRManager,
    PromptController,
    SkillController,
)
from vertebra.agent.mcp.mrtr import CONTINUATION_CONTEXT_KEY
from vertebra.agent.mcp.routes import MCPHttpHandler
from vertebra.agent.mcp.task_binding import TasksBinding
from vertebra.agent.mcp.tasks import CacheMCPTaskStore
from vertebra.cache import AsyncCacheStore
from vertebra.framework.di import inspect_callable_bindings

from goe.listener.config import ListenerSettings
from goe.listener.config import settings as default_settings
from goe.listener.schemas import ConfirmationChallenge, OffloadOptions
from goe.listener.security import ListenerIdentitySource
from goe.listener.telemetry import after_mcp_tool_call, before_mcp_tool_call
from goe.observability.runtime import get_observability_runtime
from goe.orchestration.execution_id import ExecutionId
from goe.serializers import encode_json, encode_json_bytes
from goe.util import goe_version

if TYPE_CHECKING:
    from vertebra.agent.core.identity import IdentitySource

__all__ = (
    "CONFIRMATION_HEADER",
    "DESTRUCTIVE_TOOL_ANNOTATIONS",
    "IDEMPOTENT_MUTATION_ANNOTATIONS",
    "READ_ONLY_TOOL_ANNOTATIONS",
    "SKILLS_DIR",
    "ConfirmationChallenge",
    "ConfirmationGate",
    "GOEAgentPlugin",
    "build_agent_plugin",
    "build_mcp_config",
    "build_mcp_task_store",
)

logger = logging.getLogger(__name__)

CONFIRMATION_HEADER = "x-goe-mcp-confirmation-token"
_EPHEMERAL_CONFIRMATION_SECRET = secrets.token_hex(32)
SKILLS_DIR = Path(str(importlib.resources.files("goe.listener").joinpath("skills")))
_DEFAULT_MCP_TASK_CACHE_URL = "shm://goe-mcp-tasks"
_MCP_TASK_KEY_PREFIX = "goe:mcp:task:"
_SHM_CHUNK_HEADER_PREFIX = b"\x00GOEMCPCHUNK:"
_SHM_CHUNK_BYTES = 768

READ_ONLY_TOOL_ANNOTATIONS: dict[str, Any] = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}

DESTRUCTIVE_TOOL_ANNOTATIONS: dict[str, Any] = {
    "readOnlyHint": False,
    "destructiveHint": True,
    "idempotentHint": False,
    "openWorldHint": False,
}

IDEMPOTENT_MUTATION_ANNOTATIONS: dict[str, Any] = {
    "readOnlyHint": False,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}

_SERVER_INSTRUCTIONS = (
    "Gluent Offload Engine (GOE) Listener MCP Server. "
    "Always inspect connectivity (check_connectivity), schema/table metadata "
    "(get_table_offload_status, get_table_offload_metadata), and preview plans "
    "(preview_offload_plan or preview_schema_drift) before invoking mutating tools "
    "(execute_offload or apply_schema_sync). Mutating tools require either interactive "
    "MRTR confirmation or the signed confirmation_token issued by the matching preview tool."
)


class ConfirmationGate(VertebraConfirmationGate):
    """Unified Vertebra ticket, HMAC-SHA256, and MRTR confirmation gate for mutating MCP tool calls."""

    def __init__(
        self,
        active_settings: ListenerSettings | None = None,
        *,
        secret: str | None = None,
        ttl_seconds: int | None = None,
        max_tickets: int = 10_000,
    ) -> None:
        """Initialize the confirmation gate with shared-token or ephemeral HMAC secret and ticket TTL."""
        cfg = active_settings if active_settings is not None else default_settings
        resolved_ttl = max(30, ttl_seconds if ttl_seconds is not None else cfg.confirmation_ttl_seconds)
        super().__init__(ttl_seconds=float(resolved_ttl), max_tickets=max_tickets)
        raw_secret = _resolve_confirmation_secret(cfg, secret)
        self._secret_bytes = raw_secret.encode("utf-8")
        self._ttl_seconds = resolved_ttl

    def issue_challenge(
        self,
        *,
        tool_name: str,
        owner_table: str,
        payload: Mapping[str, Any],
        now_epoch: int | None = None,
        owner_id: str | None = None,
    ) -> ConfirmationChallenge:
        """Issue a signed time-bounded ConfirmationChallenge bound to tool_name, owner_table, and payload."""
        issued_at = int(time.time()) if now_epoch is None else now_epoch
        expires_at = issued_at + self._ttl_seconds
        normalized_table = owner_table.strip().upper()
        signature = self._sign(
            tool_name=tool_name,
            owner_table=normalized_table,
            payload=payload,
            expires_at=expires_at,
            owner_id=owner_id,
        )
        token = f"{expires_at}.{signature}"
        return ConfirmationChallenge(
            tool_name=tool_name,
            owner_table=normalized_table,
            confirmation_token=token,
            expires_at_epoch=expires_at,
            expires_in_seconds=self._ttl_seconds,
            instructions=(
                f"Confirm execution of {tool_name} on {normalized_table} by supplying confirmation_token "
                f"(valid for {self._ttl_seconds}s) or responding with confirm=true to the MCP input challenge."
            ),
        )

    def verify_token(
        self,
        *,
        token: str,
        tool_name: str,
        owner_table: str,
        payload: Mapping[str, Any],
        now_epoch: int | None = None,
        owner_id: str | None = None,
    ) -> bool:
        """Verify that token is authentic and unexpired for the given tool call, payload, and optional owner."""
        if "." not in token:
            return False
        raw_expiry, provided_sig = token.split(".", 1)
        try:
            expires_at = int(raw_expiry)
        except ValueError:
            return False
        current_time = int(time.time()) if now_epoch is None else now_epoch
        if current_time >= expires_at:
            return False
        expected_sig = self._sign(
            tool_name=tool_name,
            owner_table=owner_table.strip().upper(),
            payload=payload,
            expires_at=expires_at,
            owner_id=owner_id,
        )
        return hmac.compare_digest(provided_sig, expected_sig)

    def consume_call_approval(
        self,
        token: str | None,
        *,
        tool_name: str,
        arguments: Mapping[str, Any],
        owner_id: str | None = None,
        scope: tuple[str, str, str] | None = None,
    ) -> bool:
        """Verify a Vertebra confirmation ticket or signed GOE HMAC confirmation_token for a mutating MCP call."""
        if super().consume_call_approval(
            token,
            tool_name=tool_name,
            arguments=arguments,
            owner_id=owner_id,
            scope=scope,
        ):
            return True

        extracted = _extract_hmac_verification_inputs(tool_name, arguments)
        if extracted is None:
            return False
        owner_table, payload, arg_token = extracted
        header_token = _header_confirmation_token(current_agent_context())
        candidates = [
            candidate.strip() for candidate in (token or "", arg_token or "", header_token or "") if candidate.strip()
        ]
        for candidate in candidates:
            if owner_id is not None and self.verify_token(
                token=candidate,
                tool_name=tool_name,
                owner_table=owner_table,
                payload=payload,
                owner_id=owner_id,
            ):
                return True
            if self.verify_token(
                token=candidate,
                tool_name=tool_name,
                owner_table=owner_table,
                payload=payload,
            ):
                return True
        return False

    def require_mcp_confirmation(
        self,
        *,
        tool_name: str,
        owner_table: str,
        payload: Mapping[str, Any],
        confirmation_token: str | None = None,
        now_epoch: int | None = None,
    ) -> MCPInputRequired | None:
        """Enforce MRTR elicitation or signed confirmation_token inside active MCP requests, bypassing REST calls."""
        ctx = current_agent_context()
        if ctx is None:
            return None

        normalized_table = owner_table.strip().upper()
        caller_owner = _context_owner_key(ctx)
        header_token = _header_confirmation_token(ctx)
        candidate = (confirmation_token or header_token or str(payload.get("confirmation_token") or "")).strip()
        rejection_reason: str | None = None
        if candidate:
            if self._verify_for_caller(
                token=candidate,
                tool_name=tool_name,
                owner_table=normalized_table,
                payload=payload,
                now_epoch=now_epoch,
                owner_id=caller_owner,
            ):
                return None
            rejection_reason = "Invalid, expired, or payload-mismatched confirmation_token."

        continuation = ctx.metadata.get(CONTINUATION_CONTEXT_KEY)
        if isinstance(continuation, MCPStepContinuation):
            state = continuation.state if isinstance(continuation.state, Mapping) else {}
            state_owner = state.get("owner_id")
            if state_owner is not None and state_owner != caller_owner:
                rejection_reason = "Continuation confirmation belongs to a different caller."
            else:
                confirm_resp = continuation.input_responses.get("confirm")
                if isinstance(confirm_resp, Mapping) and confirm_resp.get("action") == "accept":
                    content = confirm_resp.get("content")
                    if isinstance(content, Mapping):
                        provided_token = str(content.get("confirmation_token") or "").strip()
                        if provided_token and self._verify_for_caller(
                            token=provided_token,
                            tool_name=tool_name,
                            owner_table=normalized_table,
                            payload=payload,
                            now_epoch=now_epoch,
                            owner_id=caller_owner,
                        ):
                            return None
                        state_token = str(state.get("confirmation_token") or "").strip()
                        if (
                            content.get("confirm") is True
                            and state_token
                            and self._verify_for_caller(
                                token=state_token,
                                tool_name=tool_name,
                                owner_table=normalized_table,
                                payload=payload,
                                now_epoch=now_epoch,
                                owner_id=caller_owner,
                            )
                        ):
                            return None
                rejection_reason = "Invalid, declined, or expired MRTR confirmation binding."

        challenge = self.issue_challenge(
            tool_name=tool_name,
            owner_table=normalized_table,
            payload=payload,
            now_epoch=now_epoch,
            owner_id=caller_owner,
        )
        base_message = f"Confirm executing {tool_name} on {normalized_table}."
        message = f"{rejection_reason} {base_message}" if rejection_reason else base_message
        return MCPInputRequired(
            input_requests={
                "confirm": MCPInputRequest(
                    method="elicitation/create",
                    params={
                        "mode": "form",
                        "message": message,
                        "requestedSchema": {
                            "type": "object",
                            "properties": {
                                "confirm": {
                                    "type": "boolean",
                                    "title": f"Confirm {tool_name}",
                                    "description": f"Set true to confirm executing {tool_name} on {normalized_table}.",
                                },
                            },
                            "required": ["confirm"],
                        },
                    },
                ),
            },
            state={
                "tool_name": tool_name,
                "owner_table": normalized_table,
                "confirmation_token": challenge.confirmation_token,
                "owner_id": caller_owner,
                "expires_at_epoch": challenge.expires_at_epoch,
                "rejection_reason": rejection_reason,
            },
        )

    def _verify_for_caller(
        self,
        *,
        token: str,
        tool_name: str,
        owner_table: str,
        payload: Mapping[str, Any],
        now_epoch: int | None,
        owner_id: str | None,
    ) -> bool:
        """Accept either a caller-bound token or an unscoped preview-issued token."""
        if owner_id is not None and self.verify_token(
            token=token,
            tool_name=tool_name,
            owner_table=owner_table,
            payload=payload,
            now_epoch=now_epoch,
            owner_id=owner_id,
        ):
            return True
        return self.verify_token(
            token=token,
            tool_name=tool_name,
            owner_table=owner_table,
            payload=payload,
            now_epoch=now_epoch,
        )

    def _sign(
        self,
        *,
        tool_name: str,
        owner_table: str,
        payload: Mapping[str, Any],
        expires_at: int,
        owner_id: str | None = None,
    ) -> str:
        """Compute deterministic HMAC-SHA256 digest over tool_name, owner_table, expiry, optional owner, and payload."""
        filtered = {k: v for k, v in sorted(payload.items()) if k != "confirmation_token" and v is not None}
        digest = hashlib.sha256(encode_json_bytes(filtered)).hexdigest()
        owner_scope = f":{owner_id}" if owner_id is not None else ""
        message = f"{tool_name}:{owner_table.strip().upper()}:{expires_at}{owner_scope}:{digest}".encode()
        return hmac.new(self._secret_bytes, message, hashlib.sha256).hexdigest()


class GOEAgentPlugin(AgentPlugin):
    """Vertebra AgentPlugin wiring GOE DI resolution, JSON resource encoding, OTel hooks, and MCP headers."""

    def __init__(
        self,
        config: AgentPluginConfig,
        *,
        task_store: CacheMCPTaskStore,
        confirmation_gate: ConfirmationGate,
        tools: Sequence[Any] = (),
        before_tool_call: Callable[[str, dict[str, Any], Any], None] | None = before_mcp_tool_call,
        after_tool_call: Callable[..., None] | None = after_mcp_tool_call,
    ) -> None:
        """Initialize GOEAgentPlugin with shared task store, confirmation gate, and observational OTel hooks."""
        super().__init__(config, tools=tools)
        self._task_store = task_store
        self._confirmation_gate = confirmation_gate
        self._before_tool_call = before_tool_call
        self._after_tool_call = after_tool_call
        self._discovered_routes: list[Route] = []
        self._mounted_app: Vertebra | None = None
        if self.mcp_service is not None:
            self.mcp_http_handler = _GOEMCPHttpHandler(self.mcp_service, bindings=self.config.mcp_bindings)

    @property
    def task_store(self) -> CacheMCPTaskStore:
        """Return the CacheMCPTaskStore backing MCP async tasks."""
        return self._task_store

    @property
    def confirmation_gate(self) -> ConfirmationGate:
        """Return the shared GOE ConfirmationGate bound to AgentRuntime and MCPCore."""
        return self._confirmation_gate

    def on_app_init(self, app_config: Any) -> Any:
        """Register native AgentPlugin services, routes, and MCP shutdown cleanup hook."""
        updated = super().on_app_init(app_config)
        on_shutdown = getattr(updated, "on_shutdown", None)
        if isinstance(on_shutdown, list) and self.mcp_service is not None:
            if self.mcp_service.aclose not in on_shutdown:
                on_shutdown.append(self.mcp_service.aclose)
        return updated

    def receive_route(self, route: Route) -> None:
        """Record MCP-decorated native routes and bind DI immediately once mounted on a Vertebra app."""
        if not _has_mcp_metadata(route.handler):
            return
        self._discovered_routes.append(route)
        if self._mounted_app is not None:
            self._register_bound_route(self._mounted_app, route)
        else:
            super().receive_route(route)

    def _mount_native_protocols(self, app: Vertebra) -> None:
        """Bind Vertebra DI and OTel hooks for all discovered MCP routes before mounting /mcp endpoints."""
        self._mounted_app = app
        seen_handlers: set[int] = set()
        for route in (*self._discovered_routes, *app.routes):
            if _has_mcp_metadata(route.handler) and id(route) not in seen_handlers:
                seen_handlers.add(id(route))
                self._register_bound_route(app, route)

        loader = app.state.get("autowire_loader")
        if loader is not None:
            for ctrl_cls in getattr(loader, "controllers", ()):
                if isinstance(ctrl_cls, type) and issubclass(ctrl_cls, (PromptController, SkillController)):
                    self.mcp_registry.register_controller(ctrl_cls)

        super()._mount_native_protocols(app)

    def _register_bound_route(self, app: Vertebra, route: Route) -> None:
        """Wrap an MCP-annotated controller route handler with Vertebra DI, OTel hooks, and JSON resource encoding."""
        bound_handler = _wrap_route_handler_for_mcp(
            app,
            route,
            before_tool_call=self._before_tool_call,
            after_tool_call=self._after_tool_call,
        )
        self.mcp_registry.register_route_handler(bound_handler)


def build_mcp_task_store(
    active_settings: ListenerSettings | None = None,
    *,
    store: AsyncCacheStore | None = None,
    cache_url: str | None = None,
    queue_service: Any | None = None,
) -> CacheMCPTaskStore:
    """Build CacheMCPTaskStore over AsyncCacheStore defaulting to shm://goe-mcp-tasks with memory:// fallback."""
    cfg = active_settings if active_settings is not None else default_settings
    ttl_ms = max(60_000, int(cfg.mcp_task_ttl_seconds) * 1000)
    task_config = MCPTaskConfig(
        enabled=True,
        default_ttl_ms=ttl_ms,
        max_ttl_ms=max(3_600_000, ttl_ms),
    )

    owns_store = store is None
    if store is not None:
        backing: Any = _ShmChunkingCacheAdapter(store) if store.scheme == "shm" else store
    else:
        resolved_url = _resolve_mcp_task_cache_url(cfg, cache_url)
        opened = _open_mcp_task_cache(resolved_url)
        backing = _ShmChunkingCacheAdapter(opened) if opened.scheme == "shm" else opened

    task_store = CacheMCPTaskStore(
        backing,
        key_prefix=_MCP_TASK_KEY_PREFIX,
        config=task_config,
        queue_service=queue_service,
    )
    task_store._owns_store = owns_store
    return task_store


def build_mcp_config(
    active_settings: ListenerSettings | None = None,
    *,
    task_store: CacheMCPTaskStore | None = None,
    identity_source: IdentitySource | None = None,
    continuation: MRTRManager | None = None,
    cancel_task_execution: Callable[[str, str | None], Any] | None = None,
) -> MCPConfig:
    """Build the native Vertebra MCPConfig for GOE Listener on MCP 2026-07-28."""
    cfg = active_settings if active_settings is not None else default_settings
    resolved_task_store = task_store if task_store is not None else build_mcp_task_store(cfg)
    resolved_identity_source = (
        identity_source if identity_source is not None else ListenerIdentitySource(active_settings)
    )
    resolved_continuation = continuation if continuation is not None else _build_mrtr_manager(cfg)
    tasks_extension = TasksBinding(
        resolved_task_store,
        cancel_execution=cancel_task_execution,
    ).binding()
    return MCPConfig(
        server_name="goe-listener",
        server_version=goe_version(),
        instructions=_SERVER_INSTRUCTIONS,
        path="/mcp",
        expose_well_known=True,
        well_known_path="/.well-known/mcp.json",
        skills_enabled=cfg.mcp_skills_enabled,
        tasks_enabled=True,
        task_store=resolved_task_store,
        extensions=(tasks_extension,),
        task_promoter=_should_promote_mcp_task,
        continuation=resolved_continuation,
        max_blob_bytes=max(1_048_576, cfg.max_log_bytes * 2),
        trust_proxy_identity=True,
        identity_source=resolved_identity_source,
    )


def build_agent_plugin(
    active_settings: ListenerSettings | None = None,
    *,
    task_store: CacheMCPTaskStore | None = None,
    confirmation_gate: ConfirmationGate | None = None,
    identity_source: IdentitySource | None = None,
    continuation: MRTRManager | None = None,
    queue_service: Any | None = None,
    tools: Sequence[Any] = (),
    include_prompts: bool = True,
) -> GOEAgentPlugin:
    """Build the native Vertebra AgentPlugin wiring MCP 2026-07-28, skills, prompts, tasks, and confirmation gate."""
    cfg = active_settings if active_settings is not None else default_settings
    resolved_task_store = (
        task_store if task_store is not None else build_mcp_task_store(cfg, queue_service=queue_service)
    )
    resolved_gate = confirmation_gate if confirmation_gate is not None else ConfirmationGate(active_settings)
    resolved_identity_source = (
        identity_source if identity_source is not None else ListenerIdentitySource(active_settings)
    )
    resolved_continuation = continuation if continuation is not None else _build_mrtr_manager(cfg)

    plugin_ref: list[GOEAgentPlugin] = []

    def _cancel_running_task(task_id: str, reason: str | None) -> None:
        if plugin_ref and plugin_ref[0].mcp_service is not None:
            plugin_ref[0].mcp_service.cancel_task_execution(task_id, reason)

    mcp_config = build_mcp_config(
        cfg,
        task_store=resolved_task_store,
        identity_source=resolved_identity_source,
        continuation=resolved_continuation,
        cancel_task_execution=_cancel_running_task,
    )
    skills_cfg = (
        MCPSkillsConfig(
            paths=(),
            sources=(FilesystemSkillSource([SKILLS_DIR]),),
            directory_read=True,
        )
        if cfg.mcp_skills_enabled
        else None
    )
    observability = _build_agent_telemetry_recorder()
    runtime = AgentRuntime(confirmation_gate=resolved_gate, telemetry=observability)
    plugin_config = AgentPluginConfig(
        mcp=mcp_config,
        runtime=runtime,
        identity_source=resolved_identity_source,
        observability=observability,
        queue_service=queue_service,
        skills=skills_cfg,
    )
    registered_items: list[Any] = list(tools)
    if include_prompts:
        prompt_ctrl = _load_prompt_controller_class()
        if prompt_ctrl is not None and prompt_ctrl not in registered_items:
            registered_items.append(prompt_ctrl)

    plugin = GOEAgentPlugin(
        plugin_config,
        task_store=resolved_task_store,
        confirmation_gate=resolved_gate,
        tools=registered_items,
    )
    plugin_ref.append(plugin)
    return plugin


class _GOEMCPHttpHandler(MCPHttpHandler):
    """MCPHttpHandler subclass forwarding x-goe-mcp-confirmation-token header into AgentContext metadata."""

    async def request_context(
        self,
        scope: Mapping[str, Any],
        headers: Mapping[str, str],
        identity_source: IdentitySource | None,
    ) -> AgentContext:
        """Resolve request-local AgentContext and attach optional GOE confirmation header token."""
        ctx = await super().request_context(scope, headers, identity_source)
        raw_token = headers.get(CONFIRMATION_HEADER)
        if raw_token:
            ctx.metadata[CONFIRMATION_HEADER] = str(raw_token).strip()
        return ctx


class _ShmChunkingCacheAdapter:
    """AsyncCacheStore wrapper transparently chunking values over 768 bytes on POSIX shm:// stores."""

    def __init__(self, store: AsyncCacheStore) -> None:
        self._store = store

    @property
    def scheme(self) -> str:
        """Return the underlying AsyncCacheStore backend scheme."""
        return self._store.scheme

    async def get(self, key: str) -> bytes | None:
        """Read bytes for key, reassembling SHM chunks when a chunk manifest header is stored."""
        raw = await self._store.get(key)
        if raw is None or not raw.startswith(_SHM_CHUNK_HEADER_PREFIX):
            return raw
        return await self._reassemble(key, raw)

    async def get_many(self, keys: Sequence[str]) -> dict[str, bytes]:
        """Read multiple keys, reassembling any SHM-chunked entries transparently."""
        raw_map = await self._store.get_many(keys)
        resolved: dict[str, bytes] = {}
        for key, raw in raw_map.items():
            if raw.startswith(_SHM_CHUNK_HEADER_PREFIX):
                assembled = await self._reassemble(key, raw)
                if assembled is not None:
                    resolved[key] = assembled
            else:
                resolved[key] = raw
        return resolved

    async def set(self, key: str, value: bytes, ttl: float | None = None) -> None:
        """Write bytes for key, splitting payloads exceeding _SHM_CHUNK_BYTES and cleaning stale chunks."""
        if len(value) > _SHM_CHUNK_BYTES:
            prev_raw = await self._store.get(key)
            prev_count = (
                _parse_shm_chunk_count(prev_raw)
                if prev_raw is not None and prev_raw.startswith(_SHM_CHUNK_HEADER_PREFIX)
                else 0
            )
            chunks = [value[idx : idx + _SHM_CHUNK_BYTES] for idx in range(0, len(value), _SHM_CHUNK_BYTES)]
            for idx, chunk in enumerate(chunks):
                await self._store.set(f"{key}#c:{idx}", chunk, ttl=ttl)
            header = _SHM_CHUNK_HEADER_PREFIX + f"{len(chunks)}:{len(value)}".encode("ascii")
            await self._store.set(key, header, ttl=ttl)
            for stale_idx in range(len(chunks), prev_count):
                await self._store.delete(f"{key}#c:{stale_idx}")
            return
        await self._store.set(key, value, ttl=ttl)
        await self._store.delete_prefix(f"{key}#c:")

    async def add(self, key: str, value: bytes, ttl: float | None = None) -> bool:
        """Atomically insert key if absent on the backing store."""
        return bool(await self._store.add(key, value, ttl=ttl))

    async def incr(self, key: str, delta: int = 1) -> int:
        """Atomically increment an integer counter key on the backing store."""
        return int(await self._store.incr(key, delta))

    async def touch(self, key: str, ttl: float | None = None) -> bool:
        """Refresh the TTL of an existing key on the backing store."""
        return bool(await self._store.touch(key, ttl=ttl))

    async def delete(self, key: str) -> bool:
        """Remove key and any associated chunk entries from the backing store."""
        deleted = bool(await self._store.delete(key))
        await self._store.delete_prefix(f"{key}#c:")
        return deleted

    async def delete_prefix(self, prefix: str) -> int:
        """Delete all keys matching prefix from the backing store."""
        return int(await self._store.delete_prefix(prefix))

    async def aclose(self) -> None:
        """Close the wrapped AsyncCacheStore."""
        await self._store.aclose()

    def __getattr__(self, name: str) -> Any:
        """Delegate unadapted AsyncCacheStore attributes to the wrapped store."""
        return getattr(self._store, name)

    async def _reassemble(self, key: str, header: bytes) -> bytes | None:
        """Fetch and concatenate all SHM chunks referenced by header."""
        body = header[len(_SHM_CHUNK_HEADER_PREFIX) :].decode("ascii", "replace")
        count_str, _, _ = body.partition(":")
        if not count_str.isdigit():
            return None
        chunk_count = int(count_str)
        if chunk_count <= 0:
            return None
        chunk_keys = [f"{key}#c:{idx}" for idx in range(chunk_count)]
        chunks_map = await self._store.get_many(chunk_keys)
        parts: list[bytes] = []
        for chunk_key in chunk_keys:
            part = chunks_map.get(chunk_key)
            if part is None:
                return None
            parts.append(part)
        return b"".join(parts)


def _resolve_mcp_task_cache_url(cfg: ListenerSettings, explicit_url: str | None) -> str:
    """Resolve the MCP task cache URL from explicit override, environment, or ListenerSettings."""
    cleaned_explicit = (explicit_url or "").strip()
    if cleaned_explicit:
        return cleaned_explicit
    env_url = (os.environ.get("OFFLOAD_LISTENER_MCP_TASK_CACHE_URL") or "").strip()
    if env_url:
        return env_url
    configured = (cfg.mcp_task_cache_url or "").strip()
    return configured or _DEFAULT_MCP_TASK_CACHE_URL


def _open_mcp_task_cache(url: str) -> AsyncCacheStore:
    """Open AsyncCacheStore for MCP tasks with POSIX shm:// to memory:// fallback without double prefixing."""
    if url.lower().startswith("shm://"):
        if os.name != "posix":
            logger.warning("POSIX shared memory is unavailable on %s; falling back to memory:// for MCP tasks", os.name)
            return AsyncCacheStore("memory://")
        try:
            return AsyncCacheStore(url)
        except (OSError, RuntimeError, ImportError) as exc:
            logger.warning("Failed to open shared-memory MCP task store %s (%s); falling back to memory://", url, exc)
            return AsyncCacheStore("memory://")
    return AsyncCacheStore(url)


def _resolve_confirmation_secret(cfg: ListenerSettings, explicit_secret: str | None = None) -> str:
    """Resolve HMAC/MRTR signing secret from explicit override, confirmation_secret, shared_token, or ephemeral fallback."""
    resolved = explicit_secret or cfg.confirmation_secret or cfg.shared_token
    if resolved:
        return resolved
    if cfg.http_workers > 1:
        logger.warning(
            "GOE Listener is configured with %d HTTP workers without OFFLOAD_LISTENER_CONFIRMATION_SECRET "
            "or OFFLOAD_LISTENER_SHARED_TOKEN; MCP confirmation tokens and MRTR continuations will not "
            "verify across workers.",
            cfg.http_workers,
        )
    return _EPHEMERAL_CONFIRMATION_SECRET


def _parse_shm_chunk_count(header: bytes) -> int:
    """Parse chunk count from an SHM chunked-value manifest header."""
    body = header[len(_SHM_CHUNK_HEADER_PREFIX) :].decode("ascii", "replace")
    count_str, _, _ = body.partition(":")
    return int(count_str) if count_str.isdigit() else 0


def _build_mrtr_manager(cfg: ListenerSettings) -> MRTRManager:
    """Create a caller-scoped MRTRManager signed with confirmation_secret, shared_token, or the ephemeral secret."""
    raw_secret = _resolve_confirmation_secret(cfg)
    signing_key = hashlib.sha256(raw_secret.encode("utf-8")).digest()
    return MRTRManager(
        signing_key=signing_key,
        ttl_seconds=float(max(30, cfg.confirmation_ttl_seconds)),
    )


def _build_agent_telemetry_recorder() -> AgentTelemetryRecorder:
    """Build an AgentTelemetryRecorder bridged to GOE ObservabilityRuntime when telemetry is active."""
    runtime = get_observability_runtime()
    if runtime.enabled:
        return AgentTelemetryRecorder(
            emit_otel=True,
            tracer_provider=runtime.tracer_provider,
            meter_provider=runtime.meter_provider,
        )
    return AgentTelemetryRecorder()


def _should_promote_mcp_task(
    spec: ToolSpec,
    arguments: Mapping[str, Any],
    context: AgentContext,
) -> bool:
    """Promote read-only MCP tools into CacheMCPTaskStore tasks when the client opts into tasks."""
    del arguments, context
    return bool(spec.annotations.read_only) and not spec.requires_confirmation


def _load_prompt_controller_class() -> type[PromptController] | None:
    """Load GOEPromptController lazily without creating a circular import with controllers.__init__."""
    mod = importlib.import_module("goe.listener.controllers.prompts")
    ctrl_cls = getattr(mod, "GOEPromptController", None)
    if isinstance(ctrl_cls, type) and issubclass(ctrl_cls, PromptController):
        return ctrl_cls
    return None


def _has_mcp_metadata(handler: Any) -> bool:
    """Return True when handler carries any Vertebra MCP tool, resource, template, or prompt decorator."""
    return bool(
        hasattr(handler, "_mcp_tool_meta")
        or hasattr(handler, "_mcp_resource")
        or hasattr(handler, "_mcp_resource_template")
        or hasattr(handler, "_mcp_prompt")
    )


def _wrap_route_handler_for_mcp(
    app: Vertebra,
    route: Route,
    *,
    before_tool_call: Callable[[str, dict[str, Any], Any], None] | None,
    after_tool_call: Callable[..., None] | None,
) -> Callable[..., Any]:
    """Build a DI-resolving async callable preserving MCP decorator metadata and caller-only signature."""
    raw_fn = route.handler
    bindings = inspect_callable_bindings(raw_fn)
    di_pairs = [(b.name, b.dependency_key) for b in bindings if b.marker is not None and b.dependency_key is not None]
    di_names = {name for name, _ in di_pairs}

    sig = inspect.signature(raw_fn)
    hints = SchemaBuilder.resolve_callable_hints(raw_fn)
    clean_params = [param for name, param in sig.parameters.items() if name not in di_names]
    clean_sig = sig.replace(parameters=clean_params)
    clean_annotations = {name: ann for name, ann in hints.items() if name not in di_names}

    tool_meta = getattr(raw_fn, "_mcp_tool_meta", None)
    res_meta = getattr(raw_fn, "_mcp_resource", None)
    tmpl_meta = getattr(raw_fn, "_mcp_resource_template", None)
    prompt_meta = getattr(raw_fn, "_mcp_prompt", None)

    is_tool = isinstance(tool_meta, dict)
    tool_name = str(tool_meta.get("name") or getattr(raw_fn, "__name__", "tool")) if isinstance(tool_meta, dict) else ""
    resource_mime = (
        str(res_meta.get("mimeType") or "")
        if isinstance(res_meta, dict)
        else (str(tmpl_meta.get("mimeType") or "") if isinstance(tmpl_meta, dict) else "")
    )
    should_json_encode_resource = not is_tool and resource_mime.lower().startswith("application/json")
    merged_registry = app.di_registry.merge(route.dependencies).freeze() if route.dependencies else app.di_registry

    async def _bound_mcp_callable(**kwargs: Any) -> Any:
        resolved_deps: dict[str, Any] = {}
        request_di_ctx: DIContext | None = None
        try:
            if di_pairs:
                app_di_ctx = app.app_di_context
                for param_name, dep_key in di_pairs:
                    provider = merged_registry.providers.get(dep_key)
                    if provider is not None and provider.scope == "app" and app_di_ctx is not None:
                        resolved_deps[param_name] = await app_di_ctx.solve(dep_key)
                    else:
                        if request_di_ctx is None:
                            request_di_ctx = DIContext(merged_registry, "request", parent=app_di_ctx)
                        resolved_deps[param_name] = await request_di_ctx.solve(dep_key)

            call_kwargs = {**resolved_deps, **kwargs}
            ctx = current_agent_context()
            if is_tool and before_tool_call is not None:
                before_tool_call(tool_name, dict(kwargs), ctx)
            started = time.perf_counter()
            captured_exc: Exception | None = None
            result: Any = None
            try:
                outcome = raw_fn(**call_kwargs)
                result = await outcome if inspect.isawaitable(outcome) else outcome
            except Exception as exc:
                captured_exc = exc
                raise
            finally:
                if is_tool and after_tool_call is not None:
                    after_tool_call(
                        tool_name,
                        dict(kwargs),
                        ctx,
                        result=result,
                        exception=captured_exc,
                        duration=max(0.0, time.perf_counter() - started),
                    )

            if (
                should_json_encode_resource
                and not isinstance(result, (str, bytes, bytearray, memoryview, MCPInputRequired))
                and result is not None
            ):
                return encode_json(result)
            return result
        finally:
            if request_di_ctx is not None:
                await request_di_ctx.aclose()

    wrapped: Any = _bound_mcp_callable
    wrapped.__name__ = getattr(raw_fn, "__name__", "mcp_handler")
    wrapped.__qualname__ = getattr(raw_fn, "__qualname__", wrapped.__name__)
    wrapped.__doc__ = getattr(raw_fn, "__doc__", None)
    wrapped.__module__ = getattr(raw_fn, "__module__", __name__)
    wrapped.__signature__ = clean_sig
    wrapped.__annotations__ = clean_annotations
    if tool_meta is not None:
        wrapped._mcp_tool_meta = dict(tool_meta)
    if res_meta is not None:
        wrapped._mcp_resource = dict(res_meta)
    if tmpl_meta is not None:
        wrapped._mcp_resource_template = dict(tmpl_meta)
    if prompt_meta is not None:
        wrapped._mcp_prompt = dict(prompt_meta)
    return cast("Callable[..., Any]", wrapped)


def _context_owner_key(ctx: AgentContext | None) -> str | None:
    """Return canonical caller owner_key from AgentContext identity when present."""
    if ctx is None or getattr(ctx, "identity", None) is None:
        return None
    owner = ctx.identity.owner_key()
    return str(owner) if owner is not None else None


def _header_confirmation_token(ctx: AgentContext | None) -> str | None:
    """Extract x-goe-mcp-confirmation-token from active AgentContext metadata if present."""
    if ctx is None:
        return None
    direct = ctx.metadata.get(CONFIRMATION_HEADER)
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    raw_headers = ctx.metadata.get("headers")
    if isinstance(raw_headers, Mapping):
        for key, value in raw_headers.items():
            if str(key).lower() == CONFIRMATION_HEADER and value:
                return str(value).strip()
    return None


def _extract_hmac_verification_inputs(
    tool_name: str,
    arguments: Mapping[str, Any],
) -> tuple[str, dict[str, Any], str | None] | None:
    """Extract (owner_table, canonical_payload, confirmation_token) from mutating MCP tool arguments."""
    if tool_name == "execute_offload":
        raw_data = arguments.get("data")
        if raw_data is None:
            return None
        try:
            opts = raw_data if isinstance(raw_data, OffloadOptions) else msgspec.convert(raw_data, OffloadOptions)
        except (msgspec.ValidationError, TypeError, ValueError):
            return None
        return opts.owner_table, opts.to_params_dict(), opts.confirmation_token

    if tool_name == "present_table":
        raw_data = arguments.get("data")
        data_map = _as_mapping(raw_data)
        if data_map is None:
            return None
        raw_owner_table = str(data_map.get("owner_table") or "").strip().upper()
        if not raw_owner_table:
            return None
        payload: dict[str, Any] = {
            "command_type": "present",
            "owner_table": raw_owner_table,
            "execute": bool(data_map.get("execute", True)),
        }
        raw_tok = data_map.get("confirmation_token")
        return raw_owner_table, payload, str(raw_tok) if raw_tok else None

    if tool_name == "apply_schema_sync":
        raw_data = arguments.get("data")
        data_map = _as_mapping(raw_data)
        if data_map is None:
            return None
        raw_owner_table = str(data_map.get("owner_table") or "").strip().upper()
        if not raw_owner_table:
            return None
        payload = {"owner_table": raw_owner_table, "execute": bool(data_map.get("execute", False))}
        raw_tok = data_map.get("confirmation_token")
        return raw_owner_table, payload, str(raw_tok) if raw_tok else None

    if tool_name == "cancel_offload_job":
        raw_exec_id = str(arguments.get("execution_id") or "").strip()
        if not raw_exec_id:
            return None
        try:
            canonical_id = ExecutionId.from_str(raw_exec_id).as_str()
        except (ValueError, TypeError, AssertionError):
            canonical_id = raw_exec_id
        raw_tok = arguments.get("confirmation_token")
        return canonical_id, {"execution_id": canonical_id}, str(raw_tok) if raw_tok else None

    if tool_name == "invalidate_listener_cache":
        raw_data = arguments.get("data")
        data_map = _as_mapping(raw_data) if raw_data is not None else {}
        if data_map is None:
            return None
        prefix = str(data_map.get("prefix") or "").strip()
        raw_tok = data_map.get("confirmation_token")
        return prefix or "*", {"prefix": prefix or None}, str(raw_tok) if raw_tok else None

    return None


def _as_mapping(value: Any) -> dict[str, Any] | None:
    """Convert a Mapping or msgspec.Struct payload into a plain dictionary."""
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, msgspec.Struct):
        return msgspec.structs.asdict(value)
    return None
