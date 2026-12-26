"""Carry an imported filtered measure ("revenue where status is completed").

A Tessallite calculated measure combines other measures and cannot read a row
condition, so the condition goes where row-level formulas live: a computed
attribute (user-defined attribute) on the measure's table,
``CASE WHEN <condition> THEN <value> END``, with a plain measure over it that
keeps the source aggregation. Rows the condition rejects are NULL, so sum,
count, distinct count, average, minimum and maximum all aggregate only the
admitted rows. The attribute is imported unvalidated, like every imported
expression, and is checked against the source once the connection is set.

One implementation for the dbt and Cube importers.
"""
from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Any

from sqlglot import exp

from shared.db.models import ModelColumn, ModelTable
from shared.importers.physical_columns import physical_column_row
from shared.model_snapshot.slug_utils import slugify
from shared.semantic.expression_functions import parse_scalar_expression
from shared.semantic.model_validator import measure_attribute_type_error
from shared.semantic.uda_validation import infer_uda_output_type, validate_uda_ast
from shared.type_family import DATETIME, NUMERIC, type_family


def condition_value_expression(conditions: list[str], value: str) -> str:
    """``CASE WHEN (c1) AND (c2) THEN value END``; each condition keeps its own precedence."""
    if not conditions:
        raise ValueError("a filtered measure needs at least one condition")
    joined = " AND ".join(f"({condition})" for condition in conditions)
    return f"CASE WHEN {joined} THEN {value} END"


def attribute_output_type(data_type: str | None) -> str:
    """The computed-attribute output type (varchar, integer, numeric, date) for a source type."""
    family = type_family(data_type)
    if family == NUMERIC:
        return "integer" if "int" in str(data_type).lower() else "numeric"
    if family == DATETIME:
        return "date"
    return "varchar"


def measure_name_taken(snapshot: dict[str, Any], name: str) -> bool:
    """Measure names are unique per model when letter case is ignored."""
    folded = name.casefold()
    return any(str(m.get("name", "")).casefold() == folded for m in snapshot["measures"])


def add_filtered_measure(
    snapshot: dict[str, Any],
    *,
    table_id: str,
    measure: dict[str, Any],
    conditions: list[str],
    value: str,
    column_types: Mapping[str, str],
) -> dict[str, Any]:
    """Append a representable filtered measure or raise ValueError before changing the model.

    Cube and dbt describe analytical kinds, not connector-native column types.
    Hints can establish the output kind but the dependencies must be synced
    from the configured source before the attribute is validated.
    """
    aggregation = measure["default_agg"]
    if aggregation == "count" and value != "1":
        # COUNT(value) counts every non-NULL value, regardless of its type.
        conditions = [*conditions, f"({value}) IS NOT NULL"]
        value = "1"
    expression = condition_value_expression(conditions, value)
    tree = parse_scalar_expression(expression, nothing_else=True)
    value_ast = parse_scalar_expression(value, nothing_else=True).unnest()

    table = next(row for row in snapshot["tables"] if row["id"] == table_id)
    sibling_names = {
        row["name"].lower() for row in snapshot["user_defined_attributes"] if row["table_id"] == table_id
    }
    physical: dict[str, dict] = {}
    ambiguous: set[str] = set()
    for row in snapshot["columns"]:
        if row["model_table_id"] != table_id:
            continue
        key = row["column_name"].lower()
        if key in physical:
            ambiguous.add(key)
        physical[key] = row

    dependencies: dict[str, dict] = {}
    for column in tree.find_all(exp.Column):
        name = column.name
        if not name or column.is_star:
            raise ValueError("The expression must reference individual source columns.")
        key = name.lower()
        if key in ambiguous:
            raise ValueError(f"Source column '{name}' has an ambiguous model-column binding.")
        if key not in dependencies:
            if key not in physical and key in sibling_names:
                raise ValueError(f"Source column '{name}' conflicts with a computed attribute.")
            dependencies[key] = physical.get(key) or physical_column_row(table_id, name, "unknown")
        # Case-folding is the validator's lookup convention. Do not collapse
        # distinct quoted source names into the same model-column identity.
        if column.this.args.get("quoted") and dependencies[key]["column_name"] != name:
            raise ValueError(f"Source column '{name}' has an ambiguous case-sensitive binding.")

    validated = validate_uda_ast(
        tree,
        table=ModelTable(**table),
        columns_by_name={
            key: ModelColumn(**row) for key, row in dependencies.items()
        },
    )
    hints = dict(column_types)
    if isinstance(value_ast, exp.Column) and measure_attribute_type_error(aggregation, measure["name"], "varchar"):
        # A bare operand of a numeric aggregation has a numeric contract even
        # when its connector-native declaration comes from source discovery.
        hints.setdefault(value_ast.name.lower(), "numeric")
    output_data_type = infer_uda_output_type(tree, hints)
    if output_data_type is None:
        raise ValueError("The computed attribute's value type cannot be determined.")
    if reason := measure_attribute_type_error(aggregation, measure["name"], output_data_type):
        raise ValueError(reason)

    taken = set(physical) | set(dependencies) | sibling_names
    base = slugify(f"{measure['name']}_value", fallback="filtered_value", separator="_")
    name, n = base, 1
    while name.casefold() in taken:
        n += 1
        name = f"{base}_{n}"
    attribute = {
        "id": str(uuid.uuid4()),
        "table_id": table_id,
        "name": name,
        "expression": expression,
        "output_data_type": output_data_type,
        "description": f"Rows counted by measure '{measure['name']}'",
        "validated": False,
        "validation_error": None,
    }
    row = {
        "id": str(uuid.uuid4()),
        "model_id": snapshot["model_id"],
        "measure_type": "standard",
        "source_column_id": None,
        "user_defined_attribute_id": attribute["id"],
        "is_invalid": False,
        "invalid_reason": None,
        "semi_additive_behavior": None,
        **measure,
    }
    for key, column in dependencies.items():
        # Existing importer metadata describes logical types (such as number
        # or categorical). Source sync fills in the exact physical type.
        column["data_type"] = "unknown"
        if key not in physical:
            snapshot["columns"].append(column)
    snapshot["user_defined_attributes"].append(attribute)
    snapshot["uda_column_refs"].extend(
        {"id": str(uuid.uuid4()), "attribute_id": attribute["id"], "column_id": column_id}
        for column_id in dict.fromkeys(validated.referenced_column_ids)
    )
    snapshot["measures"].append(row)
    return row
