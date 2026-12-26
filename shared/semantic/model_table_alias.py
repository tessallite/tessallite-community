"""Validation helpers for explicit ``ModelTable`` aliases.

An alias is a physical occurrence name, not a second semantic definition.  The
canonical row owns the model/source/physical identity and all semantic rows;
the alias row may only carry occurrence-specific columns needed by existing
join authoring endpoints.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from shared.connector_qualify import normalize_type_token


class ModelTableAliasError(ValueError):
    """Raised when an explicit alias cannot be reconciled with its canonical row."""


def _value(row: Any, name: str, default: Any = None) -> Any:
    if isinstance(row, Mapping):
        return row.get(name, default)
    return getattr(row, name, default)



def source_column_alias_occurrence(
    source_column: Any, selected_table_ids: Iterable[Any],
    tables: Mapping, columns: Iterable[Any], *, source_table_id: Any,
) -> Any | None:
    """Find the selected occurrence carrying this exact parent column."""
    source_table = tables[source_table_id]
    source_column_id = _value(source_column, "id")
    aliases = []
    for table_id in selected_table_ids:
        alias = tables.get(table_id)
        if alias is None or str(_value(alias, "alias_of_table_id") or "").strip() != str(source_table_id):
            continue
        if any(
            _value(alias, field) != _value(source_table, field)
            for field in ("source_id", "physical_name", "table_type")
        ):
            raise ModelTableAliasError("fact-group alias does not preserve source lineage")
        matches = [
            column for column in columns
            if str(_value(column, "model_table_id") or "").strip() == str(table_id)
            and str(_value(column, "alias_of_column_id") or "").strip() == str(source_column_id)
            and _value(column, "column_name") == _value(source_column, "column_name")
            and _value(column, "data_type") == _value(source_column, "data_type")
        ]
        if len(matches) == 1:
            aliases.append(table_id)
    if len(aliases) > 1:
        raise ModelTableAliasError("fact group has ambiguous alias lineage for measure")
    return aliases[0] if aliases else None


def _type_family(value: Any) -> str:
    """Return a conservative compatibility family for a persisted column type."""
    token = normalize_type_token(str(value or ""))
    if token in {"CHAR", "CHARACTER", "VARCHAR", "STRING", "TEXT"}:
        return "text"
    if token in {"BOOL", "BOOLEAN"}:
        return "boolean"
    if token in {
        "SMALLINT",
        "INT",
        "INTEGER",
        "BIGINT",
        "INT2",
        "INT4",
        "INT8",
        "INT64",
    }:
        return "integer"
    if token in {
        "DECIMAL",
        "NUMERIC",
        "NUMBER",
        "REAL",
        "FLOAT",
        "FLOAT4",
        "FLOAT8",
        "DOUBLE",
        "DOUBLE_PRECISION",
        "FLOAT64",
    }:
        return "numeric"
    if token in {"DATE"}:
        return "date"
    if token in {
        "TIME",
        "TIMETZ",
        "TIMESTAMP",
        "TIMESTAMPTZ",
        "DATETIME",
        "DATETIME2",
        "DATETIMEOFFSET",
    }:
        return "temporal"
    if token in {"JSON", "JSONB", "VARIANT", "OBJECT"}:
        return "json"
    if token in {"UUID", "UNIQUEIDENTIFIER"}:
        return "uuid"
    return token


def validate_alias_columns(
    canonical_columns: Iterable[Any],
    alias_columns: Iterable[Any] | None = None,
) -> None:
    """Validate canonical columns and, when supplied, their copied occurrence."""
    canonical_rows = list(canonical_columns)
    canonical = {str(_value(column, "id")): column for column in canonical_rows}
    if any(_value(column, "id") is None for column in canonical_rows) or len(canonical) != len(canonical_rows):
        raise ModelTableAliasError("canonical columns require unique stable ids")
    if any(_value(column, "alias_of_column_id") is not None for column in canonical_rows):
        raise ModelTableAliasError("alias source column must be canonical (no alias_of_column_id)")
    if alias_columns is None:
        return
    occurrence_rows = list(alias_columns)
    occurrence: dict[str, Any] = {}
    for column in occurrence_rows:
        source_id = _value(column, "alias_of_column_id")
        if source_id is None:
            raise ModelTableAliasError("alias column has no source column id")
        key = str(source_id)
        if key in occurrence:
            raise ModelTableAliasError("alias columns require unique source column ids")
        occurrence[key] = column
    missing = sorted(set(canonical) - set(occurrence))
    extra = sorted(set(occurrence) - set(canonical))
    if missing:
        raise ModelTableAliasError("alias is missing canonical column id(s): " + ", ".join(missing))
    if extra:
        raise ModelTableAliasError("alias contains non-canonical source column id(s): " + ", ".join(extra))
    for source_id, source in canonical.items():
        column = occurrence[source_id]
        # Identity was resolved above by id. The copied physical identifier must
        # still name that source attribute; display names are independent.
        if _value(column, "column_name") != _value(source, "column_name"):
            raise ModelTableAliasError("alias column does not copy its source column's physical name")
        expected_type = _value(source, "data_type")
        actual_type = _value(column, "data_type")
        if not str(expected_type or "").strip() or not str(actual_type or "").strip():
            raise ModelTableAliasError(f"alias source column {source_id} requires both types")
        if _type_family(expected_type) != _type_family(actual_type):
            raise ModelTableAliasError(
                f"alias source column {source_id} has incompatible type "
                f"{actual_type!r}; expected {expected_type!r}"
            )


def validate_calendar_companion(
    table: Any, columns: list, tables_by_id: Mapping, columns_by_id: Mapping,
) -> None:
    """Validate a semantic calendar occurrence's subset of physical columns.

    Its own joins and hierarchy keys must not be redirected to the spine.
    Only physical column lineage is inherited, unlike a direct table alias.
    """
    originals = []
    parent_ids = set()
    for column in columns:
        source = columns_by_id.get(str(_value(column, "alias_of_column_id")))
        parent_id = str(_value(source, "model_table_id"))
        parent = tables_by_id.get(parent_id)
        if (
            _value(table, "table_type") != "dim_detail"
            or _value(parent, "table_type") != "calendar"
            or _value(parent, "alias_of_table_id") is not None
            or not _value(table, "model_id")
            or not _value(table, "physical_name")
            or not _value(table, "source_id")
            or any(_value(table, key) != _value(parent, key) for key in (
                "model_id", "source_id", "physical_name", "calendar_table_id",
            ))
        ):
            raise ModelTableAliasError("calendar companion column requires its canonical calendar")
        originals.append(source)
        parent_ids.add(parent_id)
    if len(parent_ids) != 1:
        raise ModelTableAliasError("calendar companion columns must share one original calendar")
    validate_alias_columns(originals, columns)


def validate_alias_identity(alias: Any, canonical: Any) -> None:
    """Validate the direct, same-model/source/physical alias relationship."""
    if canonical is None:
        raise ModelTableAliasError("canonical ModelTable was not found")
    if _value(canonical, "alias_of_table_id") is not None:
        raise ModelTableAliasError("an alias must reference a canonical ModelTable")
    canonical_id = _value(canonical, "id")
    alias_parent_id = _value(alias, "alias_of_table_id")
    if (
        canonical_id is None
        or alias_parent_id is None
        or str(alias_parent_id) != str(canonical_id)
    ):
        raise ModelTableAliasError(
            "an alias must reference the supplied canonical ModelTable directly"
        )
    missing = [
        label
        for field, label in (
            ("model_id", "model"),
            ("source_id", "source"),
            ("physical_name", "physical table"),
            ("table_type", "table type"),
        )
        if _value(alias, field) is None or _value(canonical, field) is None
    ]
    if missing:
        raise ModelTableAliasError(
            "alias and canonical table require identity fields: " + ", ".join(missing)
        )
    for field, label in (
        ("model_id", "model"),
        ("source_id", "source"),
        ("physical_name", "physical table"),
        ("table_type", "table type"),
    ):
        if _value(alias, field) != _value(canonical, field):
            raise ModelTableAliasError(
                f"alias does not match its canonical table for {label}"
            )


def _id_token(value: Any) -> str | None:
    """Use one comparison key for UUID and snapshot-string identifiers."""
    return None if value is None else str(value)


def _index_rows(rows: Mapping[Any, Any], label: str) -> dict[str, Any]:
    """Index graph rows by their stable id without changing the input map."""
    indexed: dict[str, Any] = {}
    for map_key, row in rows.items():
        row_id = _value(row, "id")
        if row_id is None:
            raise ModelTableAliasError(f"{label} rows require stable ids")
        token = _id_token(row_id)
        if token != _id_token(map_key):
            raise ModelTableAliasError(
                f"{label} map key {map_key!r} does not match row id {row_id!r}"
            )
        if token in indexed:
            raise ModelTableAliasError(f"{label} map contains duplicate id {token}")
        indexed[token] = row
    return indexed


def _columns_for_table(
    columns_by_table_id: Mapping[str, list[Any]], table_id: Any,
) -> list[Any]:
    """Return the original column objects owned by one table occurrence."""
    return columns_by_table_id.get(_id_token(table_id), [])


def _index_column_rows(
    columns_by_id: Mapping[Any, Any],
) -> dict[str, list[Any]]:
    """Validate column-map identity and group original rows by table id."""
    by_table_id: dict[str, list[Any]] = {}
    seen_ids: set[str] = set()
    for map_key, column in columns_by_id.items():
        column_id = _value(column, "id")
        table_id = _value(column, "model_table_id")
        if column_id is None or table_id is None:
            raise ModelTableAliasError(
                "ModelColumn rows require stable ids and table ids"
            )
        column_token = _id_token(column_id)
        if column_token != _id_token(map_key):
            raise ModelTableAliasError(
                "ModelColumn map key does not match its row id"
            )
        if column_token in seen_ids:
            raise ModelTableAliasError(
                f"ModelColumn map contains duplicate id {column_token}"
            )
        seen_ids.add(column_token)
        by_table_id.setdefault(_id_token(table_id), []).append(column)
    return by_table_id


def _index_columns(columns: Iterable[Any], label: str) -> dict[str, Any]:
    """Index selected occurrence columns and reject ambiguous physical leaves."""
    by_name: dict[str, Any] = {}
    by_id: dict[str, Any] = {}
    for column in columns:
        column_id = _value(column, "id")
        name = _value(column, "column_name")
        if column_id is None or name is None or not str(name).strip():
            raise ModelTableAliasError(
                f"{label} columns require stable ids and names"
            )
        name_key = str(name)
        id_key = str(column_id)
        if name_key in by_name and by_name[name_key] is not column:
            raise ModelTableAliasError(
                f"{label} columns must have unique names"
            )
        if id_key in by_id and by_id[id_key] is not column:
            raise ModelTableAliasError(
                f"{label} columns must have unique ids"
            )
        by_name[name_key] = column
        by_id[id_key] = column
    return by_id


def resolve_selected_table_occurrences(
    tables_by_id: Mapping[Any, Any],
    columns_by_id: Mapping[Any, Any],
    selected_table_ids: Iterable[Any],
) -> tuple[dict[Any, Any], dict[Any, Any]]:
    """Resolve canonical semantic ids to one selected physical occurrence.

    The returned tuple is ``(columns, tables)``.  ``columns`` maps each
    canonical column id to the original column object on the selected
    occurrence; ``tables`` maps each canonical table id to the selected table
    occurrence.  A canonical occurrence maps to itself.  An alias is validated
    against its direct canonical table and its source-id-linked, compatible-type
    columns before the request-local maps are built.

    The graph objects and caller-owned mappings are never mutated.  This
    resolves unqualified inherited canonical leaves; callers that already
    carry a qualified occurrence reference keep that identity outside this
    helper.  Selecting two occurrences from one canonical family is ambiguous
    even when one is the canonical row and the other is an alias, so the
    resolver fails closed.
    """
    if not isinstance(tables_by_id, Mapping) or not isinstance(columns_by_id, Mapping):
        raise ModelTableAliasError(
            "table and column inputs must be id-to-row mappings"
        )

    table_index = _index_rows(tables_by_id, "ModelTable")
    columns_by_table_id = _index_column_rows(columns_by_id)
    resolved_columns: dict[Any, Any] = {}
    resolved_tables: dict[Any, Any] = {}
    seen_families: set[str] = set()

    for selected_id in selected_table_ids:
        selected_token = _id_token(selected_id)
        if selected_token is None:
            raise ModelTableAliasError("selected ModelTable ids must be present")
        occurrence = table_index.get(selected_token)
        if occurrence is None:
            raise ModelTableAliasError(
                f"selected ModelTable {selected_token} was not found"
            )
        occurrence_id = _value(occurrence, "id")
        if occurrence_id is None:
            raise ModelTableAliasError(
                f"selected ModelTable {selected_token} requires a stable id"
            )

        parent_id = _value(occurrence, "alias_of_table_id")
        if parent_id is None:
            canonical = occurrence
        else:
            canonical = table_index.get(_id_token(parent_id))
            validate_alias_identity(occurrence, canonical)

        canonical_id = _value(canonical, "id")
        family_token = _id_token(canonical_id)
        if family_token is None:
            raise ModelTableAliasError(
                "selected canonical ModelTable requires a stable id"
            )
        if family_token in seen_families:
            raise ModelTableAliasError(
                "selected table occurrences contain more than one occurrence "
                f"of canonical ModelTable {family_token}"
            )

        canonical_columns = _columns_for_table(columns_by_table_id, canonical_id)
        occurrence_columns = _columns_for_table(
            columns_by_table_id, occurrence_id
        )
        if parent_id is not None:
            validate_alias_columns(canonical_columns, occurrence_columns)

        canonical_by_id = _index_columns(
            canonical_columns, f"canonical ModelTable {family_token}"
        )
        _index_columns(occurrence_columns, f"selected ModelTable {selected_token}")
        occurrence_by_source_id = {
            str(_value(column, "alias_of_column_id")): column
            for column in occurrence_columns
        } if parent_id is not None else canonical_by_id
        for source_id, canonical_column in canonical_by_id.items():
            resolved_columns[_value(canonical_column, "id")] = occurrence_by_source_id[source_id]

        resolved_tables[canonical_id] = occurrence
        seen_families.add(family_token)

    return resolved_columns, resolved_tables


__all__ = [
    "ModelTableAliasError",
    "resolve_selected_table_occurrences",
    "validate_alias_columns",
    "validate_alias_identity",
    "validate_calendar_companion",
]


def columns_on_selected_occurrences(
    tables_by_id: Mapping[Any, Any],
    columns_by_id: Mapping[Any, Any],
    selected_table_ids: Iterable[Any],
    columns: Iterable[Any],
) -> list[Any]:
    """The given column rows, each placed on the selected occurrence of its table.

    A dimension keeps its canonical column while a fact group reaches the
    table through an alias. Every consumer that judges join paths for a chosen
    fact group must see the column on that alias, as the source query does.
    Columns outside the selection are returned unchanged.
    """
    from types import SimpleNamespace

    resolved, _tables = resolve_selected_table_occurrences(tables_by_id, columns_by_id, selected_table_ids)
    selected = {str(column_id): row for column_id, row in resolved.items()}  # ids may be UUIDs or text
    return [
        SimpleNamespace(**{**vars(column), "model_table_id": _value(selected[str(column.id)], "model_table_id")})
        if str(column.id) in selected else column
        for column in columns
    ]


def normalize_legacy_alias_column_ids(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Read older snapshots through their explicit qualified parent identities.

    New snapshots must persist source ids. Only the older snapshot decoder may
    fill missing links, from that snapshot's own parent-table/column pair.
    The earlier calendar-caption v15 and branch-v16 formats predate column
    identities. Their serializers omitted the identity key on every column.
    """
    version = int(snapshot.get("schema_version") or 0)
    unlinked_branch_format = version in (15, 16) and not any(
        isinstance(row, dict) and "alias_of_column_id" in row
        for row in snapshot.get("columns", []) or []
    )
    if (version >= 15 and not unlinked_branch_format) or "columns" not in snapshot:
        return snapshot
    tables = {str(row.get("id")): row for row in snapshot.get("tables", []) or []
              if isinstance(row, dict) and row.get("id") is not None}
    columns = [dict(row) if isinstance(row, dict) else row
               for row in snapshot.get("columns", []) or []]
    qualified: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in columns:
        if isinstance(row, dict):
            qualified.setdefault((str(row.get("model_table_id")), str(row.get("column_name"))), []).append(row)
    for row in columns:
        if not isinstance(row, dict) or row.get("alias_of_column_id") is not None:
            continue
        table = tables.get(str(row.get("model_table_id")), {})
        parent_id = table.get("alias_of_table_id")
        if parent_id is None:
            continue
        sources = qualified.get((str(parent_id), str(row.get("column_name"))), [])
        if len(sources) == 1 and sources[0].get("id") is not None:
            row["alias_of_column_id"] = sources[0]["id"]
    return {**snapshot, "columns": columns}
