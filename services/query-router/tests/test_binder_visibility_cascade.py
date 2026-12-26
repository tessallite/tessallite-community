"""Phase 2 of the semantic-layer plan — visibility cascade in the binder.

The binder drops dimensions and measures whose underlying ModelColumn
is flagged `is_hidden` when `include_hidden=False` (business view), and
keeps them when `include_hidden=True` (the `<model>_technical` variant).
"""
from __future__ import annotations

import types
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from result_fakes import ScalarResult
from shared.db.models import data_tag_columns
from src.ir.logical_query import LogicalFilter, LogicalQuery, SemanticBindingError
from src.parsing.sql_parser import parse_sql_to_ir
from src.semantic.binder import bind_query_to_model
from src.security.persona_gate import bind_query_with_persona_surface
from label_ids import label_id


def _query(**overrides) -> LogicalQuery:
    base = dict(
        model_id=label_id("model-1"),
        protocol="jdbc",
        raw_query="SELECT *",
        requested_measures=[],
        requested_dimensions=[],
        filters=[],
        grain=[],
        order_by=[],
        limit=None,
        offset=None,
        query_fingerprint="fp",
        select_star=True,
    )
    base.update(overrides)
    return LogicalQuery(**base)


class _NoClsRestrictions:
    def scalars(self):
        return ScalarResult([])


class _ScopedBindDB:
    async def execute(self, _statement):
        return _NoClsRestrictions()


class _ClsColumnsDB:
    """Return the tagged column IDs when the CLS owner reads them."""

    def __init__(self, restricted_columns):
        self._restricted_columns = list(restricted_columns)

    async def execute(self, statement):
        if not statement.selected_columns.contains_column(data_tag_columns.c.model_column_id):
            return _NoClsRestrictions()
        rows = self._restricted_columns

        class _Result:
            def scalars(self):
                return ScalarResult(rows)

        return _Result()


def _persona_shape():
    from src.semantic.snapshot_resolver import DeployedShape

    model = types.SimpleNamespace(id=label_id("model-1"), slug="m", deployed_version_id="v1")
    allowed_dim = types.SimpleNamespace(
        id=label_id("dim-allowed"), name="Region", source_column_id=label_id("col-region"),
    )
    denied_dim = types.SimpleNamespace(
        id=label_id("dim-denied"), name="Internal Code", source_column_id=label_id("col-internal"),
    )
    allowed_measure = types.SimpleNamespace(
        id=label_id("measure-allowed"), name="Revenue", default_agg="sum",
        is_additive=True, source_column_id=label_id("col-revenue"),
    )
    denied_measure = types.SimpleNamespace(
        id=label_id("measure-denied"), name="Margin", default_agg="sum",
        is_additive=True, source_column_id=label_id("col-margin"),
    )
    shape = DeployedShape(
        measures=[allowed_measure, denied_measure],
        dimensions=[allowed_dim, denied_dim],
        hidden_column_ids=set(),
        physical_columns_all={"region_code", "internal_code", "revenue", "margin"},
        physical_columns_visible={"region_code", "internal_code", "revenue", "margin"},
        hierarchy_rows=[],
        columns_by_id={
            str(label_id("col-region")): {"column_name": "region_code", "data_type": "TEXT"},
            str(label_id("col-internal")): {"column_name": "internal_code", "data_type": "TEXT"},
            str(label_id("col-revenue")): {"column_name": "revenue", "data_type": "NUMERIC"},
            str(label_id("col-margin")): {"column_name": "margin", "data_type": "NUMERIC"},
        },
    )
    persona = types.SimpleNamespace(
        id=uuid.uuid4(), model_id=label_id("model-1"), name="Region viewer",
        included_measure_ids=[label_id("measure-allowed")],
        included_dimension_ids=[label_id("dim-allowed")],
        included_hierarchy_ids=[], default_filters={},
    )
    return model, shape, persona


@pytest.mark.asyncio
async def test_persona_surface_binds_only_allowed_published_field_names():
    """Bug-10721: the caller's names bind only after owner narrowing."""
    model, shape, persona = _persona_shape()
    db = _ScopedBindDB()
    load_model = AsyncMock(return_value=model)
    load_shape = AsyncMock(return_value=shape)

    with (
        patch("src.semantic.binder._load_model", new=load_model),
        patch("src.semantic.binder.resolve_deployed_shape", new=load_shape),
    ):
        allowed = await bind_query_with_persona_surface(
            _query(raw_query="SELECT Region FROM m", select_star=False,
                   requested_dimensions=["Region"]),
            db, persona=persona,
        )

        assert [d.name for d in allowed.resolved_dimensions] == ["Region"]
        # The user bind reuses the exact model and immutable snapshot from the
        # owner-narrowed probe; it does not independently reload either one.
        load_model.assert_awaited_once()
        load_shape.assert_awaited_once()

        physical_query = parse_sql_to_ir(
            "SELECT region_code FROM m", str(label_id("model-1")),
        )
        with pytest.raises(SemanticBindingError, match="Region"):
            await bind_query_with_persona_surface(physical_query, db, persona=persona)

        for query in (
            _query(raw_query="SELECT Internal Code FROM m", select_star=False,
                   requested_dimensions=["Internal Code"]),
            _query(raw_query="SELECT internal_code FROM m", select_star=False,
                   requested_dimensions=["internal_code"]),
            _query(raw_query="SELECT Region FROM m WHERE internal_code = 'x'",
                   select_star=False, requested_dimensions=["Region"],
                   filters=[LogicalFilter("internal_code", "eq", "x")]),
            _query(raw_query="SELECT Region FROM m WHERE UPPER(internal_code) = 'X'",
                   select_star=False, requested_dimensions=["Region"],
                   has_unresolvable_where=True),
            _query(raw_query="SELECT Margin FROM m", select_star=False,
                   requested_measures=["Margin"]),
            _query(raw_query="", select_star=False,
                   requested_dimensions=["Internal Code"]),
            _query(raw_query="", select_star=False,
                   requested_measures=["Margin"]),
        ):
            with pytest.raises(HTTPException) as denied:
                await bind_query_with_persona_surface(query, db, persona=persona)
            assert denied.value.status_code == 403
            assert denied.value.detail["error_code"] == "OBJECT_NOT_AVAILABLE"
            assert "Internal Code" not in str(denied.value.detail)
            assert "Margin" not in str(denied.value.detail)


@pytest.mark.asyncio
async def test_persona_surface_checks_parser_owned_order_having_and_grain_refs():
    """Bug-10721: raw clause and function leaves use the narrowed vocabulary."""
    model, shape, persona = _persona_shape()
    db = _ScopedBindDB()
    sql = (
        "SELECT Region FROM m ORDER BY internal_code",
        "SELECT Region, SUM(revenue) FROM m GROUP BY Region "
        "HAVING SUM(margin) > 1",
        "SELECT Region FROM m GROUP BY UPPER(internal_code)",
    )
    with (
        patch("src.semantic.binder._load_model", new=AsyncMock(return_value=model)),
        patch("src.semantic.binder.resolve_deployed_shape",
              new=AsyncMock(return_value=shape)),
    ):
        for statement in sql:
            query = parse_sql_to_ir(statement, str(label_id("model-1")))
            with pytest.raises(HTTPException) as denied:
                await bind_query_with_persona_surface(query, db, persona=persona)
            assert denied.value.status_code == 403
            assert denied.value.detail["error_code"] == "OBJECT_NOT_AVAILABLE"

        allowed_alias = parse_sql_to_ir(
            "SELECT Region AS display_region FROM m ORDER BY display_region",
            str(label_id("model-1")),
        )
        bound = await bind_query_with_persona_surface(
            allowed_alias, db, persona=persona,
        )
        assert [d.name for d in bound.resolved_dimensions] == ["Region"]


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["Internal Code", "unknown_field", "Region"])
async def test_bug10947_conditional_reads_bind_only_over_persona_surface(field):
    model, shape, persona = _persona_shape()
    # region is allow-listed, but CLS independently removes it from this
    # persona's own surface. The other cases cover allow-list and unknown reads.
    db = _ClsColumnsDB([label_id("col-region")]) if field == "Region" else _ScopedBindDB()
    query = parse_sql_to_ir(
        f"""SELECT SUM(CASE WHEN "{field}" = 'EMEA' THEN "Revenue" ELSE 0 END) AS amount FROM m""",
        str(label_id("model-1")),
    )
    assert set(query.requested_measures) == {"Revenue", field}
    with (
        patch("src.semantic.binder._load_model", new=AsyncMock(return_value=model)),
        patch("src.semantic.binder.resolve_deployed_shape", new=AsyncMock(return_value=shape)),
    ):
        with pytest.raises(HTTPException) as denied:
            await bind_query_with_persona_surface(query, db, persona=persona)
    assert denied.value.status_code == 403
    assert denied.value.detail["error_code"] == "OBJECT_NOT_AVAILABLE"


@pytest.mark.asyncio
async def test_bug10947_permitted_conditional_dimension_read_remains_bound():
    model, shape, persona = _persona_shape()
    query = parse_sql_to_ir(
        """SELECT SUM(CASE WHEN "Region" = 'EMEA' THEN "Revenue" ELSE 0 END) AS amount FROM m""",
        str(label_id("model-1")),
    )
    with (
        patch("src.semantic.binder._load_model", new=AsyncMock(return_value=model)),
        patch("src.semantic.binder.resolve_deployed_shape", new=AsyncMock(return_value=shape)),
    ):
        bound = await bind_query_with_persona_surface(query, _ScopedBindDB(), persona=persona)
    assert {m.source_column_id for m in bound.resolved_measures} == {label_id("col-revenue"), label_id("col-region")}
    assert any(getattr(m, "is_query_only", False) and m.source_column_id == label_id("col-region")
               for m in bound.resolved_measures)


@pytest.mark.asyncio
@pytest.mark.parametrize("hidden_excluded_field", [False, True])
async def test_persona_surface_prunes_server_expanded_named_query_projection(hidden_excluded_field):
    """Bug-10721/Bug-12626: generated output narrows before every binder check."""
    model, shape, persona = _persona_shape()
    if hidden_excluded_field:
        shape.hidden_column_ids = {label_id("col-margin")}
    db = _ScopedBindDB()
    with (
        patch("src.semantic.binder._load_model", new=AsyncMock(return_value=model)),
        patch("src.semantic.binder.resolve_deployed_shape",
              new=AsyncMock(return_value=shape)),
    ):
        expanded = parse_sql_to_ir(
            'SELECT Region, "Internal Code", Revenue, Margin FROM m',
            str(label_id("model-1")),
        )
        # This marker is set only by the server-owned Named Query expansion
        # path; it is not a SQL comment or a client-visible hint.
        expanded.star_expanded = True
        bound = await bind_query_with_persona_surface(
            expanded, db, persona=persona,
        )

        assert [d.name for d in bound.resolved_dimensions] == ["Region", "Revenue"]
        assert bound.persona_narrowed_star is True
        assert [item.inner_column for item in bound.logical_query.select_expressions] == [
            "Region", "Revenue",
        ]

        unsafe_expansion = parse_sql_to_ir(
            "SELECT Region, \"Internal Code\", Revenue, Margin FROM m "
            "WHERE internal_code = 'x'",
            str(label_id("model-1")),
        )
        unsafe_expansion.star_expanded = True
        with pytest.raises(HTTPException) as denied:
            await bind_query_with_persona_surface(
                unsafe_expansion, db, persona=persona,
            )
        assert denied.value.status_code == 403
        assert denied.value.detail["error_code"] == "OBJECT_NOT_AVAILABLE"

        ordered_expansion = parse_sql_to_ir(
            'SELECT Region, "Internal Code", Revenue, Margin FROM m ORDER BY Margin',
            str(label_id("model-1")),
        )
        ordered_expansion.star_expanded = True
        with pytest.raises(HTTPException) as denied:
            await bind_query_with_persona_surface(ordered_expansion, db, persona=persona)
        assert denied.value.status_code == 403
        assert denied.value.detail["error_code"] == "OBJECT_NOT_AVAILABLE"


@pytest.mark.asyncio
@pytest.mark.parametrize("server_expanded", [False, True])
@pytest.mark.parametrize("measure_allow_list", [False, True])
async def test_bug11074_allowed_bare_measure_survives_dimension_gate_and_audit(
    server_expanded, measure_allow_list,
):
    from src.security.persona_gate import enforce_persona_gate

    model, shape, persona = _persona_shape()
    if not measure_allow_list:
        persona.included_measure_ids = []
    query = parse_sql_to_ir("SELECT Region, Revenue FROM m", str(label_id("model-1")))
    if server_expanded:
        query = parse_sql_to_ir(
            'SELECT Region, "Internal Code", Revenue, Margin FROM m', str(label_id("model-1")),
        )
        query.star_expanded = True
    db = _ScopedBindDB()
    with (
        patch("src.semantic.binder._load_model", new=AsyncMock(return_value=model)),
        patch("src.semantic.binder.resolve_deployed_shape", new=AsyncMock(return_value=shape)),
    ):
        bound = await bind_query_with_persona_surface(query, db, persona=persona)
        assert any(d.name == "Revenue" and d.is_measure_as_dimension
                   for d in bound.resolved_dimensions)
        await enforce_persona_gate(db, persona=persona, model_id=label_id("model-1"), bound=bound)

    expected = {"Region", "Revenue"}
    if server_expanded and not measure_allow_list:
        expected.add("Margin")
    assert {d.name for d in bound.resolved_dimensions} == expected


@pytest.mark.asyncio
async def test_persona_surface_keeps_field_free_count_with_all_columns_restricted():
    """Bug-10721: COUNT(*) reads no tagged field, while SELECT * remains denied."""
    from fastapi import HTTPException

    model, shape, _ = _persona_shape()
    persona = types.SimpleNamespace(
        id=uuid.uuid4(), model_id=label_id("model-1"), name="CLS-only viewer",
        included_measure_ids=[], included_dimension_ids=[],
        included_hierarchy_ids=[], default_filters={},
    )
    db = _ClsColumnsDB(
        [label_id("col-region"), label_id("col-internal"), label_id("col-revenue"), label_id("col-margin")],
    )
    with (
        patch("src.semantic.binder._load_model", new=AsyncMock(return_value=model)),
        patch("src.semantic.binder.resolve_deployed_shape",
              new=AsyncMock(return_value=shape)),
    ):
        for statement in (
            "SELECT COUNT(*) FROM m",
            "SELECT COUNT(*) FROM m WHERE 1=1",
            "SELECT COUNT(2) FROM m",
            "SELECT CURRENT_DATE FROM m",
            "SELECT 1 + 2 FROM m",
            "SELECT 1 AS x FROM m ORDER BY x",
        ):
            counted = await bind_query_with_persona_surface(
                parse_sql_to_ir(statement, str(label_id("model-1"))),
                db,
                persona=persona,
            )
            assert counted.resolved_dimensions == []
            if "COUNT(" in statement:
                assert [measure.name for measure in counted.resolved_measures] == [
                    "__row_count",
                ]
            else:
                assert counted.resolved_measures == []

        with pytest.raises(HTTPException) as hidden_filter:
            await bind_query_with_persona_surface(
                parse_sql_to_ir(
                    "SELECT COUNT(*) FROM m WHERE internal_code = 'x'",
                    str(label_id("model-1")),
                ),
                db,
                persona=persona,
            )
        assert hidden_filter.value.status_code == 403

        with pytest.raises(HTTPException) as denied:
            await bind_query_with_persona_surface(
                parse_sql_to_ir("SELECT * FROM m", str(label_id("model-1"))),
                db,
                persona=persona,
            )
        assert denied.value.status_code == 403


@pytest.mark.asyncio
async def test_persona_surface_prunes_cls_fields_but_checks_cls_predicates():
    """Bug-10721: generated columns narrow, but tagged predicates still deny."""
    model, shape, _ = _persona_shape()
    persona = types.SimpleNamespace(
        id=uuid.uuid4(), model_id=label_id("model-1"), name="CLS viewer",
        included_measure_ids=[], included_dimension_ids=[],
        included_hierarchy_ids=[], default_filters={},
    )
    db = _ClsColumnsDB([label_id("col-internal")])
    with (
        patch("src.semantic.binder._load_model", new=AsyncMock(return_value=model)),
        patch("src.semantic.binder.resolve_deployed_shape",
              new=AsyncMock(return_value=shape)),
    ):
        expanded = parse_sql_to_ir(
            'SELECT Region, "Internal Code", Revenue, Margin FROM m',
            str(label_id("model-1")),
        )
        expanded.star_expanded = True
        bound = await bind_query_with_persona_surface(
            expanded, db, persona=persona,
        )
        assert [item.inner_column for item in bound.logical_query.select_expressions] == [
            "Region", "Revenue", "Margin",
        ]

        unsafe = parse_sql_to_ir(
            'SELECT Region, "Internal Code", Revenue, Margin FROM m '
            "WHERE internal_code = 'x'",
            str(label_id("model-1")),
        )
        unsafe.star_expanded = True
        with pytest.raises(HTTPException) as denied:
            await bind_query_with_persona_surface(
                unsafe, db, persona=persona,
            )
        assert denied.value.status_code == 403
        assert denied.value.detail["error_code"] == "OBJECT_NOT_AVAILABLE"


@pytest.mark.asyncio
async def test_the_bound_query_carries_the_personas_dimension_surface():
    """The dimensions of the surface the persona and column-security owners
    narrowed are published on the bound query, by id. Field compatibility
    suggests alternatives from them and keeps no list of its own."""
    model, shape, allow_list_persona = _persona_shape()
    cls_persona = types.SimpleNamespace(
        id=uuid.uuid4(), model_id=label_id("model-1"), name="CLS viewer",
        included_measure_ids=[], included_dimension_ids=[],
        included_hierarchy_ids=[], default_filters={},
    )
    query = dict(
        raw_query="SELECT Region FROM m", select_star=False,
        requested_dimensions=["Region"],
    )
    with (
        patch("src.semantic.binder._load_model", new=AsyncMock(return_value=model)),
        patch("src.semantic.binder.resolve_deployed_shape",
              new=AsyncMock(return_value=shape)),
    ):
        listed = await bind_query_with_persona_surface(
            _query(**query), _ScopedBindDB(), persona=allow_list_persona,
        )
        column_secured = await bind_query_with_persona_surface(
            _query(**query), _ClsColumnsDB([label_id("col-internal")]), persona=cls_persona,
        )
        unrestricted_persona = await bind_query_with_persona_surface(
            _query(**query), _ScopedBindDB(), persona=cls_persona,
        )
        no_persona = await bind_query_with_persona_surface(
            _query(**query), _ScopedBindDB(),
        )

    assert listed.persona_dimension_surface == frozenset({str(label_id("dim-allowed"))})
    assert column_secured.persona_dimension_surface == frozenset({str(label_id("dim-allowed"))})
    assert unrestricted_persona.persona_dimension_surface == frozenset(
        {str(label_id("dim-allowed")), str(label_id("dim-denied"))}
    )
    assert no_persona.persona_dimension_surface is None


@pytest.mark.asyncio
async def test_governed_preparation_keeps_scoped_denials_and_authoring_errors_typed():
    """Bug-10721: restricted names deny opaquely; unrelated errors keep their type."""
    from src.api import routes

    model, shape, persona = _persona_shape()
    db = _ScopedBindDB()
    allowed_city = types.SimpleNamespace(
        id=label_id("dim-city"), name="City", source_column_id=label_id("col-city"),
    )
    shape.dimensions.append(allowed_city)
    shape.columns_by_id[str(label_id("col-city"))] = {
        "column_name": "city", "data_type": "TEXT",
    }
    shape.physical_columns_all.add("city")
    shape.physical_columns_visible.add("city")
    persona.included_dimension_ids.append(label_id("dim-city"))

    async def prepare(statement, active_persona):
        return await routes._prepare_governed_query(
            parse_sql_to_ir(statement, str(label_id("model-1"))),
            routes.ExecuteRequest(
                model_id=str(label_id("model-1")),
                raw_query=statement,
                protocol="jdbc",
                force_route="raw",
            ),
            db,
            principal=None,
            persona_id=None,
            persona=active_persona,
            user_identity="viewer@example.com",
            tenant_id="tenant-1",
        )

    with (
        patch("src.semantic.binder._load_model", new=AsyncMock(return_value=model)),
        patch("src.semantic.binder.resolve_deployed_shape",
              new=AsyncMock(return_value=shape)),
    ):
        for statement in (
            "SELECT margin FROM m",
            'SELECT "Internal Code" FROM m',
        ):
            with pytest.raises(HTTPException) as denied:
                await prepare(statement, persona)
            assert denied.value.status_code == 403
            assert denied.value.detail["error_code"] == "OBJECT_NOT_AVAILABLE"
            assert "margin" not in str(denied.value.detail).lower()
            assert "internal code" not in str(denied.value.detail).lower()

        # An unrestricted typo is still an authoring error, not a persona denial.
        for statement in ("SELECT unknown_field FROM m", "SELECT SUM(unknown_field) FROM m"):
            with pytest.raises(HTTPException) as unknown:
                await prepare(statement, None)
            assert unknown.value.status_code == 422
            assert unknown.value.detail == {
                "message": "Unknown column: 'unknown_field' in model 'm'",
                "sqlstate": "42703",
            }

        unrestricted = types.SimpleNamespace(
            id=uuid.uuid4(), model_id=label_id("model-1"), name="Unrestricted",
            included_measure_ids=[], included_dimension_ids=[],
            included_hierarchy_ids=[], default_filters={},
        )
        with pytest.raises(HTTPException) as unknown_filter:
            await prepare(
                "SELECT Region FROM m WHERE unknown_field = 'x'",
                unrestricted,
            )
        assert unknown_filter.value.status_code == 422
        assert isinstance(unknown_filter.value.detail, str)

        # The selected fields are permitted; the grouped query itself is invalid.
        with pytest.raises(HTTPException) as invalid_group:
            await prepare(
                "SELECT Region, City, SUM(Revenue) FROM m GROUP BY Region",
                persona,
            )
        assert invalid_group.value.status_code == 400
        assert invalid_group.value.detail["error_type"] == "group_by_error"


@pytest.mark.asyncio
@pytest.mark.parametrize("aggregate", [False, True], ids=["dimension", "aggregate-input"])
async def test_explain_keeps_undefined_column_and_opaque_persona_denial(aggregate):
    """The real explain binder preserves producer typing, not a mocked error."""
    from src.api import routes

    model, shape, persona = _persona_shape()
    expression = "SUM(unknown_field)" if aggregate else "unknown_field"
    body = routes.ExecuteRequest(model_id=str(label_id("model-1")), raw_query=f"SELECT {expression} FROM m",
                                 protocol="jdbc", force_route="raw")
    with (
        patch("src.semantic.binder._load_model", new=AsyncMock(return_value=model)),
        patch("src.semantic.binder.resolve_deployed_shape", new=AsyncMock(return_value=shape)),
    ):
        with pytest.raises(HTTPException) as unknown:
            await routes._handle_explain(body, _ScopedBindDB())
        assert unknown.value.status_code == 422
        assert unknown.value.detail == {
            "message": "Unknown column: 'unknown_field' in model 'm'", "sqlstate": "42703",
        }
        with pytest.raises(HTTPException) as denied:
            await routes._handle_explain(body, _ScopedBindDB(), persona=persona)
        assert denied.value.status_code == 403
        assert denied.value.detail["error_code"] == "OBJECT_NOT_AVAILABLE"
        assert "unknown_field" not in str(denied.value.detail)
        assert "sqlstate" not in denied.value.detail


@pytest.mark.asyncio
async def test_persona_surface_keeps_allowed_hierarchy_and_explicit_hidden_fields():
    """Bug-10721: prepared names retain owner-approved hierarchy/hidden reads."""
    model, shape, persona = _persona_shape()
    shape.hierarchy_rows = [{
        "id": label_id("hierarchy-geo"), "name": "Geo", "dimension_kind": "standard",
        "levels": [{
            "id": label_id("level-region"), "name": "Region", "ordinal": 0,
            "key_attribute_source": "physical_column",
            "key_attribute_id": label_id("col-region"),
        }],
    }]
    db = _ScopedBindDB()
    with (
        patch("src.semantic.binder._load_model", new=AsyncMock(return_value=model)),
        patch("src.semantic.binder.resolve_deployed_shape",
              new=AsyncMock(return_value=shape)),
    ):
        hierarchy_bound = await bind_query_with_persona_surface(
            parse_sql_to_ir('SELECT "Geo.Region" FROM m', str(label_id("model-1"))),
            db,
            persona=persona,
        )
        assert [dimension.name for dimension in hierarchy_bound.resolved_dimensions] == [
            "Geo.Region",
        ]

        # Bug-11708: an explicitly hidden field named in a query is refused
        # even where the persona allows it, until the modeller unhides it;
        # only the built-in Technical persona binds it (constitution 1.8).
        shape.hidden_column_ids = {label_id("col-internal")}
        unrestricted = types.SimpleNamespace(
            id=uuid.uuid4(), model_id=label_id("model-1"), name="Unrestricted",
            included_measure_ids=[], included_dimension_ids=[],
            included_hierarchy_ids=[], default_filters={},
        )
        with pytest.raises(SemanticBindingError, match="requested columns are not available"):
            await bind_query_with_persona_surface(
                parse_sql_to_ir('SELECT "Internal Code" FROM m', str(label_id("model-1"))),
                db,
                persona=unrestricted,
                include_hidden=False,
            )
        custom_hidden = types.SimpleNamespace(
            **{**vars(unrestricted), "slug": "ops", "includes_hidden_columns": True},
        )
        with pytest.raises(SemanticBindingError, match="requested columns are not available"):
            await bind_query_with_persona_surface(
                parse_sql_to_ir('SELECT "Internal Code" FROM m', str(label_id("model-1"))),
                db,
                persona=custom_hidden,
            )
        technical = types.SimpleNamespace(
            **{**vars(unrestricted), "slug": "technical", "is_builtin_technical": True, "includes_hidden_columns": True},
        )
        explicit_hidden = await bind_query_with_persona_surface(
            parse_sql_to_ir('SELECT "Internal Code" FROM m', str(label_id("model-1"))),
            db,
            persona=technical,
        )
        assert [dimension.name for dimension in explicit_hidden.resolved_dimensions] == [
            "Internal Code",
        ]


@pytest.mark.asyncio
async def test_persona_surface_does_not_mutate_cached_snapshot_between_personas():
    """Bug-10721: a restricted request cannot narrow a later principal's snapshot."""
    model, shape, viewer = _persona_shape()
    administrator = types.SimpleNamespace(
        id=uuid.uuid4(), model_id=label_id("model-1"), name="Administrator",
        included_measure_ids=[], included_dimension_ids=[],
        included_hierarchy_ids=[], default_filters={},
    )
    db = _ScopedBindDB()
    with (
        patch("src.semantic.binder._load_model", new=AsyncMock(return_value=model)),
        patch("src.semantic.binder.resolve_deployed_shape",
              new=AsyncMock(return_value=shape)),
    ):
        viewer_bound = await bind_query_with_persona_surface(
            _query(), db, persona=viewer,
        )
        admin_bound = await bind_query_with_persona_surface(
            _query(), db, persona=administrator,
        )

    assert {d.name for d in viewer_bound.resolved_dimensions} == {"Region"}
    assert {m.name for m in viewer_bound.resolved_measures} == {"Revenue"}
    assert {d.name for d in admin_bound.resolved_dimensions} == {
        "Region", "Internal Code",
    }
    assert {m.name for m in admin_bound.resolved_measures} == {"Revenue", "Margin"}
    assert [d.name for d in shape.dimensions] == ["Region", "Internal Code"]
    assert [m.name for m in shape.measures] == ["Revenue", "Margin"]
    assert shape.physical_columns_all == {"region_code", "internal_code", "revenue", "margin"}


async def test_business_view_hides_dims_and_measures_with_hidden_source_column():
    from src.semantic.snapshot_resolver import DeployedShape

    model = types.SimpleNamespace(id=label_id("model-1"), slug="m", deployed_version_id="v1")
    visible_col_id = label_id("col-visible")
    hidden_col_id = label_id("col-hidden")

    visible_dim = types.SimpleNamespace(name="Region", source_column_id=visible_col_id)
    hidden_dim = types.SimpleNamespace(name="internal_code", source_column_id=hidden_col_id)
    visible_measure = types.SimpleNamespace(
        name="Revenue", default_agg="sum", is_additive=True, source_column_id=visible_col_id
    )
    hidden_measure = types.SimpleNamespace(
        name="debug_cost", default_agg="sum", is_additive=True, source_column_id=hidden_col_id
    )
    shape = DeployedShape(
        measures=[visible_measure, hidden_measure],
        dimensions=[visible_dim, hidden_dim],
        hidden_column_ids={hidden_col_id},
        physical_columns_all={"region", "internal_code"},
        physical_columns_visible={"region"},
        hierarchy_rows=[],
    )
    db = AsyncMock()

    with (
        patch("src.semantic.binder._load_model", new=AsyncMock(return_value=model)),
        patch("src.semantic.binder.resolve_deployed_shape",
              new=AsyncMock(return_value=shape)),
    ):
        bound = await bind_query_to_model(_query(), db, include_hidden=False)

    dim_names = {d.name for d in bound.resolved_dimensions}
    measure_names = {m.name for m in bound.resolved_measures}
    assert dim_names == {"Region"}
    assert measure_names == {"Revenue"}


async def test_technical_view_keeps_hidden_objects():
    from src.semantic.snapshot_resolver import DeployedShape

    model = types.SimpleNamespace(id=label_id("model-1"), slug="m", deployed_version_id="v1")
    visible_dim = types.SimpleNamespace(name="Region", source_column_id=label_id("col-visible"))
    hidden_dim = types.SimpleNamespace(name="internal_code", source_column_id=label_id("col-hidden"))
    shape = DeployedShape(
        measures=[],
        dimensions=[visible_dim, hidden_dim],
        hidden_column_ids={label_id("col-hidden")},
        physical_columns_all={"region", "internal_code"},
        physical_columns_visible={"region"},
        hierarchy_rows=[],
    )
    db = AsyncMock()

    with (
        patch("src.semantic.binder._load_model", new=AsyncMock(return_value=model)),
        patch("src.semantic.binder.resolve_deployed_shape",
              new=AsyncMock(return_value=shape)),
    ):
        bound = await bind_query_to_model(_query(), db, include_hidden=True)

    assert {d.name for d in bound.resolved_dimensions} == {"Region", "internal_code"}
