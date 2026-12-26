"""Bug-11193: a composite measure (composed from measures of other models) is
not part of a ``SELECT *`` row listing; it is answered by the composition
engine when named. A star listing (and a pocket, defined as ``SELECT * ...``)
no longer fails on the model because of it. Tier: T2."""
from __future__ import annotations

import types

import pytest

import period_members_fixture as fixture
from label_ids import label_id

pytestmark = pytest.mark.asyncio


async def test_select_star_lists_no_composite_measure(monkeypatch):
    composite = types.SimpleNamespace(**{
        **vars(fixture.MEASURES[0]),
        "id": label_id("m-gap"), "name": "gap", "measure_type": "composite",
        "source_column_id": None,
    })
    plain = [m for m in fixture.MEASURES if m.variant_kind is None]
    monkeypatch.setattr(fixture, "MEASURES", [*plain, composite])
    sql, bound, _db = await fixture.compile_source_sql(
        "SELECT * FROM shop WHERE region = 'EU'", "sch", with_bound=True,
    )
    assert "gap" not in {m.name for m in bound.resolved_measures}
    assert "sales" in {m.name for m in bound.resolved_measures}
