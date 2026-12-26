"""B15 / F-013-01 — deploy pins the served snapshot (gate G1 Option A).

Business contract: a deployed model serves its DEPLOYED snapshot, not the
live draft. A draft edit to a measure expression must NOT reach BI clients
until the next Deploy.

These tests assert the binder resolves the pinned shape (from the deployed
version's snapshot_json) rather than the live tables, and that the
snapshot resolver hydrates measures/dimensions/hidden-columns faithfully
from a snapshot dict.
"""
from __future__ import annotations

import inspect
import re
import sys
import types
import uuid
from unittest.mock import AsyncMock, patch

import pytest


_SHARED_DB_SESSION = sys.modules.get("shared.db.session")
_POLLUTED = _SHARED_DB_SESSION is not None and getattr(
    _SHARED_DB_SESSION, "__file__", None
) is None

pytestmark = pytest.mark.skipif(
    _POLLUTED,
    reason="sys.modules polluted by another test; run this file alone",
)

from src.ir.logical_query import LogicalQuery, UnsupportedComposedQueryError
from src.semantic import snapshot_resolver
from src.semantic.snapshot_resolver import (
    DeployedShape,
    ensure_deployed_query_execution_supported,
    ensure_fact_group_execution_supported,
    hierarchy_level_dimensions_from_snapshot,
    resolve_conformed_binding,
    resolve_deployed_shape,
)


def _lq(measures=None, dims=None, *, model_slug="m") -> LogicalQuery:
    return LogicalQuery(
        model_id="model-1",
        protocol="jdbc",
        raw_query=f"SELECT revenue FROM {model_slug}",
        requested_measures=measures or ["revenue"],
        requested_dimensions=dims or [],
        filters=[],
        grain=[],
        order_by=[],
        limit=None,
        offset=None,
        query_fingerprint="fp",
    )


def _fact_group(group_id: str, *table_ids: str) -> dict:
    return {
        "id": group_id,
        "table_bindings": [
            {"model_table_id": table_id} for table_id in table_ids
        ],
    }


def test_bug_8517_dead_live_metadata_cache_surface_is_removed():
    """Bug-8517: deployed serving has no unreachable live-metadata fallback."""
    from src.api import routes
    from src.semantic import binder

    assert not hasattr(snapshot_resolver, "LiveMetadataBundle")
    assert not hasattr(snapshot_resolver, "resolve_live_metadata_bundle")
    assert not hasattr(snapshot_resolver, "invalidate_live_metadata")
    assert not hasattr(binder, "_load_live_metadata_bundle")
    assert "invalidate_live_metadata" not in inspect.getsource(
        routes._evict_model_caches
    )


# ---------------------------------------------------------------------------
# Snapshot resolver hydration
# ---------------------------------------------------------------------------

def test_build_shape_hydrates_measures_and_hidden_columns():
    snapshot_resolver.invalidate()
    model_id = uuid.uuid4()
    visible_col = str(uuid.uuid4())
    hidden_col = str(uuid.uuid4())
    snapshot = {
        "measures": [
            {
                "id": str(uuid.uuid4()),
                "name": "revenue",
                "default_agg": "sum",
                "measure_type": "standard",
                "expression": None,
                "source_column_id": visible_col,
                "is_additive": True,
                "data_type": "numeric",
            }
        ],
        "dimensions": [
            {"id": str(uuid.uuid4()), "name": "region", "source_column_id": visible_col}
        ],
        "columns": [
            {"id": visible_col, "column_name": "amount", "is_hidden": False},
            {"id": hidden_col, "column_name": "secret_cost", "is_hidden": True},
        ],
        "hierarchies": [],
    }
    shape = snapshot_resolver._build_shape(model_id, snapshot)

    assert [m.name for m in shape.measures] == ["revenue"]
    assert shape.measures[0].default_agg == "sum"
    assert shape.measures[0].model_id == model_id
    assert [d.name for d in shape.dimensions] == ["region"]
    assert uuid.UUID(hidden_col) in shape.hidden_column_ids
    assert uuid.UUID(visible_col) not in shape.hidden_column_ids
    assert "amount" in shape.physical_columns_visible
    assert "secret_cost" in shape.physical_columns_all
    assert "secret_cost" not in shape.physical_columns_visible


@pytest.mark.parametrize(
    ("reader", "text_fields"),
    [
        ("semantic", ("name", "display_name", "description")),
        ("physical", ("physical_name", "alias", "description")),
        ("calendar", ("table_name", "date_column", "year_column")),
        ("compatibility", ("name", "display_name", "description")),
    ],
)
def test_snapshot_readers_keep_text_that_looks_like_a_uuid_or_timestamp(reader, text_fields):
    """Bug-13176: saved text stays text while declared UUID/timestamps rebuild."""
    model_id = uuid.uuid4()
    row_id = uuid.uuid4()
    uuid_text = str(uuid.uuid4())
    text_values = (uuid_text, "2024-01-01 00:00:00", "2024-01-01T00:00:00")
    row = {
        "id": str(row_id),
        "created_at": "2024-01-01T00:00:00+00:00",
        **dict(zip(text_fields, text_values, strict=True)),
    }
    if reader == "semantic":
        saved = snapshot_resolver._build_shape(model_id, {"dimensions": [row]}).dimensions[0]
    elif reader == "physical":
        from src.rewrite.table_resolution import _build_graph_from_snapshot

        tables, _, _, _ = _build_graph_from_snapshot({"tables": [row]}, model_id)
        saved = tables[row_id]
    elif reader == "calendar":
        from src.rewrite.calendar_support import _hydrate_calendar_from_snapshot

        saved = _hydrate_calendar_from_snapshot(row)
    else:
        from shared.db.models import Dimension
        from src.api.field_compatibility import _snapshot_rows

        saved = _snapshot_rows({"dimensions": [row]}, "dimensions")[0]

    assert saved.id == row_id
    assert saved.created_at.year == 2024
    assert tuple(getattr(saved, name) for name in text_fields) == text_values


def test_build_shape_pins_conformed_binding_key_metadata_by_stable_ids():
    model_id = uuid.uuid4()
    conformed_id = uuid.uuid4()
    binding_id = uuid.uuid4()
    dimension_id = uuid.uuid4()
    key_column_id = uuid.uuid4()
    key_table_id = uuid.uuid4()
    fact_group_id = uuid.uuid4()
    snapshot = {
        "dimensions": [{
            "id": str(dimension_id),
            "name": "region",
            "source_column_id": str(key_column_id),
        }],
        "columns": [{
            "id": str(key_column_id),
            "model_table_id": str(key_table_id),
            "column_name": "region_id",
            "data_type": "integer",
            "is_hidden": False,
        }],
        "tables": [{"id": str(key_table_id), "physical_name": "sales"}],
        "fact_groups": [{
            "id": str(fact_group_id),
            "table_bindings": [{"model_table_id": str(key_table_id)}],
        }],
        "conformed_dimensions": [{
            "id": str(conformed_id),
            "name": "region",
            "bindings": [{
                "id": str(binding_id),
                "model_id": str(model_id),
                "fact_group_id": str(fact_group_id),
                "dimension_id": str(dimension_id),
                "conformed_dimension_id": str(conformed_id),
            }],
        }],
    }

    shape = snapshot_resolver._build_shape(model_id, snapshot)

    assert shape.conformed_dimensions[0]["id"] == str(conformed_id)
    assert shape.conformed_bindings_by_id[str(binding_id)] == {
        "id": str(binding_id),
        "model_id": str(model_id),
        "fact_group_id": str(fact_group_id),
        "dimension_id": str(dimension_id),
        "conformed_dimension_id": str(conformed_id),
        "conformed_dimension_name": "region",
    }


def test_build_shape_poison_duplicate_conformed_binding_ids():
    model_id = uuid.uuid4()
    conformed_id = uuid.uuid4()
    binding_id = uuid.uuid4()
    binding = {
        "id": str(binding_id),
        "model_id": str(model_id),
        "fact_group_id": str(uuid.uuid4()),
        "dimension_id": str(uuid.uuid4()),
        "conformed_dimension_id": str(conformed_id),
        "key_column_id": str(uuid.uuid4()),
        "grain_rank": 0,
        "compatibility": "exact",
    }
    shape = snapshot_resolver._build_shape(
        model_id,
        {
            "conformed_dimensions": [{
                "id": str(conformed_id),
                "name": "region",
                "data_type": "integer",
                "bindings": [binding, {**binding, "id": binding["id"].upper()}],
            }],
        },
    )

    assert shape.conformed_bindings_by_id[str(binding_id)] == {}


def test_resolve_conformed_binding_refuses_when_dimension_key_missing():
    model_id = uuid.uuid4()
    conformed_id = uuid.uuid4()
    binding_id = uuid.uuid4()
    dimension_id = uuid.uuid4()
    key_table_id = uuid.uuid4()
    fact_group_id = uuid.uuid4()
    binding = {
        "id": str(binding_id),
        "model_id": str(model_id),
        "fact_group_id": str(fact_group_id),
        "dimension_id": str(dimension_id),
        "conformed_dimension_id": str(conformed_id),
    }
    shape = snapshot_resolver._build_shape(
        model_id,
        {
            "dimensions": [{
                "id": str(dimension_id),
                "name": "region",
                # C3: missing Dimension.source_column_id must fail closed.
            }],
            "columns": [],
            "fact_groups": [{
                "id": str(fact_group_id),
                "table_bindings": [{"model_table_id": str(key_table_id)}],
            }],
            "conformed_dimensions": [{
                "id": str(conformed_id),
                "name": "region",
                "bindings": [binding],
            }],
        },
    )

    with pytest.raises(UnsupportedComposedQueryError, match="dimension source column|key column"):
        resolve_conformed_binding(
            shape=shape,
            model_id=str(model_id),
            fact_group_id=str(fact_group_id),
            conformed_dimension_id=str(conformed_id),
            binding_id=str(binding_id),
            grain_rank=0,
            model_label="Sales",
        )


def test_resolve_conformed_binding_derives_rollup_from_program_grain_rank():
    model_id = uuid.uuid4()
    conformed_id = uuid.uuid4()
    binding_id = uuid.uuid4()
    dimension_id = uuid.uuid4()
    coarser_dimension_id = uuid.uuid4()
    key_column_id = uuid.uuid4()
    coarser_column_id = uuid.uuid4()
    key_table_id = uuid.uuid4()
    fact_group_id = uuid.uuid4()
    hierarchy_id = uuid.uuid4()
    binding = {
        "id": str(binding_id),
        "model_id": str(model_id),
        "fact_group_id": str(fact_group_id),
        "dimension_id": str(dimension_id),
        "conformed_dimension_id": str(conformed_id),
    }
    shape = snapshot_resolver._build_shape(
        model_id,
        {
            "dimensions": [
                {
                    "id": str(dimension_id),
                    "name": "region",
                    "source_column_id": str(key_column_id),
                },
                {
                    "id": str(coarser_dimension_id),
                    "name": "country",
                    "source_column_id": str(coarser_column_id),
                },
            ],
            "columns": [
                {
                    "id": str(key_column_id),
                    "model_table_id": str(key_table_id),
                    "column_name": "city_id",
                    "data_type": "integer",
                },
                {
                    "id": str(coarser_column_id),
                    "model_table_id": str(key_table_id),
                    "column_name": "country_id",
                    "data_type": "integer",
                },
            ],
            "fact_groups": [{
                "id": str(fact_group_id),
                "table_bindings": [{"model_table_id": str(key_table_id)}],
            }],
            "conformed_dimensions": [{
                "id": str(conformed_id),
                "name": "region",
                "bindings": [binding],
            }],
            "hierarchies": [{
                "id": str(hierarchy_id),
                "name": "Geography",
                "levels": [
                    {
                        "id": str(uuid.uuid4()),
                        "name": "Country",
                        "ordinal": 0,
                        "key_attribute_source": "physical_column",
                        "key_attribute_id": str(coarser_column_id),
                    },
                    {
                        "id": str(uuid.uuid4()),
                        "name": "City",
                        "ordinal": 1,
                        "key_attribute_source": "physical_column",
                        "key_attribute_id": str(key_column_id),
                    },
                ],
            }],
        },
    )

    resolved = resolve_conformed_binding(
        shape=shape,
        model_id=str(model_id),
        fact_group_id=str(fact_group_id),
        conformed_dimension_id=str(conformed_id),
        binding_id=str(binding_id),
        grain_rank=1,
        model_label="Sales",
    )

    assert resolved.compatibility == "rollup"
    assert resolved.grain_rank == 1
    assert resolved.semantic_key == "region"
    assert resolved.key_column_id == str(coarser_column_id)
    assert resolved.key_column_name == "country_id"
    assert resolved.dimension_name == "country"
    assert resolved.dimension_id == str(coarser_dimension_id)


def test_resolve_conformed_binding_refuses_rollup_without_hierarchy_proof():
    model_id = uuid.uuid4()
    conformed_id = uuid.uuid4()
    binding_id = uuid.uuid4()
    dimension_id = uuid.uuid4()
    key_column_id = uuid.uuid4()
    key_table_id = uuid.uuid4()
    fact_group_id = uuid.uuid4()
    binding = {
        "id": str(binding_id),
        "model_id": str(model_id),
        "fact_group_id": str(fact_group_id),
        "dimension_id": str(dimension_id),
        "conformed_dimension_id": str(conformed_id),
    }
    shape = snapshot_resolver._build_shape(
        model_id,
        {
            "dimensions": [{
                "id": str(dimension_id),
                "name": "region",
                "source_column_id": str(key_column_id),
            }],
            "columns": [{
                "id": str(key_column_id),
                "model_table_id": str(key_table_id),
                "column_name": "region_id",
                "data_type": "integer",
            }],
            "fact_groups": [{
                "id": str(fact_group_id),
                "table_bindings": [{"model_table_id": str(key_table_id)}],
            }],
            "conformed_dimensions": [{
                "id": str(conformed_id),
                "name": "region",
                "bindings": [binding],
            }],
            "hierarchies": [],
        },
    )

    with pytest.raises(UnsupportedComposedQueryError, match="hierarchy roll-up proof"):
        resolve_conformed_binding(
            shape=shape,
            model_id=str(model_id),
            fact_group_id=str(fact_group_id),
            conformed_dimension_id=str(conformed_id),
            binding_id=str(binding_id),
            grain_rank=1,
            model_label="Sales",
        )


def test_resolve_conformed_binding_refuses_rollup_without_coarser_dimension():
    """Hierarchy proof alone is not enough — child needs a Dimension on the coarser key."""
    model_id = uuid.uuid4()
    conformed_id = uuid.uuid4()
    binding_id = uuid.uuid4()
    dimension_id = uuid.uuid4()
    key_column_id = uuid.uuid4()
    coarser_column_id = uuid.uuid4()
    key_table_id = uuid.uuid4()
    fact_group_id = uuid.uuid4()
    hierarchy_id = uuid.uuid4()
    binding = {
        "id": str(binding_id),
        "model_id": str(model_id),
        "fact_group_id": str(fact_group_id),
        "dimension_id": str(dimension_id),
        "conformed_dimension_id": str(conformed_id),
    }
    shape = snapshot_resolver._build_shape(
        model_id,
        {
            "dimensions": [{
                "id": str(dimension_id),
                "name": "region",
                "source_column_id": str(key_column_id),
            }],
            "columns": [
                {
                    "id": str(key_column_id),
                    "model_table_id": str(key_table_id),
                    "column_name": "city_id",
                    "data_type": "integer",
                },
                {
                    "id": str(coarser_column_id),
                    "model_table_id": str(key_table_id),
                    "column_name": "country_id",
                    "data_type": "integer",
                },
            ],
            "fact_groups": [{
                "id": str(fact_group_id),
                "table_bindings": [{"model_table_id": str(key_table_id)}],
            }],
            "conformed_dimensions": [{
                "id": str(conformed_id),
                "name": "region",
                "bindings": [binding],
            }],
            "hierarchies": [{
                "id": str(hierarchy_id),
                "name": "Geography",
                "levels": [
                    {
                        "id": str(uuid.uuid4()),
                        "name": "Country",
                        "ordinal": 0,
                        "key_attribute_source": "physical_column",
                        "key_attribute_id": str(coarser_column_id),
                    },
                    {
                        "id": str(uuid.uuid4()),
                        "name": "City",
                        "ordinal": 1,
                        "key_attribute_source": "physical_column",
                        "key_attribute_id": str(key_column_id),
                    },
                ],
            }],
        },
    )

    with pytest.raises(
        UnsupportedComposedQueryError,
        match="unique Dimension on the coarser hierarchy key",
    ):
        resolve_conformed_binding(
            shape=shape,
            model_id=str(model_id),
            fact_group_id=str(fact_group_id),
            conformed_dimension_id=str(conformed_id),
            binding_id=str(binding_id),
            grain_rank=1,
            model_label="Sales",
        )


def test_resolve_conformed_binding_accepts_alias_occurrence_of_key_table():
    """Canonical Dimension key remaps onto the selected alias occurrence."""
    model_id = uuid.uuid4()
    source_id = uuid.uuid4()
    conformed_id = uuid.uuid4()
    binding_id = uuid.uuid4()
    dimension_id = uuid.uuid4()
    canonical_table = uuid.uuid4()
    alias_table = uuid.uuid4()
    canonical_key = uuid.uuid4()
    alias_key = uuid.uuid4()
    fact_group_id = uuid.uuid4()
    binding = {
        "id": str(binding_id),
        "model_id": str(model_id),
        "fact_group_id": str(fact_group_id),
        "dimension_id": str(dimension_id),
        "conformed_dimension_id": str(conformed_id),
    }
    shape = snapshot_resolver._build_shape(
        model_id,
        {
            "dimensions": [{
                "id": str(dimension_id),
                "name": "region",
                "source_column_id": str(canonical_key),
            }],
            "tables": [
                {
                    "id": str(canonical_table),
                    "model_id": str(model_id),
                    "source_id": str(source_id),
                    "table_type": "dim_detail",
                    "physical_name": "public.date_dim",
                },
                {
                    "id": str(alias_table),
                    "model_id": str(model_id),
                    "source_id": str(source_id),
                    "table_type": "dim_detail",
                    "physical_name": "public.date_dim",
                    "alias_of_table_id": str(canonical_table),
                },
            ],
            "columns": [
                {
                    "id": str(canonical_key),
                    "model_table_id": str(canonical_table),
                    "column_name": "date_key",
                    "data_type": "integer",
                },
                {
                    "id": str(alias_key),
                    "model_table_id": str(alias_table),
                    "column_name": "date_key",
                    "data_type": "integer",
                },
            ],
            "fact_groups": [{
                "id": str(fact_group_id),
                "table_bindings": [{"model_table_id": str(alias_table)}],
            }],
            "conformed_dimensions": [{
                "id": str(conformed_id),
                "name": "region",
                "bindings": [binding],
            }],
        },
    )

    resolved = resolve_conformed_binding(
        shape=shape,
        model_id=str(model_id),
        fact_group_id=str(fact_group_id),
        conformed_dimension_id=str(conformed_id),
        binding_id=str(binding_id),
        grain_rank=0,
        model_label="Sales",
    )

    assert resolved.key_table_id == str(alias_table)
    assert resolved.key_column_id == str(alias_key)
    assert resolved.key_column_name == "date_key"
    assert resolved.semantic_key == "region"
    assert resolved.compatibility == "exact"


def test_resolve_conformed_binding_still_refuses_unrelated_key_table():
    model_id = uuid.uuid4()
    source_id = uuid.uuid4()
    conformed_id = uuid.uuid4()
    binding_id = uuid.uuid4()
    dimension_id = uuid.uuid4()
    key_table = uuid.uuid4()
    other_table = uuid.uuid4()
    key_column = uuid.uuid4()
    other_column = uuid.uuid4()
    fact_group_id = uuid.uuid4()
    binding = {
        "id": str(binding_id),
        "model_id": str(model_id),
        "fact_group_id": str(fact_group_id),
        "dimension_id": str(dimension_id),
        "conformed_dimension_id": str(conformed_id),
    }
    shape = snapshot_resolver._build_shape(
        model_id,
        {
            "dimensions": [{
                "id": str(dimension_id),
                "name": "region",
                "source_column_id": str(key_column),
            }],
            "tables": [
                {
                    "id": str(key_table),
                    "model_id": str(model_id),
                    "source_id": str(source_id),
                    "table_type": "dim_detail",
                    "physical_name": "public.date_dim",
                },
                {
                    "id": str(other_table),
                    "model_id": str(model_id),
                    "source_id": str(source_id),
                    "table_type": "fact",
                    "physical_name": "public.other_fact",
                },
            ],
            "columns": [
                {
                    "id": str(key_column),
                    "model_table_id": str(key_table),
                    "column_name": "date_key",
                    "data_type": "integer",
                },
                {
                    "id": str(other_column),
                    "model_table_id": str(other_table),
                    "column_name": "amount",
                    "data_type": "numeric",
                },
            ],
            "fact_groups": [{
                "id": str(fact_group_id),
                "table_bindings": [{"model_table_id": str(other_table)}],
            }],
            "conformed_dimensions": [{
                "id": str(conformed_id),
                "name": "region",
                "bindings": [binding],
            }],
        },
    )
    with pytest.raises(UnsupportedComposedQueryError, match="key table is not in its fact group"):
        resolve_conformed_binding(
            shape=shape,
            model_id=str(model_id),
            fact_group_id=str(fact_group_id),
            conformed_dimension_id=str(conformed_id),
            binding_id=str(binding_id),
            grain_rank=0,
            model_label="Sales",
        )



# The one refusal every execute branch gives for an unmatched question over a
# model with several fact groups, in the user's terms.
_MULTI_GROUP_REFUSAL = (
    'Model "Sales" has 2 fact groups and this question was not matched to one of them. '
    "Ask with fields that one fact group holds, or with fields its fact groups share."
)



def test_multi_group_deployed_shape_is_refused_before_one_fact_routing():
    orders_id = str(uuid.uuid4())
    payments_id = str(uuid.uuid4())
    shape = DeployedShape(
        measures=[],
        dimensions=[],
        hidden_column_ids=set(),
        physical_columns_all=set(),
        physical_columns_visible=set(),
        tables_by_id={
            orders_id: {"id": orders_id, "table_type": "fact"},
            payments_id: {"id": payments_id, "table_type": "fact"},
        },
        fact_groups=[
            _fact_group("group-orders", orders_id),
            _fact_group("group-payments", payments_id),
        ],
    )

    with pytest.raises(UnsupportedComposedQueryError, match=re.escape(_MULTI_GROUP_REFUSAL)):
        ensure_fact_group_execution_supported(shape, model_label="Sales")


def test_shared_calculation_declaration_does_not_disable_unrelated_query():
    shape = DeployedShape(
        measures=[],
        dimensions=[],
        hidden_column_ids=set(),
        physical_columns_all=set(),
        physical_columns_visible=set(),
        semantic_programs=[
            {
                "id": str(uuid.uuid4()),
                "name": "Revenue per unit",
                "semantic_program": {"kind": "composite_measure"},
            }
        ],
    )

    ensure_fact_group_execution_supported(
        shape, model_label="Sales", logical_query=_lq(),
    )


def test_malformed_shared_calculation_snapshot_is_not_dropped():
    shape = snapshot_resolver._build_shape(
        uuid.uuid4(),
        {"columns": [], "semantic_programs": ["not-a-declaration"]},
    )

    with pytest.raises(UnsupportedComposedQueryError, match="invalid shared-calculation"):
        ensure_fact_group_execution_supported(shape, model_label="Sales")


def test_single_group_deployed_shape_keeps_existing_one_fact_routing():
    fact_id = str(uuid.uuid4())
    dimension_id = str(uuid.uuid4())
    shape = DeployedShape(
        measures=[],
        dimensions=[],
        hidden_column_ids=set(),
        physical_columns_all=set(),
        physical_columns_visible=set(),
        tables_by_id={
            fact_id: {"id": fact_id, "table_type": "fact"},
            dimension_id: {"id": dimension_id, "table_type": "dim_detail"},
        },
        fact_groups=[_fact_group("group-orders", fact_id, dimension_id)],
    )

    ensure_fact_group_execution_supported(shape, model_label="Sales")


def test_single_group_with_multiple_fact_occurrences_is_refused_before_routing():
    sales_id = str(uuid.uuid4())
    budget_id = str(uuid.uuid4())
    shape = DeployedShape(
        measures=[],
        dimensions=[],
        hidden_column_ids=set(),
        physical_columns_all=set(),
        physical_columns_visible=set(),
        tables_by_id={
            sales_id: {"id": sales_id, "table_type": "fact"},
            budget_id: {"id": budget_id, "table_type": "fact"},
        },
        fact_groups=[_fact_group("group-sales-budget", sales_id, budget_id)],
    )

    with pytest.raises(UnsupportedComposedQueryError, match="2 fact-table occurrences"):
        ensure_fact_group_execution_supported(shape, model_label="Sales")


def test_single_group_accepts_optional_matching_binding_group_id():
    fact_id = str(uuid.uuid4())
    shape = DeployedShape(
        measures=[],
        dimensions=[],
        hidden_column_ids=set(),
        physical_columns_all=set(),
        physical_columns_visible=set(),
        tables_by_id={fact_id: {"id": fact_id, "table_type": "fact"}},
        fact_groups=[{
            "id": "group-orders",
            "table_bindings": [{
                "model_table_id": fact_id,
                "fact_group_id": "group-orders",
            }],
        }],
    )

    ensure_fact_group_execution_supported(shape, model_label="Sales")


def test_fact_group_without_stable_id_is_refused_before_routing():
    fact_id = str(uuid.uuid4())
    shape = DeployedShape(
        measures=[],
        dimensions=[],
        hidden_column_ids=set(),
        physical_columns_all=set(),
        physical_columns_visible=set(),
        tables_by_id={fact_id: {"id": fact_id, "table_type": "fact"}},
        fact_groups=[{
            "table_bindings": [{"model_table_id": fact_id}],
        }],
    )

    with pytest.raises(UnsupportedComposedQueryError, match="without a stable id"):
        ensure_fact_group_execution_supported(shape, model_label="Sales")


def test_duplicate_fact_group_ids_are_refused_before_routing():
    first_id = str(uuid.uuid4())
    second_id = str(uuid.uuid4())
    shape = DeployedShape(
        measures=[],
        dimensions=[],
        hidden_column_ids=set(),
        physical_columns_all=set(),
        physical_columns_visible=set(),
        tables_by_id={
            first_id: {"id": first_id, "table_type": "fact"},
            second_id: {"id": second_id, "table_type": "fact"},
        },
        fact_groups=[
            _fact_group("group-duplicate", first_id),
            _fact_group("group-duplicate", second_id),
        ],
    )

    with pytest.raises(UnsupportedComposedQueryError, match="duplicate fact-group id"):
        ensure_fact_group_execution_supported(shape, model_label="Sales")


@pytest.mark.parametrize(
    ("bindings", "expected"),
    [
        ([], "no declared source-table bindings"),
        (["not-a-binding"], "malformed table binding 0"),
        ([{"model_table_id": "missing-table"}], "unknown source table"),
        ([{"model_table_id": "known-fact"}, {"model_table_id": "known-fact"}], "duplicate table binding"),
        ([{"model_table_id": "known-fact", "fact_group_id": "other-group"}], "wrong fact group id"),
    ],
)
def test_single_group_rejects_malformed_membership(bindings, expected):
    shape = DeployedShape(
        measures=[],
        dimensions=[],
        hidden_column_ids=set(),
        physical_columns_all=set(),
        physical_columns_visible=set(),
        tables_by_id={
            "known-fact": {"id": "known-fact", "table_type": "fact"},
        },
        fact_groups=[{
            "id": "group-orders",
            "table_bindings": bindings,
        }],
    )

    with pytest.raises(UnsupportedComposedQueryError, match=expected):
        ensure_fact_group_execution_supported(shape, model_label="Sales")


def test_malformed_fact_group_snapshot_is_refused_instead_of_dropped():
    shape = snapshot_resolver._build_shape(
        uuid.uuid4(),
        {
            "columns": [],
            "fact_groups": [{"name": "Orders"}, "not-a-declaration"],
        },
    )

    with pytest.raises(UnsupportedComposedQueryError, match="invalid fact-group"):
        ensure_fact_group_execution_supported(shape, model_label="Sales")


@pytest.mark.asyncio
@pytest.mark.real_snapshot_resolver
async def test_execution_guard_refuses_multi_group_queries_without_group_selection():
    """Single-population execution requires the selection of a governed group."""
    from shared.db.models import Model, ModelVersion

    model_id = uuid.uuid4()
    version_id = uuid.uuid4()
    model = types.SimpleNamespace(
        id=model_id,
        display_name="Sales",
        deployed_version_id=version_id,
        deploy_epoch=1,
    )
    orders_id = str(uuid.uuid4())
    payments_id = str(uuid.uuid4())
    version = types.SimpleNamespace(
        snapshot_json={
            "measures": [
                {
                    "id": str(uuid.uuid4()),
                    "name": "revenue",
                    "default_agg": "sum",
                    "measure_type": "standard",
                    "data_type": "numeric",
                    "is_additive": True,
                }
            ],
            "dimensions": [],
            "columns": [],
            "tables": [
                {"id": orders_id, "table_type": "fact"},
                {"id": payments_id, "table_type": "fact"},
            ],
            "fact_groups": [
                _fact_group("group-orders", orders_id),
                _fact_group("group-payments", payments_id),
            ],
        }
    )

    async def _get(cls, _ident):
        return model if cls is Model else version if cls is ModelVersion else None

    db = AsyncMock()
    db.get = AsyncMock(side_effect=_get)
    with pytest.raises(UnsupportedComposedQueryError, match=re.escape(_MULTI_GROUP_REFUSAL)):
        await ensure_deployed_query_execution_supported(model_id, db)


@pytest.mark.asyncio
async def test_binder_resolves_fields_before_fact_group_selection():
    from src.semantic.binder import SemanticBindingError, bind_query_to_model

    model = types.SimpleNamespace(
        id=uuid.uuid4(),
        slug="sales",
        display_name="Sales",
        deployed_version_id=uuid.uuid4(),
    )
    orders_id = str(uuid.uuid4())
    payments_id = str(uuid.uuid4())
    shape = DeployedShape(
        measures=[],
        dimensions=[],
        hidden_column_ids=set(),
        physical_columns_all=set(),
        physical_columns_visible=set(),
        tables_by_id={
            orders_id: {"id": orders_id, "table_type": "fact"},
            payments_id: {"id": payments_id, "table_type": "fact"},
        },
        fact_groups=[
            _fact_group("group-orders", orders_id),
            _fact_group("group-payments", payments_id),
        ],
    )
    db = AsyncMock()
    with patch("src.semantic.binder._load_model", new=AsyncMock(return_value=model)), \
         patch("src.semantic.binder.resolve_deployed_shape", new=AsyncMock(return_value=shape)):
        # Multiple groups are no longer rejected before the complete bound
        # request is available.  This fixture intentionally has no deployed
        # ``revenue`` field, so field binding reports its own precise error
        # before candidate selection can run.
        with pytest.raises(SemanticBindingError, match="Unknown column"):
            await bind_query_to_model(_lq(model_slug=model.slug), db)


@pytest.mark.asyncio
async def test_binder_invokes_fact_group_selection_after_bound_query_is_complete():
    from src.semantic.binder import bind_query_to_model

    model = types.SimpleNamespace(
        id=uuid.uuid4(),
        slug="sales",
        display_name="Sales",
        deployed_version_id=uuid.uuid4(),
    )
    table_ids = [str(uuid.uuid4()), str(uuid.uuid4())]
    revenue_column_id = str(uuid.uuid4())
    revenue_measure_id = str(uuid.uuid4())
    shape = DeployedShape(
        measures=[types.SimpleNamespace(
            id=revenue_measure_id,
            name="revenue",
            measure_type="standard",
            default_agg="sum",
            is_additive=True,
            source_column_id=revenue_column_id,
        )],
        dimensions=[],
        hidden_column_ids=set(),
        physical_columns_all={"revenue"},
        physical_columns_visible={"revenue"},
        columns_by_id={revenue_column_id: {
            "id": revenue_column_id,
            "model_table_id": table_ids[0],
            "column_name": "revenue",
        }},
        tables_by_id={
            table_id: {"id": table_id, "table_type": "fact"}
            for table_id in table_ids
        },
        fact_groups=[
            _fact_group("group-a", table_ids[0]),
            _fact_group("group-b", table_ids[1]),
        ],
    )
    db = AsyncMock()
    selection_error = UnsupportedComposedQueryError("selection reached complete binding")
    with (
        patch("src.semantic.binder._load_model", new=AsyncMock(return_value=model)),
        patch("src.semantic.binder.resolve_deployed_shape", new=AsyncMock(return_value=shape)),
        patch(
            "src.semantic.binder.select_fact_group_for_bound_query",
            side_effect=selection_error,
        ) as select_group,
    ):
        with pytest.raises(UnsupportedComposedQueryError, match="complete binding"):
            await bind_query_to_model(_lq(model_slug=model.slug), db)

    select_group.assert_called_once()
    bound = select_group.call_args.args[0]
    assert bound.deployed_shape is shape
    assert [measure.id for measure in bound.resolved_measures] == [revenue_measure_id]


@pytest.mark.asyncio
async def test_binder_sets_fact_group_from_complete_bound_query_with_real_selector():
    from src.semantic.binder import bind_query_to_model

    model = types.SimpleNamespace(
        id=uuid.uuid4(),
        slug="sales",
        display_name="Sales",
        deployed_version_id=uuid.uuid4(),
    )
    first_table_id, second_table_id = (str(uuid.uuid4()), str(uuid.uuid4()))
    revenue_column_id = str(uuid.uuid4())
    shape = DeployedShape(
        measures=[types.SimpleNamespace(
            id=str(uuid.uuid4()),
            name="revenue",
            measure_type="standard",
            default_agg="sum",
            is_additive=True,
            source_column_id=revenue_column_id,
        )],
        dimensions=[],
        hidden_column_ids=set(),
        physical_columns_all={"revenue"},
        physical_columns_visible={"revenue"},
        columns_by_id={revenue_column_id: {
            "id": revenue_column_id,
            "model_table_id": first_table_id,
            "column_name": "revenue",
        }},
        tables_by_id={
            first_table_id: {"id": first_table_id, "table_type": "fact"},
            second_table_id: {"id": second_table_id, "table_type": "fact"},
        },
        fact_groups=[
            _fact_group("group-a", first_table_id),
            _fact_group("group-b", second_table_id),
        ],
    )
    db = AsyncMock()
    with (
        patch("src.semantic.binder._load_model", new=AsyncMock(return_value=model)),
        patch("src.semantic.binder.resolve_deployed_shape", new=AsyncMock(return_value=shape)),
    ):
        bound = await bind_query_to_model(_lq(model_slug=model.slug), db)

    assert bound.logical_query.composed_fact_group_id == "group-a"


@pytest.mark.asyncio
async def test_execute_maps_invalid_fact_group_declarations_to_422():
    import src.api.composed_query as qr_composed_query
    import src.api.query_parameters as qr_query_parameters

    from fastapi import HTTPException, status
    from src.api import routes

    model_id = uuid.uuid4()
    db = AsyncMock()
    db.get.return_value = types.SimpleNamespace(
        id=model_id, display_name="Sales", deployed_version_id=uuid.uuid4(),
    )
    shape = snapshot_resolver._build_shape(model_id, {"fact_groups": ["invalid"]})
    body = routes.ExecuteRequest(
        model_id=str(model_id),
        raw_query='SELECT * FROM "Sales$KPIs"',
        protocol="jdbc",
    )
    with (
        patch.object(qr_query_parameters, "_bind_query_parameters", new=AsyncMock()),
        patch.object(qr_composed_query, "_prepare_composed_request", new=AsyncMock(return_value=(None, None))),
        patch.object(
            snapshot_resolver, "resolve_deployed_shape", new=AsyncMock(return_value=shape),
        ),
    ):
        with pytest.raises(HTTPException) as exc:
            await routes._handle_execute(
                body,
                db=db,
                user_identity="analyst@example.com",
                tenant_id="tenant-1",
            )

    assert exc.value.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert exc.value.detail["error_type"] == "composed_query_unsupported"
    assert "invalid fact-group declaration" in exc.value.detail["message"]


@pytest.mark.asyncio
async def test_execute_route_serves_unrelated_measure_with_unused_declarations():
    """F002 TP-02: a valid published declaration is not a model-wide outage."""
    import src.api.query_observation as qr_query_observation
    import src.api.query_parameters as qr_query_parameters
    import src.api.query_trace as qr_query_trace

    from shared.db.models import Model, ModelVersion
    from src.api import routes

    model_id = uuid.uuid4()
    version_id = uuid.uuid4()
    fact_id = uuid.uuid4()
    model = types.SimpleNamespace(
        id=model_id,
        display_name="Sales",
        deployed_version_id=version_id,
        deploy_epoch=1,
    )
    version = types.SimpleNamespace(
        snapshot_json={
            "measures": [{
                "id": str(uuid.uuid4()),
                "name": "revenue",
                "default_agg": "sum",
                "measure_type": "standard",
                "data_type": "numeric",
                "is_additive": True,
            }],
            "dimensions": [],
            "columns": [],
            "tables": [{
                "id": str(fact_id),
                "table_type": "fact",
                "physical_name": "sales",
            }],
            "fact_groups": [_fact_group("group-orders", str(fact_id))],
            "semantic_programs": [{
                "id": str(uuid.uuid4()),
                "name": "Revenue per unit",
            }],
        },
    )

    async def _get(cls, _ident):
        return model if cls is Model else version if cls is ModelVersion else None

    body = routes.ExecuteRequest(
        model_id=str(model_id),
        raw_query="SELECT revenue FROM sales",
        protocol="jdbc",
    )
    logical_query = _lq()
    bound = types.SimpleNamespace(
        model=model,
        logical_query=logical_query,
        resolved_measures=[types.SimpleNamespace(name="revenue")],
        resolved_dimensions=[],
        resolved_filters=[],
    )
    decision = types.SimpleNamespace(
        receipt_id=str(uuid.uuid4()),
        step_id=str(uuid.uuid4()),
        route_type="source",
        reason="source",
        rewritten_query="SELECT revenue FROM sales",
        aggregate_id=None,
        pocket_id=None,
    )
    routes._cache.clear()
    snapshot_resolver.invalidate()

    async def _observed(**_kwargs):
        return ([{"revenue": 42}], 0, ["revenue"], "source", 1, decision)

    db = AsyncMock()
    db.get = AsyncMock(side_effect=_get)
    with (
        patch.object(qr_query_parameters, "_bind_query_parameters", new=AsyncMock()),
        patch('src.api.query_parameters._parse', new=lambda _body: logical_query),
        patch('src.security.persona_gate.bind_query_with_persona_surface', new=AsyncMock(return_value=bound)),
        patch('src.api.field_compatibility._evaluate_bound_field_compatibility', new=AsyncMock(return_value=None)),
        patch('src.routing.router.route_query', new=AsyncMock(return_value=decision)),
        patch.object(qr_query_observation, "execute_with_observation", new=_observed),
        patch.object(
            qr_query_trace,
            "_build_trace",
            new=AsyncMock(return_value=routes.PipelineTrace()),
        ),
    ):
        response = await routes._handle_execute(
            body,
            db,
            user_identity="analyst@example.com",
            tenant_id="tenant-1",
        )

    assert response.rows == [{"revenue": 42}]
    assert response.route_type == "source"


@pytest.mark.asyncio
async def test_resolve_deployed_shape_returns_none_when_no_pointer():
    model = types.SimpleNamespace(id=uuid.uuid4(), deployed_version_id=None, deploy_epoch=0)
    assert await resolve_deployed_shape(model, AsyncMock()) is None


@pytest.mark.asyncio
async def test_resolve_deployed_shape_caches_per_version():
    snapshot_resolver.invalidate()
    model_id = uuid.uuid4()
    version_id = uuid.uuid4()
    model = types.SimpleNamespace(id=model_id, deployed_version_id=version_id, deploy_epoch=1)
    version = types.SimpleNamespace(
        snapshot_json={
            "measures": [
                {"id": str(uuid.uuid4()), "name": "revenue", "default_agg": "sum",
                 "measure_type": "standard", "data_type": "numeric", "is_additive": True}
            ],
            "dimensions": [],
            "columns": [],
            "hierarchies": [],
        }
    )
    db = AsyncMock()
    db.get = AsyncMock(return_value=version)

    first = await resolve_deployed_shape(model, db)
    second = await resolve_deployed_shape(model, db)
    assert first is second  # cached, only one db.get
    assert db.get.await_count == 1

    # Deploying a new version changes the key -> fresh resolution.
    model.deployed_version_id = uuid.uuid4()
    await resolve_deployed_shape(model, db)
    assert db.get.await_count == 2


@pytest.mark.asyncio
@pytest.mark.real_snapshot_resolver
@pytest.mark.parametrize("unsupported_version", [
    None, True, 1.5, "unknown", 0, "future",
    pytest.param("9" * 5000, id="digits-beyond-conversion-limit"),
    pytest.param(10 ** 5000, id="integer-beyond-text-limit"),
])
async def test_deployment_refuses_unsupported_snapshot_formats(unsupported_version):
    """A cached supported version cannot admit a newer deployment (Bug-14099).

    A version Python cannot convert is refused as invalid, not raised as a
    plain ValueError (Bug-18775).
    """
    from shared.model_snapshot.serialiser import SNAPSHOT_SCHEMA_VERSION
    from src.ir.logical_query import DeployedSnapshotUnavailableError

    snapshot = {
        "schema_version": SNAPSHOT_SCHEMA_VERSION - 1,
        "measures": [{"id": str(uuid.uuid4()), "name": "revenue", "default_agg": "sum"}],
    }
    model = types.SimpleNamespace(id=uuid.uuid4(), deployed_version_id=uuid.uuid4(), deploy_epoch=1)
    version = types.SimpleNamespace(snapshot_json=snapshot)
    db = AsyncMock()
    db.get.return_value = version

    shape = await snapshot_resolver.require_deployed_shape(model, db)
    assert [measure.name for measure in shape.measures] == ["revenue"]

    model.deployed_version_id = uuid.uuid4()
    model.deploy_epoch += 1
    if unsupported_version == "future":
        unsupported_version = SNAPSHOT_SCHEMA_VERSION + 1
    version.snapshot_json = {**snapshot, "schema_version": unsupported_version}
    with pytest.raises(DeployedSnapshotUnavailableError):
        await snapshot_resolver.require_deployed_shape(model, db)


@pytest.mark.asyncio
async def test_deploy_epoch_bump_invalidates_deployed_shape_cache():
    """Bug-7140: a deploy_epoch bump must produce a different cache key so
    that undeploy/revert deterministically invalidates the cached shape
    across all replicas without an explicit eviction call."""
    snapshot_resolver.invalidate()
    model_id = uuid.uuid4()
    version_id = uuid.uuid4()
    model = types.SimpleNamespace(
        id=model_id, deployed_version_id=version_id, deploy_epoch=1,
    )
    version = types.SimpleNamespace(
        snapshot_json={
            "measures": [
                {"id": str(uuid.uuid4()), "name": "revenue", "default_agg": "sum",
                 "measure_type": "standard", "data_type": "numeric", "is_additive": True}
            ],
            "dimensions": [],
            "columns": [],
            "hierarchies": [],
        }
    )
    db = AsyncMock()
    db.get = AsyncMock(return_value=version)

    first = await resolve_deployed_shape(model, db)
    assert first is not None
    assert db.get.await_count == 1

    # Same model_id, same deployed_version_id, same epoch -> cache hit.
    second = await resolve_deployed_shape(model, db)
    assert second is first
    assert db.get.await_count == 1

    # Bump deploy_epoch (simulates revert-to-same-version) -> cache miss.
    model.deploy_epoch = 2
    third = await resolve_deployed_shape(model, db)
    assert third is not first  # fresh resolution, different object
    assert db.get.await_count == 2


@pytest.mark.asyncio
async def test_deploy_epoch_missing_defaults_to_zero():
    """Models without the deploy_epoch attribute (pre-migration rows) must
    still cache correctly, defaulting epoch to 0."""
    snapshot_resolver.invalidate()
    model_id = uuid.uuid4()
    version_id = uuid.uuid4()
    # No deploy_epoch attribute at all.
    model = types.SimpleNamespace(id=model_id, deployed_version_id=version_id)
    version = types.SimpleNamespace(
        snapshot_json={
            "measures": [
                {"id": str(uuid.uuid4()), "name": "revenue", "default_agg": "sum",
                 "measure_type": "standard", "data_type": "numeric", "is_additive": True}
            ],
            "dimensions": [],
            "columns": [],
            "hierarchies": [],
        }
    )
    db = AsyncMock()
    db.get = AsyncMock(return_value=version)

    first = await resolve_deployed_shape(model, db)
    assert first is not None
    # Same model without epoch -> cache hit (both default to 0).
    second = await resolve_deployed_shape(model, db)
    assert second is first
    assert db.get.await_count == 1


@pytest.mark.asyncio
async def test_resolve_deployed_shape_accepts_hierarchy_only_snapshot():
    snapshot_resolver.invalidate()
    model_id = uuid.uuid4()
    version_id = uuid.uuid4()
    level_id = uuid.uuid4()
    key_column_id = uuid.uuid4()
    model = types.SimpleNamespace(id=model_id, deployed_version_id=version_id, deploy_epoch=1)
    version = types.SimpleNamespace(
        snapshot_json={
            "measures": [],
            "dimensions": [],
            "columns": [],
            "hierarchies": [
                {
                    "id": str(uuid.uuid4()),
                    "name": "Geo",
                    "dimension_kind": "standard",
                    "levels": [
                        {
                            "id": str(level_id),
                            "name": "Country",
                            "ordinal": 0,
                            "key_attribute_source": "physical_column",
                            "key_attribute_id": str(key_column_id),
                        }
                    ],
                }
            ],
        }
    )
    db = AsyncMock()
    db.get = AsyncMock(return_value=version)

    shape = await resolve_deployed_shape(model, db)

    assert shape is not None
    levels = hierarchy_level_dimensions_from_snapshot(shape)
    assert {level.name for level in levels} == {"Geo.Country", "Country"}
    assert levels[0].source_column_id == key_column_id


def test_hierarchy_levels_from_snapshot():
    shape = DeployedShape(
        measures=[], dimensions=[], hidden_column_ids=set(),
        physical_columns_all=set(), physical_columns_visible=set(),
        hierarchy_rows=[
            {
                "id": str(uuid.uuid4()),
                "name": "Geo",
                "dimension_kind": "standard",
                "levels": [
                    {
                        "id": str(uuid.uuid4()),
                        "name": "Country",
                        "ordinal": 0,
                        "key_attribute_source": "physical_column",
                        "key_attribute_id": str(uuid.uuid4()),
                    }
                ],
            }
        ],
    )
    levels = hierarchy_level_dimensions_from_snapshot(shape)
    names = {l.name for l in levels}
    # Qualified + bare alias (unique bare name).
    assert "Geo.Country" in names
    assert "Country" in names


# ---------------------------------------------------------------------------
# Binder pins to the deployed snapshot, not the live draft
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_binder_serves_deployed_snapshot_not_live_draft():
    """The concrete F-013-01 failure: a deployed model whose live measure was
    edited must still resolve the DEPLOYED measure expression."""
    from src.semantic.binder import bind_query_to_model

    model_id = uuid.uuid4()
    version_id = uuid.uuid4()
    model = types.SimpleNamespace(
        id=model_id, slug="m", display_name="M",
        deployed_version_id=version_id,
    )

    # Pinned measure: the deployed expression.
    pinned_measure = types.SimpleNamespace(
        id=uuid.uuid4(), name="revenue", default_agg="sum",
        measure_type="standard", expression="SUM(amount)", variant_kind=None,
        is_invalid=False, source_column_id=None,
        cross_model_source_model_id=None,
    )
    shape = DeployedShape(
        measures=[pinned_measure], dimensions=[], hidden_column_ids=set(),
        physical_columns_all=set(), physical_columns_visible=set(),
        hierarchy_rows=[],
    )

    db = AsyncMock()
    with (
        patch("src.semantic.binder._load_model", new=AsyncMock(return_value=model)),
        patch("src.semantic.binder.resolve_deployed_shape", new=AsyncMock(return_value=shape)),
    ):
        bound = await bind_query_to_model(_lq(), db)
        from src.semantic import binder as _binder_mod
        # Bug-9599: the binder has no live measure loader to consult at all;
        # the deployed shape is the only source (the leaked edit cannot appear).
        assert not hasattr(_binder_mod, "_load_measures")

    resolved = bound.resolved_measures
    assert len(resolved) == 1
    assert resolved[0].expression == "SUM(amount)", (
        "binder must resolve the DEPLOYED measure expression, not the live "
        "draft edit"
    )


@pytest.mark.parametrize("version", [15, 16, 17])
def test_bug12744_calendar_snapshot_alias_identity_uses_its_original_format(version):
    model, source, calendar, canonical, alias, column, occurrence = [str(uuid.uuid4()) for _ in range(7)]
    snapshot = {
        "schema_version": version,
        "calendar_tables": [{"id": calendar, "data_source_id": source,
                             "table_name": "public.dates", "year_caption_column": "year_label"}],
        "tables": [
            {"id": canonical, "source_id": source, "physical_name": "public.dates", "alias": "dates"},
            {"id": alias, "source_id": source, "physical_name": "public.dates", "alias": "delivery_dates",
             "alias_of_table_id": canonical},
        ],
        "columns": [
            {"id": column, "model_table_id": canonical, "column_name": "day", "data_type": "date"},
            {"id": occurrence, "model_table_id": alias, "column_name": "day", "data_type": "date"},
        ],
    }
    shape = snapshot_resolver._build_shape(uuid.UUID(model), snapshot)
    assert shape.columns_by_id[occurrence].get("alias_of_column_id") == (column if version in {15, 16} else None)
    assert "alias_of_column_id" not in snapshot["columns"][1]


@pytest.mark.asyncio
@pytest.mark.parametrize("bound", [False, True])
async def test_member_key_json_form_follows_the_deployed_column_type(bound):
    """Member discovery decodes a JSON key from the deployed column type; a
    draft retyping of the column does not change the served member form."""
    from src.api.discover_members import _discover_dimension_is_jsonb

    column, attribute = str(uuid.uuid4()), str(uuid.uuid4())
    snapshot = {
        "dimensions": [
            {"id": str(uuid.uuid4()), "name": "payload", "source_column_id": column},
            {"id": str(uuid.uuid4()), "name": "derived", "user_defined_attribute_id": attribute},
        ],
        "columns": [{"id": column, "column_name": "payload", "data_type": "jsonb"}],
        "user_defined_attributes": [{"id": attribute, "name": "derived", "output_data_type": "text"}],
        "hierarchies": [],
    }
    shape = snapshot_resolver._build_shape(uuid.uuid4(), snapshot)
    # Draft rows say the opposite; they must not be read at all.
    draft_db = AsyncMock()
    draft_db.execute.side_effect = AssertionError("draft definition rows were read")
    draft_db.get.side_effect = AssertionError("draft definition rows were read")
    dimensions = list(shape.dimensions) if bound else None

    assert await _discover_dimension_is_jsonb(
        draft_db, model=None, dimension_name="payload", bound_dimensions=dimensions, shape=shape,
    ) is True
    assert await _discover_dimension_is_jsonb(
        draft_db, model=None, dimension_name="derived", bound_dimensions=dimensions, shape=shape,
    ) is False
