"""Fact-group membership of measures and the expected-deployment check of a selected program (Bug-10470: split out of ``snapshot_resolver``)."""
from __future__ import annotations


import uuid
from collections.abc import Mapping
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    from src.semantic import snapshot_resolver

from shared.schemas.measure_kinds import is_calculated
from shared.semantic.calculated_expression import ExpressionValidationError
from shared.semantic.calculated_expression import parse_expression
from shared.semantic.graph_order import is_fact_table
from shared.semantic.model_table_alias import ModelTableAliasError, source_column_alias_occurrence
from src.ir.logical_query import UnsupportedComposedQueryError


def _composed_refusal(model_label: Any, detail: str) -> UnsupportedComposedQueryError:
    """Build a safe, typed refusal for a question across fact groups or models.

    Ordinary questions and published calculations share it, so it names no
    program the caller did not choose.
    """
    return UnsupportedComposedQueryError(
        f'Model "{model_label}" cannot answer this question: {detail}'
    )


def measure_belongs_to_fact_group(
    shape: snapshot_resolver.DeployedShape,
    measure: Any,
    fact_group_id: Any,
    *,
    model_label: Any,
    allow_parent_alias_lineage: bool = False,
) -> bool:
    """Check one measure's pinned physical lineage against one FactGroup.

    The deployed snapshot stores lineage in the existing measure forms: a
    source column, a UDA table, a variant's pinned base measure, or a parsed
    calculated-measure expression.  This helper deliberately resolves those
    forms recursively only to prove physical lineage; it does not introduce a
    second calculation or planning model.

    A measure belongs to a group only when the group binds every table of its
    lineage by id. A group that binds only a table alias of that table does
    not carry it: a measure belongs to its own fact table, and the alias layer
    never pairs its columns with the alias's by name (owner decision,
    Bug-11709). Alias families are still validated here.
    """

    def _value(row: Any, name: str) -> Any:
        if isinstance(row, Mapping):
            return row.get(name)
        return getattr(row, name, None)

    if fact_group_id is None or not str(fact_group_id).strip():
        raise _composed_refusal(model_label, "fact group id is missing")
    fact_group_key = str(fact_group_id).strip()

    fact_groups = getattr(shape, "fact_groups", None)
    if not isinstance(fact_groups, list):
        raise _composed_refusal(
            model_label, "deployed fact-group declarations are malformed"
        )
    # Receipt authorization calls this helper directly, so validate the
    # complete pinned FactGroup list before inspecting the requested measure.
    # In particular, a valid matching group must not hide a malformed sibling.
    if any(not isinstance(group, dict) for group in fact_groups):
        raise _composed_refusal(
            model_label,
            "fact group is missing or ambiguous because deployed fact-group "
            "declarations are malformed",
        )

    tables_by_id = getattr(shape, "tables_by_id", None)
    if not isinstance(tables_by_id, Mapping):
        raise _composed_refusal(model_label, "deployed source tables are malformed")

    def _table_mapping(table_key: str, missing_detail: str) -> dict[str, Any]:
        table = tables_by_id.get(table_key)
        if not isinstance(table, dict):
            raise _composed_refusal(model_label, missing_detail)
        row_id = table.get("id")
        if row_id is None or str(row_id).strip() != table_key:
            raise _composed_refusal(
                model_label,
                "table mapping key does not match its row id",
            )
        return table

    def _table_identity(table: dict[str, Any], table_key: str) -> str | None:
        family_id = table.get("alias_of_table_id")
        if family_id is not None and str(family_id).strip():
            parent_key = str(family_id).strip()
            parent = _table_mapping(
                parent_key,
                "table alias parent is missing or malformed",
            )
            parent_alias = parent.get("alias_of_table_id")
            if parent_alias is not None and str(parent_alias).strip():
                raise _composed_refusal(
                    model_label, "table alias parent cannot itself be an alias"
                )
            # Group membership is occurrence-scoped: an alias-only group must not
            # inherit every canonical measure from its parent table.
            return table_key
        if family_id is None or not str(family_id).strip():
            family_id = table.get("id") or table_key
        if family_id is None or not str(family_id).strip():
            return None
        return str(family_id).strip()

    # The group validation below reads only the deployed shape; it is kept on
    # the shape once it passes (Bug-11288). A refusal is raised on every call.
    from src.semantic.fact_group_selection import deployed_shape_memo

    memo = deployed_shape_memo(shape)
    validated_groups: list[tuple[str, frozenset[str]]] | None = (
        memo.get("membership_group_tables") if memo is not None else None
    )
    if validated_groups is None:
        validated_groups = []
        seen_group_ids: set[str] = set()
        for group in fact_groups:
            raw_group_id = group.get("id")
            group_key = str(raw_group_id).strip() if raw_group_id is not None else ""
            if not group_key:
                raise _composed_refusal(
                    model_label,
                    "fact group is missing or ambiguous: a fact group has no stable id",
                )
            if group_key in seen_group_ids:
                raise _composed_refusal(
                    model_label,
                    "fact group is missing or ambiguous: duplicate fact-group id "
                    f"{group_key}",
                )
            seen_group_ids.add(group_key)

            bindings = group.get("table_bindings")
            if not isinstance(bindings, list) or not bindings:
                raise _composed_refusal(
                    model_label, "fact group table bindings are missing or empty"
                )
            bound_table_ids: set[str] = set()
            seen_table_ids: set[str] = set()
            for binding in bindings:
                if not isinstance(binding, dict):
                    raise _composed_refusal(
                        model_label, "fact group table bindings are malformed"
                    )
                table_id = binding.get("model_table_id")
                if table_id is None or not str(table_id).strip():
                    raise _composed_refusal(
                        model_label, "fact group table binding has no model table id"
                    )
                table_key = str(table_id).strip()
                if table_key in seen_table_ids:
                    raise _composed_refusal(
                        model_label, "fact group has duplicate table bindings"
                    )
                seen_table_ids.add(table_key)
                binding_group_id = binding.get("fact_group_id")
                if (
                    binding_group_id is not None
                    and str(binding_group_id).strip() != group_key
                ):
                    raise _composed_refusal(
                        model_label,
                        "fact group table binding has the wrong fact group id",
                    )
                table = _table_mapping(
                    table_key,
                    "fact group table binding references an unknown source table",
                )
                family = _table_identity(table, table_key)
                if family is None:
                    raise _composed_refusal(
                        model_label,
                        "fact group table binding source table has no table identity",
                    )
                bound_table_ids.add(table_key)
            validated_groups.append((group_key, frozenset(bound_table_ids)))
        if memo is not None:
            memo["membership_group_tables"] = validated_groups

    matching_groups = [
        tables
        for group_key, tables in validated_groups
        if group_key == fact_group_key
    ]
    if len(matching_groups) != 1:
        raise _composed_refusal(
            model_label, "fact group is missing or ambiguous in the deployed snapshot"
        )
    bound_table_ids = matching_groups[0]

    def _source_tables(source_column_id: Any) -> set[str]:
        if source_column_id is None or not str(source_column_id).strip():
            raise _composed_refusal(model_label, "measure has no source column")
        columns_by_id = getattr(shape, "columns_by_id", None)
        source_column_key = str(source_column_id)
        source_column = (
            columns_by_id.get(source_column_key)
            if isinstance(columns_by_id, Mapping)
            else None
        )
        if not isinstance(source_column, dict):
            raise _composed_refusal(
                model_label, "measure source column is missing or malformed"
            )
        row_id = source_column.get("id")
        if row_id is None or str(row_id) != source_column_key:
            raise _composed_refusal(
                model_label,
                "measure source column mapping key does not match its row id",
            )
        source_table_id = source_column.get("model_table_id")
        if source_table_id is None or not str(source_table_id).strip():
            raise _composed_refusal(
                model_label, "measure source column has no model table"
            )
        source_table_key = str(source_table_id).strip()
        source_table = _table_mapping(
            source_table_key,
            "measure source table is missing or malformed",
        )
        source_table_identity = _table_identity(source_table, source_table_key)
        if source_table_identity is None:
            raise _composed_refusal(
                model_label, "measure source table has no table identity"
            )
        if allow_parent_alias_lineage and source_table_identity not in bound_table_ids:
            # Explicit program/route selection may bind a canonical measure through
            # a FactGroup-owned alias occurrence; generic membership remains strict.
            try:
                alias_key = source_column_alias_occurrence(
                    source_column, bound_table_ids, tables_by_id, columns_by_id.values(),
                    source_table_id=source_table_key,
                )
            except ModelTableAliasError as exc:
                raise _composed_refusal(model_label, str(exc)) from exc
            if alias_key is not None:
                return {alias_key}
        return {source_table_key}

    def _uda_tables(uda_id: Any) -> set[str]:
        if uda_id is None or not str(uda_id).strip():
            raise _composed_refusal(
                model_label, "user-defined-attribute measure has no attribute id"
            )
        uda_rows = getattr(shape, "user_defined_attribute_rows", None)
        if not isinstance(uda_rows, list):
            raise _composed_refusal(
                model_label, "deployed user-defined-attribute rows are malformed"
            )
        uda_key = str(uda_id).strip()
        matches: list[dict[str, Any]] = []
        seen_uda_ids: set[str] = set()
        for row in uda_rows:
            if not isinstance(row, dict):
                raise _composed_refusal(
                    model_label,
                    "deployed user-defined-attribute rows are malformed",
                )
            raw_row_id = row.get("id")
            row_key = str(raw_row_id).strip() if raw_row_id is not None else ""
            if not row_key:
                raise _composed_refusal(
                    model_label,
                    "user-defined-attribute row has no stable id",
                )
            if row_key in seen_uda_ids:
                raise _composed_refusal(
                    model_label,
                    f"user-defined-attribute id {row_key} is duplicated",
                )
            seen_uda_ids.add(row_key)
            if row_key == uda_key:
                matches.append(row)
        if len(matches) != 1:
            detail = "missing" if not matches else "duplicated"
            raise _composed_refusal(
                model_label,
                "user-defined-attribute measure points to a "
                f"{detail} or ambiguous pinned user-defined attribute",
            )
        table_id = matches[0].get("table_id")
        if table_id is None or not str(table_id).strip():
            raise _composed_refusal(
                model_label,
                "user-defined-attribute row has no physical table",
            )
        table_key = str(table_id).strip()
        table = _table_mapping(
            table_key,
            "user-defined-attribute table is missing or unknown",
        )
        family = _table_identity(table, table_key)
        if family is None:
            raise _composed_refusal(
                model_label,
                "user-defined-attribute table has no table identity",
            )
        return {table_key}

    def _measure_rows() -> list[Any]:
        rows = getattr(shape, "measures", None)
        if not isinstance(rows, list):
            raise _composed_refusal(model_label, "deployed measure rows are malformed")
        return rows

    def _measure_by_id(reference_id: Any) -> Any:
        if reference_id is None or not str(reference_id).strip():
            raise _composed_refusal(
                model_label, "variant measure has no stable base measure id"
            )
        reference_key = str(reference_id).strip()
        # The deployed measure rows by id, indexed once per shape (Bug-11288).
        index = memo.get("measures_by_id") if memo is not None else None
        if index is None:
            index = {}
            for row in _measure_rows():
                if _value(row, "id") is not None:
                    index.setdefault(str(_value(row, "id")).strip(), []).append(row)
            if memo is not None:
                memo["measures_by_id"] = index
        matches = list(index.get(reference_key, ()))
        if len(matches) != 1:
            detail = "missing" if not matches else "duplicated"
            raise _composed_refusal(
                model_label,
                f"variant base measure is {detail} or ambiguous in the deployed snapshot",
            )
        return matches[0]

    def _measure_by_name(name: str) -> Any:
        rows = _measure_rows()
        matches = [
            row for row in rows if _value(row, "name") == name
        ]
        if len(matches) != 1:
            detail = "unknown" if not matches else "duplicated"
            raise _composed_refusal(
                model_label,
                f"calculated measure dependency {name!r} is {detail} or ambiguous",
            )
        return matches[0]

    def _dependency_identity(row: Any) -> str:
        raw_id = _value(row, "id")
        if raw_id is None or not str(raw_id).strip():
            raise _composed_refusal(
                model_label, "measure dependency has no stable id"
            )
        return str(raw_id).strip()

    def _physical_tables(row: Any, active_ids: frozenset[str]) -> set[str]:
        variant_id = _value(row, "variant_of_measure_id")
        uda_id = _value(row, "user_defined_attribute_id")

        if variant_id is not None:
            identity = _dependency_identity(row)
            if identity in active_ids:
                raise _composed_refusal(
                    model_label, "measure dependency cycle detected"
                )
            base = _measure_by_id(variant_id)
            return _physical_tables(base, active_ids | {identity})

        if uda_id is not None:
            return _uda_tables(uda_id)

        if is_calculated(row):
            identity = _dependency_identity(row)
            if identity in active_ids:
                raise _composed_refusal(
                    model_label, "measure dependency cycle detected"
                )
            expression = _value(row, "expression")
            try:
                parsed = parse_expression(expression)
            except (ExpressionValidationError, TypeError, AttributeError, ValueError) as exc:
                raise _composed_refusal(
                    model_label,
                    f"calculated measure has an invalid expression ({exc})",
                ) from exc
            references = parsed.referenced_names
            if not references:
                raise _composed_refusal(
                    model_label,
                    "calculated measure has no measure references",
                )
            families: set[str] = set()
            next_active = active_ids | {identity}
            for reference_name in dict.fromkeys(references):
                dependency = _measure_by_name(reference_name)
                families.update(_physical_tables(dependency, next_active))
            if not families:
                raise _composed_refusal(
                    model_label,
                    "calculated measure has zero physical lineage",
                )
            return families

        return _source_tables(_value(row, "source_column_id"))

    families = _physical_tables(measure, frozenset())
    if not families:
        raise _composed_refusal(
            model_label, "measure has zero physical lineage"
        )
    return families.issubset(bound_table_ids)



def _binding_model_key(value: Any) -> str:
    """Canonicalise UUID model ids while retaining internal test identifiers."""
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, TypeError, AttributeError):
        return str(value)


def _expected_deployment_map(
    expected_deployments: Any,
    *,
    model_label: Any,
) -> dict[str, tuple[str, int]] | None:
    """Parse request assertions without treating them as serving authority."""
    if expected_deployments is None:
        return None
    if not isinstance(expected_deployments, Mapping):
        raise _composed_refusal(
            model_label, "expected deployment bindings are malformed"
        )
    entries = list(expected_deployments.items())
    result: dict[str, tuple[str, int]] = {}
    for index, (map_key, raw) in enumerate(entries):
        model_id = (
            raw.get("model_id")
            if isinstance(raw, Mapping)
            else getattr(raw, "model_id", None)
        )
        version_id = (
            raw.get("deployed_version_id")
            if isinstance(raw, Mapping)
            else getattr(raw, "deployed_version_id", None)
        )
        epoch = (
            raw.get("deploy_epoch")
            if isinstance(raw, Mapping)
            else getattr(raw, "deploy_epoch", None)
        )
        if model_id is None or version_id is None or epoch is None:
            raise _composed_refusal(
                model_label,
                f"expected deployment binding {index} is incomplete",
            )
        key = _binding_model_key(model_id)
        if not key or key in result:
            raise _composed_refusal(
                model_label,
                f"expected deployment binding {index} has a duplicate or invalid model",
            )
        if map_key is not None and _binding_model_key(map_key) != key:
            raise _composed_refusal(
                model_label,
                f"expected deployment binding {index} key does not match its model",
            )
        if isinstance(epoch, bool):
            raise _composed_refusal(
                model_label,
                f"expected deployment binding {index} has an invalid deploy epoch",
            )
        try:
            epoch_int = int(epoch)
        except (TypeError, ValueError) as exc:
            raise _composed_refusal(
                model_label,
                f"expected deployment binding {index} has an invalid deploy epoch",
            ) from exc
        if epoch_int < 0 or not str(version_id):
            raise _composed_refusal(
                model_label,
                f"expected deployment binding {index} has an invalid deployment identity",
            )
        result[key] = (str(version_id), epoch_int)
    return result


def _assert_expected_deployment(
    model: Any,
    expected: dict[str, tuple[str, int]] | None,
    *,
    model_label: Any,
) -> None:
    """Require the request assertion to match the model identity we pin."""
    if expected is None:
        return
    model_key = _binding_model_key(getattr(model, "id", None))
    expected_identity = expected.get(model_key)
    if expected_identity is None:
        raise _composed_refusal(
            model_label,
            f"expected deployment binding is missing for model {model_key}",
        )
    version_id = getattr(model, "deployed_version_id", None)
    if version_id is None:
        raise _composed_refusal(
            model_label,
            f"model {model_key} is no longer deployed",
        )
    raw_epoch = getattr(model, "deploy_epoch", None)
    if raw_epoch is None or isinstance(raw_epoch, bool):
        raise _composed_refusal(
            model_label,
            f"model {model_key} has an invalid deploy epoch",
        )
    try:
        epoch = int(raw_epoch)
    except (TypeError, ValueError) as exc:
        raise _composed_refusal(
            model_label,
            f"model {model_key} has an invalid deploy epoch",
        ) from exc
    actual_identity = (str(version_id), epoch)
    if actual_identity != expected_identity:
        raise _composed_refusal(
            model_label,
            f"deployment changed for model {model_key} between preflight and execution",
        )


def _canonical_program_uuid(
    value: Any,
    *,
    model_label: Any,
    field: str,
) -> str:
    """Normalize a declaration UUID before comparing it with pinned metadata."""
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, TypeError, AttributeError) as exc:
        raise _composed_refusal(
            model_label, f"{field} must be a valid stable UUID"
        ) from exc


def _canonical_snapshot_uuid(
    value: Any,
    *,
    model_label: Any,
    field: str,
) -> str:
    """Normalize a UUID-shaped value read from a deployed snapshot."""
    return _canonical_program_uuid(value, model_label=model_label, field=field)


def _snapshot_measure_ids(shape: snapshot_resolver.DeployedShape) -> set[str]:
    return {
        str(getattr(measure, "id", ""))
        for measure in shape.measures
        if getattr(measure, "id", None) is not None
    }


def _validate_fact_group_membership(
    shape: snapshot_resolver.DeployedShape,
    group: dict[str, Any],
    *,
    model_label: Any,
) -> tuple[set[str], int]:
    """Validate one deployed group's table-occurrence membership.

    The snapshot stores membership as table occurrences only.  The old
    binding-local role, population role and group anchor fields are not part
    of the serving contract.  This guard checks only the IDs needed to keep a
    selected group inside the deployed source graph and counts fact
    occurrences for the temporary one-fact serving boundary.
    """
    group_id = group.get("id")
    group_key = str(group_id).strip() if group_id is not None else ""
    if not group_key:
        raise UnsupportedComposedQueryError(
            f'Model "{model_label}" contains a fact group without a stable id.'
        )
    bindings = group.get("table_bindings")
    if not isinstance(bindings, list) or not bindings:
        raise UnsupportedComposedQueryError(
            f'Model "{model_label}" contains a fact group with no declared '
            "source-table bindings."
        )

    table_lookup = {
        str(table_id): table
        for table_id, table in (shape.tables_by_id or {}).items()
    }
    member_ids: set[str] = set()
    fact_occurrences = 0
    for index, binding in enumerate(bindings):
        if not isinstance(binding, dict):
            raise UnsupportedComposedQueryError(
                f'Model "{model_label}" contains a fact group with malformed '
                f"table binding {index}."
            )
        table_id = binding.get("model_table_id")
        table_key = str(table_id).strip() if table_id is not None else ""
        if not table_key:
            raise UnsupportedComposedQueryError(
                f'Model "{model_label}" contains a fact group table binding '
                f"{index} without a model table id."
            )
        if table_key in member_ids:
            raise UnsupportedComposedQueryError(
                f'Model "{model_label}" contains a fact group with duplicate '
                f"table binding {table_key}."
            )
        table = table_lookup.get(table_key)
        if table is None:
            raise UnsupportedComposedQueryError(
                f'Model "{model_label}" contains a fact group binding to '
                f"unknown source table {table_key}."
            )
        binding_group_id = binding.get("fact_group_id")
        if (
            binding_group_id is not None
            and str(binding_group_id).strip() != group_key
        ):
            raise UnsupportedComposedQueryError(
                f'Model "{model_label}" contains a fact group binding with '
                "the wrong fact group id."
            )
        member_ids.add(table_key)
        if is_fact_table(table):
            fact_occurrences += 1
    return member_ids, fact_occurrences
