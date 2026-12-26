"""Native XMLA eligibility for model-service-filtered KPI definitions.

The model service owns persona visibility. Gateway callers pass its
persona-filtered KPI list here; native XMLA additionally needs an addressable
KPI_VALUE member, which its existing resolver determines.
"""
from __future__ import annotations

from typing import Any

from src.dax.kpi_member_functions import kpi_native, resolve_kpi_property_expr


def filter_kpis_for_native_xmla(
    kpis: list[dict[str, Any]],
    measures: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Keep only KPI rows with an executable native XMLA value member."""
    eligible: list[dict[str, Any]] = []
    for kpi in kpis:
        try:
            if not resolve_kpi_property_expr(kpi, "KPIValue", measures):
                continue
            if (
                kpi.get("target_type") == "measure"
                and not kpi_native(kpi).goal_governed
                and not resolve_kpi_property_expr(
                    kpi, "KPIGoal", measures,
                )
            ):
                continue
        except ValueError:
            continue
        eligible.append(kpi)

    return eligible
