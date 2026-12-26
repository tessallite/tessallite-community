"""Hidden fields in explicit names.

Bug-11708 (constitution 1.8, owner ruling 2026-10-17): a query that names an
explicitly hidden field is refused for every caller until the modeller
unhides it; only a scope that holds hidden columns (``include_hidden``) binds
it.

Bug-5381 / Bug-3592: a column the model hid automatically as a dimension join
key (``hidden_reason == "join"``) is curation only. ``SELECT *`` and the field
lists leave it out, but an explicit ``SELECT key_col FROM model`` binds — the
persona scope gate enforces actual access downstream.
"""
from __future__ import annotations

import types
from contextlib import ExitStack
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

from src.ir.logical_query import (
    CrossModelNotResolvedError,
    LogicalFilter,
    LogicalQuery,
    SemanticBindingError,
)
from src.semantic.binder import bind_query_to_model
from src.rewrite.source_sql import _resolve_target_dialect as _real_source_dialect
from src.routing.router import resolve_target_dialect_for_bound as _real_bound_dialect

import pytest
import pytest_asyncio

from shared.tests.historical_reads import checked_source_query

from label_ids import label_id, orm_row
from test_render_golden import FakeDB, _Result
from test_persona_gate import _persona


# Bug-10988: join curation removed an allowed virtual level from explicit
# lookup. Test escape: hidden-column guards used flat, manually built shapes.
# Guard: real snapshot hydration / persona bind / complete explain and catalogue
# probe, with only metadata I/O substituted. Tier: T3; live sparse values pending.

class _HiddenHierarchyDB(FakeDB):
    """UUID-backed deployed Root UDA / join-hidden Product metadata."""

    def __init__(self):
        from shared.db.models import Dimension, Measure, ModelColumn, ModelTable, UserDefinedAttribute

        ids = [str(UUID(int=n)) for n in range(1, 17)]
        (model, project, source, version, fact, products, fact_key, leaf,
         amount, caption, uda, root_dim, leaf_dim, caption_dim, hierarchy,
         group) = ids
        self.model = types.SimpleNamespace(
            id=UUID(model), project_id=UUID(project), slug="hidden_hierarchy",
            display_name="Hidden hierarchy", deployed_version_id=UUID(version),
            deploy_epoch=0, aggregations_enabled=False,
        )
        self.leaf_id = UUID(leaf)
        self.hierarchy_id = hierarchy
        self.connection_id = UUID(int=17)
        self.cls_deny = False
        self.snapshot = {
            "tables": [
                dict(id=fact, model_id=model, source_id=source, alias="sparse",
                     physical_name="fixture.sparse", table_type="fact"),
                dict(id=products, model_id=model, source_id=source, alias="products",
                     physical_name="fixture.products", table_type="dim_detail"),
            ],
            "columns": [
                dict(id=fact_key, model_table_id=fact, column_name="product_key", data_type="text"),
                dict(id=leaf, model_table_id=products, column_name="product_key", data_type="text",
                     is_hidden=True, hidden_reason="join", drift_removed=False),
                dict(id=amount, model_table_id=fact, column_name="amount", data_type="numeric"),
                dict(id=caption, model_table_id=products, column_name="caption", data_type="text"),
            ],
            "user_defined_attributes": [
                dict(id=uda, model_id=model, name="product_root", table_id=products,
                     expression="'All products'", output_data_type="varchar", validated=True),
            ],
            "dimensions": [
                dict(id=root_dim, name="product_root", model_id=model, user_defined_attribute_id=uda),
                dict(id=leaf_dim, name="domain_product_key", model_id=model, source_column_id=leaf),
                dict(id=caption_dim, name="domain_product_caption", model_id=model, source_column_id=caption),
            ],
            "measures": [
                dict(id=str(UUID(int=18)), model_id=model, name="sparse_amount",
                     source_column_id=amount, default_agg="sum", is_additive=True,
                     measure_type="standard"),
            ],
            "hierarchies": [dict(
                id=hierarchy, model_id=model, name="ProductDomain", type="explicit",
                dimension_kind="entity", levels=[
                    dict(id=str(UUID(int=19)), hierarchy_id=hierarchy, name="Root", ordinal=0,
                         key_attribute_source="user_defined_attribute", key_attribute_id=uda),
                    dict(id=str(UUID(int=20)), hierarchy_id=hierarchy, name="Product", ordinal=1,
                         key_attribute_source="physical_column", key_attribute_id=leaf),
                ],
            )],
            "fact_groups": [dict(
                id=group, model_id=model, name="sparse", slug="sparse",
                table_bindings=[dict(model_table_id=fact), dict(model_table_id=products)],
            )],
            "joins": [dict(
                id=str(UUID(int=21)), model_id=model, left_table_id=fact, right_table_id=products,
                left_column_id=fact_key, right_column_id=leaf, join_type="left",
                cardinality="many_to_one", population_participation="preserve_base_rows",
                population_participation_source="manual",
            )],
        }

        hydrate = orm_row

        super().__init__(
            tables=[hydrate(ModelTable, t) for t in self.snapshot["tables"]],
            columns=[hydrate(ModelColumn, c) for c in self.snapshot["columns"]],
            dimensions=[hydrate(Dimension, d) for d in self.snapshot["dimensions"]],
            measures=[hydrate(Measure, m) for m in self.snapshot["measures"]],
            udas=[hydrate(UserDefinedAttribute, u) for u in self.snapshot["user_defined_attributes"]],
            sources=[types.SimpleNamespace(
                id=UUID(source), project_id=UUID(project),
                project_connection_id=self.connection_id, config={},
                display_name="offline-postgres", source_type="postgresql",
            )],
        )

    def persona(self, policy):
        if policy == "none":
            return None
        dimensions = self.snapshot["dimensions"]
        persona = _persona(
            model_id=str(self.model.id), pid=UUID(int=22),
            dimension_ids=([d["id"] for d in dimensions[:2]] if policy == "dimensions" else
                           [dimensions[0]["id"]] if policy == "deny_leaf" else
                           [dimensions[1]["id"]] if policy == "deny_root" else []),
            hierarchy_ids=([self.hierarchy_id] if policy == "hierarchy" else
                           [str(UUID(int=23))] if policy == "deny_hierarchy" else []),
        )
        persona.bypass_row_security = False
        persona.includes_hidden_columns = False
        self.cls_deny = policy == "cls"
        return persona

    async def execute(self, stmt):
        from shared.db.models import (
            AggregateDefinition, Dimension, Measure, Model, ModelColumn, ModelTable, Persona, PersonaTagRestriction, RowSecurityRule,
            UserDefinedAttribute,
        )

        desc = stmt.column_descriptions[0]
        entity, name = desc.get("entity"), desc["name"]
        if entity is Model:
            return _Result([self.model])
        if entity is UserDefinedAttribute and name == "id":
            result = _Result([(row.id,) for row in self.udas if row.validated is False])
            result.fetchall = result.all
            return result
        if entity in (Dimension, Measure) and name == "source_column_id":
            names = stmt.compile().params["name_1"]
            objects = self.dimensions if entity is Dimension else self.measures
            return _Result([(row.source_column_id,) for row in objects
                            if row.name in names and row.source_column_id is not None])
        if entity is Dimension and name == "user_defined_attribute_id":
            names = stmt.compile().params["name_1"]
            result = _Result([(row.user_defined_attribute_id,) for row in self.dimensions
                              if row.name in names and row.user_defined_attribute_id is not None])
            result.fetchall = result.all
            return result
        if entity in (AggregateDefinition, Persona, RowSecurityRule):
            return _Result([])
        if entity is PersonaTagRestriction:
            return _Result([UUID(int=24)] if self.cls_deny else [])
        if entity is None and name == "model_column_id":
            return _Result([self.leaf_id] if self.cls_deny else [])
        if entity is ModelColumn and name == "column_name":
            return _Result(["product_key"] if self.cls_deny else [])
        if entity is ModelTable and name == "source_id":
            return _Result([(self.sources[0].id,)])
        return await super().execute(stmt)

    async def get(self, cls, pk):
        from shared.db.models import ModelVersion, ProjectConnection

        if cls is ModelVersion:
            assert pk == self.model.deployed_version_id
            return types.SimpleNamespace(snapshot_json=self.snapshot)
        if cls is ProjectConnection:
            assert pk == self.connection_id
            return types.SimpleNamespace(id=pk, connection_type="postgresql",
                                         project_id=self.model.project_id)
        return await super().get(cls, pk)

    async def scalar(self, stmt):
        from shared.tests.scoped_records import scoped_scalar

        return await scoped_scalar(self)(stmt)


@pytest_asyncio.fixture
async def hidden_hierarchy_db(monkeypatch):
    import socket
    from src.rewrite import source_sql
    from src.routing import router
    from src.semantic import snapshot_resolver as snapshots

    def no_network(*args, **kwargs):
        raise AssertionError("This metadata-only test must not perform network I/O")

    # Bug-12167: Windows creates its loop wake-up pair before this async
    # fixture starts. Restore the guard while that same owned loop is alive.
    with monkeypatch.context() as guarded:
        guarded.setattr(socket.socket, "connect", no_network)
        guarded.setattr(socket.socket, "connect_ex", no_network)
        # Resolve PostgreSQL from explicit metadata, outside dialect doubles.
        guarded.setattr(source_sql, "_resolve_target_dialect", _real_source_dialect)
        guarded.setattr(router, "resolve_target_dialect_for_bound", _real_bound_dialect)
        snapshots.invalidate()
        snapshots.reset_request_pins()
        try:
            yield _HiddenHierarchyDB()
        finally:
            snapshots.invalidate()
            snapshots.reset_request_pins()


@pytest.mark.parametrize("method", ["connect", "connect_ex"])
@pytest.mark.parametrize("destination", [("127.0.0.1", 5432), ("192.0.2.1", 443)])
async def test_hidden_hierarchy_fixture_refuses_network_including_loopback(
    hidden_hierarchy_db, method, destination,
):
    import asyncio
    import socket

    assert asyncio.get_running_loop().is_running()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as outbound:
        with pytest.raises(AssertionError, match="This metadata-only test must not perform network I/O"):
            getattr(outbound, method)(destination)


async def _bind_hidden_hierarchy(db, sql, persona=None):
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.security.persona_gate import bind_query_with_persona_surface

    return await bind_query_with_persona_surface(
        parse_sql_to_ir(sql, str(db.model.id)), db, persona=persona,
        include_hidden=False, defer_fact_group_selection=True,
    )


@pytest.mark.real_snapshot_resolver
@pytest.mark.real_population_resolvers
@pytest.mark.parametrize("technical,enabled", [(False, True), (True, False), (True, True)])
async def test_only_enabled_technical_persona_can_query_a_hidden_measure(
    hidden_hierarchy_db, technical, enabled,
):
    db = hidden_hierarchy_db
    db.snapshot["measures"][0]["is_hidden"] = True
    persona = db.persona("hierarchy")
    persona.is_builtin_technical = technical
    persona.includes_hidden_columns = enabled
    sql = "SELECT SUM(sparse_amount) FROM hidden_hierarchy"
    if technical and enabled:
        bound = await _bind_hidden_hierarchy(db, sql, persona)
        assert [m.name for m in bound.resolved_measures] == ["sparse_amount"]
    else:
        with pytest.raises(SemanticBindingError, match="requested columns are not available"):
            await _bind_hidden_hierarchy(db, sql, persona)


@pytest.mark.real_snapshot_resolver
@pytest.mark.real_population_resolvers
@pytest.mark.parametrize("hidden_reason,technical", [("manual", False), ("join", False), ("manual", True)])
@pytest.mark.parametrize("name", ["Customer", "domain_product_key", "ProductDomain.Product"])
async def test_conformed_names_use_only_approved_backing_dimensions(hidden_hierarchy_db, hidden_reason, technical, name):
    """Bug-11940: conformed aliases do not inherit the hierarchy exception."""
    db = hidden_hierarchy_db
    db.snapshot["columns"][1]["hidden_reason"] = hidden_reason
    db.snapshot["conformed_dimensions"] = [dict(id=str(UUID(int=30)), name="Customer", bindings=[dict(
        id=str(UUID(int=31)), conformed_dimension_id=str(UUID(int=30)),
        fact_group_id=db.snapshot["fact_groups"][0]["id"],
        dimension_id=db.snapshot["dimensions"][1]["id"],
    )])]
    persona = None
    if technical:
        persona = db.persona("hierarchy")
        persona.is_builtin_technical = True
        persona.is_builtin_technical = True
        persona.includes_hidden_columns = True
    sql = f'SELECT "{name}", SUM(sparse_amount) FROM hidden_hierarchy GROUP BY "{name}"'
    if hidden_reason == "manual" and not technical and name != "ProductDomain.Product":
        with pytest.raises(SemanticBindingError):
            await _bind_hidden_hierarchy(db, sql, persona)
    else:
        bound = await _bind_hidden_hierarchy(db, sql, persona)
        assert [d.name for d in bound.resolved_dimensions] == [name]
        assert bound.resolved_dimensions[0].source_column_id == db.leaf_id


@pytest.mark.real_snapshot_resolver
@pytest.mark.real_population_resolvers
@pytest.mark.parametrize("policy", ["none", "dimensions", "hierarchy"])
@pytest.mark.parametrize("names", [
    ["ProductDomain.Root", "ProductDomain.Product"],
    ["PRODUCTDOMAIN.ROOT", "PRODUCTDOMAIN.PRODUCT"],
])
async def test_allowed_hidden_hierarchy_complete_projection(hidden_hierarchy_db, policy, names):
    from src.api import routes
    from shared.security.predicate_compiler import Principal

    db = hidden_hierarchy_db
    persona = db.persona(policy)
    sql = 'SELECT ' + ', '.join(f'"{n}"' for n in names) + ' FROM hidden_hierarchy LIMIT 0'
    bound = await _bind_hidden_hierarchy(db, sql, persona)
    assert db.leaf_id in bound.deployed_shape.hidden_column_ids
    assert [d.source_column_id for d in bound.resolved_dimensions] == [None, db.leaf_id]
    assert [d.hierarchy_level_ordinal for d in bound.resolved_dimensions] == [0, 1]
    explained = await routes._handle_explain(
        routes.ExecuteRequest(model_id=str(db.model.id), raw_query=sql, protocol="jdbc"), db,
        principal=Principal(user_identity="offline-member@fixture.invalid", roles=frozenset({"member"})),
        persona=persona,
    )
    assert explained.requested_dimensions == ["ProductDomain.Root", "ProductDomain.Product"]
    assert explained.route_type == "raw"
    assert explained.aggregate_id is None
    assert explained.pocket_id is None
    assert explained.rewritten_query is not None


@pytest.mark.real_snapshot_resolver
@pytest.mark.real_population_resolvers
@pytest.mark.parametrize("policy", ["none", "dimensions", "hierarchy"])
@pytest.mark.parametrize("leaf", ["ProductDomain.Product", "PRODUCTDOMAIN.PRODUCT"])
async def test_grouped_hidden_hierarchy_selects_its_bound_fact_group(hidden_hierarchy_db, policy, leaf):
    """Bug-11041. Test escape: complete hidden projections had no grain.

    Guard: real snapshot/persona bind, governed group selector and complete
    Explain retain the already-bound hierarchy objects; metadata I/O only.
    Tier: T3. Hidden curation is not a second reference/access namespace.
    """
    from src.api import routes
    from src.semantic.snapshot_resolver import select_governed_fact_group_for_bound_query
    from shared.security.predicate_compiler import Principal

    db = hidden_hierarchy_db
    persona = db.persona(policy)
    sql = (f'SELECT "ProductDomain.Root", "{leaf}", SUM(sparse_amount) AS total '
           f'FROM hidden_hierarchy GROUP BY "ProductDomain.Root", "{leaf}"')
    bound = await _bind_hidden_hierarchy(db, sql, persona)
    levels = bound.resolved_dimensions
    assert [d.hierarchy_level_ordinal for d in levels] == [0, 1]
    assert levels[1].source_column_id == db.leaf_id
    assert "ProductDomain.Product" not in bound.resolved_dimensions_by_name
    assert db.leaf_id in bound.deployed_shape.hidden_column_ids
    assert await select_governed_fact_group_for_bound_query(
        bound, db, model_label=db.model.display_name,
    ) == db.snapshot["fact_groups"][0]["id"]
    assert [str(d.id) for d in bound.resolved_dimensions] == [
        "hlevel-" + level["id"] for level in db.snapshot["hierarchies"][0]["levels"]
    ]
    explained = await routes._handle_explain(
        routes.ExecuteRequest(model_id=str(db.model.id), raw_query=sql, protocol="jdbc"), db,
        principal=Principal(user_identity="offline-member@fixture.invalid", roles=frozenset({"member"})),
        persona=persona,
    )
    assert explained.requested_dimensions == ["ProductDomain.Root", "ProductDomain.Product"]
    assert explained.requested_measures == ["sparse_amount"]
    assert explained.route_type == "source"
    assert explained.rewritten_query is not None


@pytest.mark.real_snapshot_resolver
@pytest.mark.real_population_resolvers
@pytest.mark.parametrize("policy", ["deny_leaf", "deny_root", "deny_hierarchy", "cls"])
async def test_grouped_hidden_hierarchy_exclusion_and_cls_remain_opaque(hidden_hierarchy_db, policy):
    """The selector never recovers hierarchy fields excluded before binding."""
    from fastapi import HTTPException
    from src.api import routes
    from src.security.persona_gate import _PERSONA_DENY_ERROR_CODE, _PERSONA_DENY_MESSAGE
    from shared.security.predicate_compiler import Principal

    db = hidden_hierarchy_db
    with pytest.raises(HTTPException) as caught:
        await routes._handle_explain(
            routes.ExecuteRequest(
                model_id=str(db.model.id), protocol="jdbc",
                raw_query=('SELECT "ProductDomain.Root", "ProductDomain.Product", SUM(sparse_amount) '
                           'FROM hidden_hierarchy GROUP BY "ProductDomain.Root", "ProductDomain.Product"'),
            ), db,
            principal=Principal(user_identity="offline-member@fixture.invalid", roles=frozenset({"member"})),
            persona=db.persona(policy),
        )
    assert caught.value.status_code == 403
    assert caught.value.detail == {"error_code": _PERSONA_DENY_ERROR_CODE, "message": _PERSONA_DENY_MESSAGE}


@pytest.mark.real_snapshot_resolver
@pytest.mark.real_population_resolvers
@pytest.mark.parametrize("policy", ["none", "dimensions", "hierarchy"])
async def test_hidden_hierarchy_complete_probe_retained_without_uncurating_star(hidden_hierarchy_db, policy):
    from src.api import routes
    from shared.security.predicate_compiler import Principal

    db = hidden_hierarchy_db
    persona = db.persona(policy)
    sql = "SELECT * FROM hidden_hierarchy LIMIT 0"
    bound = await _bind_hidden_hierarchy(db, sql, persona)
    assert "domain_product_key" not in [d.name for d in bound.resolved_dimensions]
    if policy != "hierarchy":
        assert "product_root" in [d.name for d in bound.resolved_dimensions]
    assert not any(getattr(d, "is_hierarchy_level", False) for d in bound.resolved_dimensions)
    assert "ProductDomain.Product" not in bound.resolved_dimensions_by_name
    assert db.leaf_id in bound.deployed_shape.hidden_column_ids
    ids = await routes._bound_hierarchy_ids(
        bound, routes.ExecuteRequest(model_id=str(db.model.id), raw_query=sql, protocol="jdbc"), db,
        Principal(user_identity="offline-member@fixture.invalid", roles=frozenset({"member"})),
        None, persona,
    )
    assert ids == [db.hierarchy_id]


@pytest.mark.real_snapshot_resolver
@pytest.mark.real_population_resolvers
@pytest.mark.parametrize("choice", ["current", "uncovered"])
async def test_published_hidden_hierarchy_surface_uses_requested_group_owner(hidden_hierarchy_db, choice):
    """Bug-11042: published hierarchy binding, not backing-key curation, owns availability."""
    from src.api import routes
    from src.semantic import snapshot_resolver as snapshots
    from shared.security.predicate_compiler import Principal

    db = hidden_hierarchy_db
    group = db.snapshot["fact_groups"][0]
    other = dict(id=str(UUID(int=25)), model_id=str(db.model.id), name="Fact only", slug="fact_only",
                 table_bindings=[group["table_bindings"][0]])
    db.snapshot["fact_groups"].append(other)
    shape = await snapshots.resolve_deployed_shape(db.model, db)
    persona = db.persona("dimensions")
    user = types.SimpleNamespace(tenant_id="offline-tenant", email="offline-member@fixture.invalid",
                                 user_id=str(UUID(int=26)), role="viewer", roles=["viewer"])
    surface = await routes._native_field_surface(
        db, model=db.model, shape=shape,
        principal=Principal.from_current_user(user), current_user=user,
        persona=persona, include_hidden=False, has_composites=False,
        fact_group_id=group["id"] if choice == "current" else other["id"],
    )
    assert "domain_product_key" not in surface.dimension_names
    assert db.snapshot["dimensions"][1]["id"] not in surface.dimensions
    assert (db.hierarchy_id in surface.hierarchies) == (choice == "current")
    targets = {(item.kind, item.id): item for item in routes._declared_target_surface(surface, shape)}
    assert targets["hierarchy", db.hierarchy_id].status == ("available" if choice == "current" else "unavailable")
    assert targets["column", str(db.leaf_id)].status == "unavailable"


@pytest.mark.real_snapshot_resolver
@pytest.mark.real_population_resolvers
@pytest.mark.parametrize("policy", ["deny_leaf", "deny_root", "deny_hierarchy", "cls"])
async def test_hidden_hierarchy_denied_complete_projection_stays_opaque(hidden_hierarchy_db, policy):
    from fastapi import HTTPException
    from src.api import routes
    from shared.security.predicate_compiler import Principal
    from src.security.persona_gate import _PERSONA_DENY_ERROR_CODE, _PERSONA_DENY_MESSAGE

    db = hidden_hierarchy_db
    persona = db.persona(policy)
    principal = Principal(user_identity="offline-member@fixture.invalid", roles=frozenset({"member"}))
    body = routes.ExecuteRequest(
        model_id=str(db.model.id), protocol="jdbc",
        raw_query='SELECT "ProductDomain.Root", "ProductDomain.Product" FROM hidden_hierarchy LIMIT 0',
    )
    with pytest.raises(HTTPException) as caught:
        await routes._handle_explain(body, db, principal=principal, persona=persona)
    assert caught.value.status_code == 403
    assert caught.value.detail == {
        "error_code": _PERSONA_DENY_ERROR_CODE, "message": _PERSONA_DENY_MESSAGE,
    }
    assert "ProductDomain" not in str(caught.value.detail)
    bound = await _bind_hidden_hierarchy(db, "SELECT * FROM hidden_hierarchy LIMIT 0", persona)
    assert await routes._bound_hierarchy_ids(bound, body, db, principal, None, persona) == []


@pytest.mark.real_snapshot_resolver
@pytest.mark.real_population_resolvers
@pytest.mark.parametrize("policy", ["none", "dimensions"])
async def test_hidden_hierarchy_key_requires_its_published_field_name(hidden_hierarchy_db, policy):
    """Bug-13638 and Bug-17744: join curation leaves the published key queryable."""
    from fastapi import HTTPException
    from src.security.persona_gate import _PERSONA_DENY_ERROR_CODE, _PERSONA_DENY_MESSAGE

    db = hidden_hierarchy_db
    persona = db.persona(policy)
    physical_sql = "SELECT product_key FROM hidden_hierarchy"
    if persona is None:
        with pytest.raises(SemanticBindingError, match="Source column name 'product_key' is not accepted"):
            await _bind_hidden_hierarchy(db, physical_sql)
    else:
        with pytest.raises(HTTPException) as refused:
            await _bind_hidden_hierarchy(db, physical_sql, persona)
        assert refused.value.status_code == 403
        assert refused.value.detail == {
            "error_code": _PERSONA_DENY_ERROR_CODE, "message": _PERSONA_DENY_MESSAGE,
        }

    bound = await _bind_hidden_hierarchy(
        db, "SELECT domain_product_key FROM hidden_hierarchy", persona,
    )
    assert [str(d.id) for d in bound.resolved_dimensions] == [db.snapshot["dimensions"][1]["id"]]
    assert bound.resolved_dimensions[0].source_column_id == db.leaf_id


@pytest.mark.real_snapshot_resolver
@pytest.mark.real_population_resolvers
@pytest.mark.parametrize("flat_name,requested", [
    ("ProductDomain.Product", "ProductDomain.Product"),
    ("ProductDomain.Product", "PRODUCTDOMAIN.PRODUCT"),
    ("productdomain.product", "productdomain.product"),
    ("productdomain.product", "PRODUCTDOMAIN.PRODUCT"),
])
async def test_hidden_explicit_flat_dimension_wins_virtual_name_collision(hidden_hierarchy_db, flat_name, requested):
    db = hidden_hierarchy_db
    flat = db.snapshot["dimensions"][1]
    flat["name"] = flat_name
    bound = await _bind_hidden_hierarchy(db, f'SELECT "{requested}" FROM hidden_hierarchy')
    assert [str(d.id) for d in bound.resolved_dimensions] == [flat["id"]]


@pytest.mark.real_snapshot_resolver
@pytest.mark.real_population_resolvers
async def test_hidden_virtual_exact_name_precedes_casefold_collision(hidden_hierarchy_db):
    """Exact-name lookup still wins before the case-insensitive fallback."""
    db = hidden_hierarchy_db
    db.snapshot["dimensions"][1]["name"] = "productdomain.product"
    bound = await _bind_hidden_hierarchy(db, 'SELECT "ProductDomain.Product" FROM hidden_hierarchy')
    assert str(bound.resolved_dimensions[0].id) == "hlevel-" + db.snapshot["hierarchies"][0]["levels"][1]["id"]


@pytest.mark.real_snapshot_resolver
@pytest.mark.real_population_resolvers
async def test_incomplete_hidden_hierarchy_is_not_advertised(hidden_hierarchy_db):
    from src.api import routes
    from shared.security.predicate_compiler import Principal

    db = hidden_hierarchy_db
    db.snapshot["hierarchies"][0]["levels"][1]["key_attribute_id"] = None
    bound = await _bind_hidden_hierarchy(db, "SELECT * FROM hidden_hierarchy LIMIT 0")
    assert await routes._bound_hierarchy_ids(
        bound, routes.ExecuteRequest(model_id=str(db.model.id), raw_query="", protocol="jdbc"), db,
        Principal(user_identity="offline-member@fixture.invalid", roles=frozenset({"member"})),
        None, None,
    ) == []


def _query(**overrides) -> LogicalQuery:
    base = dict(
        model_id="model-1",
        protocol="jdbc",
        raw_query="SELECT channel_code FROM modely",
        requested_measures=[],
        requested_dimensions=["channel_code"],
        filters=[],
        grain=[],
        order_by=[],
        limit=None,
        offset=None,
        query_fingerprint="fp",
        select_star=False,
    )
    base.update(overrides)
    return LogicalQuery(**base)


def _model():
    return types.SimpleNamespace(
        id="model-1", slug="modely", display_name="Model Y",
        deployed_version_id="v1", project=None, project_id="project-1",
    )


def _patches(*, visible_dims, hidden_dims, visible_measures, hidden_measures,
             hidden_col_ids, hierarchy_levels=None, columns_by_id=None,
             physical_columns_all=None, hidden_reason=None):
    """Return an ExitStack context manager that applies mock patches.

    Bug-7979: the model is deployed (deployed_version_id="v1"), so
    resolve_deployed_shape must return a real DeployedShape to exercise the
    fail-closed deployed path. The shape is built from the test's fixture
    data (measures, dimensions, hidden_column_ids).
    """
    from src.semantic.snapshot_resolver import DeployedShape

    model = _model()
    all_dims = visible_dims + hidden_dims
    all_measures = visible_measures + hidden_measures

    # Build columns_by_id from all semantic objects' source_column_ids so the
    # F-003-05 type-map path can resolve data types from the deployed snapshot.
    _cols: dict[str, dict] = dict(columns_by_id or {})
    for obj in (*all_dims, *all_measures):
        scid = getattr(obj, "source_column_id", None)
        if scid and str(scid) not in _cols:
            _cols[str(scid)] = {"id": str(scid), "column_name": obj.name, "data_type": "text"}

    # ``hidden_reason="join"`` makes the hidden columns curation-hidden join
    # keys; the default (None) is an explicitly hidden column.
    for hidden_id in hidden_col_ids:
        if str(hidden_id) in _cols:
            _cols[str(hidden_id)] = {**_cols[str(hidden_id)], "is_hidden": True,
                                     "hidden_reason": hidden_reason}

    # Build hierarchy_rows from hierarchy_levels so
    # hierarchy_level_dimensions_from_snapshot can produce virtual dimensions.
    h_rows = []
    if hierarchy_levels:
        # Wrap hierarchy_levels into a single hierarchy row with levels.
        h_rows = [{
            "id": str(label_id("h1")), "name": "TestHierarchy", "dimension_kind": None,
            "levels": [
                {
                    "id": str(label_id(f"hlevel-{i}")),
                    "name": getattr(hl, "name", f"level_{i}"),
                    "ordinal": i,
                    "key_attribute_source": "physical_column",
                    "key_attribute_id": str(getattr(hl, "source_column_id", "")),
                }
                for i, hl in enumerate(hierarchy_levels)
            ],
        }]
        # Ensure hierarchy-level columns are in columns_by_id too.
        for hl in hierarchy_levels:
            scid = getattr(hl, "source_column_id", None)
            if scid and str(scid) not in _cols:
                _cols[str(scid)] = {
                    "id": str(scid), "column_name": getattr(hl, "name", ""),
                    "data_type": "text",
                }

    shape = DeployedShape(
        measures=list(all_measures),
        dimensions=list(all_dims),
        hidden_column_ids=set(hidden_col_ids),
        physical_columns_all=set(physical_columns_all or ()),
        physical_columns_visible=set(),
        hierarchy_rows=h_rows,
        columns_by_id=_cols,
    )
    stack = ExitStack()
    stack.enter_context(patch("src.semantic.binder._load_model",
                              new=AsyncMock(return_value=model)))
    stack.enter_context(patch("src.semantic.binder.resolve_deployed_shape",
                              new=AsyncMock(return_value=shape)))
    return stack


# ---- Fixtures ----

VISIBLE_COL_ID = "col-visible"
HIDDEN_COL_ID = "col-hidden"
HIDDEN_MEASURE_COL_ID = "col-hidden-measure"

VISIBLE_DIM = types.SimpleNamespace(name="region", source_column_id=VISIBLE_COL_ID)
HIDDEN_DIM = types.SimpleNamespace(name="channel_code", source_column_id=HIDDEN_COL_ID)
VISIBLE_MEASURE = types.SimpleNamespace(
    name="revenue", default_agg="sum", is_additive=True,
    source_column_id=VISIBLE_COL_ID,
)
HIDDEN_MEASURE = types.SimpleNamespace(
    name="debug_cost", default_agg="sum", is_additive=True,
    source_column_id=HIDDEN_MEASURE_COL_ID,
)

HIDDEN_IDS = {HIDDEN_COL_ID, HIDDEN_MEASURE_COL_ID}


# ---- Tests ----

async def test_join_hidden_dimension_resolves_by_explicit_name():
    """Bug-5381: a join-key dimension hidden by curation binds by name."""
    patches = _patches(
        visible_dims=[VISIBLE_DIM], hidden_dims=[HIDDEN_DIM],
        visible_measures=[VISIBLE_MEASURE], hidden_measures=[],
        hidden_col_ids=HIDDEN_IDS, hidden_reason="join",
    )
    db = AsyncMock()
    with patches:
        bound = await bind_query_to_model(
            _query(requested_dimensions=["channel_code"],
                   requested_measures=[]),
            db, include_hidden=False,
        )
    dim_names = {d.name for d in bound.resolved_dimensions}
    assert "channel_code" in dim_names


async def test_unrelated_shared_physical_name_is_not_hidden_ambiguity():
    """Bug-13317: a hidden field cannot poison an unrelated shared name."""
    from src.semantic.binder import _validate_visible_field_names

    shape = types.SimpleNamespace(physical_columns_all={"shared_code", "private_code"})
    _validate_visible_field_names(
        _query(raw_query="SELECT shared_code FROM modely"), _model(),
        [], {"private_code"}, {"shared_code"}, shape, scoped=False,
    )
    with pytest.raises(SemanticBindingError, match="requested columns are not available"):
        _validate_visible_field_names(
            _query(raw_query="SELECT private_code FROM modely"), _model(),
            [], {"private_code"}, {"shared_code", "private_code"}, shape, scoped=False,
        )


async def test_derived_rebind_keeps_join_hidden_key_but_excludes_explicit_hide():
    """Bug-13318: both binds use the same bindable, persona-scoped fields."""
    from src.parsing.sql_parser import parse_sql_to_ir

    key = types.SimpleNamespace(id="dimension-key", name="channel_code", source_column_id=HIDDEN_COL_ID)
    amount = types.SimpleNamespace(id="measure-revenue", name="revenue", default_agg="sum",
                                   is_additive=True, source_column_id=VISIBLE_COL_ID)
    sql = ("SELECT channel_code, t FROM (SELECT channel_code, SUM(revenue) AS t "
           "FROM modely GROUP BY channel_code) d")
    patches = _patches(
        visible_dims=[], hidden_dims=[key], visible_measures=[amount], hidden_measures=[],
        hidden_col_ids={HIDDEN_COL_ID}, hidden_reason="join",
        physical_columns_all={"channel_code", "revenue"},
    )
    db = AsyncMock()
    with patches:
        outer = await bind_query_to_model(parse_sql_to_ir(sql, "model-1"), db,
                                          defer_fact_group_selection=True)
        assert outer.completed_model_derivation
        assert {d.name for d in outer.binding_surface.resolved_dimensions} == {"channel_code"}
        inner = await bind_query_to_model(
            parse_sql_to_ir("SELECT channel_code, SUM(revenue) AS t FROM modely "
                            "GROUP BY channel_code", "model-1"),
            db, include_hidden=True, binding_surface=outer.binding_surface,
            defer_fact_group_selection=True,
        )
        assert "channel_code" in {d.name for d in inner.resolved_dimensions}

    with _patches(
        visible_dims=[], hidden_dims=[key], visible_measures=[amount], hidden_measures=[],
        hidden_col_ids={HIDDEN_COL_ID}, hidden_reason="manual",
        physical_columns_all={"channel_code", "revenue"},
    ), pytest.raises(SemanticBindingError, match="requested columns are not available"):
        await bind_query_to_model(parse_sql_to_ir(sql, "model-1"), AsyncMock(),
                                  defer_fact_group_selection=True)


async def test_expression_grouping_uses_deployed_physical_names():
    """Bug-13325: draft edits cannot change derived-input validation."""
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.semantic import binder

    sql = "SELECT UPPER(region) FROM modely GROUP BY UPPER(region)"
    query = parse_sql_to_ir(sql, "model-1")
    assert query.expression_occurrences
    db = AsyncMock()
    db.execute.side_effect = AssertionError("draft column metadata was read")
    with _patches(
        visible_dims=[VISIBLE_DIM], hidden_dims=[], visible_measures=[], hidden_measures=[],
        hidden_col_ids=set(), physical_columns_all={"region"},
    ):
        shape = await binder.resolve_deployed_shape(None, None)
        shape.physical_columns_visible = {"region"}
        shape.physical_column_ids = {"region": VISIBLE_COL_ID}
        bound = await bind_query_to_model(query, db, defer_fact_group_selection=True)
    assert bound.bound_derived_expressions
    assert all(expr.proof_rejection != "DERIVED_INPUT_KEY_MISSING"
               for expr in bound.bound_derived_expressions)
    db.execute.assert_not_called()


_EXPLICITLY_HIDDEN_QUERIES = {
    "select-dimension": dict(
        requested_dimensions=["channel_code"], requested_measures=[],
        raw_query="SELECT channel_code FROM modely"),
    "select-casefold": dict(
        requested_dimensions=["CHANNEL_CODE"], requested_measures=[],
        raw_query="SELECT CHANNEL_CODE FROM modely"),
    "aggregate-measure": dict(
        requested_dimensions=[], requested_measures=["debug_cost"],
        raw_query="SELECT SUM(debug_cost) FROM modely"),
    "where-dimension": dict(
        requested_dimensions=["region"], requested_measures=["revenue"],
        filters=[LogicalFilter("channel_code", "eq", 7)],
        raw_query="SELECT region, SUM(revenue) FROM modely WHERE channel_code = 7 GROUP BY region"),
    "where-measure": dict(
        requested_dimensions=["region"], requested_measures=["revenue"],
        filters=[LogicalFilter("debug_cost", "gt", 100)],
        raw_query="SELECT region, SUM(revenue) FROM modely WHERE debug_cost > 100 GROUP BY region"),
    "count-distinct": dict(
        requested_dimensions=[], requested_measures=["channel_code"],
        raw_query="SELECT COUNT(DISTINCT channel_code) FROM modely"),
    "order-by-only": dict(
        requested_dimensions=["region"], requested_measures=[],
        order_by=[("channel_code", "asc")],
        raw_query="SELECT region FROM modely ORDER BY channel_code"),
    "expression-only": dict(
        requested_dimensions=[], requested_measures=["revenue"],
        raw_query="SELECT SUM(revenue) FROM modely "
                  "WHERE LOWER(channel_code) = 'web' OR region = 'EU'"),
    "subquery": dict(
        requested_dimensions=[], requested_measures=[], has_complex_sql=True,
        raw_query="SELECT x FROM (SELECT channel_code AS x FROM modely) q"),
    "correlated-subquery": dict(
        requested_dimensions=[], requested_measures=[], has_complex_sql=True,
        raw_query="SELECT (SELECT channel_code) AS exposed FROM modely"),
    "cte-source-alias-collision": dict(
        requested_dimensions=[], requested_measures=[], has_complex_sql=True,
        raw_query="WITH m(channel_code) AS (SELECT 1) SELECT m.channel_code FROM modely m"),
    "cte-alias-shadow": dict(
        requested_dimensions=[], requested_measures=[], has_complex_sql=True,
        raw_query="WITH q AS (SELECT channel_code AS exposed FROM modely) "
                  "SELECT exposed AS channel_code FROM q"),
    "derived-alias-shadow": dict(
        requested_dimensions=[], requested_measures=[], has_complex_sql=True,
        raw_query="SELECT exposed AS channel_code FROM "
                  "(SELECT channel_code AS exposed FROM modely) q"),
    "where-alias-shadow": dict(
        requested_dimensions=["region"], requested_measures=[],
        raw_query="SELECT region AS channel_code FROM modely WHERE channel_code = 'web'"),
    "order-expression-alias-shadow": dict(
        requested_dimensions=["region"], requested_measures=[],
        raw_query="SELECT region AS channel_code FROM modely ORDER BY channel_code || 'x'"),
}


@pytest.mark.parametrize("shape", list(_EXPLICITLY_HIDDEN_QUERIES))
async def test_explicitly_hidden_field_is_refused_by_the_binder(shape):
    """Bug-11708: every clause that names an explicitly hidden field is refused.

    Test escape: the binder resolved explicitly hidden names through the
    Bug-5381 fallback maps for every caller. Guard: the real binder over a
    deployed shape with one explicitly hidden dimension and measure. Tier: T3.
    """
    patches = _patches(
        visible_dims=[VISIBLE_DIM], hidden_dims=[HIDDEN_DIM],
        visible_measures=[VISIBLE_MEASURE], hidden_measures=[HIDDEN_MEASURE],
        hidden_col_ids=HIDDEN_IDS,
    )
    with patches, pytest.raises(SemanticBindingError, match="requested columns are not available"):
        await bind_query_to_model(
            _query(**_EXPLICITLY_HIDDEN_QUERIES[shape]), AsyncMock(), include_hidden=False,
        )


@pytest.mark.parametrize("raw_query", [
    "SELECT (SELECT channel_code) AS exposed FROM modely",
    "WITH m(channel_code) AS (SELECT 1) SELECT m.channel_code FROM modely m",
])
async def test_technical_scope_may_bind_correlated_explicit_hidden_field(raw_query):
    """The supported Technical exception still applies after scoped resolution."""
    patches = _patches(
        visible_dims=[VISIBLE_DIM], hidden_dims=[HIDDEN_DIM],
        visible_measures=[VISIBLE_MEASURE], hidden_measures=[HIDDEN_MEASURE],
        hidden_col_ids=HIDDEN_IDS,
        # This is a deployed model: the technical hidden-field exception does
        # not waive physical-column containment, so publish the test schema.
        physical_columns_all={VISIBLE_DIM.name, HIDDEN_DIM.name},
    )
    with patches:
        bound = await bind_query_to_model(
            _query(requested_dimensions=[], requested_measures=[], has_complex_sql=True,
                   raw_query=raw_query),
            AsyncMock(), include_hidden=True,
        )
    assert bound is not None


@pytest.mark.parametrize("order", [False, True])
async def test_query_alias_named_like_a_hidden_field_is_not_refused(order):
    """An output alias the query defines is not a read of the hidden field."""
    patches = _patches(
        visible_dims=[VISIBLE_DIM], hidden_dims=[HIDDEN_DIM],
        visible_measures=[VISIBLE_MEASURE], hidden_measures=[],
        hidden_col_ids=HIDDEN_IDS,
    )
    with patches:
        bound = await bind_query_to_model(
            _query(requested_dimensions=["region"], requested_measures=[],
                   order_by=[("channel_code", "asc")] if order else [],
                   raw_query="SELECT region AS channel_code FROM modely"
                             + (" ORDER BY channel_code" if order else "")),
            AsyncMock(), include_hidden=False,
        )
    assert [d.name for d in bound.resolved_dimensions] == ["region"]


@pytest.mark.parametrize("measure_type", ["calculated", "composite"])
async def test_hidden_measure_without_a_column_is_refused_and_absent_from_star(measure_type):
    hidden = types.SimpleNamespace(
        id=label_id("measure-hidden-calc"), name="hidden_calc", default_agg="sum",
        is_additive=False, source_column_id=None, measure_type=measure_type,
        expression='measure("revenue") * 2', is_hidden=True, variant_kind=None,
    )
    patches = _patches(
        visible_dims=[VISIBLE_DIM], hidden_dims=[],
        visible_measures=[VISIBLE_MEASURE], hidden_measures=[hidden],
        hidden_col_ids=set(),
    )
    with patches:
        bound = await bind_query_to_model(
            _query(select_star=True, requested_dimensions=[], requested_measures=[],
                   raw_query="SELECT * FROM modely"),
            AsyncMock(), include_hidden=False,
        )
    assert "hidden_calc" not in {m.name for m in bound.resolved_measures}
    assert "revenue" in {m.name for m in bound.resolved_measures}

    with _patches(
        visible_dims=[VISIBLE_DIM], hidden_dims=[],
        visible_measures=[VISIBLE_MEASURE], hidden_measures=[hidden],
        hidden_col_ids=set(),
    ), pytest.raises(SemanticBindingError, match="requested columns are not available"):
        await bind_query_to_model(
            _query(requested_dimensions=[], requested_measures=["hidden_calc"],
                   raw_query="SELECT hidden_calc FROM modely"),
            AsyncMock(), include_hidden=False,
        )

    with _patches(
        visible_dims=[VISIBLE_DIM], hidden_dims=[],
        visible_measures=[VISIBLE_MEASURE], hidden_measures=[hidden],
        hidden_col_ids=set(),
    ):
        technical = await bind_query_to_model(
            _query(requested_dimensions=[], requested_measures=["hidden_calc"],
                   raw_query="SELECT hidden_calc FROM modely"),
            AsyncMock(), include_hidden=True,
        )
    assert "hidden_calc" in {m.name for m in technical.resolved_measures}


async def test_join_hidden_measure_resolves_by_explicit_name():
    """Bug-5381: a curation-hidden measure column binds by name."""
    patches = _patches(
        visible_dims=[VISIBLE_DIM], hidden_dims=[],
        visible_measures=[VISIBLE_MEASURE], hidden_measures=[HIDDEN_MEASURE],
        hidden_col_ids=HIDDEN_IDS, hidden_reason="join",
    )
    db = AsyncMock()
    with patches:
        bound = await bind_query_to_model(
            _query(requested_dimensions=[],
                   requested_measures=["debug_cost"],
                   raw_query="SELECT SUM(debug_cost) FROM modely"),
            db, include_hidden=False,
        )
    measure_names = {m.name for m in bound.resolved_measures}
    assert "debug_cost" in measure_names


async def test_select_star_still_hides_hidden_columns():
    """SELECT * must NOT include hidden columns when include_hidden=False."""
    patches = _patches(
        visible_dims=[VISIBLE_DIM], hidden_dims=[HIDDEN_DIM],
        visible_measures=[VISIBLE_MEASURE], hidden_measures=[HIDDEN_MEASURE],
        hidden_col_ids=HIDDEN_IDS,
    )
    db = AsyncMock()
    with patches:
        bound = await bind_query_to_model(
            _query(select_star=True, requested_dimensions=[],
                   requested_measures=[], raw_query="SELECT * FROM modely"),
            db, include_hidden=False,
        )
    assert bound.logical_query.has_complex_sql is False
    dim_names = {d.name for d in bound.resolved_dimensions}
    measure_names = {m.name for m in bound.resolved_measures}
    assert "channel_code" not in dim_names
    assert "debug_cost" not in measure_names
    assert "region" in dim_names
    assert "revenue" in measure_names


@pytest.mark.parametrize("data_type,connector,published", [
    ("timestamp with time zone", None, "timestamp with time zone"), ("numeric", None, "numeric"), (None, None, None),
    # Bug-18975: a SQL Server TIMESTAMP is a row version, not a point in time.
    ("timestamp", "sqlserver", "bytea"),
])
@pytest.mark.parametrize("shared_alias", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
async def test_validate_publishes_backing_type_for_logical_watermark_output(
    data_type, connector, published, shared_alias, reverse, monkeypatch,
):
    """Bug-11835/12000: every logical output is typed by its backing id.

    The unrelated hidden column narrows star to the logical output projection;
    it must not cause model-service to look for that name as a physical column.
    """
    from src.api.routes import ExecuteRequest, _handle_validate
    from test_field_compatibility_routes import _EmptyDB

    watermark = types.SimpleNamespace(name="last_updated", source_column_id="col-time")
    dimensions = [watermark]
    if shared_alias:
        dimensions.append(types.SimpleNamespace(name="update_alias", source_column_id="col-time"))
    if reverse:
        dimensions.reverse()
    other = types.SimpleNamespace(name="private_note", source_column_id="col-note")
    monkeypatch.setattr(
        "src.semantic.snapshot_resolver.deployed_table_connectors", AsyncMock(return_value={"table": connector}),
    )
    column = {"id": "col-time", "column_name": "updated_at", "data_type": data_type}
    with _patches(
        visible_dims=dimensions, hidden_dims=[other], visible_measures=[], hidden_measures=[],
        hidden_col_ids={"col-note"},
        columns_by_id={"col-time": column | ({"model_table_id": "table"} if connector else {})},
    ):
        for dim in dimensions:
            response = await _handle_validate(ExecuteRequest(
                model_id="model-1", protocol="jdbc", dialect="postgres", force_route="raw",
                raw_query=f'SELECT "{dim.name}" FROM "modely"',
            ), _EmptyDB())
            assert response.ok, response.errors
            assert response.requested_dimensions == [dim.name]
            assert response.dimension_types == ({dim.name: published} if published else {})
        star = await bind_query_to_model(_query(
            select_star=True, requested_dimensions=[], requested_measures=[],
            raw_query="SELECT * FROM modely",
        ), _EmptyDB())
        assert star.persona_narrowed_star
        assert {dim.name for dim in star.resolved_dimensions} == {dim.name for dim in dimensions}
        for dim in dimensions:
            assert star.dim_type_by_name.get(dim.name) == data_type


async def test_transparent_nested_star_stays_on_the_ordinary_bound_path():
    """A one-star wrapper remains transparent to the existing parser path."""
    from src.parsing.sql_parser import parse_sql_to_ir

    patches = _patches(
        visible_dims=[VISIBLE_DIM], hidden_dims=[HIDDEN_DIM],
        visible_measures=[VISIBLE_MEASURE], hidden_measures=[HIDDEN_MEASURE],
        hidden_col_ids=HIDDEN_IDS,
    )
    query = parse_sql_to_ir(
        "SELECT * FROM (SELECT * FROM modely) q", "model-1",
    )
    assert query.select_star is True
    assert query.has_complex_sql is False
    db = AsyncMock()
    with patches:
        bound = await bind_query_to_model(query, db, include_hidden=False)

    assert bound.logical_query.has_complex_sql is False
    assert bound.has_passthrough_expressions is False
    assert [d.name for d in bound.resolved_dimensions] == ["region"]
    assert [m.name for m in bound.resolved_measures] == ["revenue"]


async def test_complex_select_star_keeps_the_hidden_filtered_model_projection():
    """Passthrough stars reuse the ordinary curation-filtered projection."""
    patches = _patches(
        visible_dims=[VISIBLE_DIM], hidden_dims=[HIDDEN_DIM],
        visible_measures=[VISIBLE_MEASURE], hidden_measures=[HIDDEN_MEASURE],
        hidden_col_ids=HIDDEN_IDS,
    )
    db = AsyncMock()
    with patches:
        query = _query(
            select_star=True,
            requested_dimensions=[],
            requested_measures=[],
            raw_query="SELECT * FROM (SELECT * FROM modely) x",
            has_complex_sql=True,
        )
        bound = await bind_query_to_model(query, db, include_hidden=False)

    assert [d.name for d in bound.resolved_dimensions] == ["region"]
    assert [m.name for m in bound.resolved_measures] == ["revenue"]


# A derived table or CTE that names a field outside a persona's allow-list
# fails at binding over the persona's model: guarded on a real database by
# tests/integration/test_field_compatibility_persona_surface_real_postgres.py
# ::test_advanced_sql_under_an_allow_list_binds_over_the_personas_model.


async def test_technical_view_resolves_hidden_columns_directly():
    """With include_hidden=True, hidden columns resolve from the primary maps."""
    patches = _patches(
        visible_dims=[VISIBLE_DIM], hidden_dims=[HIDDEN_DIM],
        visible_measures=[VISIBLE_MEASURE], hidden_measures=[HIDDEN_MEASURE],
        hidden_col_ids=HIDDEN_IDS,
    )
    db = AsyncMock()
    with patches:
        bound = await bind_query_to_model(
            _query(requested_dimensions=["channel_code"],
                   requested_measures=["debug_cost"],
                   raw_query="SELECT channel_code, SUM(debug_cost) FROM modely"),
            db, include_hidden=True,
        )
    dim_names = {d.name for d in bound.resolved_dimensions}
    measure_names = {m.name for m in bound.resolved_measures}
    assert "channel_code" in dim_names
    assert "debug_cost" in measure_names


async def test_case_insensitive_hidden_dimension_resolves():
    """Bug-5381: case-insensitive fallback for curation-hidden columns in SELECT."""
    patches = _patches(
        visible_dims=[VISIBLE_DIM], hidden_dims=[HIDDEN_DIM],
        visible_measures=[VISIBLE_MEASURE], hidden_measures=[],
        hidden_col_ids=HIDDEN_IDS, hidden_reason="join",
    )
    db = AsyncMock()
    with patches:
        bound = await bind_query_to_model(
            _query(requested_dimensions=["CHANNEL_CODE"],
                   requested_measures=[],
                   raw_query="SELECT CHANNEL_CODE FROM modely"),
            db, include_hidden=False,
        )
    dim_names = {d.name for d in bound.resolved_dimensions}
    assert "channel_code" in dim_names


@pytest.mark.parametrize("statement", [
    "SELECT {field} FROM modely",
    "SELECT COUNT(*) FROM modely WHERE {field} = 'North'",
    "SELECT COUNT(*) FROM modely WHERE UPPER({field}) = 'NORTH'",
    "SELECT COUNT(*) FROM modely GROUP BY {field}",
    "SELECT COUNT({field}) FROM modely",
    "SELECT COUNT(*) FROM modely HAVING COUNT({field}) > 0",
    "SELECT region FROM modely ORDER BY {field}",
    "SELECT COUNT(*) FROM modely a JOIN modely b USING ({field})",
    "WITH areas AS (SELECT {field} FROM modely) SELECT * FROM areas",
])
async def test_published_field_names_bind_consistently(statement):
    """Bug-13638 / Bug-17700."""
    from src.parsing.sql_parser import parse_sql_to_ir

    dimension = types.SimpleNamespace(
        id="sales-region", name="Sales Region", source_column_id="region-source",
    )
    columns = {"region-source": {"column_name": "region_code", "data_type": "text"}}
    with _patches(
        visible_dims=[VISIBLE_DIM, dimension], hidden_dims=[],
        visible_measures=[], hidden_measures=[], hidden_col_ids=set(), columns_by_id=columns,
    ):
        with pytest.raises(SemanticBindingError, match="Use the published field name 'Sales Region'"):
            await bind_query_to_model(
                parse_sql_to_ir(statement.format(field="region_code"), "model-1"), AsyncMock(),
            )
        await bind_query_to_model(
            parse_sql_to_ir(statement.format(field='"Sales Region"'), "model-1"), AsyncMock(),
        )


@pytest.mark.parametrize("aggregate", [False, True], ids=["dimension", "aggregate-input"])
@pytest.mark.parametrize("physical_index", [False, True], ids=["no-physical-index", "physical-index"])
async def test_truly_unknown_column_still_raises(aggregate, physical_index):
    """Absent SELECT reads declare undefined_column, never merely syntax_error."""
    from src.ir.logical_query import UndefinedColumnBindingError
    from src.parsing.sql_parser import parse_sql_to_ir

    patches = _patches(
        visible_dims=[VISIBLE_DIM if physical_index else types.SimpleNamespace(
            name="attribute_dimension", source_column_id=None,
            user_defined_attribute_id="attribute-1",
        )],
        hidden_dims=[HIDDEN_DIM] if physical_index else [],
        visible_measures=[VISIBLE_MEASURE] if physical_index else [], hidden_measures=[],
        hidden_col_ids=HIDDEN_IDS,
    )
    sql = "SELECT " + ("SUM(does_not_exist)" if aggregate else "does_not_exist") + " FROM modely"
    db = AsyncMock()
    with patches:
        with pytest.raises(UndefinedColumnBindingError) as exc:
            await bind_query_to_model(
                parse_sql_to_ir(sql, "model-1"),
                db, include_hidden=False,
            )
    assert getattr(exc.value, "sqlstate", None) == "42703"


@pytest.mark.parametrize("aggregate", [False, True], ids=["dimension", "aggregate-input"])
@pytest.mark.parametrize("duplicate_kind", ["dimension", "measure"])
async def test_ambiguous_source_name_has_no_replacement_hint(aggregate, duplicate_kind):
    """An ambiguous existing name must not acquire absence metadata."""
    from src.parsing.sql_parser import parse_sql_to_ir

    dims = [types.SimpleNamespace(name=f"dim_{i}", source_column_id=f"dim-col-{i}")
            for i in range(2 if duplicate_kind == "dimension" else 1)]
    measures = [types.SimpleNamespace(name=f"measure_{i}", source_column_id=f"measure-col-{i}",
                                     default_agg="sum", is_additive=True)
                for i in range(2 if duplicate_kind == "measure" else 1)]
    columns = {obj.source_column_id: {"column_name": "shared_code", "data_type": "numeric"}
               for obj in (*dims, *measures)}
    sql = "SELECT " + ("SUM(shared_code)" if aggregate else "shared_code") + " FROM modely"
    with _patches(visible_dims=dims, hidden_dims=[], visible_measures=measures,
                  hidden_measures=[], hidden_col_ids=set(), columns_by_id=columns):
        with pytest.raises(SemanticBindingError) as exc:
            await bind_query_to_model(parse_sql_to_ir(sql, "model-1"), AsyncMock())
    assert type(exc.value) is SemanticBindingError
    assert str(exc.value) == "Source column name 'shared_code' is not accepted. Use a published field name from the model."
    assert getattr(exc.value, "sqlstate", None) is None


async def test_hidden_measure_in_where_resolves():
    """Bug-6087: a curation-hidden measure in a WHERE predicate must bind.

    Visible measures and curation-hidden dimensions are allowed in WHERE, so
    a curation-hidden measure must not be rejected as an unknown filter
    column (an explicitly hidden one is refused, Bug-11708)."""
    patches = _patches(
        visible_dims=[VISIBLE_DIM], hidden_dims=[],
        visible_measures=[VISIBLE_MEASURE], hidden_measures=[HIDDEN_MEASURE],
        hidden_col_ids=HIDDEN_IDS, hidden_reason="join",
    )
    db = AsyncMock()
    with patches:
        bound = await bind_query_to_model(
            _query(
                requested_dimensions=["region"],
                requested_measures=["revenue"],
                filters=[LogicalFilter("debug_cost", "gt", 100)],
                raw_query="SELECT region, SUM(revenue) FROM modely "
                          "WHERE debug_cost > 100 GROUP BY region",
            ),
            db, include_hidden=False,
        )
    filter_names = {f.dimension_name for f in bound.resolved_filters}
    assert "debug_cost" in filter_names


async def test_hidden_dim_where_literal_is_typed():
    """Bug-6088: a hidden dimension used in WHERE must have its source-column
    data type resolved into ``dim_type_by_name`` so the aggregate route can
    type the literal (previously only visible dims were typed, so a hidden-dim
    filter literal defaulted to string quoting and lost the aggregate match).

    F-003-05: type resolution now reads from deployed_shape.columns_by_id
    instead of live ModelColumn rows."""
    patches = _patches(
        visible_dims=[VISIBLE_DIM], hidden_dims=[HIDDEN_DIM],
        visible_measures=[VISIBLE_MEASURE], hidden_measures=[],
        hidden_col_ids=HIDDEN_IDS,
        columns_by_id={
            HIDDEN_COL_ID: {"id": HIDDEN_COL_ID, "column_name": "channel_code", "data_type": "integer"},
        },
        hidden_reason="join",
    )
    db = AsyncMock()
    with patches:
        bound = await bind_query_to_model(
            _query(
                requested_dimensions=["region"],
                requested_measures=["revenue"],
                filters=[LogicalFilter("channel_code", "eq", 7)],
                raw_query="SELECT region, SUM(revenue) FROM modely "
                          "WHERE channel_code = 7 GROUP BY region",
            ),
            db, include_hidden=False,
        )
    assert bound.dim_type_by_name.get("channel_code") == "integer"


@pytest.mark.parametrize("data_type,value", [("integer", "2"), ("numeric(30,12)", "1.000000000002")])
async def test_bug6980_shared_column_aliases_keep_filter_types(data_type, value):
    """Every admitted alias keeps the backing column's declared type."""

    dims = [types.SimpleNamespace(name=name, source_column_id="shared-key")
            for name in ("key", "key_alias")]
    with _patches(
        visible_dims=dims, hidden_dims=[], visible_measures=[], hidden_measures=[],
        hidden_col_ids=set(), columns_by_id={
            "shared-key": {"column_name": "source_key", "data_type": data_type},
        },
    ):
        bound = await bind_query_to_model(
            _query(requested_dimensions=["key"],
                   filters=[LogicalFilter("key", "gte", value)],
                   raw_query=f"SELECT key FROM modely WHERE key >= {value}"),
            AsyncMock(),
        )
    assert bound.dim_type_by_name == {"key": data_type, "key_alias": data_type}


async def test_hierarchy_level_dim_where_literal_is_typed():
    """Bug-6088 (regression guard): a hierarchy-level dimension used in WHERE
    must keep its data type in ``dim_type_by_name``. Hierarchy levels are
    merged into ``dimension_map`` but are NOT in ``_all_dim_map_for_filter``,
    so typing must iterate both maps — using only the latter would drop
    hierarchy-level typing and regress aggregate-route literal typing."""
    HLEVEL_COL_ID = str(label_id("col-hlevel"))
    hlevel = types.SimpleNamespace(
        name="fiscal_quarter", source_column_id=HLEVEL_COL_ID,
    )
    patches = _patches(
        visible_dims=[VISIBLE_DIM], hidden_dims=[],
        visible_measures=[VISIBLE_MEASURE], hidden_measures=[],
        hidden_col_ids=set(), hierarchy_levels=[hlevel],
        columns_by_id={
            HLEVEL_COL_ID: {"id": HLEVEL_COL_ID, "column_name": "fiscal_quarter", "data_type": "integer"},
        },
    )
    db = AsyncMock()
    with patches:
        bound = await bind_query_to_model(
            _query(
                requested_dimensions=["region"],
                requested_measures=["revenue"],
                filters=[LogicalFilter("fiscal_quarter", "eq", 3)],
                raw_query="SELECT region, SUM(revenue) FROM modely "
                          "WHERE fiscal_quarter = 3 GROUP BY region",
            ),
            db, include_hidden=False,
        )
    assert bound.dim_type_by_name.get("fiscal_quarter") == "integer"


async def test_attribute_backed_dim_where_literal_is_typed():
    """Bug-10733: a generated hierarchy level is a dimension keyed by a
    user-defined attribute, with no source column. Its type in
    ``dim_type_by_name`` is the attribute's declared output type from the
    deployed snapshot, so the aggregate route can prove an integer year/month
    predicate."""
    from src.api.routes import ExecuteRequest, _handle_validate
    from test_field_compatibility_routes import _EmptyDB

    year_dim = types.SimpleNamespace(
        name="business_date_year", source_column_id=None,
        user_defined_attribute_id="uda-year",
    )
    patches = _patches(
        visible_dims=[VISIBLE_DIM, year_dim], hidden_dims=[],
        visible_measures=[VISIBLE_MEASURE], hidden_measures=[],
        hidden_col_ids=set(),
    )
    db = AsyncMock()
    with patches as stack:
        from src.semantic import binder as _binder
        shape = await _binder.resolve_deployed_shape(None, None)
        shape.user_defined_attribute_rows = [
            {"id": "uda-year", "output_data_type": "integer"},
            {"id": "uda-other", "output_data_type": "string"},
        ]
        bound = await bind_query_to_model(
            _query(
                requested_dimensions=["region"],
                requested_measures=["revenue"],
                filters=[LogicalFilter("business_date_year", "eq", 2026)],
                raw_query="SELECT region, SUM(revenue) FROM modely "
                          "WHERE business_date_year = 2026 GROUP BY region",
            ),
            db, include_hidden=False,
        )
        validated = await _handle_validate(ExecuteRequest(
            model_id="model-1", protocol="jdbc", dialect="postgres", force_route="raw",
            raw_query="SELECT business_date_year AS report_year FROM modely",
        ), _EmptyDB())
    assert bound.dim_type_by_name.get("business_date_year") == "integer"
    assert bound.dim_type_by_name.get("region") == "text"
    assert validated.ok, validated.errors
    assert validated.dimension_types == {"business_date_year": "integer"}


async def test_cross_model_measure_id_only_raises():
    """Bug-6237: a measure carrying only ``cross_model_source_measure_id``
    (no model id) must fail loud as unresolved cross-model, not silently bind
    as a local measure (it has no local source column to render)."""
    cross_measure = types.SimpleNamespace(
        name="external_kpi", default_agg="sum", is_additive=True,
        source_column_id=None,
        cross_model_source_model_id=None,
        cross_model_source_measure_id="meas-in-other-model",
    )
    patches = _patches(
        visible_dims=[VISIBLE_DIM], hidden_dims=[],
        visible_measures=[VISIBLE_MEASURE, cross_measure], hidden_measures=[],
        hidden_col_ids=set(),
    )
    db = AsyncMock()
    with patches:
        with pytest.raises(CrossModelNotResolvedError):
            await bind_query_to_model(
                _query(
                    requested_dimensions=[],
                    requested_measures=["external_kpi"],
                    raw_query="SELECT SUM(external_kpi) FROM modely",
                ),
                db, include_hidden=False,
            )


async def test_hidden_dim_as_count_distinct_measure_resolves():
    """Bug-5381: COUNT(DISTINCT join_hidden_dim) resolves as a synthetic measure."""
    patches = _patches(
        visible_dims=[VISIBLE_DIM], hidden_dims=[HIDDEN_DIM],
        visible_measures=[VISIBLE_MEASURE], hidden_measures=[],
        hidden_col_ids=HIDDEN_IDS, hidden_reason="join",
    )
    db = AsyncMock()
    with patches:
        bound = await bind_query_to_model(
            _query(requested_dimensions=[],
                   requested_measures=["channel_code"],
                   raw_query="SELECT COUNT(DISTINCT channel_code) FROM modely"),
            db, include_hidden=False,
        )
    measure_names = {m.name for m in bound.resolved_measures}
    assert "channel_code" in measure_names

    assert next(m for m in bound.resolved_measures if m.name == "channel_code").is_query_only is True


async def test_bug10013_unknown_dimension_rejected_before_workload_logging():
    import src.logging.query_logger as qr_query_logger
    import src.api.query_parameters as qr_query_parameters
    import src.api.query_success_log as qr_query_success_log

    from fastapi import HTTPException
    from src.api import routes

    shape = _patches(
        visible_dims=[VISIBLE_DIM], hidden_dims=[HIDDEN_DIM],
        visible_measures=[VISIBLE_MEASURE], hidden_measures=[],
        hidden_col_ids=HIDDEN_IDS,
    )
    miss = AsyncMock()
    success = AsyncMock()
    with shape, patch.object(qr_query_parameters, "_bind_query_parameters", AsyncMock()), \
         patch.object(qr_query_logger, "log_query_miss", miss), \
         patch.object(qr_query_success_log, "record_query_success", success):
        with pytest.raises(HTTPException) as failure:
            await routes._handle_execute(
                routes.ExecuteRequest(model_id="model-1", protocol="jdbc",
                    raw_query="SELECT non_existing_dimension FROM modely"),
                AsyncMock(), user_identity="app@example.com",
            )
    assert failure.value.status_code == 422
    assert failure.value.detail["sqlstate"] == "42703"
    miss.assert_not_awaited()
    success.assert_not_awaited()


class _BindReached(Exception):
    pass


@pytest.mark.parametrize("caller, expected", [
    ("build", True), ("user", False), ("other_service", False),
])
async def test_only_the_internal_build_identity_binds_hidden_fields(caller, expected):
    """Bug-11708: Tessallite's own aggregate build is not a user query.

    Test escape: after the binder refused explicitly hidden names, aggregate
    builds naming a hidden source column (a distinct count over a hidden id)
    failed on the live stack. Guard: /explain binds hidden fields only for the
    internal refresh identity that asks; a user's request flag never does.
    Tier: T3.
    """
    import src.api.query_parameters as qr_query_parameters

    from src.api import routes
    from shared.auth.middleware import CurrentServiceUser, CurrentUser
    from shared.auth.service_principal import SCOPE_KPI_QUERY_EXECUTE, SCOPE_POCKET_REFRESH

    if caller == "user":
        user = CurrentUser(user_id="u", tenant_id="t", email="u@example.test", role="admin")
    else:
        scope = SCOPE_POCKET_REFRESH if caller == "build" else SCOPE_KPI_QUERY_EXECUTE
        user = CurrentServiceUser(principal="p", tenant_id="t", role="system_admin", scopes=[scope])
    seen = {}

    async def _bind(*_args, **kwargs):
        seen["include_hidden"] = kwargs.get("include_hidden")
        raise _BindReached

    body = routes.ExecuteRequest(
        model_id="model-1", raw_query="SELECT COUNT(DISTINCT customer_id) FROM modely",
        protocol="jdbc", include_hidden=True,
    )
    with (
        patch.object(qr_query_parameters, "_bind_query_parameters", new=AsyncMock()),
        patch('src.security.persona_gate.bind_query_with_persona_surface', new=_bind),
        pytest.raises(_BindReached),
    ):
        await routes._handle_explain(body, AsyncMock(), current_user=user)
    assert seen["include_hidden"] is expected


@pytest.mark.parametrize("internal_build", [False, True])
@pytest.mark.parametrize("canonical_sql", [False, True])
async def test_explain_carries_build_evidence_for_the_sql_it_rendered(internal_build, canonical_sql):
    import src.api.composed_query as qr_composed_query
    import src.api.query_parameters as qr_query_parameters

    from conftest import make_bound_query
    from shared.artifact_target_binding import has_current_function_semantics
    from shared.auth.middleware import CurrentServiceUser, CurrentUser
    from shared.auth.service_principal import SCOPE_POCKET_REFRESH
    from src.api import routes
    from src.ir.logical_query import RouteDecision

    if internal_build:
        user = CurrentServiceUser(
            principal="named-query-refresh", tenant_id="t", role="tenant_admin", scopes=[SCOPE_POCKET_REFRESH],
        )
    else:
        user = CurrentUser(user_id="u", tenant_id="t", email="u@example.test", role="admin")
    bound = make_bound_query([], [])
    bound.deployed_shape = types.SimpleNamespace(columns_by_id={
        "selected": {"model_table_id": "fact", "column_name": "Value", "data_type": "INTEGER"},
        "unused": {"model_table_id": "unused", "column_name": "Other", "data_type": "VARCHAR"},
    })
    bound.source_evidence.rendered_source_tables = {
        "fact": types.SimpleNamespace(physical_name="analytics.Inputs"),
    }
    prepared = types.SimpleNamespace(bound=bound, persona=None, field_compatibility=None)
    decision = RouteDecision(
        route_type="source", rewritten_query='SELECT SUM("Value") FROM "analytics"."Inputs"',
        reason="forced source", aggregate_id=None, pocket_id=None,
    )
    body = routes.ExecuteRequest(
        model_id="model-1", raw_query="SELECT SUM(amount) FROM modely", protocol="jdbc",
        include_hidden=canonical_sql, canonical_sql=canonical_sql, force_route="source",
    )
    with (
        patch.object(qr_query_parameters, "_bind_query_parameters", new=AsyncMock()),
        patch.object(qr_composed_query, "_prepare_composed_request", new=AsyncMock(return_value=(None, None))),
        patch.object(routes._owner_api_governed_query, "_prepare_governed_query", new=AsyncMock(return_value=prepared)),
        patch.object(routes._owner_api_governed_query, "_route_prepared_query", new=AsyncMock(return_value=decision)),
    ):
        response = await routes._handle_explain(body, AsyncMock(), current_user=user, include_trace=False)

    wire = response.model_dump()
    if internal_build and canonical_sql:
        assert wire["materialization_source_schema"] == {"analytics": {"Inputs": {"Value": "INTEGER"}}}
    else:
        assert "materialization_source_schema" not in wire
    assert has_current_function_semantics(wire) is (internal_build and not canonical_sql)
    assert ("named_query_population_contract_version" in wire) is (
        internal_build and not canonical_sql
    )


@pytest.mark.parametrize("names", [("KeyA", "KeyZ"), ("KeyZ", "KeyA")])
async def test_shared_source_key_preserves_each_dimension_alias_type(names):
    """F2 self-check: a later alias must not erase a preview key's bound type."""
    from src.api.routes import _execute_dimension_types
    from src.parsing.sql_parser import parse_sql_to_ir

    dimensions = [types.SimpleNamespace(name=name, source_column_id="shared-key") for name in names]
    with _patches(
        visible_dims=dimensions, hidden_dims=[], visible_measures=[], hidden_measures=[],
        hidden_col_ids=set(), columns_by_id={"shared-key": {
            "id": "shared-key", "column_name": "physical_key", "data_type": "NUMERIC(60,30)",
        }},
    ):
        bound = await bind_query_to_model(
            parse_sql_to_ir('SELECT DISTINCT "KeyA" AS "Alias" FROM modely', "model-1"),
            AsyncMock(), include_hidden=False,
        )
    assert bound.dim_type_by_name["KeyA"] == "NUMERIC(60,30)"
    assert bound.dim_type_by_name["KeyZ"] == "NUMERIC(60,30)"
    assert await _execute_dimension_types(bound, ["Alias"], AsyncMock()) == {"Alias": "NUMERIC(60,30)"}


@pytest.mark.parametrize(
    ("connector", "dialect", "should_pin"),
    [
        ("bigquery", "bigquery", True),
        ("snowflake", "snowflake", True),
        ("databricks", "spark", True),
        # Bug-19699: each table at its own last commit; a table without one is no proof.
        ("databricks", "spark", "commits"),
        ("databricks", "spark", "missing commit"),
        ("hadoop_spark", "spark", False),
    ],
)
async def test_explain_applies_historical_read_before_single_dialect_render(
    connector, dialect, should_pin,
):
    """Governed refresh /explain pins physical source reads before rendering once
    to the target dialect and reports structured pinned table identities."""
    from datetime import datetime, timezone
    import sqlglot
    from conftest import make_bound_query
    from shared.auth.middleware import CurrentServiceUser, CurrentUser
    from shared.auth.service_principal import SCOPE_POCKET_REFRESH
    from shared.source_snapshot import SourceMoment
    from shared.tests.historical_reads import physical_reads, read_instant
    from src.api import composed_query as qr_composed_query
    from src.api import query_parameters as qr_query_parameters
    from src.api import routes
    from src.ir.logical_query import RouteDecision
    from src.rewrite.dialects import render_tree_for_dialect

    moment = datetime(2026, 12, 14, 10, 0, 0, 123456, tzinfo=timezone.utc)
    canonical_sql = (
        'WITH recent AS (SELECT "k", "amount" FROM "p"."d"."orders") '
        'SELECT "c"."region", SUM("r"."amount") * 2 AS "double_total" '
        'FROM "p"."d"."customers" AS "c" '
        'JOIN recent AS "r" ON "c"."k" = "r"."k" '
        'GROUP BY "c"."region"'
    )

    commits = {
        ("p", "d", "orders"): datetime(2026, 12, 13, 9, 0, 0, 5000, tzinfo=timezone.utc),
        ("p", "d", "customers"): datetime(2026, 3, 1, 7, 0, tzinfo=timezone.utc),
    }
    if should_pin == "missing commit":
        del commits["p", "d", "customers"]
    source_moment = SourceMoment(moment, commits if isinstance(should_pin, str) else None)
    should_pin = should_pin in (True, "commits")

    async def _fake_route(preparation, body, db, **kwargs):
        tree = sqlglot.parse_one(canonical_sql, read="postgres")
        rendered = render_tree_for_dialect(tree, dialect, pg_canonical=True)
        preparation.bound.source_evidence.rendered_source_tables = {
            "t1": types.SimpleNamespace(physical_name="p.d.orders", data_source_id="src-1"),
            "t2": types.SimpleNamespace(physical_name="p.d.customers", data_source_id="src-1"),
        }
        return RouteDecision(
            route_type="source",
            rewritten_query=rendered,
            reason="forced source",
            aggregate_id=None,
            pocket_id=None,
        )

    bound = make_bound_query([], [])
    prepared = types.SimpleNamespace(bound=bound, persona=None, field_compatibility=None)
    service_user = CurrentServiceUser(
        principal="pocket-refresh", tenant_id="t", role="system_admin", scopes=[SCOPE_POCKET_REFRESH],
    )
    body = routes.ExecuteRequest(
        model_id="model-1",
        raw_query="SELECT region, SUM(amount) FROM modely GROUP BY region",
        protocol="jdbc",
        force_route="source",
        **source_moment.compile_fields(),
    )
    with (
        patch.object(qr_query_parameters, "_bind_query_parameters", new=AsyncMock()),
        patch.object(qr_composed_query, "_prepare_composed_request", new=AsyncMock(return_value=(None, None))),
        patch.object(routes._owner_api_governed_query, "_prepare_governed_query", new=AsyncMock(return_value=prepared)),
        patch.object(routes._owner_api_governed_query, "_route_prepared_query", side_effect=_fake_route),
        patch(
            "src.rewrite.dialect_resolution.model_source_connection_types",
            new=AsyncMock(return_value=(("src-1", connector),)),
        ),
    ):
        response = await routes._handle_explain(body, AsyncMock(), current_user=service_user, include_trace=False)

    relations = {("p", "d", "customers"), ("p", "d", "orders")}
    if should_pin and source_moment.table_commits:
        reads = physical_reads(sqlglot.parse_one(response.rewritten_query, read=dialect))
        assert {tuple(p.name for p in table.parts): read_instant(table) for table in reads} == commits
    else:
        checked_source_query(response.rewritten_query, dialect, relations, moment if should_pin else None)
    wire = response.model_dump()
    if should_pin:
        assert wire["historical_read_applied"] is True
        assert sorted(wire["historical_read_tables"]) == [["p", "d", "customers"], ["p", "d", "orders"]]
    else:
        assert wire["historical_read_applied"] is False
        assert "historical_read_tables" not in wire

    # Public users cannot trigger or see service-only historical-read compile fields.
    public_user = CurrentUser(user_id="u", tenant_id="t", email="u@example.test", role="admin")
    with (
        patch.object(qr_query_parameters, "_bind_query_parameters", new=AsyncMock()),
        patch.object(qr_composed_query, "_prepare_composed_request", new=AsyncMock(return_value=(None, None))),
        patch.object(routes._owner_api_governed_query, "_prepare_governed_query", new=AsyncMock(return_value=prepared)),
        patch.object(routes._owner_api_governed_query, "_route_prepared_query", side_effect=_fake_route),
        patch(
            "src.rewrite.dialect_resolution.model_source_connection_types",
            new=AsyncMock(return_value=(("src-1", connector),)),
        ),
    ):
        public_response = await routes._handle_explain(body, AsyncMock(), current_user=public_user, include_trace=False)

    public_wire = public_response.model_dump()
    assert "historical_read_applied" not in public_wire
    assert "historical_read_tables" not in public_wire
    checked_source_query(public_response.rewritten_query, dialect, relations, None)


async def test_explain_historical_read_fails_closed_when_rls_predicate_reads_table():
    """A row-security mapping subquery invalidates historical pinning and reroutes
    cleanly to the ordinary unpinned governed query."""
    from datetime import datetime, timezone
    import sqlglot
    from conftest import make_bound_query
    from shared.auth.middleware import CurrentServiceUser
    from shared.auth.service_principal import SCOPE_POCKET_REFRESH
    from src.api import composed_query as qr_composed_query
    from src.api import query_parameters as qr_query_parameters
    from src.api import routes
    from src.ir.logical_query import RouteDecision
    from src.rewrite.dialects import render_predicate_for_dialect, render_tree_for_dialect

    moment = datetime(2026, 12, 14, 10, 0, 0, 123456, tzinfo=timezone.utc)
    canonical_sql = 'SELECT "o"."region" FROM "p"."d"."orders" AS "o"'
    compiled_predicate = types.SimpleNamespace(
        sql_expression="`region` IN (SELECT `val` FROM `p`.`d`.`rls_map`)",
        compile_connector="bigquery",
        security_dimension_columns=("region",),
        numeric_cast_targets=(),
        floating_cast_widths=(),
        native_cast_types=(),
        source_dialect="bigquery",
    )

    async def _fake_route(preparation, body, db, **kwargs):
        tree = sqlglot.parse_one(canonical_sql, read="postgres")
        rendered = render_tree_for_dialect(tree, "bigquery", pg_canonical=True)
        render_predicate_for_dialect(compiled_predicate, "bigquery")
        return RouteDecision(
            route_type="source",
            rewritten_query=rendered,
            reason="forced source",
            aggregate_id=None,
            pocket_id=None,
        )

    bound = make_bound_query([], [])
    prepared = types.SimpleNamespace(bound=bound, persona=None, field_compatibility=None)
    service_user = CurrentServiceUser(
        principal="pocket-refresh", tenant_id="t", role="system_admin", scopes=[SCOPE_POCKET_REFRESH],
    )
    body = routes.ExecuteRequest(
        model_id="model-1",
        raw_query="SELECT region FROM modely",
        protocol="jdbc",
        force_route="source",
        historical_read_as_of=moment,
    )
    with (
        patch.object(qr_query_parameters, "_bind_query_parameters", new=AsyncMock()),
        patch.object(qr_composed_query, "_prepare_composed_request", new=AsyncMock(return_value=(None, None))),
        patch.object(routes._owner_api_governed_query, "_prepare_governed_query", new=AsyncMock(return_value=prepared)),
        patch.object(routes._owner_api_governed_query, "_route_prepared_query", side_effect=_fake_route),
        patch(
            "src.rewrite.dialect_resolution.model_source_connection_types",
            new=AsyncMock(return_value=(("src-1", "bigquery"),)),
        ),
    ):
        response = await routes._handle_explain(body, AsyncMock(), current_user=service_user, include_trace=False)

    assert response.historical_read_applied is False
    assert response.historical_read_tables is None
    checked_source_query(response.rewritten_query, "bigquery", {("p", "d", "orders")}, None)
