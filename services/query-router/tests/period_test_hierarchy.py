"""A date hierarchy for tests whose model had only a date field.

A time comparison's periods are members of a hierarchy level built on the
measure's date (Bug-11016). A fixture that used to give a year, quarter, month
or week kind nothing but a date now states the hierarchy a model would have:
level fields written as formulas of the date, each level declaring its unit.

``calendar_hierarchy`` returns the hierarchy rows, the level dimensions and the
user-defined attributes behind them. Two hierarchies are returned because
weeks do not nest in months: ``<name>`` (year, quarter, month) and
``<name> weeks`` (week-numbering year, week).
"""
from __future__ import annotations

from types import SimpleNamespace

_LEVELS = {
    "": [("year", "year", "EXTRACT(YEAR FROM {c})"),
         ("quarter", "quarter", "EXTRACT(QUARTER FROM {c})"),
         ("month", "month", "EXTRACT(MONTH FROM {c})")],
    " weeks": [("week_year", "year", "EXTRACT(ISOYEAR FROM {c})"),
               ("week", "week", "EXTRACT(WEEK FROM {c})")],
}


def calendar_hierarchy(date_column_id, table_id, column_name, *, name="period", model_id=None,
                       source_kind="physical_column", weeks=True, units=None):
    rows, dimensions, udas = [], [], {}
    for suffix, levels in _LEVELS.items():
        if suffix and not weeks:
            continue
        if units is not None:
            levels = [level for level in levels if level[1] in units]
            if not levels or suffix and "week" not in units:
                continue
        hierarchy_id = f"h-{name}{suffix}".replace(" ", "-")
        level_rows = []
        for ordinal, (part, unit, formula) in enumerate(levels):
            uda_id = f"u-{name}-{part}"
            field = f"{name}_{part}"
            udas[uda_id] = SimpleNamespace(
                id=uda_id, model_id=model_id, table_id=table_id, name=field,
                expression=formula.format(c=column_name), output_data_type="integer",
                validated=True, validation_error=None,
            )
            dimensions.append(SimpleNamespace(
                id=f"d-{field}", model_id=model_id, name=field, display_name=field,
                source_column_id=None, user_defined_attribute_id=uda_id,
                is_time_dim=True, time_grain=None, calc_expression=None,
            ))
            level_rows.append({
                "id": f"{hierarchy_id}-{ordinal}", "ordinal": ordinal, "name": part,
                "time_unit": unit, "key_attribute_id": uda_id,
                "key_attribute_source": "user_defined_attribute",
            })
        rows.append({
            "id": hierarchy_id, "name": f"{name}{suffix}", "dimension_kind": "time",
            "is_default_time": not suffix, "calendar_type": None,
            "fiscal_year_start_month": None,
            "date_config": {"source_attribute_id": date_column_id,
                            "source_attribute_source": source_kind},
            "levels": level_rows,
        })
    return rows, dimensions, udas


def settled(cursor):
    """(column names, rows) of an executed statement as the product returns
    them: the private member-count column is checked and removed."""
    from src.rewrite.period_operations import settle_period_members

    rows, columns = settle_period_members(
        [tuple(row) for row in cursor.fetchall()],
        [column[0] for column in cursor.description],
    )
    return columns, rows


def adapt_extracts(tree):
    """SQLite has no EXTRACT: hand each one to ``TEST_EXTRACT`` (see
    ``register_extract``). Everything else stays the compiler's own SQL."""
    from sqlglot import exp

    for node in list(tree.find_all(exp.Extract)):
        node.replace(exp.Anonymous(this="TEST_EXTRACT", expressions=[
            exp.Literal.string(node.this.name.upper()), node.expression.copy(),
        ]))
    return tree


def register_extract(connection):
    from datetime import date

    def extract(unit, value):
        if value is None:
            return None
        day = date.fromisoformat(str(value)[:10])
        return {
            "YEAR": day.year, "MONTH": day.month, "DAY": day.day,
            "QUARTER": (day.month - 1) // 3 + 1,
            "WEEK": day.isocalendar()[1], "ISOYEAR": day.isocalendar()[0],
            "ISODOW": day.isoweekday(), "DOW": day.isoweekday() % 7,
            "DOY": day.timetuple().tm_yday,
        }[unit]

    connection.create_function("TEST_EXTRACT", 2, extract)


def public_outputs(tree):
    """Output names of a statement without the private member-count columns."""
    from src.rewrite.period_operations import MIXED_MEMBERS_PREFIX

    return [
        item.alias_or_name for item in tree.expressions
        if not item.alias_or_name.startswith(MIXED_MEMBERS_PREFIX)
    ]
