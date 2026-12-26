"""Bounded exact arithmetic and no-data handling through KPI HTTP endpoints."""
from decimal import Decimal, localcontext
import json
import math
import re
from unittest.mock import AsyncMock, patch
import uuid

import httpx
import pytest

from shared.config.bootstrap import system_snapshot_get
from shared.error_sanitizer import CLIENT_MESSAGES, SourceFault
from src.api import kpis
from src.kpi_evaluator import EvaluationContext, MeasureValueProvider, evaluate_kpi
from .conftest import TEST_MODEL_ID, TEST_PROJECT_ID, async_gen_from, make_mock_db
from .test_kpi_evaluate import MEASURE_GOAL_ID, PREFIX, _ScalarResult, _kpi, _measure, _model

_resolve_references = kpis._resolve_referenced_kpi_values

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("kpi_effective_role", "preview_author")]


@pytest.fixture
async def numeric_endpoint(client, monkeypatch):
    """Real API/compiler/evaluator/router parser; only external I/O is replaced."""
    state = {"reference": Decimal(1), "router_value": "1", "definitions": []}
    db = make_mock_db()
    model = _model()

    async def get(cls, key):
        if key == TEST_MODEL_ID:
            return model
        return next((k for k in state["definitions"] if k.id == key), None)

    async def execute(stmt, *args, **kwargs):
        table = str(stmt)
        if "FROM measures" in table:
            return _ScalarResult([_measure(name="M"), _measure(MEASURE_GOAL_ID, name="Goal Input")])
        if "FROM kpis" in table:
            definitions = state["definitions"]
            params = stmt.compile().params
            if "kpis.name IN" in table:
                definitions = [k for k in definitions if k.name in params["name_1"]]
            if "kpis.parent_kpi_id IN" in table:
                definitions = [k for k in definitions if k.parent_kpi_id in params["parent_kpi_id_1"]]
            if "kpis.id IN" in table:
                definitions = [k for k in definitions if k.id in params["id_1"]]
            if "kpis.id NOT IN" in table:
                definitions = [k for k in definitions if k.id not in params["id_1"]]
            return _ScalarResult(definitions)
        return _ScalarResult([])

    db.get = AsyncMock(side_effect=get)
    db.execute = AsyncMock(side_effect=execute)
    monkeypatch.setattr(kpis, "get_tenant_db", async_gen_from(db))
    monkeypatch.setattr(kpis, "ensure_model_in_project", AsyncMock(return_value=model))
    monkeypatch.setattr(kpis, "resolve_effective_persona", AsyncMock(return_value=None))
    monkeypatch.setattr(kpis, "_kpi_outer_cache_allowed", AsyncMock(return_value=False))
    monkeypatch.setattr(kpis, "_resolve_referenced_kpi_values", AsyncMock(
        side_effect=lambda *a, **kw: {"A": state["reference"], "Goal": state.get("target_reference")},
    ))
    requests = []

    def router(request):
        payload = json.loads(request.content)
        requests.append(payload)
        if request.url.path.endswith("/explain"):
            return httpx.Response(200, json={})
        sql = payload["raw_query"]
        target_response = state.get("target_response")
        is_target = sql.startswith("SELECT 300 AS value") or '"Goal Input"' in sql
        if is_target and target_response in ("timeout", "timeout_restricted"):
            return httpx.Response(408, json={
                "detail": "SQL Server query exceeded 5s timeout; private connector details.",
            })
        if is_target and target_response == "no_answer":
            raise httpx.ReadTimeout("private connector details", request=request)
        # PostgreSQL numeric NaN reaches the router as the string "NaN".
        alias = "m0" if " AS m0" in sql else "value"
        raw = state["router_value"]
        if state.get("literal_router"):
            literal = re.match(r"SELECT ([0-9.eE+-]+) AS value", sql)
            assert literal is not None, sql
            raw = literal[1]
        if is_target and target_response is not None:
            raw = target_response
            if raw == "failed":
                return httpx.Response(503, json={"detail": "Target source unavailable"})
            if raw == "source_failed":
                return httpx.Response(503, json={"detail": CLIENT_MESSAGES[SourceFault.UNREACHABLE]})
        rules = [kpis.ROW_SECURITY_DENY_ALL_RULE_ID] if target_response == "timeout_restricted" else []
        return httpx.Response(200, content=(
            f'{{"rows":[{{"{alias}":{raw}}}],"security_rules_applied":{json.dumps(rules)}}}'
        ).encode())

    real_client = httpx.AsyncClient
    state["waits"] = []

    def open_client(**kw):
        state["waits"].append(kw["timeout"])
        return real_client(transport=httpx.MockTransport(router), **kw)

    monkeypatch.setattr(httpx, "AsyncClient", open_client)
    yield client, state, requests


@pytest.mark.asyncio
@pytest.mark.parametrize("path,outcome,status,label", [
    ("sql", "absent", 1, "On Track"),
    ("sql", "resolved", -1, "Off Target"),
    ("sql", "null", None, "No Data"),
    ("sql", "failed", None, "Target query failed"),
    ("sql", "source_failed", None, f"Target query failed: {CLIENT_MESSAGES[SourceFault.UNREACHABLE]}"),
    ("sql", "timeout", None, "The source query timed out."),
    ("sql", "no_answer", None, "The source query timed out."),
    ("sql", "timeout_restricted", None, "Restricted by row security"),
    ("python", "absent", 1, "On Track"),
    ("python", "resolved", -1, "Off Target"),
    ("python", "null", None, "No Data"),
    ("python", "timeout", None, "The source query timed out."),
])
async def test_absolute_bands_depend_on_target_resolution(numeric_endpoint, path, outcome, status, label):
    """Keep target timeouts separate from empty targets and denied rows (Bug-16853)."""
    client, state, requests = numeric_endpoint
    definition = _kpi(expression='measure("M")' if path == "sql" else 'kpi("A")')
    definition.presentation_meta = {"evaluation_type": "absolute_value", "bands": []}
    goal_value = 1 if path == "python" and outcome == "timeout" else 300
    if outcome != "absent":
        definition.target_type = "expression"
        definition.target_expression = "literal(300)" if path == "sql" else 'kpi("Goal")'
        state["target_response"] = "300" if outcome == "resolved" else outcome
        if path == "python" and outcome == "timeout":
            definition.target_expression = 'measure("Goal Input") + kpi("Goal")'
        state["target_reference"] = Decimal(goal_value) if outcome in ("resolved", "timeout") else None
    state["definitions"] = [definition]
    if path == "python":
        state["definitions"].append(_kpi(name="A", expression='measure("M")'))
        if outcome != "absent":
            state["definitions"].append(_kpi(name="Goal", expression=f"literal({goal_value})"))
    state["router_value"] = "50"
    state["reference"] = Decimal(50)
    adhoc = await client.post(f"{PREFIX}/evaluate-adhoc", json={
        "expression": definition.expression,
        "target_expression": definition.target_expression,
        "direction": definition.direction,
        "presentation_meta": definition.presentation_meta,
    })
    state["waits"].clear()
    single = await client.post(f"{PREFIX}/{definition.id}/evaluate?deployed_only=false")
    batch = await client.post(f"{PREFIX}/evaluate-batch?deployed_only=false", json={"kpi_ids": [str(definition.id)]})
    # Bug-11757: a saved KPI may run as long as the configured query timeout.
    assert state["waits"] and min(state["waits"]) > system_snapshot_get("query.statement_timeout_seconds")
    assert [response.status_code for response in (adhoc, single, batch)] == [200, 200, 200]
    assert all("private connector details" not in response.text for response in (adhoc, single, batch))
    if outcome == "timeout_restricted":
        assert sum(request["raw_query"].startswith("SELECT 300 AS value") for request in requests) == 3
    for evaluated in (adhoc.json(), single.json(), batch.json()["results"][0]):
        assert evaluated["evaluation_path"] == path
        assert evaluated["value"] == (None if outcome == "timeout_restricted" else 50)
        assert evaluated["target"] == (300 if outcome == "resolved" else None)
        assert evaluated["status"] == status
        if outcome in ("timeout", "no_answer"):
            assert evaluated["evaluation_failed"] is True
            assert label in evaluated["status_label"]
            assert label in evaluated["evaluation_failure_reason"]
        else:
            assert evaluated["status_label"] == label
        if outcome == "timeout_restricted":
            assert evaluated["row_security_restricted"] is True
            assert evaluated["evaluation_failed"] is False
            assert evaluated["evaluation_failure_reason"] is None
        if outcome == "source_failed":
            assert evaluated["evaluation_failed"] is True
            assert CLIENT_MESSAGES[SourceFault.UNREACHABLE] in evaluated["evaluation_failure_reason"]
        if status is None:
            assert evaluated["status_position"] is None
            assert evaluated["status_score"] is None
            assert evaluated["status_bands"] is None


@pytest.mark.parametrize("path", ["sql", "python"])
async def test_saved_and_preview_values_use_the_same_custom_target_format(numeric_endpoint, path):
    """All evaluation routes return matching value and goal text (Bug-14203, Bug-14558)."""
    client, state, _ = numeric_endpoint
    definition = _kpi(expression='measure("M")' if path == "sql" else 'kpi("A")')
    definition.target_type = "static"
    definition.target_value = Decimal("300")
    definition.direction = "closer_is_better"
    definition.format_token = "custom"
    definition.format_custom = ".1f"
    definition.unit_label = "hrs"
    state["definitions"] = [definition, _kpi(name="A", expression='measure("M")')]
    state["router_value"] = "292.25"
    state["reference"] = Decimal("292.25")
    state["target_response"] = "300"

    preview = await client.post(f"{PREFIX}/evaluate-adhoc", json={
        "expression": definition.expression,
        "target_expression": "literal(300)",
        "direction": definition.direction,
        "format_token": definition.format_token,
        "format_custom": definition.format_custom,
        "unit_label": definition.unit_label,
    })
    single = await client.post(f"{PREFIX}/{definition.id}/evaluate?deployed_only=false")
    batch = await client.post(f"{PREFIX}/evaluate-batch?deployed_only=false", json={"kpi_ids": [str(definition.id)]})

    assert [response.status_code for response in (preview, single, batch)] == [200, 200, 200]
    for body in (preview.json(), single.json(), batch.json()["results"][0]):
        assert body["evaluation_path"] == path
        assert body["value"] == 292.25
        assert body["target"] == 300
        assert body["formatted_value"] == "292.3 hrs"
        assert body["formatted_target"] == body["formatted_goal"] == "300.0 hrs"
        assert body["formatted_percentage_variance"] == "±2.6%"


@pytest.mark.parametrize("target,actual,status,exponent", [
    ("1e309", "9.9999999999999999999999999999999999e308", 0, 309),
    ("1e309", "1e309", 1, 309),
    ("1e-400", "9.9999999999999999999999999999999999e-401", 0, -400),
    ("1e-400", "1e-400", 1, -400),
])
async def test_extreme_exact_target_has_finite_ordered_chart_coordinates(
    numeric_endpoint, target, actual, status, exponent
):
    client, state, _ = numeric_endpoint
    definition = _kpi(expression='measure("M")')
    definition.target_type = "static"
    definition.target_value = target
    definition.presentation_meta = {"evaluation_type": "absolute_value", "bands": []}
    state["definitions"] = [definition]
    state["router_value"] = actual

    response = await client.post(f"{PREFIX}/{definition.id}/evaluate?deployed_only=false")
    assert response.status_code == 200, response.text
    body = response.json()
    assert Decimal(body["value_str"]) == Decimal(actual)
    assert Decimal(body["target"]) == Decimal(target)
    assert body["status"] == status
    assert Decimal(body["status_score"]) == Decimal(actual)
    assert body["status_scale_exponent"] == exponent
    low_band, mid_band = body["status_bands"][:2]
    assert Decimal(low_band["max_text"]) == Decimal(f"8e{exponent - 1}")
    assert Decimal(mid_band["max_text"]) == Decimal(target)
    lower, upper = low_band["max"], mid_band["max"]
    position = body["status_position"]
    assert all(math.isfinite(x) for x in (lower, upper, position))
    assert (lower, upper) == (0.8, 1)
    if status == 0:
        assert lower <= position < upper
    else:
        assert position == upper


@pytest.mark.parametrize("path,actual,edges,saturation,status", [
    ("sql", "1e309", ["5e299", "9e299"], "above", "High"),
    ("python", "-1e309", ["-9e299", "-5e299"], "below", "Low"),
    ("sql", "1e300", ["5e299", "9e299"], None, "High"),
])
async def test_chart_score_retains_exact_magnitude_and_saturation(
    numeric_endpoint, path, actual, edges, saturation, status
):
    client, state, _ = numeric_endpoint
    definition = _kpi(expression='measure("M")' if path == "sql" else 'kpi("A")')
    definition.presentation_meta = {
        "evaluation_type": "absolute_value",
        "bands": [
            {"label": "Low", "color": "#D32F2F", "min": None, "max": edges[0]},
            {"label": "Near", "color": "#F57C00", "min": edges[0], "max": edges[1]},
            {"label": "High", "color": "#388E3C", "min": edges[1], "max": None},
        ],
    }
    state["definitions"] = [definition]
    if path == "python":
        state["definitions"].append(_kpi(name="A", expression='measure("M")'))
    state["router_value"] = actual
    state["reference"] = Decimal(actual)

    preview = await client.post(f"{PREFIX}/evaluate-adhoc", json={
        "expression": definition.expression,
        "presentation_meta": definition.presentation_meta,
    })
    single = await client.post(f"{PREFIX}/{definition.id}/evaluate?deployed_only=false")
    batch = await client.post(f"{PREFIX}/evaluate-batch?deployed_only=false", json={"kpi_ids": [str(definition.id)]})
    assert [response.status_code for response in (preview, single, batch)] == [200, 200, 200]
    for body in (preview.json(), single.json(), batch.json()["results"][0]):
        assert body["evaluation_path"] == path
        assert body["status_label"] == status
        assert body["status_position"] == (-1e300 if actual.startswith("-") else 1e300)
        assert body["status_saturation"] == saturation
        assert Decimal(body["status_score"]) == Decimal(actual)


@pytest.mark.parametrize("path,edge", [("sql", "1e131073"), ("python", "1e-16388")])
async def test_threshold_boundary_range_applies_to_authoring_and_existing_definitions(
    numeric_endpoint, path, edge,
):
    client, state, requests = numeric_endpoint
    definition = _kpi(expression='measure("M")' if path == "sql" else 'kpi("A")')
    definition.target_type = "static"
    definition.target_value = Decimal(1)
    definition.presentation_meta = {
        "bands": [
            {"label": "Low", "color": "#D32F2F", "min": None, "max": edge},
            {"label": "High", "color": "#388E3C", "min": edge, "max": None},
        ],
    }
    state["definitions"] = [definition]
    if path == "python":
        state["definitions"].append(_kpi(name="A", expression='measure("M")'))

    preview = await client.post(f"{PREFIX}/evaluate-adhoc", json={
        "expression": definition.expression,
        "target_expression": "literal(1)",
        "presentation_meta": definition.presentation_meta,
    })
    created = await client.post(PREFIX, json={
        "name": "New KPI",
        "presentation_meta": definition.presentation_meta,
    })
    updated = await client.patch(f"{PREFIX}/{definition.id}", json={
        "presentation_meta": definition.presentation_meta,
    })
    for response in (preview, created, updated):
        assert response.status_code == 400, response.text
        assert any("outside the supported numeric range" in error
                   for error in response.json()["detail"]["errors"])
    assert requests == []

    single = await client.post(f"{PREFIX}/{definition.id}/evaluate?deployed_only=false")
    assert single.status_code == 200, single.text
    body = single.json()
    assert body["evaluation_path"] == path
    assert body["value"] == 1
    assert body["status"] is None
    assert body["status_label"] == "Invalid threshold band configuration"
    assert body["status_bands"] is None


@pytest.mark.asyncio
async def test_recurring_divisions_do_not_reclassify_derived_digits_as_source_precision():
    # Recurring division precision stays bounded as nesting increases.
    expression = 'kpi("A")'
    for _ in range(10):
        expression = f"safe_div({expression}, literal(7))"
    provider = MeasureValueProvider(get_kpi_value=AsyncMock(return_value=Decimal(1)))
    observed = []
    from src import kpi_numeric
    real_compute = kpi_numeric._compute

    def compute(operation, precision, budget):
        observed.append(precision)
        return real_compute(operation, precision, budget)

    with patch.object(kpi_numeric, "_compute", compute):
        result = await evaluate_kpi(EvaluationContext(kpi_id=uuid.uuid4(), kpi_name="Nested", expression=expression), provider)
    with localcontext() as context:
        context.prec = 50
        expected = Decimal(1) / Decimal(7 ** 10)
    assert result.error is None
    assert result.value == pytest.approx(expected, rel=Decimal("1e-14"))
    assert max(observed) <= 50


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_leg", ["value", "target"])
async def test_excessive_nesting_is_refused_before_any_decimal_allocation(numeric_endpoint, failure_leg):
    # Reject the tree before it reads operands or starts arithmetic.
    client, state, _ = numeric_endpoint
    state["router_value"] = "100"
    expression = 'kpi("A")'
    for _ in range(64):
        expression = f"safe_div({expression}, literal(7))"
    payload = {"expression": expression} if failure_leg == "value" else {"expression": "literal(100)", "target_expression": expression}
    with patch("src.kpi_numeric.localcontext", side_effect=AssertionError("expensive allocation started")):
        response = await client.post(f"{PREFIX}/evaluate-adhoc", json=payload)
    assert response.status_code == 200
    result = response.json()
    assert result["value"] == (None if failure_leg == "value" else 100)
    assert result["target"] is None
    assert result["evaluation_failed"]
    assert "budget" in result["evaluation_failure_reason"]


@pytest.mark.parametrize("operation", ["add", "truediv"])
def test_oversized_arithmetic_is_refused_before_setting_decimal_precision(operation):
    import operator
    from src.kpi_numeric import KpiArithmeticError, arithmetic_budget, calculate, kpi_number
    with arithmetic_budget():
        left = kpi_number("1e10000")
        right = kpi_number(1)
        with patch("src.kpi_numeric.localcontext", side_effect=AssertionError("expensive allocation started")):
            with pytest.raises(KpiArithmeticError, match="budget"):
                calculate(getattr(operator, operation), left, right)


@pytest.mark.asyncio
async def test_exponent_limit_returns_a_labelled_fallback_evaluation_error(numeric_endpoint):
    client, state, _ = numeric_endpoint
    state["reference"] = Decimal("1e10000")
    response = await client.post(f"{PREFIX}/evaluate-adhoc", json={"expression": 'kpi("A") * literal(1)'})
    assert response.status_code == 200
    assert response.json()["value"] is None and response.json()["value_str"] is None
    assert "numeric range" in response.json()["status_label"]


@pytest.mark.asyncio
@pytest.mark.parametrize("source, scale, expected", [
    ("1", 30, "1"),
    ("0.12345678901234567890123456789012345678", 30, "0.123456789012345678901234567890"),
])
async def test_high_scale_rounding_succeeds_on_adhoc_single_and_batch(numeric_endpoint, source, scale, expected):
    # The scale's value determines needed precision.
    client, state, _ = numeric_endpoint
    state["reference"] = Decimal(source)
    expression = f'round(kpi("A"), literal({scale}))'
    rounded = _kpi(name="Rounded", expression=expression)
    sibling = _kpi(name="Unaffected", expression='kpi("A") - kpi("A") + literal(1)')
    reference = _kpi(name="A", expression='measure("M")')
    state["definitions"] = [rounded, sibling, reference]
    state["router_value"] = source
    adhoc = await client.post(f"{PREFIX}/evaluate-adhoc", json={"expression": expression})
    single = await client.post(f"{PREFIX}/{rounded.id}/evaluate?deployed_only=false")
    batch = await client.post(f"{PREFIX}/evaluate-batch?deployed_only=false", json={"kpi_ids": [str(rounded.id), str(sibling.id)]})
    assert adhoc.status_code == single.status_code == batch.status_code == 200
    items = [adhoc.json(), single.json(), next(r for r in batch.json()["results"] if r["kpi_id"] == str(rounded.id))]
    for item in items:
        assert Decimal(item["value_str"] or str(item["value"])) == Decimal(expected)
    assert len(batch.json()["results"]) == 2
    assert next(r for r in batch.json()["results"] if r["kpi_id"] == str(sibling.id))["value"] == 1


@pytest.mark.asyncio
async def test_excessive_round_scale_is_refused_without_expensive_allocation(numeric_endpoint):
    client, _, _ = numeric_endpoint
    with patch("src.kpi_numeric.localcontext", side_effect=AssertionError("expensive allocation started")):
        response = await client.post(f"{PREFIX}/evaluate-adhoc", json={"expression": 'round(kpi("A"), literal(1000000000))'})
    assert response.status_code == 200
    assert response.json()["value"] is None
    assert "rounding scale" in response.json()["status_label"]


@pytest.mark.asyncio
@pytest.mark.parametrize("function", ["min_of", "max_of"])
@pytest.mark.parametrize("router_value", ['"NaN"', '"Infinity"', '"-Infinity"'])
async def test_nonfinite_router_operands_return_no_data_from_fallback_api(numeric_endpoint, function, router_value):
    # A realistic JSON-encoded PostgreSQL numeric NaN must not compare as Decimal NaN.
    client, state, requests = numeric_endpoint
    state["router_value"] = router_value
    response = await client.post(f"{PREFIX}/evaluate-adhoc", json={"expression": f'{function}(measure("M"), kpi("A"))'})
    assert response.status_code == 200
    result = response.json()
    assert result["evaluation_path"] == "python"
    assert result["value"] is None and result["value_str"] is None
    assert requests


@pytest.mark.asyncio
@pytest.mark.parametrize("expression", ['measure("M")', 'literal(' + '9' * 310 + ')', 'kpi("A") * literal(1)'])
async def test_finite_values_beyond_float_range_survive_both_api_paths(numeric_endpoint, expression):
    # Exact values survive both response representations.
    client, state, _ = numeric_endpoint
    raw = "9" * 310
    state["router_value"] = raw
    state["reference"] = Decimal(raw)
    response = await client.post(f"{PREFIX}/evaluate-adhoc", json={"expression": expression})
    assert response.status_code == 200
    assert Decimal(response.json()["value"]) == Decimal(raw)
    assert response.json()["value_str"] == raw
    assert response.json()["formatted_value"].replace(",", "") == raw + ".00"


@pytest.mark.asyncio
@pytest.mark.parametrize("all_failed", [False, True])
@pytest.mark.parametrize("failure_leg", ["value", "target"])
async def test_arithmetic_failure_is_reported_by_single_batch_and_cached_composites(numeric_endpoint, monkeypatch, all_failed, failure_leg):
    # A failed calculation cannot silently improve the health score.
    client, state, _ = numeric_endpoint
    from src.kpi_cache import KpiEvalCache
    cache = KpiEvalCache()
    monkeypatch.setattr(kpis, "get_kpi_cache", lambda: cache)
    monkeypatch.setattr(kpis, "_kpi_outer_cache_allowed", AsyncMock(return_value=True))
    parent = _kpi(name="Composite", expression="literal(1)")
    parent.kpi_type = "composite"
    expression = 'kpi("A")' + ' + literal(1)' * 64
    failed = _kpi(name="Over budget", expression=expression if failure_leg == "value" else 'literal(100)')
    sibling = _kpi(name="Sibling", expression=expression if all_failed and failure_leg == "value" else 'literal(100)')
    for child in (failed, sibling):
        child.parent_kpi_id = parent.id
        child.target_type, child.target_value = "static", 100
        if failure_leg == "target" and (child is failed or all_failed):
            child.target_type, child.target_expression = "expression", expression
    state["definitions"] = [parent, failed, sibling, _kpi(name="A", expression="literal(1)")]
    state["router_value"] = "100"
    expected_status = "error" if all_failed else "degraded"

    def assert_signal(item):
        assert item["composite_status"] == expected_status
        assert item["value"] == (None if all_failed else 100)
        assert {c["kpi_name"] for c in item["errored_children"]} == ({failed.name, sibling.name} if all_failed else {failed.name})
        assert all(c["error_reason"].startswith("Evaluation failed") and "budget" in c["error_reason"] for c in item["errored_children"])

    with patch.object(kpis, "_evaluate_single_kpi", wraps=kpis._evaluate_single_kpi) as evaluate:
        single = await client.post(f"{PREFIX}/{parent.id}/evaluate?deployed_only=false")
        assert single.status_code == 200
        assert_signal(single.json())
        calls = evaluate.call_count
        cached = await client.post(f"{PREFIX}/{parent.id}/evaluate?deployed_only=false")
        assert cached.status_code == 200
        assert_signal(cached.json())
        assert evaluate.call_count == calls, "single response must come from cache"
        cache.clear()
        body = {"kpi_ids": [str(parent.id)]}
        batch = await client.post(f"{PREFIX}/evaluate-batch?deployed_only=false", json=body)
        assert batch.status_code == 200
        assert_signal(batch.json()["results"][0])
        calls = evaluate.call_count
        cached_batch = await client.post(f"{PREFIX}/evaluate-batch?deployed_only=false", json=body)
        assert cached_batch.status_code == 200
        assert_signal(cached_batch.json()["results"][0])
        assert evaluate.call_count == calls, "batch children must come from cache"
        if failure_leg == "target":
            cache.clear()
            leaf = await client.post(f"{PREFIX}/{failed.id}/evaluate?deployed_only=false")
            assert leaf.status_code == 200
            assert leaf.json()["value"] == 100
            assert leaf.json()["target"] is None
            assert leaf.json()["evaluation_failed"]
            assert "budget" in leaf.json()["evaluation_failure_reason"]


def test_divisions_use_postgres_numeric_scale_after_coefficient_cancellation():
    # SQL and fallback round these quotients to PostgreSQL NUMERIC scale.
    import operator
    from src.kpi_numeric import arithmetic_budget, calculate, kpi_number
    for numerator, denominator in [("0.0000000001", "112589.9906842624"), ("3", "3377699720527872")]:
        with arithmetic_budget():
            quotient = calculate(operator.truediv, kpi_number(numerator), kpi_number(denominator))
            assert quotient == Decimal("0.00000000000000088817841970012523")
            assert calculate(operator.sub, calculate(operator.mul, quotient, 1125899906842624), 1) == Decimal("-0.00000000000000000263337329819648")


@pytest.mark.asyncio
async def test_division_condition_uses_postgres_scale_on_adhoc_single_and_batch(numeric_endpoint):
    # The rounded PostgreSQL quotient leaves a nonzero residual on every path.
    client, state, _ = numeric_endpoint
    expression = 'if_then_else(safe_div(kpi("A"),kpi("B"))*literal(1125899906842624)-literal(1),literal(100),literal(0))'
    conditional = _kpi(name="Conditional", expression=expression)
    a, b = _kpi(name="A", expression='literal(0.0000000001)'), _kpi(name="B", expression='literal(1125899906842624)')
    state["definitions"] = [conditional, a, b]
    state["literal_router"] = True
    with patch.object(kpis, "_resolve_referenced_kpi_values", _resolve_references):
        adhoc = await client.post(f"{PREFIX}/evaluate-adhoc", json={"expression": expression})
    single = await client.post(f"{PREFIX}/{conditional.id}/evaluate?deployed_only=false")
    batch = await client.post(f"{PREFIX}/evaluate-batch?deployed_only=false", json={"kpi_ids": [str(conditional.id)]})
    assert adhoc.status_code == single.status_code == batch.status_code == 200
    for item in [adhoc.json(), single.json(), batch.json()["results"][0]]:
        assert item["value"] == 100
        assert item["status_label"] is None or "failed" not in item["status_label"].lower()


@pytest.mark.asyncio
@pytest.mark.parametrize("expression", [
    'if_then_else(dimension("region") = "EMEA", kpi("A"), literal(0))',
    'coalesce("x", kpi("A"))',
    'kpi("A") + sum(measure("B"))',
])
async def test_fallback_reports_an_operand_it_cannot_read_instead_of_null(expression):
    """An operand the Python evaluator cannot read is an evaluation error.
    Read as NULL, it chose the else value or skipped to a fallback (Bug-18527)."""
    async def get_kpi(_name):
        return Decimal(10)

    result = await evaluate_kpi(
        EvaluationContext(kpi_id=uuid.uuid4(), kpi_name="K", expression=expression),
        MeasureValueProvider(get_kpi_value=get_kpi),
    )
    assert result.value is None and result.error
