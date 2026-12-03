# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the AST and token architecture boundary verifier."""

from __future__ import annotations

from pathlib import Path

import pytest

from tools.verify_architecture import RULE_NAMES, BaselineConfig, load_baseline, scan_paths


def test_detects_raw_json_outside_serializers(tmp_path: Path) -> None:
    """scan_paths flags raw json/msgspec.json calls outside src/goe/serializers.py."""
    src_goe = tmp_path / "src" / "goe"
    src_goe.mkdir(parents=True)
    foo_py = src_goe / "foo.py"
    foo_py.write_text("import json\n\ndef dump_it() -> str:\n    return json.dumps({})\n", encoding="utf-8")
    serializers_py = src_goe / "serializers.py"
    serializers_py.write_text(
        "import msgspec\n\ndef encode_it() -> bytes:\n    return msgspec.json.encode({})\n",
        encoding="utf-8",
    )

    violations = scan_paths([foo_py, serializers_py], repo_root=tmp_path)
    assert len(violations) == 1
    assert violations[0].rule == "raw-json"
    assert violations[0].path == "src/goe/foo.py"


def test_detects_sqlglot_and_oracledb_boundary_violations(tmp_path: Path) -> None:
    """scan_paths enforces sqlglot and oracledb package boundaries."""
    bad_py = tmp_path / "src" / "goe" / "report" / "bad.py"
    bad_py.parent.mkdir(parents=True)
    bad_py.write_text("import oracledb\nimport sqlglot\n", encoding="utf-8")

    sql_ok_py = tmp_path / "src" / "goe" / "offload" / "sql_ast" / "ok.py"
    sql_ok_py.parent.mkdir(parents=True)
    sql_ok_py.write_text("import sqlglot\n", encoding="utf-8")

    ora_ok_py = tmp_path / "src" / "goe" / "persistence" / "oracle" / "ok.py"
    ora_ok_py.parent.mkdir(parents=True)
    ora_ok_py.write_text("import oracledb\n", encoding="utf-8")

    violations = scan_paths([bad_py, sql_ok_py, ora_ok_py], repo_root=tmp_path)
    rules_by_path = {(v.path, v.rule) for v in violations}
    assert rules_by_path == {
        ("src/goe/report/bad.py", "sqlglot-boundary"),
        ("src/goe/report/bad.py", "oracledb-boundary"),
    }


def test_detects_nested_imports_member_ordering_and_inline_comments(tmp_path: Path) -> None:
    """scan_paths detects member-ordering, nested-import, and inline-comment violations."""
    mod_py = tmp_path / "src" / "goe" / "sample.py"
    mod_py.parent.mkdir(parents=True)
    mod_py.write_text(
        "def _helper() -> int:\n"
        "    return 1\n\n"
        "def public_fn() -> int:\n"
        "    import os\n"
        "    # inline note inside function\n"
        "    _ = os.name\n"
        "    return _helper()\n",
        encoding="utf-8",
    )

    violations = scan_paths([mod_py], repo_root=tmp_path)
    rules = {v.rule for v in violations}
    assert rules == {"member-ordering", "nested-import", "inline-comment"}


def test_baseline_suppresses_known_file_and_flags_stale_entry(tmp_path: Path) -> None:
    """Baselined (rule, path) pairs are suppressed when active and flagged as stale-baseline when fixed."""
    mod_py = tmp_path / "src" / "goe" / "legacy.py"
    mod_py.parent.mkdir(parents=True)
    mod_py.write_text("import json\n\ndef dump_it() -> str:\n    return json.dumps({})\n", encoding="utf-8")

    baseline = BaselineConfig(entries={"raw-json": frozenset({"src/goe/legacy.py"})})
    active_violations = scan_paths([mod_py], repo_root=tmp_path, baseline=baseline)
    assert active_violations == []

    mod_py.write_text("def dump_it() -> str:\n    return '{}'\n", encoding="utf-8")
    stale_violations = scan_paths([mod_py], repo_root=tmp_path, baseline=baseline)
    assert len(stale_violations) == 1
    assert stale_violations[0].rule == "stale-baseline"
    assert stale_violations[0].path == "src/goe/legacy.py"


def test_rule_names_and_repository_baseline_have_seven_zero_suppression_rules() -> None:
    """Verify all seven architecture rules are registered and architecture_baseline.toml has zero suppressions."""
    assert RULE_NAMES == (
        "raw-json",
        "sqlglot-boundary",
        "oracledb-boundary",
        "retired-sdk-boundary",
        "nested-import",
        "member-ordering",
        "inline-comment",
    )
    repo_root = Path(__file__).resolve().parents[3]
    baseline = load_baseline(repo_root / "tools" / "architecture_baseline.toml")
    assert set(baseline.entries) == set(RULE_NAMES)
    assert all(files == frozenset() for files in baseline.entries.values())


@pytest.mark.parametrize(
    ("rel_path", "source"),
    [
        ("src/goe/foo.py", "import litestar\n"),
        ("src/goe/foo.py", "from litestar_security import SecurityPlugin\n"),
        ("src/goe/foo.py", "import litestar_autowire\n"),
        ("src/goe/foo.py", "from litestar_mcp import LitestarMCP\n"),
        ("src/goe/foo.py", "import litestar_granian\n"),
        ("src/goe/foo.py", "import httpx2\n"),
        ("src/goe/foo.py", "import httptools\n"),
        ("src/goe/foo.py", "import boto3\n"),
        ("src/goe/foo.py", "from botocore.exceptions import ClientError\n"),
        ("src/goe/foo.py", "import azure.storage.blob\n"),
        ("src/goe/foo.py", "from azure import storage\n"),
        ("src/goe/foo.py", "from google.cloud import storage\n"),
        ("src/goe/foo.py", "from google.cloud.storage import Client\n"),
        ("src/goe/foo.py", "import google.cloud.bigquery_storage\n"),
        ("src/goe/foo.py", "from google.cloud import bigquery_storage\n"),
        ("src/goe/foo.py", "from google.cloud import bigquery_storage_v1\n"),
        ("src/goe/foo.py", "import mssql_python\n"),
        ("src/goe/foo.py", "import pyodbc\n"),
        ("src/goe/foo.py", "import duckdb\n"),
        ("src/goe/foo.py", "from duckdb import connect\n"),
        ("tests/unit/test_retired.py", "import litestar\n"),
        ("tests/unit/test_retired.py", "import boto3\n"),
        ("tests/unit/test_retired.py", "import duckdb\n"),
    ],
)
def test_detects_retired_sdk_imports(tmp_path: Path, rel_path: str, source: str) -> None:
    """scan_paths flags direct and from-imports of retired SDKs across src/goe/ and tests/unit/."""
    target = tmp_path / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(source, encoding="utf-8")

    violations = scan_paths([target], repo_root=tmp_path)
    assert len(violations) == 1
    assert violations[0].rule == "retired-sdk-boundary"
    assert violations[0].path == rel_path


@pytest.mark.parametrize(
    ("rel_path", "source"),
    [
        ("src/goe/foo.py", 'from goe.util.module_loader import ensure_module\n_mod = ensure_module("mssql_python")\n'),
        (
            "src/goe/foo.py",
            'from goe.util.module_loader import import_optional\n_mod = import_optional("google.cloud.bigquery_storage_v1")\n',
        ),
        (
            "src/goe/foo.py",
            'from goe.util import module_loader\n_mod = module_loader.ensure_module(module_name="boto3")\n',
        ),
        (
            "src/goe/foo.py",
            'from goe.util import module_loader\n_mod = module_loader.import_optional(module_name="azure.storage.blob")\n',
        ),
        (
            "tests/unit/test_dyn.py",
            'from goe.util.module_loader import ensure_module\n_mod = ensure_module("duckdb")\n',
        ),
        (
            "src/goe/foo.py",
            'from goe.util.module_loader import module_available\n_ok = module_available("duckdb")\n',
        ),
        (
            "src/goe/foo.py",
            'from goe.util import module_loader\n_ok = module_loader.module_available(module_name="google.cloud.bigquery_storage")\n',
        ),
        (
            "src/goe/foo.py",
            'import importlib\n_mod = importlib.import_module("boto3")\n',
        ),
        (
            "src/goe/foo.py",
            'import importlib\n_mod = importlib.import_module(name="litestar")\n',
        ),
    ],
)
def test_detects_retired_sdk_dynamic_loader_calls(tmp_path: Path, rel_path: str, source: str) -> None:
    """scan_paths flags dynamic module loader calls targeting retired SDKs."""
    target = tmp_path / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(source, encoding="utf-8")

    violations = scan_paths([target], repo_root=tmp_path)
    assert len(violations) == 1
    assert violations[0].rule == "retired-sdk-boundary"
    assert violations[0].path == rel_path


@pytest.mark.parametrize(
    "source",
    [
        "from vertebra._duckdb import SyncDuckDBClient\n",
        "from vertebra.db.adapters.duckdb import DuckDBConfig\n",
        "from vertebra.storage import SyncObjectStore\n",
        "from google.cloud import bigquery, kms\n",
        "from .duckdb import engine\n",
        "from goe.offload.transport.duckdb.engine import DuckDBEngine\n",
    ],
)
def test_allows_vertebra_and_retained_sdk_imports(tmp_path: Path, source: str) -> None:
    """scan_paths allows Vertebra companion modules, retained GCP control-plane SDKs, and relative duckdb imports."""
    target = tmp_path / "src" / "goe" / "offload" / "transport" / "ok.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(source, encoding="utf-8")

    assert scan_paths([target], repo_root=tmp_path) == []


@pytest.mark.parametrize(
    ("rel_path", "source", "expect_violation"),
    [
        ("src/goe/offload/transport/arrow_extractor.py", "from vertebra import _oracle\n", False),
        ("src/goe/offload/transport/arrow_extractor.py", "from vertebra._oracle import SyncOracleClient\n", False),
        (
            "src/goe/offload/transport/arrow_extractor.py",
            'from goe.util.module_loader import import_optional\n_o = import_optional("oracledb")\n',
            False,
        ),
        ("src/goe/persistence/oracle/ok.py", "from vertebra import _oracle\n", False),
        ("src/goe/offload/oracle/ok.py", "import oracledb\n", False),
        ("src/goe/persistence/registry.py", "from vertebra._oracle import AsyncOracleClient\n", False),
        ("src/goe/report/service.py", "from vertebra import _oracle\n", True),
        ("src/goe/report/service.py", "from vertebra._oracle import SyncOracleClient\n", True),
        ("src/goe/report/service.py", "import vertebra._oracle\n", True),
        ("src/goe/report/service.py", "import oracledb\n", True),
        (
            "src/goe/report/service.py",
            'from goe.util.module_loader import ensure_module\n_o = ensure_module("vertebra._oracle")\n',
            True,
        ),
        (
            "src/goe/report/service.py",
            'from goe.util.module_loader import import_optional\n_o = import_optional("oracledb")\n',
            True,
        ),
    ],
)
def test_oracledb_boundary_governs_oracledb_and_vertebra_oracle(
    tmp_path: Path,
    rel_path: str,
    source: str,
    expect_violation: bool,
) -> None:
    """scan_paths restricts both oracledb and vertebra._oracle to allowed Oracle and Arrow extractor modules."""
    target = tmp_path / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(source, encoding="utf-8")

    violations = scan_paths([target], repo_root=tmp_path)
    if expect_violation:
        assert len(violations) == 1
        assert violations[0].rule == "oracledb-boundary"
        assert violations[0].path == rel_path
    else:
        assert violations == []
