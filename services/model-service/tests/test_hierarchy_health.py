"""Tests for hierarchy health monitor (Block D)."""
import types
import pytest
from uuid import uuid4
from unittest.mock import AsyncMock, MagicMock, patch

from shared.tests.scoped_records import scoped_scalar

PROJECT_ID = uuid4()


def _answer_scoped_reads(db):
    """Columns and tables through their parents, and the table's connector."""
    entity_read = scoped_scalar(db, project_id=PROJECT_ID)

    async def scalar(statement):
        if [column["name"] for column in statement.column_descriptions] == ["connection_type"]:
            return "postgresql"
        return await entity_read(statement)

    db.scalar = AsyncMock(side_effect=scalar)


@pytest.fixture(autouse=True)
def _no_issue_persistence():
    """These tests assert health verdicts over mocked sessions. Persisting the
    findings (Bug-10207) is covered against real PostgreSQL in
    tests/integration/test_bug10207_hierarchy_health_persistence_db.py."""
    with patch(
        "src.api.hierarchy_health.sync_hierarchy_health_issues", new=AsyncMock(),
    ):
        yield


@pytest.mark.asyncio
async def test_probe_members_denied_for_non_modeler(client):
    from src.api import hierarchy_health as hh
    from .conftest import TEST_MODEL_ID, TEST_PROJECT_ID, async_gen_from

    db = AsyncMock()
    db.execute.return_value.scalar_one_or_none = lambda: types.SimpleNamespace(
        project_id=TEST_PROJECT_ID, model_id=TEST_MODEL_ID, role="viewer",
    )
    with (
        patch("src.auth.rbac.get_tenant_db", async_gen_from(db)),
        patch.object(hh, "_get_model_hierarchy_health", new=AsyncMock()) as probe,
    ):
        response = await client.get(
            f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/hierarchy-health",
            params={"probe_members": "true"},
        )
    assert response.status_code == 403, response.text
    assert "modeler" in response.json()["detail"]
    probe.assert_not_awaited()


@pytest.mark.asyncio
async def test_probe_members_allowed_for_modeler():
    """A modeler may run the member-integrity probe."""
    from src.api import hierarchy_health as hh

    project_id = uuid4()
    model_id = uuid4()
    db = AsyncMock()

    async def _gen(_tenant):
        yield db

    with (
        patch.object(hh, "get_tenant_db", _gen),
        patch.object(hh, "enforce_model_scope", lambda *a, **k: None),
        patch.object(hh, "ensure_model_in_project", new=AsyncMock()),
        patch.object(hh, "resolve_effective_persona", new=AsyncMock(return_value=None)),
        patch.object(hh, "select_credential", lambda _r: types.SimpleNamespace(token="tok")),
        patch.object(
            hh, "_get_model_hierarchy_health", new=AsyncMock(return_value=[]),
        ) as get_health,
    ):
        result = await hh.get_hierarchy_health(
            request=MagicMock(),
            project_id=project_id,
            model_id=model_id,
            probe_members=True,
            current_user=types.SimpleNamespace(tenant_id="t1", user_id="u1"),
        )
    assert result == []
    # The probe was passed through to the health computation.
    assert get_health.await_args.kwargs["probe_members"] is True


@pytest.mark.asyncio
async def test_health_check_empty_levels_is_error():
    from src.api.hierarchy_health import _check_hierarchy_health

    db = AsyncMock()
    hier = MagicMock()
    hier.id = uuid4()
    hier.model_id = uuid4()
    hier.type = "explicit"

    levels_result = MagicMock()
    levels_result.scalars.return_value.all.return_value = []

    join_result = MagicMock()
    join_result.all.return_value = []

    fact_result = MagicMock()
    fact_result.scalars.return_value.all.return_value = []

    links_result = MagicMock()
    links_result.scalars.return_value.all.return_value = []

    db.execute = AsyncMock(side_effect=[levels_result, join_result, fact_result, links_result])
    issues = await _check_hierarchy_health(db, hier)
    assert any(i["issue_type"] == "empty_levels" for i in issues)


@pytest.mark.asyncio
async def test_health_check_valid_hierarchy_no_issues():
    from src.api.hierarchy_health import _check_hierarchy_health

    db = AsyncMock()
    hier = MagicMock()
    hier.id = uuid4()
    hier.model_id = uuid4()
    hier.type = "date_embedded"
    hier.date_config = {"source_attribute_id": str(uuid4())}
    level = MagicMock()
    level.ordinal = 1
    level.name = "Year"
    level.key_attribute_id = uuid4()
    level.key_attribute_source = "physical_column"

    levels_result = MagicMock()
    levels_result.scalars.return_value.all.return_value = [level]

    table_id = uuid4()
    fact_id = uuid4()
    join_result = MagicMock()
    join_result.all.return_value = [(fact_id, table_id)]

    fact_result = MagicMock()
    fact_result.scalars.return_value.all.return_value = [fact_id]

    links_result = MagicMock()
    links_result.scalars.return_value.all.return_value = []

    db.execute = AsyncMock(side_effect=[levels_result, join_result, fact_result, links_result])
    row = types.SimpleNamespace(
        id=table_id, model_id=hier.model_id, model_table_id=table_id, column_name="order_date", data_type="date",
        alias="Orders", display_name=None, physical_name="orders", table_type="dim_detail",
    )
    db.get = AsyncMock(return_value=row)
    _answer_scoped_reads(db)
    issues = await _check_hierarchy_health(db, hier, project_id=PROJECT_ID)
    assert issues == []


@pytest.mark.asyncio
async def test_calendar_type_warning_uses_only_the_hierarchys_declared_calendar():
    """Different calendars can coexist; only an actual own binding can mismatch."""
    from shared.db.models import CalendarTable, ModelColumn, ModelTable
    from src.api.hierarchy_health import _check_hierarchy_health
    from .result_fakes import FakeResult

    model_id, fact_id, standard_id, retail_id, extra_id = [uuid4() for _ in range(5)]
    standard_calendar, retail_calendar, date_id = [uuid4() for _ in range(3)]
    tables = {
        identity: types.SimpleNamespace(
            id=identity, model_id=model_id, calendar_table_id=calendar,
            alias="Calendar", display_name=None, physical_name="calendar", table_type="dim_detail",
        )
        for identity, calendar in (
            (fact_id, None), (standard_id, standard_calendar),
            (retail_id, retail_calendar), (extra_id, retail_calendar),
        )
    }
    date_column = types.SimpleNamespace(
        model_table_id=standard_id, column_name="date_key", data_type="date",
    )
    calendars = {
        standard_calendar: types.SimpleNamespace(calendar_type="standard"),
        retail_calendar: types.SimpleNamespace(calendar_type="retail_445"),
    }
    aliases = [(standard_id, standard_calendar), (retail_id, retail_calendar),
               (extra_id, retail_calendar)]
    db = AsyncMock()

    async def get(entity, identity):
        if entity is ModelColumn:
            return date_column if str(identity) == str(date_id) else None
        if entity is ModelTable:
            return tables.get(identity)
        if entity is CalendarTable:
            return calendars.get(identity)
        return None

    async def execute(statement):
        sql = str(statement)
        if "FROM joins" in sql:
            return FakeResult([(fact_id, identity) for identity in tables if identity != fact_id])
        if "model_tables.calendar_table_id" in sql:
            return FakeResult(aliases)
        return FakeResult([fact_id])

    db.get.side_effect = get
    db.execute.side_effect = execute
    _answer_scoped_reads(db)
    hier = types.SimpleNamespace(
        id=uuid4(), model_id=model_id, type="explicit", dimension_kind="time",
        calendar_type="standard", date_config={
            "source_attribute_id": str(date_id), "source_attribute_source": "physical_column",
        },
    )
    for order in (aliases, list(reversed(aliases))):
        aliases = order
        issues = await _check_hierarchy_health(db, hier, levels=[], project_id=PROJECT_ID)
        assert not [item for item in issues if item["issue_type"] == "calendar_type_mismatch"]

    # An expression hierarchy on the fact's own date has no calendar binding.
    date_column.model_table_id = fact_id
    issues = await _check_hierarchy_health(db, hier, levels=[], project_id=PROJECT_ID)
    assert not [item for item in issues if item["issue_type"] == "calendar_type_mismatch"]

    # A generated hierarchy records its calendar even when its date is on the fact.
    hier.date_config["calendar_table_id"] = str(retail_calendar)
    issues = await _check_hierarchy_health(db, hier, levels=[], project_id=PROJECT_ID)
    warnings = [item for item in issues if item["issue_type"] == "calendar_type_mismatch"]
    assert len(warnings) == 1
    assert warnings[0]["detail"]["calendar_table_id"] == str(retail_calendar)
    assert warnings[0]["detail"]["actual_type"] == "retail_445"


def _fact_dated_hierarchy_db(level_table_id, *, model_id, fact_ids, calendars, aliases, joins):
    """A session whose period date sits on the first fact and whose one level
    key column sits on ``level_table_id``."""
    from shared.db.models import CalendarTable, ModelColumn, ModelTable
    from .result_fakes import FakeResult

    date_id, level_key_id = uuid4(), uuid4()
    columns = {
        date_id: types.SimpleNamespace(model_table_id=fact_ids[0], column_name="order_date", data_type="date"),
        level_key_id: types.SimpleNamespace(model_table_id=level_table_id, column_name="year_key", data_type="int"),
    }
    tables = {
        identity: types.SimpleNamespace(
            id=identity, model_id=model_id, alias=None, display_name=None, physical_name="table",
            table_type="fact" if identity in fact_ids else "dim_detail",
        )
        for identity in {*fact_ids, level_table_id}
    }
    db = AsyncMock()

    async def get(entity, identity):
        if entity is ModelColumn:
            return columns.get(identity)
        if entity is ModelTable:
            return tables.get(identity)
        if entity is CalendarTable:
            return calendars.get(identity)
        return None

    async def execute(statement):
        sql = str(statement)
        if "FROM joins" in sql:
            return FakeResult(joins)
        if "model_tables.calendar_table_id" in sql:
            return FakeResult(aliases)
        if "FROM model_tables" in sql:
            return FakeResult(fact_ids)
        return FakeResult([])

    db.get.side_effect = get
    db.execute.side_effect = execute
    _answer_scoped_reads(db)
    level = types.SimpleNamespace(
        id=uuid4(), name="Year", ordinal=1, time_unit="year",
        key_attribute_id=level_key_id, key_attribute_source="physical_column",
    )
    return db, level, date_id


@pytest.mark.asyncio
async def test_calendar_type_mismatch_follows_the_calendar_supplying_level_keys():
    """Bug-11524: the period date is on the fact but the levels come from a
    joined standard calendar; a retail_445 hierarchy must report the mismatch."""
    from src.api.hierarchy_health import _check_hierarchy_health

    model_id, fact_id, standard_alias = uuid4(), uuid4(), uuid4()
    standard_calendar = uuid4()
    db, level, date_id = _fact_dated_hierarchy_db(
        standard_alias, model_id=model_id, fact_ids=[fact_id],
        calendars={standard_calendar: types.SimpleNamespace(calendar_type="standard")},
        aliases=[(standard_alias, standard_calendar)],
        joins=[(fact_id, standard_alias)],
    )
    hier = types.SimpleNamespace(
        id=uuid4(), model_id=model_id, type="explicit", dimension_kind="time",
        calendar_type="retail_445", date_config={
            "source_attribute_id": str(date_id), "source_attribute_source": "physical_column",
        },
    )
    issues = await _check_hierarchy_health(db, hier, levels=[level], project_id=PROJECT_ID)
    warnings = [item for item in issues if item["issue_type"] == "calendar_type_mismatch"]
    assert len(warnings) == 1
    assert warnings[0]["detail"]["calendar_table_id"] == str(standard_calendar)
    assert warnings[0]["detail"]["actual_type"] == "standard"


@pytest.mark.asyncio
async def test_table_bound_hierarchy_without_its_own_calendar_is_reported_unbound():
    """Bug-11692: a reachable calendar of another type is not this retail
    hierarchy's binding; the missing calendar is reported."""
    from src.api.hierarchy_health import _check_hierarchy_health

    model_id, fact_id, standard_alias, standard_calendar = uuid4(), uuid4(), uuid4(), uuid4()
    db, level, date_id = _fact_dated_hierarchy_db(
        fact_id, model_id=model_id, fact_ids=[fact_id],
        calendars={standard_calendar: types.SimpleNamespace(calendar_type="standard")},
        aliases=[(standard_alias, standard_calendar)],
        joins=[(fact_id, standard_alias)],
    )
    hier = types.SimpleNamespace(
        id=uuid4(), model_id=model_id, type="explicit", dimension_kind="time",
        calendar_type="retail_445", date_config={
            "source_attribute_id": str(date_id), "source_attribute_source": "physical_column",
        },
    )
    issues = {item["issue_type"] for item in await _check_hierarchy_health(db, hier, levels=[level], project_id=PROJECT_ID)}
    assert "calendar_table_not_bound" in issues
    assert "calendar_type_mismatch" not in issues


@pytest.mark.asyncio
@pytest.mark.parametrize("connected", [True, False])
async def test_multi_fact_model_without_fact_groups_judges_each_fact_join_graph(connected):
    """Bug-11693: before fact groups are configured, a level joined to one of
    the facts is reachable; a disconnected one is still reported."""
    from src.api.hierarchy_health import _check_hierarchy_health

    model_id, fact_a, fact_b, dim = uuid4(), uuid4(), uuid4(), uuid4()
    db, level, _date_id = _fact_dated_hierarchy_db(
        dim, model_id=model_id, fact_ids=[fact_a, fact_b], calendars={}, aliases=[],
        joins=[(fact_b, dim)] if connected else [],
    )
    structure = types.SimpleNamespace(fact_group_reachable_tables={}, has_complete_fact_groups=False)
    hier = types.SimpleNamespace(
        id=uuid4(), model_id=model_id, type="explicit", dimension_kind=None,
        calendar_type=None, date_config=None,
    )
    issues = await _check_hierarchy_health(db, hier, [level], {model_id: structure})
    unreachable = [i for i in issues if i["issue_type"] == "unreachable_level_table"]
    assert bool(unreachable) is not connected


@pytest.mark.asyncio
async def test_multi_fact_health_run_loads_the_model_structure_once():
    """Bug-11525: one whole-model run reuses one model structure."""
    from src.api.hierarchy_health import _check_hierarchy_health

    model_id, fact_a, fact_b = uuid4(), uuid4(), uuid4()
    db, level, date_id = _fact_dated_hierarchy_db(
        fact_a, model_id=model_id, fact_ids=[fact_a, fact_b], calendars={}, aliases=[], joins=[],
    )
    structure = types.SimpleNamespace(
        fact_group_reachable_tables={uuid4(): frozenset({fact_a}), uuid4(): frozenset({fact_b})},
        has_complete_fact_groups=True,
    )
    hiers = [
        types.SimpleNamespace(
            id=uuid4(), model_id=model_id, type="explicit", dimension_kind=None,
            calendar_type=None, date_config=None,
        )
        for _ in range(3)
    ]
    load = AsyncMock(return_value=structure)
    structures: dict = {}
    with patch("shared.semantic.model_validator._load_model_structure", new=load):
        for hier in hiers:
            issues = await _check_hierarchy_health(db, hier, [level], structures)
            assert not [i for i in issues if i["issue_type"] == "unreachable_level_table"]
    load.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("time_unit,warning", [
    ("year", True), ("quarter", True), ("month", True), ("week", True),
    ("day", True), ("half", True), (None, True),
])
@pytest.mark.parametrize("source", ["physical_column", "user_defined_attribute"])
@pytest.mark.parametrize("declared", [False, True])
async def test_full_date_period_key_warning_requires_a_comparison_value(time_unit, warning, source, declared):
    from src.api.hierarchy_health import _append_unrepeated_level_warning

    db = AsyncMock()
    db.scalar.return_value = uuid4() if declared else None
    db.get.return_value = types.SimpleNamespace(data_type="date", output_data_type="date")
    levels = [
        types.SimpleNamespace(ordinal=0, name="Parent", key_attribute_id=uuid4()),
        types.SimpleNamespace(ordinal=1, name="Declared level", key_attribute_id=uuid4(),
                              key_attribute_source=source, time_unit=time_unit),
    ]
    issues = []
    await _append_unrepeated_level_warning(db, issues, types.SimpleNamespace(name="Periods"), levels)
    assert [item["issue_type"] for item in issues] == (["period_level_never_repeats"] if warning and not declared else [])


@pytest.mark.asyncio
async def test_get_model_health_returns_per_hierarchy_status():
    from src.api.hierarchy_health import _get_model_hierarchy_health

    db = AsyncMock()
    hier = MagicMock()
    hier.id = uuid4()
    hier.name = "Date Hierarchy"
    hier.type = "explicit"

    hier_result = MagicMock()
    hier_result.scalars.return_value.all.return_value = [hier]

    levels_result = MagicMock()
    levels_result.scalars.return_value.all.return_value = []

    join_result = MagicMock()
    join_result.all.return_value = []

    fact_result = MagicMock()
    fact_result.scalars.return_value.all.return_value = []

    links_result = MagicMock()
    links_result.scalars.return_value.all.return_value = []

    db.execute = AsyncMock(side_effect=[hier_result, levels_result, join_result, fact_result, links_result])

    health = await _get_model_hierarchy_health(db, model_id=uuid4())
    assert len(health) == 1
    assert health[0]["status"] == "error"


# ---------------------------------------------------------------------------
# Bug-8510 — the response must SAY whether member integrity was checked.
#
# `status` reports only what the checks that RAN found. With probe_members
# false the member probe never runs, so a hierarchy whose source data is full
# of orphan members still comes back `status: "ok", issues: []`. Every consumer
# used to have to reconstruct the probe state from the request it sent (the
# frontend got that wrong twice), so the API now states it per hierarchy.
# Tier: T1 (producer/consumer contract).
# ---------------------------------------------------------------------------


def _clean_hierarchy():
    """A hierarchy whose METADATA checks all pass, so status is 'ok'."""
    return types.SimpleNamespace(
        id=uuid4(),
        name="Geography",
        model_id=uuid4(),
        type="date_embedded",
        date_config={"source_attribute_id": str(uuid4())},
        dimension_kind="time",
        calendar_type=None,
    )


def _clean_metadata_db(hier):
    """DB serving the four queries a level-less metadata check makes."""
    db = AsyncMock()
    hier_result = MagicMock()
    hier_result.scalars.return_value.all.return_value = [hier]
    levels_result = MagicMock()
    levels_result.scalars.return_value.all.return_value = []
    join_result = MagicMock()
    join_result.all.return_value = []
    fact_result = MagicMock()
    fact_result.scalars.return_value.all.return_value = []
    db.execute = AsyncMock(
        side_effect=[hier_result, levels_result, join_result, fact_result]
    )
    return db


@pytest.mark.asyncio
async def test_metadata_only_result_declares_member_integrity_unchecked():
    """The exact probe_members=false shape: clean metadata, no member issues —
    and an explicit statement that members were never looked at."""
    from src.api.hierarchy_health import _get_model_hierarchy_health

    hier = _clean_hierarchy()
    db = _clean_metadata_db(hier)

    with patch(
        "src.api.hierarchy_member_integrity.probe_hierarchy_member_integrity",
        new=AsyncMock(),
    ) as probe:
        health = await _get_model_hierarchy_health(
            db, hier.model_id, project_id=uuid4(), probe_members=False,
        )

    probe.assert_not_awaited()
    # F-016-08: clean metadata with NO member probe reports "unverified_members",
    # not "ok" — the member checks never ran, so orphans are not ruled out.
    assert health == [{
        "hierarchy_id": str(hier.id),
        "hierarchy_name": "Geography",
        "status": "unverified_members",
        "members_probed": False,
        "issues": [],
    }]


@pytest.mark.asyncio
async def test_fully_scanned_probe_declares_member_integrity_checked():
    from src.api.hierarchy_health import _get_model_hierarchy_health
    from src.api.hierarchy_member_integrity import MemberIntegrityProbeResult

    hier = _clean_hierarchy()
    db = _clean_metadata_db(hier)

    with patch(
        "src.api.hierarchy_member_integrity.probe_hierarchy_member_integrity",
        new=AsyncMock(return_value=MemberIntegrityProbeResult(
            issues=[], pairs_total=2, pairs_scanned=2,
        )),
    ):
        health = await _get_model_hierarchy_health(
            db, hier.model_id, project_id=uuid4(), probe_members=True,
        )

    assert health[0]["status"] == "ok"
    assert health[0]["members_probed"] is True


@pytest.mark.asyncio
async def test_partially_scanned_probe_does_not_claim_member_coverage():
    """The subtle false-healthy case: the probe RAN but skipped a level pair.

    The skip note is info severity, so there is no error/warning finding — but
    because coverage was partial (members_probed False), F-016-08 reports
    "unverified_members", not "ok". A consumer must not read a partial probe as
    a full clean bill of health.
    """
    from src.api.hierarchy_health import _get_model_hierarchy_health
    from src.api.hierarchy_member_integrity import MemberIntegrityProbeResult

    hier = _clean_hierarchy()
    db = _clean_metadata_db(hier)
    skip_note = {
        "issue_type": "member_integrity_unprobed",
        "severity": "info",
        "detail": {"parent_level": "Country", "child_level": "City"},
    }

    with patch(
        "src.api.hierarchy_member_integrity.probe_hierarchy_member_integrity",
        new=AsyncMock(return_value=MemberIntegrityProbeResult(
            issues=[skip_note], pairs_total=2, pairs_scanned=1,
        )),
    ):
        health = await _get_model_hierarchy_health(
            db, hier.model_id, project_id=uuid4(), probe_members=True,
        )

    assert health[0]["status"] == "unverified_members"
    assert health[0]["members_probed"] is False


@pytest.mark.asyncio
async def test_probe_requested_without_project_context_fails_closed():
    """No project context means the probe cannot resolve a connection and is
    skipped. The response must not imply it ran."""
    from src.api.hierarchy_health import _get_model_hierarchy_health

    hier = _clean_hierarchy()
    db = _clean_metadata_db(hier)

    health = await _get_model_hierarchy_health(
        db, hier.model_id, project_id=None, probe_members=True,
    )

    assert health[0]["members_probed"] is False


@pytest.mark.asyncio
async def test_endpoint_serialises_members_probed_to_the_client():
    """Producer/consumer alignment: the field must survive the response model,
    not be computed and then dropped on the way out."""
    from src.api import hierarchy_health as hh

    db = AsyncMock()

    async def _gen(_tenant):
        yield db

    entry = {
        "hierarchy_id": str(uuid4()),
        "hierarchy_name": "Geography",
        "status": "ok",
        "members_probed": False,
        "issues": [],
    }
    with (
        patch.object(hh, "get_tenant_db", _gen),
        patch.object(hh, "enforce_model_scope", lambda *a, **k: None),
        patch.object(hh, "ensure_model_in_project", new=AsyncMock()),
        patch.object(
            hh, "_get_model_hierarchy_health", new=AsyncMock(return_value=[entry]),
        ),
    ):
        result = await hh.get_hierarchy_health(
            request=MagicMock(),
            project_id=uuid4(),
            model_id=uuid4(),
            probe_members=False,
            current_user=types.SimpleNamespace(tenant_id="t1", user_id="u1"),
        )

    assert result[0].members_probed is False
    assert result[0].model_dump()["members_probed"] is False


@pytest.mark.asyncio
async def test_unreachable_table_in_disconnected_join_component():
    """A table in a disconnected component (not reachable from fact) is flagged."""
    from src.api.hierarchy_health import _check_hierarchy_health

    db = AsyncMock()
    hier = MagicMock()
    hier.id = uuid4()
    hier.model_id = uuid4()
    hier.type = "explicit"

    fact_id = uuid4()
    dim_connected = uuid4()
    dim_disconnected = uuid4()
    dim_other = uuid4()

    level = MagicMock()
    level.ordinal = 1
    level.name = "Disconnected Level"
    level.key_attribute_id = uuid4()
    level.key_attribute_source = "physical_column"

    levels_result = MagicMock()
    levels_result.scalars.return_value.all.return_value = [level]

    # Join graph: fact--dim_connected, dim_disconnected--dim_other (disconnected)
    join_result = MagicMock()
    join_result.all.return_value = [
        (fact_id, dim_connected),
        (dim_disconnected, dim_other),
    ]

    fact_result = MagicMock()
    fact_result.scalars.return_value.all.return_value = [fact_id]

    links_result = MagicMock()
    links_result.scalars.return_value.all.return_value = []

    db.execute = AsyncMock(side_effect=[levels_result, join_result, fact_result, links_result])
    col_mock = MagicMock()
    col_mock.model_table_id = dim_disconnected
    db.get = AsyncMock(return_value=col_mock)

    issues = await _check_hierarchy_health(db, hier)
    assert any(i["issue_type"] == "unreachable_level_table" for i in issues)


@pytest.mark.asyncio
async def test_level_on_fact_table_is_reachable():
    """A level on the fact table itself should not be flagged as unreachable."""
    from src.api.hierarchy_health import _check_hierarchy_health

    db = AsyncMock()
    hier = MagicMock()
    hier.id = uuid4()
    hier.model_id = uuid4()
    hier.type = "explicit"

    fact_id = uuid4()

    level = MagicMock()
    level.ordinal = 1
    level.name = "Fact Level"
    level.key_attribute_id = uuid4()
    level.key_attribute_source = "physical_column"

    levels_result = MagicMock()
    levels_result.scalars.return_value.all.return_value = [level]

    # No joins at all
    join_result = MagicMock()
    join_result.all.return_value = []

    fact_result = MagicMock()
    fact_result.scalars.return_value.all.return_value = [fact_id]

    links_result = MagicMock()
    links_result.scalars.return_value.all.return_value = []

    db.execute = AsyncMock(side_effect=[levels_result, join_result, fact_result, links_result])
    col_mock = MagicMock()
    col_mock.model_table_id = fact_id
    db.get = AsyncMock(return_value=col_mock)

    issues = await _check_hierarchy_health(db, hier)
    assert not any(i["issue_type"] == "unreachable_level_table" for i in issues)


@pytest.mark.asyncio
async def test_grain_suggestions_follow_level_key_ids_not_level_names():
    """Bug-10650: a slow-query miss is matched to a hierarchy level through the
    level's declared key attribute id, and the suggested grain is the rollup
    level's KEY DIMENSION name. A level whose display name merely equals the
    missed dimension ("month") does not match, and its name is never emitted."""
    from src.api import hierarchy_health as hh

    year_col, month_col, other_month_col = uuid4(), uuid4(), uuid4()
    d_year = types.SimpleNamespace(id=uuid4(), name="fiscal_year_key",
                                   source_column_id=year_col, user_defined_attribute_id=None)
    d_month = types.SimpleNamespace(id=uuid4(), name="month",
                                    source_column_id=month_col, user_defined_attribute_id=None)
    d_ship_month = types.SimpleNamespace(id=uuid4(), name="ship_month",
                                         source_column_id=other_month_col, user_defined_attribute_id=None)

    def _lvl(name, ordinal, col):
        return types.SimpleNamespace(name=name, ordinal=ordinal, key_attribute_id=col,
                                     key_attribute_source="physical_column", time_unit=None)

    h_order = types.SimpleNamespace(id=uuid4())
    h_ship = types.SimpleNamespace(id=uuid4())
    levels = {
        h_order.id: [_lvl("Year", 1, year_col), _lvl("Month", 2, month_col)],
        # Same level NAME "month", different key: must not match a miss on `month`.
        h_ship.id: [_lvl("Year", 1, uuid4()), _lvl("month", 2, other_month_col)],
    }
    miss = types.SimpleNamespace(requested_grain=["month"])

    def _scalars(rows):
        r = MagicMock()
        r.scalars.return_value.all.return_value = rows
        return r

    calls = iter([
        _scalars([miss]),
        _scalars([h_order, h_ship]),
        _scalars(levels[h_order.id]),
        _scalars(levels[h_ship.id]),
        _scalars([d_year, d_month, d_ship_month]),
    ])
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=lambda *_a, **_k: next(calls))

    async def _gen(_tenant):
        yield db

    with (
        patch.object(hh, "get_tenant_db", _gen),
        patch.object(hh, "enforce_model_scope", lambda *a, **k: None),
        patch.object(hh, "ensure_model_in_project", new=AsyncMock()),
    ):
        out = await hh.get_hierarchy_grain_suggestions(
            project_id=uuid4(), model_id=uuid4(),
            current_user=types.SimpleNamespace(tenant_id="t1", user_id="u1"),
        )
    assert [(s.hierarchy_id, s.grain) for s in out] == [(str(h_order.id), ["fiscal_year_key"])]
