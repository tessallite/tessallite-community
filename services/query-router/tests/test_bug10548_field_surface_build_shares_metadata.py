"""Bug-10548: a field-surface build reads the deployed field metadata once.

Live (2026-10-01): ``onboarding`` took 12.7 s per cold ``GET /field-surface``.
Its star is refused for fact-group coverage, so the build falls back to 246
governed per-field probes, and every probe re-read the deployed version's
field-compatibility metadata (snapshot JSON plus every fresh aggregate's
columns): about half of the build. The probes now share that read through the
existing request-scoped memo, for this build only; persona and security
state are still read by every probe.

Test escape: the Bug-10098 tests mock ``_handle_explain`` whole, so nothing
counted the metadata reads behind each probe. Tier: T1.
"""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from src.api import routes
from src.ir.logical_query import UnsupportedComposedQueryError

import src.api.query_explain as qr_query_explain


@pytest.mark.asyncio
async def test_probes_of_one_build_share_one_metadata_read(monkeypatch):
    routes._field_surface_cache.clear()
    routes._field_surface_locks.clear()
    shape = SimpleNamespace(
        hierarchy_rows=[], hidden_column_ids=set(),
        measures=[
            SimpleNamespace(id=f"m{i}", name=f"amount_{i}", measure_type="standard", default_agg="sum")
            for i in range(3)
        ],
        dimensions=[SimpleNamespace(id=f"d{i}", name=f"dim_{i}") for i in range(4)]
        + [SimpleNamespace(id="dy", name="year")],
        fact_groups=[],
    )
    principal = routes.Principal(user_identity="u@example.test")
    monkeypatch.setattr(routes.Principal, "from_current_user", lambda *_: principal)
    monkeypatch.setattr('src.routing.router._persona_restricted_column_ids', AsyncMock(return_value=frozenset()))
    monkeypatch.setattr('src.security.compile_row_security', AsyncMock(return_value=None))
    monkeypatch.setattr("src.api.field_surface_key._row_security_state", AsyncMock(return_value=[]))
    monkeypatch.setattr('src.semantic.snapshot_resolver.resolve_deployed_shape', AsyncMock(return_value=shape))
    monkeypatch.setattr('src.api.field_surface._bound_hierarchy_ids', AsyncMock(return_value=[]))
    reads = AsyncMock(return_value=([], [], [], [], [], []))
    monkeypatch.setattr('src.api.field_compatibility._read_field_compatibility_metadata', reads)

    probes = 0

    async def explain(body, db, **_kwargs):
        nonlocal probes
        probes += 1
        # What every real governed explain does for field compatibility.
        await routes._load_field_compatibility_metadata("model", "v1", db)
        sql = body.raw_query
        if "*" in sql or '"year"' in sql:
            refusal = UnsupportedComposedQueryError("no deployed FactGroup covers the query")
            raise HTTPException(status_code=422, detail=str(refusal)) from refusal
        measures = [m.id for m in shape.measures if m.name in sql and "GROUP BY" not in sql]
        dims = [d.id for d in shape.dimensions if f'"{d.name}"' in sql]
        return SimpleNamespace(field_surface=routes.FieldSurface(
            measures=measures, dimensions=dims, hierarchies=[],
            measure_names=["x"] * len(measures), dimension_names=["x"] * len(dims),
        ))

    monkeypatch.setattr(qr_query_explain, "_handle_explain", AsyncMock(side_effect=explain))
    model = SimpleNamespace(id="model", slug="onboarding", deployed_version_id="v1")
    user = SimpleNamespace(tenant_id="tenant", email="u@example.test", role="viewer")

    surface, _ = await routes.persona_field_surface(object(), current_user=user, model=model, persona=None)

    assert probes > 10
    assert reads.await_count == 1
    assert surface.dimensions == ["d0", "d1", "d2", "d3"]
    # The memo is scoped to the build: nothing leaks to the next request.
    assert routes.request_preparation_memo.get() is None
    routes._field_surface_cache.clear()
