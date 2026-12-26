"""Declared period-key encoding health check (Bug-10719).

The check reads the caller's persona model query through the query router and
compares every key with its date. Findings are scoped to the user, persona
and level definition; only a clean check of the same scope resolves them.
"""
from __future__ import annotations

import types
import uuid
from datetime import date, datetime
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from shared.security.execute_contract import RowSecurityDeniedError
from src.api import hierarchy_key_encoding_check as kec
from src.api.hierarchy_health_issues import _encoding_finding_resolved

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("encoding", "rows", "bad"),
    [
        ("year_month_integer", [{"k": 202609, "d": "2026-09-14"}], 0),
        ("year_month_integer", [{"k": 202609.0, "d": "2026-09-14"}], 0),
        # /execute returns a NUMERIC key (a bare EXTRACT) as a decimal string.
        ("year_month_integer", [{"k": "202609", "d": "2026-09-14"}], 0),
        ("year_integer", [{"k": "2025.000", "d": "2025-09-14"}], 0),
        ("year_integer", [{"k": "2025.5", "d": "2025-09-14"}], 1),
        ("year_integer", [{"k": "MMXXV", "d": "2025-09-14"}], 1),
        ("year_text", [{"k": 2026, "d": "2026-01-01"}], 1),
        ("year_month_integer", [{"k": 202608, "d": "2026-09-01"}], 1),
        ("year_month_text_dash", [{"k": "2026-09", "d": "2026-09-30T00:00:00"}], 0),
        ("year_month_text_dash", [{"k": "2026-9", "d": "2026-09-30"}], 1),
        ("month_abbr_en", [{"k": "Sep", "d": "2025-09-02"}], 0),
        ("month_abbr_en", [{"k": "sep", "d": "2025-09-02"}], 1),
        ("year_text", [{"k": "2026", "d": "2026-01-01"}], 0),
        ("year_month_integer", [{"k": 202609, "d": None}], 1),
        ("year_month_integer", [{"k": None, "d": "2026-09-01"}], 1),
        ("year_month_integer", [{"k": None, "d": None}], 0),
    ],
)
def test_every_key_must_be_the_encoding_of_its_date(encoding, rows, bad):
    assert len(kec.compare_rows(encoding, rows, "k", "d")) == bad


def test_a_value_that_is_not_a_date_is_not_a_check():
    with pytest.raises(ValueError):
        kec.compare_rows("year_month_integer", [{"k": 202609, "d": "Sept"}], "k", "d")


@pytest.mark.asyncio
@pytest.mark.parametrize(("data_type", "wire_date"), [
    ("DATE", "2026-09-30"),
    ("TIMESTAMP", "2026-09-30T23:30:00"),
    ("TIMESTAMPTZ", "2026-09-30T23:30:00-07:00"),
])
async def test_hierarchy_router_bridge_returns_executed_binding_only_on_request(data_type, wire_date):
    """Bug-12962: declared-key checks consume the bridge's typed dates."""
    from src.api import hierarchies

    calls = []

    async def response(request):
        calls.append(request)
        return httpx.Response(200, json={
            "rows": [{"k": 202609, "d": wire_date}],
            "column_types": {"d": data_type}, "executed_deployed_version_id": "v1",
            "executed_deploy_epoch": 3, "receipt_id": "receipt-3",
        })

    original_client = httpx.AsyncClient
    with patch(
        "src.api.hierarchies.httpx.AsyncClient",
        side_effect=lambda **kwargs: original_client(
            transport=httpx.MockTransport(response), **kwargs,
        ),
    ):
        rows = await hierarchies._execute_via_router(
            "model-1", 'SELECT "k", "d" FROM "modely"', "caller-token",
        )
        rows_with_binding = await hierarchies._execute_via_router(
            "model-1", 'SELECT "k", "d" FROM "modely"', "caller-token",
            with_binding=True,
        )
    expected_date = date.fromisoformat(wire_date) if data_type == "DATE" else datetime.fromisoformat(wire_date)
    assert rows == [{"k": 202609, "d": expected_date}]
    assert kec.compare_rows("year_month_integer", rows, "k", "d") == []
    assert rows_with_binding == (rows, ("v1", 3, "receipt-3"))
    assert len(calls) == 2
    assert all(call.headers["authorization"] == "Bearer caller-token" for call in calls)


@pytest.mark.asyncio
async def test_hierarchy_router_bridge_keeps_json_null_separate_from_sql_null():
    """Bug-12586: JSON null is a member key, SQL NULL remains absent."""
    from src.api import hierarchies
    from shared.typed_member_ref import JSON_NULL_MEMBER

    original_client = httpx.AsyncClient
    with patch(
        "src.api.hierarchies.httpx.AsyncClient",
        side_effect=lambda **kwargs: original_client(
            transport=httpx.MockTransport(lambda request: httpx.Response(200, json={
                "column_types": {"k": "JSONB"},
                "rows": [{"k": None}, {"k": "null"}, {"k": '"null"'}],
            })), **kwargs,
        ),
    ):
        rows = await hierarchies._execute_via_router("model-1", "SELECT k FROM demo", "caller")
    assert rows[0]["k"] is None
    assert rows[1]["k"] is JSON_NULL_MEMBER
    assert rows[2]["k"] == "null"


def _hier(**overrides):
    values = dict(
        id=uuid.uuid4(), model_id=uuid.uuid4(), dimension_kind="time", calendar_type="standard",
        date_config={"source_attribute_id": str(uuid.uuid4()), "source_attribute_source": "physical_column"},
    )
    values.update(overrides)
    return types.SimpleNamespace(**values)


def _level(encoding="year_month_integer"):
    return types.SimpleNamespace(
        id=uuid.uuid4(), name="Period", ordinal=1, key_attribute_id=uuid.uuid4(),
        key_attribute_source="physical_column", time_unit="month", key_encoding=encoding,
    )


async def _run(rows, *, level=None, router=None, run=True, cap=100, persona_id=None,
               binding=("v1", 1, "receipt-1"), date_source="physical_column",
               key_source="physical_column", live_names=None, published_names=None,
               calculated_metadata=None, live_dependency_metadata=None, dependency_edit=None):
    level = level or _level()
    level.key_attribute_source = key_source
    hier = _hier(date_config={
        "source_attribute_id": str(uuid.uuid4()),
        "source_attribute_source": date_source,
    })
    router = router or AsyncMock(return_value=(rows, binding))
    db = AsyncMock()
    db.get = AsyncMock(return_value=types.SimpleNamespace(
        deployed_version_id="v1", deploy_epoch=1,
    ))
    if calculated_metadata is not None:
        from shared.db.models import UserDefinedAttribute
        for attribute in calculated_metadata["user_defined_attributes"]:
            if attribute["name"] == "period_key":
                attribute["id"] = str(level.key_attribute_id)
            if attribute["name"] == "txn_date":
                attribute["id"] = hier.date_config["source_attribute_id"]
        live_metadata = live_dependency_metadata or calculated_metadata
        if dependency_edit:
            import copy
            live_metadata = copy.deepcopy(live_metadata)
            live_metadata["user_defined_attributes"][0]["expression"] = dependency_edit
        async def get_row(cls, identity):
            if cls is UserDefinedAttribute:
                return next((types.SimpleNamespace(**row) for row in live_metadata["user_defined_attributes"] if row["id"] == str(identity)), None)
            return types.SimpleNamespace(deployed_version_id="v1", deploy_epoch=1)
        db.get = AsyncMock(side_effect=get_row)
        db.execute = AsyncMock(side_effect=[
            types.SimpleNamespace(scalars=lambda family=family: types.SimpleNamespace(all=lambda: [types.SimpleNamespace(**row) for row in live_metadata[family]]))
            for family in ("tables", "columns", "user_defined_attributes")
        ])
    else:
        db.execute = AsyncMock(side_effect=ValueError("No calculated dependency fixture"))

    async def _dim(_db, *, model_id, attribute_id, source):
        names = live_names or ("period_key", "txn_date")
        return names[0] if attribute_id == level.key_attribute_id else names[1]

    key_name, date_name = published_names or ("period_key", "txn_date")

    with (
        patch("src.api.hierarchies._execute_via_router", router),
        patch("src.api.hierarchies._resolve_attribute", new=AsyncMock(
            return_value=types.SimpleNamespace(ref=types.SimpleNamespace(data_type="INTEGER")))),
        patch("src.api.hierarchies._resolve_level_dimension_name", _dim),
        patch.object(kec, "get_settings", lambda: types.SimpleNamespace(MEMBER_DISCOVERY_LIMIT=cap)),
        patch("src.deployed_metadata.deployed_family", new=AsyncMock(
            return_value=types.SimpleNamespace(
                deployed_version_id="v1", deploy_epoch=1,
                snapshot={**(calculated_metadata or {}), "dimensions": [
                    {"name": key_name, "source_column_id": str(level.key_attribute_id),
                     "user_defined_attribute_id": str(level.key_attribute_id)
                     if key_source == "user_defined_attribute" else None},
                    {"name": date_name,
                     "source_column_id": hier.date_config["source_attribute_id"],
                     "user_defined_attribute_id": hier.date_config["source_attribute_id"]
                     if date_source == "user_defined_attribute" else None},
                ], "hierarchies": [{
                "id": str(hier.id), "date_config": hier.date_config,
                "levels": [{
                    "id": str(level.id), "key_attribute_id": str(level.key_attribute_id),
                    "key_attribute_source": level.key_attribute_source,
                    "key_encoding": level.key_encoding, "time_unit": level.time_unit,
                }],
            }]}))),
    ):
        result = await kec.check_key_encodings(
            db, hier, [level], model_slug="modely", bearer="caller-token",
            persona_id=persona_id, user_id="user-1", run=run,
        )
    return result, router, level


@pytest.mark.asyncio
@pytest.mark.parametrize("changed_field", ["key", "date"])
async def test_draft_dimension_remap_cannot_check_another_published_field(changed_field):
    """Execute the check against immutable published columns, with a draft remap."""
    import sqlite3

    connection = sqlite3.connect(":memory:")
    connection.execute(
        "CREATE TABLE modely(period_key INTEGER, txn_date TEXT, "
        "draft_key INTEGER, draft_date TEXT)"
    )
    connection.execute("INSERT INTO modely VALUES (?, ?, ?, ?)", (
        202610 if changed_field == "key" else 202609,
        "2026-09-01" if changed_field == "key" else "2026-10-01",
        202609, "2026-09-01",
    ))

    async def execute_published(_model_id, sql, _bearer, **_kwargs):
        cursor = connection.execute(sql)
        names = [column[0] for column in cursor.description]
        return [dict(zip(names, row)) for row in cursor.fetchall()], ("v1", 1, "receipt-1")

    try:
        result, _, _ = await _run(
            [], router=AsyncMock(side_effect=execute_published),
            live_names=("draft_key", "txn_date") if changed_field == "key"
            else ("period_key", "draft_date"),
        )
    finally:
        connection.close()
    assert result.clean_scopes == set()
    assert [issue["issue_type"] for issue in result.issues] == [kec.MISMATCH]


@pytest.mark.asyncio
async def test_missing_published_dimension_mapping_stays_unchecked():
    result, router, _ = await _run(
        [{"period_key": 202609, "txn_date": "2026-09-01"}],
        published_names=("", "txn_date"),
    )
    assert result.clean_scopes == set()
    assert [issue["issue_type"] for issue in result.issues] == [kec.UNCHECKED]
    router.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_clean_population_is_recorded_for_its_scope_only():
    persona = uuid.uuid4()
    result, router, level = await _run(
        [{"period_key": 202609, "txn_date": "2026-09-01"}], persona_id=persona,
    )
    assert result.issues == []
    (scope,) = result.clean_scopes
    assert str(persona) in scope and "user-1" in scope and str(level.id) in scope
    assert "v1" in scope and "1" in scope
    # Governed path: the caller's bearer and persona, over the model, never a table.
    model_id, sql, bearer = router.await_args.args
    assert bearer == "caller-token"
    assert router.await_args.kwargs["persona_id"] == str(persona)
    assert router.await_args.kwargs["with_binding"] is True
    assert sql == 'SELECT DISTINCT "period_key", "txn_date" FROM "modely" ORDER BY 1, 2 LIMIT 101'


@pytest.mark.asyncio
async def test_mismatches_are_a_scoped_error_with_samples():
    result, _, level = await _run([
        {"period_key": 202609, "txn_date": "2026-09-01"},
        {"period_key": 202609, "txn_date": "2026-10-01"},
        {"period_key": None, "txn_date": "2026-11-01"},
    ])
    (issue,) = result.issues
    assert issue["issue_type"] == kec.MISMATCH and issue["severity"] == "error"
    assert issue["detail"]["sampled"] == 2
    assert issue["detail"]["scope_user"] == "user-1"
    assert issue["detail"]["scope_persona"] is None
    assert issue["detail"]["key_encoding"] == "year_month_integer"
    assert result.clean_scopes == set()


@pytest.mark.asyncio
async def test_a_capped_read_is_not_checked_and_not_clean():
    rows = [{"period_key": 202609, "txn_date": "2026-09-01"}] * 3
    result, _, _ = await _run(rows, cap=2)
    (issue,) = result.issues
    assert issue["issue_type"] == kec.UNCHECKED and issue["severity"] == "info"
    assert result.clean_scopes == set()


@pytest.mark.asyncio
async def test_a_draft_that_is_not_deployed_is_not_compared(monkeypatch):
    async def _not_deployed(_db, _hier, _level):
        return ()

    monkeypatch.setattr(kec, "deployed_level_basis", _not_deployed)
    result, router, _ = await _run([{"period_key": 202609, "txn_date": "2026-09-01"}])
    router.assert_not_awaited()
    (issue,) = result.issues
    assert issue["issue_type"] == kec.UNCHECKED
    assert issue["detail"]["reason_key"].endswith("notDeployed")


@pytest.mark.asyncio
async def test_pw4_04_unreadable_deployed_basis_cannot_report_clean(monkeypatch):
    """A failed definition read must not license checking a different version."""
    monkeypatch.setattr(kec, "deployed_level_basis", AsyncMock(return_value=None))
    result, router, _ = await _run([{"period_key": 202609, "txn_date": "2026-09-01"}])
    router.assert_not_awaited()
    assert result.clean_scopes == set()
    (issue,) = result.issues
    assert issue["issue_type"] == kec.UNCHECKED
    assert issue["detail"]["reason_key"].endswith("failed")


@pytest.mark.asyncio
async def test_a_persona_denied_every_row_is_not_checked():
    result, _, _ = await _run([], router=AsyncMock(side_effect=RowSecurityDeniedError("denied")))
    assert [i["issue_type"] for i in result.issues] == [kec.UNCHECKED]
    assert result.clean_scopes == set()


@pytest.mark.asyncio
@pytest.mark.parametrize("binding", [
    (None, None, None), ("v2", 1, "receipt-2"),
    ("v1", 2, "receipt-3"),
])
async def test_unverified_or_changed_execution_binding_is_unchecked(binding):
    result, _, _ = await _run(
        [{"period_key": 202609, "txn_date": "2026-09-01"}], binding=binding,
    )
    assert result.clean_scopes == set()
    assert [issue["issue_type"] for issue in result.issues] == [kec.UNCHECKED]


@pytest.mark.asyncio
async def test_the_deployed_version_and_epoch_are_the_proof_not_a_receipt():
    """Bug-11321: an answer with no receipt identifier is still checked."""
    result, _, _ = await _run(
        [{"period_key": 202609, "txn_date": "2026-09-01"}], binding=("v1", 1, None),
    )
    assert result.clean_scopes != set()
    assert result.issues == []


@pytest.mark.asyncio
@pytest.mark.parametrize("date_source,key_source", [
    ("user_defined_attribute", "physical_column"),
    ("physical_column", "user_defined_attribute"),
])
async def test_uda_dependency_without_complete_definition_is_unchecked(
    date_source, key_source,
):
    result, router, _ = await _run(
        [{"period_key": 202609, "txn_date": "2026-09-01"}],
        date_source=date_source, key_source=key_source,
    )
    assert result.clean_scopes == set()
    assert [issue["issue_type"] for issue in result.issues] == [kec.UNCHECKED]
    assert "calculated key or date" in result.issues[0]["detail"]["reason_params"]["error"]
    router.assert_not_awaited()


def _calculated_metadata():
    table_id = str(uuid.uuid4())
    return {
        "tables": [{"id": table_id, "alias": "orders", "physical_name": "orders"}],
        "columns": [{"id": str(uuid.uuid4()), "model_table_id": table_id, "column_name": "raw_date", "data_type": "date"}],
        "user_defined_attributes": [
            {"id": str(uuid.uuid4()), "table_id": table_id, "name": "base_date", "expression": '"raw_date"', "output_data_type": "date"},
            {"id": str(uuid.uuid4()), "table_id": table_id, "name": "txn_date", "expression": 'CAST("base_date" AS DATE)', "output_data_type": "date"},
            {"id": str(uuid.uuid4()), "table_id": table_id, "name": "period_key", "expression": 'EXTRACT(YEAR FROM "txn_date") * 100 + EXTRACT(MONTH FROM "txn_date")', "output_data_type": "integer"},
        ],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("key", [202609, 202608])
async def test_complete_calculated_dependency_population_has_real_health_outcome(key):
    result, router, _ = await _run(
        [{"period_key": key, "txn_date": "2026-09-01"}],
        date_source="user_defined_attribute", key_source="user_defined_attribute",
        calculated_metadata=_calculated_metadata(),
    )
    router.assert_awaited_once()
    if key == 202609:
        assert result.issues == [] and len(result.clean_scopes) == 1
    else:
        assert not result.clean_scopes
        assert [issue["issue_type"] for issue in result.issues] == [kec.MISMATCH]


def test_dependency_basis_detects_nested_expression_and_physical_identity_changes():
    import copy
    metadata = _calculated_metadata()
    root = metadata["user_defined_attributes"][-1]["id"]
    expected = kec._calculated_dependencies([root], metadata["user_defined_attributes"], metadata["columns"], metadata["tables"])
    for family, field, value in [("user_defined_attributes", "expression", '"raw_date" + INTERVAL \'1 DAY\''), ("columns", "data_type", "timestamp"), ("tables", "physical_name", "different_orders")]:
        changed = copy.deepcopy(metadata)
        changed[family][0][field] = value
        assert kec._calculated_dependencies([root], changed["user_defined_attributes"], changed["columns"], changed["tables"]) != expected


@pytest.mark.asyncio
async def test_nested_draft_dependency_edit_cannot_report_deployed_calculation_clean():
    result, router, _ = await _run(
        [{"period_key": 202609, "txn_date": "2026-09-01"}],
        date_source="user_defined_attribute", key_source="user_defined_attribute",
        calculated_metadata=_calculated_metadata(),
        dependency_edit='"raw_date" + INTERVAL \'1 DAY\'',
    )
    router.assert_not_awaited()
    assert not result.clean_scopes
    assert result.issues[0]["detail"]["reason_key"].endswith("notDeployed")


@pytest.mark.asyncio
async def test_calculated_health_requires_same_executed_deployment_receipt():
    result, router, _ = await _run(
        [{"period_key": 202609, "txn_date": "2026-09-01"}],
        date_source="user_defined_attribute", key_source="user_defined_attribute",
        calculated_metadata=_calculated_metadata(), binding=("v2", 2, "receipt-2"),
    )
    router.assert_awaited_once()
    assert not result.clean_scopes
    assert [issue["issue_type"] for issue in result.issues] == [kec.UNCHECKED]


@pytest.mark.asyncio
async def test_without_a_live_run_only_the_definitions_are_recorded():
    result, router, level = await _run([], run=False)
    router.assert_not_awaited()
    assert result.issues == [] and result.clean_scopes == set()
    (identity,) = result.definitions
    assert str(level.id) in identity
    assert str(level.key_attribute_id) in identity
    assert level.key_encoding in identity
    assert level.time_unit in identity


def _finding(user="user-1", persona=None, encoding="year_month_integer", level_id="L", key="K"):
    return {
        "level_id": level_id, "key_attribute_id": key, "key_encoding": encoding,
        "scope_user": user, "scope_persona": persona,
    }


def test_only_a_clean_check_of_the_same_scope_resolves_a_finding():
    check = kec.EncodingCheck(
        clean_scopes={kec.scope_key(_finding())},
        definitions={kec.definition_key("L", "K", "year_month_integer")},
    )
    assert _encoding_finding_resolved(_finding(), check) is True
    assert _encoding_finding_resolved(_finding(user="user-2"), check) is False
    assert _encoding_finding_resolved(_finding(persona="p-1"), check) is False


def test_a_metadata_only_run_never_resolves_a_finding():
    check = kec.EncodingCheck(definitions={kec.definition_key("L", "K", "year_month_integer")})
    assert _encoding_finding_resolved(_finding(), check) is False
    assert _encoding_finding_resolved(_finding(), None) is False


def test_a_finding_on_a_withdrawn_declaration_is_resolved():
    check = kec.EncodingCheck(definitions={kec.definition_key("L", "K", "year_month_text_dash")})
    assert _encoding_finding_resolved(_finding(), check) is True


def test_a_finding_survives_a_redeploy_until_the_declaration_is_checked_again():
    """Bug-10857: after a redeploy, opening the health screen without a live
    check must not clear a recorded mismatch. A clean check of the same
    declaration by the same user and persona does; so does the same finding
    recorded again for the new deployment (the newer row carries it)."""
    finding = {
        **_finding(), "date_source_id": "date-1", "time_unit": "month",
        "deployed_version_id": "v1", "deploy_epoch": "1",
    }
    newer = {**finding, "deployed_version_id": "v2", "deploy_epoch": "2"}
    declared = {kec.definition_key("L", "K", "year_month_integer", "date-1", "month")}

    metadata_only = kec.EncodingCheck(definitions=declared)
    assert _encoding_finding_resolved(finding, metadata_only, "key_encoding_mismatch") is False

    clean_now = kec.EncodingCheck(
        clean_scopes={kec.scope_key(newer)},
        clean_principal_scopes={kec.principal_scope_key(newer)},
        definitions=declared,
    )
    assert _encoding_finding_resolved(finding, clean_now, "key_encoding_mismatch") is True

    other_user = {**newer, "scope_user": "user-2"}
    clean_for_someone_else = kec.EncodingCheck(
        clean_scopes={kec.scope_key(other_user)},
        clean_principal_scopes={kec.principal_scope_key(other_user)},
        definitions=declared,
    )
    assert _encoding_finding_resolved(finding, clean_for_someone_else, "key_encoding_mismatch") is False

    found_again = kec.EncodingCheck(
        issues=[{"issue_type": "key_encoding_mismatch", "severity": "error", "detail": newer}],
        definitions=declared,
    )
    assert _encoding_finding_resolved(finding, found_again, "key_encoding_mismatch") is True


@pytest.mark.asyncio
async def test_a_declaration_identity_does_not_change_with_the_deployment():
    """The first run after a redeploy still recognises the stored finding."""
    result, _router, level = await _run([], run=False)
    (identity,) = result.definitions
    assert "v1" not in identity
