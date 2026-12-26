"""The source a query runs on comes from the deployed model it was bound to (Bug-11345).

One walk serves both the source choice and the dialect. A column the deployed
snapshot holds is traced through the snapshot even when the editable model no
longer has it; a query whose fields name no source is refused on a model with
several sources instead of running on the first one.
"""
from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from shared.tests.scoped_records import scoped_scalar
from src.api import routes
from src.rewrite.dialect_resolution import resolve_target_dialect_for_bound, touched_source_ids
from src.semantic.snapshot_resolver import DeployedShape
from src.ir.logical_query import SemanticBindingError
from label_ids import label_id

pytestmark = pytest.mark.unit

SOURCE_A, SOURCE_B = uuid.uuid4(), uuid.uuid4()
COLUMN, TABLE = uuid.uuid4(), uuid.uuid4()


def _bound(*fields, columns=None, tables=None, udas=None, filters=(), shape_fields=()):
    return SimpleNamespace(
        model=SimpleNamespace(id=uuid.uuid4(), deployed_version_id=uuid.uuid4(), deploy_epoch=1),
        resolved_dimensions=[], resolved_measures=list(fields),
        resolved_filters=[SimpleNamespace(dimension_name=name) for name in filters],
        logical_query=SimpleNamespace(order_by=[]),
        deployed_shape=SimpleNamespace(
            dimensions=list(shape_fields), measures=[], columns_by_id=columns or {},
            tables_by_id=tables or {}, user_defined_attribute_rows=udas or [],
        ),
    )


@pytest.mark.asyncio
async def test_a_deployed_column_is_traced_through_the_snapshot_not_the_draft():
    bound = _bound(
        SimpleNamespace(name="balance", source_column_id=COLUMN),
        columns={str(COLUMN): {"model_table_id": str(TABLE)}},
        tables={str(TABLE): {"source_id": str(SOURCE_B)}},
    )
    db = MagicMock()
    db.execute = AsyncMock(side_effect=AssertionError("the draft model must not be read"))
    assert await touched_source_ids(db, bound) == {SOURCE_B}


@pytest.mark.asyncio
async def test_a_field_with_no_source_column_traces_nothing():
    bound = _bound(SimpleNamespace(name="uda_measure", source_column_id=None))
    assert await touched_source_ids(MagicMock(), bound) == set()


UDA = uuid.uuid4()


@pytest.mark.asyncio
@pytest.mark.parametrize("filter_only", [False, True])
async def test_a_user_defined_attribute_is_traced_through_its_table(filter_only):
    """A calendar year generated for a hierarchy is a user-defined attribute of
    the date's table; on a model with two sources it reads that table's source,
    from the snapshot (the draft is not read)."""
    year = SimpleNamespace(name="business_date_calendar_year", source_column_id=None,
                           user_defined_attribute_id=UDA)
    bound = _bound(
        *([] if filter_only else [year]),
        tables={str(TABLE): {"source_id": str(SOURCE_A)}},
        udas=[{"id": str(UDA), "table_id": str(TABLE)}],
        filters=["business_date_calendar_year"] if filter_only else (),
        shape_fields=[year] if filter_only else (),
    )
    db = MagicMock()
    db.execute = AsyncMock(side_effect=AssertionError("the draft model must not be read"))
    assert await touched_source_ids(db, bound) == {SOURCE_A}


@pytest.mark.asyncio
@pytest.mark.parametrize("configured, refused", [(1, False), (2, True)])
async def test_with_nothing_traced_only_a_single_source_model_is_answered(configured, refused):
    sources = [SimpleNamespace(id=uuid.uuid4()) for _ in range(configured)]
    result = MagicMock()
    result.scalars.return_value.all.return_value = sources
    db = MagicMock()
    db.execute = AsyncMock(return_value=result)
    if refused:
        with pytest.raises(HTTPException) as raised:
            await routes._resolve_query_source("model", db, touched_source_ids=set())
        assert raised.value.detail["error_code"] == "NO_SOURCE_RESOLVABLE"
        assert raised.value.detail["error_type"] == "no_source_resolvable"
        assert raised.value.detail["message"]
    else:
        assert await routes._resolve_query_source("model", db, touched_source_ids=set()) is sources[0]


def _selected_group_bound(source_ids, selected_index):
    tables = [uuid.uuid4() for _ in source_ids]
    groups = [uuid.uuid4() for _ in source_ids]
    bound = _bound(SimpleNamespace(name="__row_count", source_column_id=None))
    bound.model.deployed_version_id = uuid.uuid4()
    bound.model.deploy_epoch = 1
    bound.logical_query.composed_fact_group_id = groups[selected_index]
    bound.deployed_shape = DeployedShape(
        measures=[], dimensions=[], hidden_column_ids=set(),
        physical_columns_all=set(), physical_columns_visible=set(),
        tables_by_id={str(table): {
            "id": str(table), "source_id": str(source), "table_type": "fact",
            "physical_name": f"public.fact_{i}", "alias": f"fact_{i}", "display_name": f"Fact {i}",
        } for i, (table, source) in enumerate(zip(tables, source_ids))},
        fact_groups=[{"id": str(group), "table_bindings": [{"model_table_id": str(table)}]}
                     for group, table in zip(groups, tables)],
    )
    return bound


@pytest.mark.asyncio
@pytest.mark.parametrize("selected_index", [0, 1])
async def test_no_column_source_and_dialect_follow_the_selected_deployed_group(selected_index):
    from shared.db.models import DataSource, ProjectConnection

    bound = _selected_group_bound([SOURCE_A, SOURCE_B], selected_index)
    sources = [SimpleNamespace(id=source, project_connection_id=uuid.uuid4())
               for source in (SOURCE_A, SOURCE_B)]
    connections = [SimpleNamespace(connection_type=kind) for kind in ("snowflake", "bigquery")]

    async def get(cls, key):
        if cls is DataSource:
            return next(source for source in sources if source.id == key)
        if cls is ProjectConnection:
            return next(conn for source, conn in zip(sources, connections)
                        if source.project_connection_id == key)
        raise AssertionError("the draft model must not be read")

    db = MagicMock()
    db.get = AsyncMock(side_effect=get)
    db.execute = AsyncMock(side_effect=AssertionError("the draft model must not be read"))
    assert await touched_source_ids(db, bound) == {sources[selected_index].id}
    assert await routes._resolve_query_source(bound.model.id, db, bound=bound) is sources[selected_index]
    assert await resolve_target_dialect_for_bound(db, bound) == ("snowflake", "bigquery")[selected_index]


@pytest.mark.asyncio
async def test_no_column_group_spanning_two_sources_is_still_refused():
    bound = _selected_group_bound([SOURCE_A, SOURCE_B], 0)
    first, second = bound.deployed_shape.fact_groups
    first["table_bindings"] += second["table_bindings"]
    sources = [SimpleNamespace(id=source, display_name=str(source)) for source in (SOURCE_A, SOURCE_B)]
    result = MagicMock()
    result.scalars.return_value.all.return_value = sources
    db = MagicMock()
    db.execute = AsyncMock(return_value=result)
    with pytest.raises(HTTPException) as raised:
        await routes._resolve_query_source(bound.model.id, db, bound=bound)
    assert raised.value.detail["error_code"] == "CROSS_SOURCE_UNSUPPORTED"
    assert raised.value.detail["error_type"] == "cross_source_unsupported"
    assert str(SOURCE_A) not in str(raised.value.detail)
    assert str(SOURCE_B) not in str(raised.value.detail)


def _calculation_bound(use, backing="mixed", *, cross_source=False):
    first_id, second_id, uda_id, second_uda_id, second_table = (uuid.uuid4() for _ in range(5))
    base = SimpleNamespace(id=uuid.uuid4(), name="sales", measure_type="standard",
                           source_column_id=first_id if backing != "uda" else None,
                           user_defined_attribute_id=uda_id if backing == "uda" else None)
    cost = SimpleNamespace(id=uuid.uuid4(), name="cost", measure_type="standard",
                           source_column_id=second_id if backing == "column" else None,
                           user_defined_attribute_id=second_uda_id if backing != "column" else None)
    calc = SimpleNamespace(id=uuid.uuid4(), name="profit", measure_type="calculated", source_column_id=None,
                           expression='measure("sales") - measure("cost")')
    bound = _bound(*([calc] if use == "selected" else []),
        columns={str(first_id): {"model_table_id": str(TABLE)},
                 str(second_id): {"model_table_id": str(second_table)}},
        tables={str(TABLE): {"source_id": str(SOURCE_A)},
                str(second_table): {"source_id": str(SOURCE_B if cross_source else SOURCE_A)}},
        udas=[{"id": str(uda_id), "table_id": str(TABLE)},
              {"id": str(second_uda_id), "table_id": str(second_table if cross_source else TABLE)}])
    bound.deployed_shape.measures = [base, cost, calc]
    if use == "order":
        bound.logical_query.order_by = [("profit", "DESC")]
    elif use == "having":
        bound.logical_query.having_columns = ["profit"]
    elif use == "predicate":
        bound.resolved_measure_filters = [SimpleNamespace(measure=calc)]
    return bound


@pytest.mark.asyncio
@pytest.mark.parametrize("use", ["selected", "order", "having", "predicate"])
@pytest.mark.parametrize("backing", ["column", "uda", "mixed"])
async def test_calculated_inputs_choose_the_same_deployed_source_and_dialect(use, backing):
    """Bug-11985/11382/11345: a calculation is not a fieldless query."""
    from shared.db.models import DataSource, ProjectConnection

    bound = _calculation_bound(use, backing)
    source = SimpleNamespace(id=SOURCE_A, project_connection_id=uuid.uuid4())
    connection = SimpleNamespace(connection_type="snowflake")

    async def get(cls, key):
        if cls is DataSource and key == SOURCE_A:
            return source
        if cls is ProjectConnection and key == source.project_connection_id:
            return connection
        raise AssertionError("wrong source or draft metadata lookup")

    db = MagicMock()
    db.get = AsyncMock(side_effect=get)
    db.execute = AsyncMock(side_effect=AssertionError("draft graph must not be read"))
    assert await touched_source_ids(db, bound) == {SOURCE_A}
    assert await routes._resolve_query_source(bound.model.id, db, bound=bound) is source
    assert await resolve_target_dialect_for_bound(db, bound) == "snowflake"


@pytest.mark.asyncio
@pytest.mark.parametrize("backing", ["column", "uda", "mixed"])
async def test_calculation_spanning_sources_is_refused(backing):
    bound = _calculation_bound("selected", backing, cross_source=True)
    db = MagicMock()
    result = MagicMock()
    result.scalars.return_value.all.return_value = [SimpleNamespace(id=source, display_name=str(source))
                                                 for source in (SOURCE_A, SOURCE_B)]
    db.execute = AsyncMock(return_value=result)
    assert await touched_source_ids(db, bound) == {SOURCE_A, SOURCE_B}
    with pytest.raises(HTTPException) as refused:
        await routes._resolve_query_source(bound.model.id, db, bound=bound)
    assert refused.value.detail["error_code"] == "CROSS_SOURCE_UNSUPPORTED"


@pytest.mark.asyncio
@pytest.mark.parametrize("backing", ["column", "uda"])
async def test_a_missing_deployed_backing_identity_never_uses_draft_rows(backing):
    field = SimpleNamespace(name="field", source_column_id=COLUMN if backing == "column" else None,
                            user_defined_attribute_id=UDA if backing == "uda" else None)
    bound = _bound(field)
    db = MagicMock()
    db.execute = AsyncMock(side_effect=AssertionError("draft graph must not be read"))
    with pytest.raises(SemanticBindingError, match="deployed source"):
        await touched_source_ids(db, bound)


@pytest.mark.asyncio
@pytest.mark.parametrize("reads, ambiguous", [
    ({"sales"}, False), ({"sales", "returns"}, False),
    ({"value"}, True), ({"sales", "unmapped"}, True),
])
async def test_complex_source_reads_reuse_the_model_relation_identity_mapping(reads, ambiguous):
    """Real parser/binder/rendering retain identities and reject partial reads."""
    from test_render_golden import _meas

    projection = ", ".join(sorted(reads))
    outer_projection = ", ".join(f"t.{name}" for name in sorted(reads))
    raw = f"SELECT {outer_projection} FROM (SELECT {projection} FROM {{slug}}) t"
    kwargs = dict(
        fact_source=SOURCE_A, dimension_source=SOURCE_B, amount_name="sales",
        additional_measures=[_meas("returns", source_column_id=label_id("c-cname"))],
        physical_value_columns=True,
    )
    if ambiguous:
        with pytest.raises(SemanticBindingError):
            await _bind_sales_model(raw, **kwargs)
    else:
        bound, db = await _bind_sales_model(raw, **kwargs)
        assert bound.complex_sql_reads == frozenset(reads)
        expected = {SOURCE_A, SOURCE_B} if "returns" in reads else {SOURCE_A}
        assert await touched_source_ids(db, bound) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("input_kind", ["column", "dimension", "measure", "calculated"])
async def test_unshown_bound_expression_inputs_cannot_hide_a_second_source(input_kind):
    """Bug-11985 / R35-F1: the whole bound expression drives source choice."""
    from src.ir.logical_query import BoundColumnRef

    bound = _calculation_bound("selected", cross_source=True)
    first_column, second_column = list(bound.deployed_shape.columns_by_id)
    base, cost, calc = bound.deployed_shape.measures
    other_dimension = SimpleNamespace(id=uuid.uuid4(), name="other_dimension", source_column_id=second_column)
    bound.deployed_shape.dimensions = [other_dimension]
    bound.resolved_dimensions_by_name = {other_dimension.name: other_dimension}
    bound.resolved_dimensions = [SimpleNamespace(name="shown", source_column_id=first_column)]
    bound.resolved_measures = []
    identity = {"column": {"column_id": second_column},
                "dimension": {"dimension_id": str(other_dimension.id)},
                "measure": {"measure_id": str(cost.id)},
                "calculated": {"measure_id": str(calc.id)}}[input_kind]
    leaf = BoundColumnRef(model_id=str(bound.model.id), table_id="", column_id="", physical_column="private_sort")
    for key, value in identity.items():
        setattr(leaf, key, value)
    bound.bound_derived_expressions = [SimpleNamespace(inputs=[leaf])]
    rows = MagicMock()
    rows.scalars.return_value.all.return_value = [SimpleNamespace(id=source, display_name=str(source))
                                                for source in (SOURCE_A, SOURCE_B)]
    db = MagicMock()
    db.execute = AsyncMock(return_value=rows)
    assert await touched_source_ids(db, bound) == {SOURCE_A, SOURCE_B}
    with pytest.raises(HTTPException) as refused:
        await routes._resolve_query_source(bound.model.id, db, bound=bound)
    assert refused.value.detail["error_code"] == "CROSS_SOURCE_UNSUPPORTED"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["dimension", "measure"])
async def test_unresolved_bound_expression_id_does_not_choose_a_partial_source(kind):
    bound = _calculation_bound("selected")
    bound.bound_derived_expressions = [SimpleNamespace(inputs=[SimpleNamespace(**{f"{kind}_id": str(uuid.uuid4())})])]
    db = MagicMock()
    db.execute = AsyncMock(side_effect=AssertionError("draft graph must not be read"))
    with pytest.raises(SemanticBindingError, match="bound expression"):
        await touched_source_ids(db, bound)


@pytest.mark.asyncio
async def test_bug11463_real_values_join_bind_publishes_the_read_used_for_source_choice():
    """The actual parser/binder handoff, not a manually populated inventory."""
    from test_bug_10286_passthrough_over_model_relation import _bind_identity_query

    raw = (
        "SELECT t.band_name, COUNT(*) AS row_count, SUM(m.pay) AS total_amount "
        "FROM bank m JOIN (VALUES ('small',0::numeric,99.99::numeric),"
        "('large',100::numeric,999999::numeric)) AS t(band_name,min_amt,max_amt) "
        "ON m.pay BETWEEN t.min_amt AND t.max_amt GROUP BY t.band_name ORDER BY MIN(t.min_amt)"
    )
    bound, _db = await _bind_identity_query(raw)
    assert bound.logical_query.has_complex_sql
    assert not bound.resolved_dimensions and not bound.resolved_measures
    assert bound.complex_sql_reads == frozenset({"pay"})
    for table in bound.deployed_shape.tables_by_id.values():
        table["source_id"] = str(SOURCE_B)
    db = MagicMock()
    db.execute = AsyncMock(side_effect=AssertionError("the pinned source graph must suffice"))
    assert await touched_source_ids(db, bound) == {SOURCE_B}



async def _bind_sales_model(raw_template: str, *, fact_source, dimension_source,
                            complex_sql=True, unrelated_source=None, amount_name="amount",
                            additional_measures=(), physical_value_columns=False):
    """Real parser and binder over the sales fact joined to its country
    dimension, with a calculated ``ratio`` measure, each table on its source.
    ``unrelated_source`` adds a table no join reaches, on that source."""
    from test_bug_10286_passthrough_over_model_relation import _PersonaGraphDB, _model
    from test_render_golden import MODEL_ID, _meas
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.semantic.binder import bind_query_to_model

    ratio = _meas("ratio", source_column_id=None)
    ratio.measure_type = "calculated"
    ratio.expression = 'safe_div(measure("amount"), measure("amount"))'
    fixture, db = _model("", measures=[ratio, *additional_measures],
                         amount_name=amount_name, has_complex_sql=complex_sql)
    shape = fixture.deployed_shape
    if physical_value_columns:
        for column in db.columns:
            if column.id in {label_id("c-amount"), label_id("c-cname")}:
                column.column_name = "value"
                shape.columns_by_id[str(column.id)]["column_name"] = "value"
    shape.semantic_programs = []
    shape.fact_groups = []
    shape.tables_by_id[str(label_id("t-fact"))]["source_id"] = str(fact_source)
    shape.tables_by_id[str(label_id("t-dim"))]["source_id"] = str(dimension_source)
    if unrelated_source is not None:
        shape.tables_by_id[str(label_id("t-audit"))] = dict(
            shape.tables_by_id[str(label_id("t-dim"))], id=label_id("t-audit"), physical_name="demo.audit",
            alias="a", source_id=str(unrelated_source),
        )
    model = SimpleNamespace(
        id=MODEL_ID, slug=fixture.model.slug, display_name="golden",
        deployed_version_id=label_id("v1"), status="active", aggregations_enabled=True,
    )
    db = _PersonaGraphDB(
        tables=db.tables, columns=db.columns, dimensions=db.dimensions,
        measures=db.measures, joins=db.joins, udas=[],
    )
    query = parse_sql_to_ir(raw_template.format(slug=model.slug), MODEL_ID)
    with patch("src.semantic.binder._load_model", new=AsyncMock(return_value=model)), patch(
        "src.semantic.binder.resolve_deployed_shape", new=AsyncMock(return_value=shape),
    ):
        bound = await bind_query_to_model(query, db)
    assert bound.logical_query.has_complex_sql is complex_sql
    return bound, db


async def test_wrapped_filter_and_outer_filter_both_limit_the_source_total():
    from test_bug_10286_passthrough_over_model_relation import _run
    from src.rewrite.source_sql import rewrite_for_source

    bound, db = await _bind_sales_model(
        "SELECT SUM(amount) FROM "
        "(SELECT * FROM {slug} WHERE region = 'r2' OR region = 'r1') q "
        "WHERE country_name = 'UK'",
        fact_source=SOURCE_A, dimension_source=SOURCE_A, complex_sql=False,
    )

    sql = await rewrite_for_source(bound, db, target_dialect="postgres")

    assert _run(sql) == [(15.0,)]



@pytest.mark.asyncio
async def test_bug11485_power_bi_fold_with_an_unread_calculated_measure_is_served():
    """Parser, binder, source choice and rewrite for the Power BI DirectQuery
    filter fold: the inner projection carries the calculated ``ratio`` the
    outer query never reads. The source is traced and the pruned statement
    returns the exact sum."""
    from test_bug_10286_passthrough_over_model_relation import _run
    from src.rewrite.source_sql import rewrite_for_source

    bound, db = await _bind_sales_model(
        'select "_"."country_name", "_"."a0" from ( '
        'select "rows"."country_name" as "country_name", '
        'sum(cast("rows"."amount" as decimal)) as "a0" from ( '
        'select "_"."country_name", "_"."region", "_"."amount", "_"."ratio" '
        'from {slug} "_" where "_"."region" = \'r1\' '
        ') "rows" group by "country_name" ) "_" where not "_"."a0" is null',
        fact_source=SOURCE_A, dimension_source=SOURCE_A,
    )
    assert "ratio" in bound.complex_sql_reads
    assert await touched_source_ids(db, bound) == {SOURCE_A}
    sql = await rewrite_for_source(bound, db, target_dialect="postgres")
    assert "ratio" not in sql.lower()
    assert sorted(_run(sql)) == [("UK", 15.0)]



@pytest.mark.asyncio
@pytest.mark.parametrize("shared_physical_name", [False, True])
@pytest.mark.parametrize("raw, complex_sql", [
    pytest.param("SELECT t.country_name FROM (SELECT country_name FROM {slug}) t",
                 True, id="complex"),
    pytest.param("SELECT SUM(1) AS n FROM {slug} GROUP BY country_name",
                 False, id="passthrough"),
])
async def test_bug11486_dimension_only_relation_read_is_refused_across_sources(raw, complex_sql, shared_physical_name):
    """The statement names only the country dimension (source B), but the
    model relation is anchored on the sales fact (source A) and its join. It
    is refused as cross-source instead of running on B."""
    bound, db = await _bind_sales_model(
        raw, fact_source=SOURCE_A, dimension_source=SOURCE_B, complex_sql=complex_sql,
    )
    if shared_physical_name:
        bound.deployed_shape.tables_by_id[str(label_id("t-dim"))]["physical_name"] = (
            bound.deployed_shape.tables_by_id[str(label_id("t-fact"))]["physical_name"]
        )
    assert bound.has_passthrough_expressions
    assert await touched_source_ids(db, bound) == {SOURCE_A, SOURCE_B}
    result = MagicMock()
    result.scalars.return_value.all.return_value = [
        SimpleNamespace(id=SOURCE_A, display_name="facts"),
        SimpleNamespace(id=SOURCE_B, display_name="dimensions"),
    ]
    source_db = MagicMock()
    source_db.execute = AsyncMock(return_value=result)
    source_db.get = AsyncMock(side_effect=AssertionError("neither source may be selected"))
    with pytest.raises(HTTPException) as error:
        await routes._resolve_query_source(str(bound.model.id), source_db, bound=bound)
    assert error.value.detail["error_code"] == "CROSS_SOURCE_UNSUPPORTED"



def _two_source_result():
    result = MagicMock()
    result.scalars.return_value.all.return_value = [
        SimpleNamespace(id=SOURCE_A, display_name="facts"),
        SimpleNamespace(id=SOURCE_B, display_name="audit"),
    ]
    return result



@pytest.mark.asyncio
@pytest.mark.parametrize("shared_physical_name", [False, True])
@pytest.mark.parametrize("raw, complex_sql", [
    pytest.param(
        "SELECT t.country_name, t.total FROM (SELECT country_name, SUM(amount) AS total "
        "FROM {slug} GROUP BY country_name) t", True, id="complex"),
    pytest.param("SELECT SUM(1) AS n FROM {slug} GROUP BY country_name",
                 False, id="passthrough"),
])
async def test_bug11575_an_unrelated_table_on_another_source_does_not_refuse(raw, complex_sql, shared_physical_name):
    """The model has an unjoined table on source B. The statement's rendering
    reads only the sales fact and country dimension on source A, so it runs
    on A; the model graph as a whole is no longer its source set."""
    bound, db = await _bind_sales_model(
        raw, fact_source=SOURCE_A, dimension_source=SOURCE_A,
        complex_sql=complex_sql, unrelated_source=SOURCE_B,
    )
    if shared_physical_name:
        bound.deployed_shape.tables_by_id[str(label_id("t-audit"))]["physical_name"] = (
            bound.deployed_shape.tables_by_id[str(label_id("t-fact"))]["physical_name"]
        )
    assert await touched_source_ids(db, bound) == {SOURCE_A}
    source = SimpleNamespace(id=SOURCE_A, display_name="facts")
    source_db = MagicMock()
    source_db.execute = AsyncMock(return_value=_two_source_result())
    source_db.get = AsyncMock(return_value=source)
    assert await routes._resolve_query_source(
        str(bound.model.id), source_db, bound=bound,
    ) is source
    source_db.get.assert_awaited_once()



@pytest.mark.asyncio
async def test_bug11575_complex_source_and_dialect_come_from_one_trace():
    """Source choice and dialect read the same rendered-statement trace."""
    from src.rewrite.dialect_resolution import resolve_target_dialect_for_bound

    bound, db = await _bind_sales_model(
        "SELECT t.country_name FROM (SELECT country_name, SUM(amount) AS total "
        "FROM {slug} GROUP BY country_name) t",
        fact_source=SOURCE_B, dimension_source=SOURCE_B, unrelated_source=SOURCE_A,
    )
    bound.deployed_shape.tables_by_id[str(label_id("t-audit"))]["physical_name"] = (
        bound.deployed_shape.tables_by_id[str(label_id("t-fact"))]["physical_name"]
    )
    connection_id = uuid.uuid4()
    rows = {
        SOURCE_B: SimpleNamespace(id=SOURCE_B, project_connection_id=connection_id),
        connection_id: SimpleNamespace(connection_type="snowflake"),
    }
    db.get = AsyncMock(side_effect=lambda _model, identity: rows.get(identity))
    assert await touched_source_ids(db, bound) == {SOURCE_B}
    assert await resolve_target_dialect_for_bound(db, bound) == "snowflake"



@pytest.mark.asyncio
async def test_bug11575_an_unrenderable_statement_traces_nothing():
    """A statement the rewrite refuses traces no source: a multi-source model
    is refused as unresolvable rather than guessed, and the rewrite keeps its
    own refusal."""
    bound, db = await _bind_sales_model(
        "SELECT t.ratio FROM (SELECT ratio FROM {slug}) t",
        fact_source=SOURCE_A, dimension_source=SOURCE_B,
    )
    assert await touched_source_ids(db, bound) == set()



@pytest.mark.asyncio
async def test_bug12117_rls_owner_source_is_in_trace_and_refused_before_execution():
    from shared.security.predicate_compiler import CompiledPredicate
    from src.rewrite.dialect_resolution import touched_source_ids
    from src.rewrite.source_sql import rewrite_for_source
    from src.api.routes import execute_routed_query
    from src.routing.router import _inject_security_where

    bound, _fixture_db = await _bind_sales_model(
        "SELECT total FROM (SELECT SUM(amount) AS total FROM {slug}) t",
        fact_source=SOURCE_A, dimension_source=SOURCE_B,
    )
    owners = (("region_code", "country"),)
    traced = await touched_source_ids(_fixture_db, bound, security_column_owners=owners)
    assert traced == {SOURCE_A, SOURCE_B}
    rendered = await rewrite_for_source(
        bound, _fixture_db, target_dialect="postgres", security_column_owners=owners,
    )

    source_db = MagicMock()
    source_db.execute = AsyncMock(return_value=_two_source_result())
    source_db.get = AsyncMock(side_effect=AssertionError("neither source may be selected"))
    source_execution = AsyncMock(side_effect=AssertionError("cross-source SQL must not execute"))
    compiled = CompiledPredicate(
        sql_expression="region_code = 'r1'", active_rule_ids=("rule-1",),
        security_dimension_columns=("region_code",), security_column_owners=owners,
    )
    decision = SimpleNamespace(
        route_type="source", rewritten_query=_inject_security_where(rendered, compiled),
        target_dialect="postgres", security_compiled=compiled,
    )
    with patch('src.execution.dispatcher.execute_on_connection', new=source_execution):
        with pytest.raises(HTTPException) as error:
            await execute_routed_query(bound, decision, source_db)
    assert error.value.detail["error_code"] == "CROSS_SOURCE_UNSUPPORTED"
    source_execution.assert_not_awaited()


@pytest.mark.asyncio
async def test_secured_source_refuses_sql_from_another_render_before_connection_selection():
    """Bug-13359/13360: secured SQL must match the render whose tables choose its source."""
    from shared.security.predicate_compiler import CompiledPredicate
    from src.ir.logical_query import RouteDecision
    from src.rewrite.source_sql import rewrite_for_source
    from src.routing.router import _inject_security_where

    bound_a, db_a = await _bind_sales_model(
        "SELECT SUM(amount) AS total FROM {slug}",
        fact_source=SOURCE_A, dimension_source=SOURCE_A, complex_sql=False,
    )
    bound_a.model.project_id = uuid.uuid4()
    bound_b, db_b = await _bind_sales_model(
        "SELECT COUNT(*) AS total FROM {slug}",
        fact_source=SOURCE_B, dimension_source=SOURCE_B, complex_sql=False,
    )
    owners = (("region", "sales"),)
    rendered_a = await rewrite_for_source(
        bound_a, db_a, target_dialect="postgres", security_column_owners=owners,
    )
    rendered_b = await rewrite_for_source(
        bound_b, db_b, target_dialect="postgres", security_column_owners=owners,
    )
    assert rendered_b != rendered_a
    assert bound_a.source_evidence.rendered_security_stage == "pre_injection"
    compiled = CompiledPredicate(
        sql_expression="region = 'r1'", active_rule_ids=("rule-1",),
        security_dimension_columns=("region",), security_column_owners=owners,
    )
    decision = RouteDecision(
        route_type="source",
        rewritten_query=_inject_security_where(rendered_b, compiled),
        reason="secured source", target_dialect="postgres", security_compiled=compiled,
    )
    source_db = MagicMock()
    source_db.get = AsyncMock(side_effect=AssertionError("wrong connection selected"))
    dispatched = AsyncMock(side_effect=AssertionError("wrong SQL executed"))
    with patch("src.execution.dispatcher.execute_on_connection", new=dispatched):
        with pytest.raises(SemanticBindingError, match="does not match"):
            await routes.execute_routed_query(bound_a, decision, source_db)
    source_db.get.assert_not_awaited()
    dispatched.assert_not_awaited()
    decision.rewritten_query = rendered_a
    with patch("src.execution.dispatcher.execute_on_connection", new=dispatched):
        with pytest.raises(SemanticBindingError, match="does not match"):
            await routes.execute_routed_query(bound_a, decision, source_db)
    source_db.get.assert_not_awaited()
    dispatched.assert_not_awaited()
    decision.rewritten_query = _inject_security_where(rendered_a, compiled)
    source = SimpleNamespace(id=SOURCE_A)
    source_db.get = AsyncMock(return_value=source)
    dispatched = AsyncMock(return_value=([{"total": 15}], 0, ["total"]))
    with patch("shared.connection_scope.resolve_endpoint_connection", new=AsyncMock(return_value=SimpleNamespace(connection_type="postgresql"))), \
            patch("src.execution.dispatcher.execute_on_connection", new=dispatched):
        rows, _, _, chosen = await routes.execute_routed_query(bound_a, decision, source_db)
    assert rows == [{"total": 15}]
    assert chosen is source
    dispatched.assert_awaited_once()
    assert bound_a.source_evidence.rendered_sql == decision.rewritten_query
    assert bound_a.source_evidence.rendered_security_stage == "post_injection"


@pytest.mark.asyncio
async def test_source_without_applicable_row_security_executes_unchanged_render():
    """Bug-13359/13360: no compiled predicate permits the exact source render."""
    from src.ir.logical_query import RouteDecision
    from src.rewrite.source_sql import rewrite_for_source

    bound, db = await _bind_sales_model(
        "SELECT SUM(amount) AS total FROM {slug}",
        fact_source=SOURCE_A, dimension_source=SOURCE_A, complex_sql=False,
    )
    bound.model.project_id = uuid.uuid4()
    rendered = await rewrite_for_source(bound, db, target_dialect="postgres")
    decision = RouteDecision(
        route_type="source", rewritten_query=rendered,
        reason="no applicable row-security rule", target_dialect="postgres",
    )
    source = SimpleNamespace(id=SOURCE_A)
    source_db = MagicMock()
    source_db.get = AsyncMock(return_value=source)
    dispatched = AsyncMock(return_value=([{"total": 15}], 0, ["total"]))
    with patch("shared.connection_scope.resolve_endpoint_connection", new=AsyncMock(return_value=SimpleNamespace(connection_type="postgresql"))), \
            patch("src.execution.dispatcher.execute_on_connection", new=dispatched):
        rows, _, _, chosen = await routes.execute_routed_query(bound, decision, source_db)
    assert rows == [{"total": 15}]
    assert chosen is source
    dispatched.assert_awaited_once()
    assert bound.source_evidence.rendered_security_stage == "pre_injection"


@pytest.mark.asyncio
async def test_bigquery_lattice_dispatch_uses_its_accepted_render():
    """Bug-13359/13360: a BigQuery lattice is not re-rendered as PostgreSQL
    while choosing its source."""
    from src.ir.logical_query import RouteDecision
    from src.rewrite.source_sql import rewrite_for_source

    bound, db = await _bind_sales_model(
        "SELECT country_name, SUM(amount) AS total FROM {slug} GROUP BY country_name",
        fact_source=SOURCE_B, dimension_source=SOURCE_B, unrelated_source=SOURCE_A,
        complex_sql=False,
    )
    bound.model.project_id = uuid.uuid4()
    bound.logical_query.grouping_sets = [["country_name"], []]
    with patch("src.rewrite.source_sql.system_snapshot_get", return_value="bigquery"):
        sql = await rewrite_for_source(bound, db, target_dialect="bigquery")
        assert "GROUPING SETS" in sql.upper()
        source = SimpleNamespace(id=SOURCE_B)
        source_db = MagicMock()
        source_db.get = AsyncMock(return_value=source)
        dispatched = AsyncMock(return_value=([{"country_name": "UK", "total": 15}], 0, ["country_name", "total"]))
        decision = RouteDecision(route_type="source", rewritten_query=sql, reason="lattice", target_dialect="bigquery")
        with patch("shared.connection_scope.resolve_endpoint_connection", new=AsyncMock(return_value=SimpleNamespace(connection_type="bigquery"))), \
                patch("src.execution.dispatcher.execute_on_connection", new=dispatched):
            rows, _, _, chosen = await routes.execute_routed_query(bound, decision, source_db)
    assert chosen is source
    assert rows == [{"country_name": "UK", "total": 15}]
    dispatched.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("qualified_duplicate", [False, True])
async def test_secured_completed_decimal_query_traces_only_its_selected_group(qualified_duplicate):
    import os
    from decimal import Decimal
    import asyncpg
    from shared.source_executor import SourceConnection
    from src.rewrite.source_sql import rewrite_for_source
    from src.routing.router import _inject_security_where

    bound, db = await _bind_sales_model(
        'SELECT ABS(t.total) AS result FROM (SELECT SUM(amount) AS total FROM {slug}) t',
        fact_source=SOURCE_A, dimension_source=SOURCE_A, unrelated_source=SOURCE_B,
    )
    shape = bound.deployed_shape
    shape.tables_by_id[str(label_id('t-audit'))]['physical_name'] = 'demo.sales' if qualified_duplicate else 'other.sales'
    group = str(uuid.uuid4())
    shape.fact_groups = [
        {'id': group, 'table_bindings': [{'model_table_id': identity} for identity in (label_id('t-fact'), label_id('t-dim'))]},
        {'id': str(uuid.uuid4()), 'table_bindings': [{'model_table_id': label_id('t-audit')}]},
    ]
    bound.logical_query.composed_fact_group_id = group
    shape.columns_by_id[str(label_id('c-amount'))]['data_type'] = 'numeric(18,4)'
    owners = (('region', 'sales'),)
    assert await touched_source_ids(db, bound, security_column_owners=owners) == {SOURCE_A}
    source = SimpleNamespace(id=SOURCE_A)
    source_db = MagicMock()
    source_db.execute = AsyncMock(return_value=_two_source_result())
    source_db.get = AsyncMock(return_value=source)
    assert await routes._resolve_query_source(bound.model.id, source_db, bound=bound,
                                              security_column_owners=owners) is source

    sql = await rewrite_for_source(bound, db, target_dialect='postgres', security_column_owners=owners)
    from shared.security.predicate_compiler import CompiledPredicate
    sql = _inject_security_where(sql, CompiledPredicate(
        sql_expression="region = 'r1'", active_rule_ids=('rule-1',),
        security_dimension_columns=('region',), security_column_owners=owners,
    ))
    dsn = os.environ.get('SYSTEM_DATABASE_URL')
    if not dsn:
        pytest.skip('SYSTEM_DATABASE_URL must name a disposable PostgreSQL fixture')
    connection = await asyncpg.connect(dsn.replace('postgresql+asyncpg://', 'postgresql://'))
    try:
        await connection.execute('CREATE TEMP TABLE sales(country_id integer, amount numeric(18,4), region text, qty integer)')
        await connection.execute("INSERT INTO sales VALUES (1, -1.2500, 'r1', 1), (1, -2.1250, 'r1', 1), (2, 999, 'r2', 1)")
        await connection.execute('CREATE TEMP TABLE country(id integer, country_name text, fiscal_period text)')
        await connection.execute("INSERT INTO country VALUES (1, 'AE', 'P1'), (2, 'DE', 'P1')")
        import sqlglot
        from sqlglot import exp
        tree = sqlglot.parse_one(sql, read='postgres')
        for table in tree.find_all(exp.Table):
            if table.db == 'demo':
                table.set('db', None)
        rows = await SourceConnection(connection, 'postgresql').fetch(tree.sql(dialect='postgres'))
        assert rows == [{'result': Decimal('3.3750')}]
    finally:
        await connection.close()


@pytest.mark.asyncio
async def test_unrenderable_owner_fallback_uses_the_selected_group_scope():
    from src.rewrite.dialect_resolution import _security_owner_source_ids

    bound, db = await _bind_sales_model(
        'SELECT total FROM (SELECT SUM(amount) AS total FROM {slug}) t',
        fact_source=SOURCE_A, dimension_source=SOURCE_A, unrelated_source=SOURCE_B,
    )
    bound.deployed_shape.tables_by_id[str(label_id('t-audit'))]['physical_name'] = 'demo.sales'
    group = str(uuid.uuid4())
    bound.deployed_shape.fact_groups = [
        {'id': group, 'table_bindings': [{'model_table_id': identity} for identity in (label_id('t-fact'), label_id('t-dim'))]},
    ]
    bound.logical_query.composed_fact_group_id = group
    assert await _security_owner_source_ids(db, bound, [('region', 'sales')]) == {SOURCE_A}
    bound.logical_query.composed_fact_group_id = None
    assert await _security_owner_source_ids(db, bound, [('region', 'sales')]) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("expression,participation,rendered_sources,refused", [
    pytest.param("SUM(amount)", "population_defining", {SOURCE_A, SOURCE_B}, True,
                 id="population-join-cross-source"),
    pytest.param("SUM(amount)", "enrichment_only", {SOURCE_A}, False,
                 id="enrichment-join-not-rendered"),
    pytest.param("COUNT(*)", "enrichment_only", {SOURCE_A}, False,
                 id="count-ignores-unrendered-group-table"),
])
async def test_ordinary_execution_source_matches_rendered_tables(
    expression, participation, rendered_sources, refused,
):
    """Bug-13359/13360: route and execution use the renderer's table set."""
    import copy

    from shared.db.models import ProjectConnection
    from src.api.governed_query import _prepare_governed_stages
    from src.api.routes import execute_routed_query
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.rewrite.source_sql import rewrite_for_source
    from src.routing.router import route_query
    from test_bug_10286_passthrough_over_model_relation import _PersonaGraphDB, _model
    from test_render_golden import MODEL_ID

    fixture, graph = _model("")
    shape = fixture.deployed_shape
    group, project, connection_a, connection_b = (uuid.uuid4() for _ in range(4))
    shape.semantic_programs = []
    shape.fact_groups = [{
        "id": str(group),
        "table_bindings": [
            {"model_table_id": str(label_id(identity))}
            for identity in ("t-fact", "t-dim")
        ],
    }]
    shape.tables_by_id[str(label_id("t-fact"))]["source_id"] = str(SOURCE_A)
    shape.tables_by_id[str(label_id("t-dim"))]["source_id"] = str(SOURCE_B)
    for join in shape.join_rows:
        join.update(population_participation=participation, cardinality="many_to_one")
    model = SimpleNamespace(
        id=MODEL_ID, slug=fixture.model.slug, display_name="golden",
        deployed_version_id=label_id("v1"), status="active",
        aggregations_enabled=False, project_id=project,
    )
    sources = [
        SimpleNamespace(id=SOURCE_A, model_id=MODEL_ID,
                        project_connection_id=connection_a, display_name="A"),
        SimpleNamespace(id=SOURCE_B, model_id=MODEL_ID,
                        project_connection_id=connection_b, display_name="B"),
    ]
    connections = {
        connection_a: SimpleNamespace(id=connection_a, project_id=project,
                                      connection_type="snowflake"),
        connection_b: SimpleNamespace(id=connection_b, project_id=project,
                                      connection_type="postgresql"),
    }
    db = _PersonaGraphDB(
        tables=graph.tables, columns=graph.columns, dimensions=graph.dimensions,
        measures=graph.measures, joins=graph.joins, udas=[], sources=sources,
    )
    original_get = db.get

    async def get(cls, identity):
        if cls is ProjectConnection:
            return connections.get(identity)
        return await original_get(cls, identity)

    db.get = get
    db.scalar = scoped_scalar(db)
    query = parse_sql_to_ir(f"SELECT {expression} AS total FROM {model.slug}", MODEL_ID)
    with patch("src.semantic.binder._load_model", AsyncMock(return_value=model)), patch(
        "src.semantic.binder.resolve_deployed_shape", AsyncMock(return_value=shape),
    ):
        prepared = await _prepare_governed_stages(
            query, db, model_id=MODEL_ID, principal=None, persona=None,
        )
    bound = prepared.bound
    assert bound.logical_query.composed_fact_group_id == str(group)
    assert not bound.logical_query.has_complex_sql
    assert not bound.has_passthrough_expressions
    # The unit-suite autouse fixture pins the router's dialect resolver to
    # PostgreSQL. Exercise the real resolver for this source/dialect contract.
    with patch("src.routing.router.resolve_target_dialect_for_bound",
               new=resolve_target_dialect_for_bound):
        decision = await route_query(bound, db)
    assert decision.route_type == "source"
    if not refused:
        assert decision.target_dialect == "snowflake"
    selected_tables = {}
    await rewrite_for_source(
        copy.copy(bound), db, target_dialect="postgres", source_tables=selected_tables,
    )
    assert {table.source_id for table in selected_tables.values()} == rendered_sources

    dispatched = AsyncMock(return_value=([], 0, ["total"]))
    with patch("src.execution.dispatcher.execute_on_connection", new=dispatched):
        if refused:
            with pytest.raises(HTTPException) as error:
                await execute_routed_query(bound, decision, db)
            assert error.value.detail["error_code"] == "CROSS_SOURCE_UNSUPPORTED"
            dispatched.assert_not_awaited()
        else:
            _, _, _, selected = await execute_routed_query(bound, decision, db)
            assert selected.id == SOURCE_A
            dispatched.assert_awaited_once()
            assert dispatched.await_args.args[0] == decision.rewritten_query
