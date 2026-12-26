"""Composite KPI indicator agreement — single /evaluate vs /evaluate-batch.

B9 round 2:

1. ALL indicators (status, trend, formatted value) on the same composite
   must agree everywhere it renders. Both endpoints converge on the shared
   post-score pipeline (_finalize_kpi_response), so a composite scoring
   43.75 against target 50 is "Near Target" amber on BOTH endpoints —
   previously the batch third pass skipped threshold/trend/format and the
   scorecard + $KPIs surface showed "Off Target" red while KpisPanel was
   right.
2. Nested composites (composite child of a composite) score recursively
   on both endpoints — never the silent placeholder 0.0 — with fail-loud
   cycle and depth guards.
"""
from __future__ import annotations

import json
import types
import uuid
from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from httpx import ConnectError
import pytest
from .result_fakes import FakeScalarResult

from shared.error_sanitizer import CLIENT_MESSAGES, SourceFault
from shared.middleware.internal_bypass import internal_request_headers
from shared.auth.service_principal import (
    KPI_EVALUATOR_ROLE,
    SCOPE_KPI_EVALUATE,
    SCOPE_KPI_QUERY_EXECUTE,
)
from shared.schemas.pydantic_models import KPIEvaluateResponse
from src.auth.middleware import CurrentServiceUser, get_current_user
from src.main import app

from .conftest import (
    NOW,
    TEST_MODEL_ID,
    TEST_PROJECT_ID,
    async_gen_from,
    make_mock_db,
)

# F-017-12: shim caller_has_role to the token-role decision for these
# mocked-db unit tests (see conftest.kpi_effective_role).
pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("kpi_effective_role")]

PREFIX = f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/kpis"


class _ScalarResult:
    def __init__(self, items):
        self._items = items

    def scalars(self):
        return FakeScalarResult(self._items)

    def all(self):
        return list(self._items)

    def first(self):
        return self._items[0] if self._items else None

    def scalar_one(self):
        # Bug-7982 R6: evaluate_batch (service context) issues
        # ``SELECT clock_timestamp()`` for the kpi_latest ordering marker.
        return self._items[0] if self._items else None


@pytest.fixture
def router_admits_fixture_kpis(monkeypatch):
    """Score/publication tests isolate the router while retaining local visibility gates."""
    monkeypatch.setattr("src.api.kpis.probe_binds_batch", AsyncMock(
        side_effect=lambda **kwargs: [True] * len(kwargs["statements"]),
    ))


def _kpi(
    *,
    name: str,
    kpi_type: str | None = None,
    expression: str | None = 'measure("Revenue")',
    parent_kpi_id: uuid.UUID | None = None,
    weight: float | None = 1.0,
    target_value: float | None = None,
) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        id=uuid.uuid4(),
        model_id=TEST_MODEL_ID,
        name=name,
        display_name=name,
        description=None,
        display_folder=None,
        value_measure_id=None,
        goal_measure_id=None,
        status_expression=None,
        status_graphic="Traffic Light",
        trend_graphic="Standard Arrow",
        weight=weight,
        parent_kpi_id=parent_kpi_id,
        certification_status="certified",
        owner_user_id=None,
        created_at=NOW,
        updated_at=NOW,
        expression=expression,
        kpi_type=kpi_type,
        calc_agg_mode="automatic",
        inner_agg=None,
        inner_grain=None,
        outer_agg=None,
        at_grain=None,
        non_additive_agg=None,
        carry_forward=False,
        target_type="static" if target_value is not None else None,
        target_value=target_value,
        target_measure_id=None,
        target_expression=None,
        target_period=None,
        direction="higher_is_better",
        presentation_type=None,
        presentation_meta=None,
        trend_period="month",
        trend_threshold=0.01,
        trend_sparkline_periods=12,
        format_token=None,
        format_custom=None,
        unit_label=None,
        null_display_value="N/A",
        indicator_type="none",
        time_dimension_id=None,
        snapshot_frequency=None,
        snapshot_retention=None,
        created_by=None,
        is_deployed=False,
        deployed_at=None,
        evaluation_order=None,
        replacement_id=None,
        business_definition=None,
    )


_VERSION_ID = uuid.uuid4()


def _kpi_snapshot_dict(kpi: types.SimpleNamespace) -> dict:
    """Serialise a test KPI namespace into a snapshot dict for the deployed
    version (UUIDs as strings, as the serialiser stores)."""
    return {k: (str(v) if isinstance(v, uuid.UUID) else v) for k, v in vars(kpi).items()}


def _version_with_kpis(
    kpi_list: list,
    *,
    dimensions: list[types.SimpleNamespace] | None = None,
) -> types.SimpleNamespace:
    """Build a mock ModelVersion namespace with a snapshot containing ``kpi_list``."""
    snapshot = {
        "schema_version": 1,
        "measures": [{"id": str(uuid.uuid4()), "name": "Revenue"}],
        "kpis": [_kpi_snapshot_dict(k) for k in kpi_list],
    }
    if dimensions is not None:
        snapshot["dimensions"] = [
            {
                "id": str(d.id),
                "name": d.name,
                "source_column_id": getattr(d, "source_column_id", None),
            }
            for d in dimensions
        ]
        snapshot["columns"] = []
    return types.SimpleNamespace(
        id=_VERSION_ID,
        model_id=TEST_MODEL_ID,
        snapshot_json=snapshot,
    )


@contextmanager
def _service_publish_user(*, scopes: list[str] | None = None, model_id: uuid.UUID | None = None):
    """Run one real route request as a typed KPI service principal.

    The normal client fixture deliberately uses an ordinary human user.  The
    Bug-9524 positive/negative cases override only that dependency for the
    request under test, then restore the fixture's override so one test cannot
    leak identity into the next one.
    """
    service_user = CurrentServiceUser(
        principal="kpi-snapshot-sweep",
        tenant_id="test-tenant",
        role=KPI_EVALUATOR_ROLE,
        scopes=list(scopes or [SCOPE_KPI_EVALUATE, SCOPE_KPI_QUERY_EXECUTE]),
        kpi_model_id=model_id,
    )
    previous = app.dependency_overrides.get(get_current_user)
    app.dependency_overrides[get_current_user] = lambda: service_user
    try:
        yield service_user
    finally:
        if previous is None:
            app.dependency_overrides.pop(get_current_user, None)
        else:
            app.dependency_overrides[get_current_user] = previous


def _recording_publish_mock(writer_state: dict) -> AsyncMock:
    """Make a mutation-sensitive global writer for publication tests."""
    async def _publish(*_args, **_kwargs):
        writer_state["writes"] += 1
        writer_state["value"] = "published"
        return types.SimpleNamespace(
            succeeded=True,
            failed=0,
            persisted=1,
            suppressed=0,
        )

    return AsyncMock(side_effect=_publish)


def _model(deployed: bool = False) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        id=TEST_MODEL_ID,
        project_id=TEST_PROJECT_ID,
        slug="acme_sales",
        fiscal_year_start_month=None,
        deployed_version_id=_VERSION_ID if deployed else None,
        deploy_epoch=1 if deployed else 0,
        data_epoch=0,
    )


def _entity_db(
    model,
    kpi_query_results: list[list],
    get_kpis: list | None = None,
    version: types.SimpleNamespace | None = None,
    measures: list[types.SimpleNamespace] | None = None,
):
    """Mock DB whose execute() routes by selected ORM entity.

    Measure selects return []; KPISnapshot selects return [] (no
    snapshots); KPI selects filter the fixture's model rows. ``get_kpis``
    also supplies roots loaded through db.get().

    ``version`` — optional ModelVersion namespace for deployed-snapshot
    resolution (``kpi_deploy_resolver`` calls ``db.get(ModelVersion, id)``).
    """
    from shared.db.models import Model as ORMModel, ModelVersion as ORMVersion

    db = make_mock_db()
    gettable = list(get_kpis or [])
    for batch in kpi_query_results:
        gettable.extend(batch)
    all_model_kpis = []
    seen_kpi_ids = set()
    for candidate in gettable:
        if candidate.id not in seen_kpi_ids:
            all_model_kpis.append(candidate)
            seen_kpi_ids.add(candidate.id)

    async def side_get(cls, obj_id, *a, **kw):
        if cls is ORMVersion and version is not None and obj_id == version.id:
            return version
        if cls is ORMModel or obj_id == TEST_MODEL_ID:
            return model
        for k in gettable:
            if k.id == obj_id:
                return k
        return None

    async def side_execute(stmt, *a, **kw):
        # Bug-7982 R6: the service-context publish path issues
        # ``SELECT clock_timestamp()`` for the kpi_latest ordering marker.
        if "clock_timestamp" in str(stmt):
            return _ScalarResult([NOW])
        entity = None
        descriptions = getattr(stmt, "column_descriptions", None)
        if descriptions:
            entity = descriptions[0].get("entity")
        name = getattr(entity, "__name__", "")
        if name == "KPI":
            where_clause = str(stmt).partition("WHERE")[2]
            params = stmt.compile().params
            rows = all_model_kpis
            if "kpis.name IN" in where_clause:
                rows = [item for item in rows if item.name in params["name_1"]]
            if "kpis.id IN" in where_clause:
                rows = [item for item in rows if item.id in params["id_1"]]
            if "kpis.parent_kpi_id IN" in where_clause:
                rows = [item for item in rows if item.parent_kpi_id in params["parent_kpi_id_1"]]
            if "kpis.id NOT IN" in where_clause:
                rows = [item for item in rows if item.id not in params["id_1"]]
            return _ScalarResult(rows)
        if name == "Measure":
            return _ScalarResult(measures or [])
        return _ScalarResult([])

    db.get = AsyncMock(side_effect=side_get)
    db.execute = AsyncMock(side_effect=side_execute)
    return db


def _fake_single_for(values: dict):
    """_evaluate_single_kpi stub: returns (value, target) per KPI id.

    For composite parents it emulates the pass-1 placeholder evaluation
    including the WRONG placeholder-derived indicators, so the tests prove
    the third pass replaces every indicator, not just the value.
    """
    async def fake_single(kpi, *a, **kw):
        v, t = values[kpi.id]
        return KPIEvaluateResponse(
            kpi_id=kpi.id,
            value=v,
            target=t,
            status=-1 if kpi.kpi_type == "composite" else None,
            status_label="Off Target" if kpi.kpi_type == "composite" else None,
            status_color="#D32F2F" if kpi.kpi_type == "composite" else None,
        )
    return fake_single


@pytest.mark.asyncio
@pytest.mark.parametrize("with_persona", [False, True])
async def test_draft_composite_reference_uses_request_slice_for_its_children(with_persona):
    """A draft composite target uses the same request slice as its governed leaf."""
    from src.api.kpis import _resolve_referenced_kpi_values

    model = _model()
    parent = _kpi(name="Draft composite", kpi_type="composite", expression="literal(0)")
    nested = _kpi(name="Nested composite", kpi_type="composite", expression="literal(0)",
                  parent_kpi_id=parent.id, target_value=100.0)
    child = _kpi(name="Regional value", parent_kpi_id=nested.id, target_value=100.0)
    persona_id = str(uuid.uuid4()) if with_persona else None
    predicate = '"region" = \'EU\''

    async def evaluate(kpi, *_args, **kwargs):
        assert kwargs["persona_id"] == persona_id
        assert kwargs.get("request_filter_predicates") == filters
        value = 20.0 if filters else 80.0
        return KPIEvaluateResponse(kpi_id=kpi.id, value=value, target=100.0)

    for filters, expected in (([predicate], 20.0), (None, 80.0)):
        db = _entity_db(model, [[parent], [nested], [child]])
        with (
            patch("src.api.kpis._kpi_visible_for_evaluation", new=AsyncMock(return_value=True)),
            patch("src.api.kpis._evaluate_single_kpi", side_effect=evaluate),
        ):
            values = await _resolve_referenced_kpi_values(
                'kpi("Draft composite")', db, model, "token", {},
                persona_id=persona_id, draft_preview=True,
                compiled_request_filters=filters,
            )
        assert values == {"Draft composite": expected}


@pytest.mark.asyncio
@pytest.mark.parametrize("require_publication", [False, True])
async def test_reference_to_an_unpublished_kpi_is_a_failure_for_a_consumer(require_publication):
    """Bug-14195: a consumer's preview cannot read an unpublished KPI by name.

    The reference is reported as a failure rather than a missing value, which
    coalesce would otherwise replace with a plausible number. An author, who
    may preview drafts, still receives the value.
    """
    from src.api.kpis import _resolve_referenced_kpi_values

    model = _model()
    hidden = _kpi(name="Unpublished KPI")
    failures: list[str] = []

    async def evaluate(kpi, *_args, **_kwargs):
        return KPIEvaluateResponse(kpi_id=kpi.id, value=42.0)

    with (
        patch("src.api.kpis._kpi_visible_for_evaluation", new=AsyncMock(return_value=True)),
        patch("src.api.kpis._evaluate_single_kpi", side_effect=evaluate),
    ):
        values = await _resolve_referenced_kpi_values(
            'coalesce(kpi("Unpublished KPI"), literal(0))', _entity_db(model, [[hidden]]),
            model, "token", {}, persona_id=None,
            require_publication=require_publication, failure_sink=failures,
        )
    if require_publication:
        assert values == {"Unpublished KPI": None}
        assert len(failures) == 1 and "Unpublished KPI" in failures[0]
    else:
        assert values == {"Unpublished KPI": 42}
        assert failures == []


@pytest.mark.asyncio
@pytest.mark.parametrize("reference_leg", ["value", "target"])
@pytest.mark.parametrize("with_persona", [False, True])
async def test_adhoc_composite_reference_uses_compiled_filter_and_persona(
    client, preview_author, reference_leg, with_persona,
):
    """Previewed composite children use the request slice on either expression leg.

    The author previews a draft composite; a consumer may reference only
    published KPIs.
    """
    from shared.db.models import Dimension, Measure
    model = _model()
    measure = Measure(id=uuid.uuid4(), model_id=model.id, name="Revenue", default_agg="sum")
    dimension = Dimension(id=uuid.uuid4(), model_id=model.id, name="region")
    dimension.source_column_id = None
    dimension.is_time_dim = False
    composite = _kpi(name="Regional score", kpi_type="composite", expression="literal(0)")
    child = _kpi(name="Revenue child", parent_kpi_id=composite.id, target_value=100.0)
    persona = types.SimpleNamespace(id=uuid.uuid4()) if with_persona else None
    seen_queries = []

    async def router(_model_id, sql, _bearer, **kwargs):
        seen_queries.append((sql, kwargs.get("persona_id")))
        assert kwargs.get("persona_id") == (str(persona.id) if persona else None)
        filtered = "'EU'" in sql
        value = 20.0 if filtered else 80.0
        if persona:
            value /= 2  # The governed router applies this persona's row restriction.
        return {
            "rows": [{"value": value, "m0": value}],
            "security_rules_applied": ["rls-region"] if persona else [],
        }

    for filtered in (False, True):
        db = _entity_db(model, [[composite], [child]], measures=[measure])
        original_execute = db.execute

        async def execute(stmt, *args, **kwargs):
            if any(col.get("entity") is Dimension for col in getattr(stmt, "column_descriptions", [])):
                return _ScalarResult([dimension])
            return await original_execute(stmt, *args, **kwargs)

        db.execute = AsyncMock(side_effect=execute)
        definition = {
            "builder": "business_kpi",
            "version": 1,
            "formula": (
                {"type": "composite_score", "components": [{"kpi_name": composite.name, "weight": 1.0}]}
                if reference_leg == "value" else
                {"type": "single_measure", "measure_id": str(measure.id)}
            ),
        }
        payload = {"business_definition": definition}
        if filtered:
            payload["filters"] = [{
                "dimension_id": str(dimension.id), "operator": "eq", "values": ["EU"],
            }]
        if reference_leg == "target":
            payload["target_expression"] = f'kpi("{composite.name}")'

        with (
            patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
            patch("src.api.kpis.resolve_effective_persona", new=AsyncMock(return_value=persona)),
            patch("src.api.kpis._kpi_visibility_rows", new=AsyncMock(return_value=(
                {composite.id: composite, child.id: child}, [measure], None,
            ))),
            patch("src.api.kpis._kpi_binds_for_persona", new=AsyncMock(return_value=True)),
            patch("src.api.kpis.probe_binds", new=AsyncMock(return_value=True)),
            patch("src.api.kpis.consume_action_quota", return_value=True),
            patch("src.api.kpis._execute_via_router", side_effect=router),
        ):
            response = await client.post(f"{PREFIX}/evaluate-adhoc", json=payload)

        assert response.status_code == 200, response.text
        expected = (20.0 if filtered else 80.0) / (2 if persona else 1)
        assert response.json()[reference_leg] == pytest.approx(expected)
        assert any("'EU'" in sql for sql, _ in seen_queries) == filtered


@pytest.mark.asyncio
@pytest.mark.parametrize("reference_leg", ["composite", "value", "target"])
async def test_saved_kpi_definition_filter_stays_with_the_owning_kpi(
    client, preview_author, reference_leg,
):
    """A caller's definition filters scope its local measure and target queries."""
    from shared.db.models import Measure

    model = _model()
    measure = Measure(id=uuid.uuid4(), model_id=model.id, name="Revenue", default_agg="sum")
    composite = _kpi(name="Regional score", kpi_type="composite", expression="literal(0)")
    child = _kpi(name="Revenue child", parent_kpi_id=composite.id, target_value=100.0)
    if reference_leg == "composite":
        parent = composite
    else:
        parent = _kpi(
            name="Saved preview",
            expression=f'kpi("{composite.name}")' if reference_leg == "value" else 'measure("Revenue")',
        )
        if reference_leg == "target":
            parent.target_expression = f'kpi("{composite.name}")'
            parent.target_type = "expression"
    parent.business_definition = {"builder": "business_kpi", "version": 1}

    for filtered in (False, True):
        query_rows = [[child]] if reference_leg == "composite" else [[composite], [child]]
        db = _entity_db(model, query_rows, get_kpis=[parent], measures=[measure])
        predicate = '"region" = \'EU\''

        async def router(_model_id, sql, _bearer, **_kwargs):
            value = 20.0 if "'EU'" in sql else 80.0
            return {"rows": [{"value": value, "m0": value}], "security_rules_applied": []}

        with (
            patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
            patch("src.api.kpis.resolve_effective_persona", new=AsyncMock(return_value=None)),
            patch("src.api.kpis._kpi_outer_cache_allowed", new=AsyncMock(return_value=False)),
            patch("src.api.kpis._kpi_visible_for_evaluation", new=AsyncMock(return_value=True)),
            patch("src.api.kpis._business_scope_for_evaluation", new=AsyncMock(return_value={
                "where_clause": predicate if filtered else None,
                "filter_predicates": [predicate] if filtered else [],
            })),
            patch("src.api.kpis._execute_via_router", side_effect=router),
        ):
            response = await client.post(f"{PREFIX}/{parent.id}/evaluate?deployed_only=false")

        assert response.status_code == 200, response.text
        evaluated = response.json()
        assert evaluated["target" if reference_leg == "target" else "value"] == pytest.approx(80.0)
        if reference_leg == "target":
            assert evaluated["value"] == pytest.approx(20.0 if filtered else 80.0)


_INDICATOR_FIELDS = (
    "value", "target", "status", "status_label", "status_color",
    "trend", "trend_label", "trend_pct",
    "formatted_value", "formatted_target", "formatted_variance",
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "target_kind,nested,restricted_child",
    [
        ("static", False, False),
        ("measure", False, False),
        ("static", True, False),
        ("static", False, True),
    ],
)
async def test_expressionless_composite_single_and_batch_agree(
    client, preview_author, router_admits_fixture_kpis,
    target_kind, nested, restricted_child,
):
    """Real target and score paths agree without a placeholder expression."""
    from src.kpi_cache import get_kpi_cache
    from src.api.kpis import ROW_SECURITY_DENY_ALL_RULE_ID

    parent = _kpi(
        name="health_score", kpi_type="composite", expression=None,
        target_value=100.0 if nested else 50.0,
    )
    mid = _kpi(
        name="mid_score", kpi_type="composite", expression=None,
        parent_kpi_id=parent.id, target_value=50.0,
    ) if nested else None
    child_parent_id = mid.id if mid else parent.id
    child_a = _kpi(
        name="child_a", expression="literal(100)",
        parent_kpi_id=child_parent_id, weight=3.0, target_value=200.0,
    )
    child_b = _kpi(
        name="child_b", expression="literal(25)",
        parent_kpi_id=child_parent_id, weight=1.0, target_value=100.0,
    )
    measures = []
    if target_kind == "measure":
        goal = types.SimpleNamespace(
            id=uuid.uuid4(), model_id=TEST_MODEL_ID,
            name="Goal", default_agg="sum",
        )
        measures.append(goal)
        parent.target_type = "measure"
        parent.target_value = None
        parent.target_measure_id = goal.id

    async def router_result(_model_id, query, _bearer, **kwargs):
        if '"Goal"' in query:
            value = 50
        elif "100" in query:
            value = 100
        elif "25" in query:
            value = 25
        else:
            raise AssertionError(f"Unexpected KPI query: {query}")
        if restricted_child and value == 25:
            kwargs["security_sink"].add(ROW_SECURITY_DENY_ALL_RULE_ID)
            value = None
        return {"rows": [{"value": value}]}

    model = _model()
    get_kpi_cache().clear()
    single_children = [[mid], [child_a, child_b]] if mid else [[child_a, child_b]]
    db_single = _entity_db(
        model, single_children, get_kpis=[parent], measures=measures,
    )
    with (
        patch("src.api.kpis.get_tenant_db", async_gen_from(db_single)),
        patch("src.api.kpis.resolve_effective_persona", new=AsyncMock(return_value=None)),
        patch("src.api.kpis._execute_via_router", side_effect=router_result),
    ):
        single_response = await client.post(
            f"{PREFIX}/{parent.id}/evaluate?deployed_only=false",
        )
    assert single_response.status_code == 200, single_response.text

    get_kpi_cache().clear()
    batch_children = [[parent], [mid], [child_a, child_b]] if mid else [[parent], [child_a, child_b]]
    db_batch = _entity_db(model, batch_children, measures=measures)
    with (
        patch("src.api.kpis.get_tenant_db", async_gen_from(db_batch)),
        patch("src.api.kpis.resolve_effective_persona", new=AsyncMock(return_value=None)),
        patch("src.api.kpis._execute_via_router", side_effect=router_result),
    ):
        batch_response = await client.post(
            f"{PREFIX}/evaluate-batch?deployed_only=false",
            json={"kpi_ids": [str(parent.id)]},
        )
    assert batch_response.status_code == 200, batch_response.text
    single = single_response.json()
    batch = batch_response.json()["results"][0]
    expected_value = None if restricted_child else (87.5 if nested else 43.75)
    expected_status = "restricted" if restricted_child else "ok"
    assert single["value"] == batch["value"] == expected_value
    assert single["composite_status"] == batch["composite_status"] == expected_status
    expected_target = None if restricted_child else (100.0 if nested else 50.0)
    assert single["target"] == batch["target"] == expected_target
    if not restricted_child:
        assert single["status"] == batch["status"] == 0
        assert single["status_label"] == batch["status_label"] == "Near Target"
    expected_restriction = True if restricted_child else None
    assert single["row_security_restricted"] == batch["row_security_restricted"] == expected_restriction
    assert single["errored_children"] == batch["errored_children"] == []


@pytest.mark.asyncio
async def test_batch_never_caches_provisional_composite(
    client, preview_author, router_admits_fixture_kpis,
):
    """An interrupted batch cannot expose a partial parent to single evaluate."""
    from src.kpi_cache import get_kpi_cache

    parent = _kpi(
        name="health_score", kpi_type="composite", expression=None,
        target_value=50.0,
    )
    child = _kpi(
        name="child", expression="literal(100)",
        parent_kpi_id=parent.id, target_value=200.0,
    )
    cache = get_kpi_cache()
    cache.clear()

    def interrupt_finalization(response, *_args):
        assert response.kpi_id == parent.id
        assert response.value == 50
        raise RuntimeError("interrupted before composite health is applied")

    async def router_result(*_args, **_kwargs):
        return {"rows": [{"value": 100}]}

    db = _entity_db(_model(), [[parent], [child]])
    with (
        patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
        patch("src.api.kpis.resolve_effective_persona", new=AsyncMock(return_value=None)),
        patch("src.api.kpis._execute_via_router", side_effect=router_result),
        patch("src.api.kpis._apply_composite_result", side_effect=interrupt_finalization),
    ):
        with pytest.raises(RuntimeError, match="interrupted before composite health is applied"):
            await client.post(
                f"{PREFIX}/evaluate-batch?deployed_only=false",
                json={"kpi_ids": [str(parent.id)]},
            )
    assert cache._kpi_keys.get(str(child.id))
    assert not cache._kpi_keys.get(str(parent.id))


@pytest.mark.asyncio
async def test_composite_indicators_agree_single_vs_batch(client, preview_author, router_admits_fixture_kpis):
    """Composite 43.75 vs target 50 -> 'Near Target' amber on BOTH endpoints.

    Children score 50 and 25 with weights 3 and 1 (normalised 0.75/0.25):
    0.75*50 + 0.25*25 = 43.75; 43.75/50 = 0.875 -> Near Target (#F57C00).
    """
    parent = _kpi(
        name="health_score", kpi_type="composite",
        expression="literal(0)", target_value=50.0,
    )
    child_a = _kpi(
        name="child_a", parent_kpi_id=parent.id, weight=3.0,
    )
    child_b = _kpi(
        name="child_b", parent_kpi_id=parent.id, weight=1.0,
    )
    values = {
        parent.id: (0.0, 50.0),       # placeholder value, real target
        child_a.id: (100.0, 200.0),   # -> 50
        child_b.id: (25.0, 100.0),    # -> 25
    }

    # Single /evaluate: undeployed model (builder surface) — live draft path
    model = _model(deployed=False)
    db_single = _entity_db(model, [[child_a, child_b]], get_kpis=[parent])
    with (
        patch("src.api.kpis.get_tenant_db", async_gen_from(db_single)),
        patch("src.api.kpis.resolve_effective_persona",
              new_callable=AsyncMock, return_value=None),
        patch("src.api.kpis._evaluate_single_kpi",
              side_effect=_fake_single_for(values)),
        patch("src.api.kpis._build_measure_provider", return_value=MagicMock()),
    ):
        single_resp = await client.post(f"{PREFIX}/{parent.id}/evaluate?deployed_only=false")
    assert single_resp.status_code == 200
    single = single_resp.json()

    # /evaluate-batch with ONLY the parent requested (the Bug-1031 trap).
    # F-017-01: the publish path (kpi_latest) requires a DEPLOYED model, so
    # provide a deployed model + a version snapshot containing all test KPIs.
    # The extra leading KPI response pop (all_live for the resolver) is the
    # first entry.
    all_kpis = [parent, child_a, child_b]
    for kpi in all_kpis:
        kpi.is_deployed = True
    model_batch = _model(deployed=True)
    version = _version_with_kpis(all_kpis)
    db_batch = _entity_db(
        model_batch,
        [all_kpis, [parent], [child_a, child_b]],
        version=version,
    )
    upsert_mock = AsyncMock()
    with (
        patch("src.api.kpis.get_tenant_db", async_gen_from(db_batch)),
        patch("src.api.kpis.resolve_effective_persona",
              new_callable=AsyncMock, return_value=None),
        patch("src.api.kpis._batch_get_measure_values",
              new_callable=AsyncMock, return_value={}),
        patch("src.api.kpis._evaluate_single_kpi",
              side_effect=_fake_single_for(values)),
        patch("src.api.kpis._upsert_kpi_latest_batch", upsert_mock),
    ):
        # F-017-11: kpi_latest ($KPIs) is published only from the governed
        # service-context sweep. Send the verified internal-service marker so
        # the publish path fires and the indicator-agreement assertion below
        # still exercises the upsert payload (a per-user render correctly
        # skips the publish — covered by test_evaluate_batch_user_render_does_not_publish).
        with _service_publish_user():
            batch_resp = await client.post(
                f"{PREFIX}/evaluate-batch?deployed_only=true",
                json={"kpi_ids": [str(parent.id)]},
                headers=internal_request_headers(),
            )
    assert batch_resp.status_code == 200
    batch_results = batch_resp.json()["results"]
    assert len(batch_results) == 1
    batch = batch_results[0]

    # Exact business outcome on both endpoints
    for data, endpoint in ((single, "single"), (batch, "batch")):
        assert data["value"] == pytest.approx(43.75), endpoint
        assert data["status"] == 0, endpoint
        assert data["status_label"] == "Near Target", endpoint
        assert data["status_color"] == "#F57C00", endpoint

    # EVERY indicator field identical across the two endpoints
    for f in _INDICATOR_FIELDS:
        assert single[f] == batch[f], f"indicator '{f}' disagrees"

    # The kpi_latest upsert (feeds the $KPIs virtual table) receives the
    # corrected indicators, not the pass-1 placeholder ones.
    upsert_mock.assert_awaited_once()
    result_map = upsert_mock.await_args.args[3]
    assert result_map[parent.id].status == 0
    assert result_map[parent.id].status_label == "Near Target"
    assert result_map[parent.id].value == pytest.approx(43.75)


@pytest.mark.asyncio
async def test_nested_composite_scores_recursively_both_endpoints(client, preview_author, router_admits_fixture_kpis):
    """Composite-of-composite returns the recursive score, never 0.0.

    mid: children 50 @0.6 + 25 @0.4 -> 43.75 is wrong here; weights 0.6/0.4
    give 0.6*50 + 0.4*25 = 40. grandparent: mid raw 40 vs target 50 ->
    normalised 80 @ weight 1 -> 80.0.
    """
    model = _model()
    grandparent = _kpi(
        name="overall_health", kpi_type="composite",
        expression="literal(0)", target_value=100.0,
    )
    mid = _kpi(
        name="financial_health", kpi_type="composite",
        expression="literal(0)", parent_kpi_id=grandparent.id,
        weight=1.0, target_value=50.0,
    )
    child_a = _kpi(name="leaf_a", parent_kpi_id=mid.id, weight=0.6)
    child_b = _kpi(name="leaf_b", parent_kpi_id=mid.id, weight=0.4)
    values = {
        grandparent.id: (0.0, 100.0),
        mid.id: (0.0, 50.0),
        child_a.id: (100.0, 200.0),  # -> 50
        child_b.id: (25.0, 100.0),   # -> 25
    }

    # Single /evaluate on the grandparent
    db_single = _entity_db(model, [[mid], [child_a, child_b]], get_kpis=[grandparent])
    with (
        patch("src.api.kpis.get_tenant_db", async_gen_from(db_single)),
        patch("src.api.kpis.resolve_effective_persona",
              new_callable=AsyncMock, return_value=None),
        patch("src.api.kpis._evaluate_single_kpi",
              side_effect=_fake_single_for(values)),
        patch("src.api.kpis._build_measure_provider", return_value=MagicMock()),
    ):
        single_resp = await client.post(f"{PREFIX}/{grandparent.id}/evaluate?deployed_only=false")
    assert single_resp.status_code == 200
    assert single_resp.json()["value"] == pytest.approx(80.0)

    # /evaluate-batch requesting only the grandparent: transitive auto-load
    db_batch = _entity_db(model, [[grandparent], [mid], [child_a, child_b]])
    with (
        patch("src.api.kpis.get_tenant_db", async_gen_from(db_batch)),
        patch("src.api.kpis.resolve_effective_persona",
              new_callable=AsyncMock, return_value=None),
        patch("src.api.kpis._batch_get_measure_values",
              new_callable=AsyncMock, return_value={}),
        patch("src.api.kpis._evaluate_single_kpi",
              side_effect=_fake_single_for(values)),
        patch("src.api.kpis._upsert_kpi_latest_batch", AsyncMock()),
    ):
        batch_resp = await client.post(
            f"{PREFIX}/evaluate-batch?deployed_only=false",
            json={"kpi_ids": [str(grandparent.id)]},
        )
    assert batch_resp.status_code == 200
    results = batch_resp.json()["results"]
    assert len(results) == 1
    assert results[0]["value"] == pytest.approx(80.0)


@pytest.mark.asyncio
async def test_batch_composite_cycle_fails_loud(client, preview_author, router_admits_fixture_kpis):
    """Two composites parenting each other -> explicit error, no silent 0.0."""
    model = _model()
    comp_a = _kpi(name="comp_a", kpi_type="composite", expression="literal(0)")
    comp_b = _kpi(
        name="comp_b", kpi_type="composite", expression="literal(0)",
        parent_kpi_id=comp_a.id,
    )
    comp_a.parent_kpi_id = comp_b.id  # cycle (write guard bypassed)
    values = {comp_a.id: (0.0, None), comp_b.id: (0.0, None)}

    db = _entity_db(model, [[comp_a, comp_b], []])
    with (
        patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
        patch("src.api.kpis.resolve_effective_persona",
              new_callable=AsyncMock, return_value=None),
        patch("src.api.kpis._batch_get_measure_values",
              new_callable=AsyncMock, return_value={}),
        patch("src.api.kpis._evaluate_single_kpi",
              side_effect=_fake_single_for(values)),
        patch("src.api.kpis._upsert_kpi_latest_batch", AsyncMock()),
    ):
        resp = await client.post(
            f"{PREFIX}/evaluate-batch?deployed_only=false",
            json={"kpi_ids": [str(comp_a.id), str(comp_b.id)]},
        )
    assert resp.status_code == 200
    for result in resp.json()["results"]:
        assert result["value"] is None
        assert "circular" in (result["status_label"] or "")


@pytest.mark.asyncio
async def test_batch_composite_depth_limit_fails_loud(client, preview_author, router_admits_fixture_kpis):
    """A 6-deep composite chain errors at the root, never silent zeros."""
    model = _model()
    chain = []
    parent_id = None
    for i in range(6):
        c = _kpi(
            name=f"chain_{i}", kpi_type="composite",
            expression="literal(0)", parent_kpi_id=parent_id,
        )
        chain.append(c)
        parent_id = c.id
    values = {c.id: (0.0, None) for c in chain}

    db = _entity_db(model, [list(chain), []])
    with (
        patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
        patch("src.api.kpis.resolve_effective_persona",
              new_callable=AsyncMock, return_value=None),
        patch("src.api.kpis._batch_get_measure_values",
              new_callable=AsyncMock, return_value={}),
        patch("src.api.kpis._evaluate_single_kpi",
              side_effect=_fake_single_for(values)),
        patch("src.api.kpis._upsert_kpi_latest_batch", AsyncMock()),
    ):
        resp = await client.post(
            f"{PREFIX}/evaluate-batch?deployed_only=false",
            json={"kpi_ids": [str(c.id) for c in chain]},
        )
    assert resp.status_code == 200
    by_id = {r["kpi_id"]: r for r in resp.json()["results"]}
    root = by_id[str(chain[0].id)]
    assert root["value"] is None
    assert "deeper than" in (root["status_label"] or "")


# ---------------------------------------------------------------------------
# F-017-11 — $KPIs published value must be the governed/service-context value,
# never a per-user RLS/persona-narrowed render.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_evaluate_batch_service_context_publishes_kpi_latest(client, router_admits_fixture_kpis):
    """Bug-9524: only the real dual-scope service context publishes.

    A governed service-context evaluate-batch (verified internal marker, no
    persona or request filters) DOES publish to kpi_latest — the row that feeds
    the JDBC $KPIs virtual table. This is the scheduler snapshot sweep's path.

    F-017-01: the publish gate now requires a DEPLOYED model, so this test
    provides one with a snapshot that pins the KPI definition."""
    kpi = _kpi(name="revenue_kpi", expression='measure("Revenue")', target_value=100.0)
    kpi.is_deployed = True
    model = _model(deployed=True)
    model.require_persona = True
    version = _version_with_kpis([kpi])
    values = {kpi.id: (90.0, 100.0)}

    # The resolver's all_live select is the first KPI pop; the requested load
    # is the second.
    db = _entity_db(model, [[kpi], [kpi]], version=version)
    db.scalar.return_value = True
    writer_state = {"writes": 0, "value": "baseline"}
    upsert_mock = _recording_publish_mock(writer_state)
    with (
        patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
        patch("src.api.kpis._batch_get_measure_values",
              new_callable=AsyncMock, return_value={}),
        patch("src.api.kpis._evaluate_single_kpi",
              side_effect=_fake_single_for(values)),
        patch("src.api.kpis._upsert_kpi_latest_batch", upsert_mock),
    ):
        for caller_model, headers, params in (
            (uuid.uuid4(), internal_request_headers(), {}),
            (model.id, {}, {}),
            (model.id, internal_request_headers(), {"persona_id": str(uuid.uuid4())}),
        ):
            with _service_publish_user(model_id=caller_model):
                refused = await client.post(
                    f"{PREFIX}/evaluate-batch", params=params,
                    json={"kpi_ids": [str(kpi.id)]}, headers=headers,
                )
            assert refused.status_code == 403, refused.text
        assert writer_state == {"writes": 0, "value": "baseline"}
        with _service_publish_user(model_id=model.id):
            resp = await client.post(
                f"{PREFIX}/evaluate-batch?deployed_only=true",
                json={"kpi_ids": [str(kpi.id)]},
                headers=internal_request_headers(),
            )
    assert resp.status_code == 200
    assert resp.json()["results"][0]["value"] == pytest.approx(90.0)
    upsert_mock.assert_awaited_once()
    assert writer_state == {"writes": 1, "value": "published"}


@pytest.mark.asyncio
async def test_bug_9524_human_with_internal_marker_cannot_publish_kpi_latest(client, router_admits_fixture_kpis):
    """Bug-9524: an HMAC marker cannot turn a human render into a global write."""
    kpi = _kpi(name="revenue_kpi", expression='measure("Revenue")', target_value=100.0)
    kpi.is_deployed = True
    model = _model(deployed=True)
    version = _version_with_kpis([kpi])
    values = {kpi.id: (90.0, 100.0)}
    db = _entity_db(model, [[kpi], [kpi]], version=version)
    writer_state = {"writes": 0, "value": "baseline"}
    upsert_mock = _recording_publish_mock(writer_state)

    with (
        patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
        patch("src.api.kpis.resolve_effective_persona",
              new_callable=AsyncMock, return_value=None),
        patch("src.api.kpis._batch_get_measure_values",
              new_callable=AsyncMock, return_value={}),
        patch("src.api.kpis._evaluate_single_kpi",
              side_effect=_fake_single_for(values)),
        patch("src.api.kpis._upsert_kpi_latest_batch", upsert_mock),
    ):
        # The client fixture supplies an ordinary CurrentUser.  The valid
        # internal marker is intentionally present to prove it is not enough.
        resp = await client.post(
            f"{PREFIX}/evaluate-batch?deployed_only=true",
            json={"kpi_ids": [str(kpi.id)]},
            headers=internal_request_headers(),
        )

    assert resp.status_code == 200, resp.text
    assert resp.json()["results"][0]["value"] == pytest.approx(90.0)
    upsert_mock.assert_not_awaited()
    assert writer_state == {"writes": 0, "value": "baseline"}


@pytest.mark.asyncio
async def test_bug_9524_filtered_service_evaluation_cannot_publish_kpi_latest(client, router_admits_fixture_kpis):
    """Bug-9524: slices, partial scopes, and marker-less services stay scoped.

    Each case drives the real handler against a deployed snapshot.  The
    recording writer makes an accidental global write observable even if a
    future implementation replaces the ``AsyncMock`` assertion with another
    awaitable.
    """
    kpi = _kpi(name="revenue_kpi", expression='measure("Revenue")', target_value=100.0)
    dimension = types.SimpleNamespace(
        id=uuid.uuid4(), name="region", source_column_id=None,
    )
    kpi.is_deployed = True
    version = _version_with_kpis([kpi], dimensions=[dimension])
    values = {kpi.id: (90.0, 100.0)}
    filtered_body = {
        "kpi_ids": [str(kpi.id)],
        "filters": [
            {
                "dimension_id": str(dimension.id),
                "operator": "eq",
                "value": "EU",
            }
        ],
    }
    cases = (
        # Full KPI scopes are still not enough for a model-wide value when the
        # handler evaluated a request slice.
        ("filtered", [SCOPE_KPI_EVALUATE, SCOPE_KPI_QUERY_EXECUTE], filtered_body, True),
        # A marker-bearing service missing the second hop scope cannot publish,
        # even when it asks for the unfiltered model-wide evaluation.
        ("partial-scope", [SCOPE_KPI_EVALUATE], {"kpi_ids": [str(kpi.id)]}, True),
        # A complete service principal without the rotating marker is also not
        # publication-authorized.
        ("marker-less", [SCOPE_KPI_EVALUATE, SCOPE_KPI_QUERY_EXECUTE], {"kpi_ids": [str(kpi.id)]}, False),
    )

    for _case, scopes, body, has_marker in cases:
        db = _entity_db(
            _model(deployed=True), [[kpi], [kpi]], version=version,
        )
        writer_state = {"writes": 0, "value": "baseline"}
        upsert_mock = _recording_publish_mock(writer_state)
        headers = internal_request_headers() if has_marker else {}
        with _service_publish_user(scopes=scopes):
            with (
                patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
                patch("src.api.kpis.resolve_effective_persona",
                      new_callable=AsyncMock, return_value=None),
                patch("src.api.kpis._batch_get_measure_values",
                      new_callable=AsyncMock, return_value={}),
                patch("src.api.kpis._evaluate_single_kpi",
                      side_effect=_fake_single_for(values)),
                patch("src.api.kpis._upsert_kpi_latest_batch", upsert_mock),
            ):
                resp = await client.post(
                    f"{PREFIX}/evaluate-batch?deployed_only=true",
                    json=body,
                    headers=headers,
                )

        assert resp.status_code == 200, f"{_case}: {resp.text}"
        assert resp.json()["results"][0]["value"] == pytest.approx(90.0)
        upsert_mock.assert_not_awaited()
        assert writer_state == {"writes": 0, "value": "baseline"}


@pytest.mark.asyncio
async def test_evaluate_batch_clamps_future_marker_and_preserves_earlier_marker(client):
    """Bug-7982 R6 (round-4 #2): drive the REAL evaluate_batch handler and prove
    the round-2/round-3 kpis.py changes:
      - a FUTURE body eval_started_at is CLAMPED to the server clock (else it
        would wedge $KPIs for the whole epoch);
      - an EARLIER (sweep-supplied) marker is PRESERVED (min(earlier, clock) =
        earlier), so the sweep's own write shares this handler's marker (#7).
    The mocked DB's clock_timestamp() returns NOW (2026-01-01)."""
    from datetime import datetime as _dt, timezone as _tz
    from src.kpi_deploy_resolver import _SNAPSHOT_CACHE

    kpi = _kpi(name="revenue_kpi", expression='measure("Revenue")', target_value=100.0)
    kpi.is_deployed = True
    version = _version_with_kpis([kpi])
    values = {kpi.id: (90.0, 100.0)}

    async def _run(marker_iso):
        _SNAPSHOT_CACHE.clear()
        db = _entity_db(_model(deployed=True), [[kpi], [kpi]], version=version)
        upsert_mock = AsyncMock()
        with _service_publish_user():
            with (
                patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
                patch("src.api.kpis.resolve_effective_persona",
                      new_callable=AsyncMock, return_value=None),
                patch("src.api.kpis._kpi_visible_for_evaluation",
                      new_callable=AsyncMock, return_value=True),
                patch("src.api.kpis._batch_get_measure_values",
                      new_callable=AsyncMock, return_value={}),
                patch("src.api.kpis._evaluate_single_kpi",
                      side_effect=_fake_single_for(values)),
                patch("src.api.kpis._upsert_kpi_latest_batch", upsert_mock),
            ):
                resp = await client.post(
                    f"{PREFIX}/evaluate-batch",
                    json={"kpi_ids": [str(kpi.id)], "eval_started_at": marker_iso},
                    headers=internal_request_headers(),
                )
        assert resp.status_code == 200
        upsert_mock.assert_awaited_once()
        return upsert_mock.call_args.kwargs["eval_started_at"]

    # Future marker -> clamped to the server clock (NOW).
    future = _dt(2099, 1, 1, tzinfo=_tz.utc)
    assert await _run(future.isoformat()) == NOW, "future marker was not clamped to the server clock"

    # Earlier (sweep) marker -> preserved (min(earlier, clock) == earlier).
    earlier = _dt(2025, 6, 1, tzinfo=_tz.utc)
    assert await _run(earlier.isoformat()) == earlier, "an earlier sweep marker must be preserved"


@pytest.mark.asyncio
async def test_evaluate_batch_user_render_does_not_publish(client, preview_author, router_admits_fixture_kpis):
    """A per-user scorecard render (NO internal marker) MUST NOT publish to
    kpi_latest. The caller still gets a correct response, but the shared $KPIs
    row is never overwritten with this user's row-scoped value — closing the
    cross-user row-scope leak (F-017-11)."""
    model = _model()
    kpi = _kpi(name="revenue_kpi", expression='measure("Revenue")', target_value=100.0)
    values = {kpi.id: (90.0, 100.0)}

    db = _entity_db(model, [[kpi]])
    upsert_mock = AsyncMock()
    with (
        patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
        patch("src.api.kpis.resolve_effective_persona",
              new_callable=AsyncMock, return_value=None),
        patch("src.api.kpis._batch_get_measure_values",
              new_callable=AsyncMock, return_value={}),
        patch("src.api.kpis._evaluate_single_kpi",
              side_effect=_fake_single_for(values)),
        patch("src.api.kpis._upsert_kpi_latest_batch", upsert_mock),
    ):
        resp = await client.post(
            f"{PREFIX}/evaluate-batch?deployed_only=false",
            json={"kpi_ids": [str(kpi.id)]},
        )
    assert resp.status_code == 200
    # The user still receives their correct value...
    assert resp.json()["results"][0]["value"] == pytest.approx(90.0)
    # ...but the governed $KPIs row is NOT touched by a per-user render.
    upsert_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_evaluate_batch_persona_scope_does_not_publish(client):
    """Even with the internal marker, a persona-narrowed evaluation MUST NOT
    publish to kpi_latest — a persona-scoped value is not the governed
    model-level number (F-017-11, fail-closed)."""
    model = _model(deployed=True)
    kpi = _kpi(name="revenue_kpi", expression='measure("Revenue")', target_value=100.0)
    kpi.is_deployed = True
    values = {kpi.id: (90.0, 100.0)}

    persona = types.SimpleNamespace(id=uuid.uuid4(), included_measure_ids=None)
    version = _version_with_kpis([kpi])
    db = _entity_db(model, [[kpi]], version=version)
    upsert_mock = AsyncMock()
    with (
        patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
        patch("src.api.kpis.resolve_effective_persona",
              new_callable=AsyncMock, return_value=persona),
        patch("src.api.kpis._kpi_visible_for_evaluation",
              new_callable=AsyncMock, return_value=True),
        patch("src.api.kpis._batch_get_measure_values",
              new_callable=AsyncMock, return_value={}),
        patch("src.api.kpis._evaluate_single_kpi",
              side_effect=_fake_single_for(values)),
        patch("src.api.kpis._upsert_kpi_latest_batch", upsert_mock),
    ):
        resp = await client.post(
            f"{PREFIX}/evaluate-batch",
            json={"kpi_ids": [str(kpi.id)]},
            headers=internal_request_headers(),
        )
    assert resp.status_code == 200
    upsert_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_evaluate_batch_captures_epoch_before_evaluation_not_after(client):
    """opus5 completion-round finding 2.4: the epoch/version binding passed to
    ``_upsert_kpi_latest_batch`` must be captured from ``Model`` at the TOP of
    the request — before ``resolve_served_kpis`` / any per-KPI evaluation —
    never re-derived after evaluation completes. Simulates a revert
    committing WHILE evaluation is running by mutating ``model.deploy_epoch``
    as a side effect wrapped around the REAL ``resolve_served_kpis`` (standing
    in for "evaluation has started"), and asserts ``_upsert_kpi_latest_batch``
    is still called with the PRE-mutation epoch.

    Mutation check: moving the ``_eval_version_id_at_start`` /
    ``_eval_epoch_at_start`` capture in ``evaluate_batch`` to AFTER
    ``resolve_served_kpis`` (or later) makes this test FAIL — it would then
    observe the mutated (post-revert) epoch, exactly reopening the
    wrong-number stamp-timing bug this round fixed.
    """
    from src.kpi_deploy_resolver import (
        _SNAPSHOT_CACHE,
        resolve_served_kpis as _real_resolve_served_kpis,
    )

    _SNAPSHOT_CACHE.clear()
    model = _model(deployed=True)
    assert model.deploy_epoch == 1  # sanity: this is the epoch to prove was used
    kpi = _kpi(name="revenue_kpi", expression='measure("Revenue")', target_value=100.0)
    kpi.is_deployed = True
    version = _version_with_kpis([kpi])
    values = {kpi.id: (150.0, 100.0)}

    db = _entity_db(model, [[kpi]], version=version)

    async def _resolve_and_mutate(db_, model_, live_kpis):
        result = await _real_resolve_served_kpis(db_, model_, live_kpis)
        # Simulate a CONCURRENT revert committing WHILE evaluation is running.
        model_.deploy_epoch = 99
        return result

    upsert_mock = AsyncMock()
    with _service_publish_user():
        with (
            patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
            patch("src.api.kpis.resolve_effective_persona",
                  new_callable=AsyncMock, return_value=None),
            patch("src.api.kpis._kpi_visible_for_evaluation",
                  new_callable=AsyncMock, return_value=True),
            patch("src.api.kpis.resolve_served_kpis", side_effect=_resolve_and_mutate),
            patch("src.api.kpis._batch_get_measure_values",
                  new_callable=AsyncMock, return_value={}),
            patch("src.api.kpis._evaluate_single_kpi",
                  side_effect=_fake_single_for(values)),
            patch("src.api.kpis._upsert_kpi_latest_batch", upsert_mock),
        ):
            resp = await client.post(
                f"{PREFIX}/evaluate-batch",
                json={"kpi_ids": [str(kpi.id)]},
                headers=internal_request_headers(),
            )
    assert resp.status_code == 200, resp.text

    # opus5 round-2 finding 4.3: prove the mid-flight mutation actually FIRED
    # (i.e. evaluate_batch really did call the patched resolve_served_kpis).
    # Without this, a future refactor that stops calling resolve_served_kpis
    # (rename, extraction, restructuring the _batch_deployed branch) would
    # silently skip the mutation entirely — model.deploy_epoch would stay 1,
    # the eval_epoch assertion below would still pass, and this test would
    # pass VACUOUSLY, no longer simulating the race it claims to guard.
    assert model.deploy_epoch == 99, (
        "the mid-evaluation mutation never fired (resolve_served_kpis was "
        "not called as expected) — this test is no longer simulating the "
        "concurrent-revert race and its eval_epoch assertion below would "
        "pass vacuously"
    )

    upsert_mock.assert_awaited_once()
    kwargs = upsert_mock.await_args.kwargs
    assert kwargs["eval_epoch"] == 1, (
        "the epoch passed to _upsert_kpi_latest_batch must be the epoch "
        "captured BEFORE evaluation ran (1), not the value after a "
        "concurrent revert mutated it mid-evaluation (99) — capturing late "
        "instead of at evaluation start reopens the wrong-number "
        "stamp-timing bug"
    )
    assert kwargs["eval_version_id"] == model.deployed_version_id


@pytest.mark.asyncio
@pytest.mark.parametrize("evaluation_path", ["sql", "python"])
@pytest.mark.parametrize("router_status", [503, 408], ids=["unreachable", "timeout"])
async def test_source_failure_is_reported_on_the_affected_kpi(
    client, preview_author, router_admits_fixture_kpis, monkeypatch, evaluation_path, router_status,
):
    """Keep safe diagnostics local to the failing KPI (Bug-16846, Bug-16853)."""
    from sqlglot import parse_one
    from src.api import kpis as api

    expression = 'measure("Revenue") + measure("Cost")'
    if evaluation_path == "python":
        expression += ' + kpi("Independent")'
    kpi_a = _kpi(name="Revenue KPI", expression=expression)
    kpi_b = _kpi(name="Independent", expression="literal(42)")
    all_kpis = [kpi_a, kpi_b]
    model_batch = _model(deployed=True)
    db_batch = _entity_db(
        model_batch, [all_kpis, all_kpis, []], version=_version_with_kpis(all_kpis),
    )
    reason = f"{CLIENT_MESSAGES[SourceFault.UNREACHABLE]} (Source error code 08006.)"
    native_detail = "private connector details"
    detail = f"{reason} Source message: {native_detail}"
    if router_status == 408:
        reason = "The source query timed out."
        detail = f"SQL Server query exceeded 5s timeout; {native_detail}."
    failed_queries = []

    def execute_source(request):
        sql = json.loads(request.content)["raw_query"]
        if '"Revenue"' in sql:
            failed_queries.append(sql)
            return httpx.Response(router_status, json={"detail": detail})
        assert sql.startswith("SELECT 42 AS value"), sql
        return httpx.Response(200, json={"rows": [{"value": 42}]})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: real_client(
        transport=httpx.MockTransport(execute_source), **kwargs,
    ))

    with (
        patch.object(api, "get_tenant_db", async_gen_from(db_batch)),
        patch.object(api, "resolve_effective_persona", new_callable=AsyncMock, return_value=None),
    ):
        resp = await client.post(
            f"{PREFIX}/evaluate-batch?deployed_only=false",
            json={"kpi_ids": [str(kpi_a.id), str(kpi_b.id)]},
        )
    assert resp.status_code == 200, resp.text
    failure, independent = resp.json()["results"]
    assert failure["value"] is None
    assert failure["evaluation_failed"] is True
    assert reason in failure["status_label"]
    assert reason in failure["evaluation_failure_reason"]
    assert native_detail not in resp.text
    assert independent["value"] == 42
    assert independent["evaluation_failed"] is False
    assert len(failed_queries) == 1
    assert '"Cost"' in failed_queries[0]
    assert len(parse_one(failed_queries[0]).expressions) == (1 if evaluation_path == "sql" else 2)

    with (
        patch.object(api, "get_tenant_db", async_gen_from(db_batch)),
        patch.object(api, "resolve_effective_persona", new_callable=AsyncMock, return_value=None),
    ):
        preview = await client.post(f"{PREFIX}/evaluate-adhoc", json={"expression": expression})
    if evaluation_path == "sql":
        assert preview.status_code == 503, preview.text
        preview_reason = preview.json()["detail"]
    else:
        assert preview.status_code == 200, preview.text
        assert preview.json()["evaluation_failed"] is True
        preview_reason = preview.json()["evaluation_failure_reason"]
    assert reason in preview_reason
    assert native_detail not in preview.text


# These regressions keep real PostgreSQL predicates, deployed definitions,
# visibility closure and both evaluation pipelines in the boundary under test.
# Only the remote router is isolated; Python evaluation and scoring are real.
@pytest.fixture
async def deployed_dependency_case():
    import os
    from shared.db.model_lock import acquire_model_definition_lock
    from shared.db.models import KPI, Dimension, Measure, Model, ModelVersion
    from shared.model_snapshot.serialiser import _j
    from src.api import kpis as api
    from src.kpi_cache import get_kpi_cache
    from .integration.test_versioning_consistency_db import _isolated_schema, _seed_model

    if not os.environ.get("TESSALLITE_VERSIONING_DB_URL"):
        pytest.skip("TESSALLITE_VERSIONING_DB_URL is not set")
    async with _isolated_schema() as (factory, _schema):
        async with factory() as db:
            model_id = await _seed_model(db)
            model = await db.get(Model, model_id)
            root = KPI(id=uuid.uuid4(), model_id=model_id, name="Score",
                       kpi_type="composite", expression="literal(0)",
                       is_deployed=True, certification_status="certified",
                       target_type="static", target_value=100)
            a = KPI(id=uuid.uuid4(), model_id=model_id, name="A",
                    expression="literal(50)", parent_kpi_id=root.id,
                    target_type="static", target_value=100, weight=3,
                    is_deployed=True, certification_status="certified")
            b = KPI(id=uuid.uuid4(), model_id=model_id, name="B",
                    expression="literal(25)", parent_kpi_id=root.id,
                    target_type="static", target_value=100, weight=1,
                    is_deployed=True, certification_status="certified")
            db.add_all([root, a, b])

            async def deploy(*, measures=(), dimensions=()):
                from sqlalchemy import select

                await acquire_model_definition_lock(db, model_id)
                rows = list((await db.execute(select(KPI).where(KPI.model_id == model_id))).scalars())
                snapshot = {"schema_version": 1,
                            "measures": [{col.name: _j(getattr(m, col.name))
                                          for col in Measure.__table__.columns} for m in measures],
                            "dimensions": [{col.name: _j(getattr(d, col.name))
                                            for col in Dimension.__table__.columns} for d in dimensions],
                            "kpis": [{col.name: _j(getattr(k, col.name))
                                      for col in KPI.__table__.columns} for k in rows]}
                version = ModelVersion(id=uuid.uuid4(), model_id=model_id,
                                       version_number=(model.deploy_epoch or 0) + 1,
                                       snapshot_json=snapshot, created_by="test")
                db.add(version)
                await db.flush()
                model.deployed_version_id = version.id
                model.deploy_epoch = (model.deploy_epoch or 0) + 1
                await db.commit()

            await deploy()
            prefix = f"/api/v1/projects/{model.project_id}/models/{model_id}/kpis"
            get_kpi_cache().clear()
            api._KPI_VISIBILITY_CACHE.clear()
            with (
                patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
                patch("src.api.kpis.resolve_effective_persona", new=AsyncMock(return_value=None)),
                patch("src.api.kpis.probe_binds_batch", new=AsyncMock(side_effect=lambda **kw: [True] * len(kw["statements"]))),
                patch("src.api.kpis._evaluate_expression_via_sql", new=AsyncMock(return_value=api._COMPILER_UNSUPPORTED)),
                patch("src.api.kpis.audit_required", new=AsyncMock()),
            ):
                yield types.SimpleNamespace(db=db, model=model, root=root, a=a, b=b,
                                            deploy=deploy, prefix=prefix, schema=_schema)
            get_kpi_cache().clear()
            api._KPI_VISIBILITY_CACHE.clear()


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("source_fails", [True, False])
async def test_batch_fallback_distinguishes_a_failed_measure_read_from_null(
    client, deployed_dependency_case, monkeypatch, source_fails,
):
    from sqlglot import parse_one
    from src.api import kpis as api

    case = deployed_dependency_case
    case.a.expression = 'measure("Revenue")'
    await case.deploy()

    async def execute_source(_model_id, sql, _bearer, **_kwargs):
        if source_fails:
            raise ValueError("Source unavailable")
        return {"rows": [{projection.alias: None for projection in parse_one(sql).expressions}]}

    monkeypatch.setattr(api, "_execute_via_router", execute_source)
    response = await client.post(f"{case.prefix}/evaluate-batch", json={
        "kpi_ids": [str(case.a.id), str(case.root.id)],
    })

    assert response.status_code == 200, response.text
    child, composite = response.json()["results"]
    assert child["value"] is None
    assert composite["value"] == 25
    assert child["evaluation_failed"] is composite["evaluation_failed"] is source_fails


@pytest.mark.integration
@pytest.mark.parametrize(
    ("source_error", "expected_reason"),
    [
        (ValueError("Source unavailable"), "Source unavailable"),
        (ValueError("Model is not deployed"), "Model is not deployed"),
        (ConnectError("Transport connection refused"), "Query router unavailable"),
    ],
    ids=["source-refusal", "undeployed-model", "router-unreachable"],
)
async def test_failed_publication_measure_read_invalidates_the_previous_batch(
    client, deployed_dependency_case, monkeypatch, source_error, expected_reason,
):
    from sqlalchemy import select
    from shared.db.model_lock import acquire_model_definition_lock
    from shared.db.models import KPILatest, Measure
    from sqlglot import parse_one
    from src.api import kpis as api

    case = deployed_dependency_case
    measures = [Measure(id=uuid.uuid4(), model_id=case.model.id, name=name)
                for name in ("Revenue", "Cost")]
    await acquire_model_definition_lock(case.db, case.model.id)
    case.db.add_all(measures)
    case.a.expression = 'measure("Revenue") - measure("Cost")'
    await case.deploy(measures=measures)

    failure = False

    async def execute_source(_model_id, sql, _bearer, **_kwargs):
        if failure:
            raise source_error
        return {"rows": [{projection.alias: 50 if '"Revenue"' in projection.sql() else 20
                          for projection in parse_one(sql).expressions}]}

    monkeypatch.setattr(api, "_execute_via_router", execute_source)
    body = {"kpi_ids": [str(case.a.id), str(case.root.id)]}
    path = f"{case.prefix}/evaluate-batch"

    with _service_publish_user(model_id=case.model.id):
        published = await client.post(path, headers=internal_request_headers(), json=body)
        assert published.status_code == 200, published.text
        assert published.json()["kpi_latest_published"] is True
        assert published.json()["results"][0]["value"] == 30

    latest = select(KPILatest).where(KPILatest.kpi_id.in_([case.a.id, case.root.id]))
    earlier = (await case.db.scalars(latest)).all()
    assert len(earlier) == 2
    previous_generation = {row.kpi_id: row.eval_generation for row in earlier}
    assert all(row.evaluation_failed is False for row in earlier)

    failure = True
    render = await client.post(path, json=body)
    assert render.status_code == 200, render.text
    assert render.json()["kpi_latest_published"] is None
    assert all(row.evaluation_failed is False for row in (await case.db.scalars(
        latest.execution_options(populate_existing=True),
    )).all())

    with _service_publish_user(model_id=case.model.id):
        failed = await client.post(path, headers=internal_request_headers(), json=body)
    assert failed.status_code == 200, failed.text
    assert failed.json()["kpi_latest_published"] is False
    returned = {uuid.UUID(row["kpi_id"]): row for row in failed.json()["results"]}
    failed_rows = (await case.db.scalars(latest.execution_options(populate_existing=True))).all()
    assert len(failed_rows) == len(earlier)
    for row in failed_rows:
        assert row.evaluated_for_version_id == case.model.deployed_version_id
        assert row.evaluated_for_epoch == case.model.deploy_epoch
        assert row.eval_generation > previous_generation[row.kpi_id]
        assert row.evaluation_failed is True
        assert row.evaluation_failure_reason == returned[row.kpi_id]["evaluation_failure_reason"]
    assert returned[case.a.id]["value"] is None
    assert expected_reason in returned[case.a.id]["evaluation_failure_reason"]
    assert returned[case.root.id]["value"] == 25
    assert returned[case.root.id]["composite_status"] == "degraded"


@pytest.mark.integration
@pytest.mark.asyncio
async def test_service_batch_invalidates_a_failed_target_and_its_degraded_composite(
    client, deployed_dependency_case, monkeypatch,
):
    from sqlalchemy import select
    from shared.db.kpi_eval_generation import allocate_kpi_eval_marker
    from shared.db.model_lock import acquire_model_definition_lock
    from shared.db.models import KPILatest, Measure
    from src.api import kpis as api
    from src.kpi_cache import KpiEvalCache

    case = deployed_dependency_case
    budget = Measure(id=uuid.uuid4(), model_id=case.model.id, name="Budget")
    await acquire_model_definition_lock(case.db, case.model.id)
    case.db.add(budget)
    await case.db.flush()
    case.a.target_type = "measure"
    case.a.target_measure_id = budget.id
    case.a.presentation_meta = case.root.presentation_meta = {
        "evaluation_type": "absolute_value",
        "bands": [{"label": "On Track", "color": "#388e3c", "min": 0, "max": None}],
    }
    await case.deploy(measures=[budget])

    target_failed = False
    budget_value = 100

    async def execute_source(_model_id, sql, _bearer, **_kwargs):
        assert '"Budget"' in sql
        if target_failed:
            raise ValueError("Budget source unavailable")
        return {"rows": [{"value": budget_value}]}

    monkeypatch.setattr(api, "_execute_via_router", execute_source)
    model_id = case.model.id
    ids = [case.a.id, case.root.id]
    replica_cache = KpiEvalCache()
    body = {"kpi_ids": [str(kpi_id) for kpi_id in ids]}

    async def evaluate_on_replica():
        with monkeypatch.context() as replica:
            replica.setattr(api, "get_kpi_cache", lambda: replica_cache)
            response = await client.post(f"{case.prefix}/evaluate-batch", json=body)
        assert response.status_code == 200, response.text
        return response.json()["results"]

    async def evaluate(**marker):
        with _service_publish_user(model_id=model_id):
            response = await client.post(
                f"{case.prefix}/evaluate-batch",
                headers=internal_request_headers(),
                json={**body, **marker},
            )
        assert response.status_code == 200, response.text
        return response.json()

    earlier = await allocate_kpi_eval_marker(case.db)
    healthy = await evaluate()
    assert healthy["kpi_latest_published"] is True
    assert (await evaluate_on_replica())[0]["target"] == 100
    target_failed = True
    # Prove the second replica really had an independent, live cache hit.
    assert (await evaluate_on_replica())[0]["target"] == 100
    failed = await evaluate()
    assert failed["kpi_latest_published"] is False
    assert failed["kpi_latest_failed"] == 2
    child, parent = failed["results"]
    assert parent["composite_status"] == "degraded"
    assert parent["value"] == 25
    for result in (child, parent):
        assert result["evaluation_failed"] is True
        assert result["status_label"] == "On Track"
        assert result["evaluation_failure_reason"] == "Target query failed"
    replica_results = await evaluate_on_replica()
    assert all(result["evaluation_failed"] for result in replica_results)
    assert replica_results[0]["target"] is None

    stored = (await case.db.scalars(
        select(KPILatest).where(KPILatest.kpi_id.in_(ids))
    )).all()
    assert len(stored) == 2
    for row in stored:
        assert row.evaluation_failed is True
        assert row.evaluation_failure_reason == "Target query failed"
        assert (row.value, row.target, row.status, row.status_label, row.formatted_value) == (None,) * 5

    target_failed = False
    budget_value = 200
    superseded = await evaluate(
        eval_generation=earlier.generation,
        eval_started_at=earlier.started_at.isoformat(),
    )
    assert superseded["kpi_latest_published"] is False
    assert superseded["kpi_latest_failed"] == 2

    recovered = await evaluate()
    assert recovered["kpi_latest_published"] is True
    await case.db.refresh(stored[0])
    assert stored[0].evaluation_failed is False
    assert stored[0].evaluation_failure_reason is None
    assert stored[0].value is not None
    assert (await evaluate_on_replica())[0]["target"] == 200


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("target_fails", [True, False])
async def test_kpi_reference_fallback_distinguishes_target_failure_from_no_data(
    client, deployed_dependency_case, monkeypatch, target_fails,
):
    from shared.db.model_lock import acquire_model_definition_lock
    from shared.db.models import Measure
    from src.api import kpis as api

    case = deployed_dependency_case
    budget = Measure(id=uuid.uuid4(), model_id=case.model.id, name="Budget")
    await acquire_model_definition_lock(case.db, case.model.id)
    case.db.add(budget)
    await case.db.flush()
    case.a.expression = 'kpi("B")'
    case.a.target_type = "measure"
    case.a.target_measure_id = budget.id
    case.a.presentation_meta = {
        "evaluation_type": "absolute_value",
        "bands": [{"label": "Budget band", "color": "#388e3c", "min": 0, "max": None}],
    }
    await case.deploy(measures=[budget])

    async def execute_source(_model_id, sql, _bearer, **_kwargs):
        assert '"Budget"' in sql
        if target_fails:
            raise ValueError("Budget source unavailable")
        return {"rows": [(None,)]}

    monkeypatch.setattr(api, "_execute_via_router", execute_source)
    single, batch = await _deployed_dependency_pair(client, case, case.a.id)
    assert single.status_code == 200, single.text
    for child in (single.json(), batch):
        assert child["evaluation_path"] == "python"
        assert child["value"] == 25
        assert child["target"] is None
        assert child["evaluation_failed"] is target_fails
        assert child["status"] is None
        assert child["status_label"] == "Budget band"
        assert child["status_color"] == "#388e3c"
        assert child["status_position"] == 25
        assert float(child["status_score"]) == 25
        assert child["evaluation_failure_reason"] == ("Target query failed" if target_fails else None)


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("target_fails", [True, False])
@pytest.mark.parametrize("endpoint", ["single", "batch"])
@pytest.mark.parametrize("via_reference", [False, True])
async def test_min_max_composite_excludes_failed_inputs(
    client, deployed_dependency_case, monkeypatch, target_fails, endpoint, via_reference,
):
    from shared.db.model_lock import acquire_model_definition_lock
    from shared.db.models import KPI, Measure
    from src.api import kpis as api

    case = deployed_dependency_case
    budget = Measure(id=uuid.uuid4(), model_id=case.model.id, name="Budget")
    inner = KPI(
        id=uuid.uuid4(), model_id=case.model.id, name="Inner score",
        kpi_type="composite", expression="literal(0)",
        parent_kpi_id=None if via_reference else case.root.id,
        target_type="measure", target_measure_id=budget.id, weight=1,
        presentation_meta={
            "evaluation_type": "absolute_value",
            "bands": [
                {"label": "Below threshold", "color": "red", "min": None, "max": 40},
                {"label": "At threshold", "color": "green", "min": 40, "max": None},
            ],
        },
        is_deployed=True, certification_status="certified",
    )
    consumer = KPI(
        id=uuid.uuid4(), model_id=case.model.id, name="Score consumer",
        expression='kpi("Score")', is_deployed=True, certification_status="certified",
    )
    await acquire_model_definition_lock(case.db, case.model.id)
    case.db.add(budget)
    await case.db.flush()
    case.db.add_all([inner, consumer])
    await case.db.flush()
    case.a.parent_kpi_id = inner.id
    failed_input = inner
    if via_reference:
        failed_input = KPI(
            id=uuid.uuid4(), model_id=case.model.id, name="Score input",
            expression='coalesce(kpi("Inner score"), literal(95))',
            parent_kpi_id=case.root.id, weight=1,
            is_deployed=True, certification_status="certified",
        )
        case.db.add(failed_input)
    case.root.presentation_meta = {
        "normalisation_method": "min_max",
        "normalisation_min": 0,
        "normalisation_max": 100,
        "evaluation_type": "absolute_value",
        "bands": [{"label": "Composite band", "color": "#388e3c", "min": 0, "max": None}],
    }
    await case.deploy(measures=[budget])

    async def execute_source(_model_id, sql, _bearer, **_kwargs):
        assert '"Budget"' in sql
        if target_fails:
            raise ValueError("Budget source unavailable")
        return {"rows": [{"value": None}]}

    def assert_score(parent):
        assert parent["value"] == (25 if target_fails else 37.5)
        assert parent["evaluation_failed"] is target_fails
        assert parent["status_label"] == "Composite band"
        assert parent["status_color"] == "#388e3c"
        assert parent["status_position"] == parent["value"]
        assert float(parent["status_score"]) == parent["value"]
        assert parent["evaluation_failure_reason"] == ("Target query failed" if target_fails else None)
        assert parent["composite_status"] == ("degraded" if target_fails else "ok")
        assert parent["errored_children"] == ([
            {"kpi_id": str(failed_input.id), "kpi_name": failed_input.name, "error_reason": "Target query failed"},
        ] if target_fails else [])

    monkeypatch.setattr(api, "_execute_via_router", execute_source)
    if endpoint == "single":
        response = await client.post(f"{case.prefix}/{case.root.id}/evaluate")
        assert response.status_code == 200, response.text
        assert_score(response.json())
    else:
        requested = [inner, case.root, consumer]
        if via_reference:
            requested.append(failed_input)
        ids = [str(kpi.id) for kpi in requested]
        for _ in range(2):
            response = await client.post(f"{case.prefix}/evaluate-batch", json={"kpi_ids": ids})
            assert response.status_code == 200, response.text
            results = response.json()["results"]
            assert [row["kpi_id"] for row in results] == ids
            nested, parent, dependent, *intermediate = results
            assert_score(parent)
            assert nested["value"] == 50
            assert nested["target"] is None
            assert nested["status"] is None
            assert nested["status_label"] == "At threshold"
            assert nested["status_color"] == "green"
            assert nested["status_position"] == 50
            assert float(nested["status_score"]) == 50
            assert nested["status_bands"][1]["min"] == 40
            assert dependent["value"] == (None if target_fails else parent["value"])
            if intermediate:
                assert intermediate[0]["value"] == (None if target_fails else 50)
            assert all(row["evaluation_failed"] is target_fails for row in results)
            assert [row["evaluation_failure_reason"] for row in results] == [
                "Target query failed" if target_fails else None
            ] * len(ids)


async def _deployed_dependency_pair(client, case, kpi_id=None):
    kpi_id = kpi_id or case.root.id
    single = await client.post(f"{case.prefix}/{kpi_id}/evaluate")
    # Exercise batch itself rather than a result cached by single evaluation.
    from src.kpi_cache import get_kpi_cache
    get_kpi_cache().clear()
    batch = await client.post(f"{case.prefix}/evaluate-batch", json={"kpi_ids": [str(kpi_id)]})
    assert batch.status_code == 200, batch.text
    return single, batch.json()["results"][0]


@pytest.mark.integration
@pytest.mark.parametrize(
    "target_type", ["static", "expression", "prior_period"],
    ids=["placeholder", "target", "prior-period-target"],
)
async def test_composite_propagates_failures_only_from_evaluated_dependencies(
    client, deployed_dependency_case, monkeypatch, target_type,
):
    from shared.db.model_lock import acquire_model_definition_lock
    from shared.db.models import KPI, Dimension, Measure
    from src.api import kpis as api

    case = deployed_dependency_case
    budget = Measure(id=uuid.uuid4(), model_id=case.model.id, name="Budget")
    # A prior-period target compares periods of the KPI's own date.
    order_date = Dimension(id=uuid.uuid4(), model_id=case.model.id, name="Order date", is_time_dim=True)
    await acquire_model_definition_lock(case.db, case.model.id)
    case.db.add_all([budget, order_date])
    await case.db.flush()
    source = KPI(
        id=uuid.uuid4(), model_id=case.model.id, name="Budget status",
        expression="literal(50)", target_type="measure", target_measure_id=budget.id,
        is_deployed=True, certification_status="certified",
    )
    reference = 'kpi("Budget status")'
    in_target = target_type != "static"
    inner = KPI(
        id=uuid.uuid4(), model_id=case.model.id, name="Inner score",
        kpi_type="composite",
        expression="literal(0)" if target_type == "expression" else reference,
        parent_kpi_id=case.root.id, weight=3,
        target_type=target_type,
        target_expression=reference if target_type == "expression" else None,
        target_value=None if in_target else 100,
        time_dimension_id=order_date.id if target_type == "prior_period" else None,
        is_deployed=True, certification_status="certified",
    )
    case.db.add_all([source, inner])
    await case.db.flush()
    case.a.parent_kpi_id = inner.id
    await case.deploy(measures=[budget], dimensions=[order_date])

    async def execute_source(_model_id, sql, _bearer, **_kwargs):
        assert '"Budget"' in sql
        raise ValueError("Budget source unavailable")

    monkeypatch.setattr(api, "_execute_via_router", execute_source)
    single, batch = await _deployed_dependency_pair(client, case)
    assert single.status_code == 200, single.text
    parents = (single.json(), batch)
    expected_score = 25 if in_target else 43.75
    assert tuple(parent["value"] for parent in parents) == (expected_score, expected_score)
    for parent in parents:
        assert parent["evaluation_failed"] is in_target
        assert parent["composite_status"] == ("degraded" if in_target else "ok")
        assert parent["errored_children"] == ([
            {"kpi_id": str(inner.id), "kpi_name": inner.name, "error_reason": "Target query failed"},
        ] if in_target else [])


@pytest.mark.integration
@pytest.mark.asyncio
async def test_composite_batch_keeps_evaluation_time_and_refreshes_the_full_score_at_expiry(
    client, deployed_dependency_case, monkeypatch,
):
    from datetime import datetime, timedelta, timezone

    from sqlglot import exp, parse_one
    from src import kpi_cache
    from src.api import kpis as api

    case = deployed_dependency_case
    case.a.expression = 'measure("Revenue")'
    case.root.target_type = "expression"
    case.root.target_expression = 'measure("Budget")'
    await case.deploy()

    started = datetime(2026, 5, 1, tzinfo=timezone.utc)
    ticks = 0

    class EvaluationClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return (started + timedelta(seconds=ticks)).astimezone(tz)

    monkeypatch.setattr(api, "datetime", EvaluationClock)
    monkeypatch.setattr(kpi_cache, "time", types.SimpleNamespace(monotonic=lambda: ticks))
    ttl = kpi_cache.DEFAULT_TTL_SECONDS
    source_values = {"Revenue": 50, "Budget": 100}

    async def execute_source(_model_id, sql, _bearer, **_kwargs):
        return {"rows": [{
            projection.alias: source_values[projection.find(exp.Column).name]
            for projection in parse_one(sql).expressions
        }]}

    monkeypatch.setattr(api, "_execute_via_router", execute_source)

    async def batch(*ids):
        response = await client.post(f"{case.prefix}/evaluate-batch", json={
            "kpi_ids": [str(kpi_id) for kpi_id in ids],
        })
        assert response.status_code == 200, response.text
        return response.json()["results"][0]

    first = await batch(case.root.id)
    assert (first["value"], first["target"]) == (43.75, 100)
    assert datetime.fromisoformat(first["evaluated_at"]) == started

    source_values.update(Revenue=60, Budget=120)
    for ticks in (ttl // 2, ttl - 1):
        cached = await batch(case.root.id)
        assert (cached["value"], cached["target"], cached["evaluated_at"]) == (
            43.75, 100, first["evaluated_at"],
        )

    ticks = ttl + 1
    # Warm both children so their expiry cannot mask an extended parent TTL.
    # The next parent evaluation must read the source again.
    assert (await batch(case.a.id, case.b.id))["value"] == 60
    source_values["Revenue"] = 70
    refreshed = await batch(case.root.id)
    assert (refreshed["value"], refreshed["target"]) == (58.75, 120)
    assert datetime.fromisoformat(refreshed["evaluated_at"]) == started + timedelta(seconds=ticks)


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("refresh", ["child", "shared_composite", "referenced_kpi"])
async def test_batch_refreshes_when_another_batch_replaces_an_input(
    client, deployed_dependency_case, monkeypatch, refresh,
):
    from sqlglot import parse_one
    from shared.db.models import KPI
    from src.api import kpis as api
    from src.kpi_cache import get_kpi_cache

    case = deployed_dependency_case
    case.a.expression = 'measure("Revenue")'
    other = KPI(id=uuid.uuid4(), model_id=case.model.id, name="Other Score",
                kpi_type="composite", target_type="static", target_value=100,
                is_deployed=True)
    if refresh == "shared_composite":
        case.db.add_all([
            other,
            KPI(id=uuid.uuid4(), model_id=case.model.id, name="Shared Revenue",
                expression='kpi("A")', parent_kpi_id=other.id,
                target_type="static", target_value=100, is_deployed=True),
        ])
    if refresh == "referenced_kpi":
        case.b.expression = 'kpi("A") * literal(2)'
    await case.deploy()
    revenue = 50

    async def execute_source(_model_id, sql, _bearer, **_kwargs):
        return {"rows": [{projection.alias: revenue for projection in parse_one(sql).expressions}]}

    monkeypatch.setattr(api, "_execute_via_router", execute_source)

    async def values(*ids):
        response = await client.post(f"{case.prefix}/evaluate-batch", json={
            "kpi_ids": [str(kpi_id) for kpi_id in ids],
        })
        assert response.status_code == 200, response.text
        return [row["value"] for row in response.json()["results"]]

    consumer_id = case.b.id if refresh == "referenced_kpi" else case.root.id
    initial = 100 if refresh == "referenced_kpi" else 43.75
    expected = 140 if refresh == "referenced_kpi" else 58.75
    assert await values(consumer_id, case.a.id) == [initial, 50]
    revenue = 70
    if refresh != "shared_composite":
        get_kpi_cache().invalidate_kpi(case.a.id)
        assert await values(case.a.id) == [70]
    else:
        assert await values(other.id, case.a.id) == [70, 70]
    assert await values(consumer_id, case.a.id) == [expected, 70]


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("nested", [False, True])
async def test_deployed_dependency_unpublication_withholds_parent_and_invalidates_cache(client, deployed_dependency_case, nested):
    """Bug-12264/F1: never rescale a published score around an unpublished input."""
    from src.api.kpis import _single_kpi_cache_definition_version
    from src.kpi_cache import get_kpi_cache
    from src.kpi_deploy_resolver import resolve_served_kpi
    c = deployed_dependency_case
    if nested:
        from shared.db.models import KPI
        outer = KPI(id=uuid.uuid4(), model_id=c.model.id, name="Outer score",
                    kpi_type="composite", expression="literal(0)",
                    is_deployed=True, target_type="static", target_value=100)
        c.db.add(outer)
        await c.db.flush()
        c.root.parent_kpi_id = outer.id
        await c.deploy()
        c.root = outer
    first, batch = await _deployed_dependency_pair(client, c)
    assert first.status_code == 200, first.text
    assert first.json()["value"] == batch["value"] == 43.75
    served = (await resolve_served_kpi(c.db, c.model, c.root)).kpi
    before = await _single_kpi_cache_definition_version(c.db, c.model.id, served, "deployed", None, model=c.model)
    # Mimic a remote replica's warm cache: no local eviction from this write.
    c.a.is_deployed = False
    await c.db.commit()
    after = await _single_kpi_cache_definition_version(c.db, c.model.id, served, "deployed", None, model=c.model)
    assert after != before
    catalogue = await client.get(f"{c.prefix}?deployed_only=true")
    assert catalogue.status_code == 200, catalogue.text
    assert str(c.root.id) not in {row["id"] for row in catalogue.json()}
    single, batch = await _deployed_dependency_pair(client, c)
    assert single.status_code == 404, single.text
    assert batch["value"] is None
    # Republish and warm again; the actual undeploy route must also evict locally.
    c.a.is_deployed = True
    await c.db.commit()
    assert (await _deployed_dependency_pair(client, c))[0].json()["value"] == 43.75
    assert get_kpi_cache()._kpi_keys.get(str(c.root.id))
    response = await client.post(f"{c.prefix}/{c.a.id}/undeploy")
    assert response.status_code == 200, response.text
    assert not get_kpi_cache()._kpi_keys.get(str(c.root.id))
    assert (await _deployed_dependency_pair(client, c))[0].status_code == 404


@pytest.mark.integration
@pytest.mark.asyncio
async def test_deployed_dependency_child_membership_changes_only_on_deploy(client, deployed_dependency_case):
    """Bug-12265/F2: draft reassignment and new draft children cannot alter a score."""
    from shared.db.models import KPI
    c = deployed_dependency_case
    other = KPI(id=uuid.uuid4(), model_id=c.model.id, name="Other score",
                kpi_type="composite", expression="literal(0)", is_deployed=True,
                target_type="static", target_value=100)
    other_child = KPI(id=uuid.uuid4(), model_id=c.model.id, name="Other child",
                      expression="literal(80)", parent_kpi_id=other.id,
                      target_type="static", target_value=100, is_deployed=True)
    c.db.add_all([other, other_child])
    await c.deploy()
    first, first_batch = await _deployed_dependency_pair(client, c)
    assert first.json()["value"] == first_batch["value"] == 43.75
    c.a.parent_kpi_id = other.id
    draft_child = KPI(id=uuid.uuid4(), model_id=c.model.id, name="Draft child",
                      expression="literal(100)", parent_kpi_id=c.root.id,
                      target_type="static", target_value=100, is_deployed=True)
    c.db.add(draft_child)
    await c.db.commit()
    single, batch = await _deployed_dependency_pair(client, c)
    assert single.status_code == 200, single.text
    assert single.json()["value"] == batch["value"] == 43.75
    other_single, other_batch = await _deployed_dependency_pair(client, c, other.id)
    assert other_single.json()["value"] == other_batch["value"] == 80
    await c.deploy()
    single, batch = await _deployed_dependency_pair(client, c)
    assert single.status_code == 200, single.text
    assert single.json()["value"] == batch["value"] == 62.5
    other_single, other_batch = await _deployed_dependency_pair(client, c, other.id)
    assert other_single.json()["value"] == other_batch["value"] == 57.5


@pytest.mark.integration
@pytest.mark.asyncio
async def test_deployed_dependency_reference_names_change_only_on_deploy(client, deployed_dependency_case):
    """Bug-12266/F3: a deployed reference resolves by its deployed name and id."""
    from shared.db.models import KPI
    c = deployed_dependency_case
    consumer = KPI(id=uuid.uuid4(), model_id=c.model.id, name="Reference",
                   expression='coalesce(kpi("A"), literal(999))',
                   target_type="expression", target_expression='kpi("B")',
                   is_deployed=True, certification_status="certified")
    c.db.add(consumer)
    await c.deploy()
    first, first_batch = await _deployed_dependency_pair(client, c, consumer.id)
    assert first.json()["value"] == first_batch["value"] == 50
    c.a.name = "Renamed A"
    c.b.name = "Renamed B"
    await c.db.flush()
    c.db.add(KPI(id=uuid.uuid4(), model_id=c.model.id, name="A",
                 expression="literal(9999)", is_deployed=True))
    await c.db.commit()
    single, batch = await _deployed_dependency_pair(client, c, consumer.id)
    assert single.status_code == 200, single.text
    assert single.json()["value"] == batch["value"] == 50
    assert single.json()["target"] == batch["target"] == 25
    consumer.expression = 'coalesce(kpi("Renamed A"), literal(999))'
    consumer.target_expression = 'kpi("Renamed B")'
    c.a.expression = "literal(60)"
    await c.deploy()
    single, batch = await _deployed_dependency_pair(client, c, consumer.id)
    assert single.status_code == 200, single.text
    assert single.json()["value"] == batch["value"] == 60
    assert single.json()["target"] == batch["target"] == 25


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("restricted,target_only", [(False, False), (False, True), (True, False), (True, True)])
async def test_deployed_dependency_child_reference_values_targets_and_restrictions_agree(client, deployed_dependency_case, restricted, target_only):
    """Bug-12267/F4: nested child references carry value, target and deny-all."""
    from shared.db.models import KPI
    from src.api.kpis import ROW_SECURITY_DENY_ALL_RULE_ID
    c = deployed_dependency_case
    leaf = KPI(id=uuid.uuid4(), model_id=c.model.id, name="Leaf",
               expression='measure("Revenue")', is_deployed=True,
               certification_status="certified")
    middle = KPI(id=uuid.uuid4(), model_id=c.model.id, name="Middle",
                 expression='kpi("Leaf")', is_deployed=True,
                 certification_status="certified")
    c.db.add_all([leaf, middle])
    c.a.expression = 'literal(40)' if target_only else 'kpi("Middle")'
    c.a.target_type = "expression"
    c.a.target_expression = 'kpi("Middle") * literal(2)'
    await c.deploy()

    async def measure_value(*args, security_sink=None, **kwargs):
        if restricted and security_sink is not None:
            security_sink.add(ROW_SECURITY_DENY_ALL_RULE_ID)
        return 40.0

    async def batch_values(*args, security_sink=None, **kwargs):
        await measure_value(security_sink=security_sink)
        return {"Revenue": 40.0}

    with (
        patch("src.api.kpis._get_measure_value", new=AsyncMock(side_effect=measure_value)),
        patch("src.api.kpis._batch_get_measure_values", new=AsyncMock(side_effect=batch_values)),
    ):
        single, batch = await _deployed_dependency_pair(client, c)
    assert single.status_code == 200, single.text
    if restricted:
        assert single.json()["value"] is batch["value"] is None
        assert single.json()["row_security_restricted"] is batch["row_security_restricted"] is True
    else:
        assert single.json()["value"] == batch["value"] == 43.75


@pytest.fixture
async def builder_dependency_case(deployed_dependency_case):
    # The general client is a viewer. Authoring is granted explicitly here;
    # the router binding and persisted dependency graph remain real boundaries.
    with patch("src.api.kpis.caller_has_role", new=AsyncMock(return_value=True)):
        yield deployed_dependency_case


async def _builder_preview_persona(case, enabled):
    if not enabled:
        return None
    from shared.db.models import Persona
    persona = Persona(id=uuid.uuid4(), model_id=case.model.id,
                      name="Preview persona", slug="preview")
    case.db.add(persona)
    await case.db.commit()
    return persona


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("pool_size, concurrency", [(1, 1), (2, 2)])
@pytest.mark.parametrize("mixed", [False, True])
async def test_builder_batches_complete_with_capped_tenant_pools(
    client, builder_dependency_case, monkeypatch, pool_size, concurrency, mixed,
):
    import asyncio
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from shared.db import session as tenant_sessions
    from shared.db.models import KPI
    from src.api import kpis as api
    from .integration.test_versioning_consistency_db import _DB_URL

    c = builder_dependency_case
    draft = KPI(id=uuid.uuid4(), model_id=c.model.id, name="Preview score",
                expression="literal(75)", is_deployed=False, certification_status="draft")
    c.db.add(draft)
    await c.db.commit()
    engine = create_async_engine(
        _DB_URL, pool_size=pool_size, max_overflow=0, pool_timeout=0.5,
        connect_args={"server_settings": {"search_path": c.schema}},
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    barrier = asyncio.Barrier(concurrency)
    arrivals = 0

    async def persona(*args, **kwargs):
        nonlocal arrivals
        arrivals += 1
        if arrivals <= concurrency:
            # Every outer read holds its connection before draft recursion.
            await barrier.wait()
        return None

    # Restore nested overrides before the surrounding fixture closes its session.
    with monkeypatch.context() as scoped:
        scoped.setattr(tenant_sessions, "get_tenant_session_factory", AsyncMock(return_value=factory))
        scoped.setattr(api, "get_tenant_db", tenant_sessions.get_tenant_db)
        scoped.setattr(api, "resolve_effective_persona", persona)
        ids = [str(draft.id), str(c.root.id)] if mixed else [str(draft.id)]
        try:
            responses = await asyncio.gather(*[
                client.post(f"{c.prefix}/evaluate-batch", params={"deployed_only": "false"},
                            json={"kpi_ids": ids})
                for _ in range(concurrency)
            ])
            for response in responses:
                assert response.status_code == 200, response.text
                results = response.json()["results"]
                assert [row["kpi_id"] for row in results] == ids
                assert [row["value"] for row in results] == ([75, 43.75] if mixed else [75])
                assert response.json()["kpi_latest_published"] is None
            assert engine.pool.checkedout() == 0
        finally:
            await engine.dispose()


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("with_persona", [False, True])
async def test_builder_batch_previews_new_draft_on_deployed_model(client, builder_dependency_case, with_persona):
    """Bug-12583: batch authoring admits drafts without publishing their values."""
    from shared.db.models import KPI, Measure
    from src.kpi_cache import get_kpi_cache

    c = builder_dependency_case
    draft = KPI(id=uuid.uuid4(), model_id=c.model.id, name="New draft",
                expression='measure("Preview value")', target_type="static", target_value=100,
                is_deployed=False, certification_status="draft")
    c.db.add_all([draft, Measure(id=uuid.uuid4(), model_id=c.model.id, name="Preview value")])
    await c.db.commit()
    persona = await _builder_preview_persona(c, with_persona)
    params = {"deployed_only": "false"}
    if persona:
        params["persona_id"] = str(persona.id)
    with (
        patch("src.api.kpis.resolve_effective_persona", new=AsyncMock(return_value=persona)),
        patch("src.api.kpis._get_measure_value", new=AsyncMock(return_value=25)),
        patch("src.api.kpis._batch_get_measure_values", new=AsyncMock(return_value={"Preview value": 25})),
    ):
        response = await client.post(f"{c.prefix}/evaluate-batch", params=params,
                                     json={"kpi_ids": [str(draft.id), str(c.root.id)]})
        assert response.status_code == 200, response.text
        assert [row["value"] for row in response.json()["results"]] == [25, 43.75]
        if persona:
            draft_catalogue = await client.get(c.prefix, params=params)
            assert draft_catalogue.status_code == 200, draft_catalogue.text
            assert str(draft.id) in {row["id"] for row in draft_catalogue.json()}
        get_kpi_cache().clear()
        consumer = await client.post(f"{c.prefix}/evaluate-batch",
                                     json={"kpi_ids": [str(draft.id)]})
        assert consumer.status_code == 200, consumer.text
        assert consumer.json()["results"][0]["value"] is None
        # A later preview must not reuse a withheld/deployed visibility verdict.
        get_kpi_cache().clear()
        with patch("src.api.kpis.probe_binds_batch", new=AsyncMock(
            side_effect=lambda **kw: [False] * len(kw["statements"]),
        )):
            denied = await client.post(f"{c.prefix}/evaluate-batch", params=params,
                                       json={"kpi_ids": [str(draft.id)]})
            assert denied.status_code == 200, denied.text
            assert denied.json()["results"][0]["withheld"] is True
            assert denied.json()["results"][0]["value"] is None
            denied_single = await client.post(f"{c.prefix}/{draft.id}/evaluate", params=params)
            assert denied_single.status_code == 404
            if persona:
                denied_catalogue = await client.get(c.prefix, params=params)
                assert denied_catalogue.status_code == 200, denied_catalogue.text
                assert str(draft.id) not in {row["id"] for row in denied_catalogue.json()}


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("with_persona", [False, True])
async def test_builder_composite_preview_uses_live_children_and_preserves_served_graph(client, builder_dependency_case, with_persona):
    """Bug-12584: draft ownership/definitions stay separate from the served closure."""
    from shared.db.models import KPI
    from src.kpi_cache import get_kpi_cache

    c = builder_dependency_case
    draft = KPI(id=uuid.uuid4(), model_id=c.model.id, name="Draft composite",
                kpi_type="composite", expression="literal(0)",
                target_type="static", target_value=100,
                is_deployed=False, certification_status="draft")
    child = KPI(id=uuid.uuid4(), model_id=c.model.id, name="Draft child",
                expression="literal(25)", parent_kpi_id=draft.id,
                target_type="static", target_value=100, weight=1,
                is_deployed=False, certification_status="draft")
    c.db.add(draft)
    await c.db.flush()
    c.db.add(child)
    c.a.parent_kpi_id = draft.id
    c.a.expression = "literal(75)"
    await c.db.commit()
    persona = await _builder_preview_persona(c, with_persona)
    params = {"deployed_only": "false"}
    if persona:
        params["persona_id"] = str(persona.id)
    with patch("src.api.kpis.resolve_effective_persona", new=AsyncMock(return_value=persona)):
        single = await client.post(f"{c.prefix}/{draft.id}/evaluate", params=params)
        assert single.status_code == 200, single.text
        assert single.json()["value"] == 62.5
        get_kpi_cache().clear()
        batch = await client.post(f"{c.prefix}/evaluate-batch", params=params,
                                  json={"kpi_ids": [str(c.root.id), str(draft.id)]})
        assert batch.status_code == 200, batch.text
        assert [row["value"] for row in batch.json()["results"]] == [25, 62.5]
        get_kpi_cache().clear()
        root_preview = await client.post(f"{c.prefix}/{c.root.id}/evaluate", params=params)
        assert root_preview.status_code == 200, root_preview.text
        assert root_preview.json()["value"] == 25

        served_params = {"persona_id": str(persona.id)} if persona else {}
        served = await client.post(f"{c.prefix}/{c.root.id}/evaluate", params=served_params)
        assert served.status_code == 200, served.text
        assert served.json()["value"] == 43.75
        get_kpi_cache().clear()
        served_batch = await client.post(f"{c.prefix}/evaluate-batch", params=served_params,
                                         json={"kpi_ids": [str(c.root.id), str(draft.id)]})
        assert served_batch.status_code == 200, served_batch.text
        served_root, withheld = served_batch.json()["results"]
        assert served_root["value"] == 43.75
        assert withheld["withheld"] is True
        assert withheld["value"] is None
        hidden = await client.post(f"{c.prefix}/{draft.id}/evaluate")
        assert hidden.status_code == 404


@pytest.mark.integration
@pytest.mark.asyncio
async def test_delete_waits_for_removal_of_a_deployed_reference(client, builder_dependency_case):
    from shared.db.models import KPI

    case = builder_dependency_case
    referenced = KPI(
        id=uuid.uuid4(), model_id=case.model.id, name="Original target",
        expression="literal(60)", is_deployed=True,
    )
    case.db.add(referenced)
    case.a.target_type = "expression"
    case.a.target_expression = 'kpi("Original target")'
    case.a.target_value = None
    await case.deploy()

    referenced.name = "Renamed target"
    case.a.target_type = "static"
    case.a.target_expression = None
    case.a.target_value = 100
    await case.db.commit()

    deletion = f"{case.prefix}/{referenced.id}"
    refused = await client.delete(deletion)
    assert refused.status_code == 409, refused.text
    assert "Original target" in refused.json()["detail"]
    assert "deployed model by A." in refused.json()["detail"]
    assert await case.db.get(KPI, referenced.id) is not None
    served, _ = await _deployed_dependency_pair(client, case, case.a.id)
    assert served.json()["target"] == 60

    await case.deploy()
    deleted = await client.delete(deletion)
    assert deleted.status_code == 204, deleted.text
    assert await case.db.get(KPI, referenced.id) is None


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("with_persona", [False, True])
async def test_builder_preview_resolves_nested_draft_value_and_target_dependencies(client, builder_dependency_case, with_persona):
    """Bug-12585: both expression trees resolve their transitive live dependencies."""
    from shared.db.models import KPI
    from src.kpi_cache import get_kpi_cache

    c = builder_dependency_case
    definitions = [
        ("Draft leaf", "literal(25)", None),
        ("Draft middle", 'kpi("Draft leaf") * literal(2)', None),
        ("Draft goal", 'kpi("Draft middle") * literal(2)', None),
        ("Draft expression", 'kpi("Draft middle") + literal(5)',
         'kpi("Draft goal") + literal(10)'),
    ]
    rows = [KPI(id=uuid.uuid4(), model_id=c.model.id, name=name,
                expression=expression, target_type="expression" if target else "static",
                target_value=None if target else 100, target_expression=target,
                is_deployed=False, certification_status="draft")
            for name, expression, target in definitions]
    c.db.add_all(rows)
    await c.db.commit()
    draft = rows[-1]
    persona = await _builder_preview_persona(c, with_persona)
    params = {"deployed_only": "false"}
    if persona:
        params["persona_id"] = str(persona.id)
    with patch("src.api.kpis.resolve_effective_persona", new=AsyncMock(return_value=persona)):
        single = await client.post(f"{c.prefix}/{draft.id}/evaluate", params=params)
        assert single.status_code == 200, single.text
        assert (single.json()["value"], single.json()["target"]) == (55, 110)
        get_kpi_cache().clear()
        batch = await client.post(f"{c.prefix}/evaluate-batch", params=params,
                                  json={"kpi_ids": [str(draft.id)]})
        assert batch.status_code == 200, batch.text
        result = batch.json()["results"][0]
        assert (result["value"], result["target"]) == (55, 110)
