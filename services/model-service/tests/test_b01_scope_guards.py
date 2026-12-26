from __future__ import annotations

import types
import uuid

import pytest

from shared.tests.scoped_records import scoped_scalar
from .result_fakes import FakeScalarResult
from fastapi import HTTPException

from shared.db.models import DataSource, KPI, Model, ModelVersion, ProjectConnection
from src.auth.middleware import CurrentEmbedUser, CurrentUser
import src.api.kpis as kpis_module
from src.api.kpis import (
    _ensure_kpi_model_scope,
    _kpi_binds_for_persona,
    _load_visible_kpi_or_404,
    router as kpi_router,
)
from src.api._scope import resolve_source_connection
from src.api.sources import _validate_source_connection
from src.api.targets import _validate_target_connection

# F-017-12: the KPI draft-visibility guard now resolves privilege via
# caller_has_role (a user_access_bindings lookup) — shim it to the token-role
# decision for these mocked-db guard tests; the real binding behaviour is
# covered by test_kpi_draft_visibility.
pytestmark = pytest.mark.usefixtures("kpi_effective_role")


class _DB:
    def __init__(self, *, model=None, conn=None, kpi=None, measures=None, version=None):
        self.model = model
        self.version = version
        self.conn = conn
        self.kpi = kpi
        self.measures = measures or []

    async def get(self, cls, key):
        if cls is Model:
            return self.model
        if cls is ModelVersion:
            return self.version
        if cls is ProjectConnection:
            return self.conn
        if cls is KPI:
            return self.kpi
        return None

    async def scalar(self, stmt):
        columns = getattr(stmt, "column_descriptions", ())
        if columns and columns[0].get("entity") is not None and columns[0]["expr"] is columns[0]["entity"]:
            return await scoped_scalar(self)(stmt)
        assert stmt.column_descriptions[0]["name"] == "require_persona"
        return self.model.require_persona

    async def execute(self, stmt):
        class _Result:
            def __init__(self, rows):
                self._rows = rows

            def scalars(self):
                return FakeScalarResult(self._rows)

            def all(self):
                return self._rows

        return _Result(self.measures)


def _model(project_id):
    return types.SimpleNamespace(id=uuid.uuid4(), project_id=project_id)


def _conn(project_id, connection_type="postgresql"):
    return types.SimpleNamespace(project_id=project_id, connection_type=connection_type)


def test_kpi_router_enforces_model_scope_for_all_routes():
    dependency_callables = {
        dependency.dependency for dependency in kpi_router.dependencies
    }

    assert _ensure_kpi_model_scope in dependency_callables


@pytest.mark.asyncio
async def test_kpi_persona_probe_checks_value_target_reference_and_composite_child(monkeypatch):
    """Owner's 14.4b decision replaces lineage comparisons with per-node binds.

    A target-only or child-only restricted field must withhold the whole KPI.
    """
    from unittest.mock import AsyncMock

    model = types.SimpleNamespace(id=uuid.uuid4(), slug="sales")
    persona_id = str(uuid.uuid4())
    def node(name, expression, **changes):
        fields = dict(
            id=uuid.uuid4(), name=name, expression=expression,
            target_expression=None, target_type="static", target_value=None,
            target_measure_id=None, target_period=None, trend_period="month",
            kpi_type=None, parent_kpi_id=None, business_definition=None,
            time_dimension_id=None, at_grain=None, non_additive_agg=None,
            carry_forward=False, inner_agg=None, inner_grain=None,
            outer_agg=None, calc_agg_mode="automatic",
        )
        fields.update(changes)
        return types.SimpleNamespace(**fields)

    child = node("Child", 'measure("HiddenChild")', parent_kpi_id=None)
    referenced = node("Ref", 'measure("HiddenRef")')
    parent = node(
        "Parent", 'measure("Visible") + kpi("Ref")',
        target_type="expression", target_expression='measure("HiddenTarget") + kpi("Ref")',
        kpi_type="composite",
    )
    child.parent_kpi_id = parent.id
    dimension_child = node(
        "DimChild", 'dimension("HiddenRegion") + measure("Visible")',
        parent_kpi_id=parent.id,
    )
    definitions = {item.id: item for item in (parent, child, referenced, dimension_child)}
    measures = [
        types.SimpleNamespace(id=uuid.uuid4(), name=name, default_agg="sum")
        for name in ("Visible", "HiddenChild", "HiddenRef", "HiddenTarget")
    ]
    monkeypatch.setattr(kpis_module, "_build_evaluation_context", AsyncMock(
        return_value=types.SimpleNamespace(calc_agg_mode="automatic"),
    ))
    monkeypatch.setattr(kpis_module, "_resolve_time_column", AsyncMock(return_value=None))
    seen = []
    denied = "HiddenRef"
    async def binds(**kwargs):
        seen.extend(kwargs["statements"])
        return [denied not in sql for sql in kwargs["statements"]]
    monkeypatch.setattr(kpis_module, "probe_binds_batch", binds)
    kpis_module._KPI_VISIBILITY_CACHE.clear()
    assert not await _kpi_binds_for_persona(
        parent, db=object(), model=model, persona_id=persona_id,
        bearer="token", policy_fingerprint="test", kpis_by_id=definitions, measures=measures,
    )
    assert any("HiddenTarget" in sql for sql in seen)
    assert any("HiddenRef" in sql for sql in seen)
    for denied in ("HiddenChild", "HiddenTarget", "HiddenRegion"):
        seen.clear()
        kpis_module._KPI_VISIBILITY_CACHE.clear()
        assert not await _kpi_binds_for_persona(
            parent, db=object(), model=model, persona_id=persona_id,
            bearer="token", policy_fingerprint="test", kpis_by_id=definitions, measures=measures,
        )
        assert any(denied in sql for sql in seen)
    # Bug-19712: any other KPI has its own value and ignores the KPIs beneath it.
    denied, parent.kpi_type = "HiddenChild", "simple_measure"
    kpis_module._KPI_VISIBILITY_CACHE.clear()
    assert await _kpi_binds_for_persona(
        parent, db=object(), model=model, persona_id=persona_id,
        bearer="token", policy_fingerprint="test", kpis_by_id=definitions, measures=measures,
    )
    denied, parent.kpi_type = "Unavailable", "composite"
    kpis_module._KPI_VISIBILITY_CACHE.clear()
    assert await _kpi_binds_for_persona(
        parent, db=object(), model=model, persona_id=persona_id,
        bearer="token", policy_fingerprint="test", kpis_by_id=definitions, measures=measures,
    )


@pytest.mark.asyncio
async def test_kpi_explain_failure_withholds(monkeypatch):
    """Owner's 14.4b decision makes router explain failure a 404 verdict."""
    from unittest.mock import AsyncMock
    kpi = types.SimpleNamespace(
        id=uuid.uuid4(), name="Revenue", expression='measure("Revenue")',
        target_expression=None, target_type="static", target_value=None,
        target_measure_id=None, target_period=None, trend_period="month",
        kpi_type=None, parent_kpi_id=None, business_definition=None,
        time_dimension_id=None, at_grain=None, non_additive_agg=None,
        carry_forward=False, inner_agg=None, inner_grain=None,
        outer_agg=None, calc_agg_mode="automatic",
    )
    model = types.SimpleNamespace(id=uuid.uuid4(), slug="sales")
    monkeypatch.setattr(kpis_module, "_build_evaluation_context", AsyncMock(
        return_value=types.SimpleNamespace(calc_agg_mode="automatic"),
    ))
    monkeypatch.setattr(kpis_module, "_resolve_time_column", AsyncMock(return_value=None))
    monkeypatch.setattr(kpis_module, "probe_binds_batch", AsyncMock(return_value=[False]))
    kpis_module._KPI_VISIBILITY_CACHE.clear()
    assert not await _kpi_binds_for_persona(
        kpi, db=object(), model=model, persona_id=str(uuid.uuid4()),
        bearer="token", policy_fingerprint="test", kpis_by_id={kpi.id: kpi}, measures=[
            types.SimpleNamespace(id=uuid.uuid4(), name="Revenue", default_agg="sum")
        ],
    )
    kpi.kpi_type = "composite"
    kpis_module._KPI_VISIBILITY_CACHE.clear()
    monkeypatch.setattr(kpis_module, "probe_binds_batch", AsyncMock(return_value=[True]))
    assert not await _kpi_binds_for_persona(
        kpi, db=object(), model=model, persona_id=str(uuid.uuid4()),
        bearer="token", policy_fingerprint="test", kpis_by_id={kpi.id: kpi}, measures=[],
    )
    # Bug-19712: the author of an unfinished composite still sees it.
    assert await _kpi_binds_for_persona(
        kpi, db=object(), model=model, persona_id=str(uuid.uuid4()), draft_preview=True,
        bearer="token", policy_fingerprint="test", kpis_by_id={kpi.id: kpi}, measures=[],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("parent_type, withheld", [("composite", True), ("simple_measure", False)])
async def test_missing_deployed_composite_child_withholds_parent(monkeypatch, parent_type, withheld):
    """A composite cannot publish a partial score; another KPI has a value of its own."""
    from unittest.mock import AsyncMock

    model = types.SimpleNamespace(id=uuid.uuid4(), deployed_version_id=uuid.uuid4())
    parent = types.SimpleNamespace(
        id=uuid.uuid4(), parent_kpi_id=None, is_deployed=True, kpi_type=parent_type,
    )
    present = types.SimpleNamespace(id=uuid.uuid4(), parent_kpi_id=parent.id, is_deployed=True)
    missing = types.SimpleNamespace(id=uuid.uuid4(), parent_kpi_id=parent.id, is_deployed=True)
    version = types.SimpleNamespace(
        id=model.deployed_version_id, model_id=model.id,
        snapshot_json={"measures": [], "kpis": [
            {"id": str(row.id), "parent_kpi_id": str(row.parent_kpi_id) if row.parent_kpi_id else None}
            for row in (parent, present, missing)
        ]},
    )
    db = _DB(model=model, measures=[parent, present, missing], version=version)
    monkeypatch.setattr(kpis_module, "resolve_served_kpis", AsyncMock(return_value=(
        [types.SimpleNamespace(kpi=parent), types.SimpleNamespace(kpi=present)],
        [missing],
    )))
    monkeypatch.setattr(kpis_module, "_kpi_served_rows", AsyncMock(return_value=None))
    monkeypatch.setattr(kpis_module, "_kpi_measure_rows", AsyncMock(return_value=[]))
    definitions, _, _ = await kpis_module._kpi_visibility_rows(db, model)
    assert (parent.id not in definitions) is withheld
    assert present.id in definitions


@pytest.mark.asyncio
async def test_legacy_kpi_value_and_goal_use_persona_bind(monkeypatch):
    """Owner's 14.4b verdict preserves supported XMLA legacy measure KPIs.

    Their value and goal are measure IDs rather than v2 expression text, so
    each addressable member needs the same router bind proof.
    """
    from unittest.mock import AsyncMock

    value = types.SimpleNamespace(id=uuid.uuid4(), name="Revenue", default_agg="sum")
    goal = types.SimpleNamespace(id=uuid.uuid4(), name="Budget", default_agg="sum")
    kpi = types.SimpleNamespace(
        id=uuid.uuid4(), name="Legacy", expression=None,
        value_measure_id=value.id, goal_measure_id=goal.id,
        target_expression=None, target_type=None, target_measure_id=None,
        kpi_type=None, parent_kpi_id=None, business_definition=None,
        time_dimension_id=None, at_grain=None, non_additive_agg=None,
        carry_forward=False, inner_agg=None, inner_grain=None, outer_agg=None,
        calc_agg_mode="automatic",
    )
    model = types.SimpleNamespace(id=uuid.uuid4(), slug="sales")
    monkeypatch.setattr(kpis_module, "_build_evaluation_context", AsyncMock(
        return_value=types.SimpleNamespace(calc_agg_mode="automatic"),
    ))
    monkeypatch.setattr(kpis_module, "_resolve_time_column", AsyncMock(return_value=None))
    seen = []
    denied = None
    async def binds(**kwargs):
        seen.extend(kwargs["statements"])
        return [denied is None or denied not in sql for sql in kwargs["statements"]]
    monkeypatch.setattr(kpis_module, "probe_binds_batch", binds)
    for denied, expected in ((None, True), ("Revenue", False), ("Budget", False)):
        seen.clear()
        kpis_module._KPI_VISIBILITY_CACHE.clear()
        assert await _kpi_binds_for_persona(
            kpi, db=object(), model=model, persona_id=str(uuid.uuid4()),
            bearer="token", policy_fingerprint="test", kpis_by_id={kpi.id: kpi},
            measures=[value, goal],
        ) is expected
        if denied:
            assert any(denied in sql for sql in seen)
        else:
            assert len(seen) == 2


@pytest.mark.asyncio
async def test_named_set_persona_rejects_hidden_dimension_via_dimensions_field():
    """Bug-6329 model-side, re-expressed for Bug-9877.

    The persisted ``dimensions`` field is still authoritative lineage, but it
    is now FOLDED INTO the model query the persona gate judges rather than
    checked by a private name comparison. A set naming a dimension outside the
    persona surface is refused by that bind, so this asserts the dimension
    reaches the probe and that the probe's answer is the verdict.
    """
    from src.api.named_set_visibility import (
        ModelSurface,
        build_probe_for_named_set,
        named_set_binds_for_persona,
    )
    import src.api.named_set_visibility as nsv

    model_id = uuid.uuid4()
    surface = ModelSurface(
        dimensions={"visible_dim": "visible_dim", "hidden_dim": "hidden_dim"},
        measures={},
    )
    ns = types.SimpleNamespace(
        id=uuid.uuid4(),
        expression=None,
        dimensions="hidden_dim",
        builder_definition=None,
    )
    probe = build_probe_for_named_set(ns, surface, "modelx")
    assert probe is not None and "hidden_dim" in probe

    _original = nsv.probe_binds

    async def _refuse(*, model_id, sql, persona_id, bearer, timeout_s=15.0):
        return False

    nsv.probe_binds = _refuse
    try:
        assert not await named_set_binds_for_persona(
            ns, model_id=model_id, model_slug="modelx", surface=surface,
            persona=types.SimpleNamespace(id=uuid.uuid4()), bearer="t",
        )
    finally:
        nsv.probe_binds = _original


@pytest.mark.asyncio
async def test_named_set_persona_allows_when_dimension_visible():
    """Bug-6329 model-side, re-expressed for Bug-9877: a set whose references
    are all inside the persona surface binds, and is therefore served."""
    from src.api.named_set_visibility import (
        ModelSurface,
        named_set_binds_for_persona,
    )
    import src.api.named_set_visibility as nsv

    surface = ModelSurface(
        dimensions={"visible_dim": "visible_dim"}, measures={},
    )
    ns = types.SimpleNamespace(
        id=uuid.uuid4(),
        expression=None,
        dimensions="visible_dim",
        builder_definition=None,
    )
    _original = nsv.probe_binds

    async def _allow(*, model_id, sql, persona_id, bearer, timeout_s=15.0):
        assert "visible_dim" in sql
        return True

    nsv.probe_binds = _allow
    try:
        assert await named_set_binds_for_persona(
            ns, model_id=uuid.uuid4(), model_slug="modelx", surface=surface,
            persona=types.SimpleNamespace(id=uuid.uuid4()), bearer="t",
        )
    finally:
        nsv.probe_binds = _original


@pytest.mark.asyncio
async def test_source_connection_must_belong_to_url_project():
    project_id = uuid.uuid4()
    other_project_id = uuid.uuid4()
    db = _DB(conn=_conn(other_project_id))

    with pytest.raises(HTTPException) as exc:
        await _validate_source_connection(db, project_id, uuid.uuid4())

    assert exc.value.status_code == 422
    assert "existing connection" in exc.value.detail
    assert "different project" not in exc.value.detail


@pytest.mark.asyncio
async def test_target_validation_rejects_model_outside_url_project():
    project_id = uuid.uuid4()
    other_project_id = uuid.uuid4()
    model = _model(other_project_id)
    db = _DB(model=model, conn=_conn(other_project_id))

    with pytest.raises(HTTPException) as exc:
        await _validate_target_connection(
            db, project_id, model.id, uuid.uuid4()
        )

    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_visible_kpi_guard_hides_draft_from_regular_viewer():
    project_id = uuid.uuid4()
    model_id = uuid.uuid4()
    model = types.SimpleNamespace(id=model_id, project_id=project_id, require_persona=False)
    kpi = types.SimpleNamespace(
        id=uuid.uuid4(),
        model_id=model_id,
        certification_status="draft",
        expression="revenue",
    )
    db = _DB(model=model, kpi=kpi)
    user = CurrentUser(
        user_id="viewer@example.com",
        tenant_id="tenant-1",
        email="viewer@example.com",
        role="member",
    )

    with pytest.raises(HTTPException) as exc:
        await _load_visible_kpi_or_404(
            db,
            project_id=project_id,
            model_id=model_id,
            kpi_id=kpi.id,
            current_user=user,
        )

    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_visible_kpi_guard_rejects_model_outside_url_project():
    project_id = uuid.uuid4()
    other_project_id = uuid.uuid4()
    model_id = uuid.uuid4()
    model = types.SimpleNamespace(id=model_id, project_id=other_project_id)
    kpi = types.SimpleNamespace(
        id=uuid.uuid4(),
        model_id=model_id,
        certification_status="deployed",
        expression="revenue",
    )
    db = _DB(model=model, kpi=kpi)
    user = CurrentUser(
        user_id="viewer@example.com",
        tenant_id="tenant-1",
        email="viewer@example.com",
        role="member",
    )

    with pytest.raises(HTTPException) as exc:
        await _load_visible_kpi_or_404(
            db,
            project_id=project_id,
            model_id=model_id,
            kpi_id=kpi.id,
            current_user=user,
        )

    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_kpi_router_scope_dependency_rejects_embed_outside_project(monkeypatch):
    project_id = uuid.uuid4()
    other_project_id = uuid.uuid4()
    model_id = uuid.uuid4()
    model = types.SimpleNamespace(id=model_id, project_id=project_id)
    db = _DB(model=model)
    user = CurrentEmbedUser(
        user_id="embed@example.com",
        tenant_id="tenant-1",
        email="embed@example.com",
        project_ids=[str(other_project_id)],
        model_ids=None,
    )

    async def _tenant_db(_tenant_id):
        yield db

    monkeypatch.setattr(kpis_module, "get_tenant_db", _tenant_db)

    with pytest.raises(HTTPException) as exc:
        await _ensure_kpi_model_scope(project_id, model_id, user)

    assert exc.value.status_code == 403
    assert "Project not in embed token scope" in exc.value.detail


# ---------------------------------------------------------------------------
# Bug-5325: read-time DataSource.project_connection_id defense
# ---------------------------------------------------------------------------


def _source(model_id, connection_id):
    return types.SimpleNamespace(
        id=uuid.uuid4(),
        model_id=model_id,
        project_connection_id=connection_id,
    )


@pytest.mark.asyncio
async def test_resolve_source_connection_rejects_cross_project_row():
    """A legacy/imported source whose connection belongs to a DIFFERENT
    project must be rejected at read time (fail-closed), not silently used."""
    owning_project = uuid.uuid4()
    other_project = uuid.uuid4()
    connection_id = uuid.uuid4()
    source = _source(uuid.uuid4(), connection_id)
    db = _DB(conn=_conn(other_project))

    with pytest.raises(HTTPException) as exc:
        await resolve_source_connection(
            db, source, expected_project_id=owning_project
        )

    assert (exc.value.status_code, exc.value.detail) == (404, "Connection not found in this project.")


@pytest.mark.asyncio
async def test_resolve_source_connection_allows_matching_project_row():
    """A well-formed source whose connection belongs to the SAME project
    resolves to that connection."""
    owning_project = uuid.uuid4()
    connection_id = uuid.uuid4()
    conn = _conn(owning_project)
    source = _source(uuid.uuid4(), connection_id)
    db = _DB(conn=conn)

    result = await resolve_source_connection(
        db, source, expected_project_id=owning_project
    )

    assert result is conn


@pytest.mark.asyncio
async def test_resolve_source_connection_missing_connection_is_404():
    """A dangling project_connection_id (row deleted) is rejected, not used."""
    owning_project = uuid.uuid4()
    source = _source(uuid.uuid4(), uuid.uuid4())
    db = _DB(conn=None)

    with pytest.raises(HTTPException) as exc:
        await resolve_source_connection(
            db, source, expected_project_id=owning_project
        )

    assert exc.value.status_code == 404
