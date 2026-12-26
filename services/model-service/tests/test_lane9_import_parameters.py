"""Revival plan Lane 9: import parameters — target model name and an existing connection.

Imports always create a new model; these parameters only name it and bind it.
"""
from __future__ import annotations

import types
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from shared.db.models import ProjectConnection
from src.api import _file_import_persist as persist

from .conftest import make_mock_db

PROJECT = uuid.uuid4()


def _bundle(*slugs):
    return {"models": [
        {"model": {"slug": s, "display_name": s.title()}, "data_sources": [{"name": "ds"}]}
        for s in slugs
    ]}


def _db(connection=None):
    db = make_mock_db()
    project = types.SimpleNamespace(id=PROJECT)

    async def _get(cls, pk):
        if cls is ProjectConnection:
            return connection if connection is not None and pk == connection.id else None
        return project

    db.get = _get
    existing = MagicMock()
    existing.all.return_value = []
    db.execute = AsyncMock(return_value=existing)
    db.add = MagicMock()
    db.flush = AsyncMock()
    db.commit = AsyncMock()
    return db


async def _run(db, bundle, **params):
    inserted, rehydrated = [], []

    async def _insert(*_a, **kw):
        inserted.append(kw)
        return types.SimpleNamespace(id=kw["new_model_id"]), kw["base_slug"]

    async def _rehydrate(_model_id, snapshot, *_a, **_k):
        rehydrated.append(snapshot)

    with (
        patch.object(persist, "enforce_import_model_cap", AsyncMock()),
        patch.object(persist, "insert_model_with_slug_retry", AsyncMock(side_effect=_insert)),
        patch.object(persist, "rehydrate_into_live", AsyncMock(side_effect=_rehydrate)),
        patch.object(persist, "seed_technical_persona", AsyncMock()),
        patch.object(persist, "prepare_snapshot_for_import",
                     MagicMock(side_effect=lambda snap, **_k: ({**snap, "model": dict(snap["model"])}, []))),
    ):
        created = await persist.persist_import_bundle(
            db, project_id=PROJECT, bundle=bundle, warnings=[], source="dbt",
            source_label="dbt", actor="modeller@example.com", **params,
        )
    return created, inserted, rehydrated


@pytest.mark.asyncio
async def test_existing_connection_is_bound_and_no_placeholder_is_created():
    conn = types.SimpleNamespace(id=uuid.uuid4(), project_id=PROJECT)
    db = _db(conn)
    bundle = _bundle("sales")
    created, _inserted, _rehydrated = await _run(db, bundle, connection_id=conn.id)
    assert created == ["sales"]
    assert bundle["models"][0]["data_sources"][0]["project_connection_id"] == str(conn.id)
    assert not [
        call.args[0] for call in db.add.call_args_list
        if isinstance(call.args[0], ProjectConnection)
    ]  # no placeholder connection


@pytest.mark.asyncio
async def test_without_a_connection_a_placeholder_is_created():
    db = _db()
    bundle = _bundle("sales")
    await _run(db, bundle)
    placeholder, = [
        call.args[0] for call in db.add.call_args_list
        if isinstance(call.args[0], ProjectConnection)
    ]
    assert isinstance(placeholder, ProjectConnection)
    assert placeholder.config == {"unconfigured": True, "import_placeholder": True}


@pytest.mark.asyncio
async def test_connection_of_another_project_is_refused():
    other = types.SimpleNamespace(id=uuid.uuid4(), project_id=uuid.uuid4())
    with pytest.raises(HTTPException) as exc:
        await _run(_db(other), _bundle("sales"), connection_id=other.id)
    assert exc.value.status_code == 422


@pytest.mark.asyncio
async def test_model_name_names_a_single_imported_model():
    _created, inserted, rehydrated = await _run(_db(), _bundle("sales"), model_name="  Q3 Revenue ")
    assert inserted[0]["display_name"] == "Q3 Revenue"
    assert inserted[0]["base_slug"] == "q3_revenue"
    assert rehydrated[0]["model"]["display_name"] == "Q3 Revenue"


@pytest.mark.asyncio
async def test_model_name_is_refused_for_a_multi_model_file_and_when_blank():
    with pytest.raises(HTTPException) as exc:
        await _run(_db(), _bundle("sales", "budget"), model_name="Q3")
    assert exc.value.status_code == 422 and "2 models" in exc.value.detail
    with pytest.raises(HTTPException):
        await _run(_db(), _bundle("sales"), model_name="  ")


@pytest.mark.asyncio
async def test_without_parameters_the_file_names_the_model():
    _created, inserted, _rehydrated = await _run(_db(), _bundle("sales"))
    assert inserted[0]["display_name"] == "Sales" and inserted[0]["base_slug"] == "sales"


# ---- Bug-10327: imported models start with the suggested fact groups ----

DBT_TWO_FACTS = """
semantic_models:
  - name: orders
    model: ref('orders')
    entities:
      - name: order_id
        type: primary
    dimensions:
      - name: region
        type: categorical
    measures:
      - name: amount
        agg: sum
  - name: refunds
    model: ref('refunds')
    entities:
      - name: refund_id
        type: primary
    measures:
      - name: refund_amount
        agg: sum
"""


def _mapped_snapshots():
    from shared.importers.dbt_mapper import map_dbt_to_tessallite
    from shared.importers.dbt_parser import parse_dbt_yaml
    from shared.model_snapshot.importer import prepare_snapshot_for_import

    bundle = map_dbt_to_tessallite(parse_dbt_yaml(DBT_TWO_FACTS)).bundle
    return [
        prepare_snapshot_for_import(snap, new_model_id=uuid.uuid4())[0]
        for snap in bundle["models"]
    ]


def test_every_imported_fact_gets_exactly_one_suggested_group():
    from shared.semantic.graph_order import fact_anchor_violation

    snapshots = _mapped_snapshots()
    assert snapshots and all(not snap.get("fact_groups") for snap in snapshots)
    for snap in snapshots:
        # Without groups the model rebuild refuses the model (the 500 of Bug-10327).
        assert fact_anchor_violation(snap["tables"], fact_groups=[]) is not None
        persist._seed_fact_groups(snap)
        assert fact_anchor_violation(snap["tables"], fact_groups=snap["fact_groups"]) is None
        table_ids = {t["id"] for t in snap["tables"]}
        for group in snap["fact_groups"]:
            assert group["name"] and group["slug"]
            assert {b["model_table_id"] for b in group["table_bindings"]} <= table_ids
            assert all(b["fact_group_id"] == group["id"] for b in group["table_bindings"])
        slugs = [g["slug"] for g in snap["fact_groups"]]
        assert len(slugs) == len(set(slugs))


def test_authored_groups_are_kept():
    snap = {"tables": [], "joins": [], "fact_groups": [{"id": "g", "name": "Mine"}]}
    persist._seed_fact_groups(snap)
    assert snap["fact_groups"] == [{"id": "g", "name": "Mine"}]


@pytest.mark.asyncio
async def test_the_response_names_the_slug_the_model_received():
    """Bug-14754: a slug already taken in the project is suffixed, and the suffixed slug is reported."""
    db = _db()
    with (
        patch.object(persist, "enforce_import_model_cap", AsyncMock()),
        patch.object(persist, "insert_model_with_slug_retry",
                     AsyncMock(side_effect=lambda *a, **kw: (types.SimpleNamespace(id=kw["new_model_id"]), "sales_2"))),
        patch.object(persist, "rehydrate_into_live", AsyncMock()),
        patch.object(persist, "seed_technical_persona", AsyncMock()),
        patch.object(persist, "prepare_snapshot_for_import",
                     MagicMock(side_effect=lambda snap, **_k: ({**snap, "model": dict(snap["model"])}, []))),
    ):
        created = await persist.persist_import_bundle(
            db, project_id=PROJECT, bundle=_bundle("sales"), warnings=[], source="dbt",
            source_label="dbt", actor="a@b.c",
        )
    assert created == ["sales_2"]


@pytest.mark.asyncio
async def test_dry_run_applies_every_check_inside_the_fence_and_rolls_back():
    """Bug-14757: the preview runs the import's checks in one transaction, refuses writes to product state, and keeps nothing."""
    from shared.dry_run_write_fence import in_dry_run_write_fence

    db = _db()
    db.rollback = AsyncMock()
    fenced = []

    async def _rehydrate(*_a, **_k):
        fenced.append(in_dry_run_write_fence())

    cap = AsyncMock()
    with (
        patch.object(persist, "enforce_import_model_cap", cap),
        patch.object(persist, "insert_model_with_slug_retry",
                     AsyncMock(side_effect=lambda *a, **kw: (types.SimpleNamespace(id=kw["new_model_id"]), "sales_2"))),
        patch.object(persist, "rehydrate_into_live", AsyncMock(side_effect=_rehydrate)),
        patch.object(persist, "seed_technical_persona", AsyncMock()),
        patch.object(persist, "prepare_snapshot_for_import",
                     MagicMock(side_effect=lambda snap, **_k: ({**snap, "model": dict(snap["model"])}, []))),
    ):
        created = await persist.persist_import_bundle(
            db, project_id=PROJECT, bundle=_bundle("sales"), warnings=[], source="dbt",
            source_label="dbt", actor="a@b.c", dry_run=True,
        )
    assert created == ["sales_2"]
    cap.assert_awaited_once()
    assert fenced == [True]
    assert not in_dry_run_write_fence()
    db.rollback.assert_awaited_once()
    db.commit.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [False, True], ids=["import", "preview"])
@pytest.mark.parametrize("stage, refusal", [
    ("rehydrate", "one_fact"),
    ("rehydrate", "model_import"),
    ("prepare", "snapshot_value"),
])
async def test_a_structure_refusal_is_a_422_not_a_500(stage, refusal, dry_run):
    """Bug-14763, Bug-14757: every snapshot and rehydration refusal is a typed 422, in the import and in its preview."""
    from shared.deploy_resolver_core import SnapshotValueError
    from shared.model_snapshot.rehydrator import ModelImportError, OneFactViolationError

    error = {
        "one_fact": OneFactViolationError("no owner"),
        "model_import": ModelImportError("hierarchy level has no key attribute"),
        "snapshot_value": SnapshotValueError("measures[0]: unknown aggregation"),
    }[refusal]
    prepare = MagicMock(side_effect=lambda snap, **_k: ({**snap, "model": dict(snap["model"])}, []))
    rehydrate = AsyncMock()
    if stage == "prepare":
        prepare = MagicMock(side_effect=error)
    else:
        rehydrate = AsyncMock(side_effect=error)
    db = _db()
    with (
        patch.object(persist, "enforce_import_model_cap", AsyncMock()),
        patch.object(persist, "insert_model_with_slug_retry",
                     AsyncMock(side_effect=lambda *a, **kw: (types.SimpleNamespace(id=kw["new_model_id"]), kw["base_slug"]))),
        patch.object(persist, "rehydrate_into_live", rehydrate),
        patch.object(persist, "prepare_snapshot_for_import", prepare),
    ):
        with pytest.raises(HTTPException) as exc:
            await persist.persist_import_bundle(
                db, project_id=PROJECT, bundle=_bundle("sales"), warnings=[], source="dbt",
                source_label="dbt", actor="a@b.c", dry_run=dry_run,
            )
    assert exc.value.status_code == 422
    assert exc.value.detail == f"The dbt model cannot be imported: {error}"
    db.commit.assert_not_called()
