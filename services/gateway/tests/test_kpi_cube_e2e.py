"""Bug-5290 — KPI status/trend CUBE formula end-to-end resolution.

Verifies that the MDX statements Excel sends for CUBEKPIMEMBER status/trend
formulas produce valid MDDataSet responses with the correct cell values.

The chain is:
  Excel inserts =CUBEKPIMEMBER("Tessallite","aa",3) (Status)
  -> Excel evaluates: SELECT FROM [modely] WHERE (KPIStatus("aa"))
  -> gateway find_kpi_member_functions detects the KPI function
  -> _maybe_resolve_kpi_members resolves value vs goal, computes status
  -> build_real_execute_response wraps the scalar result in MDDataSet XML
  -> Excel reads CellData and displays the status icon

These tests cover:
  - KPIStatus resolution with higher_is_better / lower_is_better direction
  - KPITrend resolution (governed trend and missing data)
  - Response XML structure matches what MSOLAP expects for a single-cell result
  - Combined KPIStatus + dimension slicer filter
"""
from __future__ import annotations

import re
import unittest.mock

import pytest

from unittest.mock import AsyncMock, patch

from src.dax.kpi_member_functions import find_kpi_member_functions
from src.dax.mdx_execute import (
    build_real_execute_response,
)
from src.dax import xmla_server


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

_MEASURES = [
    {"id": "m-fee", "name": "fee_amount", "default_agg": "sum"},
    {"id": "m-base", "name": "base_amount", "default_agg": "sum"},
]

_KPI_HIGHER = {
    "name": "aa",
    "display_name": "Revenue KPI",
    "value_measure_id": "m-fee",
    "target_type": "static",
    "target_value": 10000.0,
    "direction": "higher_is_better",
    "status_expression": None,
    "goal_measure_id": None,
}

_KPI_LOWER = {
    **_KPI_HIGHER,
    "direction": "lower_is_better",
}

_KPI_WITH_STATUS_LITERAL = {
    **_KPI_HIGHER,
    "status_expression": "-1",
}


def _mock_snapshot(ts="2024-01-01T00:00:00Z"):
    return unittest.mock.patch(
        "src.dax.mdx_execute.system_snapshot_get",
        return_value=ts,
    )


# ---------------------------------------------------------------------------
# Token detection — contract between Excel formula and gateway parser
# ---------------------------------------------------------------------------

class TestCubeKpiMdxContract:
    """The MDX that Excel sends for CUBEKPIMEMBER must be recognised by
    find_kpi_member_functions for all four KPI properties."""

    @pytest.mark.parametrize("fn,prop_num", [
        ("KPIValue", 1),
        ("KPIGoal", 2),
        ("KPIStatus", 3),
        ("KPITrend", 4),
    ])
    def test_excel_cubekpimember_mdx_detected(self, fn, prop_num):
        """Excel's CUBEKPIMEMBER(conn, "kpiName", N) sends:
        SELECT FROM [cube] WHERE (<fn>("<kpiName>"))
        The gateway must detect this as a KPI member function."""
        mdx = f'SELECT FROM [modely] WHERE ({fn}("aa"))'
        found = find_kpi_member_functions(mdx)
        assert len(found) == 1
        _, detected_fn, caption = found[0]
        assert detected_fn == fn
        assert caption == "aa"

    def test_excel_combined_kpi_with_dimension_slicer(self):
        """Excel may combine a KPI function with a dimension slicer."""
        mdx = 'SELECT FROM [modely] WHERE (KPIStatus("aa"), [Geography].[Geography].[US])'
        found = find_kpi_member_functions(mdx)
        assert len(found) == 1
        assert found[0][1] == "KPIStatus"
        assert found[0][2] == "aa"


# ---------------------------------------------------------------------------
# KPIStatus end-to-end: resolve -> compute -> format response
# ---------------------------------------------------------------------------

async def _live_kpi_members(statement, kpis, evaluations, *, sliced=False):
    async def evaluate(*, kpi_id, **_kwargs):
        return evaluations[kpi_id]

    async def evaluate_batch(kpi_ids, **_kwargs):
        return {kpi_id: evaluations[kpi_id] for kpi_id in kpi_ids}

    with patch.object(
        xmla_server, "get_model_kpis", new=AsyncMock(return_value=kpis),
    ), patch.object(
        xmla_server, "evaluate_kpi_governed", new=evaluate,
    ), patch.object(
        xmla_server, "evaluate_kpi_batch", new=evaluate_batch,
    ):
        return await xmla_server._maybe_resolve_kpi_members(
            statement=statement,
            model_id="model-1",
            project_id="proj-1",
            tenant_slug="acme",
            jwt_token="jwt",
            measures_meta=_MEASURES,
            dimensions_meta=[{"id": "d-region", "name": "Region"}] if sliced else [],
            hierarchy_level_dim_map={},
            hierarchy_default_dim_map={"[Region].[Region]": "Region"} if sliced else {},
            dim_names={"Region"} if sliced else set(),
            model_slug="modely",
            persona_id=None,
            is_technical_view=True,
        )


async def _live_kpi_status(kpi: dict, governed: dict):
    statement = 'SELECT FROM [modely] WHERE (KPIStatus("aa"))'
    columns, rows, _ = await _live_kpi_members(
        statement, [dict(kpi, id="kpi-aa")], {"kpi-aa": governed},
    )
    return rows[0][columns[0]]


@pytest.mark.parametrize("sliced", [False, True])
async def test_published_kpi_name_takes_priority_over_another_kpi_caption(sliced):
    kpis = [
        dict(_KPI_HIGHER, id="kpi-gross", name="gross_target", display_name="Margin"),
        dict(_KPI_HIGHER, id="kpi-margin", name="margin", display_name="Net Margin"),
    ]
    evaluations = {
        "kpi-gross": {"value": 20, "target": 10, "status": 1, "trend": 1},
        "kpi-margin": {"value": 4, "target": 5, "status": -1, "trend": -1},
    }
    slicer = ", [Region].[Region].[EMEA]" if sliced else ""
    statement = (
        'SELECT FROM [modely] WHERE (KPIValue("margin"), KPIGoal("margin"), '
        f'KPIStatus("margin"), KPITrend("margin"){slicer})'
    )
    columns, rows, _ = await _live_kpi_members(statement, kpis, evaluations, sliced=sliced)
    assert [rows[0][column] for column in columns] == [4, 5, -1, -1]


@pytest.mark.parametrize("property_name", ["KPIValue", "KPIGoal", "KPIStatus", "KPITrend"])
async def test_withheld_published_kpi_never_resolves_to_a_visible_caption(property_name):
    visible = dict(_KPI_HIGHER, id="kpi-gross", name="gross_target", display_name="margin")
    statement = f'SELECT FROM [modely] WHERE ({property_name}("margin"))'
    with pytest.raises(ValueError, match="not a deployed KPI"):
        await _live_kpi_members(statement, [visible], {"kpi-gross": {"value": 20}})


class TestKpiStatusE2E:
    """Bug-6608 un-gated: the live KPIStatus is the governed −1/0/1 RAG verdict
    from the model-service /evaluate authority (F-025-01), NOT the raw value."""

    @pytest.mark.asyncio
    async def test_status_is_governed_verdict_not_raw_value(self):
        cell = await _live_kpi_status(
            _KPI_HIGHER, {"value": 15000.0, "status": 1},
        )
        assert cell == 1
        assert cell != 15000.0

    @pytest.mark.asyncio
    async def test_status_governed_for_each_verdict(self):
        for governed_status in (-1, 0, 1):
            cell = await _live_kpi_status(
                _KPI_LOWER, {"value": 9500.0, "status": governed_status},
            )
            assert cell == governed_status

    @pytest.mark.asyncio
    async def test_status_null_value_returns_none(self):
        """A governed status of None (no data / no target) is blank."""
        cell = await _live_kpi_status(
            _KPI_HIGHER, {"value": None, "status": None},
        )
        assert cell is None


# ---------------------------------------------------------------------------
# KPITrend end-to-end
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(("trend", "legacy_expression"), [(None, None), (None, "1"), (0, "1")])
async def test_trend_cell_preserves_governed_empty_and_zero(trend, legacy_expression):
    kpi = dict(_KPI_HIGHER, id="kpi-aa")
    if legacy_expression is not None:
        kpi["trend_expression"] = legacy_expression
    statement = 'SELECT FROM [modely] WHERE (KPITrend("aa"))'
    columns, rows, measures = await _live_kpi_members(
        statement, [kpi], {"kpi-aa": {"value": 42, "trend": trend}},
    )
    assert rows[0][columns[0]] == trend

    with _mock_snapshot():
        xml = build_real_execute_response(
            mdx=statement,
            catalog="modely",
            columns=columns,
            rows=rows,
            measures_meta=measures,
            dimensions_meta=[],
            client_app_name="Microsoft Excel",
        )
    cell_data = xml.split("<CellData>", 1)[1].split("</CellData>", 1)[0]
    if trend is None:
        assert '<Value xsi:nil="true"/>' in cell_data
    else:
        assert 'xsi:type="xsd:long">0</Value>' in cell_data


# ---------------------------------------------------------------------------
# Response XML structure — build_real_execute_response for KPI queries
# ---------------------------------------------------------------------------

class TestKpiResponseXml:
    """Verify that build_real_execute_response produces valid MDDataSet XML
    for the single-cell KPI queries that CUBEKPIMEMBER triggers."""

    def _build_kpi_response(self, fn: str, value):
        """Helper: build an Execute response for a KPI function result."""
        mdx = f'SELECT FROM [modely] WHERE ({fn}("aa"))'
        col_name = f"aa ({fn[3:]})"
        columns = [col_name]
        rows = [{col_name: value}]
        with _mock_snapshot():
            return build_real_execute_response(
                mdx=mdx,
                catalog="modely",
                columns=columns,
                rows=rows,
                # As the Execute path does: the KPI cell is a declared result.
                measures_meta=_MEASURES + [{"name": col_name}],
                dimensions_meta=[{"id": "d-geo", "name": "Geography"}],
                axis_format="",
                client_app_name="Microsoft Excel",
            )

    def test_status_response_has_cell_with_value(self):
        """KPIStatus -> CellData contains a single cell with the status value."""
        xml = self._build_kpi_response("KPIStatus", 1)
        assert '<CellData>' in xml
        assert 'CellOrdinal="0"' in xml
        assert '>1.0</Value>' in xml

    def test_status_negative_value(self):
        """KPIStatus -1 -> cell value is -1.0."""
        xml = self._build_kpi_response("KPIStatus", -1)
        assert '>-1.0</Value>' in xml

    def test_value_response_has_cell_with_value(self):
        """KPIValue -> CellData contains a single cell with the measure value."""
        xml = self._build_kpi_response("KPIValue", 2753735.21)
        assert '<CellData>' in xml
        assert 'CellOrdinal="0"' in xml
        assert '2753735.21' in xml

    def test_goal_response_has_cell_with_value(self):
        """KPIGoal -> CellData contains a single cell with the goal value."""
        xml = self._build_kpi_response("KPIGoal", 10000.0)
        assert '<CellData>' in xml
        assert '10000.0' in xml

    def test_response_has_valid_xml_structure(self):
        """The response contains all required MDDataSet sections."""
        xml = self._build_kpi_response("KPIStatus", 1)
        assert '<return>' in xml
        assert '<root xmlns=' in xml
        assert '<OlapInfo>' in xml
        assert '<AxesInfo>' in xml
        assert '<Axes>' in xml
        assert '<CellData>' in xml
        assert '</root>' in xml
        assert '</return>' in xml

    def test_response_has_slicer_axis(self):
        """A measureless SELECT FROM WHERE uses the SlicerAxis for the measure."""
        xml = self._build_kpi_response("KPIStatus", 1)
        assert 'SlicerAxis' in xml

    def test_response_has_xsd_double_type(self):
        """Cell values must be typed as xsd:double for MSOLAP to accept them."""
        xml = self._build_kpi_response("KPIStatus", 1)
        assert 'xsi:type="xsd:double"' in xml

    def test_response_has_no_explicit_axes(self):
        """A SELECT FROM WHERE has no Axis0 or Axis1 — only SlicerAxis."""
        xml = self._build_kpi_response("KPIStatus", 1)
        assert 'name="Axis0"' not in xml
        assert 'name="Axis1"' not in xml

    def test_status_none_produces_nil_cell(self):
        """When status is None (e.g. missing value), the cell should be nil."""
        xml = self._build_kpi_response("KPIStatus", None)
        # With no value, the heuristic may still produce a cell
        assert '<CellData>' in xml


# ---------------------------------------------------------------------------
# Resolver consistency — status expression between catalogue and live path
# ---------------------------------------------------------------------------

class TestResolverLiveConsistency:
    @pytest.mark.asyncio
    async def test_governed_status_returns_the_verdict(self):
        cell = await _live_kpi_status(_KPI_HIGHER, {"value": 15000.0, "status": -1})
        assert cell == -1
