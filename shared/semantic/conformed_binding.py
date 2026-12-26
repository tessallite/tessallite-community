"""Structural resolution of one conformed dimension binding from snapshot data.

A shared calculation declares, per operand, which conformed dimension binding
aligns its rows and at which grain. This module is the one rule that decides
whether such a binding is usable in a model version: the pinned binding row
belongs to the operand's model, fact group and conformed identity; it names
exactly one Dimension whose key column is present; and a coarser grain has a
unique hierarchy roll-up to a Dimension on the coarser key. The query router
applies it to the deployed snapshot at run time; the model service applies it
to saved, imported and published model versions, so all of them refuse the
same bindings.
"""
from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

from shared.db.runtime_workarea_contracts import type_kind
from shared.type_family import NUMERIC, type_family


class ConformedBindingError(ValueError):
    """A conformed binding cannot be used in this model version."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


def canonical_conformed_key_type(data_type: str | None) -> str | None:
    if not data_type:
        return None
    try:
        _, canonical = type_kind(data_type)
    except ValueError:
        return None
    return canonical


def conformed_key_kind(data_type: str | None) -> str | None:
    """Use serving types, allowing compatible numeric widths and precision."""
    canonical = canonical_conformed_key_type(data_type)
    return NUMERIC if canonical and type_family(canonical) == NUMERIC else canonical


def _uuid(value: Any, field: str) -> str:
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, TypeError, AttributeError) as exc:
        raise ConformedBindingError(f"{field} must be a valid stable UUID") from exc


def index_conformed_bindings(raw_conformed_dimensions: Any) -> dict[str, dict[str, Any]]:
    """Index snapshot bindings by canonical id; a duplicated id is poisoned."""
    bindings_by_id: dict[str, dict[str, Any]] = {}
    if not isinstance(raw_conformed_dimensions, list):
        return bindings_by_id
    for identity in raw_conformed_dimensions:
        if not isinstance(identity, dict):
            continue
        bindings = identity.get("bindings")
        if not isinstance(bindings, list):
            continue
        for binding in bindings:
            if not isinstance(binding, dict) or not binding.get("id"):
                continue
            # Copy the identity metadata onto each binding so consumers do
            # not have to fall back to a live project query. Duplicate
            # binding ids are kept as poisoned (refused by the resolver)
            # instead of allowing order-dependent last-writer wins.
            try:
                binding_id = str(uuid.UUID(str(binding["id"])))
            except (ValueError, TypeError, AttributeError):
                # An invalid stable binding id cannot be safely indexed;
                # leave it absent so the resolver fails closed.
                continue
            if binding_id in bindings_by_id:
                bindings_by_id[binding_id] = {}
                continue
            bindings_by_id[binding_id] = {
                **binding,
                "conformed_dimension_id": str(
                    binding.get("conformed_dimension_id") or identity.get("id") or ""
                ),
                # The identity name is the shared output key; the column type
                # comes from Dimension.source_column_id at resolve time.
                "conformed_dimension_name": identity.get("name"),
            }
    return bindings_by_id


def snapshot_binding_shape(snapshot: dict[str, Any]) -> SimpleNamespace:
    """Index one model snapshot as the query router's deployed shape does."""
    from shared.semantic.model_table_alias import normalize_legacy_alias_column_ids

    snapshot = normalize_legacy_alias_column_ids(snapshot)

    def by_id(family: str) -> dict[str, dict[str, Any]]:
        return {
            str(row["id"]): row for row in snapshot.get(family) or []
            if isinstance(row, dict) and row.get("id")
        }

    raw_fact_groups = snapshot.get("fact_groups")
    return SimpleNamespace(
        dimensions_by_id={
            key: SimpleNamespace(**row) for key, row in by_id("dimensions").items()
        },
        columns_by_id=by_id("columns"),
        tables_by_id=by_id("tables"),
        hierarchy_rows=snapshot.get("hierarchies") or [],
        conformed_dimensions=[
            identity for identity in snapshot.get("conformed_dimensions") or []
            if isinstance(identity, dict)
        ],
        conformed_bindings_by_id=index_conformed_bindings(snapshot.get("conformed_dimensions")),
        fact_groups=(
            [] if raw_fact_groups is None
            else list(raw_fact_groups) if isinstance(raw_fact_groups, list)
            else [raw_fact_groups]
        ),
    )


@dataclass(frozen=True, slots=True)
class ResolvedConformedBinding:
    """Validated exact-grain binding resolved entirely from a deployed shape."""

    conformed_dimension_id: str
    binding_id: str
    dimension_id: str
    grain_rank: int
    key_column_id: str
    key_column_name: str
    key_data_type: str
    key_table_id: str
    semantic_key: str
    dimension_name: str
    model_id: str
    fact_group_id: str
    compatibility: str


def prove_hierarchy_rollup(
    shape: Any,
    *,
    key_column_id: str,
    grain_rank: int,
    binding_uuid: str,
) -> str:
    """Return the unique coarser HierarchyLevel key for program grain_rank > 0.

    Hierarchy ordinals increase toward finer grains (Year=0, Month=1). A program
    grain_rank of N means N steps coarser than the bound dimension's key level.
    Callers must group the child by a Dimension whose source is this coarser
    key — labeling alone is not enough for finer-to-coarser values.
    """
    matches: list[tuple[str, str]] = []
    for hierarchy in getattr(shape, "hierarchy_rows", ()) or []:
        if not isinstance(hierarchy, dict):
            continue
        hierarchy_id = hierarchy.get("id")
        levels = hierarchy.get("levels") or []
        if not isinstance(levels, list) or not levels:
            continue
        ordinals_by_key: dict[str, int] = {}
        keys_by_ordinal: dict[int, str] = {}
        for level in levels:
            if not isinstance(level, dict):
                continue
            source = str(level.get("key_attribute_source") or "").strip()
            if source != "physical_column":
                continue
            try:
                level_key = _uuid(
                    level.get("key_attribute_id"), f"hierarchy level key for binding {binding_uuid}"
                )
            except ConformedBindingError:
                continue
            ordinal = level.get("ordinal")
            if isinstance(ordinal, bool) or not isinstance(ordinal, int) or ordinal < 0:
                raise ConformedBindingError(
                    f"conformed binding {binding_uuid} hierarchy level ordinal is invalid"
                )
            if level_key in ordinals_by_key and ordinals_by_key[level_key] != ordinal:
                raise ConformedBindingError(
                    f"conformed binding {binding_uuid} hierarchy key ordinals disagree"
                )
            if ordinal in keys_by_ordinal and keys_by_ordinal[ordinal] != level_key:
                raise ConformedBindingError(
                    f"conformed binding {binding_uuid} hierarchy ordinals disagree"
                )
            ordinals_by_key[level_key] = ordinal
            keys_by_ordinal[ordinal] = level_key
        native = ordinals_by_key.get(key_column_id)
        if native is None:
            continue
        target = native - grain_rank
        coarser_key = keys_by_ordinal.get(target)
        if coarser_key is None:
            continue
        matches.append((str(hierarchy_id), coarser_key))
    if len(matches) != 1:
        raise ConformedBindingError(
            f"conformed binding {binding_uuid} grain_rank {grain_rank} has no "
            "unique hierarchy roll-up proof"
        )
    return matches[0][1]


def dimension_for_source_column(
    shape: Any,
    *,
    source_column_id: str,
    binding_uuid: str,
) -> Any:
    """Require exactly one Dimension whose key is ``source_column_id``."""
    matches: list[Any] = []
    for key, dimension in getattr(shape, "dimensions_by_id", {}).items():
        try:
            dimension_id = _uuid(
                getattr(dimension, "id", None),
                f"conformed binding {binding_uuid} roll-up dimension id"
            )
            index_id = _uuid(key, f"conformed binding {binding_uuid} roll-up dimension index")
            source_id = _uuid(
                getattr(dimension, "source_column_id", None),
                f"conformed binding {binding_uuid} roll-up dimension source"
            )
        except ConformedBindingError:
            continue
        if dimension_id == index_id and source_id == source_column_id:
            matches.append(dimension)
    if len(matches) != 1:
        raise ConformedBindingError(
            f"conformed binding {binding_uuid} grain_rank requires a unique "
            "Dimension on the coarser hierarchy key"
        )
    return matches[0]


def resolve_conformed_binding(
    *,
    shape: Any,
    model_id: str,
    fact_group_id: str,
    conformed_dimension_id: Any,
    binding_id: Any,
    grain_rank: Any,
) -> ResolvedConformedBinding:
    """Resolve one conformed binding from C3 authorities.

    Project identity + FactGroupDimensionBinding declare participation only.
    Dimension.source_column_id, ModelColumn, HierarchyLevel and the caller's
    grain_rank decide key, type and exact-versus-rollup behavior. Duplicate
    binding fields (key_column_id, authored type, semantic_key, compatibility)
    are not required on the pinned binding row.
    """
    canonical_model_id = _uuid(model_id, "operand model id")
    canonical_fact_group_id = _uuid(fact_group_id, "operand fact-group id")
    try:
        conformed_id = str(uuid.UUID(str(conformed_dimension_id)))
        binding_uuid = str(uuid.UUID(str(binding_id)))
        if not isinstance(grain_rank, int) or isinstance(grain_rank, bool) or grain_rank < 0:
            raise ValueError
    except (ValueError, TypeError, AttributeError) as exc:
        raise ConformedBindingError(
            "conformed binding has invalid stable identity"
        ) from exc
    pinned = getattr(shape, "conformed_bindings_by_id", {}).get(binding_uuid)
    if not isinstance(pinned, dict) or not pinned:
        raise ConformedBindingError(
            f"pinned conformed binding {binding_uuid} is missing or poisoned"
        )
    if (
        _uuid(pinned.get("id"), f"conformed binding {binding_uuid} id") != binding_uuid
        or _uuid(
            pinned.get("model_id"), f"conformed binding {binding_uuid} model id"
        ) != canonical_model_id
        or _uuid(
            pinned.get("fact_group_id"), f"conformed binding {binding_uuid} fact-group id"
        ) != canonical_fact_group_id
        or _uuid(
            pinned.get("conformed_dimension_id"),
            f"conformed binding {binding_uuid} conformed dimension id"
        ) != conformed_id
    ):
        raise ConformedBindingError(
            f"pinned conformed binding {binding_uuid} does not match its declared scope"
        )
    dimension_id = _uuid(
        pinned.get("dimension_id"), f"conformed binding {binding_uuid} dimension id"
    )
    dimensions = []
    for key, dimension in getattr(shape, "dimensions_by_id", {}).items():
        if (
            _uuid(key, f"conformed binding {binding_uuid} dimension index")
            == dimension_id
            and _uuid(
                getattr(dimension, "id", None), f"conformed binding {binding_uuid} dimension row id"
            )
            == dimension_id
        ):
            dimensions.append(dimension)
    if len(dimensions) != 1:
        raise ConformedBindingError(
            f"conformed binding {binding_uuid} dimension is missing or duplicated"
        )
    dimension = dimensions[0]
    # C3: key comes from the bound Dimension, not a duplicate binding column.
    key_column_id = _uuid(
        getattr(dimension, "source_column_id", None),
        f"conformed binding {binding_uuid} dimension source column id"
    )
    matching_columns = []
    for key, column in getattr(shape, "columns_by_id", {}).items():
        if not isinstance(column, dict):
            continue
        column_id = _uuid(column.get("id", key), f"conformed binding {binding_uuid} key column id")
        key_id = _uuid(key, f"conformed binding {binding_uuid} key column index")
        if column_id == key_column_id and key_id == key_column_id:
            matching_columns.append(column)
    if len(matching_columns) != 1:
        raise ConformedBindingError(
            f"conformed binding {binding_uuid} key column is missing or duplicated"
        )
    key_column = matching_columns[0]
    key_name = key_column.get("column_name")
    key_table_id_raw = key_column.get("model_table_id")
    key_data_type = key_column.get("data_type")
    if (
        not isinstance(key_name, str) or not key_name.strip()
        or not isinstance(key_table_id_raw, str) or not key_table_id_raw
        or not isinstance(key_data_type, str) or not key_data_type.strip()
    ):
        raise ConformedBindingError(
            f"conformed binding {binding_uuid} key column metadata is malformed"
        )
    key_table_id = _uuid(key_table_id_raw, f"conformed binding {binding_uuid} key table id")
    identity = [
        item
        for item in getattr(shape, "conformed_dimensions", ())
        if isinstance(item, dict)
        and _uuid(item.get("id"), "deployed conformed dimension id") == conformed_id
    ]
    if len(identity) != 1:
        raise ConformedBindingError(
            f"pinned conformed dimension {conformed_id} is missing or duplicated"
        )
    # C3: project identity name is the shared output identity; authored
    # semantic_key / data_type duplicates were removed from the schema.
    semantic_key = identity[0].get("name")
    if not isinstance(semantic_key, str) or not semantic_key.strip():
        raise ConformedBindingError(
            f"pinned conformed dimension {conformed_id} metadata is malformed"
        )
    try:
        _key_kind, canonical_key_type = type_kind(key_data_type)
    except ValueError as exc:
        raise ConformedBindingError(
            f"conformed binding {binding_uuid} key type is unsupported"
        ) from exc
    groups = []
    for group in shape.fact_groups:
        if not isinstance(group, dict):
            continue
        if _uuid(group.get("id"), "deployed fact-group id") == canonical_fact_group_id:
            groups.append(group)
    if len(groups) != 1 or not isinstance(groups[0].get("table_bindings"), list):
        raise ConformedBindingError(
            f"operand fact group {fact_group_id} table membership is malformed"
        )
    selected_table_ids: list[str] = []
    for table_binding in groups[0]["table_bindings"]:
        if not isinstance(table_binding, dict):
            raise ConformedBindingError(
                f"operand fact group {fact_group_id} table membership is malformed"
            )
        selected_table_ids.append(
            _uuid(
                table_binding.get("model_table_id"),
                f"fact-group {canonical_fact_group_id} table id"
            )
        )
    # Direct canonical membership: the selected group binds the Dimension's
    # own key table. Alias remapping is unnecessary.
    if key_table_id in selected_table_ids:
        selected_key_column_id = key_column_id
        selected_key_table_id = key_table_id
        selected_key_name = key_name.strip()
        selected_key_type = canonical_key_type
    else:
        # Canonical Dimension.source_column_id may live on the canonical table
        # while the selected group only binds an alias occurrence. Reuse the
        # shared alias leaf resolver so semantic identity stays canonical and
        # the physical key is the selected occurrence's compatible column.
        try:
            from shared.semantic.model_table_alias import (
                ModelTableAliasError,
                resolve_selected_table_occurrences,
            )
            occurrence_columns, _occurrence_tables = resolve_selected_table_occurrences(
                getattr(shape, "tables_by_id", {}),
                getattr(shape, "columns_by_id", {}),
                selected_table_ids,
            )
        except ModelTableAliasError as exc:
            raise ConformedBindingError(
                f"conformed binding {binding_uuid} key table is not in its fact group"
            ) from exc
        occurrence_column = None
        for canonical_id, column in occurrence_columns.items():
            if str(canonical_id).strip() == str(key_column_id).strip():
                occurrence_column = column
                break
        if not isinstance(occurrence_column, Mapping):
            raise ConformedBindingError(
                f"conformed binding {binding_uuid} key table is not in its fact group"
            )
        occurrence_column_id = _uuid(
            occurrence_column.get("id"), f"conformed binding {binding_uuid} selected key column id"
        )
        occurrence_table_id = _uuid(
            occurrence_column.get("model_table_id"),
            f"conformed binding {binding_uuid} selected key table id"
        )
        occurrence_name = occurrence_column.get("column_name")
        occurrence_type = occurrence_column.get("data_type")
        if (
            not isinstance(occurrence_name, str) or not occurrence_name.strip()
            or occurrence_name.strip().casefold() != key_name.strip().casefold()
            or not isinstance(occurrence_type, str) or not occurrence_type.strip()
        ):
            raise ConformedBindingError(
                f"conformed binding {binding_uuid} selected key column is incompatible"
            )
        try:
            _occ_kind, occurrence_canonical_type = type_kind(occurrence_type)
        except ValueError as exc:
            raise ConformedBindingError(
                f"conformed binding {binding_uuid} selected key type is unsupported"
            ) from exc
        if occurrence_canonical_type != canonical_key_type:
            raise ConformedBindingError(
                f"conformed binding {binding_uuid} selected key type disagrees with "
                "the canonical Dimension"
            )
        # Hierarchy proof stays on the canonical key; emit the selected
        # occurrence for child grouping/alignment SQL.
        selected_key_column_id = occurrence_column_id
        selected_key_table_id = occurrence_table_id
        selected_key_name = occurrence_name.strip()
        selected_key_type = occurrence_canonical_type
    dimension_name = str(getattr(dimension, "name", "") or "").strip()
    if not dimension_name:
        raise ConformedBindingError(
            f"conformed binding {binding_uuid} dimension has no semantic name"
        )
    # Exact at the bound dimension's native grain (program grain_rank 0).
    # Coarser ranks rematerialize the child key onto the proven HierarchyLevel
    # column and require a unique Dimension on that coarser key so GROUP BY
    # emits real finer-to-coarser values (not only a roll-up label).
    if grain_rank == 0:
        compatibility = "exact"
    else:
        coarser_key_column_id = prove_hierarchy_rollup(
            shape,
            key_column_id=key_column_id,
            grain_rank=grain_rank,
            binding_uuid=binding_uuid,
        )
        coarser_dimension = dimension_for_source_column(
            shape,
            source_column_id=coarser_key_column_id,
            binding_uuid=binding_uuid,
        )
        coarser_dimension_id = _uuid(
            getattr(coarser_dimension, "id", None),
            f"conformed binding {binding_uuid} coarser dimension id"
        )
        coarser_dimension_name = str(
            getattr(coarser_dimension, "name", "") or ""
        ).strip()
        if not coarser_dimension_name:
            raise ConformedBindingError(
                f"conformed binding {binding_uuid} coarser dimension has no semantic name"
            )
        matching_coarser = []
        for key, column in getattr(shape, "columns_by_id", {}).items():
            if not isinstance(column, dict):
                continue
            column_id = _uuid(
                column.get("id", key), f"conformed binding {binding_uuid} coarser key column id"
            )
            key_id = _uuid(key, f"conformed binding {binding_uuid} coarser key column index")
            if column_id == coarser_key_column_id and key_id == coarser_key_column_id:
                matching_coarser.append(column)
        if len(matching_coarser) != 1:
            raise ConformedBindingError(
                f"conformed binding {binding_uuid} coarser key column is missing or duplicated"
            )
        coarser_column = matching_coarser[0]
        coarser_name = coarser_column.get("column_name")
        coarser_table_raw = coarser_column.get("model_table_id")
        coarser_type_raw = coarser_column.get("data_type")
        if (
            not isinstance(coarser_name, str) or not coarser_name.strip()
            or not isinstance(coarser_table_raw, str) or not coarser_table_raw
            or not isinstance(coarser_type_raw, str) or not coarser_type_raw.strip()
        ):
            raise ConformedBindingError(
                f"conformed binding {binding_uuid} coarser key metadata is malformed"
            )
        coarser_table_id = _uuid(
            coarser_table_raw, f"conformed binding {binding_uuid} coarser key table id"
        )
        try:
            _ck, coarser_canonical_type = type_kind(coarser_type_raw)
        except ValueError as exc:
            raise ConformedBindingError(
                f"conformed binding {binding_uuid} coarser key type is unsupported"
            ) from exc
        if coarser_table_id in selected_table_ids:
            selected_key_column_id = coarser_key_column_id
            selected_key_table_id = coarser_table_id
            selected_key_name = coarser_name.strip()
            selected_key_type = coarser_canonical_type
        else:
            try:
                from shared.semantic.model_table_alias import (
                    ModelTableAliasError,
                    resolve_selected_table_occurrences,
                )
                occurrence_columns, _occurrence_tables = resolve_selected_table_occurrences(
                    getattr(shape, "tables_by_id", {}),
                    getattr(shape, "columns_by_id", {}),
                    selected_table_ids,
                )
            except ModelTableAliasError as exc:
                raise ConformedBindingError(
                    f"conformed binding {binding_uuid} coarser key table is not in its fact group"
                ) from exc
            occurrence_column = None
            for canonical_id, column in occurrence_columns.items():
                if str(canonical_id).strip() == str(coarser_key_column_id).strip():
                    occurrence_column = column
                    break
            if not isinstance(occurrence_column, Mapping):
                raise ConformedBindingError(
                    f"conformed binding {binding_uuid} coarser key table is not in its fact group"
                )
            selected_key_column_id = _uuid(
                occurrence_column.get("id"),
                f"conformed binding {binding_uuid} selected coarser key column id"
            )
            selected_key_table_id = _uuid(
                occurrence_column.get("model_table_id"),
                f"conformed binding {binding_uuid} selected coarser key table id"
            )
            occurrence_name = occurrence_column.get("column_name")
            occurrence_type = occurrence_column.get("data_type")
            if (
                not isinstance(occurrence_name, str) or not occurrence_name.strip()
                or occurrence_name.strip().casefold() != coarser_name.strip().casefold()
                or not isinstance(occurrence_type, str) or not occurrence_type.strip()
            ):
                raise ConformedBindingError(
                    f"conformed binding {binding_uuid} selected coarser key is incompatible"
                )
            try:
                _occ_kind, occurrence_canonical_type = type_kind(occurrence_type)
            except ValueError as exc:
                raise ConformedBindingError(
                    f"conformed binding {binding_uuid} selected coarser key type is unsupported"
                ) from exc
            if occurrence_canonical_type != coarser_canonical_type:
                raise ConformedBindingError(
                    f"conformed binding {binding_uuid} selected coarser key type disagrees"
                )
            selected_key_name = occurrence_name.strip()
            selected_key_type = occurrence_canonical_type
        dimension_id = coarser_dimension_id
        dimension_name = coarser_dimension_name
        compatibility = "rollup"
    return ResolvedConformedBinding(
        conformed_dimension_id=conformed_id,
        binding_id=binding_uuid,
        dimension_id=dimension_id,
        grain_rank=grain_rank,
        key_column_id=selected_key_column_id,
        key_column_name=selected_key_name,
        key_data_type=selected_key_type,
        key_table_id=selected_key_table_id,
        semantic_key=semantic_key.strip(),
        dimension_name=dimension_name,
        model_id=canonical_model_id,
        fact_group_id=canonical_fact_group_id,
        compatibility=compatibility,
    )
