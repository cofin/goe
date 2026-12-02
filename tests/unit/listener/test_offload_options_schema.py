# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for Listener OffloadOptions, PresentTableRequest, ListenerConfig, and ColumnDetail schemas."""

from __future__ import annotations

import importlib
import importlib.util
import inspect
import sys
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from vertebra import HTTPException, ProblemDetailsPlugin, Provider, Vertebra
from vertebra._vertebra import Request, Response
from vertebra.server._dispatch import compile_handler_spec
from vertebra.server._exception_policy import (
    ExceptionDispatchContext,
    apply_before_send_async,
    handle_exception_async,
)
from vertebra.server._routing import RouterTable

from goe.config.options import (
    EXPECTED_OFFLOAD_ARGS,
    LISTENER_OFFLOAD_CSV_ALIASES,
    LISTENER_OFFLOAD_RENAME_ALIASES,
    OffloadOperationOptions,
)
from goe.listener.exceptions import generic_exception_handler, http_exception_handler
from goe.listener.schemas import (
    CacheInvalidationRequest,
    CacheInvalidationResponse,
    ColumnDetail,
    ListenerConfig,
    OffloadOptions,
    PresentTableRequest,
)
from goe.serializers import decode_json, encode_json_bytes
from tests.unit.listener.conftest import make_fake_oracle_job_store

_REPO_ROOT = Path(__file__).resolve().parents[3]
_CONTROLLERS_DIR = _REPO_ROOT / "src" / "goe" / "listener" / "controllers"


class _OrchestrationLoader:
    """Load OrchestrationController cleanly without litestar dependencies."""

    @staticmethod
    def load() -> type[Any]:
        """Import OrchestrationController, isolating unmigrated mcp.py when needed."""
        try:
            mod = importlib.import_module("goe.listener.controllers.orchestration")
            return mod.OrchestrationController
        except ModuleNotFoundError:
            placeholder_names = (
                "goe.listener.mcp",
                "goe.listener.services",
                "goe.listener.services.system",
                "goe.listener.services.operations",
            )
            saved_modules: dict[str, ModuleType | None] = {name: sys.modules.get(name) for name in placeholder_names}
            try:
                mcp_stub = ModuleType("goe.listener.mcp")
                mcp_stub.READ_ONLY_TOOL_ANNOTATIONS = {"readOnlyHint": True}  # type: ignore[attr-defined]
                mcp_stub.DESTRUCTIVE_TOOL_ANNOTATIONS = {"destructiveHint": True}  # type: ignore[attr-defined]
                mcp_stub.IDEMPOTENT_MUTATION_ANNOTATIONS = {"idempotentHint": True}  # type: ignore[attr-defined]

                class _GateStub:
                    pass

                mcp_stub.ConfirmationGate = _GateStub  # type: ignore[attr-defined]
                sys.modules["goe.listener.mcp"] = mcp_stub

                services_pkg = ModuleType("goe.listener.services")
                services_pkg.__path__ = []
                sys.modules["goe.listener.services"] = services_pkg

                sys_mod = ModuleType("goe.listener.services.system")

                class _SysStub:
                    pass

                sys_mod.SystemService = _SysStub  # type: ignore[attr-defined]
                sys.modules["goe.listener.services.system"] = sys_mod

                ops_mod = ModuleType("goe.listener.services.operations")

                class _OpsStub:
                    pass

                ops_mod.ListenerOperationsService = _OpsStub  # type: ignore[attr-defined]
                sys.modules["goe.listener.services.operations"] = ops_mod

                spec = importlib.util.spec_from_file_location(
                    "_test_schema_orchestration_controller",
                    _CONTROLLERS_DIR / "orchestration.py",
                )
                assert spec is not None and spec.loader is not None
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                return module.OrchestrationController
            finally:
                for name, original in saved_modules.items():
                    if original is None:
                        sys.modules.pop(name, None)
                    else:
                        sys.modules[name] = original


OrchestrationController = _OrchestrationLoader.load()


def test_offload_options_canonical_keys_and_older_than_days_normalization() -> None:
    """Verify OffloadOptions accepts canonical EXPECTED_OFFLOAD_ARGS fields and normalizes older_than_days to str."""
    opts = OffloadOptions(
        owner_table="SH.SALES",
        execute=False,
        reset_backend_table=True,
        target_owner_name="prod_sh.sales",
        older_than_days=30,
    )
    params = opts.to_params_dict()
    assert set(params.keys()).issubset(set(EXPECTED_OFFLOAD_ARGS))
    assert params["owner_table"] == "SH.SALES"
    assert params["execute"] is False
    assert params["reset_backend_table"] is True
    assert params["target_owner_name"] == "prod_sh.sales"
    assert params["older_than_days"] == "30"


def test_offload_options_alias_normalization() -> None:
    """Verify OffloadOptions.to_params_dict() normalizes legacy alias fields to canonical EXPECTED_OFFLOAD_ARGS keys."""
    opts = OffloadOptions(
        owner_table="SH.SALES",
        target_table_name="prod_sh.sales",
        partitions=["P1", "P2"],
        bucket_hash_column="PROD_ID",
        sort_columns=["TIME_ID", "CHANNEL_ID"],
        partition_functions=["PF1"],
        offload_chunk_count=4,
        allow_floating_point=True,
        compress_backend_table=True,
        replace_hybrid_view=True,
        quiet=True,
        verbose=True,
    )
    params = opts.to_params_dict()
    assert set(params.keys()).issubset(set(EXPECTED_OFFLOAD_ARGS))
    assert params["target_owner_name"] == "prod_sh.sales"
    assert params["partition_names_csv"] == "P1,P2"
    assert params["bucket_hash_col"] == "PROD_ID"
    assert params["sort_columns_csv"] == "TIME_ID,CHANNEL_ID"
    assert params["offload_partition_functions"] == "PF1"
    assert params["max_offload_chunk_count"] == 4
    assert params["allow_floating_point_conversions"] is True
    assert params["compress_load_table"] is True
    assert params["reset_hybrid_view"] is True
    assert "quiet" not in params
    assert "verbose" not in params


def test_offload_options_subpartitions_normalization() -> None:
    """Verify OffloadOptions.to_params_dict() maps subpartitions to partition_names_csv and offload_by_subpartition."""
    opts = OffloadOptions(
        owner_table="SH.SALES",
        subpartitions=["SP1", "SP2"],
    )
    params = opts.to_params_dict()
    assert set(params.keys()).issubset(set(EXPECTED_OFFLOAD_ARGS))
    assert params["partition_names_csv"] == "SP1,SP2"
    assert params["offload_by_subpartition"] is True


@pytest.mark.anyio
@patch("goe.listener.utils.orchestrate.check_for_running_command")
async def test_orchestration_post_offload_passes_only_expected_offload_args(mock_check: MagicMock) -> None:
    """Verify POST /api/orchestration/offload/ passes only EXPECTED_OFFLOAD_ARGS keys to JobStore.enqueue."""
    store = make_fake_oracle_job_store()
    app = Vertebra(
        plugins=[ProblemDetailsPlugin()],
        dependencies={
            "job_store": Provider.value(store, key="job_store", scope="app"),
            "confirmation_gate": Provider.value(MagicMock(), key="confirmation_gate", scope="app"),
        },
        exception_handlers={
            HTTPException: http_exception_handler,
            Exception: generic_exception_handler,
        },
    )
    app.register(OrchestrationController)

    response = await _dispatch_post_json(
        app,
        "/api/orchestration/offload/",
        {
            "owner_table": "SH.SALES",
            "target_table_name": "prod_sh.sales",
            "partitions": ["P1", "P2"],
            "reset_backend_table": True,
            "execute": False,
            "quiet": True,
            "verbose": True,
        },
    )
    assert response.status in (200, 201)
    exec_id = decode_json(response.body)["execution_id"]

    job = store.get_job_by_execution_id(exec_id)
    assert job is not None
    passed_params = job.decode_payload()
    assert set(passed_params.keys()).issubset(set(EXPECTED_OFFLOAD_ARGS))
    assert passed_params["target_owner_name"] == "prod_sh.sales"
    assert passed_params["partition_names_csv"] == "P1,P2"
    assert passed_params["reset_backend_table"] is True
    assert "quiet" not in passed_params
    assert "verbose" not in passed_params


def test_present_table_and_cache_invalidation_dto_contracts() -> None:
    """Verify PresentTableRequest, CacheInvalidationRequest, and CacheInvalidationResponse FrozenBaseStruct DTOs."""
    present_default = PresentTableRequest(owner_table="SH.SALES")
    assert present_default.owner_table == "SH.SALES"
    assert present_default.execute is True
    assert present_default.confirmation_token is None

    present_with_token = PresentTableRequest(owner_table="SH.SALES", execute=False, confirmation_token="tok-123")
    assert present_with_token.execute is False
    assert present_with_token.confirmation_token == "tok-123"

    cache_req = CacheInvalidationRequest(prefix="tables:SH:SALES", confirmation_token="tok-456")
    assert cache_req.prefix == "tables:SH:SALES"
    assert cache_req.confirmation_token == "tok-456"

    cache_resp = CacheInvalidationResponse(evicted=3, prefix="tables:SH:SALES")
    assert cache_resp.evicted == 3
    assert cache_resp.prefix == "tables:SH:SALES"


def test_listener_config_and_column_detail_optional_fields() -> None:
    """Verify ListenerConfig accepts offload/present/prepare_options and ColumnDetail accepts data_precision."""
    cfg = ListenerConfig(
        endpoint_id="ep-1",
        listener_group_id="grp-1",
        db_unique_name="ORCL",
        offload_options={"owner_table": "SH.SALES"},
        present_options={"foo": "bar"},
        prepare_options={"baz": 1},
    )
    assert cfg.offload_options == {"owner_table": "SH.SALES"}
    assert cfg.present_options == {"foo": "bar"}
    assert cfg.prepare_options == {"baz": 1}

    col = ColumnDetail(
        column_name="AMOUNT_SOLD",
        data_type="NUMBER",
        data_precision=10,
        data_scale=2,
    )
    assert col.data_precision == 10
    assert col.data_scale == 2


def test_offload_options_fields_track_expected_offload_args() -> None:
    """Listener REST fields equal the canonical offload keys plus documented aliases."""
    alias_fields = set(LISTENER_OFFLOAD_RENAME_ALIASES) | set(LISTENER_OFFLOAD_CSV_ALIASES) | {"subpartitions"}
    rest_fields = set(OffloadOptions.__struct_fields__) - alias_fields - {"confirmation_token", "quiet", "verbose"}
    assert rest_fields == set(EXPECTED_OFFLOAD_ARGS) - {"operation_name"}


def test_offload_options_to_operation_options_hydrates_canonical_defaults() -> None:
    """OffloadOptions.to_operation_options() hydrates unset fields from OffloadOperationOptions while preserving REST execute=True."""
    opts = OffloadOptions(owner_table="SH.SALES", replace_hybrid_view=True)
    op_opts = opts.to_operation_options()
    assert isinstance(op_opts, OffloadOperationOptions)
    assert op_opts.owner_table == "SH.SALES"
    assert op_opts.execute is True
    assert op_opts.reset_hybrid_view is True
    assert op_opts.reset_backend_table is False
    assert op_opts.reuse_backend_table is False
    assert op_opts.force is False


async def _dispatch_post_json(app: Vertebra, path: str, payload: dict[str, Any]) -> Response:
    """Dispatch a POST JSON request against a native Vertebra app without litestar test clients."""
    normalized_path = path.rstrip("/") or "/"
    table = RouterTable()
    route_by_key: dict[tuple[str, str], Any] = {}
    for route in app.routes:
        table.add_route(route.method, route.path, route.handler)
        route_by_key[(route.method.upper(), route.path)] = route

    match = table.match_with_params("POST", normalized_path)
    assert match is not None
    extracted, path_params = match
    matched_route = route_by_key[(extracted.method, extracted.path_template)]

    req = Request.from_parts(
        "POST",
        path,
        body=encode_json_bytes(payload),
        headers=[("content-type", "application/json")],
        path_params={k: str(v) for k, v in path_params.items()},
    )
    exc_ctx = ExceptionDispatchContext(
        exception_handlers=app.exception_handlers,
        after_exception=app.after_exception,
        before_send=app.before_send,
    )
    spec = compile_handler_spec(
        matched_route.handler,
        route=matched_route,
        di_registry=app.di_registry,
        app_di_context=app.app_di_context,
    )
    try:
        raw = spec.invoker(req)
        if inspect.isawaitable(raw):
            raw = await raw
        if isinstance(raw, Response):
            response = raw
        else:
            response = Response(
                status=matched_route.status_code,
                body=encode_json_bytes(raw),
                headers=[("content-type", "application/json")],
                request_id=req.request_id,
            )
        return await apply_before_send_async(response, req, app.before_send)
    except Exception as exc:
        handled: Response = await handle_exception_async(exc, req, exc_ctx)
        return handled
