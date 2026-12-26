"""Result-shape normalization for analytical contracts.

DESIGN RULE - DETERMINISTIC ONLY. DO NOT ADD TEXT OR SEMANTIC PROCESSING HERE.

The LLM handles meaning; this processor only acts on facts. Code in this file
may read: the plan's structured fields, field roles that come from model
metadata, the registry entry, and the executed result (row count, numeric
values). It must never interpret language: no regular expressions or keyword
lists over the user's question, no inferring meaning from column, measure or
dimension names, no synonyms ("best" vs "most" vs "highest"), no guessing what
the user "probably meant". If a decision needs understanding of the question,
it belongs in the planner prompt or the shape's planner/narration instructions,
and reaches this code only as a structured field.

Name- and wording-based heuristics were deliberately removed from the
deterministic path (commits 78613ad5a and 0f524b5ae). Do not reintroduce them.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from shared.result_members import ResultMembers, column_members, member_label_overrides

from src.planning.contracts import (
    DataQualityFinding,
    FieldRole,
    ShapeContract,
    ShapeLimits,
    ShapeNarrationFacts,
)
from src.planning.enums import AnalyticalShape, AxisRole
from src.planning.quality import complete_series, evaluate_shape_data_quality
from src.planning.result_rules import TABLE, binding_for_rule, select_result_rule, to_decimal
from src.planning.temporal import temporal_filter_range, temporal_part_sort_value
from src.planning.disclosure import presentation_rule


_PERIOD_HELPER_NOTES = frozenset({
    "year", "month_part", "month_name", "quarter_part", "week_part",
})


@dataclass
class ShapedResult:
    columns: list[str]
    rows: list[list[Any]]
    chart_type: str | None
    output_mode: Literal["kpi", "chart", "table", "chart_table"]
    shape: AnalyticalShape
    contract: ShapeContract
    quality_findings: list[DataQualityFinding]
    narration_facts: ShapeNarrationFacts
    notes: list[str] = field(default_factory=list)
    presentation_disclosures: list[str] = field(default_factory=list)
    chart_members: ResultMembers = field(default_factory=dict)

    def as_trace(self) -> dict[str, Any]:
        return {
            "columns": list(self.columns),
            "chart_type": self.chart_type,
            "output_mode": self.output_mode,
            "shape": self.shape.value,
            "shape_id": self.contract.shape_id,
            "narration_instructions": self.contract.narration_instructions,
            "contract": self.contract.as_trace(),
            "quality_findings": [finding.as_trace() for finding in self.quality_findings],
            "narration_facts": self.narration_facts.as_trace(),
            "notes": list(self.notes),
            "presentation_disclosures": list(self.presentation_disclosures),
            "row_sample": self.rows[:5],
        }


def normalize_result_shape(
    result_columns: list[str],
    result_rows: list[dict[str, Any]] | list[list[Any]],
    field_roles: list[FieldRole],
    contract: ShapeContract,
    limits: ShapeLimits,
    filter_where: list[dict[str, Any]] | None = None,
    plan: Any = None,
    locked_presentation: str | None = None,
    ranking_boundary: dict[str, Any] | None = None,
    chart_members: ResultMembers | None = None,
    decimal_columns: list[str] | None = None,
    truncated: bool = False,
    rows_available: int | None = None,
) -> ShapedResult:
    dict_rows = _dict_rows(result_columns, result_rows)
    working_contract = replace(
        contract,
        renderer_binding=dict(contract.renderer_binding),
        notes=list(contract.notes),
        data_quality_checks=list(contract.data_quality_checks),
    )
    chart_rows = _shape_rows(dict_rows, field_roles, working_contract)
    check_period_gaps = not filter_where and complete_series(
        plan, field_roles, ranking_boundary, truncated, rows_available, len(dict_rows),
    )
    bound_x = working_contract.renderer_binding.get("x")
    columns = _columns_for_rows(
        result_columns,
        chart_rows,
        field_roles,
        period_col=bound_x if isinstance(bound_x, str) and bound_x.startswith("period") else None,
        contract=working_contract,
    )
    shown_members = members_of_columns(chart_members, columns)
    quality = None
    if locked_presentation is None:
        ruled = _contract_with_result_rule(working_contract, dict_rows, columns, field_roles)
        if ruled is not None:
            ruled_quality = evaluate_shape_data_quality(
                check_period_gaps=check_period_gaps,
                contract=ruled, columns=columns, rows=chart_rows, limits=limits,
                roles=field_roles, chart_members=shown_members, decimal_columns=decimal_columns,
            )
            if not any(finding.severity == "block_chart" for finding in ruled_quality):
                working_contract, quality = ruled, ruled_quality
    if quality is None:
        quality = evaluate_shape_data_quality(
            check_period_gaps=check_period_gaps,
            contract=working_contract,
            columns=columns,
            rows=chart_rows,
            limits=limits,
            roles=field_roles, chart_members=shown_members, decimal_columns=decimal_columns,
        )
    notes = list(working_contract.notes)
    chart_type = working_contract.chart_preference
    if locked_presentation == "table" or locked_presentation == "none":
        chart_type = None
    elif locked_presentation:
        chart_type = locked_presentation
    if working_contract.table_required and locked_presentation is None:
        chart_type = None
    if any(finding.severity == "block_chart" for finding in quality):
        chart_type = None
        notes.append("chart_blocked_by_quality")

    output_mode = _output_mode(chart_type)
    facts = _narration_facts(
        shape=contract.shape,
        rows=dict_rows,
        columns=columns,
        contract=working_contract,
        quality_findings=quality,
        output_mode=output_mode,
        filter_where=filter_where,
        presented_rows=chart_rows,
        plan=plan,
        field_roles=field_roles,
        ranking_boundary=ranking_boundary,
        chart_members=chart_members,
    )
    return ShapedResult(
        columns=columns,
        rows=[[row.get(col) for col in columns] for row in chart_rows],
        chart_type=chart_type,
        output_mode=output_mode,
        shape=contract.shape,
        contract=working_contract,
        quality_findings=quality,
        narration_facts=facts,
        notes=notes,
        chart_members=shown_members,
        presentation_disclosures=list(getattr(working_contract, "_presentation_disclosures", [])),
    )


def _contract_with_result_rule(
    contract: ShapeContract,
    rows: list[dict[str, Any]],
    columns: list[str],
    roles: list[FieldRole],
) -> ShapeContract | None:
    """Contract with the first applicable result rule applied, else None."""
    if contract.shape == AnalyticalShape.UNSUPPORTED:
        return None
    rule = select_result_rule(contract.result_rules, rows, roles)
    if rule is None:
        return None
    chart = None if rule["chart"] == TABLE else rule["chart"]
    if chart == contract.chart_preference:
        return None
    checks = list(contract.data_quality_checks)
    if chart == "pie" and "pie_suitable" not in checks:
        checks.append("pie_suitable")
    # A pie replaces the axis binding (an h_bar binds x to the value column,
    # which the pie checks would read as the segment axis). Otherwise the
    # shape's binding is kept so the narration facts stay shape-driven.
    binding = binding_for_rule(chart or TABLE, roles, columns)
    if chart != "pie":
        binding = {**contract.renderer_binding, **binding}
    return replace(
        contract,
        chart_preference=chart,
        table_required=chart is None,
        renderer_binding=binding,
        data_quality_checks=checks,
        notes=[*contract.notes, f"result_rule={rule['when']}"],
    )


def _dict_rows(
    columns: list[str],
    rows: list[dict[str, Any]] | list[list[Any]],
) -> list[dict[str, Any]]:
    if not rows:
        return []
    first = rows[0]
    if isinstance(first, dict):
        return [dict(row) for row in rows if isinstance(row, dict)]
    out: list[dict[str, Any]] = []
    for row in rows:
        if isinstance(row, list):
            out.append({col: row[idx] if idx < len(row) else None for idx, col in enumerate(columns)})
    return out


def _pick_period_column_name(rows: list[dict[str, Any]]) -> str:
    """R3-05B: choose a column name that does not collide with existing data."""
    candidate = "period"
    existing = {key for row in rows for key in row}
    while candidate in existing:
        candidate = f"_synth_{candidate}"
    return candidate


def prepare_candidate_view(
    rows: list[dict[str, Any]],
    columns: list[str],
    roles: list[FieldRole],
    contract: ShapeContract,
) -> tuple[list[dict[str, Any]], list[str], ShapeContract]:
    """Build the proposed presentation view before quality / render (Bug-10114).

    Constructs the synthetic ``period`` axis when year+part metadata allows it,
    without mutating the original execution rows.
    """
    working = replace(
        contract,
        renderer_binding=dict(contract.renderer_binding),
        notes=list(contract.notes),
        data_quality_checks=list(contract.data_quality_checks),
    )
    prepared_rows = _shape_rows(rows, roles, working)
    prepared_columns = _columns_for_rows(
        columns,
        prepared_rows,
        roles,
        period_col=working.renderer_binding.get("x")
        if working.renderer_binding.get("x", "").startswith("period")
        else None,
        contract=working,
    )
    return prepared_rows, prepared_columns, working


def members_of_columns(members: ResultMembers | None, columns: list[str]) -> ResultMembers:
    return {column: entries for column, entries in (members or {}).items() if column in columns}


def _shape_rows(
    rows: list[dict[str, Any]],
    roles: list[FieldRole],
    contract: ShapeContract,
) -> list[dict[str, Any]]:
    """Add the one time label a chart needs for year and part; keep the query's row order."""
    shaped = [dict(row) for row in rows]
    year_col = _role_name_with_note(roles, "year")
    part_col, part_kind = _first_cyclic_part(roles)
    part_role = _role_by_name(roles, part_col)
    same_date = part_role is not None and "part_source_confirmed" in part_role.notes
    # R2-06: track the columns consumed to build the synthetic period so
    # _columns_for_rows only hides THOSE helpers, not every temporal field.
    contract._period_synthesized = False
    contract._period_source_cols: set[str] = set()
    contract._period_col_name: str = "period"
    contract._presentation_disclosures: list[str] = []
    full_period_keys = [
        role.name for role in roles
        if role.role == AxisRole.TEMPORAL and "declared_full_period_key" in role.notes
    ]
    if contract.renderer_binding.get("x") == "period" and len(full_period_keys) == 1:
        # The returned key already contains the full period. An additional
        # year projection must not make it a cyclic part or invent another key.
        contract.renderer_binding["x"] = full_period_keys[0]
    elif year_col and part_col and same_date:
        period_col = _pick_period_column_name(shaped)
        # A fiscal label is not a calendar year. Keep both source columns
        # for the entire result if even one row cannot be combined losslessly.
        years = (str(row[year_col]) for row in shaped if row.get(year_col) is not None)
        if any(not (year.isascii() and year.isdigit() and len(year) <= 4) for year in years):
            return shaped
        for row in shaped:
            year = row.get(year_col)
            part_sort = temporal_part_sort_value(row.get(part_col), part=part_kind)
            if year is not None and part_sort is not None:
                row[period_col] = _period_key(int(year), part_kind, part_sort)
            else:
                row[period_col] = None
        if any(row.get(period_col) is not None for row in shaped):
            contract._presentation_disclosures.append(
                presentation_rule([year_col, part_col], f"Year/{part_kind.title()}")
            )
            contract.renderer_binding["x"] = period_col
            contract._period_synthesized = True
            contract._period_source_cols = {year_col, part_col}
            contract._period_col_name = period_col
    return shaped


def _first_cyclic_part(roles: list[FieldRole]) -> tuple[str | None, str]:
    for part in ("month_part", "month_name", "quarter_part", "week_part"):
        name = _role_name_with_note(roles, part)
        if name:
            return name, part.replace("_part", "").replace("_name", "")
    return None, "month"


def _period_key(year: int, part_kind: str, part_sort: int) -> str:
    if part_kind == "quarter":
        return f"{year:04d}-Q{part_sort}"
    if part_kind == "week":
        return f"{year:04d}-W{part_sort:02d}"
    return f"{year:04d}-{part_sort:02d}"


def _columns_for_rows(
    original_columns: list[str],
    rows: list[dict[str, Any]],
    roles: list[FieldRole],
    *,
    period_col: str | None = None,
    contract: Any = None,
) -> list[str]:
    columns = list(original_columns)
    # R3-05A: discover columns from ALL rows, not just rows[0], so a null
    # calendar row that sorts first doesn't erase a generated period column.
    period_col = getattr(contract, "_period_col_name", "period") if contract else "period"
    all_keys: set[str] = set()
    for row in rows:
        all_keys.update(row.keys())
    if period_col in all_keys and period_col not in columns:
        columns = [period_col, *columns]
    for key in all_keys:
        if key not in columns:
            columns.append(key)
    # R2-06: only drop period helpers when _shape_rows actually synthesized
    # the period column. A source field named "period" must not trigger cleanup.
    synthesized = getattr(contract, "_period_synthesized", False) if contract else False
    source_cols = getattr(contract, "_period_source_cols", set()) if contract else set()
    if synthesized and source_cols:
        columns = [c for c in columns if c not in source_cols]
    return columns


def _drop_period_helper_columns(
    columns: list[str],
    roles: list[FieldRole],
    consumed: set[str] | None = None,
) -> list[str]:
    # R2-06: when the exact consumed source columns are known, only drop
    # those. Otherwise fall back to the role-based heuristic.
    if consumed:
        return [column for column in columns if column not in consumed]
    helpers = {
        role.name
        for role in roles
        if any(note in _PERIOD_HELPER_NOTES for note in role.notes)
    }
    if not helpers:
        return columns
    return [column for column in columns if column not in helpers]


def _numeric_column(rows: list[dict[str, Any]], columns: list[str]) -> str | None:
    for column in columns:
        if any(to_decimal(row.get(column)) is not None for row in rows):
            return column
    return None




def _output_mode(chart_type: str | None) -> Literal["kpi", "chart", "table", "chart_table"]:
    # A result rule can select the value banner for any shape.
    if chart_type == "kpi":
        return "kpi"
    if chart_type:
        return "chart_table"
    return "table"


def _narration_facts(
    *,
    shape: AnalyticalShape,
    rows: list[dict[str, Any]],
    columns: list[str],
    contract: ShapeContract,
    quality_findings: list[DataQualityFinding],
    output_mode: str,
    filter_where: list[dict[str, Any]] | None = None,
    presented_rows: list[dict[str, Any]] | None = None,
    plan: Any = None,
    field_roles: list[FieldRole] | None = None,
    ranking_boundary: dict[str, Any] | None = None,
    chart_members: ResultMembers | None = None,
) -> ShapeNarrationFacts:
    binding = contract.renderer_binding
    horizontal_bar = contract.chart_preference == "h_bar"
    x_col = binding.get("y" if horizontal_bar else "x") or binding.get("temporal")
    x_role = _role_by_name(field_roles or [], x_col) if x_col else None
    synthetic_axis = getattr(contract, "_period_synthesized", False) and x_col == contract._period_col_name
    is_temporal = synthetic_axis or (x_role is not None and x_role.role == AxisRole.TEMPORAL)
    period_col = x_col if is_temporal else None
    series_col = binding.get("series")
    value_col = (
        binding.get("x" if horizontal_bar else "y")
        or binding.get("value")
        or _first_numeric_column(rows, columns)
    )
    if value_col and not _column_has_numeric_values(rows, value_col):
        value_col = _first_numeric_column(rows, columns)
    facts = ShapeNarrationFacts(
        shape=shape,
        row_count=len(rows),
        output_mode=output_mode,
        value_label=value_col,
        value=rows[0].get(value_col) if value_col and len(rows) == 1 else None,
        chart_notes=[finding.message for finding in quality_findings],
        data_quality_findings=[finding.as_trace() for finding in quality_findings],
        unsupported_notes=list(contract.notes),
        separate_series=bool(series_col),
    )
    if period_col and rows:
        period_rows = presented_rows if synthetic_axis and presented_rows is not None else rows
        values = [row[period_col] for row in period_rows if row.get(period_col) is not None]
        if values:
            facts.date_range[period_col] = _ordered_bounds(values)
            source = x_role.temporal_source if x_role else None
            if synthetic_axis:
                sources = {
                    role.temporal_source for role in field_roles or []
                    if role.name in contract._period_source_cols
                }
                source = next(iter(sources)) if len(sources) == 1 else None
            filtered_range = temporal_filter_range(source, filter_where, plan)
            if filtered_range is not None:
                # A grouped temporal label (for example, 2026-01-01 for a
                # year bucket) is a key, not the source period's coverage.
                # Use the validated source filter when it is explicitly
                # related to that derived axis.
                facts.date_range[period_col] = filtered_range
    if series_col and rows:
        coverage_by_series: dict[str, dict[str, Any]] = {}
        extrema_by_series: dict[str, tuple[Decimal, Decimal]] = {}
        members = column_members(series_col, [row.get(series_col) for row in rows], chart_members)
        for row, (series_key, _) in zip(rows, members):
            bucket = coverage_by_series.setdefault(series_key, {"row_count": 0})
            bucket["row_count"] += 1
            period = row.get(period_col) if period_col else None
            if period is not None:
                bucket.setdefault("first_period", period)
                bucket["last_period"] = period
            cell = row.get(value_col) if value_col else None
            parsed = to_decimal(cell)
            if parsed is not None and parsed.is_finite():
                min_number, max_number = extrema_by_series.get(series_key, (parsed, parsed))
                if "min_value" not in bucket or parsed < min_number:
                    min_number = parsed
                    bucket["min_value"] = cell
                    if period_col:
                        bucket["min_period"] = period
                if "max_value" not in bucket or parsed > max_number:
                    max_number = parsed
                    bucket["max_value"] = cell
                    if period_col:
                        bucket["max_period"] = period
                extrema_by_series[series_key] = min_number, max_number
        facts.series_coverage = {label: coverage_by_series[key] for key, label in dict(members).items()}
    overrides = member_label_overrides(rows, chart_members or {})
    labelled_rows = [{**row, **label} for row, label in zip(rows, overrides)] if overrides else rows
    if value_col and rows:
        numeric = [
            (row, parsed)
            for row in labelled_rows
            if (parsed := to_decimal(row.get(value_col))) is not None and parsed.is_finite()
        ]
        if numeric:
            low = min(numeric, key=lambda item: item[1])
            high = max(numeric, key=lambda item: item[1])
            facts.extrema[value_col] = {
                "min": low[0][value_col],
                "max": high[0][value_col],
                "min_row": low[0],
                "max_row": high[0],
            }
            if period_col:
                facts.extrema[value_col]["min_period"] = low[0].get(period_col)
                facts.extrema[value_col]["max_period"] = high[0].get(period_col)
    if rows and value_col and x_col:
        null_count = sum(1 for row in rows if row.get(value_col) is None)
        if null_count:
            facts.gaps.append({"code": "null_value_cells", "column": value_col, "count": null_count})
    ranking = _ranking_from_plan(plan, labelled_rows, value_col, ranking_boundary)
    if ranking is not None:
        facts.ranking = ranking
    if shape in {AnalyticalShape.BREAKDOWN, AnalyticalShape.DISTRIBUTION, AnalyticalShape.GROUPED_COMPARISON}:
        category_col = x_col or binding.get("segment") or _first_non_numeric_column(rows, columns)
        if rows and category_col:
            category_count = _distinct_member_count(rows, category_col, chart_members)
            facts.breakdown = _breakdown_facts(labelled_rows, category_col, value_col, category_count)
    if shape == AnalyticalShape.STACKED_COMPOSITION:
        facts.composition = _composition_facts(rows, value_col)
    if shape == AnalyticalShape.MATRIX:
        facts.matrix = _matrix_facts(rows, columns, contract, output_mode, chart_members)
    if output_mode == "table":
        facts.table = {
            "row_count": len(rows),
            "shown_row_count": len(rows),
            "table_only_reason": "chart_not_selected" if contract.chart_preference is None else "chart_rejected_or_disabled",
        }
    if any(finding.code == "missing_monthly_periods" for finding in quality_findings):
        facts.gaps.append({"code": "missing_monthly_periods"})
    return facts


def _ranking_from_plan(
    plan: Any,
    rows: list[dict[str, Any]],
    value_col: str | None,
    ranking_boundary: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if plan is None or not rows:
        return None
    sort = getattr(plan, "sort", None) or []
    explicit = bool(getattr(plan, "limit_explicit", False))
    if not sort and not explicit:
        return None
    first = sort[0] if isinstance(sort, list) and sort and isinstance(sort[0], dict) else {}
    limit = getattr(plan, "limit", None) if explicit else None
    boundary = ranking_boundary or {}
    tie_at_boundary = boundary.get("tie_at_boundary") is True
    return {
        "sort_metric": first.get("name") or first.get("field") or value_col,
        "direction": first.get("dir") or first.get("direction"),
        "limit": limit,
        "limit_explicit": explicit,
        "top_boundary": rows[0],
        "bottom_boundary": rows[-1],
        "row_count": len(rows),
        "tie_at_boundary": tie_at_boundary,
        "tie_disclosed": tie_at_boundary,
        "tied_winner_count": boundary.get("boundary_tie_count") if tie_at_boundary else None,
        **boundary,
    }


def grouped_temporal_filter_ranges(
    roles: list[FieldRole], rows: list[dict[str, Any]], plan: Any,
) -> dict[str, tuple[Any, Any]]:
    """Expose proven source coverage before the narrator chooses a chart axis."""
    return {
        role.name: bounds for role in roles
        if role.temporal_source is not None
        and any(row.get(role.name) is not None for row in rows)
        and (bounds := temporal_filter_range(role.temporal_source, plan.where, plan)) is not None
    }


def _ordered_bounds(values: list[Any]) -> tuple[Any, Any]:
    numeric: list[tuple[Decimal, Any]] = []
    for value in values:
        if isinstance(value, bool):
            break
        try:
            numeric.append((Decimal(str(value)), value))
        except (InvalidOperation, ValueError):
            break
    else:
        if numeric:
            return (
                min(numeric, key=lambda item: item[0])[1],
                max(numeric, key=lambda item: item[0])[1],
            )
    return min(values), max(values)


def _first_numeric_column(rows: list[dict[str, Any]], columns: list[str]) -> str | None:
    return _numeric_column(rows, columns) or (columns[-1] if columns else None)


def _column_has_numeric_values(rows: list[dict[str, Any]], column: str) -> bool:
    return any(to_decimal(row.get(column)) is not None for row in rows)


def _first_non_numeric_column(rows: list[dict[str, Any]], columns: list[str]) -> str | None:
    for column in columns:
        if any(row.get(column) is not None and not isinstance(row.get(column), (int, float, bool)) for row in rows):
            return column
    return columns[0] if columns else None


def _distinct_member_count(
    rows: list[dict[str, Any]], column: str | None, chart_members: ResultMembers | None,
) -> int:
    if column is None:
        return 0
    members = column_members(column, [row.get(column) for row in rows], chart_members)
    return len({key for key, _ in members})


def _breakdown_facts(
    rows: list[dict[str, Any]],
    category_col: str,
    value_col: str | None,
    category_count: int,
) -> dict[str, Any]:
    facts: dict[str, Any] = {
        "category_field": category_col,
        "category_count": category_count,
        "omitted_rows": 0,
    }
    if value_col:
        numeric = [
            (row, parsed)
            for row in rows
            if (parsed := to_decimal(row.get(value_col))) is not None and parsed.is_finite()
        ]
        if numeric:
            largest = max(numeric, key=lambda item: item[1])
            smallest = min(numeric, key=lambda item: item[1])
            facts["largest_category"] = {"category": largest[0].get(category_col), "value": largest[0][value_col]}
            facts["smallest_category"] = {"category": smallest[0].get(category_col), "value": smallest[0][value_col]}
    return facts


def _composition_facts(rows: list[dict[str, Any]], value_col: str | None) -> dict[str, Any] | None:
    if not rows or not value_col:
        return None
    values = [
        (row[value_col], parsed)
        for row in rows
        if (parsed := to_decimal(row.get(value_col))) is not None and parsed.is_finite()
    ]
    if not values:
        return {"all_parts_positive": False}
    return {
        "largest_part": max(values, key=lambda item: item[1])[0],
        "all_parts_positive": all(value > 0 for _, value in values),
        "pie_rejection_reason": "non_positive_value" if any(value <= 0 for _, value in values) else None,
    }


def _matrix_facts(
    rows: list[dict[str, Any]],
    columns: list[str],
    contract: ShapeContract,
    output_mode: str,
    chart_members: ResultMembers | None,
) -> dict[str, Any]:
    row_axis = contract.renderer_binding.get("x") or (columns[0] if columns else None)
    col_axis = contract.renderer_binding.get("series") or (columns[1] if len(columns) > 1 else None)
    visual_mode = contract.chart_preference or "table_only"
    facts = {
        "row_axis": row_axis,
        "column_axis": col_axis,
        "primary_axis": row_axis,
        "secondary_axis": col_axis,
        "row_axis_count": _distinct_member_count(rows, row_axis, chart_members),
        "column_axis_count": _distinct_member_count(rows, col_axis, chart_members),
        "populated_cell_count": len(rows),
        "visual_mode": visual_mode,
    }
    if output_mode == "table":
        facts["table_only_note"] = "matrix rendered as table"
    return facts


def _role_name_with_note(roles: list[FieldRole], note: str) -> str | None:
    for role in roles:
        if role.role == AxisRole.TEMPORAL and note in role.notes:
            return role.name
    return None


def _role_by_name(roles: list[FieldRole], name: str | None) -> FieldRole | None:
    if not name:
        return None
    for role in roles:
        if role.name == name:
            return role
    return None
