"""Bug-11218 (GR2-04): the persona binding namespace includes composite measures.

A composite has no column of the model's rows, so the physical SELECT * listing
excludes it (Bug-11193). The internal star probe that builds the persona
binding surface is a namespace operation, not a row listing: the composite must
reach the persona owner, or a persona that explicitly permits the composite can
never bind it. A plain hidden measure stays out of the probe.

Guard: the surface handed to the persona owner carries the composite.
Tier: T2 (broken query under a persona).
"""
from __future__ import annotations

import types

import pytest

from conftest import make_dimension, make_measure
from src.parsing.sql_parser import parse_sql_to_ir
from src.security.persona_gate import bind_query_with_persona_surface

pytestmark = pytest.mark.asyncio


def _probe_surface(model_id: str, *, star_measures, shape_measures):
    return types.SimpleNamespace(
        logical_query=parse_sql_to_ir("SELECT * FROM m1", model_id),
        model=types.SimpleNamespace(id=model_id, slug="m1"),
        deployed_shape=types.SimpleNamespace(measures=shape_measures),
        resolved_measures=list(star_measures),
        resolved_dimensions=[make_dimension("region")],
        resolved_dimensions_by_name={},
    )


async def test_the_probe_carries_composites_and_keeps_plain_hidden_measures_out(monkeypatch):
    model_id = "model-1"
    sales = make_measure("sales")
    gap = make_measure("gap", measure_type="composite")
    secret = make_measure("secret")  # plain, hidden from the star
    probe = _probe_surface(
        model_id, star_measures=[sales], shape_measures=[sales, gap, secret],
    )
    sentinel_bound = types.SimpleNamespace(marker="bound")
    seen_by_persona_owner: list[list] = []

    async def _fake_bind(query, db, **kwargs):
        # First call: the internal star probe. Second: the actual query.
        if kwargs.get("binding_surface") is None:
            return probe
        return sentinel_bound

    async def _fake_enforce(db, persona, model_id, bound):
        seen_by_persona_owner.append(list(bound.resolved_measures))

    monkeypatch.setattr("src.semantic.binder.bind_query_to_model", _fake_bind)
    monkeypatch.setattr(persona_gate_module := __import__("src.security.persona_gate", fromlist=["x"]), "enforce_persona_gate", _fake_enforce)
    async def _no_cls(*a, **k):
        return []

    monkeypatch.setattr(
        "src.routing.router._persona_restricted_column_ids",
        _no_cls,
    )
    query = parse_sql_to_ir(
        "SELECT region, SUM(gap) AS gap FROM m1 GROUP BY region", model_id,
    )
    persona = types.SimpleNamespace(id=uuid4(), model_id=model_id, name="Analyst")
    bound = await bind_query_with_persona_surface(query, object(), persona=persona)

    assert bound is sentinel_bound
    names = {m.name for m in seen_by_persona_owner[0]}
    assert {"sales", "gap"} <= names
    assert "secret" not in names


from uuid import uuid4  # noqa: E402  (kept beside the persona construction)
