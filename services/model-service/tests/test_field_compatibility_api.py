from __future__ import annotations

import types
import uuid
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from .result_fakes import FakeScalarResult
from shared.tests.scoped_records import scoped_scalar

from src.auth.middleware import CurrentEmbedUser, CurrentUser, get_current_user
from src.main import app
from shared.db.models import Model, ModelVersion, Persona, UserAccessBinding
from shared.model_snapshot.serialiser import SNAPSHOT_SCHEMA_VERSION


pytestmark = pytest.mark.unit


PROJECT_ID = uuid.uuid4()
MODEL_ID = uuid.uuid4()


class _ScalarResult:
    def __init__(self, items):
        self._items = items

    def scalars(self):
        return FakeScalarResult(self._items)

    def all(self):
        return self._items

    def scalar_one_or_none(self):
        return self._items[0] if self._items else None


async def _yield_db(db):
    yield db


def _field(field_id, name, display_name, column_id):
    return types.SimpleNamespace(
        id=field_id,
        name=name,
        display_name=display_name,
        source_column_id=column_id,
        user_defined_attribute_id=None,
        measure_type="standard",
        expression=None,
        is_additive=True,
        semi_additive_behavior=None,
        variant_kind=None,
        calc_agg_mode=None,
        default_agg="sum",
    )


def _fixture_rows():
    fact_id = uuid.uuid4()
    school_id = uuid.uuid4()
    teacher_id = uuid.uuid4()
    measure_col_id = uuid.uuid4()
    school_col_id = uuid.uuid4()
    teacher_col_id = uuid.uuid4()
    measure_id = uuid.uuid4()
    school_dim_id = uuid.uuid4()
    teacher_dim_id = uuid.uuid4()
    tables = [
        types.SimpleNamespace(id=fact_id, table_type="fact"),
        types.SimpleNamespace(id=school_id, table_type="dim_aggregate"),
        types.SimpleNamespace(id=teacher_id, table_type="dim_aggregate"),
    ]
    columns = [
        types.SimpleNamespace(id=measure_col_id, model_table_id=fact_id, is_hidden=False),
        types.SimpleNamespace(id=school_col_id, model_table_id=school_id, is_hidden=False),
        types.SimpleNamespace(id=teacher_col_id, model_table_id=teacher_id, is_hidden=True),
    ]
    joins = [
        types.SimpleNamespace(
            id=uuid.uuid4(),
            left_table_id=fact_id,
            right_table_id=school_id,
            join_type="many_to_one",
        )
    ]
    measures = [
        _field(measure_id, "average_student_age", "Average Student Age", measure_col_id)
    ]
    dimensions = [
        _field(school_dim_id, "school", "School", school_col_id),
        _field(teacher_dim_id, "teacher_name", "Teacher Name", teacher_col_id),
    ]
    return {
        "tables": tables,
        "columns": columns,
        "joins": joins,
        "dimensions": dimensions,
        "measures": measures,
        "udas": [],
        "measure_id": measure_id,
        "school_dim_id": school_dim_id,
        "teacher_dim_id": teacher_dim_id,
    }


def _snapshot_from_rows(rows, *, joins=None):
    def _dump(row):
        return dict(vars(row))

    return {
        "tables": [_dump(row) for row in rows["tables"]],
        "columns": [_dump(row) for row in rows["columns"]],
        "joins": [_dump(row) for row in (joins if joins is not None else rows["joins"])],
        "dimensions": [_dump(row) for row in rows["dimensions"]],
        "measures": [_dump(row) for row in rows["measures"]],
        "user_defined_attributes": [_dump(row) for row in rows["udas"]],
    }


def _mock_db(rows, *, model=None, version=None):
    db = AsyncMock()
    db.add = lambda _obj: None
    model = model or types.SimpleNamespace(
            id=MODEL_ID,
            project_id=PROJECT_ID,
            deployed_version_id=None,
        )

    async def _get(model_cls, row_id):
        if model_cls is Model and row_id == MODEL_ID:
            return model
        if model_cls is ModelVersion and version is not None and row_id == version.id:
            return version
        return None

    db.get = AsyncMock(side_effect=_get)
    db.scalar = scoped_scalar(db)
    sequence = [
        rows["tables"],
        rows["columns"],
        rows["joins"],
        rows["dimensions"],
        rows["measures"],
        rows["udas"],
    ]

    async def _execute(stmt):
        # The fixture model has no personas, so the persona resolver's
        # Technical-persona lookup (persona decision 4) finds none.
        if Persona.__table__ in stmt.get_final_froms():
            return _ScalarResult([])
        # Bug-10957: the matrix is built from the model definition only. Any
        # further read (the aggregate inventory, before this change) fails.
        assert sequence, f"unexpected read while building the matrix: {stmt}"
        return _ScalarResult(sequence.pop(0))

    db.execute = _execute
    return db


def _surface(*, measures, dimensions):
    """Stand-in for the query router's bound field surface of one caller."""
    async def _bound_field_ids(model_id, current_user, *, persona_id, family):
        return set({"measures": measures, "dimensions": dimensions}[family])
    return _bound_field_ids


def _deployed_surface(rows, version_id):
    """Router proof input for definition/matrix tests, with all fixture fields admitted."""
    return {
        "model_id": str(MODEL_ID), "deployed_version_id": str(version_id),
        "persona_id": None, "fact_group_id": None,
        "measures": [str(row.id) for row in rows["measures"]],
        "dimensions": [str(row.id) for row in rows["dimensions"]],
        "hierarchies": [], "columns": [], "user_defined_attributes": [],
        "targets": [],
    }


async def _persona_matrix(
    rows, persona, bound_field_ids, params, *, model=None, version=None,
    router_surface=None,
):
    db = _mock_db(rows, model=model, version=version)
    user = CurrentUser(
        user_id="analyst@example.com", tenant_id="tenant",
        email="analyst@example.com", role="viewer",
    )
    app.dependency_overrides[get_current_user] = lambda: user
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver",
        ) as client:
            with (
                patch(
                    "src.api.field_compatibility.get_tenant_db",
                    lambda tenant_id: _yield_db(db),
                ),
                patch(
                    "src.api.field_compatibility.resolve_effective_persona",
                    AsyncMock(return_value=persona),
                ),
                patch("src.api.field_compatibility.bound_field_ids", bound_field_ids),
                patch(
                    "src.api.field_compatibility.bound_field_surface",
                    AsyncMock(return_value=router_surface),
                ),
            ):
                return await client.get(
                    f"/api/v1/projects/{PROJECT_ID}/models/{MODEL_ID}/field-compatibility",
                    params=params,
                )
    finally:
        app.dependency_overrides.pop(get_current_user, None)


def _two_joined_dimensions():
    """The fixture with both dimensions joined to the measure and none hidden."""
    rows = _fixture_rows()
    rows["columns"][2].is_hidden = False
    rows["joins"].append(types.SimpleNamespace(
        id=uuid.uuid4(), left_table_id=rows["tables"][0].id,
        right_table_id=rows["tables"][2].id, join_type="many_to_one",
    ))
    return rows


@pytest.mark.asyncio
async def test_a_personas_matrix_is_evaluated_over_the_routers_bound_surface():
    """Which fields a persona has is the query router's answer. The persona's
    own lists are not read: here they name the other dimension, and the matrix
    still follows the surface."""
    rows = _two_joined_dimensions()
    persona = types.SimpleNamespace(
        id=uuid.uuid4(),
        included_measure_ids=[],
        included_dimension_ids=[str(rows["teacher_dim_id"])],
        includes_hidden_columns=False,
    )
    asked = []

    async def _bound_field_ids(model_id, current_user, *, persona_id, family):
        asked.append((model_id, persona_id, family))
        return {
            "measures": {rows["measure_id"]},
            "dimensions": {rows["school_dim_id"]},
        }[family]

    response = await _persona_matrix(rows, persona, _bound_field_ids, [
        ("measure_ids", str(rows["measure_id"])),
        ("dimension_ids", str(rows["school_dim_id"])),
        ("dimension_ids", str(rows["teacher_dim_id"])),
    ])

    assert response.status_code == 200
    assert sorted(asked) == [
        (str(MODEL_ID), str(persona.id), "dimensions"),
        (str(MODEL_ID), str(persona.id), "measures"),
    ]
    body = response.json()
    measure = body["measures"][str(rows["measure_id"])]
    assert measure["compatible_dimension_ids"] == [str(rows["school_dim_id"])]
    outside = measure["incompatible_dimensions"][str(rows["teacher_dim_id"])]
    assert outside["code"] == "UNKNOWN_FIELD"
    assert outside["compatible_dimension_names"] == ["School"]
    assert "Teacher Name" not in response.text
    assert "teacher_name" not in response.text


@pytest.mark.asyncio
async def test_a_measure_outside_the_personas_surface_is_not_in_its_matrix():
    rows = _two_joined_dimensions()
    persona = types.SimpleNamespace(
        id=uuid.uuid4(), included_measure_ids=[], included_dimension_ids=[],
        includes_hidden_columns=False,
    )
    surface = _surface(
        measures=set(),
        dimensions={rows["school_dim_id"], rows["teacher_dim_id"]},
    )

    listing = await _persona_matrix(rows, persona, surface, [])
    assert listing.status_code == 200
    assert listing.json()["measures"] == {}

    asked = await _persona_matrix(rows, persona, surface, [
        ("measure_ids", str(rows["measure_id"])),
        ("dimension_ids", str(rows["school_dim_id"])),
    ])
    assert asked.status_code == 200
    entry = asked.json()["measures"][str(rows["measure_id"])]
    assert entry["name"] is None
    assert entry["compatible_dimension_ids"] == []
    assert entry["incompatible_dimensions"][str(rows["school_dim_id"])]["code"] == "UNKNOWN_FIELD"
    assert "Average Student Age" not in asked.text


@pytest.mark.asyncio
async def test_a_persona_matrix_is_refused_when_the_router_gives_no_surface():
    from fastapi import HTTPException

    rows = _two_joined_dimensions()
    persona = types.SimpleNamespace(
        id=uuid.uuid4(), included_measure_ids=[], included_dimension_ids=[],
        includes_hidden_columns=False,
    )
    unavailable = AsyncMock(side_effect=HTTPException(
        status_code=503, detail="Governed field surface unavailable",
    ))
    response = await _persona_matrix(rows, persona, unavailable, [])
    assert response.status_code == 503
    assert response.json() == {"detail": "Governed field surface unavailable"}


@pytest.mark.asyncio
async def test_deployed_personaless_matrix_uses_router_bindable_surface():
    rows = _two_joined_dimensions()
    version_id = uuid.uuid4()
    model = types.SimpleNamespace(
        id=MODEL_ID, project_id=PROJECT_ID, deployed_version_id=version_id,
    )
    version = types.SimpleNamespace(
        id=version_id, model_id=MODEL_ID, snapshot_json=_snapshot_from_rows(rows),
    )
    surface = {
        "model_id": str(MODEL_ID), "deployed_version_id": str(version_id),
        "persona_id": None, "fact_group_id": None,
        "measures": [str(rows["measure_id"])],
        "dimensions": [str(rows["school_dim_id"])],
        "hierarchies": [], "columns": [], "user_defined_attributes": [],
        "targets": [],
    }
    never = AsyncMock(side_effect=AssertionError("must use the router-owned surface"))
    response = await _persona_matrix(
        rows, None, never,
        [("measure_ids", str(rows["measure_id"])),
         ("dimension_ids", str(rows["teacher_dim_id"]))],
        model=model, version=version, router_surface=surface,
    )
    assert response.status_code == 200
    body = response.json()
    assert body["field_surface"] == surface
    entry = body["measures"][str(rows["measure_id"])]
    assert entry["compatible_dimension_ids"] == [str(rows["school_dim_id"])]
    assert str(rows["teacher_dim_id"]) not in entry["compatible_dimension_ids"]
    assert entry["incompatible_dimensions"][str(rows["teacher_dim_id"])]["code"] == "UNKNOWN_FIELD"


@pytest.mark.asyncio
async def test_without_a_persona_the_whole_model_is_evaluated_and_no_surface_is_asked():
    rows = _two_joined_dimensions()
    never = AsyncMock(side_effect=AssertionError("no persona, no surface to ask for"))
    response = await _persona_matrix(rows, None, never, [])
    assert response.status_code == 200
    measure = response.json()["measures"][str(rows["measure_id"])]
    assert set(measure["compatible_dimension_ids"]) == {
        str(rows["school_dim_id"]), str(rows["teacher_dim_id"]),
    }


@pytest.mark.asyncio
async def test_selected_group_compatibility_consumes_router_verdict_through_existing_bridge():
    rows = _fixture_rows()
    version_id, group_id = uuid.uuid4(), uuid.uuid4()
    model = types.SimpleNamespace(id=MODEL_ID, project_id=PROJECT_ID, deployed_version_id=version_id)
    version = types.SimpleNamespace(id=version_id, model_id=MODEL_ID, snapshot_json=_snapshot_from_rows(rows))
    db = _mock_db(rows, model=model, version=version)
    user = CurrentUser(user_id="modeler@example.test", tenant_id="tenant", email="modeler@example.test", role="modeler", raw_token="test-token")
    payload = {"model_id": str(MODEL_ID), "deployed_version_id": str(version_id), "persona_id": None,
        "fact_group_id": str(group_id), "measures": [str(rows["measure_id"])], "dimensions": [],
        "hierarchies": [], "columns": [], "user_defined_attributes": [], "targets": []}
    app.dependency_overrides[get_current_user] = lambda: user
    real_client = httpx.AsyncClient
    seen = []
    def respond(request):
        seen.append(request)
        return httpx.Response(200, json=payload)
    def router_client(*args, **kwargs):
        return real_client(*args, **kwargs, transport=httpx.MockTransport(respond))
    try:
        async with real_client(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            with (
                patch("src.api.field_compatibility.get_tenant_db", lambda tenant_id: _yield_db(db)),
                patch("src.api._field_surface.httpx.AsyncClient", router_client),
            ):
                response = await client.get(f"/api/v1/projects/{PROJECT_ID}/models/{MODEL_ID}/field-compatibility",
                    params=[("fact_group_id", str(group_id)), ("expected_deployed_version_id", str(version_id)),
                            ("measure_ids", str(rows["measure_id"])), ("dimension_ids", str(rows["school_dim_id"]))])
                surface = await client.get(f"/api/v1/projects/{PROJECT_ID}/models/{MODEL_ID}/field-surface",
                    params={"fact_group_id": str(group_id), "expected_deployed_version_id": str(version_id)})
                stale = await client.get(f"/api/v1/projects/{PROJECT_ID}/models/{MODEL_ID}/field-surface",
                    params={"expected_deployed_version_id": str(uuid.uuid4())})
    finally:
        app.dependency_overrides.pop(get_current_user, None)
    assert response.status_code == 200
    body = response.json()
    assert body["field_surface"] == payload
    assert surface.status_code == 200 and surface.json() == payload
    assert stale.status_code == 409
    measure = body["measures"][str(rows["measure_id"])]
    assert measure["compatible_dimension_ids"] == []
    assert measure["incompatible_dimensions"][str(rows["school_dim_id"])]["code"] == "UNKNOWN_FIELD"
    assert seen[0].url.params["fact_group_id"] == str(group_id)
    assert seen[0].headers["authorization"] == "Bearer test-token"


@pytest.mark.asyncio
async def test_bug11145_scoped_compatibility_with_a_persona_reads_the_router_surface_once():
    """Bug-11145. A persona and a chosen fact group: one surface read answers
    both field families. Test escape: the scoped case had no persona, the
    persona cases had no scope, so the two fetches never met in one request.
    """
    rows = _fixture_rows()
    version_id, group_id, persona_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    model = types.SimpleNamespace(id=MODEL_ID, project_id=PROJECT_ID, deployed_version_id=version_id)
    version = types.SimpleNamespace(id=version_id, model_id=MODEL_ID, snapshot_json=_snapshot_from_rows(rows))
    db = _mock_db(rows, model=model, version=version)
    user = CurrentUser(user_id="modeler@example.test", tenant_id="tenant", email="modeler@example.test", role="modeler", raw_token="test-token")
    persona = types.SimpleNamespace(id=persona_id, includes_hidden_columns=False)
    payload = {"model_id": str(MODEL_ID), "deployed_version_id": str(version_id), "persona_id": str(persona_id),
        "fact_group_id": str(group_id), "measures": [str(rows["measure_id"])],
        "dimensions": [str(rows["school_dim_id"])],
        "hierarchies": [], "columns": [], "user_defined_attributes": [], "targets": []}
    app.dependency_overrides[get_current_user] = lambda: user
    real_client = httpx.AsyncClient
    seen = []
    def respond(request):
        seen.append(request)
        return httpx.Response(200, json=payload)
    def router_client(*args, **kwargs):
        return real_client(*args, **kwargs, transport=httpx.MockTransport(respond))
    try:
        async with real_client(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            with (
                patch("src.api.field_compatibility.get_tenant_db", lambda tenant_id: _yield_db(db)),
                patch("src.api.field_compatibility.resolve_effective_persona", AsyncMock(return_value=persona)),
                patch("src.api._field_surface.httpx.AsyncClient", router_client),
            ):
                response = await client.get(f"/api/v1/projects/{PROJECT_ID}/models/{MODEL_ID}/field-compatibility",
                    params=[("fact_group_id", str(group_id)), ("expected_deployed_version_id", str(version_id)),
                            ("measure_ids", str(rows["measure_id"])), ("dimension_ids", str(rows["school_dim_id"]))])
    finally:
        app.dependency_overrides.pop(get_current_user, None)
    assert response.status_code == 200
    assert len(seen) == 1
    assert seen[0].url.params["persona_id"] == str(persona_id)
    assert seen[0].url.params["fact_group_id"] == str(group_id)
    assert response.json()["field_surface"] == payload


@pytest.mark.asyncio
async def test_field_compatibility_endpoint_returns_business_messages():
    rows = _fixture_rows()
    db = _mock_db(rows)
    user = CurrentUser(
        user_id="modeler@example.com",
        tenant_id="tenant",
        email="modeler@example.com",
        role="modeler",
    )
    app.dependency_overrides[get_current_user] = lambda: user
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            with (
                patch(
                    "src.api.field_compatibility.get_tenant_db",
                    lambda tenant_id: _yield_db(db),
                ),
            ):
                response = await client.get(
                    f"/api/v1/projects/{PROJECT_ID}/models/{MODEL_ID}/field-compatibility",
                    params=[
                        ("measure_ids", str(rows["measure_id"])),
                        ("dimension_ids", str(rows["school_dim_id"])),
                        ("dimension_ids", str(rows["teacher_dim_id"])),
                    ],
                )
    finally:
        app.dependency_overrides.pop(get_current_user, None)

    assert response.status_code == 200
    body = response.json()
    measure = body["measures"][str(rows["measure_id"])]
    hidden_issue = measure["incompatible_dimensions"][str(rows["teacher_dim_id"])]
    assert hidden_issue["code"] == "HIDDEN_FIELD_UNAVAILABLE"
    assert hidden_issue["compatible_dimension_names"] == ["School"]
    assert "Teacher Name" not in hidden_issue["message"]
    assert "join path" not in hidden_issue["message"].lower()


@pytest.mark.asyncio
async def test_field_compatibility_endpoint_uses_deployed_snapshot_not_live_draft():
    rows = _fixture_rows()
    teacher_column = next(
        col
        for col in rows["columns"]
        if col.id == rows["dimensions"][1].source_column_id
    )
    teacher_column.is_hidden = False
    live_teacher_join = types.SimpleNamespace(
        id=uuid.uuid4(),
        left_table_id=rows["tables"][0].id,
        right_table_id=rows["tables"][2].id,
        join_type="many_to_one",
    )
    live_rows = {**rows, "joins": [*rows["joins"], live_teacher_join]}
    version_id = uuid.uuid4()
    version = types.SimpleNamespace(
        id=version_id,
        model_id=MODEL_ID,
        snapshot_json={**_snapshot_from_rows(rows), "schema_version": SNAPSHOT_SCHEMA_VERSION},
    )
    model = types.SimpleNamespace(
        id=MODEL_ID,
        project_id=PROJECT_ID,
        deployed_version_id=version_id,
    )
    db = _mock_db(live_rows, model=model, version=version)
    user = CurrentUser(
        user_id="modeler@example.com",
        tenant_id="tenant",
        email="modeler@example.com",
        role="modeler",
    )
    app.dependency_overrides[get_current_user] = lambda: user
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            with (
                patch(
                    "src.api.field_compatibility.get_tenant_db",
                    lambda tenant_id: _yield_db(db),
                ),
                patch(
                    "src.api.field_compatibility.bound_field_surface",
                    AsyncMock(return_value=_deployed_surface(rows, version_id)),
                ),
            ):
                response = await client.get(
                    f"/api/v1/projects/{PROJECT_ID}/models/{MODEL_ID}/field-compatibility",
                    params=[
                        ("measure_ids", str(rows["measure_id"])),
                        ("dimension_ids", str(rows["teacher_dim_id"])),
                    ],
                )
    finally:
        app.dependency_overrides.pop(get_current_user, None)

    assert response.status_code == 200
    body = response.json()
    assert body["version_id"] == str(version_id)
    measure = body["measures"][str(rows["measure_id"])]
    issue = measure["incompatible_dimensions"][str(rows["teacher_dim_id"])]
    assert issue["code"] == "NO_JOIN_PATH"


@pytest.mark.asyncio
async def test_field_compatibility_endpoint_include_hidden_does_not_reveal_for_plain_viewer():
    rows = _fixture_rows()
    db = _mock_db(rows)
    user = CurrentUser(
        user_id="viewer@example.com",
        tenant_id="tenant",
        email="viewer@example.com",
        role="viewer",
    )
    app.dependency_overrides[get_current_user] = lambda: user
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            with (
                patch(
                    "src.api.field_compatibility.get_tenant_db",
                    lambda tenant_id: _yield_db(db),
                ),
                patch(
                    "src.api.field_compatibility.resolve_effective_persona",
                    AsyncMock(return_value=None),
                ),
            ):
                response = await client.get(
                    f"/api/v1/projects/{PROJECT_ID}/models/{MODEL_ID}/field-compatibility",
                    params=[
                        ("include_hidden", "true"),
                        ("measure_ids", str(rows["measure_id"])),
                        ("dimension_ids", str(rows["teacher_dim_id"])),
                    ],
                )
    finally:
        app.dependency_overrides.pop(get_current_user, None)

    assert response.status_code == 200
    body = response.json()
    measure = body["measures"][str(rows["measure_id"])]
    issue = measure["incompatible_dimensions"][str(rows["teacher_dim_id"])]
    assert issue["code"] == "HIDDEN_FIELD_UNAVAILABLE"
    assert measure["compatible_dimension_ids"] == [str(rows["school_dim_id"])]
    assert "Teacher Name" not in issue["message"]
    assert issue["compatible_dimension_names"] == ["School"]


@pytest.mark.asyncio
async def test_field_compatibility_endpoint_hidden_fields_follow_persona_flag():
    rows = _fixture_rows()
    rows["joins"].append(
        types.SimpleNamespace(
            id=uuid.uuid4(),
            left_table_id=rows["tables"][0].id,
            right_table_id=rows["tables"][2].id,
            join_type="many_to_one",
        )
    )
    technical_persona = types.SimpleNamespace(
        id=uuid.uuid4(),
        included_measure_ids=[],
        included_dimension_ids=[],
        is_builtin_technical=True,
        includes_hidden_columns=True,
    )
    business_persona = types.SimpleNamespace(
        id=uuid.uuid4(),
        included_measure_ids=[],
        included_dimension_ids=[],
        includes_hidden_columns=False,
    )
    user = CurrentUser(
        user_id="technical@example.com",
        tenant_id="tenant",
        email="technical@example.com",
        role="viewer",
    )

    async def _request(persona, include_hidden: bool | None = None):
        db = _mock_db(rows)
        app.dependency_overrides[get_current_user] = lambda: user
        params = [
            ("measure_ids", str(rows["measure_id"])),
            ("dimension_ids", str(rows["teacher_dim_id"])),
        ]
        if include_hidden is not None:
            params.insert(0, ("include_hidden", "true" if include_hidden else "false"))
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
            ) as client:
                with (
                    patch(
                        "src.api.field_compatibility.get_tenant_db",
                        lambda tenant_id: _yield_db(db),
                    ),
                    patch(
                        "src.api.field_compatibility.resolve_effective_persona",
                        AsyncMock(return_value=persona),
                    ),
                    patch(
                        "src.api.field_compatibility.bound_field_ids",
                        AsyncMock(side_effect=_surface(
                            measures={rows["measure_id"]},
                            dimensions={rows["school_dim_id"], rows["teacher_dim_id"]},
                        )),
                    ),
                ):
                    return await client.get(
                        f"/api/v1/projects/{PROJECT_ID}/models/{MODEL_ID}/field-compatibility",
                        params=params,
                    )
        finally:
            app.dependency_overrides.pop(get_current_user, None)

    for flag in (None, False, True):
        tech_response = await _request(technical_persona, flag)
        assert tech_response.status_code == 200
        tech_measure = tech_response.json()["measures"][str(rows["measure_id"])]
        assert str(rows["teacher_dim_id"]) in tech_measure["compatible_dimension_ids"]
        assert tech_measure["incompatible_dimensions"] == {}

    for flag in (None, False, True):
        biz_response = await _request(business_persona, flag)
        assert biz_response.status_code == 200
        biz_measure = biz_response.json()["measures"][str(rows["measure_id"])]
        biz_issue = biz_measure["incompatible_dimensions"][str(rows["teacher_dim_id"])]
        assert biz_issue["code"] == "HIDDEN_FIELD_UNAVAILABLE"
        assert "Teacher Name" not in biz_issue["message"]


@pytest.mark.asyncio
async def test_field_compatibility_endpoint_enforces_embed_model_scope():
    user = CurrentEmbedUser(
        user_id="embed",
        tenant_id="tenant",
        email="embed@example.com",
        model_ids=[str(uuid.uuid4())],
        capabilities=["explore"],
    )
    app.dependency_overrides[get_current_user] = lambda: user
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            response = await client.get(
                f"/api/v1/projects/{PROJECT_ID}/models/{MODEL_ID}/field-compatibility"
            )
    finally:
        app.dependency_overrides.pop(get_current_user, None)

    assert response.status_code == 403
    assert response.json()["detail"] == "Model not in embed token scope"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("grant", "denial", "router_status"),
    [
        ("project-viewer", None, 200),
        ("model-viewer", None, 200),
        ("embed-explore", None, 200),
        ("project-viewer", None, 409),
        ("project-viewer", None, 503),
        ("missing-binding", "Access denied: no binding for this project", 200),
        ("embed-foreign-project", "Project not in embed token scope", 200),
        ("embed-foreign-model", "Model not in embed token scope", 200),
        ("embed-query-only", "Embed token does not grant 'explore' capability", 200),
    ],
)
async def test_field_surface_enforces_access_and_reports_deployment_errors(grant, denial, router_status, monkeypatch):
    from fastapi import FastAPI
    from shared.tests.scoped_records import scoped_scalar
    from src.api import field_compatibility

    model, project, version, column = [uuid.uuid4() for _ in range(4)]
    user = CurrentUser("reader", "tenant", "reader@example.test", role="member")
    if grant.startswith("embed-"):
        user = CurrentEmbedUser(
            user.user_id,
            user.tenant_id,
            user.email,
            capabilities=["query"] if grant == "embed-query-only" else ["explore"],
            model_ids=[str(uuid.uuid4() if grant == "embed-foreign-model" else model)],
            project_ids=[str(uuid.uuid4() if grant == "embed-foreign-project" else project)],
        )
    user.raw_token = "test-bearer"

    binding = None
    if grant in {"project-viewer", "model-viewer"}:
        binding = UserAccessBinding(
            user_identity=user.user_id,
            role="model_viewer" if grant == "model-viewer" else "viewer",
            project_id=project,
            model_id=model if grant == "model-viewer" else None,
            source="manual",
        )

    class MetadataDB:
        async def execute(self, statement):
            params = statement.compile().params
            if (
                binding is not None
                and binding.project_id == params["project_id_1"]
                and binding.model_id == params.get("model_id_1")
            ):
                return _ScalarResult([binding])
            return _ScalarResult([])

        async def get(self, model_cls, model_id):
            if model_cls is Model and model_id == model:
                return Model(id=model, project_id=project)
            return None

        async def scalar(self, statement):
            return await scoped_scalar(self)(statement)

    async def tenant_db(_tenant):
        yield MetadataDB()

    monkeypatch.setattr("src.auth.rbac.get_tenant_db", tenant_db)
    monkeypatch.setattr(field_compatibility, "get_tenant_db", tenant_db)
    calls = []
    payload = {
        "model_id": str(model),
        "deployed_version_id": str(version),
        "persona_id": None,
        "fact_group_id": None,
        "measures": [],
        "dimensions": [],
        "hierarchies": [],
        "columns": [],
        "user_defined_attributes": [],
        "targets": [{"kind": "column", "id": str(column), "status": "unavailable"}],
    }

    def respond(request):
        calls.append(request)
        if router_status == 409:
            return httpx.Response(409, json={"detail": {
                "error_code": "DEPLOYED_SNAPSHOT_INVALID", "detail": "Invalid snapshot",
            }})
        if router_status == 503:
            return httpx.Response(503)
        return httpx.Response(200, json=payload)

    real_client = httpx.AsyncClient

    def router_client(*args, **kwargs):
        return real_client(*args, **kwargs, transport=httpx.MockTransport(respond))

    reader = FastAPI()
    reader.include_router(field_compatibility.router, prefix="/api/v1")
    reader.dependency_overrides[get_current_user] = lambda: user
    async with real_client(transport=httpx.ASGITransport(app=reader), base_url="http://test") as client:
        with patch("src.api._field_surface.httpx.AsyncClient", router_client):
            response = await client.get(f"/api/v1/projects/{project}/models/{model}/field-surface")
    if denial is None:
        assert response.status_code == router_status, response.text
        if router_status == 409:
            assert response.json()["detail"] == {
                "code": "DEPLOYED_SNAPSHOT_INVALID",
                "message": "The deployed model version could not be read.",
            }
        elif router_status == 503:
            assert response.json()["detail"] == "Governed field surface unavailable"
        else:
            assert response.json()["targets"] == payload["targets"]
        request, = calls
        assert request.url.path == f"/api/v1/models/{model}/field-surface"
        assert request.url.params["include_target_availability"] == "true"
        assert request.headers["authorization"] == "Bearer test-bearer"
    else:
        assert response.status_code == 403
        assert response.json()["detail"] == denial
        assert not calls


# ---------------------------------------------------------------------------
# Bug-10957: the matrix is the same with and without aggregates.
# ---------------------------------------------------------------------------


async def _matrix(db, rows, user=None, *, surface=None):
    user = user or CurrentUser(
        user_id="modeler@example.com", tenant_id="tenant",
        email="modeler@example.com", role="modeler",
    )
    app.dependency_overrides[get_current_user] = lambda: user
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver",
        ) as client:
            with (
                patch(
                    "src.api.field_compatibility.get_tenant_db",
                    lambda tenant_id: _yield_db(db),
                ),
                patch(
                    "src.api.field_compatibility.bound_field_surface",
                    AsyncMock(return_value=surface),
                ),
            ):
                return await client.get(
                    f"/api/v1/projects/{PROJECT_ID}/models/{MODEL_ID}/field-compatibility",
                    params=[
                        ("measure_ids", str(rows["measure_id"])),
                        ("dimension_ids", str(rows["school_dim_id"])),
                        ("dimension_ids", str(rows["teacher_dim_id"])),
                    ],
                )
    finally:
        app.dependency_overrides.pop(get_current_user, None)


def _non_additive_rows():
    """An average, which the removed rule bounded by aggregate grains."""
    rows = _fixture_rows()
    rows["measures"][0].is_additive = False
    rows["measures"][0].default_agg = "avg"
    for column in rows["columns"]:
        column.is_hidden = False
    return rows


def _without_timestamp(body):
    return {key: value for key, value in body.items() if key != "generated_at"}


@pytest.mark.asyncio
async def test_draft_matrix_does_not_read_the_aggregate_inventory():
    """A draft model: the endpoint issues the six model-definition reads and
    no other (the fixture fails on a seventh), and an average is offered with
    the dimension the model joins."""
    rows = _non_additive_rows()
    response = await _matrix(_mock_db(rows), rows)

    assert response.status_code == 200
    measure = response.json()["measures"][str(rows["measure_id"])]
    assert measure["compatible_dimension_ids"] == [str(rows["school_dim_id"])]
    assert {
        dim_id: issue["code"] for dim_id, issue in measure["incompatible_dimensions"].items()
    } == {str(rows["teacher_dim_id"]): "NO_JOIN_PATH"}


@pytest.mark.asyncio
async def test_deployed_matrix_is_identical_with_and_without_aggregates():
    """A deployed model: a version snapshot that lists an aggregate carrying
    the measure at a grain without the selected dimension gives the same
    matrix as the same snapshot without any aggregate."""
    rows = _non_additive_rows()
    version_id = uuid.uuid4()
    model = types.SimpleNamespace(
        id=MODEL_ID, project_id=PROJECT_ID, deployed_version_id=version_id,
    )
    aggregate_id = str(uuid.uuid4())
    bodies = []
    for aggregates in (
        [],
        [{
            "id": aggregate_id, "status": "fresh", "grain": ["teacher_name"],
            "columns": [{
                "aggregate_definition_id": aggregate_id,
                "measure_id": str(rows["measure_id"]),
            }],
        }],
    ):
        snapshot = {**_snapshot_from_rows(rows), "aggregates": aggregates}
        version = types.SimpleNamespace(
            id=version_id, model_id=MODEL_ID, snapshot_json=snapshot,
        )
        response = await _matrix(
            _mock_db(rows, model=model, version=version), rows,
            surface=_deployed_surface(rows, version_id),
        )
        assert response.status_code == 200
        bodies.append(_without_timestamp(response.json()))

    assert bodies[0] == bodies[1]
    measure = bodies[0]["measures"][str(rows["measure_id"])]
    assert measure["compatible_dimension_ids"] == [str(rows["school_dim_id"])]


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", [
    "missing-version", "foreign-version", "missing-snapshot", "empty-snapshot",
    "no-semantic-rows", "non-object-snapshot", "future-schema",
    "malformed-family", "malformed-fact-groups",
])
async def test_deployed_model_with_an_unreadable_version_is_refused(fault):
    """One rule for which definition is read: the deployed version, never the
    draft rows as a fallback."""
    rows = _non_additive_rows()
    version_id = uuid.uuid4()
    model = types.SimpleNamespace(
        id=MODEL_ID, project_id=PROJECT_ID, deployed_version_id=version_id,
    )
    readable = _snapshot_from_rows(rows)
    snapshots = {
        "missing-snapshot": None,
        "empty-snapshot": {},
        "no-semantic-rows": {"joins": [{"id": "j"}]},
        "non-object-snapshot": "not a snapshot",
        "future-schema": {**readable, "schema_version": SNAPSHOT_SCHEMA_VERSION + 1},
        "malformed-family": {**readable, "columns": 42},
        "malformed-fact-groups": {**readable, "fact_groups": 42},
    }
    version = None if fault == "missing-version" else types.SimpleNamespace(
        id=version_id,
        model_id=uuid.uuid4() if fault == "foreign-version" else MODEL_ID,
        snapshot_json=snapshots.get(fault, readable),
    )
    response = await _persona_matrix(
        rows, None, None, {"measure_ids": str(rows["measure_id"])},
        model=model, version=version, router_surface=_deployed_surface(rows, version_id),
    )
    assert response.status_code == 409
    assert response.json() == {"detail": {
        "code": "DEPLOYED_SNAPSHOT_INVALID",
        "message": (
            "The deployed model version could not be found."
            if fault in {"missing-version", "foreign-version"}
            else "The deployed model version could not be read."
        ),
    }}


@pytest.mark.asyncio
@pytest.mark.parametrize("deployed,parameter,detail", [
    (False, "fact_group_id", "Model is not deployed"),
    (True, "expected_deployed_version_id", "Deployed model changed; reload its field surface"),
])
async def test_scoped_request_distinguishes_other_deployment_conflicts(deployed, parameter, detail):
    rows = _fixture_rows()
    version = types.SimpleNamespace(
        id=uuid.uuid4(), model_id=MODEL_ID, snapshot_json=_snapshot_from_rows(rows),
    )
    model = types.SimpleNamespace(
        id=MODEL_ID, project_id=PROJECT_ID, deployed_version_id=version.id if deployed else None,
    )
    response = await _persona_matrix(
        rows, None, None, {parameter: str(uuid.uuid4())}, model=model, version=version,
    )
    assert response.status_code == 409
    assert response.json() == {"detail": detail}
