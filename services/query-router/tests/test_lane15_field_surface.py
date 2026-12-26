"""Lane 15: one governed star explain owns the persona catalogue identities."""

from collections import OrderedDict
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from src.api import routes
from src.ir.logical_query import BoundQuery, LogicalQuery, UnsupportedComposedQueryError
from src.security.persona_gate import _apply_column_security, enforce_persona
from test_persona_gate import _persona
from label_ids import orm_row
from test_binder_hidden_select import hidden_hierarchy_db  # noqa: F401 (real metadata fixture)

import shared.auth.middleware as qr_middleware
import src.api.query_explain as qr_query_explain
import src.api.query_trace as qr_query_trace
import src.security.persona_gate as qr_persona_gate



def _make_bq(
    measures: list,
    dimensions: list,
    *,
    has_complex_sql: bool = False,
    select_star: bool = False,
    allowed_physical_columns: set[str] | None = None,
    filters: list | None = None,
    dimensions_by_name: dict | None = None,
    order_by: list | None = None,
    has_unresolvable_order: bool = False,
    has_unresolvable_where: bool = False,
    raw_query: str = "SELECT ...",
    bound_derived_expressions: list | None = None,
) -> BoundQuery:
    filters = filters or []
    lq = LogicalQuery(
        model_id="model-1",
        protocol="jdbc",
        raw_query=raw_query,
        requested_measures=[m.name for m in measures],
        requested_dimensions=[d.name for d in dimensions],
        filters=list(filters),
        grain=[d.name for d in dimensions],
        order_by=list(order_by or []),
        limit=None,
        offset=None,
        query_fingerprint="abc",
        has_complex_sql=has_complex_sql,
        has_unresolvable_order=has_unresolvable_order,
        has_unresolvable_where=has_unresolvable_where,
        select_star=select_star,
    )
    model = SimpleNamespace(id="model-1", slug="test")
    return BoundQuery(
        logical_query=lq,
        model=model,
        resolved_measures=measures,
        resolved_dimensions=dimensions,
        resolved_filters=list(filters),
        resolved_dimensions_by_name=dimensions_by_name or {},
        allowed_physical_columns=allowed_physical_columns or set(),
        bound_derived_expressions=list(bound_derived_expressions or []),
    )


def _scalar_result(items: list) -> MagicMock:
    result = MagicMock()
    result.scalars.return_value.all.return_value = items
    return result


@pytest.mark.asyncio
@pytest.mark.parametrize("capabilities", [["explore"], ["chat", "query"]])
async def test_embed_field_catalogue_serves_only_glossary_bound_to_its_surface(monkeypatch, capabilities):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from shared.auth.middleware import CurrentEmbedUser, get_current_user
    from src.api.query_contracts import FieldTargetAvailability

    app = FastAPI()
    app.include_router(routes.router)
    model_id, version_id, visible_id, restricted_id = map(str, (uuid4(), uuid4(), uuid4(), uuid4()))
    user = CurrentEmbedUser("embed:reader", "tenant", "reader@example.test",
                            model_ids=[model_id], capabilities=capabilities)
    app.dependency_overrides[get_current_user] = lambda: user

    snapshot = {
        "dimensions": [{"id": visible_id}, {"id": restricted_id}],
        "glossary_entries": [{
            "status": "approved", "definition": "Mixed dimension definition",
            "attachments": [{"target_type": "dimension", "target_id": target}
                            for target in (visible_id, restricted_id)],
        }],
    }
    model = SimpleNamespace(id=model_id, deployed_version_id=version_id)
    db = AsyncMock()
    monkeypatch.setattr(
        "src.semantic.snapshot_resolver.resolve_deployed_shape",
        AsyncMock(return_value=SimpleNamespace(glossary_metadata=snapshot)),
    )

    async def tenant_db(_tenant):
        yield db

    monkeypatch.setattr("shared.db.session.get_tenant_db", tenant_db)
    monkeypatch.setattr("shared.auth.project_access.load_authorized_model", AsyncMock(return_value=model))
    monkeypatch.setattr(qr_persona_gate, "resolve_execution_persona", AsyncMock(return_value=None))
    targets = [FieldTargetAvailability(kind="dimension", id=target, status="available")
               for target in (visible_id, restricted_id)]

    async def bound_surface(*args, **kwargs):
        available = [target.id for target in targets if target.status == "available"]
        return routes.FieldSurface(dimensions=available, measures=[], hierarchies=[],
                                   targets=targets, deployed_version_id=version_id), False

    monkeypatch.setattr("src.api.field_surface.persona_field_surface", bound_surface)
    url = f"/models/{model_id}/field-surface"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://router") as client:
        params = {"include_glossary_descriptions": "true"}
        response = await client.get(url, params=params)
        assert response.status_code == 200, response.text
        assert response.json()["glossary_descriptions"]["dimensions"][visible_id] == "Mixed dimension definition"

        targets[1].status = "unavailable"
        response = await client.get(url, params=params)
        assert response.status_code == 200, response.text
        assert response.json()["dimensions"] == [visible_id]
        assert response.json()["glossary_descriptions"]["dimensions"] == {}

        if capabilities == ["explore"]:
            response = await client.post("/execute", json={"model_id": model_id, "raw_query": "SELECT 1"})
            assert response.status_code == 403

        user.capabilities = ["query"]
        response = await client.get(url, params=params)
        assert response.status_code == 403
        response = await client.get(url)
        assert response.status_code == 200
        assert not response.json()["glossary_descriptions"]


@pytest.mark.asyncio
async def test_surface_uses_existing_allow_list_and_cls_star_gates():
    """A CLS persona and allow-list persona expose only bound identities."""
    restricted_id = uuid4()
    keep = SimpleNamespace(
        id=uuid4(), name="city", source_column_id=uuid4(),
        hierarchy_level_id=None,
    )
    cls_hidden = SimpleNamespace(
        id=uuid4(), name="email", source_column_id=restricted_id,
        hierarchy_level_id=None,
    )
    allow_hidden = SimpleNamespace(
        id=uuid4(), name="internal_code", source_column_id=uuid4(),
        hierarchy_level_id=None,
    )
    bound = _make_bq(
        [], [keep, cls_hidden, allow_hidden], select_star=True,
        allowed_physical_columns={"city", "email", "internal_code"},
    )
    bound.deployed_shape = SimpleNamespace(hierarchy_rows=[])
    enforce_persona(_persona(dimension_ids=[str(keep.id), str(cls_hidden.id)]), bound)
    assert {d.name for d in bound.resolved_dimensions} == {"city", "email"}

    db = AsyncMock()
    db.execute = AsyncMock(return_value=_scalar_result([restricted_id]))
    await _apply_column_security(bound, SimpleNamespace(id=uuid4()), db)
    assert routes._field_surface_from_bound(bound).dimensions == [str(keep.id)]


@pytest.mark.asyncio
async def test_catalogue_cache_uses_policy_and_calls_one_governed_explain(monkeypatch):
    routes._field_surface_cache.clear()
    model = SimpleNamespace(id="model", slug="modely", deployed_version_id="v1")
    persona = SimpleNamespace(
        id="persona", included_measure_ids=["m1"], included_dimension_ids=[],
        included_hierarchy_ids=[], default_filters={}, bypass_row_security=False,
    )
    user = SimpleNamespace(tenant_id="tenant", email="user@example.test", role="viewer")
    principal = routes.Principal(user_identity="user@example.test")
    monkeypatch.setattr(qr_middleware, "enforce_model_scope", lambda *_: None)
    monkeypatch.setattr(routes.Principal, "from_current_user", lambda *_: principal)

    async def tenant_db(_tenant):
        yield object()

    monkeypatch.setattr('shared.db.session.get_tenant_db', tenant_db)
    authorized_model = AsyncMock(return_value=model)
    monkeypatch.setattr('shared.auth.project_access.load_authorized_model', authorized_model)
    resolve_persona = AsyncMock(return_value=persona)
    monkeypatch.setattr(qr_persona_gate, "resolve_execution_persona", resolve_persona)
    monkeypatch.setattr("src.routing.router._persona_restricted_column_ids", AsyncMock(return_value=frozenset({"col1"})))
    monkeypatch.setattr("src.security.compile_row_security", AsyncMock(return_value=SimpleNamespace(policy_hash="rls1", mapping_source_ids=())))
    monkeypatch.setattr("src.api.field_surface_key._row_security_state", AsyncMock(return_value=[]))
    monkeypatch.setattr("src.semantic.snapshot_resolver.resolve_deployed_shape", AsyncMock(return_value=SimpleNamespace(measures=[], dimensions=[])))
    explained = AsyncMock(return_value=SimpleNamespace(field_surface=routes.FieldSurface(
        measures=["m1"], dimensions=["d1"], hierarchies=[],
    )))
    monkeypatch.setattr(qr_query_explain, "_handle_explain", explained)

    first = await routes.model_field_surface("model", persona_id="persona", current_user=user)
    second = await routes.model_field_surface("model", persona_id="persona", current_user=user)
    assert first == second
    assert explained.await_count == 1
    assert authorized_model.await_count == 2
    assert resolve_persona.await_count == 2
    body = explained.await_args.args[0]
    assert body.raw_query == 'SELECT * FROM "modely" LIMIT 0'
    assert body.persona_id == "persona"
    assert body.force_route == "source"
    assert explained.await_args.kwargs["include_trace"] is False
    assert body.include_hidden is False

    persona.included_measure_ids.append("m2")
    # An edit is observed on the next request with the same identity/deployment.
    await routes.model_field_surface("model", persona_id="persona", current_user=user)
    assert explained.await_count == 2
    model.deployed_version_id = "v2"
    await routes.model_field_surface("model", persona_id="persona", current_user=user)
    assert explained.await_count == 3
    # Lane 15.3: the agent asks without an include_hidden flag. A Technical
    # persona still gets its own hidden surface from the router owner.
    # Constitution 1.8: only the built-in Technical persona; another persona
    # set to include hidden columns does not get them: its policy is
    # unchanged, so the cached visible-only surface answers.
    persona.includes_hidden_columns = True
    persona.slug = "technical"
    await routes.model_field_surface("model", persona_id="persona", current_user=user)
    assert explained.await_count == 3
    persona.is_builtin_technical = True
    await routes.model_field_surface("model", persona_id="persona", current_user=user)
    assert explained.await_count == 4
    assert explained.await_args.args[0].include_hidden is True
    # Automatic selection without a Technical persona uses the visible surface.
    resolve_persona.return_value = None
    await routes.model_field_surface("model", current_user=user)
    assert explained.await_count == 5
    assert explained.await_args.args[0].include_hidden is False
    routes._field_surface_cache.clear()


@pytest.mark.asyncio
async def test_catalogue_policy_edits_revalidate_each_replica_without_expiring_proofs(monkeypatch):
    """Bug10573: a warm catalogue never substitutes for a current policy read."""
    model = SimpleNamespace(id="model", slug="modely", deployed_version_id="v1")
    persona = SimpleNamespace(id="persona", included_measure_ids=["m1", "m2"],
        included_dimension_ids=[], included_hierarchy_ids=[], default_filters={},
        bypass_row_security=False)
    user = SimpleNamespace(tenant_id="tenant", email="user@example.test", role="viewer")
    principal = routes.Principal(user_identity=user.email)
    async def tenant_db(_tenant):
        yield object()
    monkeypatch.setattr('shared.db.session.get_tenant_db', tenant_db)
    monkeypatch.setattr(qr_middleware, "enforce_model_scope", lambda *_: None)
    monkeypatch.setattr(routes.Principal, "from_current_user", lambda *_: principal)
    monkeypatch.setattr('shared.auth.project_access.load_authorized_model', AsyncMock(return_value=model))
    authority = AsyncMock(return_value=persona)
    monkeypatch.setattr(qr_persona_gate, "resolve_execution_persona", authority)
    cls = AsyncMock(return_value=frozenset())
    monkeypatch.setattr("src.routing.router._persona_restricted_column_ids", cls)
    monkeypatch.setattr("src.security.compile_row_security", AsyncMock(return_value=None))
    monkeypatch.setattr("src.api.field_surface_key._row_security_state", AsyncMock(return_value=[]))
    monkeypatch.setattr("src.semantic.snapshot_resolver.resolve_deployed_shape", AsyncMock(return_value=SimpleNamespace(measures=[], dimensions=[])))
    async def proof(*_args, **_kwargs):
        return SimpleNamespace(field_surface=routes.FieldSurface(
            measures=list(persona.included_measure_ids), dimensions=[], hierarchies=[],
            measure_names=list(persona.included_measure_ids)))
    expensive = AsyncMock(side_effect=proof)
    monkeypatch.setattr(qr_query_explain, "_handle_explain", expensive)
    replicas = [OrderedDict(), OrderedDict()]
    async def ask(cache):
        monkeypatch.setattr('src.api.field_surface._field_surface_cache', cache)
        return await routes.model_field_surface("model", persona_id="persona", current_user=user)
    for cache in replicas:
        assert (await ask(cache)).measures == ["m1", "m2"]
        assert (await ask(cache)).measures == ["m1", "m2"]
    assert expensive.await_count == 2
    persona.included_measure_ids = ["m1"]
    for cache in replicas:
        assert (await ask(cache)).measures == ["m1"]
        assert (await ask(cache)).measures == ["m1"]
    assert expensive.await_count == 4
    # Unknown live policy is an unavailable request, even with a warm proof.
    cls.side_effect = TimeoutError("policy store unavailable")
    for cache in replicas:
        with pytest.raises(TimeoutError, match="policy store unavailable"):
            await ask(cache)
    assert expensive.await_count == 4
    assert authority.await_count == 10


def test_model_persona_parameter_parses_per_model_choices():
    """Bug-10452: field-surface discovery takes '<model_id>:<persona_id>' pairs."""
    import pytest
    from fastapi import HTTPException

    from src.api.routes import _parse_model_personas

    assert _parse_model_personas(["ABC:p1", "def:p2"]) == {"abc": "p1", "def": "p2"}
    assert _parse_model_personas([]) == {}
    with pytest.raises(HTTPException) as bad:
        _parse_model_personas(["no-separator"])
    assert bad.value.status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize("grant", ["viewer", "model_viewer", "modeler", "scoped-viewer"])
async def test_target_availability_discloses_excluded_targets_only_to_modelers(monkeypatch, grant):
    from shared.auth.middleware import CurrentUser, CurrentEmbedUser
    from shared.auth.project_access import load_authorized_model
    model_id, project_id = uuid4(), uuid4()
    model = SimpleNamespace(id=model_id, project_id=project_id,
                            deployed_version_id=uuid4(), deploy_epoch=1)
    visible, withheld = str(uuid4()), str(uuid4())
    table_id = str(uuid4())
    shape = SimpleNamespace(
        measures=[],
        columns_by_id={
            identity: {"id": identity, "model_table_id": table_id}
            for identity in (visible, withheld)
        },
        tables_by_id={table_id: {"id": table_id}},
    )
    surface = routes.FieldSurface(measures=[], dimensions=[], hierarchies=[], columns=[visible])
    class MetadataDB:
        async def get(self, entity, key):
            return model if key == model_id else None
        async def execute(self, _statement):
            binding = SimpleNamespace(project_id=project_id, model_id=model_id, role=grant)
            return SimpleNamespace(scalar_one_or_none=lambda: binding)
    async def db(_tenant):
        yield MetadataDB()
    monkeypatch.setattr('shared.db.session.get_tenant_db', db)
    monkeypatch.setattr('shared.auth.project_access.load_authorized_model', load_authorized_model)
    monkeypatch.setattr(qr_persona_gate, "resolve_execution_persona", AsyncMock(return_value=None))
    from src.api import field_surface

    monkeypatch.setattr(field_surface, "_field_surface_key", AsyncMock(return_value=(("key", str(model_id)), shape)))
    monkeypatch.setattr(field_surface, "_native_field_surface", AsyncMock(return_value=surface))
    user = (CurrentEmbedUser("user", "tenant", "user@example.test",
            model_ids=[str(model_id)], project_ids=[str(project_id)], capabilities=["query"])
            if grant == "scoped-viewer" else CurrentUser("user", "tenant", "user@example.test"))
    inspected = await routes.model_field_surface(str(model_id), current_user=user, include_target_availability=True)
    targets = {(row.kind, row.id): row.status for row in inspected.targets}
    assert targets["column", visible] == "available"
    if grant == "modeler":
        assert targets["column", withheld] != "available"
        assert targets["table", table_id] == "partial"
    else:
        assert targets == {("column", visible): "available", ("table", table_id): "available"}
        del shape.columns_by_id[withheld]
        absent = await routes.model_field_surface(str(model_id), current_user=user, include_target_availability=True)
        assert absent == inspected
    ordinary = await routes.model_field_surface(str(model_id), current_user=user)
    assert ordinary.targets == []


@pytest.mark.asyncio
@pytest.mark.parametrize("grant", ["missing-binding", "foreign-scope", "query-only-service"])
async def test_private_target_reader_refuses_missing_metadata_entitlement(monkeypatch, grant):
    from shared.auth.middleware import CurrentUser, CurrentEmbedUser, CurrentServiceUser
    from shared.auth.project_access import load_authorized_model
    model_id, project_id = uuid4(), uuid4()
    model = SimpleNamespace(id=model_id, project_id=project_id, deployed_version_id=uuid4())
    class MetadataDB:
        async def get(self, entity, key):
            return model if key == model_id else None
        async def execute(self, _statement):
            return SimpleNamespace(scalar_one_or_none=lambda: None)
    async def db(_tenant):
        yield MetadataDB()
    monkeypatch.setattr('shared.db.session.get_tenant_db', db)
    monkeypatch.setattr('shared.auth.project_access.load_authorized_model', load_authorized_model)
    owner = AsyncMock()
    monkeypatch.setattr('src.api.field_surface.persona_field_surface', owner)
    if grant == "foreign-scope":
        user = CurrentEmbedUser("user", "tenant", "user@example.test",
                                model_ids=[str(model_id)], project_ids=[str(uuid4())], capabilities=["query"])
    elif grant == "query-only-service":
        user = CurrentServiceUser(principal="refresh", tenant_id="tenant", role="viewer", scopes=["pocket:refresh"])
    else:
        user = CurrentUser("user", "tenant", "user@example.test")
    with pytest.raises(HTTPException) as denied:
        await routes.model_field_surface(str(model_id), current_user=user, include_target_availability=True)
    assert denied.value.status_code == 403
    owner.assert_not_awaited()


def _cls_closure_star():
    """Bug-10501: the persona field surface over a star with every transitive
    CLS channel the deleted gateway catalogue tests covered (F-008-04)."""
    from uuid import uuid4 as _id

    restricted_col = _id()
    base = SimpleNamespace(
        id=_id(), name="salary", source_column_id=restricted_col, measure_type="standard",
        variant_of_measure_id=None, user_defined_attribute_id=None, expression=None,
    )
    head = SimpleNamespace(
        id=_id(), name="headcount", source_column_id=_id(), measure_type="standard",
        variant_of_measure_id=None, user_defined_attribute_id=None, expression=None,
    )
    calc = SimpleNamespace(
        id=_id(), name="salary_per_head", source_column_id=None, measure_type="calculated",
        expression='measure("salary") / measure("headcount")',
        variant_of_measure_id=None, user_defined_attribute_id=None,
    )
    variant = SimpleNamespace(
        id=_id(), name="salary_ytd", source_column_id=None, measure_type="standard",
        variant_of_measure_id=base.id, user_defined_attribute_id=None, expression=None,
    )
    uda_id = _id()
    band = SimpleNamespace(
        id=_id(), name="salary_band", source_column_id=None,
        user_defined_attribute_id=uda_id, hierarchy_level_id=None,
    )
    region = SimpleNamespace(
        id=_id(), name="region", source_column_id=_id(), hierarchy_level_id=None,
    )
    bound = _make_bq(
        [base, head, calc, variant], [band, region], select_star=True,
        allowed_physical_columns={"salary", "headcount", "region"},
    )
    return bound, restricted_col, uda_id, (base, head, calc, variant, band, region)


@pytest.mark.asyncio
async def test_field_surface_hides_every_transitive_cls_channel():
    bound, restricted_col, uda_id, objs = _cls_closure_star()
    base, head, calc, variant, _, region = objs
    bound.deployed_shape = SimpleNamespace(
        measures=[base, head, calc, variant],
        hierarchy_rows=[],
        user_defined_attribute_rows=[{"id": uda_id}],
        uda_column_ref_rows=[{"attribute_id": uda_id, "column_id": restricted_col}],
    )
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_scalar_result([restricted_col]))
    await _apply_column_security(bound, SimpleNamespace(id=uuid4()), db)
    surface = routes._field_surface_from_bound(bound)
    assert surface.measures == [str(head.id)]
    assert surface.dimensions == [str(region.id)]


def test_calculated_measure_computes_over_scoped_columns_not_allow_lists():
    """Bug-13074: the scoped model is SELECT <columns CLS leaves> FROM <model>.
    A calculated measure over a withheld column does not exist in it, through
    a further calculation and a time variant; leaving an input measure off an
    allow-list removes no column, so the calculation still computes."""
    from shared.security.restricted_column_closure import ScopedColumns

    _, restricted_col, _, objs = _cls_closure_star()
    base, head, calc, variant, _, _ = objs
    nested = SimpleNamespace(
        id=uuid4(), name="per_head_pct", measure_type="calculated",
        expression='measure("salary_per_head") * 100', source_column_id=None,
        variant_of_measure_id=None,
    )
    over_variant = SimpleNamespace(
        id=uuid4(), name="ytd_per_head", measure_type="calculated",
        expression='measure("salary_ytd") / measure("headcount")', source_column_id=None,
        variant_of_measure_id=None,
    )
    calc_variant = SimpleNamespace(
        id=uuid4(), name="salary_per_head_ytd", measure_type="standard",
        expression=None, source_column_id=None, variant_of_measure_id=calc.id,
    )
    model = [base, head, calc, variant, nested, over_variant, calc_variant]
    cls = ScopedColumns([restricted_col], model, calculated_field_columns={}, columns=())
    assert not cls.allows(calc_variant)
    assert cls.allows(head)
    assert not cls.allows(calc)
    assert not cls.allows(nested)
    assert not cls.allows(over_variant)
    # No column withheld: every calculation computes, whatever the allow-list.
    for withheld in ([], [uuid4()]):
        assert ScopedColumns(withheld, model, calculated_field_columns={}, columns=()).allows(calc)


@pytest.mark.asyncio
async def test_field_surface_without_cls_restrictions_keeps_every_field():
    bound, _restricted, _uda, objs = _cls_closure_star()
    base, head, calc, variant, band, region = objs
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[_scalar_result([])])  # no persona tags
    await _apply_column_security(bound, SimpleNamespace(id=uuid4()), db)
    # Set after the gate so its closure reads the live lookups mocked above.
    bound.deployed_shape = SimpleNamespace(hierarchy_rows=[])
    surface = routes._field_surface_from_bound(bound)
    assert surface.measures == [str(m.id) for m in (base, head, calc, variant)]
    assert surface.dimensions == [str(d.id) for d in (band, region)]


@pytest.mark.asyncio
@pytest.mark.parametrize("kept_first", [True, False])
async def test_scoped_targets_come_from_real_persona_binds_not_duplicate_captions(monkeypatch, kept_first):
    """IO/routing is isolated; the actual persona binder and selector decide."""
    from unittest.mock import patch
    from src.ir.logical_query import RouteDecision
    from shared.db.models import Model
    from test_phase3_fact_group_selection import _actual_binder_governed_shape, _group, _id
    shape, group = _actual_binder_governed_shape()
    fact, shared, alias = list(shape.tables_by_id)
    shape.tables_by_id[alias].pop("alias_of_table_id")
    excluded_col, secret_col, raw_col, uda = _id(), _id(), _id(), _id()
    shape.columns_by_id[excluded_col] = {"id": excluded_col, "model_table_id": alias, "column_name": "sales"}
    shape.columns_by_id[secret_col] = {"id": secret_col, "model_table_id": fact, "column_name": "secret"}
    shape.columns_by_id[raw_col] = {"id": raw_col, "model_table_id": shared, "column_name": "year"}
    kept = shape.measures[0]
    kept.default_agg = "sum"
    kept.display_name = "Same Caption"
    excluded = SimpleNamespace(id=_id(), name="expenses", display_name="Same Caption",
                               source_column_id=excluded_col, measure_type="standard", default_agg="sum")
    secret = SimpleNamespace(id=_id(), name="secret", source_column_id=secret_col,
                             measure_type="standard", default_agg="sum")
    uda_field = SimpleNamespace(id=_id(), name="band", source_column_id=None,
                               user_defined_attribute_id=uda, data_type="TEXT")
    shape.measures.extend([excluded, secret])
    if not kept_first:
        shape.measures = [excluded, secret, kept]
    shape.dimensions.append(uda_field)
    shape.user_defined_attribute_rows = [{"id": uda, "table_id": fact, "name": "band", "expression": "1", "output_data_type": "TEXT"}]
    shape.fact_groups[1] = _group(shape.fact_groups[1]["id"], alias, shared)
    for index, row in enumerate(shape.fact_groups):
        row["name"] = f"Group {index}"
    model = SimpleNamespace(id=uuid4(), slug="sales", display_name="Sales",
                            deployed_version_id=uuid4(), deploy_epoch=1)
    persona = SimpleNamespace(id=uuid4(), model_id=model.id, name="Sales", default_filters={},
        included_measure_ids=[str(kept.id)], included_dimension_ids=[], included_hierarchy_ids=[],
        includes_hidden_columns=False)
    db = AsyncMock()
    db.get = AsyncMock(side_effect=lambda cls, _key: model if cls is Model else None)
    db.execute = AsyncMock(return_value=SimpleNamespace(
        scalars=lambda: SimpleNamespace(all=lambda: []), fetchall=lambda: []))
    user = SimpleNamespace(user_id="analyst", tenant_id="tenant", email="analyst@example.test", role="viewer", roles=[])
    principal = routes.Principal.from_current_user(user)
    actual_explain = routes._handle_explain
    probes = 0
    trace_builder = AsyncMock(return_value=routes.PipelineTrace())
    router_owner = AsyncMock(return_value=RouteDecision(route_type="source", rewritten_query="", reason="probe"))
    from src.semantic.binder import bind_query_to_model
    binder_owner = AsyncMock(wraps=bind_query_to_model)

    def namespace_reads():
        return sum(not call.args[0].raw_query for call in binder_owner.await_args_list)

    async def counted_explain(*args, **kwargs):
        nonlocal probes
        probes += 1
        return await actual_explain(*args, **kwargs)

    with (
        patch("src.semantic.binder._load_model", new=AsyncMock(return_value=model)),
        patch("src.semantic.binder.resolve_deployed_shape", new=AsyncMock(return_value=shape)),
        patch("src.semantic.snapshot_resolver.resolve_deployed_shape", new=AsyncMock(return_value=shape)),
        patch("src.semantic.binder.bind_query_to_model", new=binder_owner),
        patch('src.routing.router.route_query', new=router_owner),
        patch('src.rewrite.query_rewriter.resolve_target_dialect_for_bound', new=AsyncMock(return_value='postgres')),
        patch('src.api.field_compatibility._evaluate_bound_field_compatibility', new=AsyncMock(return_value=None)),
        patch.object(qr_query_trace, "_build_trace", new=trace_builder),
        patch.object(qr_query_explain, "_handle_explain", new=counted_explain),
    ):
        memo_token = routes.request_preparation_memo.set({})
        try:
            surface = await routes._multi_fact_field_surface(model=model, shape=shape, db=db,
                principal=principal, current_user=user, persona=persona, include_hidden=False, fact_group_id=group)
            # Bug-11106: reuse private model metadata, not an access verdict.
            # Every candidate still binds and current policy is reapplied.
            assert namespace_reads() == 1
            persona.included_measure_ids = [str(secret.id)]
            with pytest.raises(HTTPException) as refused:
                await actual_explain(routes.ExecuteRequest(
                    model_id=str(model.id), raw_query=f'SELECT SUM("{kept.name}") FROM "sales" LIMIT 0',
                    protocol="jdbc", fact_group_id=group, force_route="source",
                ), db, principal=principal, persona_id=str(persona.id), persona=persona,
                    current_user=user, include_trace=False)
            assert refused.value.status_code == 403
            newly_allowed = await actual_explain(routes.ExecuteRequest(
                model_id=str(model.id), raw_query=f'SELECT SUM("{secret.name}") FROM "sales" LIMIT 0',
                protocol="jdbc", fact_group_id=group, force_route="source",
            ), db, principal=principal, persona_id=str(persona.id), persona=persona,
                current_user=user, include_trace=False, include_bound_field_surface=True)
            assert newly_allowed.field_surface.measures == [str(secret.id)]
            tag_id = uuid4()

            def restricted_metadata(statement):
                keys = set(statement.selected_columns.keys())
                values = (
                    [tag_id] if keys == {"data_tag_id"} else
                    [secret_col] if keys == {"model_column_id"} else []
                )
                return _scalar_result(values)

            db.execute.side_effect = restricted_metadata
            with pytest.raises(HTTPException) as restricted:
                await actual_explain(routes.ExecuteRequest(
                    model_id=str(model.id), raw_query=f'SELECT SUM("{secret.name}") FROM "sales" LIMIT 0',
                    protocol="jdbc", fact_group_id=group, force_route="source",
                ), db, principal=principal, persona_id=str(persona.id), persona=persona,
                    current_user=user, include_trace=False)
            assert restricted.value.status_code == 403
            assert namespace_reads() == 1
        finally:
            persona.included_measure_ids = [str(kept.id)]
            db.execute.side_effect = None
            routes.request_preparation_memo.reset(memo_token)
        # Bug-11106: metadata still uses the actual governed bind/selector,
        # but neither dynamic accelerator selection nor unused trace reads.
        trace_builder.assert_not_awaited()
        assert router_owner.await_count > 0
        for route_call in router_owner.await_args_list:
            assert route_call.kwargs["force_route"] == "source"
            assert route_call.kwargs["principal"] is principal
            assert route_call.kwargs["persona"] is persona
        # Ordinary Explain keeps its diagnostic trace and automatic routing.
        public_explain = await actual_explain(routes.ExecuteRequest(
            model_id=str(model.id), raw_query=f'SELECT SUM("{kept.name}") FROM "sales" LIMIT 0',
            protocol="jdbc", fact_group_id=group,
        ), db, principal=principal, persona_id=str(persona.id), persona=persona, current_user=user)
        trace_builder.assert_awaited_once()
        assert public_explain.trace == trace_builder.return_value
        assert router_owner.await_args.kwargs["force_route"] is None
        assert namespace_reads() == 2
    assert surface.measures == [str(kept.id)]
    assert set(surface.dimensions) == {str(d.id) for d in shape.dimensions}
    assert set(surface.filter_dimensions) == {str(d.id) for d in shape.dimensions}
    # Bug-11124: candidates come from the persona's own bound namespace.
    # Do not re-probe excluded fields for every dimension, or infer exclusion
    # from a refused scalar: an allowed contextual measure must remain below.
    # A successful display-and-filter plan proves both uses of the same
    # dimension; it must not be planned again for each catalogue load.
    assert probes == 2  # one scalar batch and one display/filter batch for the chosen group
    targets = {(item.kind, item.id): item for item in routes._declared_target_surface(surface, shape)}
    assert targets["column", str(kept.source_column_id)].status == "available"
    assert targets["column", excluded_col].status == "unavailable"
    assert targets["column", secret_col].status == "unavailable"
    assert targets["column", raw_col].status == "unknown"
    assert targets["user_defined_attribute", uda].status == "available"
    assert targets["table", fact].status == "partial"
    assert targets["table", alias].status == "unavailable"
    assert targets["table", shared].status == "partial"
    shape.columns_by_id.pop(raw_col)
    targets = {(item.kind, item.id): item for item in routes._declared_target_surface(surface, shape)}
    assert targets["table", shared].status == "available"


@pytest.mark.asyncio
@pytest.mark.parametrize("context_first", [True, False])
@pytest.mark.parametrize("fast_covers_dimension", [False, True])
@pytest.mark.parametrize("persona_scope", [False, True])
async def test_pairing_priority_retains_measure_that_only_binds_with_dimension(monkeypatch, context_first, fast_covers_dimension, persona_scope):
    """Bug-11106/11124/11438/11500: retain contextual own fields in flat and group surfaces in any declaration order; do not probe private ones."""
    context_measure = SimpleNamespace(id="context", name="context_amount", measure_type="standard", default_agg="sum", source_column_id="c1")
    fast_measure = SimpleNamespace(id="fast", name="fast_amount", measure_type="standard", default_agg="sum", source_column_id="c1")
    shape = SimpleNamespace(
        hidden_column_ids=set(),
        fact_groups=[{"id": "fg1", "name": "Group 1", "slug": "group_1", "table_bindings": [{"model_table_id": "t1"}]}],
        tables_by_id={"t1": {"id": "t1"}},
        columns_by_id={"c1": {"id": "c1", "model_table_id": "t1"}},
        conformed_dimensions=[],
        conformed_bindings_by_id={},
        measures=[context_measure, fast_measure] if context_first else [fast_measure, context_measure],
        dimensions=[SimpleNamespace(id="region", name="region", source_column_id="c1")],
        hierarchy_rows=[],
    )
    own_measures = list(shape.measures)
    own_dimensions = list(shape.dimensions)
    persona = SimpleNamespace(id="persona") if persona_scope else None
    namespace = AsyncMock(return_value=SimpleNamespace(
        resolved_measures=own_measures, resolved_dimensions=own_dimensions,
    ))
    monkeypatch.setattr('src.security.persona_gate.bind_query_with_persona_surface', namespace)
    if persona_scope:
        shape.measures.insert(0, SimpleNamespace(id="private", name="private_amount",
            measure_type="standard", default_agg="sum", source_column_id="c1"))
        shape.dimensions.insert(0, SimpleNamespace(id="private-region", name="private_region", source_column_id="c1"))

    async def explain(body, *_args, **_kwargs):
        # Simulated governed-owner verdicts: the contextual measure alone is
        # ambiguous; the usable measure may or may not cover this dimension.
        sql = body.raw_query
        if '"private_amount"' in sql or '"private_region"' in sql:
            raise HTTPException(status_code=403, detail="Not in the persona namespace")
        has_dimension = '"region"' in sql
        contextual = '"context_amount"' in sql
        if contextual and not has_dimension:
            raise _group_refusal()
        if has_dimension and not contextual and not fast_covers_dimension:
            raise HTTPException(status_code=422, detail="No usable complete group")
        return SimpleNamespace(field_surface=routes.FieldSurface(
            measures=["context" if contextual else "fast"],
            measure_names=["context_amount" if contextual else "fast_amount"],
            dimensions=["region"] if has_dimension and '"region"' in sql.split(" FROM ")[0] else [],
            dimension_names=["region"] if has_dimension and '"region"' in sql.split(" FROM ")[0] else [],
            filter_dimensions=["region"] if "WHERE" in sql else [],
            hierarchies=[],
        ))

    governed_explain = AsyncMock(side_effect=explain)
    monkeypatch.setattr(qr_query_explain, "_handle_explain", governed_explain)
    monkeypatch.setattr('src.api.field_surface._bound_hierarchy_ids', AsyncMock(return_value=[]))
    surface = await routes._multi_fact_field_surface(
        model=SimpleNamespace(id="model", slug="model"), shape=shape, db=object(),
        principal=object(), current_user=object(), persona=persona, include_hidden=False,
    )
    assert surface.measures == ["fast", "context"]
    assert surface.dimensions == ["region"]
    assert surface.filter_dimensions == ["region"]
    assert surface.grouping is not None
    assert [m.id for m in surface.grouping.fact_groups[0].measures] == ["context", "fast"]
    assert [d.id for d in surface.grouping.fact_groups[0].dimensions] == ["region"]
    assert surface.grouping.fact_groups[0].contextual_measure_dimensions == {"context": ["region"]}
    assert not any(
        '"context_amount"' in call.args[0].raw_query
        and "WHERE" in call.args[0].raw_query
        and "GROUP BY" in call.args[0].raw_query
        for call in governed_explain.await_args_list
    )
    if persona_scope:
        namespace.assert_awaited_once()
        assert namespace.await_args.args[0].select_star is True
        assert namespace.await_args.kwargs["persona"] is persona
        assert namespace.await_args.kwargs["defer_fact_group_selection"] is True
        assert not any('"private_amount"' in call.args[0].raw_query
                       for call in governed_explain.await_args_list)
        assert not any('"private_region"' in call.args[0].raw_query
                       for call in governed_explain.await_args_list)
    else:
        namespace.assert_not_awaited()


def _group_refusal():
    # The router maps its fact-group selection refusal to a 422 raised from it.
    exc = HTTPException(status_code=422, detail="No usable complete group")
    exc.__cause__ = UnsupportedComposedQueryError("No usable complete group")
    return exc


@pytest.mark.asyncio
@pytest.mark.parametrize("region_first", [True, False])
@pytest.mark.parametrize("settling", [("region",), ("city", "region")])
async def test_contextual_measure_is_grouped_only_with_the_dimensions_it_was_proved_with(monkeypatch, region_first, settling):
    """Bug-11516: a measure proved next to one dimension is not advertised with every group dimension.

    Bug-11631: the published list is complete; every dimension it binds with
    is listed, whichever is declared first.
    """
    shape = SimpleNamespace(
        hidden_column_ids=set(),
        fact_groups=[{"id": "fg1", "name": "Group 1", "slug": "group_1", "table_bindings": [{"model_table_id": "t1"}]}],
        tables_by_id={"t1": {"id": "t1"}},
        columns_by_id={"c1": {"id": "c1", "model_table_id": "t1"}},
        conformed_dimensions=[], conformed_bindings_by_id={}, hierarchy_rows=[],
        measures=[SimpleNamespace(id="context", name="context_amount", measure_type="standard", default_agg="sum", source_column_id="c1"),
                  SimpleNamespace(id="fast", name="fast_amount", measure_type="standard", default_agg="sum", source_column_id="c1")],
        dimensions=[SimpleNamespace(id=name, name=name, source_column_id="c1")
                    for name in (("region", "city") if region_first else ("city", "region"))],
    )

    async def explain(body, *_args, **_kwargs):
        sql = body.raw_query
        contextual = '"context_amount"' in sql
        if contextual and not any(f'"{name}"' in sql for name in settling):
            raise _group_refusal()  # alone, or next to a dimension that does not settle it
        shown = [name for name in ("city", "region") if f'"{name}"' in sql.split(" FROM ")[0]]
        return SimpleNamespace(field_surface=routes.FieldSurface(
            measures=["context" if contextual else "fast"],
            measure_names=["context_amount" if contextual else "fast_amount"],
            dimensions=shown, dimension_names=shown,
            filter_dimensions=[name for name in ("city", "region") if f'"{name}" IS NOT NULL' in sql],
            hierarchies=[],
        ))

    monkeypatch.setattr(qr_query_explain, "_handle_explain", AsyncMock(side_effect=explain))
    monkeypatch.setattr('src.api.field_surface._bound_hierarchy_ids', AsyncMock(return_value=[]))
    monkeypatch.setattr('src.api.field_surface._fields_over_invalid_attributes', AsyncMock(return_value={}))
    surface = await routes._multi_fact_field_surface(
        model=SimpleNamespace(id="model", slug="model"), shape=shape, db=object(),
        principal=object(), current_user=object(), persona=None, include_hidden=False,
    )
    group = surface.grouping.fact_groups[0]
    assert [m.id for m in group.measures] == ["context", "fast"]
    assert [d.id for d in group.dimensions] == ["city", "region"]
    assert group.contextual_measure_dimensions == {"context": list(settling)}


@pytest.mark.asyncio
@pytest.mark.parametrize("projectable", [False, True])
@pytest.mark.parametrize("filterable", [False, True])
async def test_dimension_display_and_filter_proofs_remain_independent(monkeypatch, projectable, filterable):
    """A refused combined plan must not erase either separately usable field."""
    shape = SimpleNamespace(
        hidden_column_ids=set(), fact_groups=[],
        measures=[SimpleNamespace(id="amount", name="amount", measure_type="standard", default_agg="sum")],
        dimensions=[SimpleNamespace(id="region", name="region")],
        hierarchy_rows=[],
    )

    async def explain(body, *_args, **_kwargs):
        projection = 'SELECT "region"' in body.raw_query
        filtered = "WHERE" in body.raw_query
        if (projection and not projectable) or (filtered and not filterable):
            raise HTTPException(status_code=403, detail="This use is unavailable")
        return SimpleNamespace(field_surface=routes.FieldSurface(
            measures=["amount"], measure_names=["amount"],
            dimensions=["region"] if projection else [],
            dimension_names=["region"] if projection else [],
            filter_dimensions=["region"] if filtered else [],
            # Filter-only backing must never be merged into the catalogue.
            columns=["amount-column", "region-column"] if projection else
                    (["private-filter-column"] if filtered else ["amount-column"]),
            hierarchies=[],
        ))

    monkeypatch.setattr(qr_query_explain, "_handle_explain", AsyncMock(side_effect=explain))
    monkeypatch.setattr('src.api.field_surface._bound_hierarchy_ids', AsyncMock(return_value=[]))
    surface = await routes._multi_fact_field_surface(
        model=SimpleNamespace(id="model", slug="model"), shape=shape, db=object(),
        principal=object(), current_user=object(), persona=None, include_hidden=False,
    )
    assert surface.measures == ["amount"]
    assert surface.dimensions == (["region"] if projectable else [])
    assert surface.filter_dimensions == (["region"] if filterable else [])
    assert surface.columns == (["amount-column", "region-column"] if projectable else ["amount-column"])


@pytest.mark.asyncio
@pytest.mark.parametrize("family", ["star", "measure", "dimension", "hierarchy"])
async def test_cross_source_rls_mapping_failure_propagates_and_is_not_cached(monkeypatch, family):
    """Cross-source RLS mapping 422 must fail field discovery and never cache a partial surface."""
    routes._field_surface_cache.clear()
    routes._field_surface_locks.clear()
    routes._field_surface_lock_users.clear()
    model = SimpleNamespace(id="model", slug="sales", deployed_version_id="v1", deploy_epoch=1)
    user = SimpleNamespace(user_id="reader", tenant_id="tenant", email="reader@example.test", role="viewer", roles=[])
    principal = routes.Principal(user_identity=user.email, roles=frozenset({"member"}))
    shape = SimpleNamespace(
        hidden_column_ids={"hidden"} if family != "star" else set(),
        fact_groups=[],
        columns_by_id={"c1": {"id": "c1", "model_table_id": "t1"}},
        tables_by_id={"t1": {"id": "t1"}},
        measures=[
            SimpleNamespace(id="m1", name="revenue", measure_type="standard", default_agg="sum",
                            user_defined_attribute_id=uuid4() if family == "star" else None),
            SimpleNamespace(id="m2", name="cost", measure_type="standard", default_agg="sum"),
        ],
        dimensions=[
            SimpleNamespace(id="d1", name="region", source_column_id="c1"),
            SimpleNamespace(id="d2", name="country", source_column_id="c1"),
        ],
        hierarchy_rows=[{
            "id": "h1", "name": "Geo", "levels": [{"name": "Region"}],
        }] if family == "hierarchy" else [],
    )
    monkeypatch.setattr(routes.Principal, "from_current_user", lambda *_: principal)
    monkeypatch.setattr('src.routing.router._persona_restricted_column_ids', AsyncMock(return_value=frozenset()))
    monkeypatch.setattr('src.security.compile_row_security', AsyncMock(return_value=SimpleNamespace(policy_hash='rls-hash', active_rule_ids=('rule-1',), mapping_source_ids=('foreign-src',))))
    monkeypatch.setattr("src.api.field_surface_key._row_security_state", AsyncMock(return_value=[]))
    monkeypatch.setattr('src.semantic.snapshot_resolver.resolve_deployed_shape', AsyncMock(return_value=shape))
    monkeypatch.setattr('src.api.field_surface._fields_over_invalid_attributes', AsyncMock(return_value={'m1': 'revenue'} if family == 'star' else {}))
    monkeypatch.setattr('src.security.persona_gate.bind_query_with_persona_surface', AsyncMock(return_value=SimpleNamespace(resolved_measures=shape.measures, resolved_dimensions=shape.dimensions, resolved_dimensions_by_name={'Geo.Region': SimpleNamespace(id='d1', name='Geo.Region', source_column_id='c1')})))

    async def explain(body, *_args, **_kwargs):
        sql = body.raw_query
        should_fail = (
            family == "star"
            or (family == "measure" and '"cost"' in sql)
            or (family == "dimension" and '"country"' in sql)
            or (family == "hierarchy" and '"Geo.Region"' in sql)
        )
        if should_fail:
            raise HTTPException(
                status_code=422,
                detail={"message": "cross-source mapping", "error_type": routes.RLS_CROSS_SOURCE_MAPPING_ERROR_TYPE},
            )
        return SimpleNamespace(
            requested_dimensions=["Geo.Region"] if '"Geo.Region"' in sql else [],
            field_surface=routes.FieldSurface(
                measures=["m1"] if '"revenue"' in sql else [],
                measure_names=["revenue"] if '"revenue"' in sql else [],
                dimensions=["d1"] if '"region"' in sql else [],
                dimension_names=["region"] if '"region"' in sql else [],
                filter_dimensions=["d1"] if '"region"' in sql and "WHERE" in sql else [],
                hierarchies=[],
            ),
        )

    monkeypatch.setattr(qr_query_explain, "_handle_explain", AsyncMock(side_effect=explain))
    with pytest.raises(HTTPException) as exc:
        await routes.persona_field_surface(object(), current_user=user, model=model, persona=None)
    assert exc.value.status_code == 422
    assert exc.value.detail["error_type"] == routes.RLS_CROSS_SOURCE_MAPPING_ERROR_TYPE
    assert routes._field_surface_cache == {}
    assert routes._field_surface_locks == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("restriction", [None, "persona", "cls", "group"])
@pytest.mark.parametrize("include_hidden", [False, True])
async def test_hidden_where_availability_is_bound_without_catalogue_disclosure(restriction, include_hidden):
    """Real persona namespace, CLS and group owner; only storage/routing IO is isolated."""
    from unittest.mock import patch
    from uuid import UUID
    from src.ir.logical_query import RouteDecision
    from shared.db.models import Model
    from test_phase3_fact_group_selection import _actual_binder_governed_shape, _id
    shape, group = _actual_binder_governed_shape(alias_only=True)
    for index, row in enumerate(shape.fact_groups):
        row["name"] = f"Group {index}"
    hidden = shape.dimensions[0]
    hidden.source_column_id = UUID(hidden.source_column_id)
    shape.hidden_column_ids = {hidden.source_column_id}
    hidden_hierarchy_id = _id()
    shape.hierarchy_rows = [{
        "id": hidden_hierarchy_id, "name": "Hidden hierarchy",
        "levels": [{"name": "Hidden level", "key_attribute_source": "physical_column",
                    "key_attribute_id": str(hidden.source_column_id)}],
    }]
    shape.physical_columns_visible.discard(hidden.name)
    measure = shape.measures[0]
    measure.default_agg = "sum"
    # Bug-11133: a Technical star includes its curated native fields; the
    # Business catalogue still omits them and policy denials still apply.
    measure.source_column_id = UUID(measure.source_column_id)
    shape.hidden_column_ids.add(measure.source_column_id)
    model = SimpleNamespace(id=uuid4(), slug="sales", display_name="Sales",
                            deployed_version_id=uuid4(), deploy_epoch=1)
    persona = SimpleNamespace(id=uuid4(), model_id=model.id, name="Analyst",
        default_filters={}, included_measure_ids=[], included_dimension_ids=[],
        included_hierarchy_ids=[], is_builtin_technical=include_hidden, includes_hidden_columns=include_hidden,
        slug="technical" if include_hidden else "analyst")
    if restriction == "persona":
        visible = SimpleNamespace(id=_id(), name="visible_year",
                                  source_column_id=hidden.source_column_id)
        shape.dimensions.append(visible)
        persona.included_dimension_ids = [visible.id]
    if restriction == "group":
        group = shape.fact_groups[1]["id"]
    db = AsyncMock()
    db.get = AsyncMock(side_effect=lambda cls, _key: model if cls is Model else None)
    tag = uuid4()
    def stored_rows(statement):
        column = next(iter(statement.selected_columns))
        table = getattr(getattr(column, "table", None), "name", "")
        if restriction == "cls" and table == "persona_tag_restrictions":
            return _scalar_result([tag])
        if restriction == "cls" and table == "data_tag_columns":
            return _scalar_result([hidden.source_column_id])
        return _scalar_result([])
    db.execute = AsyncMock(side_effect=stored_rows)
    user = SimpleNamespace(user_id="reader", tenant_id="tenant", email="reader@example.test", role="viewer", roles=[])
    with (
        patch("src.semantic.binder._load_model", new=AsyncMock(return_value=model)),
        patch("src.semantic.binder.resolve_deployed_shape", new=AsyncMock(return_value=shape)),
        patch("src.semantic.snapshot_resolver.resolve_deployed_shape", new=AsyncMock(return_value=shape)),
        patch('src.routing.router.route_query', new=AsyncMock(return_value=RouteDecision(route_type='source', rewritten_query='', reason='probe'))),
        patch('src.rewrite.query_rewriter.resolve_target_dialect_for_bound', new=AsyncMock(return_value='postgres')),
        patch('src.api.field_compatibility._evaluate_bound_field_compatibility', new=AsyncMock(return_value=None)),
        patch.object(qr_query_trace, "_build_trace", new=AsyncMock(return_value=routes.PipelineTrace())),
    ):
        surface = await routes._native_field_surface(db, model=model, shape=shape,
            principal=routes.Principal.from_current_user(user), current_user=user,
            persona=persona, include_hidden=include_hidden, has_composites=False, fact_group_id=group)
        visible_hidden = include_hidden and restriction is None
        assert (str(hidden.id) in surface.dimensions) == visible_hidden
        assert (hidden.name in surface.dimension_names) == visible_hidden
        # Technical visibility does not move a canonical fact column into a
        # selected group that contains only its distinct alias occurrence.
        assert (str(measure.id) in surface.measures) == (include_hidden and restriction != "group")
        # A separately published complete hierarchy uses its own bind verdict.
        assert (hidden_hierarchy_id in surface.hierarchies) == (restriction is None)
        # Bug-11708: an explicitly hidden field is refused in WHERE as well,
        # so only a scope holding hidden columns offers it as a filter.
        assert (str(hidden.id) in surface.filter_dimensions) == visible_hidden
        if restriction is None and not include_hidden:
            # The ordinary automatic catalogue must curate the same hidden field.
            shape.fact_groups = [shape.fact_groups[0]]
            automatic = await routes._native_field_surface(db, model=model, shape=shape,
                principal=routes.Principal.from_current_user(user), current_user=user,
                persona=None, include_hidden=False, has_composites=False)
            assert str(hidden.id) not in automatic.dimensions
            assert hidden.name not in automatic.dimension_names
            assert hidden_hierarchy_id in automatic.hierarchies
            assert str(hidden.id) not in automatic.filter_dimensions


@pytest.fixture
def dimension_only_group_db(hidden_hierarchy_db, monkeypatch):
    """Real deployed two-group snapshot, one group has no native measure."""
    from uuid import UUID
    from shared.db.models import AggregateDefinition, Dimension, ModelColumn, ModelTable, PersonaTagRestriction, UserDefinedAttribute
    from test_render_golden import _Result

    db = hidden_hierarchy_db
    table_id = str(UUID(int=1100))
    table = dict(id=table_id, model_id=str(db.model.id), source_id=str(db.sources[0].id),
                 alias="instants", physical_name="fixture.instants", table_type="fact")
    db.snapshot["tables"].append(table)
    db.tables.append(orm_row(ModelTable, table))
    db.instant_fields = {}
    for i, (name, dtype) in enumerate([
        ("instant_id", "integer"), ("wall_time", "timestamp without time zone"),
        ("instant_utc", "timestamp with time zone"),
    ]):
        column_id, dimension_id = str(UUID(int=1110 + i)), str(UUID(int=1120 + i))
        column = dict(id=column_id, model_table_id=table_id, column_name=name, data_type=dtype)
        db.snapshot["columns"].append(column)
        db.columns.append(orm_row(ModelColumn, column))
        db.snapshot["dimensions"].append(dict(
            id=dimension_id, model_id=str(db.model.id), name=name, source_column_id=column_id,
        ))
        db.instant_fields[name] = (dimension_id, UUID(column_id), dtype)
    db.snapshot["fact_groups"].append(dict(
        id=str(UUID(int=1130)), model_id=str(db.model.id), name="instants", slug="instants",
        table_bindings=[dict(model_table_id=table_id)],
    ))
    original = db.execute
    db.cls_field = None

    async def metadata_only(stmt):
        desc = stmt.column_descriptions[0]
        entity, name = desc.get("entity"), desc["name"]
        if entity is AggregateDefinition:
            return _Result([])  # No materialized aggregates in this test epoch.
        if entity is UserDefinedAttribute and name == "id":
            return SimpleNamespace(fetchall=lambda: [])  # all fixture attributes remain validated
        if entity is Dimension and name == "user_defined_attribute_id":
            # Physical default-filter fields have no non-NULL UDA ID.
            return SimpleNamespace(fetchall=lambda: [])
        if db.cls_field is not None:
            if entity is PersonaTagRestriction:
                return _Result([UUID(int=1140)])
            if entity is None and name == "model_column_id":
                return _Result([db.instant_fields[db.cls_field][1]])
            if entity is ModelColumn and name == "column_name":
                return _Result([db.cls_field])
        return await original(stmt)

    monkeypatch.setattr(db, "execute", metadata_only)
    return db


@pytest.mark.real_snapshot_resolver
@pytest.mark.real_population_resolvers
@pytest.mark.parametrize("policy", ["none", "allow_id_wall", "cls_utc"])
async def test_dimension_only_fact_group_has_governed_catalogue_types(dimension_only_group_db, policy):
    """Bug-11030. Test escape: every catalogue fixture field had a measure.
    Guard: real snapshot/persona bind/full explain/field surface, metadata I/O only.
    Tier: T3; no full-model fallback, no source execution or live type claim.
    """
    from shared.security.predicate_compiler import Principal
    from src.security.persona_gate import bind_query_with_persona_surface
    from uuid import UUID

    db = dimension_only_group_db
    persona = None
    if policy != "none":
        persona = _persona(
            model_id=str(db.model.id), pid=UUID(int=1150),
            dimension_ids=([db.instant_fields[n][0] for n in ("instant_id", "wall_time")]
                           if policy == "allow_id_wall" else []),
        )
        persona.bypass_row_security = False
        persona.includes_hidden_columns = False
    if policy == "cls_utc":
        db.cls_field = "instant_utc"
    principal = Principal(user_identity="offline-member@fixture.invalid", roles=frozenset({"member"}))
    body = routes.ExecuteRequest(model_id=str(db.model.id), protocol="jdbc",
                                 raw_query="SELECT instant_id FROM hidden_hierarchy LIMIT 0")
    bound = await bind_query_with_persona_surface(
        routes._parse(body), db, persona=persona, include_hidden=False,
        defer_fact_group_selection=True,
    )
    surface = await routes._native_field_surface(
        db, model=db.model, shape=bound.deployed_shape, principal=principal,
        current_user=None, persona=persona, include_hidden=False, has_composites=False,
    )
    expected_names = list(db.instant_fields) if policy == "none" else ["instant_id", "wall_time"]
    assert {name for name in surface.dimension_names if name in db.instant_fields} == set(expected_names)
    assert {db.instant_fields[n][0] for n in expected_names} <= set(surface.dimensions)
    # Explicit hidden projections are permitted by curation (not authorization).
    # The existing curated star must still omit that physical leaf.
    star = await bind_query_with_persona_surface(
        routes._parse(routes.ExecuteRequest(model_id=str(db.model.id), protocol="jdbc",
                                             raw_query="SELECT * FROM hidden_hierarchy LIMIT 0")),
        db, persona=persona, include_hidden=False, defer_fact_group_selection=True,
    )
    assert "domain_product_key" not in [d.name for d in star.resolved_dimensions]
    for name in expected_names:
        field = bound.deployed_shape.dimensions_by_id[db.instant_fields[name][0]]
        column = bound.deployed_shape.columns_by_id[str(field.source_column_id)]
        assert column["data_type"] == db.instant_fields[name][2]
    if policy != "none":
        denied = routes.ExecuteRequest(model_id=str(db.model.id), protocol="jdbc",
            raw_query="SELECT instant_utc FROM hidden_hierarchy LIMIT 0")
        with pytest.raises(HTTPException) as error:
            await routes._handle_explain(denied, db, principal=principal, persona=persona)
        assert error.value.status_code == 403
        assert error.value.detail["error_code"] == "OBJECT_NOT_AVAILABLE"


@pytest.mark.real_snapshot_resolver
@pytest.mark.real_population_resolvers
@pytest.mark.parametrize("policy", ["none", "allow_base", "cls", "uncovered_group", "hidden", "technical"])
@pytest.mark.parametrize("aggregations_enabled", [False, True])
async def test_time_variant_catalogue_keeps_identity_without_a_default_date(
    dimension_only_group_db, policy, aggregations_enabled,
):
    """Bug-11133 and Bug-11159: detail identity survives either setting.

    Real snapshot, namespace, CLS, fact-group, routing and rewrite owners run
    against metadata-only storage. A missing date is never a visibility grant.
    """
    from uuid import UUID
    from shared.security.predicate_compiler import Principal
    from src.security.persona_gate import bind_query_with_persona_surface

    db = dimension_only_group_db
    db.model.aggregations_enabled = aggregations_enabled
    base = db.snapshot["measures"][0]
    variant_id = str(UUID(int=1160))
    db.snapshot["measures"].append(dict(
        id=variant_id, model_id=str(db.model.id), name="comparison_amount",
        measure_type="standard", default_agg="sum", source_column_id=base["source_column_id"],
        variant_kind="ytd", variant_of_measure_id=base["id"],
    ))
    if policy in {"hidden", "technical"}:
        # Curation is declared on the backing column, not inferred from a
        # synthetic measure flag. The real snapshot/binder owns the cascade.
        column = next(c for c in db.snapshot["columns"] if c["id"] == base["source_column_id"])
        column["is_hidden"] = True
    persona = None
    if policy in {"allow_base", "cls", "technical"}:
        persona = _persona(model_id=str(db.model.id), measure_ids=[base["id"]] if policy == "allow_base" else [])
        persona.bypass_row_security = False
        # Bug-11708: hidden fields are in scope only for the built-in
        # Technical persona, never through a request flag.
        persona.is_builtin_technical = policy == "technical"
        persona.includes_hidden_columns = policy == "technical"
        persona.slug = "technical" if policy == "technical" else "analyst"
    if policy == "cls":
        db.instant_fields["amount"] = (base["id"], UUID(base["source_column_id"]), "numeric")
        db.cls_field = "amount"
    include_hidden = policy == "technical"
    fact_group = db.snapshot["fact_groups"][1]["id"] if policy == "uncovered_group" else None
    principal = Principal(user_identity="offline-member@fixture.invalid", roles=frozenset({"member"}))
    body = routes.ExecuteRequest(model_id=str(db.model.id), protocol="jdbc",
        raw_query='SELECT * FROM hidden_hierarchy LIMIT 0', include_hidden=include_hidden)
    bound = await bind_query_with_persona_surface(
        routes._parse(body), db, persona=persona, include_hidden=include_hidden,
        defer_fact_group_selection=True,
    )
    surface = await routes._native_field_surface(
        db, model=db.model, shape=bound.deployed_shape, principal=principal,
        current_user=None, persona=persona, include_hidden=include_hidden,
        has_composites=False, fact_group_id=fact_group,
    )
    visible = policy in {"none", "technical"}
    assert (variant_id in surface.measures) == visible
    assert ("comparison_amount" in surface.measure_names) == visible
    if visible:
        # Catalogue discovery must not weaken the ordinary source calculation.
        calculation = routes.ExecuteRequest(model_id=str(db.model.id), protocol="jdbc",
            raw_query='SELECT SUM("comparison_amount") FROM hidden_hierarchy', force_route="source")
        with pytest.raises(HTTPException) as error:
            await routes._handle_explain(calculation, db, principal=principal, persona=persona)
        assert error.value.status_code == 422
        assert "Default date dimension" in str(error.value.detail)


@pytest.mark.real_snapshot_resolver
@pytest.mark.real_population_resolvers
@pytest.mark.parametrize("context", ["default_filter", "uncovered_group"])
async def test_dimension_only_projection_requires_a_covering_persona_group(dimension_only_group_db, context):
    """The fallback must not drop persona filters or guess a missing owner."""
    from uuid import UUID
    from shared.security.predicate_compiler import Principal
    from src.security.persona_gate import bind_query_with_persona_surface

    db = dimension_only_group_db
    persona = None
    if context == "default_filter":
        persona = _persona(
            model_id=str(db.model.id), pid=UUID(int=1150),
            default_filters={
                str(next(d["id"] for d in db.snapshot["dimensions"] if d["name"] == "domain_product_key")): "P1",
            },
        )
        persona.bypass_row_security = False
        persona.includes_hidden_columns = False
    else:
        db.snapshot["fact_groups"].pop()
    principal = Principal(user_identity="offline-member@fixture.invalid", roles=frozenset({"member"}))
    body = routes.ExecuteRequest(model_id=str(db.model.id), protocol="jdbc",
                                 raw_query="SELECT instant_id FROM hidden_hierarchy LIMIT 0")
    bound = await bind_query_with_persona_surface(
        routes._parse(body), db, persona=persona, include_hidden=False,
        defer_fact_group_selection=True,
    )
    with pytest.raises(HTTPException) as refused:
        await routes._handle_explain(body, db, principal=principal, persona=persona)
    assert refused.value.status_code == 422
    surface = await routes._native_field_surface(
        db, model=db.model, shape=bound.deployed_shape, principal=principal,
        current_user=None, persona=persona, include_hidden=False, has_composites=False,
    )
    assert not set(db.instant_fields) & set(surface.dimension_names)
    assert not {item[0] for item in db.instant_fields.values()} & set(surface.dimensions)
