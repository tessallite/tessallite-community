"""Bug-11288: the fact-group answer lists exactly the groups the field list lists, with fewer checks.

The deployed shape and the scheduling code are real; the router's verdict on
each governed check is simulated by the rules in ``_verdict``. Group "ab" holds
the facts of "a" and "b", so their first measures belong to two groups.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from src.api import fact_group_answer, routes
from src.api.field_surface_groups import batched_field_surface
from src.api.field_surface_schedule import group_schedule
from src.ir.logical_query import UnsupportedComposedQueryError
from src.semantic.snapshot_resolver import DeployedShape

import src.api.query_explain as qr_query_explain

RESTRICTED = SimpleNamespace(id="restricted", slug="restricted")
# measure -> its fact table; "bv" and "cv" are time variants.
MEASURES = {"a1": "fa", "a2": "fa", "b1": "fb", "b2": "fb", "bv": "fb", "c1": "fc", "c2": "fc", "cv": "fc"}


def _shape() -> DeployedShape:
    tables = {table: {"id": table, "table_type": "fact"} for table in ("fa", "fb", "fc")}
    tables["dim"] = {"id": "dim", "table_type": "dim_detail"}
    columns = {f"{name}-col": {"id": f"{name}-col", "model_table_id": table, "column_name": name}
               for name, table in MEASURES.items()}
    columns["region-col"] = {"id": "region-col", "model_table_id": "dim", "column_name": "region"}
    measures = [SimpleNamespace(id=name, name=name, measure_type="standard", default_agg="sum",
                                source_column_id=f"{name}-col",
                                variant_kind="ytd" if name.endswith("v") else None) for name in MEASURES]
    groups = [{"id": key, "name": key.upper(), "slug": key,
               "table_bindings": [{"model_table_id": table} for table in tables_of]}
              for key, tables_of in (("a", ("fa", "dim")), ("b", ("fb", "dim")),
                                     ("c", ("fc", "dim")), ("ab", ("fa", "fb", "dim")))]
    return DeployedShape(
        measures=measures, dimensions=[SimpleNamespace(id="region", name="region", source_column_id="region-col")],
        hidden_column_ids=set(), physical_columns_all=set(), physical_columns_visible=set(),
        columns_by_id=columns, tables_by_id=tables, fact_groups=groups, hierarchy_rows=[],
    )


def _group_refusal():
    exc = HTTPException(status_code=422, detail="Several fact groups cover the query")
    exc.__cause__ = UnsupportedComposedQueryError("Several fact groups cover the query")
    return exc


def _verdict(rules: set[str], asked: list[str]):
    """The simulated governed check. ``rules`` name what the scenario refuses."""
    async def explain(body, *_args, **_kwargs):
        sql = body.raw_query
        asked.append(sql)
        named = [name for name in MEASURES if f'"{name}"' in sql]
        grouped = "GROUP BY" in sql
        if body.persona_id == RESTRICTED.id and any(MEASURES[name] == "fc" for name in named):
            raise HTTPException(status_code=403, detail="Column security withholds the column")
        if "a1_alone" in rules and body.fact_group_id is None and named == ["a1"]:
            raise _group_refusal()  # a and ab could both answer it
        if "b_context" in rules and "b2" in named and not grouped:
            raise _group_refusal()  # binds only next to a dimension of its group
        if "b1_off" in rules and "b1" in named:
            raise HTTPException(status_code=422, detail="Measure cannot be bound")
        if "b_shared_off" in rules and ("b1" in named or "b2" in named):
            raise HTTPException(status_code=422, detail="Measure cannot be bound")
        if "variant_off" in rules and ("bv" in named or "cv" in named):
            raise HTTPException(status_code=422, detail="Variant cannot be bound")
        if "c_context" in rules and any(name in ("c1", "c2") for name in named) and not grouped:
            raise _group_refusal()
        if "c_plain_off" in rules and any(name in ("c1", "c2") for name in named):
            raise HTTPException(status_code=422, detail="Measure cannot be bound")
        if "a_off" in rules and any(MEASURES[name] == "fa" for name in named):
            raise HTTPException(status_code=422, detail="Measure cannot be bound")
        shown = ["region"] if '"region"' in sql.split(" FROM ")[0] else []
        return SimpleNamespace(field_surface=routes.FieldSurface(
            measures=named, measure_names=named, dimensions=shown, dimension_names=shown,
            filter_dimensions=["region"] if '"region" IS NOT NULL' in sql else [], hierarchies=[]))
    return explain


async def _none():
    return {}


async def _empty():
    return []


async def _both(monkeypatch, persona, rules):
    shape, model = _shape(), SimpleNamespace(id="model", slug="model")

    async def namespace(*_args, **_kwargs):
        return SimpleNamespace(resolved_measures=list(shape.measures), resolved_dimensions=list(shape.dimensions))

    monkeypatch.setattr("src.security.persona_gate.bind_query_with_persona_surface", namespace)
    monkeypatch.setattr("src.api.query_parameters._parse", lambda body: body)
    monkeypatch.setattr("src.api.field_surface._fields_over_invalid_attributes", lambda *_a, **_k: _none())
    monkeypatch.setattr("src.api.field_surface._bound_hierarchy_ids", lambda *_a, **_k: _empty())
    inputs = dict(model=model, shape=shape, db=object(), principal=object(), current_user=object(),
                  persona=persona, include_hidden=False, unbindable_field_ids=frozenset(),
                  fact_group_id=None, model_fact_groups=None)
    full_asked, answer_asked = [], []
    monkeypatch.setattr(qr_query_explain, "_handle_explain", _verdict(rules, full_asked))
    full = await batched_field_surface(**inputs)
    monkeypatch.setattr(qr_query_explain, "_handle_explain", _verdict(rules, answer_asked))
    answer = await fact_group_answer.usable_fact_groups(await group_schedule(**inputs))
    return [group.id for group in full.grouping.fact_groups], sorted(
        str(group["id"]) for group in answer), len(full_asked), len(answer_asked)


@pytest.mark.asyncio
@pytest.mark.parametrize(("persona", "rules", "listed"), [
    (None, set(), ["a", "ab", "b", "c"]),
    # Column security withholds every measure of "c": its group is not offered.
    (RESTRICTED, set(), ["a", "ab", "b"]),
    # "b" is usable only through a measure that binds next to its dimension,
    # "ab" only through a measure it shares with "a".
    (RESTRICTED, {"b_context", "b1_off", "variant_off", "a1_alone"}, ["a", "ab", "b"]),
    # "a" has nothing that binds; "ab" keeps "b"'s measures.
    (None, {"a_off", "b_context", "variant_off"}, ["ab", "b", "c"]),
    # "c" only through its own measures next to its dimension.
    (None, {"c_context", "variant_off"}, ["a", "ab", "b", "c"]),
    # A time variant alone keeps its group: shared with "ab" for "b", only
    # its own for "c".
    (None, {"b_shared_off", "c_plain_off"}, ["a", "ab", "b", "c"]),
])
async def test_the_answer_lists_exactly_the_groups_of_the_field_list(monkeypatch, persona, rules, listed):
    full, answer, _full_checks, _answer_checks = await _both(monkeypatch, persona, rules)
    assert full == listed
    assert answer == sorted(full)


@pytest.mark.asyncio
async def test_each_group_stops_at_its_first_check_that_binds_a_measure(monkeypatch):
    _full, answer, full_checks, answer_checks = await _both(monkeypatch, None, set())
    # One scalar check per group answers it; the field list asks every
    # dimension, filter and shared measure as well.
    assert answer == ["a", "ab", "b", "c"]
    assert answer_checks == 4
    assert full_checks > 3 * answer_checks


@pytest.mark.asyncio
async def test_fact_group_answers_rebuild_only_evicted_tenant_views(monkeypatch):
    from collections import OrderedDict
    from src.api import field_surface

    monkeypatch.setattr(fact_group_answer.config_settings.get_settings(), "FIELD_SURFACE_CACHE_MAX_ENTRIES", 2)
    monkeypatch.setattr(fact_group_answer, "_answer_cache", OrderedDict())
    builds = []

    async def key(db, *, current_user, **kwargs):
        shape = SimpleNamespace(tenant=current_user.tenant_id, measures=[], fact_groups=[])
        return (current_user.tenant_id,), shape

    async def build(db, *, shape, **kwargs):
        builds.append(shape.tenant)
        return None, frozenset()

    monkeypatch.setattr(field_surface, "_field_surface_key", key)
    monkeypatch.setattr(field_surface, "star_or_fields", build)
    for tenant in ("first", "second", "first", "third", "first", "second"):
        await fact_group_answer.persona_fact_groups(
            object(), model=SimpleNamespace(id="model"), persona=None,
            current_user=SimpleNamespace(tenant_id=tenant, user_id="reader", role="viewer"),
        )
    assert builds == ["first", "second", "third", "second"]
