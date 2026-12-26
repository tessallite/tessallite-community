"""A field is listed only when it works on its own, not because of a companion.

The router chooses the fact group from the whole request. A measure or a
hierarchy that several fact groups cover can be refused alone and accepted next
to another field that settles the group. The field list of a request with no
chosen group must not advertise it on the strength of such a companion.

The router's verdicts are simulated; the scheduling code under test is real,
over a deployed shape with a fact table, its alias and a dimension table.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from src.api import routes
from src.api.field_surface import star_or_fields
from src.ir.logical_query import SemanticBindingError, UnsupportedComposedQueryError
from test_phase3_fact_group_selection import _actual_binder_governed_shape, _id

import src.api.query_explain as qr_query_explain


def _shape_with_two_groups():
    shape, first = _actual_binder_governed_shape(alias_only=True)
    second = next(str(group["id"]) for group in shape.fact_groups if str(group["id"]) != first)
    for index, group in enumerate(shape.fact_groups):
        group["name"] = f"Group {index}"
    shape.measures[0].default_agg = "sum"
    return shape, first, second


def _refused():
    # The router maps its fact-group selection refusal to a 422 raised from it.
    exc = HTTPException(status_code=422, detail="Several fact groups cover the query")
    exc.__cause__ = UnsupportedComposedQueryError("Several fact groups cover the query")
    return exc


@pytest.mark.asyncio
async def test_unjoined_star_lists_fields_through_individual_governed_probes(monkeypatch):
    from src.rewrite.source_sql import STAR_SPANS_UNJOINED_TABLES

    async def explain(*_args, **_kwargs):
        cause = SemanticBindingError(
            "Cannot render bound SELECT *", reason=STAR_SPANS_UNJOINED_TABLES,
        )
        raise HTTPException(status_code=422, detail=str(cause)) from cause

    monkeypatch.setattr("src.api.field_surface._field_surface_explain", explain)
    surface, omitted = await star_or_fields(
        object(), model=SimpleNamespace(id="model", slug="model"),
        shape=SimpleNamespace(fact_groups=[{"id": "one"}], hidden_column_ids=set()),
        principal=object(), persona=None, include_hidden=False, has_composites=False,
    )
    assert surface is None
    assert omitted == frozenset()


@pytest.mark.asyncio
async def test_raw_source_measures_are_listed_only_in_their_own_fact_group(monkeypatch):
    shape, first, second = _shape_with_two_groups()
    sales = shape.measures[0]
    # Both measures read the canonical fact. A group containing only its alias
    # cannot answer these source-column identities (constitution 1.6a).
    returns = SimpleNamespace(id=_id(), name="returns", measure_type="standard", default_agg="sum",
                              source_column_id=sales.source_column_id)
    shape.measures.append(returns)
    shape.dimensions = []
    asked = []

    async def explain(body, *_args, **_kwargs):
        names = [field for field in ("sales", "returns") if f'"{field}"' in body.raw_query]
        asked.append((body.fact_group_id, names))
        by_name = {"sales": str(sales.id), "returns": str(returns.id)}
        return SimpleNamespace(field_surface=routes.FieldSurface(
            measures=[by_name[name] for name in names], measure_names=names,
            dimensions=[], hierarchies=[]))

    monkeypatch.setattr(qr_query_explain, "_handle_explain", explain)
    monkeypatch.setattr('src.api.field_surface._fields_over_invalid_attributes', lambda *_a, **_k: _none())
    surface = await routes._multi_fact_field_surface(
        model=SimpleNamespace(id="model", slug="model"), shape=shape, db=object(),
        principal=object(), current_user=object(), persona=None, include_hidden=False,
    )
    assert surface.measures == [str(sales.id), str(returns.id)]
    assert all(len(names) == 1 for group, names in asked if group is None)
    assert asked and all(group in (None, first) for group, _names in asked)
    # The field list must not transfer a raw measure to an alias-only group.
    assert {group.id: sorted(field.name for field in group.measures)
            for group in surface.grouping.fact_groups} == {
        first: ["returns", "sales"]}


async def _none():
    return {}


@pytest.mark.asyncio
@pytest.mark.parametrize("chosen", [False, True])
async def test_hierarchy_of_several_groups_is_not_listed_because_of_a_companion(monkeypatch, chosen):
    from src.api.field_surface_hierarchies import bound_hierarchy_ids

    shape, first, _second = _shape_with_two_groups()
    year = shape.dimensions[0]  # on the dimension table: the first group only
    channel_column = _id()
    fact_table = next(iter(shape.tables_by_id))
    shape.columns_by_id[channel_column] = {"id": channel_column, "model_table_id": fact_table,
                                           "column_name": "channel"}
    channel = SimpleNamespace(id=_id(), name="channel", source_column_id=channel_column)
    shared, specific = _id(), _id()
    shape.hierarchy_rows = [
        {"id": shared, "name": "Channel", "levels": [{"name": "Channel"}]},
        {"id": specific, "name": "Calendar", "levels": [{"name": "Year"}]},
    ]
    namespace = SimpleNamespace(resolved_dimensions_by_name={
        "Channel.Channel": channel, "Calendar.Year": year})

    async def bind(*_args, **_kwargs):
        return namespace

    async def explain(body, *_args, **_kwargs):
        names = [name for name in ("Channel.Channel", "Calendar.Year") if f'"{name}"' in body.raw_query]
        if body.fact_group_id is None and names == ["Channel.Channel"]:
            raise _refused()  # alone, either group could answer it
        return SimpleNamespace(requested_dimensions=names, field_surface=None)

    monkeypatch.setattr('src.security.persona_gate.bind_query_with_persona_surface', bind)
    monkeypatch.setattr('src.api.field_surface._fields_over_invalid_attributes', lambda *_a, **_k: _none())
    monkeypatch.setattr(qr_query_explain, "_handle_explain", explain)
    monkeypatch.setattr('src.api.query_parameters._parse', lambda body: body)
    listed = await bound_hierarchy_ids(
        SimpleNamespace(deployed_shape=shape, model=SimpleNamespace(id="model", slug="model")),
        routes.ExecuteRequest(model_id="model", raw_query="", protocol="jdbc",
                              fact_group_id=first if chosen else None),
        object(), object(), None, None,
    )
    assert listed == ([shared, specific] if chosen else [specific])


@pytest.mark.asyncio
@pytest.mark.parametrize("order", [("a_bad", "a_good"), ("a_good", "a_bad")])
async def test_measure_that_needs_a_dimension_does_not_depend_on_the_first_one_tried(monkeypatch, order):
    shape = SimpleNamespace(
        hidden_column_ids=set(), fact_groups=[], hierarchy_rows=[],
        measures=[SimpleNamespace(id="context", name="context_amount", measure_type="standard", default_agg="sum")],
        dimensions=[SimpleNamespace(id=name, name=name) for name in order],
    )

    async def explain(body, *_args, **_kwargs):
        sql = body.raw_query
        measure = '"context_amount"' in sql
        if measure and '"a_good"' not in sql:
            raise _refused()  # alone, or with a dimension it does not go with
        shown = [name for name in order if f'"{name}"' in sql.split(" FROM ")[0]]
        return SimpleNamespace(field_surface=routes.FieldSurface(
            measures=["context"] if measure else [], measure_names=["context_amount"] if measure else [],
            dimensions=shown, dimension_names=shown,
            filter_dimensions=[name for name in order if f'"{name}" IS NOT NULL' in sql], hierarchies=[]))

    monkeypatch.setattr(qr_query_explain, "_handle_explain", explain)
    monkeypatch.setattr('src.api.field_surface._fields_over_invalid_attributes', lambda *_a, **_k: _none())
    monkeypatch.setattr('src.api.field_surface._bound_hierarchy_ids', lambda *_a, **_k: _empty())
    surface = await routes._multi_fact_field_surface(
        model=SimpleNamespace(id="model", slug="model"), shape=shape, db=object(),
        principal=object(), current_user=object(), persona=None, include_hidden=False,
    )
    assert surface.measures == ["context"]
    assert sorted(surface.dimensions) == ["a_bad", "a_good"]


async def _empty():
    return []


@pytest.mark.asyncio
async def test_contextual_probe_uses_declared_aggregation_and_skips_permanent_refusals(monkeypatch):
    """Bug-11517/11518: a dimension is asked with the measure's own aggregation,
    and a measure refused on its own for a reason no dimension can settle is
    not asked again with every dimension."""
    shape = SimpleNamespace(
        hidden_column_ids=set(), fact_groups=[], hierarchy_rows=[],
        measures=[SimpleNamespace(id="context", name="context_amount", measure_type="standard", default_agg="count_distinct"),
                  SimpleNamespace(id="broken", name="broken_amount", measure_type="standard", default_agg="sum")],
        dimensions=[SimpleNamespace(id=name, name=name) for name in ("d1", "d2", "d3")],
    )
    asked = []

    async def explain(body, *_args, **_kwargs):
        sql = body.raw_query
        asked.append(sql)
        if '"broken_amount"' in sql:
            raise HTTPException(status_code=422, detail="Measure cannot be bound")
        measure = '"context_amount"' in sql
        if measure and "GROUP BY" not in sql:
            raise _refused()
        if measure and 'COUNT(DISTINCT "context_amount")' not in sql:
            raise HTTPException(status_code=422, detail="Wrong aggregation")
        shown = [name for name in ("d1", "d2", "d3") if f'"{name}"' in sql.split(" FROM ")[0]]
        return SimpleNamespace(field_surface=routes.FieldSurface(
            measures=["context"] if measure else [], measure_names=["context_amount"] if measure else [],
            dimensions=shown, dimension_names=shown,
            filter_dimensions=[name for name in ("d1", "d2", "d3") if f'"{name}" IS NOT NULL' in sql], hierarchies=[]))

    monkeypatch.setattr(qr_query_explain, "_handle_explain", explain)
    monkeypatch.setattr('src.api.field_surface._fields_over_invalid_attributes', lambda *_a, **_k: _none())
    monkeypatch.setattr('src.api.field_surface._bound_hierarchy_ids', lambda *_a, **_k: _empty())
    surface = await routes._multi_fact_field_surface(
        model=SimpleNamespace(id="model", slug="model"), shape=shape, db=object(),
        principal=object(), current_user=object(), persona=None, include_hidden=False,
    )
    assert surface.measures == ["context"]
    assert not any('SUM("context_amount")' in sql for sql in asked)
    assert not any('"broken_amount"' in sql and ("GROUP BY" in sql or "WHERE" in sql) for sql in asked)



@pytest.mark.asyncio
async def test_measures_of_several_groups_are_not_listed_because_they_were_asked_together(monkeypatch):
    shape, first = _actual_binder_governed_shape()
    second = next(str(g["id"]) for g in shape.fact_groups if str(g["id"]) != first)
    for index, group in enumerate(shape.fact_groups):
        group["name"] = f"Group {index}"
    shape.measures[0].default_agg = "sum"
    sales = shape.measures[0]
    # Both measures read the same fact table, which each group holds (one by its alias).
    returns = SimpleNamespace(id=_id(), name="returns", measure_type="standard", default_agg="sum",
                              source_column_id=sales.source_column_id)
    shape.measures.append(returns)
    shape.dimensions = []
    asked = []

    async def explain(body, *_args, **_kwargs):
        names = [field for field in ("sales", "returns") if f'"{field}"' in body.raw_query]
        asked.append((body.fact_group_id, names))
        if body.fact_group_id is None and len(names) == 1:
            raise _refused()  # alone, either group could answer it
        by_name = {"sales": str(sales.id), "returns": str(returns.id)}
        return SimpleNamespace(field_surface=routes.FieldSurface(
            measures=[by_name[name] for name in names], measure_names=names,
            dimensions=[], hierarchies=[]))

    monkeypatch.setattr(qr_query_explain, "_handle_explain", explain)
    monkeypatch.setattr('src.api.field_surface._fields_over_invalid_attributes', lambda *_a, **_k: _none())
    surface = await routes._multi_fact_field_surface(
        model=SimpleNamespace(id="model", slug="model"), shape=shape, db=object(),
        principal=object(), current_user=object(), persona=None, include_hidden=False,
    )
    assert surface.measures == []
    assert all(len(names) == 1 for group, names in asked if group is None)
    # With a group chosen each measure is usable, and the grouping says so.
    assert {group.id: sorted(field.name for field in group.measures)
            for group in surface.grouping.fact_groups} == {
        first: ["returns", "sales"], second: ["returns", "sales"]}


@pytest.mark.asyncio
async def test_a_group_without_the_personas_default_filter_field_is_not_asked(monkeypatch):
    """Bug-19466: every question of the persona carries its default filter. A
    group that does not hold the field refused every pair of measure and field,
    one check at a time, and an ordinary refusal took minutes."""
    from src.api.field_surface_schedule import group_schedule

    shape, first, second = _shape_with_two_groups()

    async def bind(*_args, **_kwargs):
        return SimpleNamespace(resolved_measures=shape.measures, resolved_dimensions=shape.dimensions)

    monkeypatch.setattr("src.security.persona_gate.bind_query_with_persona_surface", bind)
    monkeypatch.setattr("src.api.query_parameters._parse", lambda body: body)
    monkeypatch.setattr("src.api.field_surface._fields_over_invalid_attributes", lambda *_a, **_k: _none())

    async def scheduled(default_filters):
        schedule = await group_schedule(
            model=SimpleNamespace(id="model", slug="model"), shape=shape, db=object(), principal=object(),
            current_user=object(), persona=SimpleNamespace(id=_id(), default_filters=default_filters),
            include_hidden=False, unbindable_field_ids=frozenset(), fact_group_id=None, model_fact_groups=None,
        )
        return set(schedule.slots)

    # The year is on the dimension table, which only the first group holds.
    assert await scheduled({}) == {first, second}
    assert await scheduled({str(shape.dimensions[0].id): ["2025"]}) == {first}
