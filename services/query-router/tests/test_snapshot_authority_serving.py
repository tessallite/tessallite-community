"""L2 — the deployed snapshot is the SERVING authority, and it fails CLOSED.

Three registry issues (Bug-9200, Bug-9227, Bug-9397) reported three unrelated
symptoms — an undeployed calendar edit moving served numbers, a stale cached
result replaying, a parameter resolving to a draft default. They are one defect
shape, so they get one guard module:

    When a model carries a deploy pointer, the serving-path lookups NAMED BELOW
    resolve from that deployed snapshot; a lookup that cannot be resolved
    REFUSES. It never falls back to live/draft state and never returns a
    permissive default.

The sites this module locks:

  * ``_bind_query_parameters`` — the declared-parameter NAME set and the
    parameter DEFINITIONS, through ``_resolve_parameter_authority``;
  * the ``@``-namespace catalogues — named lists / named sets
    (``load_named_lists``) and Named Query definitions
    (``load_named_queries``), including their deploy-scoped caches;
  * the cached-result freshness gate —
    ``_cached_response_with_current_freshness`` and
    ``_cached_artifact_still_servable``;
  * ``evict_model_cache`` — every deploy-scoped query-router cache;
  * ``/named-objects`` — the deployed ``@``-object catalogue the SPA consumes.

L2-F4 — this is deliberately NOT stated as "every serving-path lookup". It is
not one: the COLUMN-LEVEL-SECURITY closure still walks LIVE ``Measure`` rows on
a deployed model, at ``src/api/routes.py::_kpi_cls_blocked_measure_ids`` and at
``src/routing/router.py``'s measure-lineage CLS check. A deployed measure is
therefore compiled from its DEPLOYED definition but CLS-checked against the
DRAFT — a potential column-security divergence. ``router.py`` is a protected
core engine and the fix belongs to the security track, so it is logged as an
intake item, not closed here. Claiming the universal invariant would be a
guarantee a future reader relies on, and it does not hold.

Each test below names the site it locks and states what it does pre-fix. The
fail-CLOSED half is tested explicitly at every site, because that is the half
that regresses: a fail-open is invisible in the happy path and every reviewer
who meets it is told it "avoids turning a blip into an outage".

Test escape: the parameter sites had unit coverage for the DEPLOYED-and-healthy
path only, so the two authorities' disagreement (snapshot values vs live names)
and the exception window were both unexercised. The cache site's escape was
worse — a test ASSERTED the fail-open. Guard: this module. Tier: T2.
"""
from __future__ import annotations

import ast
import asyncio
import contextlib
import importlib
import time
import types
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from shared.tests.scoped_records import scoped_scalar

from fastapi import HTTPException

from src.api import routes as _routes
from src.params.named_list_resolver import invalidate_named_list_cache
from src.routing.named_query_resolver import invalidate_named_query_cache
from src.semantic import snapshot_resolver as _snap

# The whole point of this module is what the REAL resolver does with a real
# snapshot — including refusing an unusable one — so it opts out of conftest's
# always-succeeds empty shape.

import src.api.named_query_execution as qr_named_query_execution
import src.api.query_cache as qr_query_cache
import src.api.query_explain as qr_query_explain
import src.params.named_list_resolver as qr_named_list_resolver
import src.routing.named_query_resolver as qr_named_query_resolver
import src.security.persona_gate as qr_persona_gate
pytestmark = [pytest.mark.unit, pytest.mark.real_snapshot_resolver]

_MODEL_ID = "00000000-0000-0000-0000-0000000000a1"
_VERSION_ID = "00000000-0000-0000-0000-0000000000b1"


# ---------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _clean_caches():
    """Every deploy-scoped cache this module touches, before and after.

    Without this the snapshot/named-list caches carry one test's deployment
    into the next and the fail-closed assertions pass for the wrong reason.
    """
    _snap.invalidate()
    _snap.reset_request_pins()
    invalidate_named_list_cache()
    invalidate_named_query_cache()
    yield
    _snap.invalidate()
    _snap.reset_request_pins()
    invalidate_named_list_cache()
    invalidate_named_query_cache()


def _snapshot(*, parameters=None, named_sets=None) -> dict:
    """A minimally-usable deployed snapshot.

    ``dimensions`` is present so ``_snapshot_has_shape`` accepts it — a
    snapshot carrying ONLY parameters is (correctly) not a usable semantic
    shape and would resolve DEPLOYED_SNAPSHOT_INVALID.
    """
    named_sets = [
        # The serialiser writes every row's id, expression and certification;
        # the served list keeps a set only while its live row (same id) exists
        # and, for a consumer, while it is published.
        {"id": str(uuid.uuid5(uuid.NAMESPACE_OID, ns["name"])), "expression": "",
         "certification_status": "certified", **ns}
        for ns in named_sets or []
    ]
    return {
        "dimensions": [{"id": "00000000-0000-0000-0000-0000000000d1", "name": "region"}],
        "model_parameters": parameters or [],
        "named_sets": named_sets,
    }


def _db(*, snapshot=None, deployed=True, live_params=(), get_raises=None,
        live_named_set_ids=None, version_missing=False):
    """An async db whose ``get`` dispatches on the requested ORM class.

    ``live_named_set_ids`` defaults to every deployed named set: a deployed set
    whose live row still exists.
    """
    from shared.db.models import Model, ModelParameter, ModelVersion, NamedQuery, NamedSet, NamedSetVersion

    model = types.SimpleNamespace(
        id=uuid.UUID(_MODEL_ID),
        project_id=uuid.UUID(_MODEL_ID),
        slug="acme",
        deployed_version_id=uuid.UUID(_VERSION_ID) if deployed else None,
        deploy_epoch=1,
    )
    version = types.SimpleNamespace(
        id=uuid.UUID(_VERSION_ID),
        model_id=uuid.UUID(_MODEL_ID),
        snapshot_json=snapshot,
    )

    async def _get(cls, _ident, *a, **kw):
        if get_raises is not None:
            raise get_raises
        if cls is Model:
            return model
        if cls is ModelVersion:
            return None if version_missing else version
        return None

    scalars = MagicMock()
    scalars.all = MagicMock(
        return_value=[
            types.SimpleNamespace(
                name=p, param_type="string", default_value="LIVE", allowed_values=None,
            )
            for p in live_params
        ]
    )
    if live_named_set_ids is None:
        live_named_set_ids = [ns["id"] for ns in (snapshot or {}).get("named_sets", [])]
    live_named_sets = [
        NamedSet(**{
            column: ns[column] for column in ("name", "list_type", "expression", "builder_definition")
            if column in ns
        }, id=uuid.UUID(ns["id"]), model_id=model.id, certification_status=ns["certification_status"])
        for ns in (snapshot or {}).get("named_sets", []) if ns["id"] in live_named_set_ids
    ]
    result = MagicMock()
    result.scalars = MagicMock(return_value=scalars)

    async def _execute(statement):
        entity = statement.column_descriptions[0]["entity"]
        if entity is Model:
            return MagicMock(scalar_one_or_none=lambda: model)
        if entity is NamedQuery:
            return MagicMock(scalars=lambda: [
                uuid.UUID(nq["id"]) for nq in (snapshot or {}).get("named_queries", [])
            ])
        if entity is NamedSet:
            return MagicMock(scalars=lambda: MagicMock(all=lambda: live_named_sets))
        if entity is NamedSetVersion:
            return []  # no certification change since the deployment
        return result

    db = AsyncMock()
    db.get = AsyncMock(side_effect=_get)
    db.scalar = scoped_scalar(db)
    db.execute = AsyncMock(side_effect=_execute)
    # ModelParameter definitions and NamedSet rows are the live reads on this
    # path.
    db._live_orm_class = ModelParameter
    return db


def _body(sql: str):
    return _routes.ExecuteRequest(
        raw_query=sql,
        model_id=_MODEL_ID,
        protocol="jdbc",
        session_vars=None,
    )


# ---------------------------------------------------------------------------
# Bug-9397 F-029-01 — one authority for names AND values
# ---------------------------------------------------------------------------

async def test_bug_9397_a_draft_parameter_cannot_400_a_deployed_named_list(monkeypatch) -> None:
    """The reported symptom, end to end at the binding seam.

    A modeller adds a DRAFT parameter ``@region`` to a model that already has a
    DEPLOYED named list ``@region``. Nothing is redeployed, so serving is
    unchanged and ``IN (@region)`` must keep expanding the deployed list.

    Pre-fix it raised 400 "matches both a model parameter and a named list":
    the collision check read the LIVE ``ModelParameter`` table while the values
    came from the snapshot, so an UNDEPLOYED edit broke DEPLOYED serving — the
    exact failure deploy pinning exists to prevent, inverted.
    """
    db = _db(
        snapshot=_snapshot(
            parameters=[],                       # deployed: no parameters
            named_sets=[{
                "name": "region",
                "list_type": "sql_fixed",
                "builder_definition": {
                    "type": "fixedMembers",
                    "dimension": "region",
                    "data_type": "string",
                    "members": ["EMEA", "APAC"],
                },
            }],
        ),
        live_params=["@region"],                 # draft: a colliding parameter
    )
    body = _routes.ExecuteRequest(model_id=_MODEL_ID, raw_query="SELECT * FROM sales WHERE region IN (@region)")
    monkeypatch.setattr(qr_query_explain, "_handle_explain", AsyncMock(return_value=types.SimpleNamespace()))

    await _routes._bind_query_parameters(body, db, None)

    assert body.raw_query == "SELECT * FROM sales WHERE region IN ('EMEA', 'APAC')"


async def test_bug_9397_a_draft_parameter_is_not_a_declared_name() -> None:
    """The same authority split, seen from the other side.

    A parameter that exists ONLY in the draft must not be treated as declared:
    a query referencing it has to fail as an unknown placeholder, not resolve
    against a definition no deploy ever published.
    """
    db = _db(snapshot=_snapshot(parameters=[]), live_params=["@draft_only"])
    body = _body("SELECT * FROM sales WHERE x = @draft_only")

    with pytest.raises(HTTPException) as exc:
        await _routes._bind_query_parameters(body, db, None)

    assert exc.value.status_code == 400
    assert "@draft_only" in str(exc.value.detail)


async def test_an_undeployed_model_still_reads_its_live_parameters() -> None:
    """The fail-closed rule must not break AUTHORING.

    With no deploy pointer there is no snapshot to be authoritative, so live
    draft rows ARE the authority — the same undeployed fallback the binder and
    the calc-dependency loader use. A fix that refused here would make the
    model builder's preview unusable.
    """
    db = _db(deployed=False, live_params=["@region"])
    body = _body("SELECT * FROM sales WHERE region = @region")

    await _routes._bind_query_parameters(body, db, None)

    assert body.raw_query == "SELECT * FROM sales WHERE region = 'LIVE'"


async def test_l13_persona_at_does_not_reconstruct_bare_dimension_as_parameter() -> None:
    """L13-PERSONA-AT / Q2 Option B: only authored @ keys override params.

    A persona may intentionally carry both ``Region`` (dimension filter) and
    ``@Region`` (parameter override). Re-keying every bare key would make the
    dimension value silently win the parameter channel and violate the saved
    namespace contract.
    """
    db = _db(
        snapshot=_snapshot(
            parameters=[{
                "name": "@Region",
                "param_type": "string",
                "default_value": "GLOBAL",
                "allowed_values": None,
            }],
        ),
    )
    body = _body("SELECT * FROM sales WHERE region = @Region")
    persona = types.SimpleNamespace(
        model_id=uuid.UUID(_MODEL_ID),
        default_filters={"Region": "EMEA", "@Region": "APAC"},
    )
    apply = AsyncMock(return_value="SELECT * FROM sales WHERE region = 'APAC'")

    with (
        patch('src.security.persona_gate.load_persona', new=AsyncMock(return_value=persona)),
        patch('src.params.resolver.apply_parameters', new=apply),
    ):
        await _routes._bind_query_parameters(body, db, "persona-1")

    assert apply.await_args.kwargs["persona_filters"] == {"@Region": "APAC"}
    assert body.raw_query == "SELECT * FROM sales WHERE region = 'APAC'"


# ---------------------------------------------------------------------------
# Bug-9397 F-029-03 — the exception window fails CLOSED
# ---------------------------------------------------------------------------

async def test_bug_9397_a_db_fault_refuses_instead_of_using_live_defaults() -> None:
    """A DB fault while classifying the authority must REFUSE.

    Pre-fix the whole lookup sat inside ``except Exception: pass``. A fault in
    ``db.get(Model, ...)`` fired BEFORE the deploy pointer was known, so
    ``_deployed_params`` was still ``None`` — and ``None`` is the sentinel
    meaning "undeployed, read the LIVE ORM". A transient database error on a
    DEPLOYED model therefore served numbers computed from DRAFT parameter
    defaults, silently.

    "We could not read the model" is not "the model is undeployed".
    """
    db = _db(
        snapshot=_snapshot(parameters=[{
            "name": "@region", "param_type": "string",
            "default_value": "DEPLOYED", "allowed_values": None,
        }]),
        live_params=["@region"],
        get_raises=RuntimeError("connection reset"),
    )
    body = _body("SELECT * FROM sales WHERE region = @region")

    with pytest.raises(HTTPException) as exc:
        await _routes._bind_query_parameters(body, db, None)

    assert exc.value.status_code == 503
    # The draft default must not appear anywhere in the outcome.
    assert "LIVE" not in body.raw_query


@pytest.mark.parametrize("snapshot", [
    None,
    {**_snapshot(), "calendar_tables": ["invalid"]},
    {**_snapshot(), "conformed_dimensions": 42},
    {**_snapshot(), "conformed_dimensions": ["invalid"]},
    {**_snapshot(), "glossary_entries": 42},
    {**_snapshot(), "model": []},
    pytest.param({**_snapshot(), "schema_version": "9" * 5000}, id="unconvertible-schema-version"),
])
async def test_an_unusable_deployment_refuses_instead_of_using_draft_parameters(snapshot) -> None:
    """Unavailable deployed parameters never fall back to draft values.

    An unconvertible schema version is an invalid deployment (409), not a
    transient metadata failure (503) (Bug-18775).
    """
    db = _db(snapshot=snapshot, live_params=["@region"])
    body = _routes.ExecuteRequest(
        model_id=_MODEL_ID, raw_query="SELECT * FROM sales WHERE region = @region", protocol="jdbc",
    )

    with pytest.raises(HTTPException) as exc:
        await _routes._bind_query_parameters(body, db, None)

    assert exc.value.status_code == 409
    assert exc.value.detail["error_code"] == "DEPLOYED_SNAPSHOT_INVALID"
    assert "LIVE" not in body.raw_query
    validation = await _routes._handle_validate(body, db)
    assert not validation.ok
    assert validation.error_type == "deployed_snapshot_unavailable"
    assert validation.errors == [exc.value.detail["detail"]]
    db.execute.assert_not_awaited()


def _invalid_list_publication():
    return {
        **_snapshot(named_sets=[{"name": "Channels", "list_type": "sql_fixed"}]),
        "named_set_revert_certification": [],
    }


def _duplicate_lists():
    return _snapshot(named_sets=[
        {"name": name, "list_type": "sql_fixed"} for name in ("Channels", "channels")
    ])


def _query_namespace(*names):
    return {**_snapshot(), "named_queries": [
        {"id": str(uuid.uuid4()), "name": name, "definition_sql": "SELECT region FROM sales"}
        for name in names
    ]}


@pytest.mark.parametrize("entry", ["execute", "saved_item_explain"])
@pytest.mark.parametrize("db_kwargs,expected_status", [
    ({"snapshot": _snapshot(), "version_missing": True}, 409),
    ({"snapshot": {**_snapshot(), "named_queries": {"leads": "SELECT * FROM sales"}}}, 409),
    ({"snapshot": {**_snapshot(), "named_queries": 42}}, 409),
    ({"snapshot": _invalid_list_publication()}, 409),
    ({"snapshot": _query_namespace("PrivateRevenue", "privaterevenue")}, 409),
    ({"snapshot": _query_namespace(None)}, 409),
    ({"snapshot": _query_namespace("@@Board")}, 409),
    ({"snapshot": {**_snapshot(), "named_queries": [{"name": "leads"}]}}, 409),
    ({"snapshot": {**_snapshot(), "named_queries": [
        {"id": _MODEL_ID, "name": "leads"}, {"id": _MODEL_ID, "name": "other"},
    ]}}, 409),
    ({"snapshot": _query_namespace(42)}, 409),
    ({"snapshot": {**_query_namespace("leads"), "named_sets": _duplicate_lists()["named_sets"]}}, 409),
    ({"snapshot": _snapshot(), "get_raises": RuntimeError("connection reset")}, 503),
])
async def test_a_named_query_reference_to_an_unusable_deployment_is_a_conflict(
    entry, db_kwargs, expected_status,
) -> None:
    """A Named Query reference to a deployment whose version row or Named Query
    snapshot is unusable is refused with 409 DEPLOYED_SNAPSHOT_INVALID through
    the public entry points, and nothing is read from a source or a stored
    result. A database fault while classifying stays a 503."""
    body = _routes.ExecuteRequest(
        model_id=_MODEL_ID, raw_query="SELECT * FROM @leads", protocol="jdbc",
    )
    db = _db(**db_kwargs)
    with (
        patch("src.api.named_query_execution._load_named_query_artifact", new=AsyncMock()) as artifact,
        patch("src.execution.dispatcher.execute_on_connection", new=AsyncMock()) as executed,
        pytest.raises(HTTPException) as exc,
    ):
        if entry == "execute":
            await _routes._handle_execute(body, db, "analyst@acme-demo.com")
        else:
            await _routes._handle_explain(body, db, saved_item_model_slug="acme")

    assert exc.value.status_code == expected_status
    if expected_status == 409:
        assert exc.value.detail["error_code"] == "DEPLOYED_SNAPSHOT_INVALID"
        assert "privaterevenue" not in str(exc.value.detail).lower()
    executed.assert_not_awaited()
    artifact.assert_not_awaited()


@pytest.mark.parametrize("snapshot", [_invalid_list_publication(), _duplicate_lists()])
async def test_wrong_type_lookup_refuses_an_invalid_list_publication(snapshot):
    body = _routes.ExecuteRequest(model_id=_MODEL_ID, raw_query="SELECT * FROM @Channels")
    with pytest.raises(HTTPException) as refusal:
        await _routes.resolve_named_query_definition(
            _db(snapshot=snapshot), body, "Channels", persona=None,
        )
    assert refusal.value.status_code == 409
    assert refusal.value.detail["error_code"] == "DEPLOYED_SNAPSHOT_INVALID"


async def test_absent_query_in_a_valid_namespace_is_an_input_error():
    body = _routes.ExecuteRequest(model_id=_MODEL_ID, raw_query="SELECT * FROM @missing")
    with pytest.raises(HTTPException) as refusal:
        await _routes.resolve_named_query_definition(
            _db(snapshot=_query_namespace("leads")), body, "missing", persona=None,
        )
    assert refusal.value.status_code == 400
    assert "Unknown Named Query reference: @missing" in refusal.value.detail


@pytest.mark.parametrize("entry", ["execute", "explain"])
@pytest.mark.parametrize("fault", [
    "missing_version", "family", "publication", "duplicate", "blank", "invalid_sql_name", "padded_sql_name",
])
async def test_a_named_list_reference_to_an_unusable_deployment_is_a_conflict(entry, fault):
    from shared.db.models import ModelVersion

    snapshot = _invalid_list_publication() if fault == "publication" else _snapshot()
    if fault == "duplicate":
        snapshot = _duplicate_lists()
    if fault in ("blank", "invalid_sql_name", "padded_sql_name"):
        name = {"blank": " ", "invalid_sql_name": "@@Board", "padded_sql_name": " Channels"}[fault]
        snapshot = _snapshot(named_sets=[{"name": name, "list_type": "sql_fixed"}])
    db = _db(snapshot=snapshot, version_missing=fault == "missing_version")
    if fault == "family":
        version = await db.get(ModelVersion, _VERSION_ID)
        version.snapshot_json["named_sets"] = {"Channels": "not a snapshot family"}
    body = _routes.ExecuteRequest(
        model_id=_MODEL_ID, protocol="jdbc",
        raw_query="SELECT region FROM sales WHERE region IN (@Channels)",
    )
    with (
        patch("src.execution.dispatcher.execute_on_connection", new=AsyncMock()) as executed,
        pytest.raises(HTTPException) as refusal,
    ):
        if entry == "execute":
            await _routes._handle_execute(body, db, "analyst@acme-demo.com")
        else:
            await _routes._handle_explain(body, db, saved_item_model_slug="acme")
    assert refusal.value.status_code == 409
    assert refusal.value.detail["error_code"] == "DEPLOYED_SNAPSHOT_INVALID"
    executed.assert_not_awaited()


async def test_mixed_mdx_and_sql_publication_preserves_governed_references(monkeypatch):
    from src.api import governed_query, named_list_binding, named_query_execution

    snapshot = _snapshot(
        parameters=[{"name": "@Market", "param_type": "string", "default_value": "EMEA"}],
        named_sets=[
            {"name": "@@Board", "list_type": "advanced_mdx", "expression": "[region].[region].Members"},
            {"name": "Channels", "list_type": "sql_fixed", "builder_definition": {
                "type": "fixedMembers", "dimension": "region", "data_type": "string", "members": ["Web"],
            }},
            {"name": "Top Channels", "list_type": "sql_fixed", "builder_definition": {
                "type": "fixedMembers", "dimension": "region", "data_type": "string", "members": ["Store"],
            }},
        ],
    )
    snapshot["named_queries"] = [{
        "id": str(uuid.uuid4()), "name": "RevenueByRegion", "definition_sql": "SELECT region FROM acme",
        "output_columns": [{"name": "region", "type": "string"}],
    }]
    db = _db(snapshot=snapshot)
    # Isolate the model-service verdict and nested admission probes. The outer
    # Execute and Explain requests still run the real reference guards.
    explain = _routes._handle_explain
    monkeypatch.setattr(named_list_binding, "bind_mdx_sets", AsyncMock(return_value={"@@Board"}))
    monkeypatch.setattr(qr_query_explain, "_handle_explain", AsyncMock(return_value=types.SimpleNamespace()))
    catalogue = await _routes._build_deployed_named_objects(_MODEL_ID, db)
    sets = {item.name: item for item in catalogue.named_sets}
    assert sets["@@Board"].unusable_reason == _routes.NAMED_OBJECT_MDX_ONLY
    assert not sets["@@Board"].sql_usable and sets["Channels"].sql_usable and sets["Top Channels"].sql_usable
    assert [(item.name, item.sql_usable) for item in catalogue.named_queries] == [("RevenueByRegion", True)]

    class Resolved(Exception):
        pass

    async def prepare(_logical, body, *_args, **_kwargs):
        raise Resolved(body.raw_query)

    async def artifact(_db, query_id):
        raise Resolved(query_id)

    monkeypatch.setattr(governed_query, "_prepare_governed_query", prepare)
    monkeypatch.setattr(named_query_execution, "_load_named_query_artifact", artifact)
    for execute in (False, True):
        for sql in (
            "SELECT * FROM @RevenueByRegion",
            "SELECT region FROM acme WHERE region IN (@Channels) AND region = @Market",
            'SELECT region FROM acme WHERE region IN (@"Top Channels") AND region = @Market',
        ):
            body = _routes.ExecuteRequest(model_id=_MODEL_ID, raw_query=sql, protocol="jdbc")
            with pytest.raises(Resolved) as reached:
                if execute:
                    await _routes._handle_execute(body, db, "analyst@acme-demo.com")
                else:
                    await explain(body, db, saved_item_model_slug="acme")
            resolved = reached.value.args[0]
            if "@Channels" in sql:
                assert "'Web'" in resolved and "'EMEA'" in resolved and "@" not in resolved
            elif '@"Top Channels"' in sql:
                assert "'Store'" in resolved and "'EMEA'" in resolved and "@" not in resolved
            elif execute:
                assert resolved == snapshot["named_queries"][0]["id"]
            else:
                assert resolved == snapshot["named_queries"][0]["definition_sql"]


@pytest.mark.parametrize("family,field,invalid", [
    *((family, "name", value) for family in ("named_queries", "named_sets")
      for value in (42, 0, None)),
    ("named_queries", "id", "invalid"),
    ("named_queries", "definition_sql", 42),
    ("named_queries", "shape", "unknown"),
    ("named_queries", "row_cap", False),
    ("named_queries", "column_cap", 0),
    ("named_queries", "output_columns", 42),
    ("named_queries", "output_columns", {}),
    ("named_queries", "output_columns", [42]),
    ("named_queries", "output_columns", [{"name": 42}]),
    ("named_queries", "output_columns", [{"name": "region", "type": []}]),
    ("named_queries", "description", 0),
    ("named_queries", "display_folder", []),
    ("named_sets", "id", "invalid"),
    ("named_sets", "list_type", 42),
    ("named_sets", "expression", 42),
    ("named_sets", "builder_definition", {"type": []}),
    ("named_sets", "builder_definition", {"data_type": 42}),
    ("named_sets", "builder_definition", {"members": 0}),
    ("named_sets", "builder_definition", {"refresh_context": []}),
])
async def test_invalid_deployed_named_object_refuses_serving_and_is_not_cached(
    monkeypatch, family, field, invalid,
) -> None:
    """Reject invalid definitions and read the repaired deployment on retry."""
    from shared.db.models import ModelVersion
    from shared.model_snapshot.serialiser import SNAPSHOT_SCHEMA_VERSION

    fixed_list = {
        "name": "Regions",
        "list_type": "sql_fixed",
        "builder_definition": {
            "type": "fixedMembers", "dimension": "region", "members": ["EMEA"],
        },
    }
    snapshot = _snapshot(named_sets=[fixed_list] if family == "named_sets" else [])
    statement = "SELECT region FROM acme WHERE region IN (@Regions)"
    if family == "named_queries":
        statement = "SELECT * FROM @leads"
        snapshot[family] = [{
            "id": str(uuid.uuid4()), "name": "@leads", "definition_sql": "SELECT region FROM acme",
        }]
    snapshot["schema_version"] = SNAPSHOT_SCHEMA_VERSION
    db = _db(snapshot=snapshot)
    row = snapshot[family][0]
    name = row["name"]
    original = row.copy()
    row[field] = invalid
    body = _routes.ExecuteRequest(model_id=_MODEL_ID, raw_query=statement, protocol="jdbc")

    with pytest.raises(HTTPException) as preparation:
        await _routes._bind_query_parameters(body, db, None)
    assert preparation.value.status_code == 409
    assert preparation.value.detail["error_code"] == "DEPLOYED_SNAPSHOT_INVALID"
    for serve, args in (
        (_routes._handle_execute, (body, db, "analyst@acme-demo.com")),
        (_routes._handle_explain, (body, db)),
        (_routes._build_deployed_named_objects, (_MODEL_ID, db)),
    ):
        with pytest.raises(HTTPException) as refused:
            await serve(*args)
        assert refused.value.status_code == 409
        assert refused.value.detail["error_code"] == "DEPLOYED_SNAPSHOT_INVALID"
    validation = await _routes._handle_validate(body, db)
    assert not validation.ok
    assert validation.error_type == "deployed_snapshot_unavailable"
    assert validation.errors == [preparation.value.detail["detail"]]
    assert body.raw_query == statement

    # A read of the same deployment must still consult storage after refusal.
    row.clear()
    row.update(original)
    if family == "named_queries":
        row["output_columns"] = ["region"]
    read_row = db.get.side_effect

    async def read_with_version_outage(orm, ident, *args, **kwargs):
        if orm is ModelVersion:
            raise RuntimeError("connection reset")
        return await read_row(orm, ident, *args, **kwargs)

    db.get.side_effect = read_with_version_outage
    with pytest.raises(HTTPException) as unavailable:
        await _routes._build_deployed_named_objects(_MODEL_ID, db)
    assert unavailable.value.status_code == 503
    assert unavailable.value.detail == _routes._DEPLOY_AUTHORITY_CATALOGUE_UNAVAILABLE_DETAIL

    db.get.side_effect = read_row
    monkeypatch.setattr(
        qr_query_explain, "_handle_explain", AsyncMock(return_value=types.SimpleNamespace()),
    )
    catalogue = await _routes._build_deployed_named_objects(_MODEL_ID, db)
    assert [entry.name for entry in getattr(catalogue, family)] == [name]


@pytest.mark.parametrize("entry", ["execute", "saved_item_explain", "definition", "catalogue"])
async def test_duplicate_named_query_conflict_withholds_unrelated_names(entry):
    """A deployment conflict withholds unrelated saved-query names (Bug-17734)."""
    snapshot = _snapshot()
    snapshot["named_queries"] = [
        {"id": str(uuid.uuid4()), "name": name, "definition_sql": "SELECT region FROM acme"}
        for name in ("PrivateQuery", "privatequery")
    ]
    db = _db(snapshot=snapshot)
    body = _routes.ExecuteRequest(model_id=_MODEL_ID, raw_query="SELECT * FROM @leads", protocol="jdbc")

    with pytest.raises(HTTPException) as refused:
        if entry == "execute":
            await _routes._handle_execute(body, db, "analyst@acme-demo.com")
        elif entry == "saved_item_explain":
            await _routes._handle_explain(body, db, saved_item_model_slug="acme")
        elif entry == "definition":
            await _routes.resolve_named_query_definition(db, body, "leads", persona=None)
        else:
            await _routes._build_deployed_named_objects(_MODEL_ID, db)

    assert refused.value.status_code == 409
    assert refused.value.detail["error_code"] == "DEPLOYED_SNAPSHOT_INVALID"
    assert "privatequery" not in refused.value.detail["detail"].lower()


@pytest.mark.parametrize("optional_families", [{}, {"conformed_dimensions": None, "glossary_entries": None}])
async def test_the_deployed_default_is_what_gets_bound(optional_families) -> None:
    """Positive control: the snapshot's value, not the draft's, reaches the SQL.

    Without this the fail-closed tests above could pass on a resolver that
    simply refuses everything.
    """
    db = _db(
        snapshot={**_snapshot(parameters=[{
            "name": "@region", "param_type": "string",
            "default_value": "DEPLOYED", "allowed_values": None,
        }]), **optional_families},
        live_params=["@region"],
    )
    body = _body("SELECT * FROM sales WHERE region = @region")

    await _routes._bind_query_parameters(body, db, None)

    assert body.raw_query == "SELECT * FROM sales WHERE region = 'DEPLOYED'"


# ---------------------------------------------------------------------------
# Bug-9239 — the cache must never be a wider door than the matcher
# ---------------------------------------------------------------------------

def _pocket_row(status: str):
    row = types.SimpleNamespace(status=status, retired_at=None)
    result = MagicMock()
    result.one_or_none = MagicMock(return_value=row)
    return result


class _Savepoint:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


@pytest.mark.parametrize(
    ("status", "servable"),
    [("fresh", True), ("stale", False), ("building", False)],
)
async def test_bug_9239_cached_pocket_admission_matches_the_matcher(
    status: str, servable: bool,
) -> None:
    """The cache replay admits exactly what ``pocket_matcher`` admits.

    The matcher selects ``PocketDefinition.status == "fresh"``. The cache
    replay accepted ``{"fresh", "stale"}``, so a pocket the scheduler flipped
    to ``stale`` on a failed refresh or a schema drift kept replaying its rows
    for the rest of the cache TTL — while the SAME pocket was refused on a
    miss. ``stale`` is the case that fails pre-fix.
    """
    cached = _routes.ExecuteResponse(
        rows=[{"n": 1}], columns=["n"], route_type="pocket",
        reason="pocket", aggregate_id=None, pocket_id=str(uuid.uuid4()),
        execution_ms=0, bytes_processed=0, rows_returned=1,
    )
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_pocket_row(status))
    db.begin_nested = MagicMock(side_effect=lambda: _Savepoint())

    assert await _routes._cached_artifact_still_servable(
        cached, db, model_id=uuid.uuid4(), route_type="pocket",
    ) is servable


# ---------------------------------------------------------------------------
# Bug-9393 — every deploy-scoped cache is on the eviction list
# ---------------------------------------------------------------------------

async def test_bug_9393_evict_model_cache_covers_the_named_object_caches() -> None:
    """``evict_model_cache`` must clear the named-list and Named-Query caches.

    Both key on the deploy pointer and self-heal on the next post-deploy query,
    so this is residual-window hygiene — but the list is hand-maintained, which
    is exactly how these two came to be the only deploy-scoped query-router
    caches missing from it. Pre-fix both assertions fail.
    """
    calls: list[str] = []
    with (
        patch.object(
            qr_named_list_resolver, "invalidate_named_list_cache",
            new=MagicMock(side_effect=lambda mid: calls.append(f"list:{mid}")),
        ),
        patch.object(
            qr_named_query_resolver, "invalidate_named_query_cache",
            new=MagicMock(side_effect=lambda mid: calls.append(f"query:{mid}")),
        ),
    ):
        await _routes._evict_model_caches(_MODEL_ID)

    assert f"list:{_MODEL_ID}" in calls, (
        "the deployed named-list cache is not evicted on deploy (Bug-9393)"
    )
    assert f"query:{_MODEL_ID}" in calls, (
        "the deployed Named-Query definition cache is not evicted on deploy"
    )


def test_bug_9393_the_eviction_list_is_derived_from_a_real_invalidator() -> None:
    """Anti-vacuous: the two names the test patches must be the real module-level
    invalidators, not attributes the patch created."""
    from src.params import named_list_resolver as _nl
    from src.routing import named_query_resolver as _nq

    assert _routes.invalidate_named_list_cache is _nl.invalidate_named_list_cache
    assert _routes.invalidate_named_query_cache is _nq.invalidate_named_query_cache


# ---------------------------------------------------------------------------
# L2-F3 — the eviction list is ENUMERATED, not just hand-maintained
# ---------------------------------------------------------------------------
#
# ``test_evict_model_cache_calls_discovered_module_invalidators`` enumerates
# module-level invalidate functions. ResultCache.evict_model is outside that
# bounded scan and is exercised through the actual eviction endpoint below.
#
# It FAILS CLOSED on a shape it does not recognise (per the coverage-tool
# blind-spot rule): an ``invalidate*`` function whose first parameter is not
# ``model_id`` is neither assumed model-scoped nor silently ignored — it fails
# and demands a classification.

_SRC_ROOT = Path(__file__).resolve().parents[1] / "src"

# Module-level ``invalidate*`` functions that are deliberately NOT model-scoped.
# Every entry needs a reason. An unlisted zero-argument invalidator FAILS this
# test rather than being quietly skipped.
_NON_MODEL_SCOPED_INVALIDATORS: dict[tuple[str, str], str] = {
    ("src.routing.pocket_matcher", "invalidate_parsed_sql_cache"): (
        "keyed by SQL TEXT, not by model — a deploy cannot stale an entry, so "
        "it is correctly absent from evict_model_cache"
    ),
}


def _module_path_to_name(path: Path) -> str:
    return ".".join(path.relative_to(_SRC_ROOT.parent).with_suffix("").parts)


def _discover_invalidators() -> tuple[list[tuple[str, str]], list[str], int]:
    """AST-scan the query-router ``src`` tree for module-level invalidators.

    Returns ``(model_scoped, unrecognised, files_scanned)``. Only MODULE-LEVEL
    definitions count: a nested helper is not part of any module's public
    invalidation surface.
    """
    model_scoped: list[tuple[str, str]] = []
    unrecognised: list[str] = []
    files = sorted(_SRC_ROOT.rglob("*.py"))
    for path in files:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in tree.body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if not node.name.startswith("invalidate"):
                continue
            module = _module_path_to_name(path)
            args = list(node.args.posonlyargs) + list(node.args.args)
            key = (module, node.name)
            if args and args[0].arg == "model_id":
                model_scoped.append(key)
            elif not args and not node.args.vararg and (
                key in _NON_MODEL_SCOPED_INVALIDATORS
            ):
                continue
            else:
                unrecognised.append(
                    f"{module}.{node.name}"
                    f"({', '.join(a.arg for a in args)})"
                )
    return model_scoped, unrecognised, len(files)


def test_the_invalidator_scanner_actually_scans() -> None:
    """Anti-blind-spot: a scanner that silently found nothing would make the
    coverage test below vacuously green. Pin a floor on both the files walked
    and the invalidators discovered. Bug-8517 intentionally removed the dead
    live-metadata invalidator, so the current floor is eight; the coverage
    test below still enumerates every invalidator that remains."""
    model_scoped, _, files_scanned = _discover_invalidators()
    assert files_scanned >= 30, (
        f"the AST scan walked only {files_scanned} files under {_SRC_ROOT} — "
        "the discovery mechanism is broken, not the code it verifies"
    )
    assert len(model_scoped) >= 8, (
        f"only {len(model_scoped)} model-scoped invalidators discovered: "
        f"{model_scoped}. If one was legitimately removed, lower this floor "
        "deliberately; do not let the scanner quietly stop finding them."
    )


def test_every_invalidator_has_a_recognised_shape() -> None:
    """Fail CLOSED. A new ``invalidate*`` function must either take ``model_id``
    first (model-scoped -> must be on the eviction list) or be registered in
    ``_NON_MODEL_SCOPED_INVALIDATORS`` with a reason. Anything else fails here
    rather than being assumed harmless."""
    _, unrecognised, _ = _discover_invalidators()
    assert not unrecognised, (
        "unclassified cache invalidator(s): "
        + ", ".join(unrecognised)
        + ". Either take ``model_id`` as the first parameter and add the call "
        "to routes._evict_model_caches, or register the symbol in "
        "_NON_MODEL_SCOPED_INVALIDATORS with the reason it is not "
        "deploy-scoped."
    )


async def test_evict_model_cache_calls_discovered_module_invalidators() -> None:
    """Bounded enumeration of module-level invalidate functions.

    Every module-level ``invalidate*(model_id, ...)`` in the query-router ``src``
    tree is patched and ``evict_model_cache`` is run once; each one must have
    been called. Adding a new deploy-scoped cache and forgetting to wire its
    invalidator now fails here instead of serving stale governed content for a
    cache TTL after a deploy.
    """
    model_scoped, unrecognised, _ = _discover_invalidators()
    assert not unrecognised, unrecognised

    mocks: dict[tuple[str, str], MagicMock] = {}
    patches: list[object] = []
    for module_name, fn_name in model_scoped:
        module = importlib.import_module(module_name)
        mock = MagicMock()
        mocks[(module_name, fn_name)] = mock
        patches.append(patch.object(module, fn_name, new=mock))

    with contextlib.ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        await _routes._evict_model_caches(_MODEL_ID)

    missing = sorted(
        f"{module}.{fn}" for (module, fn), mock in mocks.items()
        if not mock.called
    )
    assert not missing, (
        "deploy-scoped cache invalidator(s) missing from "
        "routes._evict_model_caches: " + ", ".join(missing)
    )


# ---------------------------------------------------------------------------
# Bug-9219 / Bug-9224 — the deployed @-object catalogue L13 consumes
# ---------------------------------------------------------------------------
#
# Both frontend halves were blocked on the same missing thing: no
# snapshot-authoritative way to ask "which @-objects can a query on this model
# actually resolve?". The SPA's only source was model-service's LIVE draft CRUD,
# which describes the DRAFT model — so a picker built on it offers objects
# queries cannot resolve and hides ones they can. That is the same authority
# split this module exists to close, so the catalogue is served from the
# DEPLOYED SNAPSHOT and refuses when it cannot read one.


def _catalogue_snapshot() -> dict:
    return _snapshot(
        parameters=[
            {"name": "@region", "param_type": "string",
             "default_value": "EMEA", "allowed_values": ["EMEA", "APAC"],
             "display_name": "Region", "description": "Sales region"},
            # No default: the caller MUST supply a value or the query is
            # refused, and the SPA has to know that to mark the field required.
            {"name": "@AsOfDate", "param_type": "date", "default_value": None},
        ],
        named_sets=[
            {"name": "TopRegions", "list_type": "sql_fixed",
             "builder_definition": {"type": "topN", "data_type": "string",
                                    "saved_query": "SELECT region FROM acme GROUP BY region",
                                    "members": ["LON", "NYC"]}},
            # The acme-demo shape: an MDX EXPRESSION set with no member list.
            {"name": "Top 5 Countries by Revenue", "list_type": "dynamic_top_n",
             "expression": "[Base Set]"},
            # A dynamic SQL list that has never been refreshed-and-redeployed.
            {"name": "PendingList", "list_type": "sql_fixed",
             "builder_definition": {"type": "topN", "data_type": "string",
                                    "members": []}},
        ],
    )


async def test_catalogue_distinguishes_calculated_lists_from_mdx_and_unavailable_lists(monkeypatch) -> None:
    """The machine-readable answer to "@Top5Countries returns 400".

    An MDX-expression set genuinely cannot be expanded by a SQL query — it
    stores ``TopCount(...)``, not a member list — so the honest contract is to
    publish that verdict as a STABLE CODE the client can translate, instead of
    every client rediscovering it from a 400 body.
    """
    import httpx
    from fastapi import FastAPI

    from shared.auth.middleware import CurrentUser, get_current_user
    from shared.middleware.internal_bypass import INTERNAL_BYPASS_HEADER, is_internal_request_header
    from shared.schemas.domains.governance_advanced import NAMED_SET_DEPLOYMENT_CONFLICT_DETAIL
    from src.api import named_list_binding

    async def explain(body, *args, **kwargs):
        return types.SimpleNamespace(route_type="source")

    monkeypatch.setattr(qr_query_explain, "_handle_explain", explain)
    async_client = httpx.AsyncClient
    owner_result = httpx.Response(200, json=[{
        "name": "Top 5 Countries by Revenue", "persona_visible": True,
    }])

    def owner(request):
        admitted = (
            request.url.params.get("sql_catalogue") == "true"
            and request.url.params.get("expected_deployed_version_id") == _VERSION_ID
            and request.headers.get("Authorization") == "Bearer consumer"
            and is_internal_request_header(request.headers.get(INTERNAL_BYPASS_HEADER))
        )
        if not admitted:
            return httpx.Response(403)
        if isinstance(owner_result, Exception):
            raise owner_result
        return owner_result

    monkeypatch.setattr(
        named_list_binding.httpx, "AsyncClient",
        lambda **kwargs: async_client(transport=httpx.MockTransport(owner), **kwargs),
    )
    snapshot = _catalogue_snapshot()
    db = _db(snapshot=snapshot)
    user = types.SimpleNamespace(raw_token="consumer")
    result = await _routes._build_deployed_named_objects(_MODEL_ID, db, current_user=user)
    # A caller that reads only the Named Queries gets the same ones, and no list is bound.
    with monkeypatch.context() as unbound:
        unbound.setattr(named_list_binding.httpx, "AsyncClient", None)
        queries_only = await _routes._build_deployed_named_objects(
            _MODEL_ID, db, current_user=user, include_named_sets=False,
        )
    assert queries_only.named_sets == []
    assert queries_only.named_queries == result.named_queries

    by_name = {n.name: n for n in result.named_sets}
    assert by_name["TopRegions"].sql_usable is True
    assert by_name["TopRegions"].member_count is None
    assert by_name["TopRegions"].unusable_reason is None

    mdx = by_name["Top 5 Countries by Revenue"]
    assert mdx.sql_usable is False
    assert mdx.unusable_reason == _routes.NAMED_OBJECT_MDX_ONLY

    # A calculated list needs a serving query, even if a refresh once stored members.
    assert "PendingList" not in by_name
    _routes._owner_params_named_list_resolver.invalidate_named_list_cache(_MODEL_ID)
    snapshot["named_sets"][0]["builder_definition"]["members"] = []
    empty_refresh = await _routes._build_deployed_named_objects(
        _MODEL_ID, _db(snapshot=snapshot), current_user=user,
    )
    assert empty_refresh.named_sets == result.named_sets

    async def tenant_db(_tenant_id):
        yield _db(snapshot=snapshot)

    monkeypatch.setattr(_routes._owner_db_session, "get_tenant_db", tenant_db)
    monkeypatch.setattr(_routes._owner_auth_project_access, "load_authorized_model", AsyncMock())
    monkeypatch.setattr(qr_persona_gate, "resolve_execution_persona", AsyncMock(return_value=None))
    app = FastAPI()
    app.include_router(_routes.router)
    app.dependency_overrides[get_current_user] = lambda: CurrentUser(
        "modeller", "tenant", "modeller@example.test", role="tenant_admin", raw_token="consumer",
    )
    async with async_client(transport=httpx.ASGITransport(app=app), base_url="http://router") as client:
        url = f"/models/{_MODEL_ID}/named-objects"
        for owner_result, status, detail in (
            (httpx.Response(409), 409, NAMED_SET_DEPLOYMENT_CONFLICT_DETAIL),
            (httpx.Response(503), 503, "Governed compatibility unavailable"),
            (httpx.Response(200, json=[{"name": "Top 5 Countries by Revenue"}]), 503,
             "Governed compatibility unavailable"),
            (httpx.ConnectError("owner unreachable"), 503, "Governed compatibility unavailable"),
        ):
            refusal = await client.get(url)
            assert refusal.status_code == status, refusal.text
            assert refusal.json() == {"detail": detail}

        owner_result = httpx.Response(200, json=[])
        empty_owner_catalogue = await client.get(url)
        assert empty_owner_catalogue.status_code == 200, empty_owner_catalogue.text
        assert [entry["name"] for entry in empty_owner_catalogue.json()["named_sets"]] == ["TopRegions"]

    async def relation_refusal(name):
        body = _routes.ExecuteRequest(model_id=_MODEL_ID, raw_query=f'SELECT * FROM "@{name}"')
        with pytest.raises(HTTPException) as refused:
            await _routes.resolve_named_query_definition(
                _db(snapshot=snapshot), body, name, persona=None, bearer=user.raw_token,
            )
        return refused.value.status_code, refused.value.detail.replace(name, "<name>")

    hidden_set = "Top 5 Countries by Revenue"
    absent_refusal = await relation_refusal("Missing Set")
    assert await relation_refusal(hidden_set) == absent_refusal
    owner_result = httpx.Response(503)
    assert await relation_refusal(hidden_set) == absent_refusal
    owner_result = httpx.Response(200, json=[{"name": hidden_set, "persona_visible": True}])
    assert "is a named list" in (await relation_refusal(hidden_set))[1]


async def test_bug_9224_the_catalogue_publishes_the_session_var_override_key() -> None:
    """The SPA could not override a parameter at all; this is what unblocks it.

    ``session_var_key`` is PUBLISHED rather than left for the client to
    assemble: the gateway lower-cases the key (Postgres GUC semantics), so a
    client that built ``app.<AuthoredCase>`` from the parameter name would
    silently never match and the override would appear to do nothing.
    """
    db = _db(snapshot=_snapshot(parameters=_catalogue_snapshot()["model_parameters"]))

    result = await _routes._build_deployed_named_objects(_MODEL_ID, db)

    by_name = {p.name: p for p in result.parameters}
    assert set(by_name) == {"region", "AsOfDate"}

    region = by_name["region"]
    assert region.canonical_name == "@region"
    assert region.session_var_key == "app.region"
    assert region.param_type == "string"
    assert region.default_value == "EMEA"
    assert region.allowed_values == ["EMEA", "APAC"]
    assert region.has_default is True

    # A mixed-case name still yields a LOWER-CASED key — the whole point.
    as_of = by_name["AsOfDate"]
    assert as_of.canonical_name == "@AsOfDate"
    assert as_of.session_var_key == "app.asofdate"
    assert as_of.has_default is False


async def test_bug9493_sigil_and_bare_names_remain_distinct_catalogue_identities() -> None:
    """Bug-9493 + R2-PCR-002: ``@Region`` and legacy ``Region`` stay distinct
    and fail closed for overrides.

    Pre-fix code stripped the leading ``@`` for both ``name`` and
    ``session_var_key``, so two persisted parameters became one SPA field with
    one binding key. The catalogue must retain exact identity. Because
    supported SQL can only address ``@Name`` placeholders, both colliding rows
    must be ``sql_usable=false`` — advertising a usable ``app.legacy.*``
    override would be a silent no-op (R2-PCR-002).
    """
    db = _db(snapshot=_snapshot(parameters=[
        {"name": "@Region", "param_type": "string", "default_value": "EMEA",
         "display_name": "Region (sigil)"},
        {"name": "Region", "param_type": "string", "default_value": "APAC",
         "display_name": "Region (legacy)"},
    ]))

    result = await _routes._build_deployed_named_objects(_MODEL_ID, db)

    by_canonical = {p.canonical_name: p for p in result.parameters}
    assert set(by_canonical) == {"@Region", "Region"}
    assert by_canonical["@Region"].name == "Region"
    assert by_canonical["@Region"].session_var_key == "app.region"
    assert by_canonical["Region"].name == "Region"
    assert by_canonical["Region"].session_var_key == "app.legacy.region"
    # Distinct binding keys so identities remain auditable.
    assert len({p.session_var_key for p in result.parameters}) == 2
    # R2-PCR-002: neither colliding row is a usable SQL override.
    assert by_canonical["@Region"].sql_usable is False
    assert by_canonical["Region"].sql_usable is False
    assert by_canonical["@Region"].unusable_reason == _routes.PARAMETER_SIGIL_BARE_COLLISION
    assert by_canonical["Region"].unusable_reason == _routes.PARAMETER_SIGIL_BARE_COLLISION


async def test_r2_pcr_002_non_colliding_parameters_remain_sql_usable() -> None:
    """A lone ``@Region`` (no bare twin) must stay editable."""
    db = _db(snapshot=_snapshot(parameters=[
        {"name": "@Region", "param_type": "string", "default_value": "EMEA"},
    ]))

    result = await _routes._build_deployed_named_objects(_MODEL_ID, db)

    assert len(result.parameters) == 1
    assert result.parameters[0].sql_usable is True
    assert result.parameters[0].unusable_reason is None
    assert result.parameters[0].session_var_key == "app.region"


async def test_the_catalogue_reports_the_deploy_pointer_it_was_built_from() -> None:
    """A client caches the catalogue and refetches when the pointer moves —
    the same key every deploy-scoped cache in this service uses."""
    db = _db(snapshot=_snapshot())

    result = await _routes._build_deployed_named_objects(_MODEL_ID, db)

    assert result.deployed_version_id == _VERSION_ID
    assert result.model_id == _MODEL_ID


async def test_an_undeployed_model_has_an_empty_catalogue() -> None:
    """Nothing is resolvable on an undeployed model, which is the truth. It must
    NOT fall back to listing the draft objects — that is the exact mismatch
    that makes a picker offer tokens queries then reject."""
    db = _db(deployed=False)

    result = await _routes._build_deployed_named_objects(_MODEL_ID, db)

    assert result.parameters == []
    assert result.named_sets == []
    assert result.named_queries == []
    assert result.deployed_version_id is None


async def test_an_unreadable_deployment_refuses_rather_than_reporting_empty() -> None:
    """A deployed model whose snapshot cannot be read returns a conflict.

    An empty catalogue here would read to the SPA as "this model has no
    parameters" — a confident wrong answer, which is worse than an outage.
    """
    db = _db(snapshot=None)

    with pytest.raises(HTTPException) as exc:
        await _routes._build_deployed_named_objects(_MODEL_ID, db)

    assert exc.value.status_code == 409
    assert exc.value.detail["error_code"] == "DEPLOYED_SNAPSHOT_INVALID"


@pytest.mark.parametrize("statement", [
    "SELECT region FROM acme GROUP BY region",
    "SELECT region FROM acme WHERE region = @region GROUP BY region",
])
async def test_text_order_refuses_an_invalid_deployment(monkeypatch, statement) -> None:
    """Text order discovery preserves the deployment refusal through binding and parameter lookup."""
    from shared.auth.middleware import CurrentUser
    from shared.db.models import Model
    from src.api import text_order

    db = _db(snapshot=None)

    async def tenant_db(_tenant_id):
        yield db

    monkeypatch.setattr(text_order.db_session, "get_tenant_db", tenant_db)
    monkeypatch.setattr(
        text_order.project_access, "load_authorized_model",
        AsyncMock(return_value=await db.get(Model, _MODEL_ID)),
    )
    monkeypatch.setattr(text_order, "resolve_execution_persona", AsyncMock(return_value=None))
    request = text_order.TextOrderRequest(
        model_id=_MODEL_ID, statement=statement, fields=["region"],
    )
    user = CurrentUser("reader", "tenant", "reader@example.test")
    with pytest.raises(HTTPException) as exc:
        await text_order.explain_text_order(request, user)
    assert exc.value.status_code == 409
    assert exc.value.detail["error_code"] == "DEPLOYED_SNAPSHOT_INVALID"


async def test_l2_f12_a_transient_fault_in_a_catalogue_loader_is_a_typed_503() -> None:
    """L2-F12 + L2-F11 in one cell.

    F12: both ``@``-namespace loaders caught only their own typed error, so a
    transient DATABASE fault escaped as an untyped 500 — out of the very route
    whose parameter authority was rewritten one function above (Bug-9397) to
    stop doing exactly that.

    F11: the refusal must not reuse the query-path message. This route carries
    no query, and telling a catalogue caller that "this query's model
    parameters" could not be resolved describes something that does not exist.
    """
    db = _db(snapshot=_snapshot())

    with patch('src.params.named_list_resolver.load_named_lists', new=AsyncMock(side_effect=RuntimeError('connection reset'))):
        with pytest.raises(HTTPException) as exc:
            await _routes._build_deployed_named_objects(_MODEL_ID, db)

    assert exc.value.status_code == 503
    assert exc.value.detail == (
        _routes._DEPLOY_AUTHORITY_CATALOGUE_UNAVAILABLE_DETAIL
    )
    assert "this query's" not in str(exc.value.detail)


async def test_l2_f12_a_transient_fault_in_the_named_query_loader_is_a_typed_503() -> None:
    """The same widening on the second loader. Fixing one and not the other is
    the shared-primitive half-fix this repo keeps finding."""
    db = _db(snapshot=_snapshot())

    with patch('src.routing.named_query_resolver.load_named_query_availability', new=AsyncMock(side_effect=RuntimeError('connection reset'))):
        with pytest.raises(HTTPException) as exc:
            await _routes._build_deployed_named_objects(_MODEL_ID, db)

    assert exc.value.status_code == 503
    assert exc.value.detail == (
        _routes._DEPLOY_AUTHORITY_CATALOGUE_UNAVAILABLE_DETAIL
    )


async def test_catalogue_reports_a_transient_authority_failure_as_unavailable() -> None:
    """The shared ``_resolve_parameter_authority`` 503 reaches this route too.
    Its message names "this query's model parameters"; the catalogue caller
    never sent a query, so the detail must be the catalogue one."""
    db = _db(snapshot=_snapshot(), get_raises=RuntimeError("connection reset"))

    with pytest.raises(HTTPException) as exc:
        await _routes._build_deployed_named_objects(_MODEL_ID, db)

    assert exc.value.status_code == 503
    assert exc.value.detail == (
        _routes._DEPLOY_AUTHORITY_CATALOGUE_UNAVAILABLE_DETAIL
    )


async def test_the_catalogue_publishes_named_query_columns_as_name_type_pairs(monkeypatch) -> None:
    """``output_columns`` is a list of ``{"name", "type"}`` dicts at the
    producer (``shared.schemas.domains.governance_advanced.NamedQueryOutputColumn``),
    NOT a list of strings.

    Found while reviewing this lane's own new endpoint: the first draft did
    ``[str(c) for c in output_columns]``, which publishes the literal text
    ``"{'name': 'branch_id', 'type': 'string'}"`` as a column name — a picker
    built on it would offer that string to the user. Producer/consumer field
    alignment is exactly the rule this violates, so it gets a guard.
    """
    snap = _snapshot()
    snap["named_queries"] = [{
        "id": "11111111-1111-1111-1111-111111111111",
        "name": "leads",
        "definition_sql": "SELECT branch_id, amount, legacy_col FROM acme",
        "shape": "projection",
        "output_columns": [
            {"name": "branch_id", "type": "string"},
            {"name": "amount", "type": "number"},
            # Legacy snapshots may hold a bare string.
            "legacy_col",
            # Unnamed entries are dropped, never published as an empty column.
            {"type": "string"},
        ],
    }]
    db = _db(snapshot=snap)
    monkeypatch.setattr(qr_query_explain, "_handle_explain", AsyncMock())

    result = await _routes._build_deployed_named_objects(_MODEL_ID, db)

    assert len(result.named_queries) == 1
    cols = result.named_queries[0].output_columns
    assert [c.name for c in cols] == ["branch_id", "amount", "legacy_col"]
    assert [c.type for c in cols] == ["string", "number", None]
    assert result.named_queries[0].sql_usable is True
    assert result.named_queries[0].id == snap["named_queries"][0]["id"]


async def test_catalogue_publishes_only_validated_artifact_output_types(monkeypatch) -> None:
    """Bug-13094: the router wires refreshed types to the pinned output list."""
    snap = _snapshot()
    snap["named_queries"] = [{
        "id": "11111111-1111-1111-1111-111111111111",
        "name": "leads", "definition_sql": "SELECT amount FROM acme",
        "shape": "projection",
        "output_columns": [{"name": "amount", "type": "number"}],
    }]
    lookup = AsyncMock(return_value=({
        "amount": "NUMERIC(24,6)", "unpublished_column": "text",
    }, "run-2"))
    monkeypatch.setattr(qr_named_query_execution, "_current_named_query_artifact_types", lookup)
    monkeypatch.setattr(qr_query_explain, "_handle_explain", AsyncMock())

    result = await _routes._build_deployed_named_objects(_MODEL_ID, _db(snapshot=snap))

    assert result.named_queries[0].artifact_column_types == {"amount": "NUMERIC(24,6)"}
    assert result.named_queries[0].artifact_generation == "run-2"
    assert lookup.await_count == 1


async def test_a_named_query_with_no_definition_is_withheld() -> None:
    """A snapshot row with an empty ``definition_sql`` cannot serve, so the
    catalogue must not advertise it as available."""
    snap = _snapshot()
    snap["named_queries"] = [{
        "id": "22222222-2222-2222-2222-222222222222",
        "name": "broken", "definition_sql": "", "shape": "projection",
    }]
    db = _db(snapshot=snap)

    result = await _routes._build_deployed_named_objects(_MODEL_ID, db)

    assert result.named_queries == []


def _two_named_query_snapshot() -> dict:
    """One Named Query a restricted persona can run, one it cannot."""
    snap = _snapshot()
    snap["named_queries"] = [
        {
            "id": "33333333-3333-3333-3333-333333333333",
            "name": "in_scope", "shape": "aggregated",
            "definition_sql":
                "SELECT region, SUM(txns) AS n FROM acme GROUP BY region",
            "output_columns": [{"name": "region", "type": "string"}],
        },
        {
            "id": "44444444-4444-4444-4444-444444444444",
            "name": "out_of_scope", "shape": "aggregated",
            "definition_sql":
                "SELECT region, SUM(secret) AS n FROM acme GROUP BY region",
            "output_columns": [{"name": "region", "type": "string"}],
        },
    ]
    return snap


@pytest.mark.parametrize("family", ["named_sets", "named_queries"])
async def test_sql_catalogue_distinguishes_bind_refusal_from_unavailable_authority(monkeypatch, family):
    import httpx
    from fastapi import FastAPI

    from shared.auth.middleware import CurrentUser, get_current_user

    snapshot = _two_named_query_snapshot() if family == "named_queries" else _snapshot(
        named_sets=[_catalogue_snapshot()["named_sets"][0]],
    )

    async def tenant_db(_tenant_id):
        yield _db(snapshot=snapshot)

    monkeypatch.setattr(_routes._owner_db_session, "get_tenant_db", tenant_db)
    monkeypatch.setattr(_routes._owner_auth_project_access, "load_authorized_model", AsyncMock())
    monkeypatch.setattr(qr_persona_gate, "resolve_execution_persona", AsyncMock(return_value=None))
    explain = AsyncMock()
    monkeypatch.setattr(qr_query_explain, "_handle_explain", explain)
    app = FastAPI()
    app.include_router(_routes.router)
    app.dependency_overrides[get_current_user] = lambda: CurrentUser(
        "reader", "tenant", "reader@example.test", role="tenant_admin", raw_token="consumer",
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://router") as client:
        url = f"/models/{_MODEL_ID}/named-objects"
        for failure, status in (
            (HTTPException(409, "binding deployment changed"), 409),
            (HTTPException(503, "binding authority unavailable"), 503),
            (RuntimeError("binding connection lost"), 503),
        ):
            explain.side_effect = failure
            response = await client.get(url)
            assert response.status_code == status, response.text
            assert str(failure) not in response.text

        explain.side_effect = HTTPException(422, "Unavailable field")
        refused = await client.get(url)
        _routes._owner_params_named_list_resolver.invalidate_named_list_cache(_MODEL_ID)
        _routes._owner_routing_named_query_resolver.invalidate_named_query_cache(_MODEL_ID)
        snapshot[family] = []
        empty = await client.get(url)
        assert refused.status_code == empty.status_code == 200
        assert refused.json() == empty.json()


async def test_bug_9186_the_catalogue_advertises_only_what_binds(
    monkeypatch,
) -> None:
    """Rule 4: a Named Query is advertised to a persona iff it BINDS for it.

    The verdict is the router's own plan path (``_handle_explain`` under the
    persona), so the catalogue and the executor cannot disagree. Before this
    the route applied NO persona filter at all and offered every deployed
    Named Query to every caller -- including on an embed-reachable surface
    (audit row A17).
    """
    planned: list[str] = []

    async def fake_explain(body, db, principal=None, persona_id=None,
                           persona=None, **kwargs):
        planned.append(body.raw_query)
        if "secret" in body.raw_query:
            raise HTTPException(status_code=403, detail="denied")
        return types.SimpleNamespace(route_type="source")

    monkeypatch.setattr(qr_query_explain, "_handle_explain", fake_explain)
    persona = types.SimpleNamespace(id=uuid.uuid4())
    db = _db(snapshot=_two_named_query_snapshot())

    result = await _routes._build_deployed_named_objects(
        _MODEL_ID, db, persona=persona,
    )

    assert [(n.id, n.name) for n in result.named_queries] == [
        ("33333333-3333-3333-3333-333333333333", "in_scope")
    ]
    # Both definitions were actually planned -- the verdict is a bind, not a
    # name scan over the definition text.
    assert len(planned) == 2
    assert any("secret" in sql for sql in planned)


async def test_bug_10565_probe_plans_under_the_callers_principal(
    monkeypatch,
) -> None:
    """Bug-10565: the bind probe ran with ``principal=None``, so row-security
    refusals that ``/execute`` raises for the caller (misconfigured rule,
    cross-source mapping, security-owner selection) never reached it and the
    picker listed a Named Query the same caller is then refused. The probe now
    plans under the caller's principal on every request."""
    from shared.security.predicate_compiler import Principal

    seen: list[object] = []

    async def fake_explain(body, db, principal=None, persona_id=None,
                           persona=None, **kwargs):
        seen.append(principal)
        if principal is not None and principal.user_identity == "refused@x":
            raise HTTPException(status_code=403, detail="row security refuses")
        return types.SimpleNamespace(route_type="source")

    monkeypatch.setattr(qr_query_explain, "_handle_explain", fake_explain)
    persona = types.SimpleNamespace(id=uuid.uuid4())
    allowed = Principal(user_identity="allowed@x")
    refused = Principal(user_identity="refused@x")

    ok = await _routes._build_deployed_named_objects(
        _MODEL_ID, _db(snapshot=_two_named_query_snapshot()),
        persona=persona, principal=allowed,
    )
    denied = await _routes._build_deployed_named_objects(
        _MODEL_ID, _db(snapshot=_two_named_query_snapshot()),
        persona=persona, principal=refused,
    )

    assert [n.name for n in ok.named_queries] == ["in_scope", "out_of_scope"]
    # Same persona, same definitions: the second caller's verdict is planned
    # under its own principal.
    assert denied.named_queries == []
    assert allowed in seen and refused in seen
    assert None not in seen


async def test_named_object_visibility_rebinds_after_policy_tightens(monkeypatch) -> None:
    denied = False

    async def fake_explain(body, db, principal=None, persona_id=None, persona=None, **kwargs):
        if denied and "SUM(txns)" in body.raw_query:
            raise HTTPException(status_code=403, detail="measure no longer visible")
        return types.SimpleNamespace(route_type="source")

    monkeypatch.setattr(qr_query_explain, "_handle_explain", fake_explain)
    db = _db(snapshot=_two_named_query_snapshot())
    persona = types.SimpleNamespace(id=uuid.uuid4())

    first = await _routes._build_deployed_named_objects(_MODEL_ID, db, persona=persona)
    assert [n.name for n in first.named_queries] == ["in_scope", "out_of_scope"]

    denied = True
    second = await _routes._build_deployed_named_objects(_MODEL_ID, db, persona=persona)
    assert [n.name for n in second.named_queries] == ["out_of_scope"]


async def test_catalogue_refuses_partial_results_after_a_successful_bind(monkeypatch) -> None:
    async def explain(body, *args, **kwargs):
        if "secret" in body.raw_query:
            raise RuntimeError("the plan path is unavailable")
        return types.SimpleNamespace(route_type="source")

    monkeypatch.setattr(qr_query_explain, "_handle_explain", explain)
    persona = types.SimpleNamespace(id=uuid.uuid4())
    db = _db(snapshot=_two_named_query_snapshot())

    with pytest.raises(HTTPException) as exc:
        await _routes._build_deployed_named_objects(_MODEL_ID, db, persona=persona)
    assert exc.value.status_code == 503


@pytest.mark.parametrize("unavailable_status", [409, 503, None])
@pytest.mark.parametrize("saved_item", [False, True])
async def test_batch_withholds_list_with_an_unproved_dependency(monkeypatch, unavailable_status, saved_item):
    import httpx
    from fastapi import FastAPI
    from shared.auth.middleware import CurrentUser, get_current_user
    from shared.db.models import Model
    from shared.semantic.named_set_deadline import NAMED_SET_DEADLINE_HEADER

    snapshot = _snapshot(named_sets=[
        {"name": "BaseSet", "list_type": "advanced_mdx", "expression": "[region].[region].Members"},
        {"name": "ParentList", "list_type": "sql_fixed",
         "builder_definition": {"type": "sql_query", "data_type": "string",
                                "saved_query": "SELECT region FROM acme WHERE region IN (@BaseSet)"}},
    ])
    statement = "SELECT region FROM acme WHERE region IN (@ParentList)"
    snapshot["named_queries"] = [{
        "id": str(uuid.uuid4()), "name": "RegionQuery", "definition_sql": statement,
    }]
    db = _db(snapshot=snapshot)
    persona = types.SimpleNamespace(id=uuid.uuid4(), default_filters={})

    async def tenant_db(_tenant_id):
        yield db

    async def model_service(request):
        selected = request.url.params
        if (selected.get("persona_id") == str(persona.id)
                and selected.get("expected_deployed_version_id") == _VERSION_ID
                and request.headers.get("Authorization") == "Bearer consumer"):
            if unavailable_status is None:
                await asyncio.Event().wait()
            return httpx.Response(unavailable_status)
        return httpx.Response(403)

    monkeypatch.setattr(_routes._owner_db_session, "get_tenant_db", tenant_db)
    monkeypatch.setattr(_routes._owner_auth_project_access, "load_authorized_model",
                        AsyncMock(return_value=await db.get(Model, _MODEL_ID)))
    monkeypatch.setattr(qr_persona_gate, "resolve_execution_persona", AsyncMock(return_value=persona))
    app = FastAPI()
    app.include_router(_routes.router)
    app.dependency_overrides[get_current_user] = lambda: CurrentUser(
        "reader", "tenant", "reader@example.test", role="tenant_admin", raw_token="consumer",
    )
    async_client = httpx.AsyncClient
    async with async_client(transport=httpx.ASGITransport(app=app), base_url="http://router") as client:
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: async_client(
            transport=httpx.MockTransport(model_service), **kwargs,
        ))
        budget = 0.7
        headers = {NAMED_SET_DEADLINE_HEADER: str(time.time() + budget)} if unavailable_status is None else {}
        async with asyncio.timeout(budget):
            response = await client.post("/explain/batch", headers=headers, json={
                "model_id": _MODEL_ID,
                "expected_deployed_version_id": _VERSION_ID,
                "require_verdicts": True,
                "saved_item": saved_item,
                "statements": ["SELECT * FROM @RegionQuery" if saved_item else statement],
            })
    assert response.status_code == 200, response.text
    assert response.json()["verdicts"] == [False]


@pytest.mark.parametrize("catalogue_status, sql_only", [
    (200, False), (409, False), (503, False), (200, True), (409, True), (503, True),
    ("slow definition", False), ("slow definition", True), ("slow preparation", True),
])
async def test_batch_placeholder_refusal_is_independent_of_a_withheld_set(
    monkeypatch, catalogue_status, sql_only,
):
    """Return equivalent refusals for withheld and absent sets (Bug-16854, Bug-18435)."""
    import httpx
    from fastapi import FastAPI
    from shared.auth.middleware import CurrentUser, get_current_user
    from shared.db.models import Model
    from shared.semantic.named_set_deadline import NAMED_SET_DEADLINE_HEADER

    entry = {"name": "Private Set", "list_type": "advanced_mdx",
             "expression": "[region].[region].Members"}
    if sql_only:
        entry.update(list_type="sql_fixed", builder_definition={
            "type": "fixedMembers", "dimension": "region", "data_type": "string",
            "members": ["Private"],
        })
    preparations = []
    if catalogue_status == "slow preparation":
        entry["builder_definition"].update(
            type="sql_query", saved_query="SELECT region FROM acme",
        )

        async def delayed_prepare(*args, **kwargs):
            preparations.append(args)
            await asyncio.Event().wait()

        monkeypatch.setattr("src.api.named_list_binding.saved_query_persona_relations", delayed_prepare)
    db = _db(snapshot={} if sql_only and catalogue_status == 503 else _snapshot(named_sets=[entry]))
    persona = types.SimpleNamespace(id=uuid.uuid4(), default_filters={})

    async def tenant_db(_tenant_id):
        yield db

    slow = isinstance(catalogue_status, str)
    expected_status = 409 if sql_only and catalogue_status in {409, 503} else 200

    async def model_service(request):
        assert request.url.params["persona_id"] == str(persona.id)
        assert request.url.params["expected_deployed_version_id"] == _VERSION_ID
        assert request.headers["Authorization"] == "Bearer consumer"
        if slow:
            deadline = float(request.headers.get(NAMED_SET_DEADLINE_HEADER, time.time() + 60))
            try:
                async with asyncio.timeout((deadline - time.time()) * 0.8):
                    await asyncio.Event().wait()
            except TimeoutError:
                pass
        return httpx.Response(catalogue_status if isinstance(catalogue_status, int) else 200, json=[])

    explain = _routes._handle_explain

    async def explain_through_surface(body, *args, **kwargs):
        if sql_only and "@" not in body.raw_query:
            if catalogue_status == "slow definition":
                await asyncio.Event().wait()
            raise HTTPException(status_code=503, detail="Individual definition could not be proved")
        return await explain(body, *args, **kwargs)

    monkeypatch.setattr(qr_query_explain, "_handle_explain", explain_through_surface)
    monkeypatch.setattr(_routes._owner_db_session, "get_tenant_db", tenant_db)
    monkeypatch.setattr(_routes._owner_auth_project_access, "load_authorized_model",
                        AsyncMock(return_value=await db.get(Model, _MODEL_ID)))
    monkeypatch.setattr(qr_persona_gate, "resolve_execution_persona", AsyncMock(return_value=persona))
    app = FastAPI()
    app.include_router(_routes.router)
    app.dependency_overrides[get_current_user] = lambda: CurrentUser(
        "reader", "tenant", "reader@example.test", role="tenant_admin", raw_token="consumer",
    )
    async_client = httpx.AsyncClient
    async with async_client(transport=httpx.ASGITransport(app=app), base_url="http://router") as client:
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: async_client(
            transport=httpx.MockTransport(model_service), **kwargs,
        ))
        responses = []
        for statement in ('SELECT region FROM acme WHERE region IN (@"{}")', 'SELECT * FROM @"{}"'):
            for name in ("Private Set", "Missing Set"):
                budget = 0.5
                headers = {NAMED_SET_DEADLINE_HEADER: str(time.time() + budget)} if slow else {}
                async with asyncio.timeout(budget if slow else None):
                    responses.append(await client.post("/explain/batch", json={
                        "model_id": _MODEL_ID,
                        "require_verdicts": True,
                        "saved_item": "WHERE" not in statement,
                        **({"expected_deployed_version_id": str(uuid.uuid4())}
                           if sql_only and catalogue_status == 409 else {}),
                        "statements": [statement.format(name)],
                    }, headers=headers))
    for withheld, absent in (responses[:2], responses[2:]):
        assert withheld.status_code == absent.status_code == expected_status
        assert withheld.json() == absent.json()
        if expected_status == 200:
            assert withheld.json()["verdicts"] == [False]
        if sql_only and catalogue_status == 503:
            assert withheld.json()["detail"]["error_code"] == "DEPLOYED_SNAPSHOT_INVALID"
    if catalogue_status == "slow preparation":
        # Each statement proves the withheld list once, although a FROM
        # reference consults it for parameters and again for the Named Query.
        assert len(preparations) == 2


@pytest.mark.parametrize("list_type", ["sql_fixed", "advanced_mdx"])
@pytest.mark.parametrize("batch", [False, True], ids=["explain", "batch"])
async def test_list_proofs_are_independent_of_withheld_references(monkeypatch, list_type, batch):
    """A withheld list has the same effects as an absent list (Bug-16916)."""
    import httpx
    from fastapi import FastAPI
    from shared.auth.middleware import CurrentUser, get_current_user
    from shared.db.models import Model
    from shared.semantic.named_set_deadline import NAMED_SET_DEADLINE_HEADER

    permitted = {
        "name": "Permitted", "list_type": "sql_fixed",
        "builder_definition": {"type": "fixedMembers", "dimension": "region",
                               "data_type": "string", "members": ["EMEA"]},
    }
    withheld = {
        "name": "Candidate", "list_type": list_type, "expression": "[private].[private].Members",
        "builder_definition": {"type": "sql_query", "data_type": "string",
                               "saved_query": "SELECT private FROM acme"},
    }
    db = _db(snapshot=_snapshot(named_sets=[permitted, withheld]))
    persona = types.SimpleNamespace(id=uuid.uuid4(), default_filters={})

    async def tenant_db(_tenant_id):
        yield db

    async def unavailable_model_service(_request):
        await asyncio.Event().wait()

    async def explain(body, db, **kwargs):
        if kwargs.get("named_object_bearer"):
            if "private" in body.raw_query.lower():
                await asyncio.Event().wait()
            await asyncio.sleep(0.12 if batch else 0.4)
        await _routes._bind_query_parameters(
            body, db, str(persona.id), persona=persona,
            bearer="consumer",
        )
        return types.SimpleNamespace()

    monkeypatch.setattr(qr_query_explain, "_handle_explain", explain)
    monkeypatch.setattr(_routes._owner_db_session, "get_tenant_db", tenant_db)
    monkeypatch.setattr(_routes._owner_auth_project_access, "load_authorized_model",
                        AsyncMock(return_value=await db.get(Model, _MODEL_ID)))
    monkeypatch.setattr(qr_persona_gate, "resolve_execution_persona", AsyncMock(return_value=persona))
    app = FastAPI()
    app.include_router(_routes.router)
    app.dependency_overrides[get_current_user] = lambda: CurrentUser(
        "reader", "tenant", "reader@example.test", role="tenant_admin", raw_token="consumer",
    )
    async_client = httpx.AsyncClient
    async with async_client(transport=httpx.ASGITransport(app=app), base_url="http://router") as client:
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: async_client(
            transport=httpx.MockTransport(unavailable_model_service), **kwargs,
        ))
        responses = []
        for lists in ([permitted, withheld], [permitted]):
            db = _db(snapshot=_snapshot(named_sets=lists))
            _snap.invalidate()
            _snap.reset_request_pins()
            invalidate_named_list_cache()
            budget = 0.7
            headers = {NAMED_SET_DEADLINE_HEADER: str(time.time() + budget)}
            candidate_sql = "SELECT region FROM acme WHERE region IN (@Candidate)"
            async with asyncio.timeout(budget):
                if batch:
                    responses.append(await client.post("/explain/batch", headers=headers, json={
                        "model_id": _MODEL_ID, "require_verdicts": True,
                        "expected_deployed_version_id": _VERSION_ID,
                        "statements": [candidate_sql, "SELECT region FROM acme WHERE region IN (@Permitted)"],
                    }))
                else:
                    responses.append(await client.post("/explain", headers=headers, json={
                        "model_id": _MODEL_ID, "protocol": "jdbc",
                        "raw_query": candidate_sql + " AND region IN (@Permitted)",
                    }))

    withheld_response, absent_response = responses
    assert withheld_response.status_code == absent_response.status_code == (200 if batch else 400)
    assert withheld_response.json() == absent_response.json()
    if batch:
        assert withheld_response.json() == {"verdicts": [False, True]}
    else:
        assert "Unknown placeholder(s)" in withheld_response.json()["detail"]


@pytest.mark.parametrize("list_type", ["sql_fixed", "advanced_mdx"])
async def test_parameter_validation_ignores_unrelated_calculated_list(monkeypatch, list_type):
    import httpx
    from fastapi import FastAPI
    from shared.auth.middleware import CurrentUser, get_current_user
    from shared.db.models import Model

    snapshot = _snapshot(
        parameters=[{"name": "@Region", "param_type": "string", "default_value": "EMEA"}],
        named_sets=[{
            "name": "OtherList", "list_type": list_type, "builder_definition": {
                "type": "sql_query", "data_type": "string", "saved_query": "SELECT unavailable FROM acme",
            },
            "expression": "[region].[region].Members",
        }, {
            "name": "Fixed", "list_type": "sql_fixed", "builder_definition": {
                "type": "fixedMembers", "dimension": "region", "data_type": "string", "members": ["EMEA"],
            },
        }],
    )
    db = _db(snapshot=snapshot)

    async def tenant_db(_tenant_id):
        yield db

    async def explain(body, db, **kwargs):
        if "unavailable" in body.raw_query:
            raise HTTPException(status_code=503, detail="Individual definition could not be proved")
        await _routes._bind_query_parameters(
            body, db, None,
            bearer=kwargs.get("named_object_bearer") or kwargs["current_user"].raw_token,
        )
        return types.SimpleNamespace()

    monkeypatch.setattr(qr_query_explain, "_handle_explain", explain)
    monkeypatch.setattr(_routes._owner_db_session, "get_tenant_db", tenant_db)
    monkeypatch.setattr(_routes._owner_auth_project_access, "load_authorized_model",
                        AsyncMock(return_value=await db.get(Model, _MODEL_ID)))
    monkeypatch.setattr(qr_persona_gate, "resolve_execution_persona", AsyncMock(return_value=None))
    app = FastAPI()
    app.include_router(_routes.router)
    app.dependency_overrides[get_current_user] = lambda: CurrentUser(
        "reader", "tenant", "reader@example.test", role="tenant_admin", raw_token="consumer",
    )
    async_client = httpx.AsyncClient
    async with async_client(transport=httpx.ASGITransport(app=app), base_url="http://router") as client:
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: async_client(
            transport=httpx.MockTransport(lambda _request: httpx.Response(503)), **kwargs,
        ))
        response = await client.post("/explain/batch", json={
            "model_id": _MODEL_ID, "require_verdicts": True,
            "statements": [
                "SELECT region FROM acme WHERE region = @Region",
                "SELECT region FROM acme WHERE region IN (@Fixed)",
            ],
        })
    assert response.status_code == 200, response.text
    assert response.json() == {"verdicts": [True, True]}


@pytest.mark.parametrize("snapshot", [_duplicate_lists(), _query_namespace("Leads", "leads")])
async def test_a_duplicate_key_refuses_the_catalogue(snapshot) -> None:
    db = _db(snapshot=snapshot)
    with pytest.raises(HTTPException) as exc:
        await _routes._build_deployed_named_objects(_MODEL_ID, db)

    assert exc.value.status_code == 409
    assert exc.value.detail["error_code"] == "DEPLOYED_SNAPSHOT_INVALID"


def _three_named_set_snapshot() -> dict:
    """Bug-9494: one set a restricted persona can bind, one built on a
    measure it may not use, one whose definition names no model object."""
    snap = _snapshot(named_sets=[
        {"name": "RegionList", "list_type": "sql_fixed",
         "builder_definition": {"type": "fixedMembers", "dimension": "region",
                                "data_type": "string", "members": ["EU", "US"]}},
        {"name": "TopSecret", "list_type": "sql_fixed",
         "builder_definition": {"type": "topN", "entity": "region",
                                "measure": "secret", "count": 5,
                                "saved_query": "SELECT region FROM acme GROUP BY region ORDER BY SUM(secret)",
                                "data_type": "string", "members": ["EU"]}},
        {"name": "Ghost", "list_type": "sql_fixed",
         "builder_definition": {"type": "fixedMembers", "dimension": "nowhere",
                                "data_type": "string", "members": ["x"]}},
    ])
    snap["measures"] = [{"id": "00000000-0000-0000-0000-0000000000e1", "name": "secret", "default_agg": "sum"}]
    return snap


@pytest.mark.parametrize("choose_persona", [False, True])
async def test_named_sets_are_advertised_only_when_they_bind(
    monkeypatch, choose_persona,
) -> None:
    """Rule 4 for the named-set half: the same probe model-service builds,
    planned under the persona; a refusal or an unresolvable definition hides
    the set. Before Bug-9494 every named set was listed to every persona."""
    planned: list[str] = []

    async def fake_explain(body, db, principal=None, persona_id=None,
                           persona=None, **kwargs):
        planned.append(body.raw_query)
        if "secret" in body.raw_query:
            raise HTTPException(status_code=403, detail="denied")
        return types.SimpleNamespace(route_type="source")

    monkeypatch.setattr(qr_query_explain, "_handle_explain", fake_explain)
    persona = types.SimpleNamespace(id=uuid.uuid4()) if choose_persona else None
    db = _db(snapshot=_three_named_set_snapshot())

    result = await _routes._build_deployed_named_objects(
        _MODEL_ID, db, persona=persona,
    )

    assert [n.name for n in result.named_sets] == ["RegionList"]


@pytest.mark.parametrize("service", [False, True], ids=["tenant-admin", "scoped-service"])
async def test_deploy_endpoint_evicts_only_models_in_the_callers_tenant(monkeypatch, service):
    """A foreign model and an unknown model both leave the cache alone (Bug-14100)."""
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from shared.auth.middleware import CurrentServiceUser, CurrentUser, get_current_user
    from shared.auth.service_principal import SCOPE_CACHE_EVICT
    from shared.cache.result_cache import ResultCache
    from shared.db.models import Model

    home_tenant = "home"
    own_id, foreign_id = uuid.UUID(_MODEL_ID), uuid.uuid4()
    home_db = _db()
    foreign_db = _db()
    home_db.get = AsyncMock(
        side_effect=lambda cls, ident: object() if cls is Model and ident == own_id else None,
    )
    foreign_db.get = AsyncMock(
        side_effect=lambda cls, ident: object() if cls is Model and ident == foreign_id else None,
    )

    async def tenant_db(tenant_id):
        yield {"home": home_db, "foreign": foreign_db}[tenant_id]

    monkeypatch.setattr(_routes._owner_db_session, "get_tenant_db", tenant_db)
    app = FastAPI()
    app.include_router(_routes.router, prefix="/api/v1")
    user = (
        CurrentServiceUser(
            principal="model-service-deploy", tenant_id=home_tenant, role="tenant_admin",
            scopes=[SCOPE_CACHE_EVICT],
        )
        if service else CurrentUser("admin", home_tenant, "admin@example.test", role="tenant_admin")
    )
    app.dependency_overrides[get_current_user] = lambda: user
    cache = ResultCache(ttl_seconds=60)
    key = (str(own_id), home_tenant, "principal", "query", "", "False", "v1", "", "10", "1")
    other_key = (str(foreign_id), "foreign", *key[2:])
    cache.set(key, {"rows": [1]})
    cache.set(other_key, {"rows": [2]})
    with patch.object(qr_query_cache, "_cache", cache):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            for model_id in (foreign_id, uuid.uuid4(), own_id):
                response = await client.delete(f"/api/v1/cache/models/{model_id}")
                assert response.status_code == 204, response.text
    assert cache.get(key) is None
    assert cache.get(other_key) == {"rows": [2]}
