"""Bug-12486–12489: exact targets, literals, arithmetic and status decisions."""
from decimal import Decimal, localcontext
import json
import uuid

import pytest

from shared.db.models import KPI
from shared.model_snapshot.serialiser import _row_to_dict
from shared.schemas.domains.governance_advanced import KPICreate, KPIResponse, KPIUpdate
from shared.semantic.kpi_expression import parse_kpi_expression, validate_expression
from src.api.kpi_crud_helpers import _kpi_snapshot_dict
from src.kpi_compiler import compile_expression
from src.kpi_business_builder import compile_business_definition
from src.kpi_evaluator import MeasureValueProvider, _resolve_expression_value
from src.kpi_threshold import evaluate_threshold
from .conftest import NOW

pytestmark = pytest.mark.unit

EXACT_VALUES = ["9007199254740993", "9007199254740993.125", "0.12345678901234567890123456789"]


@pytest.mark.parametrize("text", EXACT_VALUES)
def test_bug12486_definition_and_both_version_contracts(text):
    create = KPICreate(name="Exact", target_type="static", target_value=text)
    update = KPIUpdate(target_value=text)
    assert create.target_value == update.target_value == Decimal(text)
    row = KPI(**create.model_dump(exclude_none=True), id=uuid.uuid4(), model_id=uuid.uuid4(),
              created_at=NOW, updated_at=NOW)
    row.display_name = row.description = row.display_folder = None
    row.certification_status = "draft"
    for snapshot in (_kpi_snapshot_dict(row), _row_to_dict(row)):
        wire = json.loads(json.dumps(snapshot))
        assert Decimal(str(wire["target_value"])) == Decimal(text)
    response = KPIResponse.model_validate(row)
    assert response.target_value == Decimal(text)
    assert Decimal(str(json.loads(response.model_dump_json())["target_value"])) == Decimal(text)


@pytest.mark.parametrize("token", EXACT_VALUES + ["42", "0.1"])
@pytest.mark.asyncio
async def test_bug12489_literals_reach_compiler_fallback_and_validation_exactly(token):
    expression = f"literal({token})"
    ast = parse_kpi_expression(expression)
    assert ast.args[0].value == Decimal(token)
    assert Decimal(compile_expression(expression).select_expr) == Decimal(token)
    assert await _resolve_expression_value(expression, MeasureValueProvider()) == Decimal(token)
    tree = json.loads(json.dumps(validate_expression(expression).to_dict()))["expression_tree"]
    assert Decimal(str(tree["args"][0]["value"])) == Decimal(token)


@pytest.mark.parametrize("direction,expected", [
    ("higher_is_better", 1), ("lower_is_better", -1), ("closer_is_better", 1),
])
def test_bug12487_absolute_variance_does_not_erase_one(direction, expected):
    bands = [
        {"label": "Below", "color": "#D32F2F", "status": -1, "min": None, "max": 0.5},
        {"label": "Above", "color": "#388E3C", "status": 1, "min": 0.5, "max": None},
    ]
    result = evaluate_threshold(Decimal("9007199254740993"), Decimal("9007199254740992"),
                                direction=direction, evaluation_type="absolute_variance", bands=bands)
    assert result.ratio == expected
    assert result.status == (1 if expected > 0 else -1)


@pytest.mark.parametrize("mode,value,target,boundary,position", [
    ("absolute_value", "9007199254740993", None, 9007199254740993, "9007199254740993"),
    ("percentage_of_target", "9007199254740992", "9007199254740993", 1, None),
    ("percentage_of_target", "1234567890123456789012345678", "1234567890123456789012345679", 1, None),
    ("percentage_variance", "9007199254740993", "9007199254740992", 0, None),
])
def test_bug12487_exact_band_boundaries(mode, value, target, boundary, position):
    result = evaluate_threshold(Decimal(value), Decimal(target) if target else None,
        evaluation_type=mode, bands=[
            {"label": "Below", "color": "#D32F2F", "status": -1, "min": None, "max": boundary},
            {"label": "At or above", "color": "#388E3C", "status": 1, "min": boundary, "max": None},
        ])
    assert result.status == (-1 if mode == "percentage_of_target" else 1)
    if position:
        assert result.ratio == Decimal(position)


@pytest.mark.asyncio
@pytest.mark.parametrize("expression,expected", [
    ('kpi("Exact") + 1', "1234567890123456789012345679.123456789"),
    ('kpi("Exact") - 1', "1234567890123456789012345677.123456789"),
    ('kpi("Exact") * 2', "2469135780246913578024691356.246913578"),
    ('-kpi("Exact")', "-1234567890123456789012345678.123456789"),
    ('abs(-kpi("Exact"))', "1234567890123456789012345678.123456789"),
    ('safe_div(kpi("Exact"), 1)', "1234567890123456789012345678.123456789"),
    ('div(kpi("Exact"), 1, 0)', "1234567890123456789012345678.123456789"),
    ('round(kpi("Exact"), 8)', "1234567890123456789012345678.12345679"),
])
async def test_bug12488_cross_kpi_fallback_ignores_ambient_precision(expression, expected):
    async def get_kpi(_name):
        return Decimal("1234567890123456789012345678.123456789")
    with localcontext() as context:
        context.prec = 6
        result = await _resolve_expression_value(expression, MeasureValueProvider(get_kpi_value=get_kpi))
        assert result == Decimal(expected)
        assert context.prec == 6


@pytest.mark.parametrize("target", EXACT_VALUES)
def test_bug12486_business_builder_retains_exact_target(target):
    compiled = compile_business_definition(
        {"formula": {"type": "single_measure", "measure_id": "m"}, "target": {"type": "static", "value": target}},
        {"m": "Revenue"}, {},
    )
    assert compiled.target_value == Decimal(target)


def test_bug12487_default_variance_bands_keep_numeric_display_coordinates():
    result = evaluate_threshold(Decimal("99"), Decimal("100"), evaluation_type="absolute_variance")
    assert result.status == 0
    assert result.bands_used[0].max == -20
    for band in result.bands_used:
        assert band.min is None or isinstance(band.min, (int, float))
        assert band.max is None or isinstance(band.max, (int, float))


@pytest.mark.parametrize("value,expected_index", [
    ("1234567890123456789012345678", 1),
    ("1234567890123456789012345679", 2),
    ("1234567890123456789012345680", 2),
])
def test_boundary_adjacent_display_keeps_exact_matched_band(value, expected_index):
    """Bug-12595: both the badge and its numeric plotting interval agree."""
    from src.kpi_threshold import _match_band
    result = evaluate_threshold(Decimal(value), Decimal("1234567890123456789012345679"))
    assert result.band_index == expected_index
    assert _match_band(float(result.ratio), result.bands_used) == expected_index


def test_narrow_exact_bands_keep_distinct_display_intervals():
    """Bug-12595: adjacent exact bands can collapse into the same float."""
    from src.kpi_threshold import _match_band, validate_bands
    bands = [
        {"label": "Below", "color": "#D32F2F", "min": None, "max": "9007199254740993.1"},
        {"label": "Inside", "color": "#F57C00", "min": "9007199254740993.1", "max": "9007199254740993.2"},
        {"label": "Above", "color": "#388E3C", "min": "9007199254740993.2", "max": None},
    ]
    assert validate_bands(bands) == []
    result = evaluate_threshold(Decimal("9007199254740993.15"), None, evaluation_type="absolute_value", bands=bands)
    assert result.band_index == 1
    assert _match_band(float(result.ratio), result.bands_used) == 1
    low, middle, _ = result.bands_used
    assert Decimal(low.max_text) == Decimal("9007199254740993.1")
    assert Decimal(middle.max_text) == Decimal("9007199254740993.2")
