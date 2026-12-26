"""Tests for Block D — Date Hierarchy Batch-Create."""
from __future__ import annotations

import types
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.main import app
from src.auth.middleware import CurrentUser, get_current_user
from src.api.hierarchies import DATE_HIERARCHY_TEMPLATES
from .conftest import (
    TEST_TENANT,
    TEST_USER_ID,
    TEST_PROJECT_ID,
    TEST_MODEL_ID,
    async_gen_from,
    make_mock_db,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_SOURCE_ID = uuid.uuid4()


def _make_model():
    return types.SimpleNamespace(id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID)


def _make_cal_mt(cal_table_id: uuid.UUID):
    return types.SimpleNamespace(
        id=uuid.uuid4(),
        model_id=TEST_MODEL_ID,
        source_id=_SOURCE_ID,
        table_type="calendar", alias_of_table_id=None,
        physical_name="dim_date",
        alias="dim_date",
        display_name="Date Dimension",
        calendar_table_id=cal_table_id,
    )


def _make_cal_info(cal_table_id: uuid.UUID, *, calendar_type: str = "standard",
                   fiscal_year_start_month: int = 1):
    return types.SimpleNamespace(
        id=cal_table_id,
        # Its data source belongs to the model under test.
        data_source_id=_SOURCE_ID, model_id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID,
        date_column="date_key",
        calendar_type=calendar_type,
        fiscal_year_start_month=fiscal_year_start_month,
        autocreated=False,
    )


def _make_date_key_col(table_id: uuid.UUID):
    return types.SimpleNamespace(
        id=uuid.uuid4(),
        model_table_id=table_id,
        column_name="date_key",
        display_name="Date Key", drift_removed=False, description=None,
        data_type="date",
        is_nullable=False, is_hidden=False, hidden_reason=None,
    )


def _make_col(col_name: str, data_type: str = "date", table_id: uuid.UUID | None = None):
    from src.api.hierarchies import _UnassignedDateAttr
    tbl_id = table_id or uuid.uuid4()
    return _UnassignedDateAttr(
        id=uuid.uuid4(),
        column_name=col_name,
        display_name=col_name,
        data_type=data_type,
        table_id=tbl_id,
        table_alias="fact_sales",
        is_uda=False,
    )


@pytest.fixture
def auth_modeler():
    user = CurrentUser(user_id=TEST_USER_ID, tenant_id=TEST_TENANT, email=TEST_USER_ID)
    app.dependency_overrides[get_current_user] = lambda: user
    yield user
    app.dependency_overrides.pop(get_current_user, None)


@pytest.fixture
async def modeler_client(auth_modeler):
    import httpx
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as ac:
        yield ac


# ---------------------------------------------------------------------------
# D.1 — date hierarchy templates
# ---------------------------------------------------------------------------

def test_date_hierarchy_templates_defined():
    """All expected grain templates are present."""
    for grain in ("y_m_d", "y_q_m_d", "y_h_q_m_d", "y_w_d", "y_m_w_d"):
        assert grain in DATE_HIERARCHY_TEMPLATES
        assert len(DATE_HIERARCHY_TEMPLATES[grain]) >= 3


# ---------------------------------------------------------------------------
# D.2 — Batch create endpoint tests
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_batch_date_creates_three_hierarchies(modeler_client):
    """3 unassigned date columns -> 3 hierarchies.

    Bug-6722: for expression-capable calendar types (standard), the
    hierarchies are created directly on the fact table with no
    calendar-alias join, so created_aliases == 0.

    Bug-14703: without a grain the registered calendar generates all of its
    levels, and each hierarchy records that calendar type as its template.
    """
    from shared.db.models import CalendarTable, HierarchyDefinition, HierarchyLevel, Model, ModelTable

    cal_table_id = uuid.uuid4()
    cal_mt = _make_cal_mt(cal_table_id)
    cal_info = _make_cal_info(cal_table_id)

    col1 = _make_col("order_date")
    col2 = _make_col("ship_date")
    col3 = _make_col("created_at", "timestamp")

    mock_db = make_mock_db()

    def _get_dispatch(cls, pk):
        if cls is Model:
            return _make_model()
        if cls is ModelTable:
            return cal_mt
        if cls is CalendarTable:
            return cal_info
        return None

    mock_db.get = AsyncMock(side_effect=_get_dispatch)

    # Each source date starts without an existing hierarchy or reusable dimensions.
    empty = MagicMock()
    empty.scalar_one_or_none.return_value = None
    empty.all.return_value = []
    empty.scalars.return_value.all.return_value = []
    mock_db.execute = AsyncMock(return_value=empty)

    unassigned_attrs = [col1, col2, col3]

    with (
        patch("src.api.hierarchies.get_tenant_db", async_gen_from(mock_db)),
        patch(
            "src.api.hierarchies._get_unassigned_date_cols",
            AsyncMock(return_value=unassigned_attrs),
        ),
    ):
        url = f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/hierarchies/batch-date"
        body = {"calendar_table_id": str(cal_mt.id), "measure_ids": []}
        refused = await modeler_client.post(url, json={**body, "grain": "y_w_d"})
        assert refused.status_code == 422, refused.text
        assert refused.json()["detail"]["field"] == "grain"
        resp = await modeler_client.post(url, json=body)
        added_before_grain = len(mock_db.add.call_args_list)
        narrowed = await modeler_client.post(url, json={**body, "grain": "y_q_m_d"})

    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["created_hierarchies"] == 3
    assert body["created_aliases"] == 0
    assert body["skipped"] == []
    added = [row for (row,), _ in mock_db.add.call_args_list]
    levels = [row for row in added[:added_before_grain] if isinstance(row, HierarchyLevel)]
    assert [level.time_unit for level in levels] == ["year", "half", "quarter", "month", "day"] * 3
    hierarchies = [row for row in added[:added_before_grain] if isinstance(row, HierarchyDefinition)]
    assert [hierarchy.date_config["template"] for hierarchy in hierarchies] == ["standard"] * 3
    # A requested grain narrows the calendar's own levels.
    assert narrowed.status_code == 201, narrowed.text
    levels = [row for row in added[added_before_grain:] if isinstance(row, HierarchyLevel)]
    assert [(level.ordinal, level.time_unit) for level in levels] == [
        (0, "year"), (1, "quarter"), (2, "month"), (3, "day"),
    ] * 3
    hierarchies = [row for row in added[added_before_grain:] if isinstance(row, HierarchyDefinition)]
    assert [hierarchy.date_config["template"] for hierarchy in hierarchies] == ["y_q_m_d"] * 3


@pytest.mark.asyncio
async def test_batch_date_skips_already_assigned(modeler_client):
    """When all date columns are already assigned, response has 0 created."""
    from shared.db.models import CalendarTable, Model, ModelTable

    cal_table_id = uuid.uuid4()
    cal_mt = _make_cal_mt(cal_table_id)
    cal_info = _make_cal_info(cal_table_id)
    date_key_col = _make_date_key_col(cal_mt.id)

    mock_db = make_mock_db()

    def _get_dispatch(cls, pk):
        if cls is Model:
            return _make_model()
        if cls is ModelTable:
            return cal_mt
        if cls is CalendarTable:
            return cal_info
        return None

    mock_db.get = AsyncMock(side_effect=_get_dispatch)

    date_key_result = MagicMock()
    date_key_result.scalar_one_or_none.return_value = date_key_col
    mock_db.execute = AsyncMock(return_value=date_key_result)

    with (
        patch("src.api.hierarchies.get_tenant_db", async_gen_from(mock_db)),
        patch(
            "src.api.hierarchies._get_unassigned_date_cols",
            AsyncMock(return_value=[]),  # nothing unassigned
        ),
    ):
        resp = await modeler_client.post(
            f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/hierarchies/batch-date",
            json={
                "grain": "y_m_d",
                "calendar_table_id": str(cal_mt.id),
                "measure_ids": [],
            },
        )

    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["created_hierarchies"] == 0
    assert body["created_aliases"] == 0
    assert body["skipped"] == []


@pytest.mark.asyncio
async def test_batch_date_skips_calendar_table_own_columns(modeler_client):
    """Columns that belong to the calendar table itself are skipped."""
    from shared.db.models import CalendarTable, Model, ModelTable

    cal_table_id = uuid.uuid4()
    cal_mt = _make_cal_mt(cal_table_id)
    cal_info = _make_cal_info(cal_table_id)
    date_key_col = _make_date_key_col(cal_mt.id)

    from src.api.hierarchies import _UnassignedDateAttr
    cal_col_attr = _UnassignedDateAttr(
        id=uuid.uuid4(),
        column_name="date_key",
        display_name="Date Key",
        data_type="date",
        table_id=cal_mt.id,
        table_alias="dim_date",
        is_uda=False,
    )

    mock_db = make_mock_db()

    def _get_dispatch(cls, pk):
        if cls is Model:
            return _make_model()
        if cls is ModelTable:
            return cal_mt
        if cls is CalendarTable:
            return cal_info
        return None

    mock_db.get = AsyncMock(side_effect=_get_dispatch)

    date_key_result = MagicMock()
    date_key_result.scalar_one_or_none.return_value = date_key_col
    mock_db.execute = AsyncMock(return_value=date_key_result)

    with (
        patch("src.api.hierarchies.get_tenant_db", async_gen_from(mock_db)),
        patch(
            "src.api.hierarchies._get_unassigned_date_cols",
            AsyncMock(return_value=[cal_col_attr]),
        ),
    ):
        resp = await modeler_client.post(
            f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/hierarchies/batch-date",
            json={
                "grain": "y_m_d",
                "calendar_table_id": str(cal_mt.id),
                "measure_ids": [],
            },
        )

    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["created_hierarchies"] == 0
    assert len(body["skipped"]) == 1
    assert body["skipped"][0]["reason"] == "column belongs to calendar table"


@pytest.mark.asyncio
async def test_batch_date_table_bound_creates_aliases(modeler_client):
    """Bug-6722: table-bound calendar types (retail_445) still create aliases.

    Expression-capable types (standard) skip the alias+join, but table-bound
    types need the physical calendar table columns (retail_year, etc.), so
    they must retain the alias+join path.
    """
    from shared.db.models import CalendarTable, HierarchyLevel, Join, Model, ModelColumn, ModelTable

    cal_table_id = uuid.uuid4()
    cal_mt = _make_cal_mt(cal_table_id)
    cal_info = _make_cal_info(cal_table_id, calendar_type="retail_445")
    cal_info.year_caption_column = "year_label"
    cal_info.year_column = "store_year"
    cal_info.week_column = "store_week"
    date_key_col = _make_date_key_col(cal_mt.id)
    period_columns = [
        ModelColumn(
            id=uuid.uuid4(), model_table_id=cal_mt.id, column_name=name,
            data_type="integer", is_nullable=False, is_hidden=False,
        )
        for name in ("store_year", "retail_quarter", "retail_period", "store_week")
    ]

    col1 = _make_col("order_date")

    mock_db = make_mock_db()

    def _get_dispatch(cls, pk):
        if cls is Model:
            return _make_model()
        if cls is ModelTable:
            return cal_mt
        if cls is CalendarTable:
            return cal_info
        return None

    mock_db.get = AsyncMock(side_effect=_get_dispatch)

    date_key_result = MagicMock()
    date_key_result.scalar_one_or_none.return_value = date_key_col
    hier_name_check = MagicMock()
    hier_name_check.scalar_one_or_none.return_value = None
    alias_query = MagicMock()
    alias_query.scalars.return_value.all.return_value = []
    dim_check = MagicMock()
    dim_check.scalar_one_or_none.return_value = None
    dim_check.scalars.return_value.all.return_value = []
    mock_db.execute = AsyncMock(side_effect=[
        date_key_result, hier_name_check, [], alias_query,
        dim_check, dim_check, dim_check, dim_check, dim_check,
    ])
    mock_db.scalars = AsyncMock(return_value=MagicMock(all=MagicMock(return_value=period_columns)))

    def assign_id(row):
        if row.id is None:
            row.id = uuid.uuid4()

    mock_db.add.side_effect = assign_id

    from types import SimpleNamespace

    with (
        patch(
            "src.api.calendar._load_source_with_connection",
            AsyncMock(return_value=(
                SimpleNamespace(id=cal_mt.source_id, config={}, default_schema="public"),
                SimpleNamespace(connection_type="postgresql", config={}),
            )),
        ),
        patch(
            "src.api.calendar._introspect_batch_via_router",
            AsyncMock(return_value={"calendar_join_key": ([], ["duplicate_key"], None)}),
        ),
        patch("src.api.hierarchies.get_tenant_db", async_gen_from(mock_db)),
        patch(
            "src.api.hierarchies._get_unassigned_date_cols",
            AsyncMock(return_value=[col1]),
        ),
    ):
        resp = await modeler_client.post(
            f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/hierarchies/batch-date",
            json={
                "calendar_table_id": str(cal_mt.id),
                "measure_ids": [],
            },
        )

    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["created_hierarchies"] == 1
    assert body["created_aliases"] == 1  # table-bound creates alias
    assert body["skipped"] == []
    rows = [call.args[0] for call in mock_db.add.call_args_list]
    levels = [row for row in rows if isinstance(row, HierarchyLevel)]
    assert [level.time_unit for level in levels] == ["year", "week"]
    level_keys = {level.key_attribute_id for level in levels}
    period_copies = {row.id for row in rows if isinstance(row, ModelColumn) and row.data_type == "integer"}
    assert len(level_keys) == 2 and level_keys == period_copies
    assert next(row for row in rows if isinstance(row, Join)).left_column_id == col1.id


@pytest.mark.asyncio
async def test_batch_date_invalid_grain_returns_422(modeler_client):
    """An unrecognised grain key returns 422."""
    from shared.db.models import CalendarTable, Model, ModelTable

    cal_table_id = uuid.uuid4()
    cal_mt = _make_cal_mt(cal_table_id)

    mock_db = make_mock_db()

    def _get_dispatch(cls, pk):
        if cls is Model:
            return _make_model()
        if cls is ModelTable:
            return cal_mt
        return None

    mock_db.get = AsyncMock(side_effect=_get_dispatch)

    with patch("src.api.hierarchies.get_tenant_db", async_gen_from(mock_db)):
        resp = await modeler_client.post(
            f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/hierarchies/batch-date",
            json={
                "grain": "unknown_grain",
                "calendar_table_id": str(cal_mt.id),
                "measure_ids": [],
            },
        )

    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_unassigned_dates_endpoint_returns_list(modeler_client):
    """GET /columns/unassigned-dates returns list of unassigned date columns."""
    col1 = _make_col("order_date")
    col2 = _make_col("created_at", "timestamp")

    mock_db = make_mock_db()

    from shared.db.models import Model
    mock_db.get = AsyncMock(return_value=_make_model())

    with (
        patch("src.api.hierarchies.get_tenant_db", async_gen_from(mock_db)),
        patch(
            "src.api.hierarchies._get_unassigned_date_cols",
            AsyncMock(return_value=[col1, col2]),
        ),
    ):
        resp = await modeler_client.get(
            f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/columns/unassigned-dates"
        )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert len(body) == 2
    names = {item["column_name"] for item in body}
    assert names == {"order_date", "created_at"}


