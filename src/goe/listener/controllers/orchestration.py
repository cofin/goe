# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Orchestration controller for native Vertebra GOE Listener."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from typing import Any, ClassVar, cast

import msgspec
from opentelemetry import trace
from vertebra import Controller, FromPath, FromQuery, JSONBody, NamedDependency, get, post
from vertebra.agent import AgentContext, current_agent_context
from vertebra.agent.mcp import ResourceLinkContent, ToolCallOutput, mcp_tool

from goe.listener import exceptions, schemas, utils
from goe.listener.cache import ListenerCache
from goe.listener.jobs.models import JobState
from goe.listener.jobs.store import DuplicateActiveTableJobError, JobStoreProtocol
from goe.listener.mcp import (
    DESTRUCTIVE_TOOL_ANNOTATIONS,
    IDEMPOTENT_MUTATION_ANNOTATIONS,
    READ_ONLY_TOOL_ANNOTATIONS,
    ConfirmationGate,
)
from goe.listener.services.operations import ListenerOperationsService
from goe.listener.services.system import SystemService
from goe.orchestration.execution_id import ExecutionId
from goe.util.concurrency import async_

__all__ = ("OrchestrationController",)


class OrchestrationController(Controller):
    """Controller for /api/orchestration execution, preview, presentation, sync, validation, and job endpoints."""

    path: ClassVar[str] = "/api/orchestration"
    tags: ClassVar[Sequence[str]] = ("Orchestration",)

    @get("/executions/")
    @mcp_tool(
        "get_command_executions",
        description="List historical and active GOE command executions recorded in the repository.",
        annotations=READ_ONLY_TOOL_ANNOTATIONS,
    )
    async def get_command_executions(
        self,
        system_service: NamedDependency[SystemService],
        listener_cache: NamedDependency[ListenerCache],
        include_steps: FromQuery[bool] = False,
    ) -> schemas.CommandExecutions:
        """Fetch command executions from repository backed by ListenerCache."""
        cache_key = f"executions:list:steps={int(bool(include_steps))}"

        async def _load_executions() -> list[schemas.CommandExecution]:
            executions = await async_(system_service.get_command_executions)()
            grouped_steps: dict[str, list[schemas.CommandExecutionStep]] = {}
            if include_steps:
                all_steps = await async_(system_service.get_command_execution_steps)(execution_id=None)
                for raw_step in all_steps or []:
                    step_obj = schemas.CommandExecutionStep.from_item(raw_step)
                    exec_key = step_obj.execution_id or ""
                    grouped_steps.setdefault(exec_key, []).append(step_obj)

            results: list[schemas.CommandExecution] = []
            for item in executions or []:
                base = schemas.CommandExecution.from_item(item)
                steps = grouped_steps.get(base.execution_id, base.steps) if include_steps else base.steps
                results.append(schemas.CommandExecution.from_item(item, steps=steps))
            return results

        typed_results = await listener_cache.get_or_load(cache_key, _load_executions)
        return schemas.CommandExecutions(count=len(typed_results), results=typed_results)

    @get("/executions/{execution_id:str}/")
    @mcp_tool(
        "get_command_execution",
        description="Retrieve detailed status, parameters, and optional step timings for a single command execution.",
        annotations=READ_ONLY_TOOL_ANNOTATIONS,
    )
    async def get_command_execution(
        self,
        system_service: NamedDependency[SystemService],
        execution_id: FromPath[str],
        include_steps: FromQuery[bool] = False,
    ) -> schemas.CommandExecution:
        """Fetch typed details of a specific command execution."""
        execution_identifier = _parse_execution_id(execution_id)
        execution = await async_(system_service.get_command_execution)(execution_identifier)
        if not execution:
            raise exceptions.CommandExecutionNotFound(execution_id)

        resolved_steps: list[schemas.CommandExecutionStep] | None = None
        if include_steps:
            raw_steps = await async_(system_service.get_command_execution_steps)(execution_identifier)
            resolved_steps = [schemas.CommandExecutionStep.from_item(step) for step in (raw_steps or [])]
        return schemas.CommandExecution.from_item(execution, steps=resolved_steps)

    @get("/executions/{execution_id:str}/execution-log/")
    @mcp_tool(
        "get_command_execution_log",
        description="Read the bounded tail of a command execution log file from local disk or cloud storage.",
        annotations=READ_ONLY_TOOL_ANNOTATIONS,
    )
    async def get_command_execution_log(
        self,
        system_service: NamedDependency[SystemService],
        execution_id: FromPath[str],
    ) -> schemas.CommandExecutionLog:
        """Fetch bounded log contents of a specific command execution."""
        execution_identifier = _parse_execution_id(execution_id)
        execution = await async_(system_service.get_command_execution)(execution_identifier)
        if not execution:
            raise exceptions.CommandExecutionNotFound(execution_id)

        raw_log_path = str(execution.get("command_log_path") or "")
        dfs_client = getattr(system_service, "get_dfs_client", lambda: None)()
        file_name, is_file, message = await asyncio.to_thread(
            utils.orchestrate.read_execution_log_bounded,
            raw_log_path,
            execution_id=str(execution_identifier.id),
            dfs_client=dfs_client,
        )
        return schemas.CommandExecutionLog(
            name=file_name,
            is_file=is_file,
            message=message,
            log_resource_uri=f"goe://executions/{execution_identifier.as_str()}/log",
        )

    @get("/executions/{execution_id:str}/execution-log/link/")
    @mcp_tool(
        "get_execution_log_link",
        description="Return a ResourceLinkContent pointer to the execution log resource without inlining the log body.",
        annotations=READ_ONLY_TOOL_ANNOTATIONS,
    )
    async def get_execution_log_link(
        self,
        execution_id: FromPath[str],
    ) -> ResourceLinkContent:
        """Return a ResourceLinkContent pointing to goe://executions/{execution_id}/log."""
        execution_identifier = _parse_execution_id(execution_id)
        canonical_id = execution_identifier.as_str()
        return ResourceLinkContent(
            name=f"execution-{canonical_id}.log",
            uri=f"goe://executions/{canonical_id}/log",
            description=f"Bounded GOE command execution log for {canonical_id}.",
        )

    @get("/jobs/")
    @mcp_tool(
        "list_offload_jobs",
        description="List durable GOE Listener background jobs in GOE_QUEUE_JOBS ordered by creation time descending.",
        annotations=READ_ONLY_TOOL_ANNOTATIONS,
    )
    async def list_offload_jobs(
        self,
        job_store: NamedDependency[JobStoreProtocol],
        status: FromQuery[str | None] = None,
        limit: FromQuery[int] = 100,
    ) -> schemas.JobListResponse:
        """List recent durable offload jobs from JobStoreProtocol."""
        parsed_status: JobState | None = None
        if status is not None:
            try:
                parsed_status = JobState(status.strip().upper())
            except ValueError as exc:
                raise exceptions.ApplicationError(
                    status_code=400,
                    message=f"Invalid job status: {status}",
                ) from exc
        bounded_limit = max(1, min(limit, 500))
        records = await asyncio.to_thread(job_store.list_jobs, limit=bounded_limit, status=parsed_status)
        results = [schemas.JobStatusResponse.from_record(record) for record in records]
        return schemas.JobListResponse(count=len(results), results=results)

    @get("/jobs/{execution_id:str}/")
    @mcp_tool(
        "get_offload_job",
        description="Retrieve the durable GOE_QUEUE_JOBS status, lease, retry attempt, and error message for a job.",
        annotations=READ_ONLY_TOOL_ANNOTATIONS,
    )
    async def get_offload_job(
        self,
        job_store: NamedDependency[JobStoreProtocol],
        execution_id: FromPath[str],
    ) -> schemas.JobStatusResponse:
        """Return durable job queue status for execution_id or raise 404 when absent."""
        execution_identifier = _parse_execution_id(execution_id)
        record = await asyncio.to_thread(job_store.get_job_by_execution_id, execution_identifier.as_str())
        if record is None:
            raise exceptions.CommandExecutionNotFound(execution_id)
        return schemas.JobStatusResponse.from_record(record)

    @post("/offload/preview/")
    @mcp_tool(
        "preview_offload_plan",
        description="Compute a side-effect-free dry-run OffloadPlanPreview and mint a signed confirmation_token.",
        annotations=READ_ONLY_TOOL_ANNOTATIONS,
        meta={
            "agent_instructions": (
                "Call this read-only preview tool before execute_offload to inspect target DDL, partitions, "
                "and estimated row/byte volume, and to obtain a signed confirmation_token."
            ),
        },
    )
    async def preview_offload_plan(
        self,
        data: JSONBody[schemas.OffloadOptions],
        operations_service: NamedDependency[ListenerOperationsService],
    ) -> schemas.OffloadPlanPreview:
        """Compute a side-effect-free dry-run OffloadPlanPreview off the asyncio event loop."""
        return await async_(operations_service.preview_offload)(data)

    @post("/offload/")
    @mcp_tool(
        "execute_offload",
        description="Enqueue a durable GOE table offload operation into GOE_QUEUE_JOBS for background worker execution.",
        annotations=DESTRUCTIVE_TOOL_ANNOTATIONS,
        meta={
            "agent_instructions": (
                "Always run preview_offload_plan first to inspect the staged OffloadPlan and obtain a signed "
                "confirmation_token, or complete the confirmation challenge before enqueueing into GOE_QUEUE_JOBS "
                "when execute=True."
            ),
        },
    )
    async def execute_offload_command(
        self,
        data: JSONBody[schemas.OffloadOptions],
        job_store: NamedDependency[JobStoreProtocol],
        confirmation_gate: NamedDependency[ConfirmationGate],
    ) -> schemas.CommandScheduled:
        """Submit a durable background offload operation."""
        ctx = current_agent_context()
        params = data.to_params_dict()
        should_execute = data.execute is not False
        if ctx is not None and should_execute:
            challenge_result = _require_mcp_confirmation(
                confirmation_gate,
                ctx=ctx,
                tool_name="execute_offload",
                owner_table=data.owner_table,
                payload=params,
                confirmation_token=data.confirmation_token,
            )
            if challenge_result is not None:
                return cast("schemas.CommandScheduled", challenge_result)

        await asyncio.to_thread(utils.orchestrate.check_for_running_command, data.owner_table)
        execution_identifier = ExecutionId()
        canonical_id = execution_identifier.as_str()
        trace.get_current_span().set_attribute("goe.execution.id", canonical_id)

        try:
            await asyncio.to_thread(
                job_store.enqueue,
                execution_id=canonical_id,
                owner_table=data.owner_table,
                payload=params,
            )
        except DuplicateActiveTableJobError as exc:
            extra = {"existing_execution_id": exc.existing_execution_id} if exc.existing_execution_id else None
            raise exceptions.ApplicationError(status_code=409, message=str(exc), extra=extra) from exc

        scheduled = schemas.CommandScheduled(execution_id=canonical_id)
        if ctx is not None:
            return cast("schemas.CommandScheduled", _build_scheduled_mcp_result(scheduled))
        return scheduled

    @post("/present/")
    @mcp_tool(
        "present_table",
        description="Enqueue a durable GOE table presentation operation into GOE_QUEUE_JOBS for background worker execution.",
        annotations=DESTRUCTIVE_TOOL_ANNOTATIONS,
        meta={
            "agent_instructions": (
                "Inspect table offload status and metadata first, then provide a signed confirmation_token "
                "or complete the confirmation challenge before enqueueing a presentation job into GOE_QUEUE_JOBS "
                "when execute=True."
            ),
        },
    )
    async def present_table(
        self,
        data: JSONBody[schemas.PresentTableRequest],
        job_store: NamedDependency[JobStoreProtocol],
        confirmation_gate: NamedDependency[ConfirmationGate],
    ) -> schemas.CommandScheduled:
        """Submit a durable background table presentation operation."""
        normalized_owner_table = _validate_owner_table(data.owner_table)
        payload: dict[str, Any] = {
            "command_type": "present",
            "owner_table": normalized_owner_table,
            "execute": data.execute,
        }
        ctx = current_agent_context()
        if ctx is not None and data.execute:
            challenge_result = _require_mcp_confirmation(
                confirmation_gate,
                ctx=ctx,
                tool_name="present_table",
                owner_table=normalized_owner_table,
                payload=payload,
                confirmation_token=data.confirmation_token,
            )
            if challenge_result is not None:
                return cast("schemas.CommandScheduled", challenge_result)

        await asyncio.to_thread(utils.orchestrate.check_for_running_command, normalized_owner_table)
        execution_identifier = ExecutionId()
        canonical_id = execution_identifier.as_str()
        trace.get_current_span().set_attribute("goe.execution.id", canonical_id)

        try:
            await asyncio.to_thread(
                job_store.enqueue,
                execution_id=canonical_id,
                owner_table=normalized_owner_table,
                payload=payload,
            )
        except DuplicateActiveTableJobError as exc:
            extra = {"existing_execution_id": exc.existing_execution_id} if exc.existing_execution_id else None
            raise exceptions.ApplicationError(status_code=409, message=str(exc), extra=extra) from exc

        scheduled = schemas.CommandScheduled(execution_id=canonical_id)
        if ctx is not None:
            return cast("schemas.CommandScheduled", _build_scheduled_mcp_result(scheduled))
        return scheduled

    @post("/sync/")
    @mcp_tool(
        "apply_schema_sync",
        description="Synchronize additive schema drift (added/widened columns) from frontend RDBMS to backend.",
        annotations=DESTRUCTIVE_TOOL_ANNOTATIONS,
        meta={
            "agent_instructions": (
                "Run preview_schema_drift first to inspect DDL statements and obtain a signed confirmation_token, "
                "or complete the confirmation challenge when execute=True. Durable background orchestration jobs "
                "are tracked in GOE_QUEUE_JOBS."
            ),
        },
    )
    async def apply_schema_sync(
        self,
        data: JSONBody[schemas.SchemaSyncRequest],
        operations_service: NamedDependency[ListenerOperationsService],
        listener_cache: NamedDependency[ListenerCache],
        confirmation_gate: NamedDependency[ConfirmationGate],
    ) -> schemas.SchemaSyncExecutionResult:
        """Synchronize schema drift between frontend and backend and invalidate table/schema cache keys."""
        ctx = current_agent_context()
        normalized_owner_table = data.owner_table.strip().upper()
        if ctx is not None and data.execute:
            challenge_result = _require_mcp_confirmation(
                confirmation_gate,
                ctx=ctx,
                tool_name="apply_schema_sync",
                owner_table=normalized_owner_table,
                payload={"owner_table": normalized_owner_table, "execute": True},
                confirmation_token=data.confirmation_token,
            )
            if challenge_result is not None:
                return cast("schemas.SchemaSyncExecutionResult", challenge_result)

        result = await async_(operations_service.synchronize_schema)(data)
        if "." in normalized_owner_table:
            owner_part, table_part = normalized_owner_table.split(".", 1)
            await listener_cache.invalidate_prefix(f"tables:{owner_part.strip()}:{table_part.strip()}:")
            await listener_cache.invalidate_prefix(f"schemas:{owner_part.strip()}:tables")
        return result

    @post("/validate/")
    @mcp_tool(
        "validate_table",
        description="Run read-only cross-database aggregate validation and optional DuckDB row diff for a table.",
        annotations=READ_ONLY_TOOL_ANNOTATIONS,
    )
    async def validate_table(
        self,
        data: JSONBody[schemas.ValidateTableRequest],
        operations_service: NamedDependency[ListenerOperationsService],
    ) -> schemas.ValidationResultSummary:
        """Run read-only cross-database validation off the asyncio event loop."""
        return await async_(operations_service.validate_table)(data)

    @post("/executions/{execution_id:str}/cancel/")
    @mcp_tool(
        "cancel_offload_job",
        description=(
            "Cancel a ready durable offload job in GOE_QUEUE_JOBS immediately, or request cooperative "
            "cancellation of a claimed running job."
        ),
        annotations=IDEMPOTENT_MUTATION_ANNOTATIONS,
        meta={
            "agent_instructions": (
                "Use this tool to cancel durable background offload jobs in GOE_QUEUE_JOBS by execution_id. "
                "Use MCP tasks/cancel for in-flight MCP tool tasks created via the io.modelcontextprotocol/tasks extension."
            ),
        },
    )
    async def cancel_offload_job(
        self,
        job_store: NamedDependency[JobStoreProtocol],
        confirmation_gate: NamedDependency[ConfirmationGate],
        execution_id: FromPath[str],
        confirmation_token: FromQuery[str | None] = None,
    ) -> schemas.JobStatusResponse:
        """Cancel a durable offload job by execution_id or raise 404 when absent."""
        execution_identifier = _parse_execution_id(execution_id)
        canonical_id = execution_identifier.as_str()
        ctx = current_agent_context()
        if ctx is not None:
            challenge_result = _require_mcp_confirmation(
                confirmation_gate,
                ctx=ctx,
                tool_name="cancel_offload_job",
                owner_table=canonical_id,
                payload={"execution_id": canonical_id},
                confirmation_token=confirmation_token,
            )
            if challenge_result is not None:
                return cast("schemas.JobStatusResponse", challenge_result)

        record = await asyncio.to_thread(
            job_store.cancel_job,
            execution_id=canonical_id,
            reason="Cancelled via Listener API",
        )
        if record is None:
            raise exceptions.CommandExecutionNotFound(execution_id)
        return schemas.JobStatusResponse.from_record(record)


def _parse_execution_id(raw_id: str) -> ExecutionId:
    """Parse raw_id into an ExecutionId or raise HTTP 400 ApplicationError on invalid UUID syntax."""
    try:
        return ExecutionId.from_str(raw_id)
    except (ValueError, TypeError, AssertionError) as exc:
        raise exceptions.ApplicationError(
            status_code=400,
            message=f"Invalid execution_id UUID: {raw_id}",
        ) from exc


def _validate_owner_table(raw_owner_table: str) -> str:
    """Validate and normalize OWNER.TABLE input or raise HTTP 400 ApplicationError."""
    cleaned = (raw_owner_table or "").strip()
    if "." not in cleaned:
        raise exceptions.ApplicationError(
            status_code=400,
            message="Could not determine owner and table from supplied input.",
        )
    owner, table_name = cleaned.split(".", 1)
    owner_clean = owner.strip()
    table_clean = table_name.strip()
    if not owner_clean or not table_clean:
        raise exceptions.ApplicationError(
            status_code=400,
            message="Could not determine owner and table from supplied input.",
        )
    return f"{owner_clean.upper()}.{table_clean.upper()}"


def _require_mcp_confirmation(
    confirmation_gate: ConfirmationGate,
    *,
    ctx: AgentContext | None,
    tool_name: str,
    owner_table: str,
    payload: Mapping[str, Any],
    confirmation_token: str | None = None,
) -> Any | None:
    """Enforce handler-level confirmation challenges inside an active AgentContext."""
    if ctx is None:
        return None
    require_fn = getattr(confirmation_gate, "require_mcp_confirmation", None)
    if callable(require_fn):
        return require_fn(
            tool_name=tool_name,
            owner_table=owner_table,
            payload=payload,
            confirmation_token=confirmation_token,
        )
    return None


def _build_scheduled_mcp_result(scheduled: schemas.CommandScheduled) -> ToolCallOutput:
    """Wrap CommandScheduled in ToolCallOutput with goe:// job and execution log resource links."""
    canonical_id = scheduled.execution_id
    return ToolCallOutput(
        content=(
            ResourceLinkContent(
                name=f"job-{canonical_id}",
                uri=f"goe://jobs/{canonical_id}",
                description=f"Durable job status for {canonical_id}.",
            ),
            ResourceLinkContent(
                name=f"execution-{canonical_id}.log",
                uri=f"goe://executions/{canonical_id}/log",
                description=f"Bounded command execution log for {canonical_id}.",
            ),
        ),
        structuredContent=msgspec.structs.asdict(scheduled),
    )
