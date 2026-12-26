"""Regression coverage for target-only KPI cache dependency invalidation."""
from __future__ import annotations

import types
from unittest.mock import AsyncMock, patch

import pytest
from .result_fakes import FakeScalarResult

from src.kpi_cache import get_kpi_cache
from src.api.kpis import (
    _dependent_kpi_ids,
    _kpi_dependency_cache_version,
    undeploy_kpi,
)

from .conftest import TEST_TENANT, async_gen_from, make_mock_db, make_model
from shared.db.models import KPI, Model
from shared.semantic.kpi_dependency import extract_kpi_references
from .test_kpi_composite_indicators import PREFIX, _kpi, _version_with_kpis


class _Result:
    def __init__(self, items=(), single=None):
        self._items = list(items)
        self._single = single

    def __iter__(self):
        return iter(self._items)

    def scalars(self):
        return FakeScalarResult(self._items)

    def all(self):
        return list(self._items)

    def scalar_one_or_none(self):
        return self._single


def _target_only_chain():
    target = _kpi(name="Target Root", expression="literal(10)")
    consumer = _kpi(name="Target Consumer", expression="literal(20)")
    consumer.target_type = "expression"
    consumer.target_expression = 'kpi("Target Root")'
    transitive = _kpi(name="Target Transitive", expression="literal(30)")
    transitive.target_type = "expression"
    transitive.target_expression = 'kpi("Target Consumer")'
    unrelated = _kpi(name="Unrelated", expression="literal(40)")
    return target, consumer, transitive, unrelated


def _composite_ownership_chain():
    parent = _kpi(
        name="Ownership Composite", kpi_type="composite", expression="literal(0)",
    )
    child = _kpi(
        name="Ownership Child", expression="literal(50)",
        parent_kpi_id=parent.id, target_value=100.0,
    )
    consumer = _kpi(
        name="Ownership Consumer", expression='kpi("Ownership Composite")',
    )
    unrelated = _kpi(name="Ownership Unrelated", expression="literal(40)")
    return parent, child, consumer, unrelated


def _reassigned_ownership_chain():
    old_parent = _kpi(
        name="Old Composite", kpi_type="composite", expression="literal(0)",
    )
    new_parent = _kpi(
        name="New Composite", kpi_type="composite", expression="literal(0)",
    )
    child = _kpi(
        name="Moved Child", expression="literal(50)",
        parent_kpi_id=old_parent.id, target_value=100.0,
    )
    old_consumer = _kpi(name="Old Consumer", expression='kpi("Old Composite")')
    new_consumer = _kpi(name="New Consumer", expression='kpi("New Composite")')
    return old_parent, new_parent, child, old_consumer, new_consumer


def _warm_single_and_batch_entries(*kpis):
    """Warm the shared cache slots used by single and batch evaluation paths."""
    cache = get_kpi_cache()
    cache.clear()
    for kpi in kpis:
        cache.put(
            TEST_TENANT, kpi.model_id, kpi.id, "single",
            calc_agg_mode="automatic", definition_version="single-v1",
        )
        cache.put(
            TEST_TENANT, kpi.model_id, kpi.id, "batch",
            calc_agg_mode="aggregate_first", definition_version="batch-v1",
        )
    return cache


def _assert_entries_evicted(cache, *kpis):
    for kpi in kpis:
        assert cache.get(
            TEST_TENANT, kpi.model_id, kpi.id,
            calc_agg_mode="automatic", definition_version="single-v1",
        ) is None
        assert cache.get(
            TEST_TENANT, kpi.model_id, kpi.id,
            calc_agg_mode="aggregate_first", definition_version="batch-v1",
        ) is None


def _mutation_db(target, all_kpis, *, version=None):
    db = make_mock_db()
    model = make_model(model_id=target.model_id)
    by_id = {kpi.id: kpi for kpi in all_kpis}
    db.get = AsyncMock(side_effect=lambda cls, row_id: model if cls is Model else by_id.get(row_id))
    # Bug-8945: scope checks (ensure_ref_in_model) now run through db.execute
    # and call .scalars().one_or_none(). The scope check's JOIN targets a
    # single row by primary key; the cycle-detection and dependency queries
    # return all KPIs. Detect scope check queries by their JOIN on models.

    async def execute(stmt, *args, **kwargs):
        stmt_str = str(stmt)
        if "kpi_versions" in stmt_str:
            return _Result(single=version)
        # A scope check JOIN on models returns a single row for the target.
        if "models" in stmt_str and "project_id" in stmt_str:
            return _Result([target])
        columns = getattr(stmt, "column_descriptions", [])
        if columns and all(c["entity"] is KPI and c["expr"] is not KPI for c in columns):
            # The dependency validator reads definition columns as rows.
            return _Result([tuple(getattr(kpi, c["name"]) for c in columns) for kpi in all_kpis])
        return _Result(all_kpis)

    db.execute = AsyncMock(side_effect=execute)
    return db


def test_deployed_composite_cache_identity_tracks_child_publication():
    parent, child, consumer, _unrelated = _composite_ownership_chain()
    parent.kpi_type = "composite"
    child.is_deployed = True
    by_id = {kpi.id: kpi for kpi in (parent, child, consumer)}
    by_name = {kpi.name: kpi for kpi in by_id.values()}

    before = _kpi_dependency_cache_version(
        parent, by_name, by_id, "version:epoch", include_publication=True,
    )
    child.is_deployed = False
    after = _kpi_dependency_cache_version(
        parent, by_name, by_id, "version:epoch", include_publication=True,
    )

    assert before != after


def test_reverse_closure_is_independent_of_db_row_order():
    leaf = _kpi(name="C", expression="literal(1)")
    middle = _kpi(name="B", expression='kpi("C")')
    consumer = _kpi(name="A", expression='kpi("B")')
    expected = {leaf.id, middle.id, consumer.id}

    assert set(_dependent_kpi_ids([consumer, middle, leaf], leaf.id, {"C"})) == expected
    assert set(_dependent_kpi_ids([leaf, middle, consumer], leaf.id, {"C"})) == expected


@pytest.mark.asyncio
async def test_child_create_evicts_composite_owner_and_transitive_single_batch_entries(client):
    """Creating a child must invalidate a parent warmed before the child existed."""
    parent, child, consumer, unrelated = _composite_ownership_chain()
    cache = _warm_single_and_batch_entries(parent, consumer, unrelated)
    db = make_mock_db()
    db.get = AsyncMock(return_value=parent)
    # Bug-8945: the parent_kpi_id scope check (ensure_ref_in_model) now runs
    # through db.execute with a scoped SELECT that JOINs on models. The scope
    # check expects one_or_none; cycle-detection queries return all KPIs.
    _scope_result = _Result([parent])
    _full_result = _Result([parent, child, consumer, unrelated])

    async def _smart_execute(stmt, *args, **kwargs):
        stmt_str = str(stmt)
        if "models" in stmt_str and "project_id" in stmt_str:
            return _scope_result
        return _full_result

    db.execute = AsyncMock(side_effect=_smart_execute)

    async def refresh_created(created):
        for attr, value in vars(child).items():
            setattr(created, attr, value)

    db.refresh = AsyncMock(side_effect=refresh_created)

    try:
        with (
            patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
            patch("src.api.kpis.acquire_model_definition_lock", new_callable=AsyncMock),
            patch("src.api.kpis._create_kpi_version", new_callable=AsyncMock),
            patch("src.api.kpis.audit_required", new_callable=AsyncMock),
            patch("src.api.kpis._validate_kpi_expression", new_callable=AsyncMock, return_value=None),
            patch("src.api.kpis._check_expression_cycles", new_callable=AsyncMock, return_value=[]),
        ):
            response = await client.post(
                PREFIX,
                json={
                    "name": child.name,
                    "expression": child.expression,
                    "parent_kpi_id": str(parent.id),
                    "target_type": "static",
                    "target_value": 100.0,
                    "weight": child.weight,
                },
            )

        assert response.status_code == 201
        _assert_entries_evicted(cache, parent, consumer)
        assert cache.get(
            TEST_TENANT, unrelated.model_id, unrelated.id,
            calc_agg_mode="aggregate_first", definition_version="batch-v1",
        ) == "batch"
    finally:
        cache.clear()


@pytest.mark.asyncio
async def test_undeploy_evicts_composite_and_transitive_cache_entries():
    from src.auth.middleware import CurrentUser

    parent, child, consumer, unrelated = _composite_ownership_chain()
    child.is_deployed = True
    cache = _warm_single_and_batch_entries(parent, child, consumer, unrelated)
    db = make_mock_db()
    db.get = AsyncMock(return_value=child)
    db.execute = AsyncMock(return_value=_Result([parent, child, consumer, unrelated]))
    user = CurrentUser(
        user_id="builder@example.com", tenant_id=TEST_TENANT,
        email="builder@example.com", role="modeler",
    )

    try:
        with (
            patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
            patch("src.api.kpis.acquire_model_definition_lock", new_callable=AsyncMock),
            patch("src.api.kpis.audit_required", new_callable=AsyncMock),
        ):
            response = await undeploy_kpi(
                model_id=child.model_id, kpi_id=child.id, current_user=user,
            )

        assert response.id == child.id
        _assert_entries_evicted(cache, parent, child, consumer)
        assert cache.get(
            TEST_TENANT, unrelated.model_id, unrelated.id,
            calc_agg_mode="automatic", definition_version="single-v1",
        ) == "single"
    finally:
        cache.clear()


@pytest.mark.asyncio
async def test_update_evicts_target_only_transitive_single_and_batch_entries(client):
    target, consumer, transitive, unrelated = _target_only_chain()
    cache = _warm_single_and_batch_entries(consumer, transitive, unrelated)
    db = _mutation_db(target, [target, consumer, transitive, unrelated])

    try:
        with (
            patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
            patch("src.api.kpis.acquire_model_definition_lock", new_callable=AsyncMock),
            patch("src.api.kpis._create_kpi_version", new_callable=AsyncMock),
            patch("src.api.kpis.audit_required", new_callable=AsyncMock),
            patch("src.api.kpis._validate_kpi_expression", new_callable=AsyncMock, return_value=None),
            patch("src.api.kpis._check_expression_cycles", new_callable=AsyncMock, return_value=[]),
        ):
            # The root gains an expression target: a stored change. A target
            # expression without its target type is not kept, so it would be
            # a save that changes nothing and evicts nothing.
            response = await client.patch(
                f"{PREFIX}/{target.id}",
                json={"target_type": "expression", "target_expression": "literal(11)"},
            )

        assert response.status_code == 200
        assert response.json()["content_changed"] is True
        _assert_entries_evicted(cache, consumer, transitive)
        assert cache.get(
            TEST_TENANT, unrelated.model_id, unrelated.id,
            calc_agg_mode="automatic", definition_version="single-v1",
        ) == "single"
    finally:
        cache.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["target", "guided", "published", "unpublished", "unpublished_with_peer"])
async def test_delete_is_refused_while_another_kpi_refers_to_it(client, source):
    target, consumer, transitive, unrelated = _target_only_chain()
    if source != "target":
        consumer = _kpi(name="Adjusted Score", expression="literal(11)")
        consumer.business_definition = {
            "builder": "business_kpi", "version": 1,
            "formula": {"type": "composite_score", "components": [{"kpi_name": target.name, "weight": 1.0}]},
        }
    rows = [target, consumer]
    if source == "target":
        rows.extend([transitive, unrelated])
    elif source == "unpublished_with_peer":
        unrelated.is_deployed = True
        rows.append(unrelated)
    db = _mutation_db(target, rows)
    snapshot = None
    if source not in ("target", "guided"):
        model = await db.get(Model, target.model_id)
        target.is_deployed = True
        consumer.is_deployed = source == "published"
        version = _version_with_kpis(rows)
        model.deployed_version_id = version.id
        snapshot = version.snapshot_json
        consumer.business_definition = None
        target.name = "Draft Root"

    with (
        patch("src.kpi_deploy_resolver._load_deployed_snapshot", return_value=snapshot),
        patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
        patch("src.api.kpis.acquire_model_definition_lock", new_callable=AsyncMock),
        patch("src.api.kpis.audit_required", new_callable=AsyncMock),
        patch("src.api.kpis.purge_entity_soft_references", new_callable=AsyncMock),
    ):
        response = await client.delete(f"{PREFIX}/{target.id}")

    assert response.status_code == 409
    assert consumer.name in response.json()["detail"]
    if snapshot is not None:
        assert "deployed model" in response.json()["detail"]
    db.delete.assert_not_awaited()
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["update", "revert"])
@pytest.mark.parametrize("new_name", ["Revenue Target", 'Revenue "Target"'])
async def test_rename_rewrites_every_kpi_reference_to_the_renamed_kpi(client, route, new_name):
    """A renamed KPI keeps the references of other KPIs resolving."""
    target, consumer, transitive, unrelated = _target_only_chain()
    consumer.expression = 'kpi(("Target Root")) * literal(2)'
    guided = _kpi(name="Guided Score", expression='(literal(1.0) * kpi("Target Root"))')
    guided.business_definition = {
        "builder": "business_kpi", "version": 1,
        "formula": {"type": "composite_score", "components": [{"kpi_name": "Target Root", "weight": 1.0}]},
    }
    consumer.target_type = "prior_period"
    consumer.target_period = "month"
    consumer.business_definition = {
        "target": {"type": consumer.target_type, "expression": consumer.target_expression, "period": "month"},
        "_compiled": {"target_expression": consumer.target_expression},
    }
    version = types.SimpleNamespace(snapshot={
        "name": new_name, "business_definition": None,
        "target_type": "expression", "target_expression": "literal(11)",
    })
    db = _mutation_db(target, [target, consumer, transitive, unrelated, guided], version=version)

    with (
        patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
        patch("src.api.kpis.acquire_model_definition_lock", new_callable=AsyncMock),
        patch("src.api.kpis._create_kpi_version", new_callable=AsyncMock),
        patch("src.api.kpis.audit_required", new_callable=AsyncMock),
        patch("src.api.kpis._validate_kpi_expression", new_callable=AsyncMock, return_value=None),
    ):
        if route == "update":
            response = await client.patch(f"{PREFIX}/{target.id}", json={"name": new_name})
        else:
            response = await client.post(f"{PREFIX}/{target.id}/versions/1/revert")

    assert response.status_code == 200
    assert target.name == new_name
    assert extract_kpi_references(consumer.expression) == {new_name}
    assert extract_kpi_references(consumer.target_expression) == {new_name}
    assert consumer.business_definition["target"]["expression"] == consumer.target_expression
    assert consumer.business_definition["_compiled"]["target_expression"] == consumer.target_expression
    assert transitive.target_expression == 'kpi("Target Consumer")'
    assert extract_kpi_references(guided.expression) == {new_name}
    assert guided.business_definition["formula"]["components"][0]["kpi_name"] == new_name
    db.commit.assert_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["update", "revert"])
@pytest.mark.parametrize("reference", ["value", "target", "old_name"])
async def test_rename_is_checked_on_the_graph_its_reference_rewrite_produces(client, route, reference):
    """Bug-14557, Bug-18486: renaming a KPI while pointing it at a KPI that
    refers to it is a dependency cycle once that reference is rewritten, as is
    the renamed KPI naming itself by its old name. Either is refused before
    any write, and both definitions stay as they were."""
    base = _kpi(name="Base KPI", expression="literal(10)")
    dependent = _kpi(name="Dependent KPI", expression='kpi("Base KPI") + literal(1)')
    if reference == "target":
        dependent.expression = "literal(5)"
        dependent.target_type = "expression"
        dependent.target_expression = 'kpi("Base KPI")'
    edit = {
        "name": "Renamed KPI",
        "expression": 'kpi("Base KPI") + literal(1)' if reference == "old_name" else 'kpi("Dependent KPI")',
    }
    original = [(k.name, k.expression, k.target_expression) for k in (base, dependent)]
    version = types.SimpleNamespace(snapshot={**edit, "business_definition": None})
    db = _mutation_db(base, [base, dependent], version=version)

    with (
        patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
        patch("src.api.kpis.acquire_model_definition_lock", new_callable=AsyncMock),
        patch("src.api.kpis._create_kpi_version", new_callable=AsyncMock),
        patch("src.api.kpis.audit_required", new_callable=AsyncMock),
        patch("src.api.kpis._validate_kpi_expression", new_callable=AsyncMock, return_value=None),
    ):
        if route == "update":
            response = await client.patch(f"{PREFIX}/{base.id}", json=edit)
        else:
            response = await client.post(f"{PREFIX}/{base.id}/versions/1/revert")

    assert response.status_code == 400
    assert response.json()["detail"]["cycles"]
    assert [(k.name, k.expression, k.target_expression) for k in (base, dependent)] == original
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_revert_evicts_target_only_transitive_single_and_batch_entries(client):
    target, consumer, transitive, unrelated = _target_only_chain()
    cache = _warm_single_and_batch_entries(consumer, transitive, unrelated)
    version = types.SimpleNamespace(
        snapshot={"business_definition": None, "target_type": "expression", "target_expression": "literal(11)"},
    )
    db = _mutation_db(
        target, [target, consumer, transitive, unrelated], version=version,
    )

    try:
        with (
            patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
            patch("src.api.kpis.acquire_model_definition_lock", new_callable=AsyncMock),
            patch("src.api.kpis._create_kpi_version", new_callable=AsyncMock),
            patch("src.api.kpis.audit_required", new_callable=AsyncMock),
            patch("src.api.kpis._check_expression_cycles", new_callable=AsyncMock, return_value=[]),
            patch("src.api.kpis._validate_kpi_expression", new_callable=AsyncMock, return_value=None),
        ):
            response = await client.post(
                f"{PREFIX}/{target.id}/versions/1/revert",
            )

        assert response.status_code == 200
        _assert_entries_evicted(cache, consumer, transitive)
        assert cache.get(
            TEST_TENANT, unrelated.model_id, unrelated.id,
            calc_agg_mode="automatic", definition_version="single-v1",
        ) == "single"
    finally:
        cache.clear()


@pytest.mark.asyncio
async def test_child_update_evicts_composite_owner_and_transitive_single_batch_entries(client):
    parent, child, consumer, unrelated = _composite_ownership_chain()
    cache = _warm_single_and_batch_entries(parent, consumer, unrelated)
    db = _mutation_db(child, [parent, child, consumer, unrelated])

    try:
        with (
            patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
            patch("src.api.kpis.acquire_model_definition_lock", new_callable=AsyncMock),
            patch("src.api.kpis._create_kpi_version", new_callable=AsyncMock),
            patch("src.api.kpis.audit_required", new_callable=AsyncMock),
        ):
            response = await client.patch(
                f"{PREFIX}/{child.id}", json={"target_value": 75.0},
            )

        assert response.status_code == 200
        _assert_entries_evicted(cache, parent, consumer)
        assert cache.get(
            TEST_TENANT, unrelated.model_id, unrelated.id,
            calc_agg_mode="automatic", definition_version="single-v1",
        ) == "single"
    finally:
        cache.clear()


@pytest.mark.asyncio
async def test_child_delete_evicts_composite_owner_and_transitive_single_batch_entries(client):
    parent, child, consumer, unrelated = _composite_ownership_chain()
    cache = _warm_single_and_batch_entries(parent, consumer, unrelated)
    db = _mutation_db(child, [parent, child, consumer, unrelated])

    try:
        with (
            patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
            patch("src.api.kpis.acquire_model_definition_lock", new_callable=AsyncMock),
            patch("src.api.kpis.audit_required", new_callable=AsyncMock),
            patch("src.api.kpis.purge_entity_soft_references", new_callable=AsyncMock),
        ):
            response = await client.delete(f"{PREFIX}/{child.id}")

        assert response.status_code == 204
        _assert_entries_evicted(cache, parent, consumer)
    finally:
        cache.clear()


@pytest.mark.asyncio
async def test_child_revert_evicts_composite_owner_and_transitive_single_batch_entries(client):
    parent, child, consumer, unrelated = _composite_ownership_chain()
    cache = _warm_single_and_batch_entries(parent, consumer, unrelated)
    db = _mutation_db(
        child, [parent, child, consumer, unrelated],
        version=types.SimpleNamespace(snapshot={"business_definition": None, "target_value": 75.0}),
    )

    try:
        with (
            patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
            patch("src.api.kpis.acquire_model_definition_lock", new_callable=AsyncMock),
            patch("src.api.kpis._create_kpi_version", new_callable=AsyncMock),
            patch("src.api.kpis.audit_required", new_callable=AsyncMock),
            patch("src.api.kpis._check_expression_cycles", new_callable=AsyncMock, return_value=[]),
        ):
            response = await client.post(f"{PREFIX}/{child.id}/versions/1/revert")

        assert response.status_code == 200
        _assert_entries_evicted(cache, parent, consumer)
    finally:
        cache.clear()


@pytest.mark.asyncio
async def test_child_parent_reassignment_evicts_old_new_owners_and_consumers(client):
    old_parent, new_parent, child, old_consumer, new_consumer = _reassigned_ownership_chain()
    cache = _warm_single_and_batch_entries(
        old_parent, new_parent, old_consumer, new_consumer,
    )
    db = _mutation_db(child, [old_parent, new_parent, child, old_consumer, new_consumer])

    try:
        with (
            patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
            patch("src.api.kpis.acquire_model_definition_lock", new_callable=AsyncMock),
            patch("src.api.kpis._create_kpi_version", new_callable=AsyncMock),
            patch("src.api.kpis.audit_required", new_callable=AsyncMock),
            patch("src.api.kpis._check_expression_cycles", new_callable=AsyncMock, return_value=[]),
        ):
            response = await client.patch(
                f"{PREFIX}/{child.id}", json={"parent_kpi_id": str(new_parent.id)},
            )

        assert response.status_code == 200
        _assert_entries_evicted(cache, old_parent, new_parent, old_consumer, new_consumer)
    finally:
        cache.clear()


@pytest.mark.asyncio
async def test_child_parent_revert_evicts_current_and_restored_owner_closures(client):
    old_parent, new_parent, child, old_consumer, new_consumer = _reassigned_ownership_chain()
    child.parent_kpi_id = new_parent.id
    cache = _warm_single_and_batch_entries(
        old_parent, new_parent, old_consumer, new_consumer,
    )
    db = _mutation_db(
        child, [old_parent, new_parent, child, old_consumer, new_consumer],
        version=types.SimpleNamespace(snapshot={"business_definition": None, "parent_kpi_id": str(old_parent.id)}),
    )
    db.scalar.return_value = old_parent.id

    try:
        with (
            patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
            patch("src.api.kpis.acquire_model_definition_lock", new_callable=AsyncMock),
            patch("src.api.kpis._create_kpi_version", new_callable=AsyncMock),
            patch("src.api.kpis.audit_required", new_callable=AsyncMock),
            patch("src.api.kpis._check_expression_cycles", new_callable=AsyncMock, return_value=[]),
        ):
            response = await client.post(f"{PREFIX}/{child.id}/versions/1/revert")

        assert response.status_code == 200
        _assert_entries_evicted(cache, old_parent, new_parent, old_consumer, new_consumer)
    finally:
        cache.clear()
