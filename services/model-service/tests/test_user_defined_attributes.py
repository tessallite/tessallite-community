"""
Unit tests for user-defined attribute routes.
"""
from __future__ import annotations

import types
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from sqlglot import exp
from sqlglot import parse_one
from .result_fakes import FakeScalarResult

from .conftest import TEST_MODEL_ID, TEST_PROJECT_ID, NOW, async_gen_from, client, make_mock_db

pytestmark = pytest.mark.unit

TABLE_ID = uuid.uuid4()
PREFIX = f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/tables/{TABLE_ID}/user-defined-attributes"


class _ScalarResult:
    def __init__(self, items):
        self._items = items

    def scalars(self):
        return FakeScalarResult(self._items)

    def all(self):
        return self._items

    def fetchall(self):
        return self._items


def _table() -> types.SimpleNamespace:
    return types.SimpleNamespace(
        id=TABLE_ID,
        model_id=TEST_MODEL_ID,
        display_name="Payments",
        alias="payments",
        physical_name="public.payments",
    )


def _col(col_id: uuid.UUID, name: str) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        id=col_id,
        model_table_id=TABLE_ID,
        column_name=name,
        data_type="text",
        is_nullable=True,
    )


def _source_columns(**data_types: str) -> AsyncMock:
    """Stand in for governed source discovery of the registered table."""
    return AsyncMock(return_value={
        name: {"column_name": name, "data_type": data_type} for name, data_type in data_types.items()
    })


def _scope_aware_get(table: types.SimpleNamespace):
    model = types.SimpleNamespace(id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID)

    async def _get(entity, entity_id):
        if entity_id == TEST_MODEL_ID:
            return model
        if entity_id == TABLE_ID:
            return table
        return None

    return _get


@pytest.mark.asyncio
async def test_create_user_defined_attribute_success(client):
    mock_db = make_mock_db()
    table = _table()
    c1 = _col(uuid.uuid4(), "region_code")
    c2 = _col(uuid.uuid4(), "Branch_Code")

    mock_db.get = AsyncMock(side_effect=_scope_aware_get(table))
    mock_db.execute = AsyncMock(side_effect=[
        _ScalarResult([c1, c2]),  # load table columns
        _ScalarResult([]),        # other UDAs of the table (Bug-10639)
        _ScalarResult([]),        # delete existing refs
        _ScalarResult([("region_code",), ("Branch_Code",)]),  # response referenced columns
    ])

    async def _refresh(obj):
        obj.id = uuid.uuid4()
        obj.created_at = NOW
        obj.updated_at = NOW
        obj.validated = True
        obj.validation_error = None

    mock_db.refresh = _refresh

    body = {
        "name": "full_code",
        "expression": "CONCAT(Region_Code, '-', branch_code)",
        "output_data_type": "varchar",
        "description": "Composite code",
    }

    with patch("src.api.user_defined_attributes.get_tenant_db", async_gen_from(mock_db)):
        resp = await client.post(PREFIX, json=body)

    assert resp.status_code == 201
    data = resp.json()
    assert data["name"] == "full_code"
    assert data["validated"] is True
    assert data["referenced_columns"] == ["region_code", "Branch_Code"]
    saved = mock_db.add.call_args_list[0].args[0]
    assert [column.name for column in parse_one(saved.expression, read="postgres").find_all(exp.Column)] == [
        "region_code", "Branch_Code",
    ]


@pytest.mark.asyncio
async def test_create_user_defined_attribute_refuses_byte_literal(client):
    """Bug-13382: validation refuses authored bytes before an attribute is saved."""
    mock_db = make_mock_db()
    mock_db.get = AsyncMock(side_effect=_scope_aware_get(_table()))
    body = {
        "name": "binary_value", "expression": "b'abc'",
        "output_data_type": "varchar",
    }

    with patch("src.api.user_defined_attributes.get_tenant_db", async_gen_from(mock_db)):
        response = await client.post(PREFIX, json=body)

    assert response.status_code == 422
    assert "Byte literals are not supported" in response.json()["detail"]
    mock_db.add.assert_not_called()


@pytest.mark.asyncio
async def test_validate_user_defined_attribute_rejects_unsupported_function(client):
    mock_db = make_mock_db()
    table = _table()
    c1 = _col(uuid.uuid4(), "account_code")

    mock_db.get = AsyncMock(side_effect=_scope_aware_get(table))
    mock_db.execute = AsyncMock(return_value=_ScalarResult([c1]))

    body = {
        "expression": "REGEXP_EXTRACT(account_code, '([0-9]+)')",
        "output_data_type": "varchar",
    }

    with patch("src.api.user_defined_attributes.get_tenant_db", async_gen_from(mock_db)):
        resp = await client.post(f"{PREFIX}/validate", json=body)

    assert resp.status_code == 200
    data = resp.json()
    assert data["parse_valid"] is False
    assert data["columns_resolved"] is False
    assert data["live_validation"]["success"] is False
    assert "Unsupported function" in (data["live_validation"]["error"] or "")


@pytest.mark.asyncio
@pytest.mark.parametrize(("expression", "reason"), [
    ("account_code, account_code", "exactly one expression"),
    ("account_code FROM payments", "Expression parse error"),
    ("account_code; SELECT account_code", "Expression parse error"),
    ("account_code SIMILAR TO 'A%'", "SIMILAR TO"),
    ("$1 + account_code", "Parameter placeholders"),
    ("@region", "Parameter placeholders"),
])
async def test_save_and_preview_refuse_unsupported_attribute_expressions(client, expression, reason):
    db = make_mock_db()
    db.get = AsyncMock(side_effect=_scope_aware_get(_table()))
    db.execute = AsyncMock(return_value=_ScalarResult([_col(uuid.uuid4(), "account_code")]))
    payload = {"expression": expression, "output_data_type": "varchar"}

    with patch("src.api.user_defined_attributes.get_tenant_db", async_gen_from(db)):
        create = await client.post(PREFIX, json={**payload, "name": "computed_code"})
        preview = await client.post(f"{PREFIX}/validate", json=payload)

    assert create.status_code == 422, create.text
    assert reason in create.json()["detail"]
    assert preview.status_code == 200, preview.text
    assert preview.json()["live_validation"]["executed"] is False
    assert preview.json()["live_validation"]["error"] == create.json()["detail"]
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE"])
async def test_out_of_project_attribute_writes_return_without_waiting_on_model_lock(client, method):
    db = make_mock_db()
    db.get = AsyncMock(return_value=types.SimpleNamespace(id=TEST_MODEL_ID, project_id=uuid.uuid4()))
    if method == "POST":
        path = PREFIX
        kwargs = {"json": {"name": "total", "expression": "1", "output_data_type": "numeric"}}
    else:
        path = f"{PREFIX}/{uuid.uuid4()}"
        kwargs = {"json": {"expression": "1"}} if method == "PUT" else {}

    with (
        patch("src.api.user_defined_attributes.get_tenant_db", async_gen_from(db)),
        patch("src.api.user_defined_attributes.acquire_model_definition_lock", new_callable=AsyncMock) as lock,
    ):
        response = await client.request(method, path, **kwargs)

    assert response.status_code == 404, response.text
    lock.assert_not_awaited()


@pytest.mark.asyncio
async def test_validate_user_defined_attribute_allows_same_table_qualified_reference(client):
    mock_db = make_mock_db()
    table = _table()
    c1 = _col(uuid.uuid4(), "account_code")

    mock_db.get = AsyncMock(side_effect=_scope_aware_get(table))
    mock_db.execute = AsyncMock(return_value=_ScalarResult([c1]))

    body = {
        "expression": "LEFT(payments.account_code, 5)",
        "output_data_type": "varchar",
    }

    with patch("src.api.user_defined_attributes.get_tenant_db", async_gen_from(mock_db)):
        resp = await client.post(f"{PREFIX}/validate", json=body)

    assert resp.status_code == 200
    data = resp.json()
    assert data["parse_valid"] is True
    assert data["columns_resolved"] is True
    # F-016-03: static validation passing must NOT be reported as a successful
    # LIVE validation without an execution. In this mock no source is
    # reachable, so the live probe reports executed=False, success=False —
    # never the old executed=False/success=True lie.
    live = data["live_validation"]
    assert not (live["executed"] is False and live["success"] is True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("expression", "accepted"),
    [
        ("fact.net", True),
        ("Fact.net", True),
        ("payments.net", True),
        ("public.payments.net", True),
        ("warehouse.public.payments.net", True),
        ("public.net", False),
        ("public.amount", False),
        ("warehouse.net", False),
        ("other.payments.net", False),
        ("evil.public.payments.net", False),
    ],
)
async def test_uda_sibling_qualifiers_match_the_complete_owner_table(
    client, expression, accepted
):
    """MAIN-03 / Bug-10692: expansion must retain full relation identity."""
    mock_db = make_mock_db()
    table = _table()
    table.alias = "fact"
    table.display_name = "Fact"
    table.physical_name = "warehouse.public.payments"
    amount = _col(uuid.uuid4(), "amount")
    sibling = types.SimpleNamespace(
        id=uuid.uuid4(), table_id=TABLE_ID, name="net", expression="amount * 0.9",
        validated=True,
    )

    mock_db.get = AsyncMock(side_effect=_scope_aware_get(table))
    mock_db.execute = AsyncMock(side_effect=[
        _ScalarResult([amount]),
        _ScalarResult([sibling]),
    ])

    body = {"expression": expression, "output_data_type": "numeric"}
    with patch("src.api.user_defined_attributes.get_tenant_db", async_gen_from(mock_db)):
        resp = await client.post(f"{PREFIX}/validate", json=body)

    assert resp.status_code == 200
    data = resp.json()
    assert data["parse_valid"] is accepted
    assert data["columns_resolved"] is accepted
    if not accepted:
        assert "qualifier" in data["live_validation"]["error"].lower()


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["owned", "different_model", "different_project", "viewer"])
async def test_validate_uda_probes_only_the_registered_model_source(client, scope):
    """F-016-03: after static validation passes, the endpoint MUST actually
    execute the expression against the source and report the real outcome —
    never executed=False/success=True."""
    mock_db = make_mock_db()
    table = types.SimpleNamespace(
        id=TABLE_ID, model_id=TEST_MODEL_ID, display_name="Payments",
        alias="payments", physical_name="public.payments",
        source_id=uuid.uuid4(),
    )
    c1 = _col(uuid.uuid4(), "account_code")
    connection_id = uuid.uuid4()
    source = types.SimpleNamespace(
        id=table.source_id,
        model_id=uuid.uuid4() if scope == "different_model" else TEST_MODEL_ID,
        project_connection_id=connection_id, config={}, default_schema="public",
    )

    async def _get(entity, entity_id):
        if entity_id == TEST_MODEL_ID:
            return types.SimpleNamespace(id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID)
        if entity_id == TABLE_ID:
            return table
        if entity_id == table.source_id:
            return source
        if entity_id == connection_id:
            return connection
        return None

    mock_db.get = AsyncMock(side_effect=_get)
    mock_db.execute = AsyncMock(return_value=_ScalarResult([c1]))

    connection = types.SimpleNamespace(
        connection_type="postgresql", config={}, encrypted_credentials=None,
        project_id=uuid.uuid4() if scope == "different_project" else TEST_PROJECT_ID,
    )

    body = {"expression": "UPPER(account_code)", "output_data_type": "varchar"}
    async def read_sample(conn, sql, *, column_types, **kwargs):
        assert kwargs.get("read_only") is True
        assert kwargs.get("max_rows") == 1
        column_types["__uda_probe"] = "text"
        return [{"__uda_probe": "ABC"}], ["__uda_probe"]

    execute = AsyncMock(side_effect=read_sample)

    with (
        patch("src.api.user_defined_attributes.get_tenant_db", async_gen_from(mock_db)),
        patch("shared.source_executor.execute_source_sql", execute),
        patch("src.api.user_defined_attributes._current_source_columns", _source_columns(account_code="text")),
        patch("src.auth.rbac.effective_binding_role", AsyncMock(
            return_value="viewer" if scope == "viewer" else "modeler",
        )),
    ):
        resp = await client.post(f"{PREFIX}/validate", json=body)

    if scope == "viewer":
        assert resp.status_code == 403
        execute.assert_not_called()
        return
    assert resp.status_code == 200
    live = resp.json()["live_validation"]
    if scope == "owned":
        assert live["executed"] is True
        assert live["success"] is True
        assert live["sample_value"] == "ABC"
    else:
        assert live["executed"] is False
        assert live["success"] is False
        assert live["sample_value"] is None
        execute.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("expression", ["log(100)", "div(7, 2)"])
async def test_validate_uda_probe_valid_on_sqlserver(client, expression):
    """Bug-8294: the UDA live probe must emit valid T-SQL on a SQL Server source
    (TOP 1, never the invalid LIMIT the missing dialect-map entry produced)."""
    mock_db = make_mock_db()
    table = types.SimpleNamespace(
        id=TABLE_ID, model_id=TEST_MODEL_ID, display_name="Payments",
        alias="payments", physical_name="dbo.payments",
        source_id=uuid.uuid4(),
    )
    c1 = _col(uuid.uuid4(), "account_code")
    source = types.SimpleNamespace(
        id=table.source_id, model_id=TEST_MODEL_ID, config={}, default_schema="dbo",
    )

    async def _get(entity, entity_id):
        if entity_id == TEST_MODEL_ID:
            return types.SimpleNamespace(id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID)
        if entity_id == TABLE_ID:
            return table
        if entity_id == table.source_id:
            return source
        return None

    mock_db.get = AsyncMock(side_effect=_get)
    mock_db.execute = AsyncMock(return_value=_ScalarResult([c1]))
    connection = types.SimpleNamespace(
        connection_type="sqlserver", config={}, encrypted_credentials=None,
    )
    captured = {}

    async def _exec_source(conn, sql, *, column_types, **kwargs):
        captured["sql"] = sql
        column_types["__uda_probe"] = "float"
        return [{"__uda_probe": 2.0}], ["__uda_probe"]

    body = {"expression": expression, "output_data_type": "numeric"}
    with (
        patch("src.api.user_defined_attributes.get_tenant_db", async_gen_from(mock_db)),
        patch(
            "src.api._scope.resolve_source_connection",
            AsyncMock(return_value=connection),
        ),
        patch("src.api.user_defined_attributes._current_source_columns", _source_columns(account_code="text")),
        patch(
            "shared.source_executor.execute_source_sql",
            AsyncMock(side_effect=_exec_source),
        ),
    ):
        resp = await client.post(f"{PREFIX}/validate", json=body)

    assert resp.status_code == 200
    live = resp.json()["live_validation"]
    if expression.startswith("div"):
        assert not live["executed"] and not live["success"]
        assert "exact truncated quotient" in live["error"]
        assert not captured
        return
    assert live["executed"] and live["success"]
    # The probe SQL must be valid T-SQL: TOP 1, not LIMIT.
    assert "TOP 1" in captured["sql"]
    assert "LIMIT" not in captured["sql"]
    import sqlglot
    from sqlglot import exp

    log = sqlglot.parse_one(captured["sql"], read="tsql").find(exp.Log)
    assert log.this.this == "10"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("expression", "column_types", "refusal"),
    [
        ("units * units", {"units": "nvarchar"}, "No PostgreSQL operator accepts these operand types"),
        (
            "CASE WHEN CAST(amount AS VARCHAR(20)) > 10 THEN 1 ELSE 0 END", {"amount": "int"},
            "No PostgreSQL operator compares these operand types",
        ),
        (
            "CASE CAST(amount AS VARCHAR(20)) WHEN 5 THEN 1 ELSE 0 END", {"amount": "int"},
            "No PostgreSQL operator compares these operand types",
        ),
        (
            "CASE CAST(amount AS VARCHAR(20)) WHEN '5' THEN 1 WHEN 12 THEN 2 ELSE 0 END", {"amount": "int"},
            "No PostgreSQL operator compares these operand types",
        ),
        (
            "CASE amount WHEN 5 THEN CASE CAST(amount AS VARCHAR(20)) WHEN 5 THEN 1 ELSE 0 END ELSE 0 END",
            {"amount": "int"},
            "No PostgreSQL operator compares these operand types",
        ),
        (
            "CAST(CASE CAST(amount AS VARCHAR(20)) WHEN 5 THEN 1 ELSE 0 END AS INTEGER)",
            {"amount": "int"},
            "No PostgreSQL operator compares these operand types",
        ),
        (
            "CASE SPLIT_PART(label, '-', 1) WHEN 5 THEN 1 ELSE 0 END", {"label": "nvarchar"},
            "No PostgreSQL operator compares these operand types",
        ),
        ("CASE WHEN amount IN (1, label) THEN 1 ELSE 0 END", {"amount": "int", "label": "nvarchar"},
         "No PostgreSQL operator compares"),
        ("CASE WHEN amount > 10 THEN label ELSE amount END", {"amount": "int", "label": "nvarchar"},
         "cannot match the result types"),
        ("CASE WHEN amount THEN 1 ELSE 0 END", {"amount": "int"}, "condition must be Boolean"),
        ("CASE is_active WHEN 1 THEN 1 ELSE 0 END", {"is_active": "bit"},
         "No PostgreSQL operator compares these operand types"),
        ("LENGTH(amount)", {"amount": "int"}, "LENGTH needs a text operand"),
        ("SPLIT_PART(label, 5, 1)", {"label": "nvarchar"}, "SPLIT_PART needs a text operand as argument 2"),
        ("LPAD(label, label, '0')", {"label": "nvarchar"}, "LPAD needs an integer operand as argument 2"),
        ("REPLACE(label, 'a', amount)", {"label": "nvarchar", "amount": "int"},
         "REPLACE needs a text operand as argument 3"),
        ("LEFT(label, 1.5)", {"label": "nvarchar"}, "LEFT needs an integer operand as argument 2"),
        ("FLOOR(label)", {"label": "nvarchar"}, "FLOOR needs a numeric operand"),
        ("ROUND(rate, 2)", {"rate": "float"}, "ROUND needs an integer or numeric"),
        ("WIDTH_BUCKET(CAST(amount AS VARCHAR(20)), ARRAY[10, 20])", {"amount": "int"},
         "No PostgreSQL operator compares"),
        ("CAST(amount AS DATE)", {"amount": "int"}, "PostgreSQL has no cast between these types"),
        ("d * 2", {"d": "date"}, "No PostgreSQL operator accepts these operand types"),
        ("EXTRACT(YEAR FROM label)", {"label": "nvarchar"}, "EXTRACT needs a date or timestamp operand"),
        ("CASE WHEN amount > 10 THEN 1 ELSE 0 END", {"amount": "int"}, None),
        ("CASE WHEN is_active THEN 1 ELSE 0 END", {"is_active": "bit"}, None),
        ("CASE amount WHEN 5 THEN 1 ELSE 0 END", {"amount": "int"}, None),
        ("CASE CAST(amount AS VARCHAR(20)) WHEN '5' THEN 1 ELSE 0 END", {"amount": "int"}, None),
        ("CASE CAST(CAST(amount AS VARCHAR(20)) AS INTEGER) WHEN 5 THEN 1 ELSE 0 END", {"amount": "int"}, None),
        (
            "CASE amount WHEN 5 THEN CASE CAST(amount AS VARCHAR(20)) WHEN '5' THEN 1 WHEN NULL THEN 2 ELSE 0 END ELSE 0 END",
            {"amount": "int"},
            None,
        ),
        ("CASE WHEN CAST(CAST(amount AS VARCHAR(20)) AS INTEGER) > 10 THEN 1 ELSE 0 END", {"amount": "int"}, None),
        ("CASE WHEN label > '10' THEN 1 ELSE 0 END", {"label": "nvarchar"}, None),
        ("ROUND(amount / 2.0, 1)", {"amount": "int"}, None),
        ("LEFT(label, d1 - d2)", {"label": "nvarchar", "d1": "date", "d2": "date"}, None),
        ("LENGTH(LPAD(label, 8, '0'))", {"label": "nvarchar"}, None),
    ],
)
async def test_source_probe_refuses_operands_postgresql_cannot_type(expression, column_types, refusal):
    """A native compiler's implicit conversion and its accepted result type do not
    stand in for the canonical PostgreSQL typing of the expression."""
    from shared.semantic.uda_validation import probe_uda_expression

    async def _exec_source(conn, sql, *, column_types, **kwargs):
        assert kwargs.get("read_only") is True
        assert kwargs.get("max_rows") == 0
        column_types["__uda_probe"] = "int"
        return [], ["__uda_probe"]

    connection = types.SimpleNamespace(connection_type="sqlserver")
    execute = AsyncMock(side_effect=_exec_source)
    with patch("shared.source_executor.execute_source_sql", execute):
        result = await probe_uda_expression(
            None, physical_name="dbo.sales", connection=connection, expression=expression,
            referenced_column_types=column_types, tenant_slug=None, sample=False,
            expected_output_type="integer",
        )

    if refusal is None:
        assert result.success, result.error
        execute.assert_awaited_once()
        return
    assert not result.success
    assert refusal in result.error
    execute.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(("amount", "expected"), [(25, "3"), (-1, "0"), (100, "11"), (None, None)])
async def test_redshift_bucket_preview_on_sales_column(amount, expected):
    """Execute the translated probe on a relation without native WIDTH_BUCKET."""
    import contextlib
    import math
    import sqlite3

    import sqlglot
    from shared.semantic.uda_validation import probe_uda_expression

    async def execute(connection, sql, **kwargs):
        statement = sqlglot.parse_one(sql, read="redshift")
        assert statement.find(sqlglot.exp.WidthBucket) is None
        with contextlib.closing(sqlite3.connect(":memory:")) as db:
            db.create_function("FLOOR", 1, math.floor)
            db.execute("CREATE TABLE sales (amount numeric)")
            db.execute("INSERT INTO sales VALUES (?)", (amount,))
            cursor = db.execute(statement.sql(dialect="sqlite"))
            name = cursor.description[0][0]
            return [{name: cursor.fetchone()[0]}], [name]

    with patch("shared.source_executor.execute_source_sql", execute):
        result = await probe_uda_expression(
            None, physical_name="sales", connection=types.SimpleNamespace(connection_type="redshift"),
            expression="WIDTH_BUCKET(amount, 0, 100, 10)", referenced_column_types={"amount": "numeric(12,2)"},
            tenant_slug="demo", sample=True,
        )
    assert result.executed and result.success, result.error
    assert result.sample_value == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("connector", "expression", "column_types", "refusal"),
    [
        ("hadoop_spark", "TRUNC(amount)", {"amount": "numeric(12, 4)"},
         "spark source cannot preserve PostgreSQL trunc()"),
        ("hadoop_spark", "TRUNC(amount, 2)", {"amount": "numeric(12, 4)"},
         "spark source cannot preserve PostgreSQL trunc()"),
        ("redshift", "WIDTH_BUCKET(amount, ARRAY[10, 20])", {"amount": "int"},
         "redshift source cannot preserve PostgreSQL width_bucket()"),
        ("redshift", "WIDTH_BUCKET(amount, 0, 100, RANDOM()::int)", {"amount": "int"},
         "WIDTH_BUCKET with a volatile or unknown function"),
        ("sqlserver", "WIDTH_BUCKET(label, ARRAY['a', 'z'])", {"label": "nvarchar"},
         "tsql source cannot preserve PostgreSQL width_bucket()"),
    ],
)
async def test_source_probe_refuses_unsupported_postgres_math(connector, expression, column_types, refusal):
    """Bug-14718, Bug-18039. Report unsupported function forms before source execution."""
    from shared.semantic.uda_validation import probe_uda_expression

    execute = AsyncMock()
    with patch("shared.source_executor.execute_source_sql", execute):
        result = await probe_uda_expression(
            None, physical_name="demo.sales", connection=types.SimpleNamespace(connection_type=connector),
            expression=expression, referenced_column_types=column_types,
            tenant_slug=None, sample=True,
        )

    assert not result.executed
    assert not result.success
    assert refusal in result.error
    execute.assert_not_called()


@pytest.mark.asyncio
async def test_validate_uda_live_probe_reports_type_error(client):
    """A type-invalid expression that passes static AST checks must surface as
    executed=True/success=False when the source rejects it (F-016-03)."""
    mock_db = make_mock_db()
    table = types.SimpleNamespace(
        id=TABLE_ID, model_id=TEST_MODEL_ID, display_name="Payments",
        alias="payments", physical_name="public.payments",
        source_id=uuid.uuid4(),
    )
    c1 = _col(uuid.uuid4(), "account_code")
    source = types.SimpleNamespace(
        id=table.source_id, model_id=TEST_MODEL_ID, config={}, default_schema="public",
    )

    async def _get(entity, entity_id):
        if entity_id == TEST_MODEL_ID:
            return types.SimpleNamespace(id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID)
        if entity_id == TABLE_ID:
            return table
        if entity_id == table.source_id:
            return source
        return None

    mock_db.get = AsyncMock(side_effect=_get)
    mock_db.execute = AsyncMock(return_value=_ScalarResult([c1]))
    connection = types.SimpleNamespace(
        connection_type="postgresql", config={}, encrypted_credentials=None,
    )
    body = {"expression": "UPPER(account_code)", "output_data_type": "varchar"}

    with (
        patch("src.api.user_defined_attributes.get_tenant_db", async_gen_from(mock_db)),
        patch(
            "src.api._scope.resolve_source_connection",
            AsyncMock(return_value=connection),
        ),
        patch("src.api.user_defined_attributes._current_source_columns", _source_columns(account_code="text")),
        patch(
            "shared.source_executor.execute_source_sql",
            AsyncMock(side_effect=RuntimeError("function upper(numeric) does not exist")),
        ),
    ):
        resp = await client.post(f"{PREFIX}/validate", json=body)

    assert resp.status_code == 200
    live = resp.json()["live_validation"]
    assert live["executed"] is True
    assert live["success"] is False
    assert "upper" in (live["error"] or "").lower()


def _scope_aware_get_with_attr(table, attr):
    model = types.SimpleNamespace(id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID)

    async def _get(entity, entity_id):
        if entity_id == TEST_MODEL_ID:
            return model
        if entity_id == TABLE_ID:
            return table
        if entity_id == attr.id:
            return attr
        return None

    return _get


def _uda_obj(*, name, expression, is_generated):
    return types.SimpleNamespace(
        id=uuid.uuid4(),
        model_id=TEST_MODEL_ID,
        table_id=TABLE_ID,
        name=name,
        expression=expression,
        output_data_type="integer",
        description=None,
        validated=True,
        validation_error=None,
        is_generated=is_generated,
        created_at=NOW,
        updated_at=NOW,
    )


@pytest.mark.asyncio
async def test_rename_generated_uda_with_extract_expression_succeeds(client):
    """F-016-06: renaming a generated UDA (EXTRACT expression) must not be
    rejected by the user-editor function allow-list."""
    mock_db = make_mock_db()
    table = _table()
    c1 = _col(uuid.uuid4(), "payment_date")
    attr = _uda_obj(
        name="payment_date_year",
        expression="EXTRACT(YEAR FROM (payment_date))",
        is_generated=True,
    )

    mock_db.get = AsyncMock(side_effect=_scope_aware_get_with_attr(table, attr))
    mock_db.execute = AsyncMock(side_effect=[
        _ScalarResult([c1]),               # load table columns (validation)
        _ScalarResult([]),                 # other UDAs of the table (Bug-10639)
        _ScalarResult([]),                 # rename: UDAs that use this one
        _ScalarResult(["payment_date"]),   # rename: physical column names
        _ScalarResult([]),                 # delete existing refs
        _ScalarResult([("payment_date",)]),  # response referenced columns
    ])

    async def _refresh(obj):
        return None

    mock_db.refresh = _refresh

    body = {"name": "fiscal_year"}  # rename only; expression untouched
    with patch("src.api.user_defined_attributes.get_tenant_db", async_gen_from(mock_db)):
        resp = await client.put(f"{PREFIX}/{attr.id}", json=body)

    assert resp.status_code == 200, resp.text
    assert resp.json()["name"] == "fiscal_year"


@pytest.mark.asyncio
async def test_user_uda_replacing_expression_outside_catalogue_rejected(client):
    """The function catalogue applies when an expression is changed.
    (Bug-10638: EXTRACT is in the catalogue; TO_CHAR is not.)"""
    mock_db = make_mock_db()
    table = _table()
    c1 = _col(uuid.uuid4(), "payment_date")
    attr = _uda_obj(
        name="my_attr",
        expression="LEFT(payment_date, 4)",
        is_generated=False,
    )

    mock_db.get = AsyncMock(side_effect=_scope_aware_get_with_attr(table, attr))
    mock_db.execute = AsyncMock(side_effect=[_ScalarResult([c1]), _ScalarResult([])])

    body = {"expression": "TO_CHAR(payment_date, 'YYYY')"}
    with patch("src.api.user_defined_attributes.get_tenant_db", async_gen_from(mock_db)):
        resp = await client.put(f"{PREFIX}/{attr.id}", json=body)

    assert resp.status_code == 422
    assert "Unsupported function" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_generated_uda_replacing_expression_outside_catalogue_rejected(client):
    """A generated UDA meets the same catalogue as a hand-written one: an
    expression replaced with a function outside it is refused."""
    mock_db = make_mock_db()
    table = _table()
    c1 = _col(uuid.uuid4(), "payment_date")
    attr = _uda_obj(
        name="payment_date_year",
        expression="EXTRACT(YEAR FROM (payment_date))",
        is_generated=True,
    )

    mock_db.get = AsyncMock(side_effect=_scope_aware_get_with_attr(table, attr))
    mock_db.execute = AsyncMock(side_effect=[_ScalarResult([c1]), _ScalarResult([])])

    body = {"expression": "TO_CHAR(payment_date, 'MM')"}
    with patch("src.api.user_defined_attributes.get_tenant_db", async_gen_from(mock_db)):
        resp = await client.put(f"{PREFIX}/{attr.id}", json=body)

    assert resp.status_code == 422
    assert "Unsupported function" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_repointing_an_invalid_generated_uda_to_another_column_succeeds(client):
    """Bug-10624: a generated calendar attribute whose source column was
    dropped can be repointed to another date column; only the column changes,
    so the generator's own EXTRACT is kept. Bug-10623: the repaired attribute
    revalidates the model so the fields built on it are valid again."""
    mock_db = make_mock_db()
    table = _table()
    table.source_id = uuid.uuid4()
    source = types.SimpleNamespace(
        id=table.source_id, model_id=TEST_MODEL_ID, config={}, default_schema="public",
    )
    full_date = _col(uuid.uuid4(), "full_date")
    attr = _uda_obj(
        name="received_date_year",
        expression='EXTRACT(YEAR FROM ("date_key"))',
        is_generated=True,
    )
    attr.validated = False
    attr.validation_error = "Source column 'date_key' no longer exists"

    scoped_get = _scope_aware_get_with_attr(table, attr)

    async def get(entity, entity_id):
        return source if entity_id == source.id else await scoped_get(entity, entity_id)

    mock_db.get = AsyncMock(side_effect=get)
    mock_db.execute = AsyncMock(side_effect=[
        _ScalarResult([full_date]),        # load table columns (validation)
        _ScalarResult([]),                 # other UDAs of the table (Bug-10639)
        _ScalarResult([]),                 # delete existing refs
        _ScalarResult([]),                 # direct dependent UDAs (Bug-10694)
        _ScalarResult([]),                 # physical columns for dependency resolution
        _ScalarResult([("full_date",)]),   # response referenced columns
    ])
    mock_db.refresh = AsyncMock(return_value=None)
    revalidate = AsyncMock()

    async def execute(conn, sql, *, column_types, **kwargs):
        column_types["__uda_probe"] = "integer"
        return [], ["__uda_probe"]

    body = {"expression": 'CAST(EXTRACT(YEAR FROM ("Full_Date")) AS integer)'}
    with (
        patch("src.api.user_defined_attributes.get_tenant_db", async_gen_from(mock_db)),
        patch("src.api._scope.resolve_source_connection", AsyncMock(return_value=types.SimpleNamespace(
            connection_type="postgresql", config={},
        ))),
        patch("shared.source_executor.execute_source_sql", execute),
        patch("src.api.user_defined_attributes._current_source_columns", _source_columns(full_date="text")),
        patch("shared.semantic.model_validator.revalidate_model", revalidate),
    ):
        resp = await client.put(f"{PREFIX}/{attr.id}", json=body)

    assert resp.status_code == 200, resp.text
    assert [column.name for column in parse_one(attr.expression, read="postgres").find_all(exp.Column)] == ["full_date"]
    assert attr.validated is True
    revalidate.assert_awaited_once()


@pytest.mark.asyncio
async def test_repair_refuses_operand_types_the_source_no_longer_reports(client):
    """A SQL Server column saved as numeric but now text converts implicitly in
    native arithmetic, so the saved failure stays until the model's column
    types match the source again (Bug-16984)."""
    mock_db = make_mock_db()
    table = _table()
    table.source_id = uuid.uuid4()
    table.physical_name = "dbo.payments"
    source = types.SimpleNamespace(
        id=table.source_id, model_id=TEST_MODEL_ID, config={}, default_schema="dbo",
    )
    units = _col(uuid.uuid4(), "units")
    units.data_type = "numeric(10,2)"
    attr = _uda_obj(name="double_units", expression="units * 2", is_generated=False)
    attr.output_data_type = "numeric"
    attr.validated = False
    attr.validation_error = "The source could not verify the attribute's type"
    scoped_get = _scope_aware_get_with_attr(table, attr)

    async def get(entity, entity_id):
        return source if entity_id == source.id else await scoped_get(entity, entity_id)

    async def implicit_conversion(conn, sql, *, column_types, **kwargs):
        column_types["__uda_probe"] = "numeric(12,2)"
        return [], ["__uda_probe"]

    mock_db.get = AsyncMock(side_effect=get)
    mock_db.execute = AsyncMock(side_effect=[_ScalarResult([units]), _ScalarResult([attr])])
    execute = AsyncMock(side_effect=implicit_conversion)
    with (
        patch("src.api.user_defined_attributes.get_tenant_db", async_gen_from(mock_db)),
        patch("src.api._scope.resolve_source_connection", AsyncMock(return_value=types.SimpleNamespace(
            connection_type="sqlserver", config={},
        ))),
        patch("src.api.user_defined_attributes._current_source_columns", _source_columns(units="nvarchar(20)")),
        patch("shared.source_executor.execute_source_sql", execute),
    ):
        resp = await client.put(f"{PREFIX}/{attr.id}", json={"revalidate": True})

    assert resp.status_code == 422, resp.text
    assert "Sync the table's columns" in resp.json()["detail"]
    assert (attr.validated, attr.validation_error) == (
        False, "The source could not verify the attribute's type",
    )
    execute.assert_not_awaited()
    mock_db.commit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("connector,offered,unavailable", [
    ("postgresql", {"ABS", "SIND", "GCD", "WIDTH_BUCKET", "DIV"}, {"ERF", "ERFC", "GAMMA"}),
    ("bigquery", {"ABS", "LOG", "SIN"}, {"SIND", "GCD", "PI", "WIDTH_BUCKET", "DIV"}),
    ("redshift", {"ABS", "CBRT", "WIDTH_BUCKET"}, {"SIND", "COSH", "DIV"}),
    ("snowflake", {"ABS", "COSH", "WIDTH_BUCKET"}, {"GCD", "DIV"}),
    ("jdbc", {"ABS", "COSH", "WIDTH_BUCKET"}, {"TRUNC", "DIV"}),
    ("sqlserver", {"ABS", "SIN", "TRUNC"}, {"CBRT", "COSH", "WIDTH_BUCKET", "DIV", "SPLIT_PART"}),
    (None, set(), {"ABS", "LOG", "SIND", "CONCAT"}),
])
async def test_user_defined_attribute_function_catalog_follows_the_table_source(client, connector, offered, unavailable):
    """Bug-14718. The picker reflects the registered source's available forms."""
    mock_db = make_mock_db()
    table = _table()
    table.source_id = uuid.uuid4()
    mock_db.get = AsyncMock(side_effect=_scope_aware_get(table))
    mock_db.scalar.return_value = connector

    with patch("src.api.user_defined_attributes.get_tenant_db", async_gen_from(mock_db)):
        resp = await client.get(f"{PREFIX}/function-catalog")

    assert resp.status_code == 200
    data = resp.json()
    options = {item["name"]: item for item in data}
    assert offered <= options.keys()
    assert not (unavailable | {"RANDOM", "RANDOM_NORMAL", "SETSEED"}) & options.keys()
    if connector is None:
        assert data == []
    else:
        assert {"CONCAT", "SUBSTRING", "NULLIF"} <= options.keys()
        # Bug-18032: SQL Server cannot run the Split Part form.
        assert ("SPLIT_PART" in options) is (connector != "sqlserver")
    if "WIDTH_BUCKET" in options:
        assert ("thresholds" in options["WIDTH_BUCKET"]["signature"]) is (connector == "postgresql")


@pytest.mark.asyncio
@pytest.mark.parametrize("expression", [
    "CASE WHEN region_code = 'A' AND branch_code = 'B' OR region_code IS NULL THEN 'yes' ELSE 'no' END",
    "LPAD(CONCAT(region_code, branch_code), 5, '0')",
    "RPAD(CONCAT(region_code, branch_code), 5, '0')",
])
async def test_create_accepts_boolean_operators_and_catalogued_padding(client, expression):
    db = make_mock_db()
    db.get = AsyncMock(side_effect=_scope_aware_get(_table()))
    db.execute = AsyncMock(side_effect=[
        _ScalarResult([_col(uuid.uuid4(), "region_code"), _col(uuid.uuid4(), "branch_code")]),
        _ScalarResult([]), _ScalarResult([]),
        _ScalarResult([("region_code",), ("branch_code",)]),
    ])

    async def refresh(obj):
        obj.id = uuid.uuid4()
        obj.created_at = obj.updated_at = NOW
        obj.validated = True
        obj.validation_error = None

    db.refresh = refresh
    with patch("src.api.user_defined_attributes.get_tenant_db", async_gen_from(db)):
        response = await client.post(PREFIX, json={
            "name": "classified_code", "expression": expression, "output_data_type": "varchar",
        })
    assert response.status_code == 201, response.text
    assert response.json()["validated"] is True
    assert response.json()["expression"] == expression
