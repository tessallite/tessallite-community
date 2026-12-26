"""Shared Stage C result finishing (Bug-10107).

Builds fixtures and presentation offers from a canonical tabular result.
Callers supply rows/roles; the finisher does not care whether the rows came
from a single query, a compound expression, or a recipe.

Specialised-tool exemptions (documented, not accidental):
- ``suggest_aggregate`` — action acknowledgement, not analytical presentation.
- ``evaluate_kpi`` — specialised KPI value/goal/status surface; not on C2–C12 yet.
- ``preview_named_set`` — specialised list/table preview; not on C2–C12 yet.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from shared.result_members import ResultMembers

from src.planning.contracts import FieldRole, ShapeLimits
from src.planning.fixtures import ResultFixtures, build_result_fixtures
from src.planning.matcher import ShapeRegistryEntry
from src.planning.presentation import (
    FIXTURES_FAILED,
    NARRATION_DUMP,
    PresentationPlan,
    plan_presentation,
)

logger = logging.getLogger(__name__)


@dataclass
class FinishingPrep:
    dict_rows: list[dict[str, Any]]
    fixtures: ResultFixtures | None
    fixtures_payload: dict[str, Any] | None
    presentation_plan: PresentationPlan | None
    eligible_payload: list[dict[str, Any]] | None
    fixed_presentation_payload: dict[str, Any] | None
    dump: bool
    dump_cause: str | None


def rows_as_dicts(
    columns: list[str],
    rows: list[Any],
) -> list[dict[str, Any]]:
    if not rows:
        return []
    if isinstance(rows[0], dict):
        return [dict(row) for row in rows if isinstance(row, dict)]
    out: list[dict[str, Any]] = []
    for row in rows:
        if isinstance(row, list):
            out.append({
                col: row[idx] if idx < len(row) else None
                for idx, col in enumerate(columns)
            })
    return out


def prepare_result_finishing(
    *,
    columns: list[str],
    rows: list[Any],
    roles: list[FieldRole],
    plan: Any = None,
    truncated: bool = False,
    rows_available: int | None = None,
    rows_sent_to_narrator: int | None = None,
    chart_setting: str | None = None,
    measure_formats: dict[str, str | None] | None = None,
    ranking_boundary: dict[str, Any] | None = None,
    chart_members: ResultMembers | None = None,
    decimal_columns: list[str] | None = None,
    registry: list[ShapeRegistryEntry],
    limits: ShapeLimits,
) -> FinishingPrep:
    """C2–C7: fixtures + eligible / fixed presentation (no narration yet)."""
    dict_rows = rows_as_dicts(columns, rows)
    dump = False
    dump_cause: str | None = None
    fixtures: ResultFixtures | None = None
    fixtures_payload: dict[str, Any] | None = None
    presentation_plan: PresentationPlan | None = None
    eligible_payload: list[dict[str, Any]] | None = None
    fixed_presentation_payload: dict[str, Any] | None = None

    if not columns or rows is None:
        return FinishingPrep(
            dict_rows=dict_rows,
            fixtures=None,
            fixtures_payload=None,
            presentation_plan=None,
            eligible_payload=None,
            fixed_presentation_payload=None,
            dump=False,
            dump_cause=None,
        )

    try:
        fixtures = build_result_fixtures(
            rows=dict_rows,
            roles=roles,
            plan=plan,
            truncated=bool(truncated),
            rows_available=rows_available if rows_available is not None else len(dict_rows),
            rows_sent_to_narrator=rows_sent_to_narrator,
            chart_setting=chart_setting,
            measure_formats=measure_formats,
            ranking_boundary=ranking_boundary,
            chart_members=chart_members,
        )
    except Exception:
        logger.exception("Fixtures builder failed; using narration dump")
        dump = True
        dump_cause = FIXTURES_FAILED
        fixtures = None

    if not dump:
        presentation_plan = plan_presentation(
            rows=dict_rows,
            columns=columns,
            roles=roles,
            registry=registry,
            limits=limits,
            chart_setting=chart_setting,
            chart_members=chart_members,
            decimal_columns=decimal_columns,
        )
        if presentation_plan.dump:
            dump = True
            dump_cause = presentation_plan.dump_cause or NARRATION_DUMP
        else:
            eligible_payload = presentation_plan.as_payload()
            if presentation_plan.fixed_presentation is not None:
                fixed_presentation_payload = {
                    "presentation": presentation_plan.fixed_presentation,
                    "reason": presentation_plan.fixed_reason,
                    "shape_id": presentation_plan.fixed_shape_id,
                }
            if fixtures is not None:
                fixtures.eligible_shapes = eligible_payload or []
                fixtures.chart_setting = chart_setting

    # Round-3 P2: fixtures evidence is independent of presentation eligibility.
    # C12 dump may still render a plain table while narrator/judge keep facts.
    if fixtures is not None:
        fixtures_payload = fixtures.as_payload()

    return FinishingPrep(
        dict_rows=dict_rows,
        fixtures=fixtures,
        fixtures_payload=fixtures_payload,
        presentation_plan=presentation_plan,
        eligible_payload=eligible_payload,
        fixed_presentation_payload=fixed_presentation_payload,
        dump=dump,
        dump_cause=dump_cause,
    )
