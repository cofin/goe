# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""End-to-end MCP 2026-07-28 protocol contract and refusal acceptance suite for native Vertebra GOE Listener."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Any
from unittest.mock import patch

import msgspec
import pytest
from vertebra import MethodNotAllowedException, NotFoundException, Provider, Vertebra
from vertebra._vertebra import Request, Response
from vertebra.agent import AgentContext, CallerIdentity
from vertebra.agent.mcp import run_stdio_server
from vertebra.server._dispatch import compile_handler_spec
from vertebra.server._exception_policy import (
    ExceptionDispatchContext,
    apply_before_send_async,
    handle_exception_async,
)
from vertebra.server._routing import RouterTable

import goe.listener.app as app_module
from goe.listener import schemas
from goe.listener.app import create_app
from goe.listener.cache import ListenerCache
from goe.listener.config import settings
from goe.listener.mcp import ConfirmationGate
from goe.listener.services.operations import ListenerOperationsService
from goe.listener.services.system import SystemService
from goe.serializers import decode_json, encode_json_bytes
from goe.sync.differ import (
    ColumnAddition,
    SchemaDiff,
    SchemaSyncService,
    SourceColumnSnapshot,
    TargetColumnSnapshot,
)
from tests.unit.listener.conftest import make_fake_oracle_job_store

MCP_PROTOCOL_VERSION = "2026-07-28"


class _ContractSystemService(SystemService):
    """Deterministic SystemService double for MCP protocol contract testing."""

    def get_schemas(self) -> list[dict[str, str | Any]]:
        return [{"schema_name": "SH", "table_count": 1, "schema_size_in_bytes": 1024.0}]

    def get_schema_tables(self, schema_name: str) -> list[dict[str, str | Any]]:
        return [
            {
                "owner": schema_name.upper(),
                "table_name": "SALES",
                "table_size_in_bytes": 1024.0,
                "num_rows": 100,
                "partitioned": True,
                "offloaded": True,
                "offload_type": "INCREMENTAL",
            }
        ]

    def preview_schema_drift(
        self,
        schema_name: str,
        table_name: str,
        *,
        source_columns: Sequence[SourceColumnSnapshot] = (),
        target_columns: Sequence[TargetColumnSnapshot] = (),
        sync_service: SchemaSyncService | None = None,
        confirmation_gate: ConfirmationGate | None = None,
    ) -> SchemaDiff:
        owner_table = f"{schema_name.strip().upper()}.{table_name.strip().upper()}"
        gate = confirmation_gate or app_module.get_confirmation_gate()
        challenge = gate.issue_challenge(
            tool_name="apply_schema_sync",
            owner_table=owner_table,
            payload={"owner_table": owner_table, "execute": True},
        )
        return SchemaDiff(
            schema_name=schema_name.upper(),
            table_name=table_name.upper(),
            target_schema=schema_name.lower(),
            target_table=table_name.lower(),
            additions=(ColumnAddition(column_name="PROMO_CODE", source_type="VARCHAR2(30)", target_type="STRING"),),
            ddl_statements=("ALTER TABLE `sh.sales` ADD COLUMN `PROMO_CODE` STRING",),
            confirmation_challenge=challenge,
        )


class _ContractOperationsService(ListenerOperationsService):
    """Deterministic ListenerOperationsService double for MCP protocol contract testing."""

    def preview_offload(self, data: schemas.OffloadOptions) -> schemas.OffloadPlanPreview:
        owner_table = data.owner_table.strip().upper()
        payload = data.to_params_dict()
        payload["owner_table"] = owner_table
        payload["execute"] = True
        challenge = app_module.get_confirmation_gate().issue_challenge(
            tool_name="execute_offload",
            owner_table=owner_table,
            payload=payload,
        )
        return schemas.OffloadPlanPreview(
            owner_table=owner_table,
            target_owner="sh",
            target_table="sales",
            offload_mode="INCREMENTAL",
            offload_type="RANGE",
            nothing_to_offload=False,
            partition_names=["SALES_Q1"],
            chunk_count=1,
            estimated_row_count=50,
            estimated_size_bytes=512,
            transport_method="SPARK",
            staging_format="PARQUET",
            ingest_strategy="LOAD_TABLE",
            create_backend_table=False,
            create_table_ddl=[],
            alter_table_ddl=["ALTER TABLE sh.sales ADD PARTITION"],
            frontend_where_clause="TIME_ID < DATE '2025-01-01'",
            notices=[],
            confirmation_challenge=challenge,
        )

    def synchronize_schema(self, data: schemas.SchemaSyncRequest) -> schemas.SchemaSyncExecutionResult:
        owner_table = data.owner_table.strip().upper()
        return schemas.SchemaSyncExecutionResult(
            owner_table=owner_table,
            backend="BIGQUERY",
            has_drift=True,
            applied=bool(data.execute),
            added_columns=["PROMO_CODE"],
            widened_columns=[],
            ddl_statements=["ALTER TABLE `sh.sales` ADD COLUMN `PROMO_CODE` STRING"],
            warnings=[],
        )

    def validate_table(self, data: schemas.ValidateTableRequest) -> schemas.ValidationResultSummary:
        return schemas.ValidationResultSummary(
            owner_table=data.owner_table.strip().upper(),
            passed=True,
            execute=bool(data.execute),
            aggregate_functions=list(data.aggregate_functions or ["COUNT"]),
            safe_boundary_applied=not data.skip_boundary_check,
            summary_message="Validation succeeded.",
            differing_rows=[],
        )


@pytest.mark.anyio
async def test_mcp_2026_07_28_discover_catalog_and_openapi_hygiene() -> None:
    """Verify server/discover, well-known discovery, full catalog endpoints, prompts/get, and OpenAPI exclusions."""
    store = make_fake_oracle_job_store()
    with patch.object(app_module, "_default_job_store", store):
        app = create_app(dependencies=_contract_dependencies())
        async with _NativeAppClient(app) as client:
            get_mcp = await client.get("/mcp")
            assert get_mcp.status == 405
            del_mcp = await client.delete("/mcp")
            assert del_mcp.status == 405
            well_known = await client.get("/.well-known/mcp.json")
            assert well_known.status == 200
            well_known_doc = decode_json(well_known.body)
            assert well_known_doc["protocolVersion"] == MCP_PROTOCOL_VERSION
            assert well_known_doc["server"] == "goe-listener"
            assert well_known_doc["endpoint"] == "/mcp"

            legacy_well_known = await client.get("/.well-known/mcp-server.json")
            assert legacy_well_known.status == 404

            discover_resp = await _post_mcp(client, "server/discover", req_id=1)
            assert discover_resp.status == 200
            discover_result = decode_json(discover_resp.body)["result"]
            assert MCP_PROTOCOL_VERSION in discover_result["supportedVersions"]
            assert discover_result["instructions"]
            caps = discover_result["capabilities"]
            assert "tools" in caps
            assert "resources" in caps
            assert "prompts" in caps
            assert "io.modelcontextprotocol/tasks" in caps["extensions"]
            assert caps["extensions"]["io.modelcontextprotocol/skills"] == {"directoryRead": True}

            tools_resp = await _post_mcp(client, "tools/list", req_id=2)
            tool_names = {entry["name"] for entry in decode_json(tools_resp.body)["result"]["tools"]}
            assert "health_check" not in tool_names
            assert {
                "check_connectivity",
                "get_listener_config",
                "generate_status_report",
                "invalidate_listener_cache",
                "get_offloadable_schemas",
                "get_offloadable_tables",
                "get_table_columns",
                "get_table_partitions",
                "get_table_offload_status",
                "preview_schema_drift",
                "get_table_offload_metadata",
                "get_command_executions",
                "get_command_execution",
                "get_command_execution_log",
                "get_execution_log_link",
                "list_offload_jobs",
                "get_offload_job",
                "preview_offload_plan",
                "execute_offload",
                "present_table",
                "validate_table",
                "apply_schema_sync",
                "cancel_offload_job",
            }.issubset(tool_names)

            res_resp = await _post_mcp(client, "resources/list", req_id=3)
            res_uris = {entry["uri"] for entry in decode_json(res_resp.body)["result"]["resources"]}
            assert {
                "goe://system/status",
                "goe://system/connectivity",
                "goe://system/config",
                "goe://reports/status",
                "goe://schemas",
                "goe://executions",
                "goe://jobs",
                "skill://goe-offload-operations/SKILL.md",
                "skill://goe-diagnostics-and-recovery/SKILL.md",
                "skill://goe-schema-drift-and-validation/SKILL.md",
            }.issubset(res_uris)

            tmpl_resp = await _post_mcp(client, "resources/templates/list", req_id=4)
            templates = {entry["uriTemplate"] for entry in decode_json(tmpl_resp.body)["result"]["resourceTemplates"]}
            assert {
                "goe://reports/status/{schema_filter}",
                "goe://schemas/{schema_name}/tables",
                "goe://schemas/{schema_name}/{table_name}/columns",
                "goe://schemas/{schema_name}/{table_name}/partitions",
                "goe://schemas/{schema_name}/{table_name}/status",
                "goe://schemas/{schema_name}/{table_name}/drift",
                "goe://schemas/{schema_name}/{table_name}/metadata",
                "goe://executions/{execution_id}",
                "goe://executions/{execution_id}/log",
                "goe://jobs/{execution_id}",
            }.issubset(templates)

            prompts_resp = await _post_mcp(client, "prompts/list", req_id=5)
            prompt_names = {entry["name"] for entry in decode_json(prompts_resp.body)["result"]["prompts"]}
            assert {
                "plan_table_offload",
                "diagnose_failed_execution",
                "reconcile_schema_drift",
                "audit_schema_readiness",
            }.issubset(prompt_names)

            prompt_get_resp = await _post_mcp(
                client,
                "prompts/get",
                req_id=6,
                mcp_name="plan_table_offload",
                extra_params={
                    "name": "plan_table_offload",
                    "arguments": {"schema_name": "SH", "table_name": "SALES"},
                },
            )
            assert prompt_get_resp.status == 200
            prompt_text = decode_json(prompt_get_resp.body)["result"]["messages"][0]["content"]["text"]
            assert "SH.SALES" in prompt_text
            assert "preview_offload_plan" in prompt_text

            skills_resp = await _post_mcp(client, "skills/list", req_id=7)
            skill_uris = {entry["uri"] for entry in decode_json(skills_resp.body)["result"]["skills"]}
            assert {
                "skill://goe-offload-operations/SKILL.md",
                "skill://goe-diagnostics-and-recovery/SKILL.md",
                "skill://goe-schema-drift-and-validation/SKILL.md",
            } == skill_uris

            openapi_resp = await client.get("/schema/openapi.json")
            assert openapi_resp.status == 200
            paths = decode_json(openapi_resp.body)["paths"]
            assert "/mcp" not in paths
            assert "/.well-known/mcp.json" not in paths
            assert not any(path.startswith("/api/prompts") for path in paths)
            assert not any(path.startswith("/api/_mcp/resources") for path in paths)
            assert "/api/system/status" in paths
            assert "/api/orchestration/offload" in paths


@pytest.mark.anyio
async def test_mcp_end_to_end_dba_workflows_tasks_and_rest_compat() -> None:
    """Verify preview, MRTR/token execute, tasks/get, cancel, drift/sync, validate, and direct REST parity."""
    store = make_fake_oracle_job_store()
    gate = ConfirmationGate()
    with patch.object(app_module, "_default_job_store", store):
        deps = _contract_dependencies()
        deps["confirmation_gate"] = Provider.value(gate, key="confirmation_gate", scope="app")
        app = create_app(dependencies=deps)
        async with _NativeAppClient(app) as client:
            preview_resp = await _post_mcp(
                client,
                "tools/call",
                req_id=10,
                mcp_name="preview_offload_plan",
                extra_params={
                    "name": "preview_offload_plan",
                    "arguments": {"data": {"owner_table": "SH.SALES", "execute": False}},
                },
            )
            assert preview_resp.status == 200
            preview_body = decode_json(decode_json(preview_resp.body)["result"]["content"][0]["text"])
            preview_token = preview_body["confirmation_challenge"]["confirmation_token"]

            mrtr_round1 = await _post_mcp(
                client,
                "tools/call",
                req_id=11,
                mcp_name="execute_offload",
                client_capabilities={"elicitation": {"form": {}}},
                extra_params={
                    "name": "execute_offload",
                    "arguments": {"data": {"owner_table": "SH.SALES", "execute": True}},
                },
            )
            assert mrtr_round1.status == 200
            r1_result = decode_json(mrtr_round1.body)["result"]
            assert r1_result["resultType"] == "input_required"
            request_state = r1_result["requestState"]
            assert store.get_active_job_for_table("SH.SALES") is None

            mrtr_round2 = await _post_mcp(
                client,
                "tools/call",
                req_id=12,
                mcp_name="execute_offload",
                client_capabilities={"elicitation": {"form": {}}},
                extra_params={
                    "name": "execute_offload",
                    "arguments": {"data": {"owner_table": "SH.SALES", "execute": True}},
                    "requestState": request_state,
                    "inputResponses": {"confirm": {"action": "accept", "content": {"confirm": True}}},
                },
            )
            assert mrtr_round2.status == 200
            r2_result = decode_json(mrtr_round2.body)["result"]
            scheduled_1 = r2_result["structuredContent"]
            exec_id_1 = scheduled_1["execution_id"]
            assert scheduled_1["status"] == "QUEUED"

            dry_run_offload = await _post_mcp(
                client,
                "tools/call",
                req_id=13,
                mcp_name="execute_offload",
                extra_params={
                    "name": "execute_offload",
                    "arguments": {"data": {"owner_table": "SH.DRY_CONTRACT", "execute": False}},
                },
            )
            assert dry_run_offload.status == 200
            dry_scheduled = decode_json(dry_run_offload.body)["result"]["structuredContent"]
            assert dry_scheduled["status"] == "QUEUED"

            job_read_1 = await _post_mcp(
                client,
                "resources/read",
                req_id=14,
                mcp_name=f"goe://jobs/{exec_id_1}",
                extra_params={"uri": f"goe://jobs/{exec_id_1}"},
            )
            assert job_read_1.status == 200
            job_data_1 = decode_json(decode_json(job_read_1.body)["result"]["contents"][0]["text"])
            assert job_data_1["status"] == "PENDING"

            unconfirmed_cancel = await _post_mcp(
                client,
                "tools/call",
                req_id=15,
                mcp_name="cancel_offload_job",
                client_capabilities={"elicitation": {"form": {}}},
                extra_params={"name": "cancel_offload_job", "arguments": {"execution_id": exec_id_1}},
            )
            assert unconfirmed_cancel.status == 200
            assert decode_json(unconfirmed_cancel.body)["result"]["resultType"] == "input_required"

            cancel_challenge = gate.issue_challenge(
                tool_name="cancel_offload_job",
                owner_table=exec_id_1,
                payload={"execution_id": exec_id_1},
            )
            cancel_resp = await _post_mcp(
                client,
                "tools/call",
                req_id=16,
                mcp_name="cancel_offload_job",
                extra_params={
                    "name": "cancel_offload_job",
                    "arguments": {
                        "execution_id": exec_id_1,
                        "confirmation_token": cancel_challenge.confirmation_token,
                    },
                },
            )
            assert cancel_resp.status == 200
            cancelled_job = decode_json(decode_json(cancel_resp.body)["result"]["content"][0]["text"])
            assert cancelled_job["status"] == "CANCELLED"

            inv_unconfirmed = await _post_mcp(
                client,
                "tools/call",
                req_id=161,
                mcp_name="invalidate_listener_cache",
                client_capabilities={"elicitation": {"form": {}}},
                extra_params={
                    "name": "invalidate_listener_cache",
                    "arguments": {"data": {"prefix": "tables:SH:SALES"}},
                },
            )
            assert inv_unconfirmed.status == 200
            inv_r1 = decode_json(inv_unconfirmed.body)["result"]
            assert inv_r1["resultType"] == "input_required"

            inv_confirmed = await _post_mcp(
                client,
                "tools/call",
                req_id=162,
                mcp_name="invalidate_listener_cache",
                client_capabilities={"elicitation": {"form": {}}},
                extra_params={
                    "name": "invalidate_listener_cache",
                    "arguments": {"data": {"prefix": "tables:SH:SALES"}},
                    "requestState": inv_r1["requestState"],
                    "inputResponses": {"confirm": {"action": "accept", "content": {"confirm": True}}},
                },
            )
            assert inv_confirmed.status == 200
            assert decode_json(inv_confirmed.body)["result"]["isError"] is False

            token_exec = await _post_mcp(
                client,
                "tools/call",
                req_id=17,
                mcp_name="execute_offload",
                extra_params={
                    "name": "execute_offload",
                    "arguments": {
                        "data": {
                            "owner_table": "SH.SALES",
                            "execute": True,
                            "confirmation_token": preview_token,
                        }
                    },
                },
            )
            assert token_exec.status == 200
            scheduled_2 = decode_json(token_exec.body)["result"]["structuredContent"]
            exec_id_2 = scheduled_2["execution_id"]
            rest_cancel = await client.post(f"/api/orchestration/executions/{exec_id_2}/cancel/")
            assert rest_cancel.status == 200

            drift_resp = await _post_mcp(
                client,
                "resources/read",
                req_id=18,
                mcp_name="goe://schemas/SH/SALES/drift",
                extra_params={"uri": "goe://schemas/SH/SALES/drift"},
            )
            assert drift_resp.status == 200
            drift_data = decode_json(decode_json(drift_resp.body)["result"]["contents"][0]["text"])
            sync_token = drift_data["confirmation_challenge"]["confirmation_token"]

            sync_resp = await _post_mcp(
                client,
                "tools/call",
                req_id=19,
                mcp_name="apply_schema_sync",
                extra_params={
                    "name": "apply_schema_sync",
                    "arguments": {
                        "data": {
                            "owner_table": "SH.SALES",
                            "execute": True,
                            "confirmation_token": sync_token,
                        }
                    },
                },
            )
            assert sync_resp.status == 200
            sync_body = decode_json(decode_json(sync_resp.body)["result"]["content"][0]["text"])
            assert sync_body["applied"] is True
            assert sync_body["added_columns"] == ["PROMO_CODE"]

            val_resp = await _post_mcp(
                client,
                "tools/call",
                req_id=20,
                mcp_name="validate_table",
                extra_params={
                    "name": "validate_table",
                    "arguments": {"data": {"owner_table": "SH.SALES", "execute": True}},
                },
            )
            assert val_resp.status == 200
            val_body = decode_json(decode_json(val_resp.body)["result"]["content"][0]["text"])
            assert val_body["passed"] is True

            task_create = await _post_mcp(
                client,
                "tools/call",
                req_id=21,
                mcp_name="get_offloadable_schemas",
                client_capabilities={"extensions": {"io.modelcontextprotocol/tasks": {}}},
                extra_params={"name": "get_offloadable_schemas", "arguments": {}},
            )
            assert task_create.status == 200
            task_result = decode_json(task_create.body)["result"]
            assert task_result["resultType"] == "task"
            task_id = task_result["taskId"]

            completed_task: dict[str, Any] | None = None
            for attempt in range(50):
                poll_resp = await _post_mcp(
                    client,
                    "tasks/get",
                    req_id=30 + attempt,
                    mcp_name=task_id,
                    client_capabilities={"extensions": {"io.modelcontextprotocol/tasks": {}}},
                    extra_params={"taskId": task_id},
                )
                assert poll_resp.status == 200
                poll_body = decode_json(poll_resp.body)["result"]
                if poll_body["status"] == "completed":
                    completed_task = poll_body
                    break
                await asyncio.sleep(0.02)
            assert completed_task is not None
            assert completed_task["result"]["isError"] is False
            assert completed_task["result"]["structuredContent"]["count"] == 1

            rest_offload = await client.post(
                "/api/orchestration/offload/",
                json={"owner_table": "SH.CUSTOMERS", "execute": True},
            )
            assert rest_offload.status in (200, 201)
            assert decode_json(rest_offload.body)["status"] == "QUEUED"

            rest_sync = await client.post(
                "/api/orchestration/sync/",
                json={"owner_table": "SH.CUSTOMERS", "execute": True},
            )
            assert rest_sync.status in (200, 201)
            assert decode_json(rest_sync.body)["applied"] is True


@pytest.mark.anyio
async def test_mcp_negative_refusal_paths() -> None:
    """Verify 401 auth refusal, tampered confirmation refusal, invalid cursor -32602, and active-table conflict."""
    store = make_fake_oracle_job_store()
    secured = msgspec.structs.replace(settings, shared_token="contract-secret")
    with (
        patch.object(app_module, "_default_job_store", store),
        patch("goe.listener.security.settings", secured),
    ):
        app = create_app(dependencies=_contract_dependencies())
        async with _NativeAppClient(app) as client:
            assert (await client.get("/api/system/status/")).status == 200
            assert (await client.head("/api/system/status/")).status == 200
            assert (await client.get("/.well-known/mcp.json")).status == 200
            assert (await client.get("/docs")).status == 200
            assert (await client.get("/schema")).status == 200
            assert (await client.get("/schema/swagger")).status == 200
            assert (await client.get("/schema/openapi.json")).status == 200

            unauth_cfg = await client.get("/api/system/config/")
            assert unauth_cfg.status == 401
            unauth_mcp = await _post_mcp(client, "tools/list", req_id=1)
            assert unauth_mcp.status == 401

            wrong_url, wrong_headers, wrong_json = _rpc_parts("tools/list", req_id=2)
            wrong_headers["x-goe-console-key"] = "wrong-token"
            wrong_mcp = await client.post(wrong_url, headers=wrong_headers, json=wrong_json)
            assert wrong_mcp.status == 401

            auth_headers = {"x-goe-console-key": "contract-secret"}

            tampered_url, tampered_hdrs, tampered_json = _rpc_parts(
                "tools/call",
                req_id=3,
                mcp_name="execute_offload",
                extra_params={
                    "name": "execute_offload",
                    "arguments": {
                        "data": {
                            "owner_table": "SH.SALES",
                            "execute": True,
                            "confirmation_token": "9999999999.invalidhmac",
                        }
                    },
                },
            )
            tampered_resp = await client.post(
                tampered_url,
                headers={**tampered_hdrs, **auth_headers},
                json=tampered_json,
            )
            assert tampered_resp.status == 400
            assert decode_json(tampered_resp.body)["error"]["code"] == -32021
            assert store.list_jobs() == []

            tampered_elicitation_url, tampered_elicitation_hdrs, tampered_elicitation_json = _rpc_parts(
                "tools/call",
                req_id=31,
                mcp_name="execute_offload",
                client_capabilities={"elicitation": {"form": {}}},
                extra_params={
                    "name": "execute_offload",
                    "arguments": {
                        "data": {
                            "owner_table": "SH.SALES",
                            "execute": True,
                            "confirmation_token": "9999999999.invalidhmac",
                        }
                    },
                },
            )
            tampered_elicitation_resp = await client.post(
                tampered_elicitation_url,
                headers={**tampered_elicitation_hdrs, **auth_headers},
                json=tampered_elicitation_json,
            )
            assert tampered_elicitation_resp.status == 200
            assert decode_json(tampered_elicitation_resp.body)["result"]["resultType"] == "input_required"
            assert store.list_jobs() == []

            cursor_url, cursor_hdrs, cursor_json = _rpc_parts(
                "tools/list",
                req_id=4,
                extra_params={"cursor": "!!!not-a-valid-cursor!!!"},
            )
            cursor_resp = await client.post(
                cursor_url,
                headers={**cursor_hdrs, **auth_headers},
                json=cursor_json,
            )
            assert decode_json(cursor_resp.body)["error"]["code"] == -32602

            await client.post(
                "/api/orchestration/offload/",
                headers=auth_headers,
                json={"owner_table": "SH.SALES", "execute": True},
            )
            gate = app_module.get_confirmation_gate()
            dup_challenge = gate.issue_challenge(
                tool_name="execute_offload",
                owner_table="SH.SALES",
                payload={"owner_table": "SH.SALES", "execute": True},
            )
            dup_url, dup_hdrs, dup_json = _rpc_parts(
                "tools/call",
                req_id=5,
                mcp_name="execute_offload",
                extra_params={
                    "name": "execute_offload",
                    "arguments": {
                        "data": {
                            "owner_table": "SH.SALES",
                            "execute": True,
                            "confirmation_token": dup_challenge.confirmation_token,
                        }
                    },
                },
            )
            dup_resp = await client.post(dup_url, headers={**dup_hdrs, **auth_headers}, json=dup_json)
            assert dup_resp.status == 200
            assert decode_json(dup_resp.body)["result"]["isError"] is True


@pytest.mark.anyio
async def test_mcp_run_stdio_server_contract() -> None:
    """Verify run_stdio_server dispatches discovery, tools/list, resources/read, prompts/get, and refusals."""
    store = make_fake_oracle_job_store()
    with patch.object(app_module, "_default_job_store", store):
        app = create_app(dependencies=_contract_dependencies())
        async with _NativeAppClient(app):
            frames = [
                encode_json_bytes(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "server/discover",
                        "params": {"_meta": {"io.modelcontextprotocol/protocolVersion": MCP_PROTOCOL_VERSION}},
                    }
                )
                + b"\n",
                encode_json_bytes(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "resources/read",
                        "params": {
                            "uri": "goe://system/status",
                            "_meta": {"io.modelcontextprotocol/protocolVersion": MCP_PROTOCOL_VERSION},
                        },
                    }
                )
                + b"\n",
                encode_json_bytes(
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "prompts/get",
                        "params": {
                            "name": "plan_table_offload",
                            "arguments": {"schema_name": "SH", "table_name": "SALES"},
                            "_meta": {"io.modelcontextprotocol/protocolVersion": MCP_PROTOCOL_VERSION},
                        },
                    }
                )
                + b"\n",
                encode_json_bytes(
                    {
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "tools/call",
                        "params": {
                            "name": "execute_offload",
                            "arguments": {"data": {"owner_table": "SH.SALES", "execute": True}},
                            "_meta": {"io.modelcontextprotocol/protocolVersion": MCP_PROTOCOL_VERSION},
                        },
                    }
                )
                + b"\n",
            ]

            async def _stdin_lines() -> AsyncIterator[bytes]:
                for frame in frames:
                    yield frame

            emitted: list[bytes] = []

            async def _capture_stdout(payload: bytes) -> None:
                emitted.append(bytes(payload))

            mcp_service = app.state["mcp_service"]
            exit_code = await run_stdio_server(
                mcp_service,
                stdin=_stdin_lines(),
                stdout=_capture_stdout,
                context=AgentContext(
                    session_id="stdio-smoke",
                    identity=CallerIdentity(user_id="dba-smoke", auth_scheme="connection"),
                ),
            )
            assert exit_code == 0
            assert len(emitted) == 4
            by_id = {decode_json(raw)["id"]: decode_json(raw) for raw in emitted}
            assert by_id[1]["result"]["protocolVersion"] == MCP_PROTOCOL_VERSION
            assert by_id[1]["result"]["serverInfo"]["name"] == "goe-listener"
            assert by_id[1]["result"]["counts"]["tools"] >= 23
            status_payload = decode_json(by_id[2]["result"]["contents"][0]["text"])
            assert status_payload["status"] == "OK"
            prompt_payload = by_id[3]["result"]["messages"][0]["content"]["text"]
            assert "SH.SALES" in prompt_payload
            assert by_id[4]["error"]["code"] == -32602
            assert store.list_jobs() == []


class _NativeAppClient:
    """In-process native Vertebra HTTP dispatcher with full startup and shutdown lifecycle."""

    def __init__(self, app: Vertebra) -> None:
        self._app = app
        self._table = RouterTable()
        self._route_by_key: dict[tuple[str, str], Any] = {}
        self._methods_by_path: dict[str, set[str]] = {}
        self._specs: dict[tuple[str, str], Any] = {}
        for route in app.routes:
            method_upper = route.method.upper()
            self._table.add_route(method_upper, route.path, route.handler)
            key = (method_upper, route.path)
            self._route_by_key[key] = route
            self._methods_by_path.setdefault(route.path, set()).add(method_upper)

    async def __aenter__(self) -> _NativeAppClient:
        await self._app.startup()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self._app.shutdown()

    async def get(self, path: str, *, headers: Mapping[str, str] | None = None) -> Response:
        """Dispatch an HTTP GET request."""
        return await self.request("GET", path, headers=headers)

    async def head(self, path: str, *, headers: Mapping[str, str] | None = None) -> Response:
        """Dispatch an HTTP HEAD request."""
        return await self.request("HEAD", path, headers=headers)

    async def delete(self, path: str, *, headers: Mapping[str, str] | None = None) -> Response:
        """Dispatch an HTTP DELETE request."""
        return await self.request("DELETE", path, headers=headers)

    async def post(
        self,
        path: str,
        *,
        headers: Mapping[str, str] | None = None,
        json: Any | None = None,
    ) -> Response:
        """Dispatch an HTTP POST request."""
        return await self.request("POST", path, headers=headers, json=json)

    async def request(
        self,
        method: str,
        path: str,
        *,
        headers: Mapping[str, str] | None = None,
        json: Any | None = None,
    ) -> Response:
        """Dispatch one native Vertebra HTTP request with guards, DI, exception handlers, and before_send."""
        method_upper = method.upper()
        normalized_path = path.rstrip("/") or "/"
        req_headers = list(headers.items()) if headers else []
        body_bytes = b""
        if json is not None:
            body_bytes = encode_json_bytes(json)
            if not any(name.lower() == "content-type" for name, _ in req_headers):
                req_headers.append(("content-type", "application/json"))
        exc_ctx = ExceptionDispatchContext(
            exception_handlers=self._app.exception_handlers,
            after_exception=self._app.after_exception,
            before_send=self._app.before_send,
        )

        match = self._table.match_with_params(method_upper, normalized_path)
        if match is None:
            req = Request.from_parts(method_upper, path, body=body_bytes, headers=req_headers)
            exc: Exception = (
                MethodNotAllowedException(detail=f"Method {method_upper} not allowed")
                if normalized_path in self._methods_by_path
                else NotFoundException(detail=f"Route {path} not found")
            )
            unmatched: Response = await handle_exception_async(exc, req, exc_ctx)
            return unmatched

        extracted, path_params = match
        key = (extracted.method, extracted.path_template)
        matched_route = self._route_by_key[key]
        req = Request.from_parts(
            method_upper,
            path,
            body=body_bytes,
            headers=req_headers,
            path_params={k: str(v) for k, v in path_params.items()},
        )
        spec = self._specs.get(key)
        if spec is None:
            spec = compile_handler_spec(
                matched_route.handler,
                route=matched_route,
                di_registry=self._app.di_registry,
                app_di_context=self._app.app_di_context,
            )
            self._specs[key] = spec

        try:
            raw = spec.invoker(req)
            if inspect.isawaitable(raw):
                raw = await raw
            if isinstance(raw, Response):
                response = raw
            elif isinstance(raw, tuple) and len(raw) == 3:
                status_code, resp_headers, resp_body = raw
                hdr_list = list(resp_headers.items()) if isinstance(resp_headers, Mapping) else list(resp_headers)
                response = Response(
                    status=int(status_code),
                    body=bytes(resp_body),
                    headers=hdr_list,
                    request_id=req.request_id,
                )
            elif raw is None or method_upper == "HEAD":
                response = Response(status=matched_route.status_code, body=b"", headers=[], request_id=req.request_id)
            else:
                response = Response(
                    status=matched_route.status_code,
                    body=encode_json_bytes(raw),
                    headers=[("content-type", "application/json")],
                    request_id=req.request_id,
                )
            final_resp: Response = await apply_before_send_async(response, req, self._app.before_send)
            return final_resp
        except Exception as exc:
            handled: Response = await handle_exception_async(exc, req, exc_ctx)
            return handled


def _provide_system_service() -> SystemService:
    """Return the contract test SystemService double."""
    return _ContractSystemService()


def _provide_operations_service() -> ListenerOperationsService:
    """Return the contract test ListenerOperationsService double."""
    return _ContractOperationsService()


def _contract_dependencies() -> dict[str, Any]:
    """Return native Vertebra DI overrides for the contract test suite."""
    return {
        "system_service": Provider(_provide_system_service, key="system_service", scope="app"),
        "operations_service": Provider(_provide_operations_service, key="operations_service", scope="app"),
        "listener_cache": Provider.value(ListenerCache(cache_url="memory://"), key="listener_cache", scope="app"),
    }


async def _post_mcp(
    client: _NativeAppClient,
    method: str,
    *,
    req_id: int,
    mcp_name: str | None = None,
    client_capabilities: dict[str, Any] | None = None,
    extra_params: dict[str, Any] | None = None,
    extra_meta: dict[str, Any] | None = None,
) -> Response:
    """Send a JSON-RPC 2.0 POST request to /mcp via _NativeAppClient."""
    url, headers, payload = _rpc_parts(
        method,
        req_id=req_id,
        mcp_name=mcp_name,
        client_capabilities=client_capabilities,
        extra_params=extra_params,
        extra_meta=extra_meta,
    )
    return await client.post(url, headers=headers, json=payload)


def _rpc_parts(
    method: str,
    *,
    req_id: int,
    mcp_name: str | None = None,
    client_capabilities: dict[str, Any] | None = None,
    extra_params: dict[str, Any] | None = None,
    extra_meta: dict[str, Any] | None = None,
) -> tuple[str, dict[str, str], dict[str, Any]]:
    """Construct (/mcp, headers, json_payload) for a stateless MCP 2026-07-28 request."""
    meta: dict[str, Any] = {
        "io.modelcontextprotocol/protocolVersion": MCP_PROTOCOL_VERSION,
        "io.modelcontextprotocol/clientCapabilities": client_capabilities or {},
    }
    if extra_meta:
        meta.update(extra_meta)
    params: dict[str, Any] = {"_meta": meta}
    if extra_params:
        params.update(extra_params)
    headers: dict[str, str] = {
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": MCP_PROTOCOL_VERSION,
        "Mcp-Method": method,
    }
    if mcp_name is not None:
        headers["Mcp-Name"] = mcp_name
    payload = {
        "jsonrpc": "2.0",
        "id": req_id,
        "method": method,
        "params": params,
    }
    return "/mcp", headers, payload
