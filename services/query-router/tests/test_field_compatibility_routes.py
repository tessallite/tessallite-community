from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from result_fakes import ScalarResult
from fastapi import HTTPException

from src.api.routes import ExecuteRequest, _handle_execute, _handle_explain, _handle_validate
from src.ir.logical_query import BoundQuery, LogicalQuery
from src.semantic.snapshot_resolver import DeployedShape


class _NoDeploymentDB:
    async def get(self, *_args, **_kwargs):
        return None


@dataclass
class _Table:
    id: UUID
    name: str
    table_type: str = "dim_aggregate"


@dataclass
class _Column:
    id: UUID
    model_table_id: UUID
    column_name: str
    is_hidden: bool = False


@dataclass
class _Join:
    id: UUID
    left_table_id: UUID
    right_table_id: UUID
    join_type: str = "many_to_one"


@dataclass
class _Field:
    id: UUID
    name: str
    display_name: str
    source_column_id: UUID | None = None
    user_defined_attribute_id: UUID | None = None
    measure_type: str = "standard"
    expression: str | None = None
    is_additive: bool = True
    default_agg: str = "sum"


def _fixture():
    model_id = uuid4()
    version_id = uuid4()
    fact = _Table(uuid4(), "fact_students", "fact")
    school = _Table(uuid4(), "dim_school")
    teacher = _Table(uuid4(), "dim_teacher")
    age_col = _Column(uuid4(), fact.id, "student_age")
    school_col = _Column(uuid4(), school.id, "school_name")
    teacher_col = _Column(uuid4(), teacher.id, "teacher_name")
    measure = _Field(
        uuid4(),
        "average_student_age",
        "Average Student Age",
        age_col.id,
        default_agg="avg",
    )
    school_dim = _Field(uuid4(), "school", "School", school_col.id)
    teacher_dim = _Field(uuid4(), "teacher_name", "Teacher Name", teacher_col.id)
    model = SimpleNamespace(
        id=model_id,
        deployed_version_id=version_id,
        display_name="Student Model",
        slug="student_model",
    )
    logical_query = LogicalQuery(
        model_id=str(model_id),
        protocol="jdbc",
        raw_query=(
            "SELECT teacher_name, AVG(average_student_age) "
            "FROM student_model GROUP BY teacher_name"
        ),
        requested_measures=[measure.name],
        requested_dimensions=[teacher_dim.name],
        filters=[],
        grain=[teacher_dim.name],
        order_by=[],
        limit=None,
        offset=None,
        query_fingerprint="field-compatibility-test",
    )
    bound = BoundQuery(
        logical_query=logical_query,
        model=model,
        resolved_measures=[measure],
        resolved_dimensions=[teacher_dim],
        resolved_filters=[],
        resolved_dimensions_by_name={teacher_dim.name: teacher_dim},
    )
    metadata = (
        [measure],
        [school_dim, teacher_dim],
        [fact, school, teacher],
        [age_col, school_col, teacher_col],
        [_Join(uuid4(), fact.id, school.id)],
        [],
    )
    return logical_query, bound, metadata


def _request(model_id: UUID) -> ExecuteRequest:
    return ExecuteRequest(
        model_id=str(model_id),
        raw_query=(
            "SELECT teacher_name, AVG(average_student_age) "
            "FROM student_model GROUP BY teacher_name"
        ),
        protocol="jdbc",
    )


@pytest.mark.asyncio
async def test_field_compatibility_refuses_a_malformed_deployed_collection():
    from src.api.field_compatibility import _read_field_compatibility_metadata

    _, bound, metadata = _fixture()
    measures, *_ = metadata
    db = AsyncMock()
    db.get.return_value = SimpleNamespace(snapshot_json={
        "measures": [vars(measure) for measure in measures],
        "columns": 42,
    })

    with pytest.raises(HTTPException) as refusal:
        await _read_field_compatibility_metadata(
            bound.model.id, bound.model.deployed_version_id, db,
        )

    assert refusal.value.status_code == 409
    assert refusal.value.detail["error_code"] == "DEPLOYED_SNAPSHOT_INVALID"
    db.execute.assert_not_awaited()


def _patch_parse_bind_and_metadata(monkeypatch, logical_query, bound, metadata):
    from src.api import routes as routes_mod

    monkeypatch.setattr('src.api.query_parameters._parse', lambda body: logical_query)

    async def _bind(*args, **kwargs):
        return bound

    monkeypatch.setattr('src.security.persona_gate.bind_query_with_persona_surface', _bind)

    async def _metadata(*args, **kwargs):
        return metadata

    monkeypatch.setattr('src.api.field_compatibility._load_field_compatibility_metadata', _metadata)

    async def _persona_gate(*args, **kwargs):
        return None

    monkeypatch.setattr('src.security.persona_gate.apply_persona_gate', _persona_gate)


class _EmptyResult:
    def __init__(self, rows=None):
        self._rows = list(rows or [])

    def scalars(self):
        return ScalarResult(self._rows)

    def all(self):
        return list(self._rows)


class _EmptyDB:
    async def execute(self, *args, **kwargs):
        return _EmptyResult()

    async def get(self, *args, **kwargs):
        # Phase 3: execute first looks up a deployed composite program by
        # model; no row means the ordinary query path.
        return None


class _QueuedDB:
    def __init__(self, *scalar_results):
        self._scalar_results = list(scalar_results)

    async def execute(self, *args, **kwargs):
        rows = self._scalar_results.pop(0) if self._scalar_results else []
        return _EmptyResult(rows)


def _patch_real_binder_metadata(monkeypatch, bound, metadata):
    from src.api import routes as routes_mod
    from src.semantic import binder as binder_mod

    async def _load_model(*args, **kwargs):
        return bound.model

    async def _deployed_shape(*args, **kwargs):
        return DeployedShape(
            measures=metadata[0],
            dimensions=metadata[1],
            hidden_column_ids=set(),
            physical_columns_all={
                getattr(column, "column_name", "").lower()
                for column in metadata[3]
                if getattr(column, "column_name", None)
            },
            physical_columns_visible={
                getattr(column, "column_name", "").lower()
                for column in metadata[3]
                if getattr(column, "column_name", None)
                and not getattr(column, "is_hidden", False)
            },
            hierarchy_rows=[],
        )

    async def _metadata(*args, **kwargs):
        return metadata

    monkeypatch.setattr(binder_mod, "_load_model", _load_model)
    monkeypatch.setattr(binder_mod, "resolve_deployed_shape", _deployed_shape)
    monkeypatch.setattr('src.api.field_compatibility._load_field_compatibility_metadata', _metadata)


@pytest.mark.asyncio
async def test_validate_returns_structured_field_compatibility_for_freeform_sql(monkeypatch):
    logical_query, bound, metadata = _fixture()
    _patch_parse_bind_and_metadata(monkeypatch, logical_query, bound, metadata)

    response = await _handle_validate(_request(bound.model.id), SimpleNamespace())

    assert response.ok is False
    assert response.field_compatibility is not None
    assert response.field_compatibility.status == "incompatible"
    issue = response.field_compatibility.issues[0]
    assert issue.code == "NO_JOIN_PATH"
    assert issue.measure_name == "average_student_age"
    assert issue.dimension_name == "teacher_name"
    assert issue.compatible_dimension_names == ["School"]
    assert "aggregation path" in issue.message
    assert "join path" not in issue.message.lower()
    assert response.errors == [issue.message]


@pytest.mark.asyncio
async def test_validate_skips_field_compatibility_for_force_route_raw(monkeypatch):
    logical_query, bound, metadata = _fixture()
    _patch_parse_bind_and_metadata(monkeypatch, logical_query, bound, metadata)

    req = _request(bound.model.id)
    req.force_route = "raw"
    response = await _handle_validate(req, _EmptyDB())

    assert response.ok is True
    assert response.field_compatibility is None


@pytest.mark.asyncio
@pytest.mark.parametrize("force_route,refusal", [
    (None, "'school'"),  # outside the grain: refused while preparing
    ("raw", "force_route='raw'"),  # a lattice needs the source: refused at the boundary
])
async def test_validate_refuses_grouping_sets_as_execute_does(monkeypatch, force_route, refusal):
    """Validate runs Execute's request checks and preparation, augmentation
    included (Bug-13486), so it refuses the grouping sets Execute refuses."""
    logical_query, bound, metadata = _fixture()
    _patch_parse_bind_and_metadata(monkeypatch, logical_query, bound, metadata)

    req = _request(bound.model.id)
    req.force_route = force_route
    req.grouping_sets = [["school"]]
    response = await _handle_validate(req, _EmptyDB())

    assert response.ok is False
    assert len(response.errors) == 1 and refusal in response.errors[0]
    assert response.field_compatibility is None


@pytest.mark.asyncio
async def test_bug_11749_validate_reports_parsed_offset_and_distinct(monkeypatch):
    """Bug-11749: pocket writers refuse OFFSET and SELECT DISTINCT from these
    fields, so /validate must carry the parser's values, not defaults."""
    logical_query, bound, metadata = _fixture()
    logical_query.offset = 7
    logical_query.has_distinct = True
    _patch_parse_bind_and_metadata(monkeypatch, logical_query, bound, metadata)

    req = _request(bound.model.id)
    req.force_route = "raw"
    response = await _handle_validate(req, _EmptyDB())

    assert response.ok is True
    assert response.offset == 7
    assert response.has_distinct is True


@pytest.mark.asyncio
async def test_validate_warns_without_blocking_for_ambiguous_aggregation_path(monkeypatch):
    logical_query, bound, metadata = _fixture()
    measures, dimensions, tables, columns, joins, udas = metadata
    fact = tables[0]
    school = tables[1]
    teacher_dim = dimensions[1]
    bridge = _Table(uuid4(), "bridge_school")
    tables.append(bridge)
    joins.extend(
        [
            _Join(uuid4(), fact.id, bridge.id),
            _Join(uuid4(), bridge.id, school.id),
        ]
    )
    bound.resolved_dimensions = [dimensions[0]]
    bound.resolved_dimensions_by_name = {dimensions[0].name: dimensions[0]}
    logical_query.requested_dimensions = [dimensions[0].name]
    logical_query.grain = [dimensions[0].name]
    _patch_parse_bind_and_metadata(
        monkeypatch,
        logical_query,
        bound,
        (measures, dimensions, tables, columns, joins, udas),
    )

    response = await _handle_validate(_request(bound.model.id), _EmptyDB())

    assert response.ok is True
    assert response.errors == []
    assert response.field_compatibility is not None
    assert response.field_compatibility.status == "compatible"
    issue = response.field_compatibility.issues[0]
    assert issue.code == "AMBIGUOUS_JOIN_PATH"
    assert issue.severity == "warning"
    assert issue.message in response.warnings
    assert "teacher" not in str(response.model_dump()).lower()
    assert teacher_dim.name == "teacher_name"


@pytest.mark.asyncio
async def test_validate_persona_refusal_stands_and_names_no_field(monkeypatch):
    """A query the persona check refuses is answered with that refusal alone.

    Field compatibility is not evaluated for it and the response names none of
    its fields. (Field compatibility used to answer here with a reason code of
    its own, decided from the persona's id lists.)
    """
    logical_query, bound, metadata = _fixture()
    _patch_parse_bind_and_metadata(monkeypatch, logical_query, bound, metadata)
    school_dim = metadata[1][0]
    persona = SimpleNamespace(
        id=uuid4(),
        model_id=bound.model.id,
        name="School analyst",
        included_measure_ids=[],
        included_dimension_ids=[str(school_dim.id)],
        included_hierarchy_ids=[],
        default_filters={},
    )

    from src.security.persona_gate import persona_denied

    async def refuse_bind(*_args, **_kwargs):
        raise persona_denied(
            object_kind="dimension", object_name="teacher_name", persona=persona,
            reason="not_in_persona_surface",
        )

    monkeypatch.setattr("src.security.persona_gate.bind_query_with_persona_surface", refuse_bind)
    response = await _handle_validate(
        _request(bound.model.id),
        _EmptyDB(),
        persona_id=str(persona.id),
        persona=persona,
    )

    assert response.ok is False
    assert response.errors == [
        "One or more requested objects are not available for this query. They "
        "may not exist or may not be accessible with your current access."
    ]
    assert response.field_compatibility is None
    assert response.requested_measures == []
    assert response.requested_dimensions == []
    serialized = str(response.model_dump()).lower()
    assert "teacher" not in serialized
    assert "school" not in serialized
    assert "student_age" not in serialized


def _joined_grade(metadata):
    """Add a third dimension, joined to the measure's table, to the fixture."""
    grade = _Table(uuid4(), "dim_grade")
    grade_col = _Column(uuid4(), grade.id, "grade_name")
    grade_dim = _Field(uuid4(), "grade", "Grade", grade_col.id)
    metadata[1].append(grade_dim)
    metadata[2].append(grade)
    metadata[3].append(grade_col)
    metadata[4].append(_Join(uuid4(), metadata[2][0].id, grade.id))
    return grade_dim


@pytest.mark.asyncio
async def test_suggested_dimensions_are_the_bound_persona_surface(monkeypatch):
    """Under a persona the alternatives offered with a refusal are the
    dimensions binding put on the persona's surface. The persona's id lists
    are not read: here they name another dimension and change nothing."""
    logical_query, bound, metadata = _fixture()
    _patch_parse_bind_and_metadata(monkeypatch, logical_query, bound, metadata)
    school_dim, teacher_dim = metadata[1][0], metadata[1][1]
    grade_dim = _joined_grade(metadata)
    persona = SimpleNamespace(
        id=uuid4(), model_id=bound.model.id, name="Grade analyst",
        included_measure_ids=[], included_dimension_ids=[str(school_dim.id)],
        included_hierarchy_ids=[], default_filters={},
    )
    from src.api import routes as routes_mod

    async def _gate_passed(*args, **kwargs):
        return None

    monkeypatch.setattr('src.security.persona_gate.enforce_persona_gate', _gate_passed)
    bound.persona_dimension_surface = frozenset(
        {str(teacher_dim.id), str(grade_dim.id)}
    )

    response = await _handle_validate(
        _request(bound.model.id), _EmptyDB(),
        persona_id=str(persona.id), persona=persona,
    )

    assert response.ok is False
    issue = response.field_compatibility.issues[0]
    assert issue.code == "NO_JOIN_PATH"
    assert issue.measure_name == "average_student_age"
    assert issue.dimension_name == "teacher_name"
    assert issue.compatible_dimension_names == ["Grade"]
    assert issue.message == (
        "There is no aggregation path between Average Student Age and Teacher "
        "Name. Average Student Age can be used with the dimensions available "
        "to your current persona: Grade."
    )
    assert "School" not in str(response.model_dump())

    # No persona: the whole model is the surface.
    bound.persona_dimension_surface = None
    whole = await _handle_validate(_request(bound.model.id), _EmptyDB())
    assert sorted(whole.field_compatibility.issues[0].compatible_dimension_names) == [
        "Grade", "School",
    ]


@pytest.mark.asyncio
async def test_viewer_include_hidden_does_not_leak_hidden_alternatives(monkeypatch):
    from src.api.routes import _compatibility_hidden_access

    logical_query, bound, metadata = _fixture()
    # School is a compatible alternative but hidden; Teacher is the selected,
    # visible dimension and is incompatible with this measure.
    metadata[3][1].is_hidden = True
    _patch_parse_bind_and_metadata(monkeypatch, logical_query, bound, metadata)
    body = _request(bound.model.id)
    body.include_hidden = True
    viewer = SimpleNamespace(
        user_id="viewer@example.test", tenant_id="tenant",
        email="viewer@example.test", role="viewer",
    )
    assert _compatibility_hidden_access(body, None, viewer) is False

    response = await _handle_validate(body, _EmptyDB())

    assert response.ok is False
    assert response.field_compatibility is not None
    issue = response.field_compatibility.issues[0]
    assert issue.code == "NO_JOIN_PATH"
    assert "School" not in issue.compatible_dimension_names
    assert "School" not in issue.message
    assert "School" not in str(response.model_dump())


@pytest.mark.asyncio
async def test_a_bound_dimension_is_never_refused_for_its_surface(monkeypatch):
    """What the binder resolved is the caller's to use. Field compatibility
    judges only whether it joins; the surface scopes the suggestions and can
    never turn a bound field into a refusal."""
    logical_query, bound, metadata = _fixture()
    _patch_parse_bind_and_metadata(monkeypatch, logical_query, bound, metadata)
    school_dim = metadata[1][0]
    bound.resolved_dimensions = [school_dim]
    bound.resolved_dimensions_by_name = {school_dim.name: school_dim}
    bound.persona_dimension_surface = frozenset()

    from src.api.routes import _evaluate_bound_field_compatibility

    feedback = await _evaluate_bound_field_compatibility(
        bound, _EmptyDB(), include_hidden=False,
    )
    assert feedback is None


@pytest.mark.asyncio
async def test_validate_uses_real_parser_and_binder_for_quoted_builder_sql(monkeypatch):
    _logical_query, bound, metadata = _fixture()
    _patch_real_binder_metadata(monkeypatch, bound, metadata)
    request = ExecuteRequest(
        model_id=str(bound.model.id),
        raw_query=(
            'SELECT "teacher_name", AVG("average_student_age") '
            'FROM "student_model" GROUP BY "teacher_name"'
        ),
        protocol="jdbc",
    )

    response = await _handle_validate(request, _EmptyDB())

    assert response.ok is False
    assert response.requested_measures == ["average_student_age"]
    assert response.requested_dimensions == ["teacher_name"]
    assert response.field_compatibility is not None
    issue = response.field_compatibility.issues[0]
    assert issue.code == "NO_JOIN_PATH"
    assert issue.compatible_dimension_names == ["School"]
    assert "aggregation path" in issue.message


@pytest.mark.asyncio
async def test_validate_complex_sql_returns_not_analyzed_warning_without_false_pass(monkeypatch):
    _logical_query, bound, metadata = _fixture()
    _patch_real_binder_metadata(monkeypatch, bound, metadata)
    request = ExecuteRequest(
        model_id=str(bound.model.id),
        raw_query=(
            "WITH base AS (SELECT * FROM student_model) "
            "SELECT * FROM base"
        ),
        protocol="jdbc",
    )

    response = await _handle_validate(request, _EmptyDB())

    assert response.ok is True
    assert response.field_compatibility is not None
    assert response.field_compatibility.status == "not_analyzed"
    issue = response.field_compatibility.issues[0]
    assert issue.code == "SEMANTIC_COMPATIBILITY_NOT_ANALYZED"
    assert issue.severity == "warning"
    assert issue.message in response.warnings


@pytest.mark.asyncio
async def test_execute_skips_field_compatibility_for_force_route_raw(monkeypatch):
    logical_query, bound, metadata = _fixture()
    _patch_parse_bind_and_metadata(monkeypatch, logical_query, bound, metadata)

    from src.api import routes as routes_mod

    route_called = False

    async def _route_sentinel(*args, **kwargs):
        nonlocal route_called
        route_called = True
        raise HTTPException(status_code=422, detail="sentinel: routing reached")

    monkeypatch.setattr('src.routing.router.route_query', _route_sentinel)

    req = _request(bound.model.id)
    req.force_route = "raw"

    with pytest.raises(HTTPException) as exc_info:
        await _handle_execute(
            req,
            _NoDeploymentDB(),
            user_identity="analyst@example.com",
            tenant_id="tenant-1",
        )

    assert route_called, "route_query must be reached when force_route=raw"
    assert exc_info.value.detail == "sentinel: routing reached"


@pytest.mark.asyncio
async def test_explain_skips_field_compatibility_for_force_route_raw(monkeypatch):
    logical_query, bound, metadata = _fixture()
    _patch_parse_bind_and_metadata(monkeypatch, logical_query, bound, metadata)

    from src.api import routes as routes_mod

    route_called = False

    async def _route_sentinel(*args, **kwargs):
        nonlocal route_called
        route_called = True
        raise HTTPException(status_code=422, detail="sentinel: routing reached")

    monkeypatch.setattr('src.routing.router.route_query', _route_sentinel)

    req = _request(bound.model.id)
    req.force_route = "raw"

    with pytest.raises(HTTPException) as exc_info:
        await _handle_explain(req, SimpleNamespace())

    assert route_called, "route_query must be reached when force_route=raw"
    assert exc_info.value.detail == "sentinel: routing reached"


@pytest.mark.asyncio
async def test_execute_blocks_incompatible_fields_before_routing(monkeypatch):
    logical_query, bound, metadata = _fixture()
    _patch_parse_bind_and_metadata(monkeypatch, logical_query, bound, metadata)

    from src.api import routes as routes_mod

    async def _route_should_not_run(*args, **kwargs):
        raise AssertionError("route selection must not run for incompatible fields")

    monkeypatch.setattr('src.routing.router.route_query', _route_should_not_run)

    with pytest.raises(HTTPException) as exc_info:
        await _handle_execute(
            _request(bound.model.id),
            _NoDeploymentDB(),
            user_identity="analyst@example.com",
            tenant_id="tenant-1",
        )

    assert exc_info.value.status_code == 422
    detail = exc_info.value.detail
    assert detail["error_type"] == "field_compatibility"
    payload = detail["field_compatibility"]
    assert payload["status"] == "incompatible"
    assert payload["issues"][0]["code"] == "NO_JOIN_PATH"
    assert "aggregation path" in payload["issues"][0]["message"]


@pytest.mark.asyncio
async def test_explain_blocks_incompatible_fields_before_routing(monkeypatch):
    logical_query, bound, metadata = _fixture()
    _patch_parse_bind_and_metadata(monkeypatch, logical_query, bound, metadata)

    from src.api import routes as routes_mod

    async def _route_should_not_run(*args, **kwargs):
        raise AssertionError("route selection must not run for incompatible fields")

    monkeypatch.setattr('src.routing.router.route_query', _route_should_not_run)

    with pytest.raises(HTTPException) as exc_info:
        await _handle_explain(_request(bound.model.id), SimpleNamespace())

    assert exc_info.value.status_code == 422
    detail = exc_info.value.detail
    assert detail["error_type"] == "field_compatibility"
    assert detail["field_compatibility"]["issues"][0]["dimension_name"] == "teacher_name"


@pytest.mark.asyncio
@pytest.mark.parametrize("force_route", ["source", None])
async def test_source_build_compatibility_independent_of_inventory(monkeypatch, force_route):
    """Bug-10957: a non-additive measure is valid with any dimension the model
    joins. The compatibility metadata holds the model definition only (no
    aggregate rows), so the verdict cannot depend on which aggregates exist,
    nor on the routing flag the caller sends."""
    logical, bound, metadata = _fixture()
    assert len(metadata) == 6  # measures, dimensions, tables, columns, joins, UDAs
    measure = metadata[0][0]
    measure.is_additive = False
    # A declared relationship makes this a valid source grouping.
    metadata[4].append(_Join(uuid4(), metadata[2][0].id, metadata[2][2].id))
    _patch_parse_bind_and_metadata(monkeypatch, logical, bound, metadata)
    request = _request(bound.model.id)
    request.force_route = force_route
    response = await _handle_validate(request, _EmptyDB())
    assert response.ok is True
    assert response.field_compatibility is None


@pytest.mark.asyncio
async def test_source_build_still_rejects_missing_relationship(monkeypatch):
    logical, bound, metadata = _fixture()
    _patch_parse_bind_and_metadata(monkeypatch, logical, bound, metadata)
    request = _request(bound.model.id)
    request.force_route = "source"
    response = await _handle_validate(request, _EmptyDB())
    assert not response.ok
    assert response.field_compatibility.issues[0].code == "NO_JOIN_PATH"


@pytest.mark.asyncio
@pytest.mark.parametrize("force_route", ["source", None])
@pytest.mark.parametrize("handler", [_handle_explain, _handle_execute])
async def test_non_additive_measure_reaches_the_router_on_any_route(
    monkeypatch, handler, force_route,
):
    """Bug-10957: routing, not field compatibility, decides whether an
    aggregate serves a non-additive measure. The request reaches the router
    with the caller's own routing flag, set or not."""
    from src.api import routes as routes_mod
    logical, bound, metadata = _fixture()
    measure = metadata[0][0]
    measure.is_additive = False
    metadata[4].append(_Join(uuid4(), metadata[2][0].id, metadata[2][2].id))
    _patch_parse_bind_and_metadata(monkeypatch, logical, bound, metadata)

    async def route_sentinel(*args, **kwargs):
        assert kwargs["force_route"] == force_route
        raise HTTPException(status_code=422, detail="routing reached")

    monkeypatch.setattr('src.routing.router.route_query', route_sentinel)
    request = _request(bound.model.id)
    request.force_route = force_route
    kwargs = {"user_identity": "analyst@example.com", "tenant_id": "tenant-1"} if handler is _handle_execute else {}
    with pytest.raises(HTTPException) as exc:
        await handler(request, _EmptyDB(), **kwargs)
    assert exc.value.detail == "routing reached"


@pytest.mark.asyncio
@pytest.mark.parametrize("tail,expected", [
    ("WHERE teacher_name = 'LIMIT'", None),
    ('WHERE "LIMIT" = 1', None),
    ("LIMIT 0", 0), ("LIMIT 3", 3), ("LIMIT ALL", None),
])
async def test_validate_returns_the_existing_parsed_limit_11440(monkeypatch, tail, expected):
    """Bug-11440: actual parser/response boundary, no second lexical owner."""
    from src.api import routes as routes_mod
    actual_parse = routes_mod._parse
    logical_query, bound, metadata = _fixture()
    _patch_parse_bind_and_metadata(monkeypatch, logical_query, bound, metadata)
    monkeypatch.setattr('src.api.query_parameters._parse', actual_parse)
    request = ExecuteRequest(model_id=str(bound.model.id), protocol="jdbc",
        raw_query=f"SELECT * FROM student_model {tail}", force_route="raw")
    response = await _handle_validate(request, _EmptyDB())
    assert response.ok is True, response.errors
    assert response.limit == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("sql,complex_sql", [
    ("(SELECT * FROM student_model) LIMIT 1", True),
    ("(SELECT * FROM student_model) FETCH FIRST 1 ROW ONLY", True),
    ("(SELECT * FROM student_model) OFFSET 1", True),
    ("((SELECT * FROM student_model) LIMIT 1)", True),
    ("(SELECT * FROM student_model)", False),
    ("(((SELECT * FROM student_model)))", False),
    *[
        ("(" * depth + f"SELECT * FROM student_model {operator} SELECT * FROM student_model {tail}" + ")" * depth, True)
        for operator in ("UNION ALL", "UNION", "INTERSECT", "EXCEPT")
        for depth in (0, 1, 3)
        for tail in ("", "LIMIT 1", "FETCH FIRST ROW ONLY", "OFFSET 1")
    ],
])
async def test_validate_reports_paginated_query_wrappers(monkeypatch, sql, complex_sql):
    """Bug-11920/11999: wrappers cannot hide pagination or set operations."""
    from src.api import routes as routes_mod
    actual_parse = routes_mod._parse
    logical_query, bound, metadata = _fixture()
    _patch_parse_bind_and_metadata(monkeypatch, logical_query, bound, metadata)
    monkeypatch.setattr('src.api.query_parameters._parse', actual_parse)
    response = await _handle_validate(ExecuteRequest(model_id=str(bound.model.id),
        protocol="jdbc", raw_query=sql, force_route="raw"), _EmptyDB())
    assert response.ok is True, response.errors
    assert response.has_complex_sql is complex_sql



@pytest.mark.asyncio
async def test_unexpected_validation_bind_failure_is_typed_and_omits_internal_text(monkeypatch):
    from src.api import governed_query

    hidden_detail = "driver named a private source column"
    monkeypatch.setattr(
        governed_query, "_prepare_request_stages",
        AsyncMock(side_effect=governed_query.GovernedPreparationError(
            "bind", RuntimeError(hidden_detail), bound=None, persona=None,
        )),
    )

    response = await _handle_validate(_request(uuid4()), _EmptyDB())
    assert response.ok is False
    assert response.error_type == "query_planning_failed"
    assert response.errors and hidden_detail not in " ".join(response.errors)
