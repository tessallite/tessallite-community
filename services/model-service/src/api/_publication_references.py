"""Check stored KPI references against the dependency graph before publication."""
from __future__ import annotations

from typing import Any

from shared.semantic.kpi_dependency import build_graph, detect_cycles
from shared.semantic.kpi_targets import saved_target_expression
from src.api.kpi_crud_helpers import _kpi_definition_references


def _rows(snapshot: dict[str, Any], family: str) -> list[dict[str, Any]]:
    rows = snapshot.get(family)
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def kpi_reference_problems(snapshot: dict[str, Any]) -> list[str]:
    """KPI references to a KPI this version does not hold, and reference cycles."""
    rows = [row for row in _rows(snapshot, "kpis") if isinstance(row.get("name"), str)]
    kpis = [
        {
            "id": row.get("id"),
            "name": row.get("name"),
            "expression": row.get("expression"),
            "target_expression": saved_target_expression(
                row.get("target_type"), row.get("target_expression"),
            ),
            "parent_kpi_id": row.get("parent_kpi_id"),
        }
        for row in rows
    ]
    if not kpis:
        return []
    graph = build_graph(kpis)
    problems = [
        f"KPI '{row['name']}' refers to KPI '{reference}', which this version does not contain"
        for row in rows
        for reference in sorted(_kpi_definition_references(row))
        if reference not in graph
    ]
    problems.extend(
        f"KPI references form a cycle ({cycle.message})" for cycle in detect_cycles(graph)
    )
    return problems
