"""YAML model deserialiser — import human-readable YAML into Tessallite.

Parses the YAML format defined in architecture_yaml-model-format.md and
converts it into the internal project bundle JSON structure that the
existing project_rehydrator can consume.
"""
from __future__ import annotations

import uuid
from collections.abc import Collection
from typing import Any

import yaml


from shared.schemas.domains.aggregates_security import (
    DEFAULT_POPULATION_PARTICIPATION,
    coerce_population_participation,
    coerce_population_participation_source,
    POPULATION_PARTICIPATION_SOURCE_DEFAULT,
    persona_filter_value_is_valid,
)
from shared.schemas.domains.dimensions_measures import calc_agg_mode_error
from shared.schemas.domains.hierarchies import _validate_time_calcs
from shared.schemas.measure_formats import canonical_format
from shared.schemas.measure_kinds import DERIVATION_CALCULATED, DERIVATION_PLAIN, is_calculated
from shared.security.persona_resolver import (
    TECHNICAL_PERSONA_NAME,
    TECHNICAL_PERSONA_SLUG,
    PersonaAudienceNarrowingError,
    persona_allowed_ids,
    reject_empty_audience_narrowing,
)
from shared.semantic.join_keyword import normalise_cardinality, split_join_token
from shared.semantic.period_key_encoding import compatibility_error as key_encoding_compatibility_error
from shared.semantic.period_key_encoding import is_known as is_known_encoding

# Bug-9390: the historical default aggregation mode for a calculated measure whose
# YAML omits ``calc_mode``. It MUST match what the compiler assumes when the
# ``measures.calc_agg_mode`` column is NULL
# (``shared/semantic/calculated_columns.py`` — ``... or "expression_as_written"``)
# and what the format specification documents
# (``docs/architecture/architecture_yaml-model-format.md``). The two modes compute
# DIFFERENT numbers, so this default is applied only with a surfaced warning
# (never silently), and a present-but-unrecognised value is rejected rather than
# guessed. See the calculated-measure block in ``parse_model_yaml``.
_DEFAULT_CALC_AGG_MODE = "expression_as_written"

_JOIN_TYPE_MAP = {
    "many-to-one": "many_to_one",
    "one-to-many": "one_to_many",
    "one-to-one": "one_to_one",
    "many-to-many": "many_to_many",
}

_HIER_TYPE_MAP = {
    "date": "date_embedded",
    "explicit": "explicit",
    "segment": "segment",
}


def yaml_variant_missing_base(measure: dict[str, Any], measure_names: Collection[str]) -> bool:
    """Whether a YAML measure will be skipped for a missing variant base."""
    return bool(measure.get("variant") and measure.get("variant_of", "") not in measure_names)


class YamlImportError(Exception):
    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__(f"{len(errors)} validation error(s): {'; '.join(errors[:5])}")


class YamlSyntaxError(YamlImportError):
    """Bug-8139: the document is not even parseable YAML (bad indentation, an
    unclosed quote, a tab where YAML forbids one, etc.) — distinct from
    ``YamlImportError``'s semantic validation errors (a well-formed document
    missing a required field or shaped wrong).

    ``yaml.safe_load`` raising ``yaml.YAMLError`` on malformed input was
    never caught here, so it propagated as a raw ``yaml.YAMLError`` past
    every handler in ``yaml_export.py`` straight to FastAPI's default
    handler — a 500, even though a malformed bundle is client input, not a
    server fault. Subclassing ``YamlImportError`` means the existing
    ``except YamlImportError`` in the import endpoint already maps this to
    422 with no further change there; ``line``/``column`` (1-indexed, the
    way editors and CI report them) are carried as attributes so a caller
    that wants to point the admin at the exact bad line can, instead of a
    bare "import failed".
    """

    def __init__(
        self, message: str, *, line: int | None = None, column: int | None = None
    ):
        self.line = line
        self.column = column
        super().__init__([message])


def _wrap_yaml_syntax_error(exc: "yaml.YAMLError", *, source: str) -> YamlSyntaxError:
    """Convert a raw ``yaml.YAMLError`` into a ``YamlSyntaxError`` carrying
    1-indexed line/column when the parser located the problem (a
    ``yaml.error.MarkedYAMLError`` — the common case: scanner/parser
    errors). Some ``YAMLError`` subclasses carry no mark; the message still
    reports the underlying problem in that case, just without a position.
    """
    mark = getattr(exc, "problem_mark", None)
    problem = getattr(exc, "problem", None) or str(exc)
    if mark is not None:
        line = mark.line + 1
        column = mark.column + 1
        message = (
            f"{source} is not valid YAML: {problem} (line {line}, column {column})"
        )
    else:
        line = None
        column = None
        message = f"{source} is not valid YAML: {problem}"
    return YamlSyntaxError(message, line=line, column=column)


def yaml_hierarchy_key_encoding_errors(
    snapshot: dict[str, Any], *, defer_missing_column_types: bool = False,
) -> list[str]:
    """Check YAML hierarchy encodings using the types in the imported model."""
    column_types = {row["id"]: row.get("data_type") for row in snapshot.get("columns", [])}
    attribute_types = {
        row["id"]: row.get("output_data_type") for row in snapshot.get("user_defined_attributes", [])
    }
    errors = []
    for hierarchy in snapshot.get("hierarchies", []):
        for level in hierarchy["levels"]:
            encoding = level.get("key_encoding")
            if not encoding:
                continue
            physical = level["key_attribute_source"] == "physical_column"
            types = column_types if physical else attribute_types
            reason = key_encoding_compatibility_error(
                encoding,
                time_unit=level.get("time_unit"),
                key_data_type=types.get(level["key_attribute_id"]),
                hierarchy_kind=hierarchy.get("dimension_kind"),
                calendar_type=hierarchy.get("calendar_type"),
                date_config=hierarchy.get("date_config"),
                defer_key_type=physical and defer_missing_column_types,
            )
            if reason:
                errors.append(f"Hierarchy '{hierarchy['name']}' level '{level['name']}': {reason}")
    return errors


def parse_model_yaml(content: str, *, source: str = "model YAML") -> dict[str, Any]:
    try:
        doc = yaml.safe_load(content)
    except yaml.YAMLError as exc:
        raise _wrap_yaml_syntax_error(exc, source=source) from exc
    if not isinstance(doc, dict):
        raise YamlImportError(["YAML root must be a mapping"])

    errors: list[str] = []
    warnings: list[str] = []

    model_sec = doc.get("model")
    if not model_sec or not isinstance(model_sec, dict):
        errors.append("Missing required 'model' section")
        raise YamlImportError(errors)

    model_name = model_sec.get("name", "")
    if not isinstance(model_name, str) or not model_name:
        errors.append("model.name is required")

    connection_name = model_sec.get("connection")
    if connection_name is not None and not isinstance(connection_name, str):
        errors.append("model.connection must be a project connection name.")
    declared_losses = doc.get("not_exported", [])
    if not isinstance(declared_losses, list) or any(
        not isinstance(line, str) or not line.strip() for line in declared_losses
    ):
        errors.append("not_exported must be a list of non-empty warning messages.")

    for section in ("tables", "dimensions", "measures", "joins", "hierarchies", "personas", "calculated_attributes"):
        rows = doc.get(section, [])
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            errors.append(f"{section} must be a list of mappings.")
    if errors:
        raise YamlImportError(errors)

    gen_id = _id_gen()
    model_id = gen_id()

    # Synthesise a placeholder data source. The YAML format carries no
    # connection credentials; ModelTable.source_id is NOT NULL, so every
    # table must bind to a source. The import endpoint injects the real
    # project_connection_id afterwards (mirrors dbt_import.py).
    source_id = gen_id()
    data_sources_out = [{
        "id": source_id,
        "model_id": model_id,
        "source_type": "import_placeholder",
        "display_name": "YAML Import Source",
        "config": {},
    }]

    tables_sec = doc.get("tables", [])
    table_name_to_id: dict[str, str] = {}
    tables_out = []
    columns: dict[tuple[str, str], dict[str, Any]] = {}
    column_aliases: dict[tuple[str, str], Any] = {}

    def _ensure_column(table: str, name: str) -> dict[str, Any] | None:
        if not isinstance(table, str) or not isinstance(name, str) or not name:
            return None
        table_id = table_name_to_id.get(table)
        if table_id is None:
            return None
        key = (table, name)
        if key not in columns:
            columns[key] = {
                "id": gen_id(),
                "model_table_id": table_id,
                "column_name": name,
            }
        return columns[key]

    for table in tables_sec:
        name = table.get("name")
        if not isinstance(name, str) or not name or name in table_name_to_id:
            errors.append(f"Expected a unique, non-empty table name, got {name!r}.")
            continue
        physical_name = table.get("source_table", name)
        if not isinstance(physical_name, str) or not physical_name:
            errors.append(f"Table '{name}' source_table must be a non-empty source table name.")
            continue
        table_name_to_id[name] = table_id = gen_id()
        tables_out.append({
            "id": table_id,
            "model_id": model_id,
            "source_id": source_id,
            "physical_name": physical_name,
            "alias": name,
            "display_name": table.get("display_name", name),
            "table_type": table.get("role") or "dim_detail",
            "description": table.get("description"),
        })
        entries = table.get("columns", [])
        if not isinstance(entries, list) or any(not isinstance(entry, dict) for entry in entries):
            errors.append(f"Table '{name}' columns must be a list of mappings.")
            continue
        for entry in entries:
            column = entry.get("name")
            if not isinstance(column, str) or not column or (name, column) in columns:
                errors.append(f"Table '{name}' requires unique, non-empty column names, got {column!r}.")
                continue
            row = _ensure_column(name, column)
            if "data_type" in entry:
                data_type = entry["data_type"]
                if not isinstance(data_type, str) or not data_type.strip() or len(data_type) > 64:
                    errors.append(f"Column '{name}.{column}' requires a source data_type of at most 64 characters.")
                    continue
                row["data_type"] = data_type
            for field in ("description", "display_name", "source_collation"):
                if field in entry:
                    row[field] = entry[field]
            for field, key in (("hidden", "is_hidden"), ("primary_key", "is_primary_key"), ("nullable", "is_nullable")):
                if field in entry:
                    row[key] = entry[field]
            if "alias_of" in entry:
                column_aliases[(name, column)] = entry["alias_of"]

    if errors:
        raise YamlImportError(errors)
    alias_parents = {}
    for table, row in zip(tables_sec, tables_out):
        if "alias_of" not in table:
            continue
        parent = table["alias_of"]
        if not isinstance(parent, str) or parent == row["alias"] or parent not in table_name_to_id:
            errors.append(f"Table '{row['alias']}' has unknown or invalid alias_of table {parent!r}.")
            continue
        row["alias_of_table_id"] = table_name_to_id[parent]
        alias_parents[row["alias"]] = parent

    def _require_known_table(table: object, context: str) -> bool:
        if isinstance(table, str) and table in table_name_to_id:
            return True
        errors.append(f"{context} references unknown table {table!r}.")
        return False

    dims_sec = doc.get("dimensions", [])
    measures_sec = doc.get("measures", [])
    for kind, rows in (("Dimension", dims_sec), ("Measure", measures_sec)):
        for field in rows:
            table, name = field.get("table"), field.get("column")
            if table is None and name is None:
                continue
            if not _require_known_table(table, f"{kind} '{field.get('name', '')}'"):
                continue
            row = _ensure_column(table, name)
            if row is None:
                errors.append(f"{kind} '{field.get('name', '')}' requires a column on table '{table}'.")
                continue
            # Older files placed these flags on the dimensions and measures.
            # Keep the restriction when any declaration marks a column hidden.
            if field.get("hidden") is True:
                row["is_hidden"] = True
            if field.get("primary_key") is True:
                row["is_primary_key"] = True

    def _resolve_or_create_column(table: str, name: str) -> str | None:
        row = _ensure_column(table, name)
        return row["id"] if row else None

    def _column_id(table: str, name: str) -> str | None:
        if not isinstance(table, str) or not isinstance(name, str):
            return None
        row = columns.get((table, name))
        return row["id"] if row else None

    udas_out: list[dict[str, Any]] = []
    uda_refs_out: list[dict[str, Any]] = []
    attribute_ids: dict[tuple[str, str], str] = {}
    for attribute in doc.get("calculated_attributes", []):
        if (not isinstance(attribute, dict) or not isinstance(attribute.get("table"), str)
                or not isinstance(attribute.get("name"), str) or not attribute.get("name")
                or not isinstance(attribute.get("expression"), str) or not attribute.get("expression")
                or not isinstance(attribute.get("output_type"), str)):
            errors.append("A calculated attribute requires table, name, expression and output_type.")
            continue
        table, name = attribute["table"], attribute["name"]
        if table not in table_name_to_id or (table, name) in attribute_ids:
            errors.append(f"Calculated attribute '{table}.{name}' has an unknown table or duplicate identity.")
            continue
        attribute_id = gen_id()
        attribute_ids[(table, name)] = attribute_id
        udas_out.append({"id": attribute_id, "model_id": model_id, "table_id": table_name_to_id[table],
                         "name": name, "expression": attribute["expression"], "output_data_type": attribute["output_type"],
                         "description": attribute.get("description"), "validated": bool(attribute.get("validated")),
                         "is_generated": bool(attribute.get("generated"))})
        for column in attribute.get("columns", []):
            if not isinstance(column, dict) or not isinstance(column.get("name"), str) or not column.get("name"):
                errors.append(f"Calculated attribute '{table}.{name}' has an invalid column dependency.")
                continue
            row = _ensure_column(table, column["name"])
            if "data_type" in column:
                data_type = column["data_type"]
                if not isinstance(data_type, str) or not data_type.strip() or len(data_type) > 64:
                    errors.append(f"Column '{table}.{column['name']}' has an invalid source data_type.")
                elif "data_type" in row and row["data_type"] != data_type:
                    errors.append(f"Column '{table}.{column['name']}' has conflicting source types.")
                else:
                    row["data_type"] = data_type
            if column.get("hidden") is True:
                row["is_hidden"] = True
            if column.get("primary_key") is True:
                row["is_primary_key"] = True
    from shared.semantic.uda_expansion import expand_uda_expression
    for attribute in udas_out:
        try:
            dependencies = set()
            table = next(table for table in tables_out if table["id"] == attribute["table_id"])
            expand_uda_expression(attribute, udas_out, columns.values(), owner_table=table, dependencies=dependencies)
            uda_refs_out.extend({"id": gen_id(), "attribute_id": attribute["id"], "column_id": column_id}
                                for kind, column_id in sorted(dependencies) if kind == "physical_column")
        except Exception as exc:
            errors.append(f"Calculated attribute '{attribute['name']}' dependencies cannot be resolved: {exc}")

    def _resolve_attribute(reference: Any, context: str) -> str | None:
        if isinstance(reference, dict):
            table, name = reference.get("table"), reference.get("name")
            if not _require_known_table(table, context):
                return None
            if isinstance(name, str) and (attribute_id := attribute_ids.get((table, name))):
                return attribute_id
        errors.append(f"{context} has an unresolved calculated attribute {reference!r}.")
        return None

    if errors:
        raise YamlImportError(errors)

    def _join_operand(table, value, context):
        if not isinstance(value, dict):
            return None
        name = value.get("column")
        if "attribute" in value:
            attr_id = _resolve_attribute(value["attribute"], context)
            return {"kind": "user_defined", "id": attr_id} if attr_id and "column" not in value else None
        data_type = value.get("data_type")
        if not isinstance(name, str) or not name or not isinstance(data_type, str) or not data_type.strip():
            return None
        column = _ensure_column(table, name)
        if column is None or column.get("data_type", data_type) != data_type:
            return None
        column["data_type"] = data_type
        if value.get("hidden") is True:
            column["is_hidden"] = True
        if value.get("primary_key") is True:
            column["is_primary_key"] = True
        return {"kind": "physical", "id": column["id"]}

    joins_out = []
    for j in doc.get("joins", []):
        left = j.get("left", "")
        right = j.get("right", "")
        if not isinstance(left, str) or left not in table_name_to_id:
            errors.append(f"Join references unknown table {left!r}")
            continue
        if not isinstance(right, str) or right not in table_name_to_id:
            errors.append(f"Join references unknown table {right!r}")
            continue

        # ``type`` is the join ORIENTATION and ``cardinality`` the fan-out.
        # A file written before the join-orientation contract split them can
        # still carry a hyphenated cardinality in ``type``; ``split_join_token``
        # routes it to the cardinality field and infers the orientation that
        # reproduces its historical rendering, so nothing is collapsed to a
        # default and nothing is silently dropped (Bug-1097). An explicit
        # ``cardinality`` key always wins over one inferred from ``type``.
        raw_type = j.get("type", "inner")
        inferred_join_type, inferred_cardinality = split_join_token(raw_type)
        join_type = inferred_join_type or _JOIN_TYPE_MAP.get(raw_type, raw_type)
        cardinality = (
            normalise_cardinality(j.get("cardinality")) or inferred_cardinality
        )
        condition = j.get("on", "")

        left_part, sep, right_part = condition.partition("=") if isinstance(condition, str) else ("", "", "")
        left_prefix, right_prefix = f"{left}.", f"{right}."
        left_col = left_part.strip().removeprefix(left_prefix) if left_part.strip().startswith(left_prefix) else ""
        right_col = right_part.strip().removeprefix(right_prefix) if sep and right_part.strip().startswith(right_prefix) else ""

        # A join is keyed either by ordered key pairs or, in older files, by
        # one 'left.col = right.col' condition. The Join ORM requires the
        # single-column form to resolve; surface an unresolvable one as a
        # validation error rather than insert a broken row.
        pairs = None
        left_col_id = right_col_id = None
        if "key_pairs" in j:
            pairs = j["key_pairs"]
            if ("on" in j or not isinstance(pairs, list) or not 1 <= len(pairs) <= 32
                    or any(not isinstance(pair, dict) for pair in pairs)):
                errors.append(f"Join '{left}' -> '{right}' requires a nonempty list of key pairs without 'on'.")
                continue
            context = f"Join '{left}' -> '{right}'"
            pairs = [{"left": _join_operand(left, pair.get("left"), context),
                      "right": _join_operand(right, pair.get("right"), context)} for pair in pairs]
            if any(pair["left"] is None or pair["right"] is None for pair in pairs):
                errors.append(f"Join '{left}' -> '{right}' has an unresolved key pair.")
                continue
        else:
            left_col_id = _resolve_or_create_column(left, left_col)
            right_col_id = _resolve_or_create_column(right, right_col)
        if pairs is None and (not left_col_id or not right_col_id):
            errors.append(
                f"Join '{left}' -> '{right}' has no resolvable column "
                f"condition (expected 'left.col = right.col' in 'on')"
            )
            continue

        joins_out.append({
            "id": gen_id(),
            "model_id": model_id,
            "left_table_id": table_name_to_id.get(left, ""),
            "right_table_id": table_name_to_id.get(right, ""),
            "left_column_id": left_col_id,
            "right_column_id": right_col_id,
            **({"key_pairs": pairs} if pairs is not None else {}),
            "join_type": join_type,
            "cardinality": cardinality,
            # Bug-8615 phase G1. An absent key restores the default, which is
            # what every file written before this field carries — so importing
            # an older YAML produces exactly the joins it always did. A present
            # but unrecognised value is coerced to ``undeclared`` rather than
            # rejected, matching how this format treats every other legacy
            # token, and surfaces as a validator warning instead of silently
            # reading as an affirmative declaration.
            "population_participation": (
                coerce_population_participation(j["population_participation"])
                if j.get("population_participation") is not None
                else DEFAULT_POPULATION_PARTICIPATION
            ),
            "population_participation_source": (
                coerce_population_participation_source(
                    j["population_participation_source"]
                )
                if j.get("population_participation_source") is not None
                else POPULATION_PARTICIPATION_SOURCE_DEFAULT
            ),
        })

    dims_out = []
    for d in dims_sec:
        attribute_id = None
        if d.get("attribute") is not None:
            context = f"Dimension '{d.get('name', '')}'"
            attribute_id = _resolve_attribute(d["attribute"], context)
            if attribute_id is not None and d.get("column"):
                errors.append(f"{context} has a conflicting calculated attribute and column.")
        table = d.get("table", "")
        column = d.get("column", "")
        col_id = _column_id(table, column)

        dim_type = d.get("type", "text")
        # Bug-6294: ``type: date`` alone cannot distinguish "a time dimension"
        # from "a plain dimension that happens to sit on a date column". The
        # exporter now writes an explicit ``time`` flag for the ambiguous case;
        # prefer it when present and fall back to the type inference for files
        # written before it existed (and for hand-written files).
        declared_time = d.get("time")
        is_time = bool(declared_time) if declared_time is not None else (
            dim_type == "date"
        )

        dims_out.append({
            "id": gen_id(),
            "model_id": model_id,
            "name": d.get("name", ""),
            "display_name": d.get("display_name"),
            "description": d.get("description"),
            "display_folder": d.get("folder"),
            "source_column_id": col_id,
            "user_defined_attribute_id": attribute_id,
            "is_time_dim": is_time,
            "time_grain": d.get("time_grain"),
        })

    # First pass: assign an id to every measure (including variants) so the
    # variant-to-base name linkage can resolve in a second pass. Variant
    # measures (YTD/QTD/… time-intelligence derivations) are first-class rows
    # that FK to their base measure via variant_of_measure_id; the DB
    # constraint measures_variant_consistency requires variant_kind and
    # variant_of_measure_id together. The YAML carries the base measure NAME
    # (`variant_of`), which the deserialiser resolves to the base's new id —
    # exactly the name-based resolution already used for personas (Bug-1099).
    measure_name_to_new_id: dict[str, str] = {}
    measure_records: list[tuple[dict[str, Any], str]] = []
    for m in measures_sec:
        m_name = m.get("name", "")
        m_id = gen_id()
        measure_name_to_new_id[m_name] = m_id
        measure_records.append((m, m_id))

    def _default_date_fields(measure: dict[str, Any]) -> dict[str, Any]:
        """A measure's default date dimension, resolved to the new ids."""
        reference = measure.get("default_date")
        if reference is None:
            return {}
        name = measure.get("name", "")
        if not isinstance(reference, dict):
            errors.append(f"Measure '{name}' has an invalid default_date.")
            return {}
        if reference.get("attribute") is not None:
            attribute_id = _resolve_attribute(reference["attribute"], f"Measure '{name}' default_date")
            if attribute_id is None:
                return {}
            return {"date_dimension_uda_id": attribute_id}
        column_id = _resolve_or_create_column(reference.get("table"), reference.get("column"))
        if column_id is None:
            errors.append(
                f"Measure '{name}' names a default_date column that is not in "
                "the model: "
                f"{reference.get('table', '')}.{reference.get('column', '')}."
            )
            return {}
        return {"date_dimension_column_id": column_id}

    measures_out = []
    measure_hierarchies = {}
    for m, m_id in measure_records:
        table = m.get("table", "")
        column = m.get("column", "")
        col_id = _column_id(table, column)

        attribute_id = None
        if m.get("attribute") is not None:
            context = f"Measure '{m.get('name', '')}'"
            attribute_id = _resolve_attribute(m["attribute"], context)
            if attribute_id is not None and (col_id or m.get("expression")):
                errors.append(f"{context} has a conflicting calculated attribute and column or expression.")
        measure_type = DERIVATION_CALCULATED if m.get("expression") else DERIVATION_PLAIN

        row: dict[str, Any] = {
            "id": m_id,
            "model_id": model_id,
            "name": m.get("name", ""),
            "display_name": m.get("display_name"),
            "description": m.get("description"),
            "display_folder": m.get("folder"),
            "source_column_id": col_id,
            "user_defined_attribute_id": attribute_id,
            "measure_type": measure_type,
            "expression": m.get("expression"),
            "default_agg": m.get("aggregation", "sum"),
            # Known spreadsheet patterns become tokens (Bug-13300); others stay
            # as written so the import refuses and names them.
            "format": canonical_format(m.get("format")) or m.get("format"),
            "semi_additive_behavior": m.get("semi_additive"),
            **_default_date_fields(m),
            # Bug-6294 + Bug-8257: read back the additivity flag rather than
            # letting the NOT NULL True column default make every non-additive
            # measure summable again. Absent (an older or hand-written file) is
            # NOT "additive": the rehydrator's ``_coerce_measure_additivity``
            # derives it from the measure's own shape, and passing None lets
            # that derivation run instead of asserting a default here.
            "is_additive": m.get("additive"),
        }
        if row["is_additive"] is None:
            del row["is_additive"]
        if "non_additive_declared" in m:
            row["non_additive_declared"] = m["non_additive_declared"]
        # Bug-6294 + Bug-9390: ``calc_agg_mode`` is REQUIRED by the create API
        # and it CHANGES THE NUMBER — ``expression_as_written`` combines
        # pre-aggregated measures (a ratio of sums), ``per_row_then_aggregate``
        # evaluates at fact grain and then aggregates (a sum of ratios). The
        # historical default for a file that omits the field is
        # ``expression_as_written`` (``_DEFAULT_CALC_AGG_MODE``), matching the
        # compiler's NULL-column behaviour and the documented format contract,
        # so an older or hand-written file still imports.
        #
        # Bug-9390: what was wrong was doing this SILENTLY. A measure a
        # modeller authored as ``per_row_then_aggregate`` whose YAML dropped
        # the field would flip to ``expression_as_written`` with no signal —
        # different numbers, invisibly. Absence now emits a loud, surfaced
        # warning so the result-affecting assumption is visible and
        # correctable. A present-but-unrecognised value has no safe coercion
        # (guessing either mode changes the number), so it is REJECTED
        # fail-closed by ``calc_agg_mode_error``, the rule every save path uses,
        # rather than passed through to a raw ``measures_calc_agg_mode_values``
        # constraint violation at insert time. A present mode on a plain
        # measure is refused by the same rule, never dropped.
        # Bug-9525 / PCR-DR-002: key ABSENCE (legacy inference) is distinct
        # from a PRESENT empty/null/whitespace/unknown value (reject).
        # Testing truthiness collapsed ``calc_mode: ""`` into the missing
        # branch and silently inferred a wrong-numbers default.
        if is_calculated(row) and "calc_mode" not in m:
            row["calc_agg_mode"] = _DEFAULT_CALC_AGG_MODE
            warnings.append(
                f"Calculated measure '{m.get('name', '')}' has no calc_mode; "
                f"assumed '{_DEFAULT_CALC_AGG_MODE}' (the historical default). "
                "The two modes compute DIFFERENT numbers: "
                "'expression_as_written' combines already-aggregated measures "
                "(a ratio of sums), 'per_row_then_aggregate' evaluates the "
                "expression at fact-row grain and then aggregates (a sum of "
                "ratios). Set calc_mode explicitly if this measure should "
                "aggregate per row."
            )
        elif "calc_mode" in m:
            raw_calc_mode = m.get("calc_mode")
            if reason := calc_agg_mode_error(measure_type, raw_calc_mode):
                errors.append(
                    f"Measure '{m.get('name', '')}' has calc_mode "
                    f"'{raw_calc_mode}': {reason}. The two modes compute "
                    "different numbers, so the importer will not guess which "
                    "was intended."
                )
            else:
                row["calc_agg_mode"] = raw_calc_mode

        if yaml_variant_missing_base(m, measure_name_to_new_id):
            warnings.append(
                f"Measure '{m.get('name', '')}' is a '{m['variant']}' "
                f"variant of '{m.get('variant_of', '')}', which is not present in the "
                f"import — skipped (the base measure must be exported too)"
            )
            continue
        if m.get("hidden") is True:
            row["is_hidden"] = True
        if m.get("variant"):
            row["variant_kind"] = m["variant"]
            row["variant_of_measure_id"] = measure_name_to_new_id[m.get("variant_of", "")]
            if m.get("variant_n") is not None:
                row["variant_n"] = m["variant_n"]

        if "hierarchy" in m:
            measure_hierarchies[m_id] = m["hierarchy"]
        measures_out.append(row)

    hier_out = []
    default_time_hierarchy_name: str | None = None

    def _hierarchy_column(reference: Any, context: str) -> tuple[str, dict[str, Any]] | None:
        if not isinstance(reference, str) or "." not in reference:
            errors.append(f"{context} must name a column as table.column, got {reference!r}.")
            return None
        table, column = reference.split(".", 1)
        if not _require_known_table(table, context):
            return None
        row = _ensure_column(table, column)
        if row is None:
            errors.append(f"{context} requires a column on table '{table}'.")
            return None
        return table, row

    for h in doc.get("hierarchies", []):
        if not isinstance(h.get("levels", []), list):
            errors.append(f"Hierarchy '{h.get('name', '')}' levels must be a list.")
            continue
        htype = _HIER_TYPE_MAP.get(h.get("type", "explicit"), "explicit")

        # HierarchyDefinition column is `type` (not `hierarchy_type`); it has
        # no display_name column. Use dimension_kind="time" for date hierarchies.
        h_entry: dict[str, Any] = {
            "id": gen_id(),
            "model_id": model_id,
            "name": h.get("name", ""),
            "description": h.get("description"),
            "type": htype,
        }

        if h.get("dimension_kind"):
            h_entry["dimension_kind"] = h["dimension_kind"]
        period_date = h.get("period_date")
        period_date_context = f"Hierarchy '{h_entry['name']}' period_date"
        if isinstance(period_date, dict):
            attribute_id = _resolve_attribute(period_date.get("attribute"), period_date_context)
            if attribute_id is not None:
                h_entry["date_config"] = {"source_attribute_id": attribute_id, "source_attribute_source": "user_defined_attribute"}
        elif period_date is not None:
            resolved = _hierarchy_column(period_date, period_date_context)
            if resolved is not None:
                _, period_column = resolved
                h_entry["date_config"] = {
                    "source_attribute_id": period_column["id"],
                    "source_attribute_source": "physical_column",
                }

        # Bug-10838: calendar and fiscal start month for every hierarchy shape.
        # ``fiscal_start_month`` is the key older files carry.
        if h.get("calendar"):
            h_entry["calendar_type"] = h["calendar"]
        fiscal_month = h.get("fiscal_year_start_month", h.get("fiscal_start_month"))
        if fiscal_month is not None:
            h_entry["fiscal_year_start_month"] = fiscal_month
        if htype == "date_embedded":
            h_entry["calendar_type"] = h.get("calendar", "standard")
            h_entry["dimension_kind"] = h.get("dimension_kind") or "time"
        if h.get("default_time_hierarchy"):
            # Bug-11000: one per model, and only a time hierarchy.
            if str(h_entry.get("dimension_kind") or "").lower() != "time":
                errors.append(
                    f"Hierarchy '{h.get('name', '')}' is marked as the default time "
                    "hierarchy but is not a time hierarchy."
                )
            elif default_time_hierarchy_name is not None:
                errors.append(
                    f"Hierarchies '{default_time_hierarchy_name}' and "
                    f"'{h.get('name', '')}' are both marked as the default time "
                    "hierarchy; a model has one."
                )
            else:
                default_time_hierarchy_name = str(h.get("name", ""))
                h_entry["is_default_time"] = True

        levels_raw = h.get("levels", [])
        levels_out = []
        ordinal = 0
        for lvl in levels_raw:
            metadata = {}
            if isinstance(lvl, dict):
                if "description" in lvl:
                    metadata["description"] = lvl["description"]
                if "allowed_time_calcs" in lvl:
                    values = lvl["allowed_time_calcs"]
                    try:
                        if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
                            raise ValueError("allowed_time_calcs must be a list of calculation names")
                        metadata["allowed_time_calcs"] = _validate_time_calcs(values)
                    except ValueError as exc:
                        errors.append(f"Hierarchy '{h_entry['name']}' level '{lvl.get('name', '')}': {exc}.")
            # A HierarchyLevel requires a NOT NULL key_attribute_id +
            # key_attribute_source. Two faithful shapes round-trip (Bug-1098):
            #   - physical_column levels carry a `column: table.col` ref.
            #   - derived levels (the dominant date-hierarchy shape: Year /
            #     Quarter / Month from one date column) carry a UDA derivation
            #     (`derived: true`, `from: table.col`, `expression`, `grain`),
            #     which we reconstruct into a UserDefinedAttribute + column ref
            #     and key the level on it.
            if isinstance(lvl, dict):
                lvl_name = lvl.get("name", "")
                col_ref = lvl.get("column")
            else:
                lvl_name = str(lvl)
                col_ref = None
            level_context = f"Hierarchy '{h_entry['name']}' level '{lvl_name}'"

            if isinstance(lvl, dict) and isinstance(lvl.get("attribute"), dict):
                attribute_id = _resolve_attribute(lvl["attribute"], f"{level_context} attribute")
                if attribute_id is None:
                    continue
                level_entry = {"id": gen_id(), "hierarchy_id": h_entry["id"], "name": lvl_name,
                               "ordinal": ordinal, "key_attribute_id": attribute_id,
                               "key_attribute_source": "user_defined_attribute", **metadata}
                if lvl.get("grain"):
                    level_entry["time_unit"] = lvl["grain"]
                if is_known_encoding(lvl.get("key_encoding")):
                    level_entry["key_encoding"] = lvl["key_encoding"]
                levels_out.append(level_entry)
                ordinal += 1
                continue

            is_derived = isinstance(lvl, dict) and (
                lvl.get("derived") or lvl.get("expression") or lvl.get("from") is not None
            )

            if is_derived:
                from_ref = lvl.get("from")
                if from_ref is None:
                    warnings.append(
                        f"{level_context} is derived but has no resolvable source column "
                        f"(expected 'from: table.col') — skipped on import"
                    )
                    continue
                resolved = _hierarchy_column(from_ref, f"{level_context} from")
                if resolved is None:
                    continue
                f_tbl, source_column = resolved
                source_col_id = source_column["id"]

                uda_name = lvl.get("attribute") or f"{h.get('name', '')}_{lvl_name}"
                expression = lvl.get("expression") or lvl_name
                output_type = lvl.get("output_type") or "string"
                if not isinstance(uda_name, str):
                    errors.append(f"Hierarchy '{h.get('name', '')}' level '{lvl_name}' has an invalid calculated attribute identity.")
                    continue
                uda_id = attribute_ids.get((f_tbl, uda_name))
                if uda_id is not None:
                    declared = next(row for row in udas_out if row["id"] == uda_id)
                    declared_cols = {
                        ref["column_id"]
                        for ref in uda_refs_out
                        if ref["attribute_id"] == uda_id
                    }
                    if (
                        declared["expression"] != expression
                        or declared["output_data_type"] != output_type
                        or declared_cols != {source_col_id}
                    ):
                        errors.append(
                            f"Hierarchy '{h.get('name', '')}' level '{lvl_name}' has a "
                            f"conflicting calculated attribute '{f_tbl}.{uda_name}'; "
                            "its expression, output_type, and source column must match the declaration."
                        )
                        continue
                else:
                    uda_id = gen_id()
                    attribute_ids[(f_tbl, uda_name)] = uda_id
                    udas_out.append({
                        "id": uda_id,
                        "model_id": model_id,
                        "table_id": source_column["model_table_id"],
                        "name": uda_name,
                        "expression": expression,
                        "output_data_type": output_type,
                        "validated": True,
                        # Derived hierarchy-level UDAs are generator output (H10).
                        "is_generated": True,
                    })
                    uda_refs_out.append({
                        "id": gen_id(),
                        "attribute_id": uda_id,
                        "column_id": source_col_id,
                    })
                level_entry: dict[str, Any] = {
                    "id": gen_id(),
                    "hierarchy_id": h_entry["id"],
                    "name": lvl_name,
                    "ordinal": ordinal,
                    "key_attribute_id": uda_id,
                    "key_attribute_source": "user_defined_attribute",
                    **metadata,
                }
                if lvl.get("grain"):
                    level_entry["time_unit"] = lvl["grain"]
                if is_known_encoding(lvl.get("key_encoding")):
                    level_entry["key_encoding"] = lvl["key_encoding"]
                levels_out.append(level_entry)
                ordinal += 1
                continue

            if col_ref is None:
                warnings.append(
                    f"{level_context} has no resolvable column key — skipped on import"
                )
                continue
            resolved = _hierarchy_column(col_ref, f"{level_context} column")
            if resolved is None:
                continue
            _, key_column = resolved

            column_level: dict[str, Any] = {
                "id": gen_id(),
                "hierarchy_id": h_entry["id"],
                "name": lvl_name,
                "ordinal": ordinal,
                "key_attribute_id": key_column["id"],
                "key_attribute_source": "physical_column",
                **metadata,
            }
            if isinstance(lvl, dict) and lvl.get("grain"):
                column_level["time_unit"] = lvl["grain"]
            if is_known_encoding(lvl.get("key_encoding") if isinstance(lvl, dict) else None):
                column_level["key_encoding"] = lvl["key_encoding"]
            levels_out.append(column_level)
            ordinal += 1

        h_entry["levels"] = levels_out
        hier_out.append(h_entry)

    hierarchy_ids = {row["name"]: row["id"] for row in hier_out}
    for row in measures_out:
        if row["id"] not in measure_hierarchies:
            continue
        hierarchy = measure_hierarchies[row["id"]]
        if not isinstance(hierarchy, str) or hierarchy not in hierarchy_ids:
            errors.append(f"Measure '{row['name']}' references unknown hierarchy {hierarchy!r}.")
        else:
            row["hierarchy_id"] = hierarchy_ids[hierarchy]

    for key, reference in column_aliases.items():
        table, name = key
        if not isinstance(reference, dict) or table not in alias_parents or reference != {
            "table": alias_parents[table], "column": name,
        }:
            errors.append(f"Column '{table}.{name}' must reference the same column on its canonical table.")
            continue
        parent_id = _column_id(reference["table"], reference["column"])
        if parent_id is None:
            errors.append(f"Column '{table}.{name}' has no matching canonical column.")
        else:
            columns[key]["alias_of_column_id"] = parent_id

    persona_fields = (
        ("dimension", "dimensions", {d["name"]: d["id"] for d in dims_out}),
        ("measure", "measures", {m["name"]: m["id"] for m in measures_out}),
        ("hierarchy", "hierarchies", {h["name"]: h["id"] for h in hier_out}),
    )

    from shared.security.persona_filter_keys import (
        PERSONA_FILTER_ID_SNAPSHOT_VERSION, convert_legacy_dimension_filter_keys, legacy_dimension_filter_keys,
    )

    dimension_filter_names = legacy_dimension_filter_keys(dims_out)
    personas_out = []
    for p in doc.get("personas", []):
        # Bug-6294: ``default_filters`` is a NOT NULL JSONB *dict* that the
        # persona gate reads by key. The format specification documented (and
        # its example showed) a LIST of {dimension, operator, value} entries,
        # which the deserialiser would have stored verbatim into that column —
        # a shape the gate cannot read, so the persona's filtering would
        # silently not apply. Refuse the import instead; the spec has been
        # corrected to the mapping form.
        _filters = p.get("filters")
        if _filters is not None and not isinstance(_filters, dict):
            errors.append(
                f"Persona '{p.get('name', '')}' has a 'filters' value of type "
                f"{type(_filters).__name__}; it must be a mapping of "
                "dimension name to filter value. A list here would import as a "
                "persona whose row filters never apply."
            )
            continue
        default_filters = _filters or {}
        bad_filter_keys = [
            k for k, v in default_filters.items()
            if not isinstance(k, str) or not persona_filter_value_is_valid(v)
        ]
        if bad_filter_keys:
            errors.append(
                f"Persona '{p.get('name', '')}' has invalid default-filter "
                f"operators or shapes for: {', '.join(str(k) for k in bad_filter_keys)}."
            )
            continue
        slug = p.get("name", "")
        if any(key.startswith("@") for key in default_filters):
            errors.append(f"Persona {slug!r}: use a model snapshot to import parameter overrides.")
            continue
        try:
            default_filters = convert_legacy_dimension_filter_keys(default_filters, dimension_filter_names)
        except ValueError as exc:
            errors.append(f"Persona {slug!r}: {exc}.")
            continue
        included_ids = {}
        for kind, section, ids_by_name in persona_fields:
            key = f"allowed_{section}"
            names = p.get(key, [])
            if not isinstance(names, list) or any(not isinstance(name, str) for name in names):
                errors.append(f"Persona '{slug}' field '{key}' must be a list of names.")
                continue
            unknown = sorted(set(names) - ids_by_name.keys())
            if unknown:
                errors.append(f"Persona '{slug}' has unknown {section}: {', '.join(unknown)}.")
                continue
            included_ids[f"included_{kind}_ids"] = [ids_by_name[name] for name in names]
        if len(included_ids) != len(persona_fields):
            continue
        raw_audience = p.get("audience_roles")
        if raw_audience is None:
            audience_roles: list[str] = []
        elif not isinstance(raw_audience, list) or any(
            not isinstance(r, str) for r in raw_audience
        ):
            errors.append(
                f"Persona '{p.get('name', '')}' has an 'audience_roles' value "
                "that is not a list of role strings."
            )
            continue
        else:
            audience_roles = list(raw_audience)
        # Bug-10669: the persona's access settings. Only a YAML boolean is
        # accepted, so a quoted "false" can never import as a granted flag.
        flags: dict[str, bool] = {}
        bad_flags = []
        for flag in ("includes_hidden_columns", "bypass_row_security",
                     "no_measure_access", "no_dimension_access", "no_hierarchy_access"):
            raw_flag = p.get(flag, False)
            if not isinstance(raw_flag, bool):
                bad_flags.append(flag)
            flags[flag] = raw_flag is True
        if bad_flags:
            errors.append(
                f"Persona '{p.get('name', '')}' has a non-boolean value for: "
                f"{', '.join(bad_flags)}; use true or false."
            )
            continue
        # Bug-9266 / F-008-03: a narrowing persona with no audience imports
        # as inert — no regular caller is assigned, so the allow-list never
        # applies. Refuse here (and again at _insert_personas).
        try:
            imported = {**included_ids, **flags}
            reject_empty_audience_narrowing(
                audience_roles,
                **{f"included_{kind}_ids": persona_allowed_ids(imported, kind)
                   for kind in ("measure", "dimension", "hierarchy")},
                default_filters=default_filters,
            )
        except PersonaAudienceNarrowingError as exc:
            errors.append(f"Persona '{p.get('name', '')}': {exc}")
            continue
        # Persona ORM has no display_name column; NOT NULL name carries the
        # human label (falls back to slug).
        personas_out.append({
            "id": gen_id(),
            "model_id": model_id,
            # Bug-10649: an export made before display names were written
            # carries only the slug; the built-in Technical persona's name
            # is locked, so restore it rather than refusing the import.
            "name": p.get("display_name") or (
                TECHNICAL_PERSONA_NAME if slug == TECHNICAL_PERSONA_SLUG else slug
            ),
            "slug": slug,
            "description": p.get("description"),
            # default_filters is a NOT NULL JSONB dict; never None.
            "default_filters": default_filters,
            **included_ids,
            "audience_roles": audience_roles,
            **flags,
        })

    # Bug-11005: the model's default drill-through columns, by dimension name.
    default_drill_ids: list[str] = []
    for dimension_name in model_sec.get("default_drill_through") or []:
        dimension_id = next(
            (d["id"] for d in dims_out if d["name"] == dimension_name), None,
        )
        if dimension_id is None:
            errors.append(
                f"Default drill-through column '{dimension_name}' is not a "
                "dimension of this model."
            )
        elif dimension_id not in default_drill_ids:
            default_drill_ids.append(dimension_id)

    snapshot = {
        "schema_version": PERSONA_FILTER_ID_SNAPSHOT_VERSION,
        "model_id": model_id,
        # F-020-17: carry the per-model connection NAME so the import endpoint
        # can rebind the placeholder data source to a same-named project
        # connection (the YAML export side writes it in the model section).
        "connection_name": connection_name,
        "model": {
            "id": model_id,
            "slug": model_name,
            "display_name": model_sec.get("display_name", model_name),
            "description": model_sec.get("description"),
            **{
                field: model_sec[key]
                for key, field in (
                    ("refresh", "refresh_strategy"),
                    ("max_aggregates", "max_aggregates"),
                    ("aggregations_enabled", "aggregations_enabled"),
                    ("include_all_measures", "include_all_measures"),
                )
                if key in model_sec
            },
            "default_drill_dimension_ids": default_drill_ids or None,
        },
        "tables": tables_out,
        "columns": list(columns.values()),
        "user_defined_attributes": udas_out,
        "uda_column_refs": uda_refs_out,
        "joins": joins_out,
        "dimensions": dims_out,
        "measures": measures_out,
        "hierarchies": hier_out,
        "personas": personas_out,
        "aggregates": [],
        "data_sources": data_sources_out,
        "data_targets": [],
        "warnings": warnings,
        "declared_losses": declared_losses,
    }
    # The YAML import route completes this check after discovering omitted source types.
    errors.extend(yaml_hierarchy_key_encoding_errors(snapshot, defer_missing_column_types=True))
    if errors:
        raise YamlImportError(errors)
    return snapshot


def parse_project_yaml(
    project_content: str,
    model_contents: dict[str, str],
) -> dict[str, Any]:
    try:
        project_doc = yaml.safe_load(project_content)
    except yaml.YAMLError as exc:
        raise _wrap_yaml_syntax_error(exc, source="project.yaml") from exc
    if not isinstance(project_doc, dict):
        raise YamlImportError(["project.yaml root must be a mapping"])

    project_sec = project_doc.get("project", {})
    if not isinstance(project_sec, dict):
        raise YamlImportError(["project.yaml project must be a mapping"])

    export_failures = project_doc.get("export_failures", [])
    if not isinstance(export_failures, list) or any(
        not isinstance(failure, dict) or any(
            not isinstance(failure.get(key), str) or not failure[key].strip()
            for key in ("model", "message")
        )
        for failure in export_failures
    ):
        raise YamlImportError(["project.yaml export_failures must name each failed model and its reason."])

    models = []
    for filename, content in sorted(model_contents.items()):
        try:
            models.append(parse_model_yaml(content, source=filename))
        except YamlSyntaxError:
            raise
        except YamlImportError as exc:
            raise YamlImportError([f"{filename}: {error}" for error in exc.errors]) from exc

    # F-020-21: the YAML import endpoint rebinds each model to a live project
    # connection by NAME (see yaml_export.import_project_yaml / F-020-17) — it
    # never consumed a synthesised `connections` list, so emitting one with
    # random UUIDs was dead. The per-model `connection_name` carries the
    # binding instead.
    bundle: dict[str, Any] = {
        "schema_version": 1,
        "export_format": "tessallite-project/v1",
        "project": {
            "slug": project_sec.get("name", ""),
            "display_name": project_sec.get("display_name", ""),
        },
        "models": models,
        "export_failures": export_failures,
    }
    return bundle


def _id_gen():
    def _next() -> str:
        return str(uuid.uuid4())
    return _next
