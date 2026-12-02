# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Oracle repository service executing named SQL and OFFLOAD_REPO PL/SQL blocks over pooled SQLSpec sessions."""

import logging
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

import msgspec
from sqlspec.adapters.oracledb.core import coerce_large_parameters_sync
from vertebra._oracle import SyncOracleClient
from vertebra.db.adapters.oracle import SyncOracleDriver

from goe.offload.frontend_cache import FrontendCatalogCache, get_frontend_catalog_cache
from goe.offload.offload_constants import (
    BACKEND_DISTRO_CDH,
    BACKEND_DISTRO_GCP,
    BACKEND_DISTRO_MSAZURE,
    BACKEND_DISTRO_SNOWFLAKE,
)
from goe.offload.offload_messages import QUIET, VERBOSE, VVERBOSE, OffloadMessages
from goe.offload.oracle.catalog import OracleTableSnapshot
from goe.orchestration import command_steps, orchestration_constants
from goe.orchestration.execution_id import ExecutionId
from goe.orchestration.models import OffloadSourcePartition
from goe.persistence.models import (
    CommandExecutionRecord,
    CommandStepRecord,
    OffloadMetadata,
    OffloadMetadataRow,
)
from goe.persistence.registry import OracleDatabaseRegistry
from goe.persistence.retry import run_with_session_retry
from goe.persistence.schemas import (
    ColumnDetail,
    CommandExecutionRow,
    CommandExecutionStepRow,
    OffloadableSchemaRow,
    PartitionDetail,
    SchemaTableRow,
    SubPartitionDetail,
)
from goe.persistence.statements import NamedStatements, validate_oracle_identifier
from goe.serializers import encode_json
from goe.typing import FrozenBaseStruct

if TYPE_CHECKING:
    from goe.config.orchestration_config import OrchestrationConfig

__all__ = (
    "ORACLE_REPO_SQL_PATH",
    "OracleRepositoryService",
)

logger = logging.getLogger(__name__)

ORACLE_REPO_SQL_PATH: Final = Path(__file__).resolve().parents[1] / "sql" / "oracle_repo.sql"


class OracleRepositoryService:
    """Pooled SQLSpec repository service for Oracle ``OFFLOAD_REPO`` metadata and execution tracking."""

    def __init__(
        self,
        connection_options: "OrchestrationConfig",
        messages: OffloadMessages | None = None,
        *,
        dry_run: bool = False,
        trace_action: str | None = None,
        registry: OracleDatabaseRegistry | None = None,
        catalog_cache: FrontendCatalogCache | None = None,
    ) -> None:
        assert connection_options
        self._connection_options = connection_options
        self._messages = messages or OffloadMessages(detail=QUIET)
        self._dry_run = dry_run
        self._trace_action = trace_action or self.__class__.__name__
        self._repo_user = str(connection_options.ora_repo_user or "")
        self._registry = registry
        self._catalog_cache = catalog_cache or get_frontend_catalog_cache()
        self._repo_statements: NamedStatements | None = None

    def close(self, force: bool = False) -> None:
        """No-op close hook kept for caller symmetry because sessions are returned per operation."""

    def get_offload_metadata(self, frontend_owner: str, frontend_name: str) -> OffloadMetadata | None:
        """Load offload metadata for ``frontend_owner.frontend_name`` in one round trip from ``offload_metadata_v``."""
        assert frontend_owner and frontend_name
        binds = {
            "frontend_owner": frontend_owner.upper(),
            "frontend_name": frontend_name.upper(),
        }
        sql = self._statements.text("get_offload_metadata")

        def _query() -> OffloadMetadataRow | None:
            with self._adm_registry.adm_session(action=self._trace_action) as driver:
                rows = driver.select(sql, binds, schema_type=OffloadMetadataRow)
                return rows[0] if rows else None

        row = run_with_session_retry(_query)
        return OffloadMetadata.from_repo_row(row) if row is not None else None

    def list_offload_metadata_by_owner(self, frontend_owner: str) -> list[OffloadMetadata]:
        """Return all offload metadata records for ``frontend_owner`` in one round trip."""
        assert frontend_owner
        binds = {"frontend_owner": frontend_owner.upper()}
        sql = self._statements.text("list_offload_metadata_by_owner")

        def _query() -> list[OffloadMetadataRow]:
            with self._adm_registry.adm_session(action=self._trace_action) as driver:
                return driver.select(sql, binds, schema_type=OffloadMetadataRow)

        rows = run_with_session_retry(_query)
        return [OffloadMetadata.from_repo_row(row) for row in rows]

    def set_offload_metadata(self, metadata: OffloadMetadata | dict[str, Any]) -> None:
        """Persist ``metadata`` via an anonymous PL/SQL ``offload_metadata_ot`` constructor block."""
        assert metadata
        model = OffloadMetadata.from_legacy_dict(metadata)
        frontend_owner = model.offloaded_owner.upper()
        frontend_name = model.offloaded_table.upper()
        self._log_call("offload_repo.save_offload_metadata", [frontend_owner, frontend_name, model.as_dict()], VERBOSE)
        if self._dry_run:
            return

        repo_schema = self._quoted_repo_user
        plsql = (
            f"DECLARE\n"
            f"    v_meta {repo_schema}.offload_metadata_ot;\n"
            f"BEGIN\n"
            f"    v_meta := {repo_schema}.offload_metadata_ot(\n"
            f"        :FRONTEND_OBJECT_OWNER,\n"
            f"        :FRONTEND_OBJECT_NAME,\n"
            f"        :BACKEND_OBJECT_OWNER,\n"
            f"        :BACKEND_OBJECT_NAME,\n"
            f"        :OFFLOAD_TYPE,\n"
            f"        :OFFLOAD_RANGE_TYPE,\n"
            f"        :OFFLOAD_KEY,\n"
            f"        :OFFLOAD_HIGH_VALUE,\n"
            f"        :OFFLOAD_PREDICATE_TYPE,\n"
            f"        :OFFLOAD_PREDICATE_VALUE,\n"
            f"        :OFFLOAD_SNAPSHOT,\n"
            f"        :OFFLOAD_HASH_COLUMN,\n"
            f"        :OFFLOAD_SORT_COLUMNS,\n"
            f"        :OFFLOAD_PARTITION_FUNCTIONS,\n"
            f"        :COMMAND_EXECUTION\n"
            f"    );\n"
            f"    {repo_schema}.offload_repo.save_offload_metadata(:frontend_owner, :frontend_name, v_meta);\n"
            f"END;"
        )
        repo_binds = model.to_repo_binds()
        repo_binds["FRONTEND_OBJECT_OWNER"] = frontend_owner
        repo_binds["FRONTEND_OBJECT_NAME"] = frontend_name
        binds: dict[str, Any] = {
            "frontend_owner": frontend_owner,
            "frontend_name": frontend_name,
            **repo_binds,
        }

        def _save() -> None:
            with self._adm_registry.adm_session(action=self._trace_action) as driver:
                conn = driver.connection
                self._execute_plsql(conn, plsql, binds)
                conn.commit()

        run_with_session_retry(_save)
        self._log(f"Saved metadata: {model.as_dict()}", detail=VERBOSE)

    def drop_offload_metadata(self, frontend_owner: str, frontend_name: str) -> None:
        """Delete offload metadata for ``frontend_owner.frontend_name`` via ``offload_repo.delete_offload_metadata``."""
        assert frontend_owner and frontend_name
        owner_upper = frontend_owner.upper()
        name_upper = frontend_name.upper()
        self._log_call("offload_repo.delete_offload_metadata", [owner_upper, name_upper], VERBOSE)
        if self._dry_run:
            return

        repo_schema = self._quoted_repo_user
        plsql = f"BEGIN {repo_schema}.offload_repo.delete_offload_metadata(:frontend_owner, :frontend_name); END;"
        binds = {"frontend_owner": owner_upper, "frontend_name": name_upper}

        def _drop() -> None:
            with self._adm_registry.adm_session(action=self._trace_action) as driver:
                conn = driver.connection
                self._execute_plsql(conn, plsql, binds)
                conn.commit()

        run_with_session_retry(_drop)

    def start_command(
        self,
        execution_id: ExecutionId,
        command_type: str,
        command_input: str | dict[str, Any] | None,
        parameters: dict[str, Any] | None,
    ) -> int | None:
        """Record the start of an orchestration command via ``offload_repo.start_command_execution``."""
        self._log(f"Recording command start: {execution_id}/{command_type})", detail=VVERBOSE)
        self._debug(f"command_input: {command_input}")
        self._assert_valid_start_command_inputs(execution_id, command_type)
        prepared_input = self._prepare_command_parameters(command_input)
        prepared_parameters = self._prepare_command_parameters(parameters)
        if self._dry_run:
            return None

        repo_schema = self._quoted_repo_user
        plsql = (
            f"BEGIN\n"
            f"    {repo_schema}.offload_repo.start_command_execution(\n"
            f"        :execution_id,\n"
            f"        :command_type,\n"
            f"        :command_log_path,\n"
            f"        :command_input,\n"
            f"        :command_parameters,\n"
            f"        :out_command_execution_id\n"
            f"    );\n"
            f"END;"
        )
        binds: dict[str, Any] = {
            "execution_id": execution_id.as_bytes(),
            "command_type": command_type,
            "command_log_path": self._messages.get_log_fh_name(),
            "command_input": prepared_input,
            "command_parameters": prepared_parameters,
        }

        def _start() -> int:
            with self._adm_registry.adm_session(action=self._trace_action) as driver:
                self._log_call("offload_repo.start_command_execution", list(binds.values()), VVERBOSE)
                return self._execute_plsql_out_int(driver.connection, plsql, binds, "out_command_execution_id")

        return run_with_session_retry(_start)

    def end_command(self, command_execution_id: int | None, status: str) -> None:
        """Record the completion of an orchestration command via ``offload_repo.end_command_execution``."""
        self._log(f"Recording command {command_execution_id} status: {status}", detail=VVERBOSE)
        self._assert_valid_command_status(status)
        if self._dry_run:
            return

        repo_schema = self._quoted_repo_user
        plsql = f"BEGIN {repo_schema}.offload_repo.end_command_execution(:command_execution_id, :status); END;"
        binds = {"command_execution_id": command_execution_id, "status": status}

        def _end() -> None:
            with self._adm_registry.adm_session(action=self._trace_action) as driver:
                self._log_call("offload_repo.end_command_execution", [command_execution_id, status], VVERBOSE)
                self._execute_plsql(driver.connection, plsql, binds)

        run_with_session_retry(_end)

    def start_command_step(self, execution_id: ExecutionId, command_type: str, command_step: str) -> int | None:
        """Record the start of an orchestration command step via ``offload_repo.start_command_execution_step``."""
        self._log(f"Recording command step start: {execution_id}/{command_step}", detail=VVERBOSE)
        self._assert_valid_start_step_inputs(execution_id, command_type, command_step)
        if self._dry_run:
            return None

        repo_schema = self._quoted_repo_user
        plsql = (
            f"BEGIN\n"
            f"    {repo_schema}.offload_repo.start_command_execution_step(\n"
            f"        :execution_id,\n"
            f"        :command_type,\n"
            f"        :command_step,\n"
            f"        :out_command_step_id\n"
            f"    );\n"
            f"END;"
        )
        binds: dict[str, Any] = {
            "execution_id": execution_id.as_bytes(),
            "command_type": command_type,
            "command_step": command_step,
        }

        def _start_step() -> int:
            with self._adm_registry.adm_session(action=self._trace_action) as driver:
                self._log_call("offload_repo.start_command_execution_step", list(binds.values()), VVERBOSE)
                return self._execute_plsql_out_int(driver.connection, plsql, binds, "out_command_step_id")

        return run_with_session_retry(_start_step)

    def end_command_step(
        self,
        command_step_id: int | None,
        status: str,
        step_details: dict[str, Any] | None = None,
    ) -> None:
        """Record the completion of an orchestration command step via ``offload_repo.end_command_execution_step``."""
        self._log(f"Recording command step {command_step_id} status: {status}", detail=VVERBOSE)
        self._assert_valid_end_step_inputs(command_step_id, status, step_details)
        step_details_str = encode_json(step_details) if step_details is not None else None
        if self._dry_run:
            return

        repo_schema = self._quoted_repo_user
        plsql = (
            f"BEGIN\n"
            f"    {repo_schema}.offload_repo.end_command_execution_step(\n"
            f"        :command_step_id,\n"
            f"        :step_details,\n"
            f"        :status\n"
            f"    );\n"
            f"END;"
        )
        binds: dict[str, Any] = {
            "command_step_id": command_step_id,
            "step_details": step_details_str,
            "status": status,
        }

        def _end_step() -> None:
            with self._adm_registry.adm_session(action=self._trace_action) as driver:
                self._log_call(
                    "offload_repo.end_command_execution_step",
                    [command_step_id, step_details_str, status],
                    VVERBOSE,
                )
                self._execute_plsql(driver.connection, plsql, binds)

        run_with_session_retry(_end_step)

    def start_offload_chunk(
        self,
        execution_id: ExecutionId,
        frontend_schema: str,
        frontend_table_name: str,
        backend_schema: str,
        backend_table_name: str,
        chunk_number: int = 1,
        offload_partitions: list[Any] | None = None,
        offload_partition_level: int | None = None,
    ) -> int | None:
        """Record the start of an offload transport chunk via ``JSON_TABLE`` and ``offload_repo.start_offload_chunk``."""
        self._log(f"Recording command chunk start: {execution_id}/{chunk_number}", detail=VVERBOSE)
        self._assert_valid_start_chunk_inputs(
            execution_id,
            frontend_schema,
            frontend_table_name,
            backend_schema,
            backend_table_name,
            chunk_number,
            offload_partitions,
            offload_partition_level,
        )
        if self._dry_run:
            return None

        partitions_json = (
            encode_json(
                [
                    {
                        "table_owner": frontend_schema,
                        "table_name": frontend_table_name,
                        "partition_name": partition.partition_name,
                        "partition_level": offload_partition_level,
                        "partition_bytes": partition.size_in_bytes,
                        "partition_boundary": partition.partition_literal,
                    }
                    for partition in offload_partitions
                ]
            )
            if offload_partitions
            else None
        )
        repo_schema = self._quoted_repo_user
        plsql = (
            f"DECLARE\n"
            f"    v_parts {repo_schema}.offload_partition_ntt := {repo_schema}.offload_partition_ntt();\n"
            f"BEGIN\n"
            f"    IF :partitions_json IS NOT NULL THEN\n"
            f"        SELECT {repo_schema}.offload_partition_ot(\n"
            f"            jt.table_owner,\n"
            f"            jt.table_name,\n"
            f"            jt.partition_name,\n"
            f"            jt.partition_level,\n"
            f"            jt.partition_bytes,\n"
            f"            jt.partition_boundary\n"
            f"        )\n"
            f"        BULK COLLECT INTO v_parts\n"
            f"        FROM JSON_TABLE(\n"
            f"            :partitions_json,\n"
            f"            '$[*]'\n"
            f"            ERROR ON ERROR\n"
            f"            COLUMNS (\n"
            f"                ord FOR ORDINALITY,\n"
            f"                table_owner VARCHAR2(128) PATH '$.table_owner',\n"
            f"                table_name VARCHAR2(128) PATH '$.table_name',\n"
            f"                partition_name VARCHAR2(128) PATH '$.partition_name',\n"
            f"                partition_level NUMBER PATH '$.partition_level',\n"
            f"                partition_bytes NUMBER PATH '$.partition_bytes',\n"
            f"                partition_boundary CLOB PATH '$.partition_boundary'\n"
            f"            )\n"
            f"        ) jt\n"
            f"        ORDER BY jt.ord;\n"
            f"    END IF;\n"
            f"    {repo_schema}.offload_repo.start_offload_chunk(\n"
            f"        :execution_id,\n"
            f"        :frontend_schema,\n"
            f"        :frontend_table_name,\n"
            f"        :backend_schema,\n"
            f"        :backend_table_name,\n"
            f"        :chunk_number,\n"
            f"        v_parts,\n"
            f"        :out_chunk_id\n"
            f"    );\n"
            f"END;"
        )
        binds: dict[str, Any] = {
            "execution_id": execution_id.as_bytes(),
            "frontend_schema": frontend_schema,
            "frontend_table_name": frontend_table_name,
            "backend_schema": backend_schema,
            "backend_table_name": backend_table_name,
            "chunk_number": chunk_number,
            "partitions_json": partitions_json,
        }

        def _start_chunk() -> int:
            with self._adm_registry.adm_session(action=self._trace_action) as driver:
                self._log_call("offload_repo.start_offload_chunk", list(binds.values()), VVERBOSE)
                return self._execute_plsql_out_int(driver.connection, plsql, binds, "out_chunk_id")

        return run_with_session_retry(_start_chunk)

    def end_offload_chunk(
        self,
        chunk_id: int | None,
        status: str,
        row_count: int | None = None,
        frontend_bytes: int | None = None,
        transport_bytes: int | None = None,
        backend_bytes: int | None = None,
    ) -> None:
        """Record the completion of an offload transport chunk via ``offload_repo.end_offload_chunk``."""
        self._log(f"Recording chunk {chunk_id} status: {status}", detail=VVERBOSE)
        self._assert_valid_end_chunk_inputs(chunk_id, status)
        if self._dry_run:
            return

        repo_schema = self._quoted_repo_user
        plsql = (
            f"BEGIN\n"
            f"    {repo_schema}.offload_repo.end_offload_chunk(\n"
            f"        :chunk_id,\n"
            f"        :row_count,\n"
            f"        :frontend_bytes,\n"
            f"        :transport_bytes,\n"
            f"        :backend_bytes,\n"
            f"        :status\n"
            f"    );\n"
            f"END;"
        )
        binds: dict[str, Any] = {
            "chunk_id": chunk_id,
            "row_count": row_count,
            "frontend_bytes": frontend_bytes,
            "transport_bytes": transport_bytes,
            "backend_bytes": backend_bytes,
            "status": status,
        }

        def _end_chunk() -> None:
            with self._adm_registry.adm_session(action=self._trace_action) as driver:
                self._log_call(
                    "offload_repo.end_offload_chunk",
                    [chunk_id, row_count, frontend_bytes, transport_bytes, backend_bytes, status],
                    VVERBOSE,
                )
                self._execute_plsql(driver.connection, plsql, binds)

        run_with_session_retry(_end_chunk)

    def get_offloadable_schemas(self) -> list[dict[str, Any]]:
        """Return offloadable schema rows as dictionaries."""
        binds = {
            "adm_user": str(self._connection_options.ora_adm_user),
            "app_user": str(self._connection_options.ora_app_user),
            "repo_user": str(self._connection_options.ora_repo_user),
        }
        rows = self._select_rows("get_offloadable_schemas", OffloadableSchemaRow, binds)
        return [msgspec.structs.asdict(row) for row in rows]

    def get_schema_tables(self, schema_name: str) -> list[dict[str, Any]]:
        """Return schema tables for ``schema_name`` using the configured backend's unsupported column pattern."""
        backend = self._connection_options.backend_distribution
        pattern_map = {
            BACKEND_DISTRO_CDH: "1",
            BACKEND_DISTRO_GCP: "2",
            BACKEND_DISTRO_SNOWFLAKE: "3",
            BACKEND_DISTRO_MSAZURE: "4",
        }
        pattern = pattern_map.get(backend or "", "2")
        slots = {
            "unsupported_col_name": f"unsupported_col_name_{pattern}",
            "unsupported_col_name_count": f"unsupported_col_name_{pattern}_count",
        }
        rows = self._select_rows("get_schema_tables", SchemaTableRow, {"schema_name": schema_name}, slots=slots)
        return [msgspec.structs.asdict(row) for row in rows]

    def get_table_columns(self, schema_name: str, table_name: str) -> list[ColumnDetail]:
        """Return column metadata with partition and subpartition positions for ``schema_name.table_name``."""
        snapshot = self._get_table_snapshot(schema_name, table_name)
        if snapshot is None:
            return []
        return [
            ColumnDetail(
                column_name=col.name,
                data_type=col.data_type,
                data_precision=col.data_precision,
                data_scale=col.data_scale,
                is_nullable=col.nullable,
                partition_position=col.partition_position,
                subpartition_position=col.subpartition_position,
            )
            for col in snapshot.columns
        ]

    def get_table_partitions(self, schema_name: str, table_name: str) -> list[dict[str, Any]]:
        """Return partition details for ``schema_name.table_name``."""
        snapshot = self._get_table_snapshot(schema_name, table_name)
        if snapshot is None or not snapshot.partitioned:
            return []
        return [
            PartitionDetail(
                partition_name=part.partition_name,
                partition_position=part.partition_position,
                high_value=part.high_value_csv,
                row_count=part.num_rows,
                total_size_in_bytes=part.size_in_bytes,
            ).to_dict()
            for part in snapshot.partitions
        ]

    def get_table_subpartitions(self, schema_name: str, table_name: str) -> list[SubPartitionDetail]:
        """Return subpartition details for ``schema_name.table_name``."""
        snapshot = self._get_table_snapshot(schema_name, table_name)
        if snapshot is None or not snapshot.subpartitioning_type:
            return []
        return [
            SubPartitionDetail(
                partition_name=sp.partition_name,
                partition_position=sp.partition_position,
                subpartition_name=sp.subpartition_name,
                subpartition_position=sp.subpartition_position,
                high_value=sp.high_value_csv,
            )
            for sp in snapshot.subpartitions
        ]

    def get_command_step_codes(self) -> list[str]:
        """Return sorted command step codes from ``COMMAND_STEP``."""
        sql = self._statements.text("get_command_step_codes")
        self._log(f"Oracle SQL: {sql}", detail=QUIET)
        rows = self._select_rows("get_command_step_codes", _CommandStepCodeRow)
        return [row.code for row in rows]

    def get_command_executions(self) -> list[dict[str, Any]]:
        """Return all command execution records as dictionaries."""
        rows = self._select_rows("get_command_executions", CommandExecutionRow)
        return [msgspec.structs.asdict(row) for row in rows]

    def get_command_execution_records(self) -> list[CommandExecutionRecord]:
        """Return all command execution records as typed ``CommandExecutionRecord`` structs."""
        rows = self._select_rows("get_command_executions", CommandExecutionRow)
        return [CommandExecutionRecord.from_row(row) for row in rows]

    def get_command_execution(self, execution_id: ExecutionId) -> dict[str, Any] | None:
        """Return a single command execution record as a dictionary or None."""
        rows = self._select_rows(
            "get_command_execution",
            CommandExecutionRow,
            {"execution_id": execution_id.as_bytes()},
        )
        return msgspec.structs.asdict(rows[0]) if rows else None

    def get_command_execution_steps(self, execution_id: ExecutionId | None) -> list[dict[str, Any]]:
        """Return command execution step records for ``execution_id`` (or all executions when None)."""
        if execution_id:
            rows = self._select_rows(
                "get_command_execution_steps_by_id",
                CommandExecutionStepRow,
                {"execution_id": execution_id.as_bytes()},
            )
        else:
            rows = self._select_rows("get_command_execution_steps_all", CommandExecutionStepRow)
        return [msgspec.structs.asdict(row) for row in rows]

    def get_command_step_records(self, execution_id: ExecutionId | None = None) -> list[CommandStepRecord]:
        """Return command execution step records as typed ``CommandStepRecord`` structs."""
        if execution_id:
            rows = self._select_rows(
                "get_command_execution_steps_by_id",
                CommandExecutionStepRow,
                {"execution_id": execution_id.as_bytes()},
            )
        else:
            rows = self._select_rows("get_command_execution_steps_all", CommandExecutionStepRow)
        return [CommandStepRecord.from_row(row) for row in rows]

    @property
    def _adm_registry(self) -> OracleDatabaseRegistry:
        """Return the lazily resolved ``OracleDatabaseRegistry`` for the configured connection options."""
        if self._registry is None:
            self._registry = OracleDatabaseRegistry.for_options(self._connection_options)
        return self._registry

    def _get_table_snapshot(self, schema_name: str, table_name: str) -> OracleTableSnapshot | None:
        """Fetch a cached or fresh ``OracleTableSnapshot`` through the pooled ADM session."""
        assert schema_name and table_name
        dsn = self._adm_registry.settings.dsn or "default"

        def _query() -> OracleTableSnapshot | None:
            with self._adm_registry.adm_session(action=self._trace_action) as driver:
                return self._catalog_cache.get_table_snapshot(dsn, schema_name, table_name, driver)

        return run_with_session_retry(_query)

    @property
    def _statements(self) -> NamedStatements:
        """Return lazily validated ``NamedStatements`` for ``oracle_repo.sql``."""
        if self._repo_statements is None:
            self._repo_statements = NamedStatements(ORACLE_REPO_SQL_PATH, slots={"repo_user": self._repo_user})
        return self._repo_statements

    def _select_rows[S: msgspec.Struct](
        self,
        name: str,
        schema_type: type[S],
        params: dict[str, Any] | None = None,
        *,
        slots: dict[str, str] | None = None,
    ) -> list[S]:
        """Execute a named repository statement with lost-session retry and return hydrated struct rows."""
        sql = self._statements.text(name, slots)
        binds = dict(params or {})

        def _run() -> list[S]:
            with self._adm_registry.adm_session(action=self._trace_action) as driver:
                if binds:
                    return driver.select(sql, binds, schema_type=schema_type)
                return driver.select(sql, schema_type=schema_type)

        return run_with_session_retry(_run)

    @property
    def _quoted_repo_user(self) -> str:
        """Return validated, double-quoted repository schema identifier for PL/SQL blocks."""
        return f'"{validate_oracle_identifier(self._repo_user)}"'

    @staticmethod
    def _has_direct_execute(connection: Any) -> bool:
        """Return True when ``connection`` implements direct ``execute`` semantics (such as ``vertebra._oracle``)."""
        if isinstance(connection, (SyncOracleClient, SyncOracleDriver)):
            return True
        if not callable(getattr(connection, "cursor", None)) and callable(getattr(connection, "execute", None)):
            return True
        return callable(getattr(type(connection), "execute", None)) or "execute" in getattr(connection, "__dict__", {})

    def _execute_plsql(self, connection: Any, plsql: str, binds: dict[str, Any]) -> None:
        """Execute an anonymous PL/SQL block without OUT binds across ``vertebra._oracle`` and ``oracledb``."""
        if self._has_direct_execute(connection):
            connection.execute(plsql, binds)
            return
        cursor = connection.cursor()
        try:
            coerced_binds = coerce_large_parameters_sync(connection, binds)
            cursor.execute(plsql, coerced_binds)
        finally:
            cursor.close()

    def _execute_plsql_out_int(
        self,
        connection: Any,
        plsql: str,
        binds: dict[str, Any],
        out_bind_name: str,
    ) -> int:
        """Execute an anonymous PL/SQL block with an integer OUT bind across ``vertebra._oracle`` and ``oracledb``."""
        if self._has_direct_execute(connection):
            result = connection.execute(plsql, binds, out_binds={out_bind_name: "INTEGER"})
            out_payload = getattr(result, "out_binds", None)
            if out_payload is None:
                out_payload = getattr(connection, "out_binds", None)
            return self._extract_out_int(out_payload, out_bind_name)
        cursor = connection.cursor()
        try:
            coerced_binds = coerce_large_parameters_sync(connection, binds)
            out_var = cursor.var(int)
            cursor.execute(plsql, {**coerced_binds, out_bind_name: out_var})
            raw_val = out_var.getvalue()
            return int(raw_val[0] if isinstance(raw_val, (list, tuple)) else raw_val)
        finally:
            cursor.close()

    @staticmethod
    def _extract_out_int(out_payload: Any, out_bind_name: str) -> int:
        """Extract an integer value from a ``vertebra._oracle`` ``out_binds`` mapping or sequence."""
        if isinstance(out_payload, Mapping):
            for candidate_key in (
                out_bind_name,
                out_bind_name.lower(),
                f":{out_bind_name}",
                f":{out_bind_name.lower()}",
            ):
                if candidate_key in out_payload:
                    val = out_payload[candidate_key]
                    return int(val[0] if isinstance(val, (list, tuple)) else val)
            if out_payload:
                first_val = next(iter(out_payload.values()))
                return int(first_val[0] if isinstance(first_val, (list, tuple)) else first_val)
        if isinstance(out_payload, Sequence) and not isinstance(out_payload, (str, bytes, bytearray)) and out_payload:
            first_item = out_payload[0]
            return int(first_item[0] if isinstance(first_item, (list, tuple)) else first_item)
        msg = f"Missing OUT bind {out_bind_name!r} in PL/SQL execution result: {out_payload!r}"
        raise RuntimeError(msg)

    @staticmethod
    def _prepare_command_parameters(command_params: str | dict[str, Any] | None) -> str | None:
        """Serialize command input or parameter dictionaries to JSON strings."""
        if command_params is None:
            return None
        if isinstance(command_params, str):
            return command_params
        return encode_json(command_params)

    def _log_call(self, sql_fn: str, args: list[Any], detail: int) -> None:
        """Log PL/SQL procedure name and arguments to ``OffloadMessages``."""
        self._log(f"Oracle SQL: {sql_fn}", detail=detail)
        self._log(f"Arguments: {args}", detail=detail)

    def _log(self, msg: str, detail: int | None = None, ansi_code: str | None = None) -> None:
        """Write message to the offload log and standard logger."""
        self._messages.log(msg, detail=detail, ansi_code=ansi_code)
        if detail == VVERBOSE:
            logger.debug(msg)
        else:
            logger.info(msg)

    def _debug(self, msg: str) -> None:
        """Write debug message to the offload log and standard logger."""
        self._messages.debug(msg)
        logger.debug(msg)

    @staticmethod
    def _assert_valid_start_command_inputs(execution_id: ExecutionId, command_type: str) -> None:
        assert isinstance(execution_id, ExecutionId), f"{type(execution_id)} is not ExecutionId"
        assert command_type in orchestration_constants.ALL_COMMAND_CODES, f"{command_type} not in ALL_COMMAND_CODES"

    @staticmethod
    def _assert_valid_start_step_inputs(execution_id: ExecutionId, command_type: str, command_step: str) -> None:
        assert isinstance(execution_id, ExecutionId), f"{type(execution_id)} is not ExecutionId"
        assert command_type in orchestration_constants.ALL_COMMAND_CODES, f"{command_type} not in ALL_COMMAND_CODES"
        assert command_step in command_steps.STEP_TITLES, f"{command_step} not in STEP_TITLES"

    @staticmethod
    def _assert_valid_start_chunk_inputs(
        execution_id: ExecutionId,
        frontend_schema: str,
        frontend_table_name: str,
        backend_schema: str,
        backend_table_name: str,
        chunk_number: int,
        offload_partitions: list[Any] | None,
        offload_partition_level: int | None,
    ) -> None:
        assert isinstance(execution_id, ExecutionId), f"{type(execution_id)} is not ExecutionId"
        assert isinstance(frontend_schema, str), f"{type(frontend_schema)} is not str"
        assert isinstance(frontend_table_name, str), f"{type(frontend_table_name)} is not str"
        assert isinstance(backend_schema, str), f"{type(backend_schema)} is not str"
        assert isinstance(backend_table_name, str), f"{type(backend_table_name)} is not str"
        assert isinstance(chunk_number, int) and chunk_number > 0, f"{chunk_number} is not a positive int"
        if offload_partitions:
            assert isinstance(offload_partitions, list), f"{type(offload_partitions)} is not list"
            assert isinstance(offload_partitions[0], OffloadSourcePartition), (
                f"{type(offload_partitions[0])} is not OffloadSourcePartition"
            )
            assert isinstance(offload_partition_level, int) and offload_partition_level > 0, (
                f"{offload_partition_level} is not a positive int"
            )

    def _assert_valid_end_step_inputs(
        self, command_step_id: int | None, status: str, step_details: dict[str, Any] | None
    ) -> None:
        if not self._dry_run:
            assert isinstance(command_step_id, int), f"{type(command_step_id)} is not int"
        self._assert_valid_command_status(status)
        if step_details is not None:
            assert isinstance(step_details, dict), f"{type(step_details)} is not dict"

    def _assert_valid_end_chunk_inputs(self, chunk_id: int | None, status: str) -> None:
        if not self._dry_run:
            assert isinstance(chunk_id, int), f"{type(chunk_id)} is not int"
        self._assert_valid_command_status(status)

    @staticmethod
    def _assert_valid_command_status(status: str) -> None:
        assert status in (
            orchestration_constants.COMMAND_SUCCESS,
            orchestration_constants.COMMAND_ERROR,
        )


class _CommandStepCodeRow(FrozenBaseStruct, frozen=True, kw_only=True):
    """Single-column projection for ``get_command_step_codes``."""

    code: str
