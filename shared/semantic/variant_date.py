"""The date of a time variant: its base measure's default date dimension.

One rule, read by the model service (save validation, model health) and the
query router (source SQL):

* A time variant has no date setting of its own. Its date is the default date
  dimension of its base measure: a physical column
  (``date_dimension_column_id``) or a user-defined attribute of type date
  (``date_dimension_uda_id``).
* A calendar hierarchy supplies period levels only (year, half, quarter, month,
  week, day). It supplies them for a variant when it is built on that same
  date: its declared date source is the default date itself, or a column the
  model joins to it (a calendar table's date key joined to the fact date).

Nothing here reads names, picks a "first" or "finest" date, or looks at which
aggregates exist. Rows may be ORM objects or snapshot dictionaries.
"""
from __future__ import annotations

from typing import Any, Callable, Iterable, Optional

from shared.schemas.measure_kinds import is_time_variant

SETTING_LABEL = "Default date dimension"
OTHER_FACT_DATE = (
    "it belongs to a different fact table. Choose a date on the measure's own "
    "table or on a joined dimension in its fact group"
)

DateReference = tuple[str, Any]  # ("column" | "uda", id)

_SOURCE_KIND = {
    "physical_column": "column",
    "user_defined_attribute": "uda",
}


_SOURCE_FIELDS = ("source_column_id", "user_defined_attribute_id")
_DATE_FIELDS = ("date_dimension_column_id", "date_dimension_uda_id")
VARIANT_INHERITED_VALUES = (
    "default_agg", "data_type", "semi_additive_behavior",
    "semi_additive_account_column_id",
)


def _field(row: Any, name: str) -> Any:
    if isinstance(row, dict):
        return row.get(name)
    return getattr(row, name, None)


def dimension_date_reference(dimension: Any) -> Optional[DateReference]:
    column_id, uda_id = (_field(dimension, field) for field in _SOURCE_FIELDS)
    if bool(column_id) == bool(uda_id):
        return None
    return ("column", column_id) if column_id else ("uda", uda_id)


def default_date_reference(measure: Any) -> Optional[DateReference]:
    """The backing of a measure's default date dimension, or None."""
    column_id = _field(measure, "date_dimension_column_id")
    if column_id is not None:
        return ("column", column_id)
    uda_id = _field(measure, "date_dimension_uda_id")
    if uda_id is not None:
        return ("uda", uda_id)
    return None


def is_other_fact_date_table(measure_table_id: Any, date_table: Any) -> bool:
    """Keep a fact table's dates from being assigned to a different fact."""
    from shared.semantic.graph_order import is_fact_table

    return (
        measure_table_id is not None
        and date_table is not None
        and str(_field(date_table, "id")) != str(measure_table_id)
        and is_fact_table(date_table)
    )


def cross_fact_default_date_reason(
    measure: Any, *, tables: dict, columns: dict, attributes: dict,
) -> str | None:
    """Use column/attribute identity on both the draft and snapshot paths."""
    def backing_table(column_id: Any, attribute_id: Any) -> Any:
        column = columns.get(column_id) or columns.get(str(column_id))
        if column is not None:
            return _field(column, "model_table_id")
        attribute = attributes.get(attribute_id) or attributes.get(str(attribute_id))
        return _field(attribute, "table_id")

    measure_table = backing_table(*(_field(measure, field) for field in _SOURCE_FIELDS))
    date_table_id = backing_table(*(_field(measure, field) for field in _DATE_FIELDS))
    date_table = tables.get(date_table_id) or tables.get(str(date_table_id))
    if is_other_fact_date_table(measure_table, date_table):
        return f"The {SETTING_LABEL} cannot be used because {OTHER_FACT_DATE}."
    return None


def variant_date_reference(variant: Any, base: Any) -> Optional[DateReference]:
    """The date a time variant works from: its base measure's default date.

    ``base`` is the measure named by ``variant_of_measure_id``. A measure used
    as a time variant through a client hint (no stored variant row) is its own
    base.
    """
    return default_date_reference(base if base is not None else variant)


def hierarchy_date_source(hierarchy: Any) -> Optional[DateReference]:
    """The declared date a hierarchy's period levels are built on, or None."""
    config = _field(hierarchy, "date_config") or {}
    source_id = config.get("source_attribute_id")
    if source_id is None:
        return None
    kind = _SOURCE_KIND.get(
        str(config.get("source_attribute_source") or "physical_column")
    )
    if kind is None:
        return None
    return (kind, source_id)


def same_date(
    source: Optional[DateReference],
    reference: Optional[DateReference],
    joins: Iterable[Any] = (),
) -> bool:
    """Whether two date references are the same date.

    They are the same when they name the same column or attribute, or when
    both are columns and the model declares a join whose two sides are exactly
    those columns (a calendar table's date key joined to the fact date).
    """
    if source is None or reference is None:
        return False
    if source[0] == reference[0] and str(source[1]) == str(reference[1]):
        return True
    if source[0] != "column" or reference[0] != "column":
        return False
    pair = {str(source[1]), str(reference[1])}
    for join in joins or ():
        left = _field(join, "left_column_id")
        right = _field(join, "right_column_id")
        if left is not None and right is not None and {str(left), str(right)} == pair:
            return True
    return False


def date_joins(
    joins: Iterable[Any], tables: Iterable[Any], columns: Iterable[Any],
) -> list[Any]:
    """The model's joins as the date rule reads them.

    A dimension alias is a second occurrence of a table, with column rows of
    its own. A hierarchy can only be declared on the table itself. So a join
    declared on a column of an alias also stands, for this rule, for the same
    column of the table the alias is an occurrence of: a calendar that a fact
    reaches through an alias is built on the date that alias is joined to.

    The pairing stays per date: an alias joined to one date makes the
    hierarchy built on that date only, so two occurrences of one calendar
    joined to two dates give each measure the periods of its own date.
    Returns the joins given, followed by the pairs they stand for.
    """
    joins = list(joins or ())
    canonical_table = {
        str(_field(table, "id")): str(_field(table, "alias_of_table_id"))
        for table in tables or ()
        if _field(table, "alias_of_table_id") is not None
    }
    if not canonical_table:
        return joins
    by_table_and_name: dict[tuple[str, str], str] = {}
    alias_columns: list[tuple[str, str, str]] = []
    for column in columns or ():
        column_id, table_id = _field(column, "id"), _field(column, "model_table_id")
        name = _field(column, "column_name")
        if column_id is None or table_id is None or name is None:
            continue
        by_table_and_name[(str(table_id), str(name))] = str(column_id)
        if str(table_id) in canonical_table:
            alias_columns.append((str(column_id), str(table_id), str(name)))
    stands_for = {
        column_id: by_table_and_name[(canonical_table[table_id], name)]
        for column_id, table_id, name in alias_columns
        if (canonical_table[table_id], name) in by_table_and_name
    }
    implied: list[dict[str, str]] = []
    for join in joins:
        left, right = _field(join, "left_column_id"), _field(join, "right_column_id")
        if left is None or right is None:
            continue
        left, right = str(left), str(right)
        if left in stands_for or right in stands_for:
            implied.append({
                "left_column_id": stands_for.get(left, left),
                "right_column_id": stands_for.get(right, right),
            })
    return joins + implied


def hierarchy_built_on(
    hierarchy: Any, reference: Optional[DateReference], joins: Iterable[Any] = (),
) -> bool:
    """Whether a hierarchy's period levels belong to the given date."""
    return same_date(hierarchy_date_source(hierarchy), reference, joins)


def variant_base_error(variant_name: Optional[str], base: Any) -> Optional[str]:
    """Why ``base`` cannot be the base measure of a time variant, or None.

    A time comparison shifts the base measure's inputs to the comparison
    period. A plain measure (a source column or user-defined attribute) and a
    calculated measure over the same model's inputs are supported. A composite
    measure or a measure taken from another model combines facts across
    models or calendars and is refused with a clear message.
    """
    from shared.schemas.measure_kinds import is_calculated, is_composite

    if any(_field(base, field) is not None for field in _SOURCE_FIELDS):
        return None
    if is_calculated(base):
        return None
    base_name = _field(base, "name")
    subject = (
        f"Measure '{variant_name}' is a time variant of '{base_name}'. "
        if variant_name else ""
    )
    if is_composite(base) or _field(base, "cross_model_source_model_id") is not None:
        return (
            f"{subject}A time comparison of '{base_name}' is not supported: "
            "a composite or cross-model measure combines facts across models "
            "or calendars. Create the time comparison on its input measures."
        )
    return (
        f"{subject}'{base_name}' reads neither a source column nor a "
        "user-defined attribute, so a time variant of it has nothing to "
        "calculate from. Create the time variant on a measure that reads a "
        "column or an attribute, or on a calculated measure of this model."
    )


def calculation_over_variant_message(variant_names: Iterable[str]) -> str:
    """Why a calculated measure of the model cannot read a time variant.

    One text for the save check, model health and the query router. It says
    where such a calculation can be written today; it does not send the
    modeller to a time variant of the calculated measure, which is refused
    (``variant_base_error``).
    """
    names = ", ".join(f"'{name}'" for name in sorted(set(variant_names)))
    return (
        f"A calculated measure of the model cannot read a time variant "
        f"({names}): a time variant has a value only where a report gives it "
        "a period. Write the calculation where the period is known: in the "
        "report's query (for example SUM(revenue) - SUM(revenue_prior_year) "
        "grouped by a period) or as a calculated measure in Excel. The time "
        "variants themselves can be shown, filtered and sorted like any other "
        "measure."
    )


def missing_base_date_message(variant_name: str, base_name: str) -> str:
    return (
        f"Measure '{variant_name}' is a time variant of '{base_name}' and works "
        f"from the {SETTING_LABEL} of '{base_name}', which is not set. Set the "
        f"{SETTING_LABEL} on '{base_name}'."
    )


def hierarchy_mismatch_message(
    variant_name: str, base_name: str, hierarchy_name: str,
    *, has_period_date: bool = True,
) -> str:
    if not has_period_date:
        return (
            f"Measure '{variant_name}' is a time variant of '{base_name}'. Its "
            f"hierarchy '{hierarchy_name}' is not built on the {SETTING_LABEL} "
            f"of '{base_name}': the hierarchy declares no period date. Set the "
            f"period date of '{hierarchy_name}' to that date, or choose a "
            f"hierarchy built on it."
        )
    return (
        f"Measure '{variant_name}' is a time variant of '{base_name}'. Its "
        f"hierarchy '{hierarchy_name}' is not built on the {SETTING_LABEL} of "
        f"'{base_name}'. Choose a hierarchy built on that date, or change the "
        f"{SETTING_LABEL} of '{base_name}'."
    )


class VariantRowError(ValueError):
    """A stored or imported time-variant row that the rule cannot classify."""




def _same_id(left: Any, right: Any) -> bool:
    if left is None or right is None:
        return left is None and right is None
    return str(left) == str(right)


def variant_inherited_value_error(
    variant: Any, base: Any, *, value_of: Callable[[Any, str], Any] = _field,
) -> str | None:
    """Refuse declared aggregation, type or semi-additive drift from the base."""
    mismatches = [
        field for field in VARIANT_INHERITED_VALUES
        if value_of(variant, field) != value_of(base, field)
    ]
    if mismatches:
        return (
            f"Time variant {_field(variant, 'name')!r} must inherit "
            f"{', '.join(mismatches)} from base measure {_field(base, 'name')!r}."
        )
    return None


def variant_inherited_source_error(variant: Any, base: Any) -> str | None:
    """Distinguish a missing legacy reference from a contradictory source."""
    for field in _SOURCE_FIELDS:
        reference = _field(variant, field)
        if reference is not None and not _same_id(reference, _field(base, field)):
            return (
                f"Time variant {_field(variant, 'name')!r} must inherit {field} "
                f"from base measure {_field(base, 'name')!r}."
            )
    return None


def align_variant_rows(
    rows: Any, *, refuse_date_conflict: bool, refuse_disallowed_kind: bool | None = None,
) -> tuple[int, list[str]]:
    """Make every time-variant row carry what it takes from its base. In place.

    ``rows`` are the measure rows of ONE model (live rows, an import bundle,
    or a stored model version) as dictionaries with ``id``. For each time
    variant:

    * its source reference (``source_column_id`` /
      ``user_defined_attribute_id``) becomes its base measure's, so a variant
      stored without one is as usable as its siblings (Bug-10983). During
      admission an explicit contradictory reference is refused;
    * its default date (``date_dimension_column_id`` /
      ``date_dimension_uda_id``) becomes its base measure's. A variant has no
      date of its own.

    A variant-level date that differs from the base's: with
    ``refuse_date_conflict`` (an import) it is refused when the base has a
    date of its own, and dropped with a warning when the base has none; without
    it (stored rows) the base's value replaces it and the change is reported.

    ``refuse_disallowed_kind`` (default: the same as ``refuse_date_conflict``):
    a new definition coming in (an import) is refused when the base measure's
    aggregation does not allow the kind, by the save rule. A stored version of
    the model itself (a revert, or a version imported as history) is not
    refused for it: the revert is accepted, model health lists the measure as
    an error with the allowed kinds, and a query that reads it is refused
    (owner decision recorded with Bug-11019).

    Raises :class:`VariantRowError` for a variant that cannot be classified:
    its base is not among the rows, the base is itself a variant, or the base
    reads neither a source column nor a user-defined attribute.

    Returns ``(rows changed, messages)``.
    """
    if refuse_disallowed_kind is None:
        refuse_disallowed_kind = refuse_date_conflict
    records = [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
    by_id = {str(row.get("id")): row for row in records if row.get("id") is not None}
    changed = 0
    messages: list[str] = []
    for row in records:
        base_id = row.get("variant_of_measure_id")
        if row.get("variant_kind") is None or base_id is None:
            continue
        name = row.get("name")
        base = by_id.get(str(base_id))
        if base is None:
            raise VariantRowError(
                f"Time variant {name!r} names a base measure that is not in "
                "the model."
            )
        base_name = base.get("name")
        if is_time_variant(base):
            raise VariantRowError(
                f"Time variant {name!r} names {base_name!r} as its base, which "
                "is itself a time variant."
            )
        base_refusal = variant_base_error(str(name) if name else None, base)
        if base_refusal:
            raise VariantRowError(base_refusal)
        if refuse_date_conflict and (refusal := variant_inherited_source_error(row, base)):
            raise VariantRowError(refusal)
        if refuse_disallowed_kind:
            # An import applies the save rule for which time comparisons the
            # base measure's aggregation allows: the one shared owner, called
            # here, not copied (Bug-11019).
            from shared.schemas.measure_formats import variant_aggregation_error

            refusal = variant_aggregation_error(
                str(base_name), str(row.get("variant_kind")),
                base.get("default_agg"), base.get("semi_additive_behavior"),
            )
            if refusal:
                raise VariantRowError(f"Time variant {name!r} cannot be imported. {refusal}")
        own_date = [row.get(field) for field in _DATE_FIELDS]
        base_date = [base.get(field) for field in _DATE_FIELDS]
        date_differs = any(
            not _same_id(own, theirs) for own, theirs in zip(own_date, base_date)
        )
        if date_differs and any(value is not None for value in own_date):
            if any(value is not None for value in base_date):
                if refuse_date_conflict:
                    raise VariantRowError(
                        f"Time variant {name!r} carries a {SETTING_LABEL} that "
                        f"differs from its base measure {base_name!r}. A "
                        f"variant works from the {SETTING_LABEL} of its base; "
                        "remove it from the variant, or change it on the base."
                    )
                messages.append(
                    f"Time variant {name!r}: its own date was replaced by the "
                    f"{SETTING_LABEL} of {base_name!r}."
                )
            else:
                messages.append(
                    f"Time variant {name!r}: its own date was dropped because "
                    f"its base measure {base_name!r} has no {SETTING_LABEL}. "
                    f"Set the {SETTING_LABEL} on {base_name!r}."
                )
        row_changed = False
        for field in (*_SOURCE_FIELDS, *_DATE_FIELDS):
            if not _same_id(row.get(field), base.get(field)):
                row[field] = base.get(field)
                row_changed = True
        if row_changed:
            changed += 1
    return changed, messages
