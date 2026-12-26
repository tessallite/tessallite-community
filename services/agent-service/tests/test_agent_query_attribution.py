"""Bug-5985 / F-030-01 -- agent-executed queries must be attributable as
agent traffic in QueryLog/Usage Analytics, not misclassified as generic
JDBC traffic.

``execute_query`` (the agent-service execution chokepoint) posts to the
query-router's ``/api/v1/execute``. ``protocol`` must stay ``"jdbc"`` (the
parser's strict-syntax/GROUP BY enforcement keys off it -- see Bug-6012),
but ``client_kind`` must carry ``"agent"`` so the query-router's shared
observed-execution path (``execute_with_observation`` ->
``record_query_success`` -> ``query_logger.log_query``) persists the
correct attribution on the QueryLog row, the same way ``client_kind`` is
already used for headless/plugin/looker traffic.
"""
from __future__ import annotations

import types
import uuid
from typing import NamedTuple
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.exec.query import execute_query
from src.result_meta import execution_result_meta
from .test_execution_scope_enforcement import ALLOWED_MODEL, _call


def _model() -> types.SimpleNamespace:
    return types.SimpleNamespace(id=ALLOWED_MODEL, slug="test-model")


class _MeasureRow(NamedTuple):
    """A query row: readable by column name and by position, like SQLAlchemy's."""

    name: str = "revenue"
    default_agg: str = "SUM"
    variant_kind: str | None = None
    semi_additive_behavior: str | None = None
    measure_type: str = "standard"


def _measure_row(name="revenue", default_agg="SUM", measure_type="standard"):
    return _MeasureRow(name=name, default_agg=default_agg, measure_type=measure_type)


class _FakeResponse:
    status_code = 200
    evidence: dict = {"route_type": "source", "cache_status": "cache_hit"}

    def json(self):
        return {**self.evidence,
            "rows": [{"computed_margin": "-12.5", "revenue": 100, "posted": "2024-01-01"}],
            "columns": ["computed_margin", "revenue", "posted"],
            "decimal_columns": ["computed_margin"],
            "column_types": {"posted": "date"},
            "column_roles": {"computed_margin": "measure", "revenue": "measure", "posted": "dimension"},
            "reason": "No active aggregate covers the requested grain and measures",
            "executed_deployed_version_id": "v1", "executed_deploy_epoch": 1,
            "executed_fact_group_id": "sales",
            "executed_persona": {"persona_id": "west"},
        }


class _FakeAsyncClient:
    """Captures the JSON body posted to query-router's /api/v1/execute."""

    captured: dict = {}

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, json=None, headers=None):
        _FakeAsyncClient.captured = {"url": url, "json": json, "headers": headers}
        return _FakeResponse()


@pytest.mark.parametrize(("evidence", "cache_evidence"), [
    pytest.param({"route_type": "source", "cache_status": "cache_hit"}, ("cache_hit", None), id="cache-hit"),
    pytest.param(
        {"route_type": "composite", "cached_parts": True, "freshness": {"is_live": False, "is_stale": False}},
        (None, True), id="combined-with-cached-parts",
    ),
])
@pytest.mark.asyncio
async def test_execute_query_sends_agent_client_kind_and_jdbc_protocol(evidence, cache_evidence):
    """A direct cache hit and a combined answer with cached parts stay
    distinct in the turn's result metadata (Bug-18469, Bug-14935, Bug-15004)."""
    db = AsyncMock()
    db.get = AsyncMock(return_value=_model())
    meas_result = MagicMock()
    meas_result.all.return_value = [_measure_row()]
    db.execute = AsyncMock(return_value=meas_result)

    with (
        patch("src.exec.query.httpx.AsyncClient", _FakeAsyncClient),
        patch.object(_FakeResponse, "evidence", evidence),
    ):
        execution = await execute_query(
            db, _call(where=[{"name": "status", "op": "in", "value": ["completed"]}]), "jwt",
            allowed_model_ids={ALLOWED_MODEL},

        )

    assert execution.rows == [{"computed_margin": "-12.5", "revenue": 100, "posted": "2024-01-01"}]
    meta = execution_result_meta(execution, limit_explicit=False)
    assert execution.route_type == evidence["route_type"]
    assert execution.freshness == evidence.get("freshness")
    assert (meta.get("cache_status"), meta.get("cached_parts")) == cache_evidence
    assert meta["route_reason"] == "No active aggregate covers the requested grain and measures"
    assert meta["drill_scope"]["deployed_version_id"] == "v1"
    assert meta["drill_scope"]["fact_group_id"] == "sales"
    assert meta["drill_scope"]["model_id"] == str(ALLOWED_MODEL)
    assert meta["drill_scope"]["persona_id"] == "west"
    assert meta["drill_scope"]["filters"] == [
        {"dimension": "status", "operator": "in", "value": ["completed"]},
    ]
    assert meta["decimal_columns"] == ["computed_margin"]
    assert meta["column_types"] == {"posted": "date"}
    assert meta["column_roles"] == {"computed_margin": "measure", "revenue": "measure", "posted": "dimension"}
    body = _FakeAsyncClient.captured["json"]
    assert body["client_kind"] == "agent"
    # protocol must stay "jdbc" -- the JDBC-strict parser branches (Bug-6012)
    # key off this value; a non-jdbc protocol would silently skip them.
    assert body["protocol"] == "jdbc"
    # Bug-9196/F01: this UUID would be a ProjectPersona id in agent-service,
    # while ExecuteRequest.persona_id is a model Persona id in query-router.
    # The two namespaces remain independent; the JWT is the only model-persona
    # authority crossing this boundary.
    assert "persona_id" not in body
    from shared.middleware.internal_bypass import INTERNAL_BYPASS_HEADER, is_internal_request_header

    headers = _FakeAsyncClient.captured["headers"]
    assert headers["Authorization"] == "Bearer jwt"
    assert is_internal_request_header(headers.get(INTERNAL_BYPASS_HEADER))


@pytest.mark.asyncio
@pytest.mark.parametrize("evidence", ["missing", "base", "structured"])
async def test_base_drill_requires_proven_access_and_representable_predicates(evidence):
    from src.tools.expressions import PredRef, normalize_predicate

    payload = _FakeResponse().json()
    if evidence == "missing":
        del payload["executed_persona"]
    else:
        payload["executed_persona"] = {"persona_id": None}
    call = _call(having=[{"name": "revenue", "op": "gt", "value": 10}])
    if evidence == "structured":
        raw = {"left": {"field": "country"}, "op": "eq", "right": {"field": "origin"}}
        call.where_refs = [PredRef(node=normalize_predicate(raw, clause="where"), raw=raw)]
    db = AsyncMock()
    db.get = AsyncMock(return_value=_model())
    meas_result = MagicMock()
    meas_result.all.return_value = [_measure_row()]
    db.execute = AsyncMock(return_value=meas_result)

    with patch("src.exec.query.httpx.AsyncClient", _FakeAsyncClient), patch.object(_FakeResponse, "json", return_value=payload):
        execution = await execute_query(db, call, "jwt", allowed_model_ids={ALLOWED_MODEL})

    assert "persona_id" not in _FakeAsyncClient.captured["json"]
    scope = execution_result_meta(execution, limit_explicit=False).get("drill_scope")
    if evidence == "missing":
        assert scope is None
    else:
        assert scope["persona_id"] is None
        if evidence == "structured":
            assert "filters" not in scope
        else:
            assert scope["filters"] == []


@pytest.mark.asyncio
async def test_project_persona_scope_is_local_and_disjoint_from_model_persona():
    """Bug-10393: retired local name gate; JWT supplies router persona authority."""
    project_persona_id = uuid.UUID("11111111-1111-1111-1111-111111111111")
    model_persona_id = uuid.UUID("22222222-2222-2222-2222-222222222222")
    assert project_persona_id != model_persona_id

    db = AsyncMock()
    db.get = AsyncMock(return_value=_model())
    meas_result = MagicMock()
    meas_result.all.return_value = [_measure_row()]
    db.execute = AsyncMock(return_value=meas_result)
    with patch("src.exec.query.httpx.AsyncClient", _FakeAsyncClient):
        await execute_query(
            db,
            _call(measures=["salary"]),
            f"jwt-with-model-persona-{model_persona_id}",
            allowed_model_ids={ALLOWED_MODEL},

        )
    body = _FakeAsyncClient.captured["json"]
    assert '"salary"' in body["raw_query"]
    assert "persona_id" not in body
    assert _FakeAsyncClient.captured["headers"]["Authorization"] == (
        f"Bearer jwt-with-model-persona-{model_persona_id}"
    )


@pytest.mark.asyncio
async def test_router_403_public_detail_becomes_refusal():
    """Bug-10393: router persona denial, not a local name check, is authoritative."""
    from src.exec.query import RouterRefusalError

    class DeniedClient(_FakeAsyncClient):
        async def post(self, url, json=None, headers=None):
            return type("Response", (), {
                "status_code": 403,
                "text": "",
                "json": lambda self: {"detail": {"message": "Object not available"}},
            })()

    db = AsyncMock()
    db.get = AsyncMock(return_value=_model())
    meas_result = MagicMock()
    meas_result.all.return_value = [_measure_row("salary")]
    db.execute = AsyncMock(return_value=meas_result)
    with patch("src.exec.query.httpx.AsyncClient", DeniedClient), \
         pytest.raises(RouterRefusalError, match="Object not available"):
        await execute_query(
            db, _call(measures=["salary"]), "jwt",
            allowed_model_ids={ALLOWED_MODEL},
        )


def test_non_json_router_403_does_not_reach_caller():
    """Bug-10393: only a structured public owner refusal may be relayed."""
    import httpx
    from src.exec.query import _public_router_refusal_message

    response = httpx.Response(403, text="<html>internal proxy diagnostic</html>")
    assert _public_router_refusal_message(response) == "The query router refused that request."


@pytest.mark.asyncio
async def test_execute_query_forwards_the_conversation_choice_for_other_models():
    """Bug-10452: composite operands on other models use the conversation's
    per-model Persona; the home model's choice stays persona_id."""
    home_choice, foreign_model, foreign_choice = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    db = AsyncMock()
    db.get = AsyncMock(return_value=_model())
    meas_result = MagicMock()
    meas_result.all.return_value = [_measure_row()]
    db.execute = AsyncMock(return_value=meas_result)
    with patch("src.exec.query.httpx.AsyncClient", _FakeAsyncClient):
        await execute_query(
            db, _call(), "jwt", allowed_model_ids={ALLOWED_MODEL},
            model_personas={str(ALLOWED_MODEL): home_choice, foreign_model: foreign_choice},
        )
    body = _FakeAsyncClient.captured["json"]
    assert body["persona_id"] == home_choice
    assert body["model_personas"] == {foreign_model: foreign_choice}


@pytest.mark.asyncio
async def test_surface_discovery_sends_other_model_choices():
    """Bug-10452: composite discovery probes operands under the same choices."""
    import asyncio
    from src.exec.model_surface import _fetch_surface_names

    home, foreign = uuid.uuid4(), str(uuid.uuid4())
    seen = {}

    class _Resp:
        status_code = 200

        def json(self):
            return {"measure_names": [], "dimension_names": []}

    class _Client:
        async def get(self, url, headers=None, params=None):
            seen["params"] = params
            return _Resp()

    try:
        await _fetch_surface_names(
            _Client(), home, {}, asyncio.Semaphore(1), "home-choice",
            {str(home): "home-choice", foreign: "foreign-choice"},
        )
    except Exception:
        pass
    assert seen["params"] == [
        ("persona_id", "home-choice"), ("model_persona", f"{foreign}:foreign-choice"),
        ("include_physical_disclosure", "true"),
    ]
