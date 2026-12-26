"""P3-C6.1 complete-bound-query FactGroup candidate selection.

These tests deliberately exercise the request decision, rather than the
implementation helper.  A FactGroup is eligible only when its declared table
occurrences cover every physical family used by the bound request.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from src.composition.refusals import offending_pairs
from src.ir.logical_query import (
    LogicalQuery,
    SemanticBindingError,
    SourceRenderEvidence,
    UnsupportedComposedQueryError,
)
from src.security.persona_gate import merge_default_filters
from src.semantic.snapshot_resolver import DeployedShape, select_fact_group_for_bound_query


def test_other_model_operands_are_not_reported_as_incompatible_with_a_field():
    group = SimpleNamespace(
        id="payments",
        measures=[SimpleNamespace(name="amount")],
        dimensions=[SimpleNamespace(name="region")],
    )
    surface = SimpleNamespace(
        measure_names=["foreign_gap", "amount"],
        dimension_names=["region"],
        grouping=SimpleNamespace(conformed_dimensions=[], fact_groups=[group]),
    )
    query = SimpleNamespace(requested_measures=["foreign_gap"], requested_dimensions=["region"], filters=[])
    assert offending_pairs(surface, query, {"foreign_gap": None}) == []

    query.requested_measures = ["amount"]
    assert offending_pairs(surface, query) == []
    group.dimensions = []
    assert offending_pairs(surface, query) == [("amount", "region")]


def _id() -> str:
    return str(uuid.uuid4())


def _group(group_id: str, *table_ids: str) -> dict:
    return {
        "id": group_id,
        "table_bindings": [
            {"model_table_id": table_id} for table_id in table_ids
        ],
    }


def _shape(*, groups: list[dict], alias_fact: bool = False) -> DeployedShape:
    fact_table_id = _id()
    dimension_table_id = _id()
    measure_column_id = _id()
    dimension_column_id = _id()
    tables = {
        fact_table_id: {
            "id": fact_table_id,
            "table_type": "fact",
        },
        dimension_table_id: {
            "id": dimension_table_id,
            "table_type": "dim_detail",
        },
    }
    if alias_fact:
        alias_table_id = _id()
        tables[alias_table_id] = {
            "id": alias_table_id,
            "table_type": "fact",
            "alias_of_table_id": fact_table_id,
        }
    return DeployedShape(
        measures=[{
            "id": _id(),
            "name": "sales",
            "measure_type": "standard",
            "source_column_id": measure_column_id,
        }],
        dimensions=[{
            "id": _id(),
            "name": "year",
            "source_column_id": dimension_column_id,
        }],
        hidden_column_ids=set(),
        physical_columns_all={"sales", "year"},
        physical_columns_visible={"sales", "year"},
        columns_by_id={
            measure_column_id: {
                "id": measure_column_id,
                "model_table_id": fact_table_id,
                "column_name": "sales",
            },
            dimension_column_id: {
                "id": dimension_column_id,
                "model_table_id": dimension_table_id,
                "column_name": "year",
            },
        },
        tables_by_id=tables,
        fact_groups=groups,
    )


def _logical_query() -> LogicalQuery:
    return LogicalQuery(
        model_id="model-1",
        protocol="jdbc",
        raw_query="SELECT 1",
        requested_measures=[],
        requested_dimensions=[],
        filters=[],
        grain=[],
        order_by=[],
        limit=None,
        offset=None,
        query_fingerprint="fingerprint",
    )


@pytest.mark.parametrize("alias_only", [False, True])
@pytest.mark.parametrize("stable_leaf", [False, True])
def test_raw_fact_expression_requires_its_own_table_occurrence(alias_only, stable_leaf):
    """Bug-11709: an alias copy cannot answer an expression's raw fact input."""
    shape = _shape(groups=[], alias_fact=True)
    fact, dimension, alias = list(shape.tables_by_id)
    owner, copy_group = _id(), _id()
    shape.fact_groups = [_group(owner, fact, dimension), _group(copy_group, alias, dimension)]
    # Use a raw fact column published as a dimension, with no measure selected.
    column_id = shape.measures[0]["source_column_id"]
    raw_dimension = {"id": _id(), "name": "raw_sales", "source_column_id": column_id}
    shape.dimensions.append(raw_dimension)
    bound = _bound(shape)
    bound.resolved_dimensions_by_name = {"raw_sales": raw_dimension}
    bound.bound_derived_expressions = [SimpleNamespace(
        inputs=[SimpleNamespace(column_id=column_id if stable_leaf else "",
                                logical_name="raw_sales", physical_column="sales")],
        expression_fingerprint="expression",
    )]
    chosen = copy_group if alias_only else owner
    if alias_only:
        with pytest.raises(UnsupportedComposedQueryError, match="chosen fact group does not hold every field"):
            select_fact_group_for_bound_query(bound, model_label="Sales", requested_fact_group_id=chosen)
    else:
        assert select_fact_group_for_bound_query(
            bound, model_label="Sales", requested_fact_group_id=chosen) == owner


def test_effective_security_owner_eliminates_field_only_candidate():
    shape = _shape(groups=[], alias_fact=True)
    fact, dimension, alias = list(shape.tables_by_id)
    shape.tables_by_id[fact]["physical_name"] = "public.orders"
    shape.tables_by_id[alias]["physical_name"] = "public.orders"
    shape.tables_by_id[dimension]["physical_name"] = "public.permissions"
    # The effective owner is a real to-one join from the selected fact. Without
    # this graph edge the security-owner check must fail closed, even if a
    # synthetic FactGroup lists the dimension as a member.
    measure_column = next(
        key for key, row in shape.columns_by_id.items()
        if row["model_table_id"] == fact
    )
    dimension_column = next(
        key for key, row in shape.columns_by_id.items()
        if row["model_table_id"] == dimension
    )
    shape.join_rows = ({
        "id": _id(),
        "left_table_id": fact,
        "right_table_id": dimension,
        "left_column_id": measure_column,
        "right_column_id": dimension_column,
        "join_type": "inner",
        "cardinality": "many_to_one",
    },)
    secured_group, field_only_group = _id(), _id()
    shape.fact_groups = [
        _group(field_only_group, alias),
        _group(secured_group, fact, dimension),
    ]
    bound = _bound(shape)
    bound.resolved_measures = [shape.measures[0]]

    assert select_fact_group_for_bound_query(
        bound, model_label="Orders",
        security_column_owners=(("tenant_id", "permissions"),),
    ) == secured_group


def test_missing_security_owner_refuses_before_group_is_selected():
    shape = _shape(groups=[])
    fact, dimension = list(shape.tables_by_id)
    shape.tables_by_id[fact]["physical_name"] = "public.orders"
    shape.fact_groups = [_group(_id(), fact, dimension)]
    bound = _bound(shape)
    bound.resolved_measures = [shape.measures[0]]

    with pytest.raises(UnsupportedComposedQueryError, match="holds every field of this question together"):
        select_fact_group_for_bound_query(
            bound, model_label="Orders",
            security_column_owners=(("tenant_id", "permissions"),),
        )
    assert bound.logical_query.composed_fact_group_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize("same_policy", [False, True])
async def test_equal_populations_require_the_same_effective_group_policy(same_policy):
    """Bug-11150: a population proof alone cannot choose between row scopes."""
    from shared.security.predicate_compiler import CompiledPredicate
    from src.semantic.snapshot_resolver import select_governed_fact_group_for_bound_query

    shape, bound, first, second = _governed_handler_fixture()
    for table in shape.tables_by_id.values():
        table["physical_name"] = "public.orders" if table["table_type"] == "fact" else "public.lookup"
    _deploy_governed_graph(shape, bound)
    _ask_row_count(bound)
    left = CompiledPredicate('"sales" > 0', ("left",), ("sales",), security_column_owners=(("sales", "orders"),))
    right = left if same_policy else CompiledPredicate('"sales" > 10', ("right",), ("sales",), security_column_owners=(("sales", "orders"),))
    if same_policy:
        assert await select_governed_fact_group_for_bound_query(
            bound, AsyncMock(), model_label="Sales", row_security_by_group={first: left, second: right},
        ) == min(first, second)
    else:
        with pytest.raises(UnsupportedComposedQueryError, match="more than one fact group holds every field"):
            await select_governed_fact_group_for_bound_query(
                bound, AsyncMock(), model_label="Sales", row_security_by_group={first: left, second: right},
            )


def _bound(shape: DeployedShape, *, preselected: str | None = None):
    query = _logical_query()
    query.composed_fact_group_id = preselected
    return SimpleNamespace(
        logical_query=query,
        deployed_shape=shape,
        resolved_measures=[],
        resolved_measure_filters=[],
        resolved_dimensions=[],
        resolved_filter_dimensions_by_name={},
        where_referenced_dimensions=set(),
        bound_derived_expressions=[],
        bound_group_key_projections=[],
        source_evidence=SourceRenderEvidence(),
    )


def _ask_row_count(bound):
    """Population/RLS proofs use an eligible count query on either occurrence.

    A canonical measure belongs only to its own fact. COUNT(*) asks each
    candidate about its own rows, so both occurrences remain eligible and the
    unchanged population/policy assertions still exercise the deciding proof.
    """
    bound.resolved_measures = [SimpleNamespace(name="__row_count")]
    bound.logical_query.raw_query = "SELECT COUNT(*) FROM sales"
    bound.logical_query.from_tables = ["sales"]
    bound.logical_query.requested_measures = ["__row_count"]


def _governed_handler_fixture(*, preselected: str | None = None):
    """Build legal canonical/alias groups for API-ordering tests."""
    shape = _shape(groups=[], alias_fact=True)
    fact_table_id = next(
        table_id
        for table_id, table in shape.tables_by_id.items()
        if table.get("table_type") == "fact" and not table.get("alias_of_table_id")
    )
    alias_fact_table_id = next(
        table_id
        for table_id, table in shape.tables_by_id.items()
        if table.get("alias_of_table_id")
    )
    dimension_table_id = next(
        table_id
        for table_id, table in shape.tables_by_id.items()
        if table.get("table_type") == "dim_detail"
    )
    selected_group_id = _id()
    other_group_id = _id()
    shape.fact_groups = [
        _group(selected_group_id, fact_table_id, dimension_table_id),
        _group(other_group_id, fact_table_id),
    ]
    bound = _bound(shape, preselected=preselected)
    bound.model = SimpleNamespace(id="model-1", display_name="Sales")
    bound.resolved_measures = [SimpleNamespace(**shape.measures[0])]
    bound.resolved_filters = []
    bound.resolved_filter_dimensions_by_name = {"year": shape.dimensions[0]}
    return shape, bound, selected_group_id, other_group_id


def _governed_discovery_fixture():
    """Build a discovery request ambiguous until its default filter is merged."""
    shape = _shape(groups=[], alias_fact=True)
    fact_table_id = next(
        table_id
        for table_id, table in shape.tables_by_id.items()
        if table.get("table_type") == "fact" and not table.get("alias_of_table_id")
    )
    alias_fact_table_id = next(
        table_id
        for table_id, table in shape.tables_by_id.items()
        if table.get("alias_of_table_id")
    )
    projected_dimension_table_id = next(
        table_id
        for table_id, table in shape.tables_by_id.items()
        if table.get("table_type") == "dim_detail"
    )
    default_filter_table_id = _id()
    default_filter_column_id = _id()
    shape.tables_by_id[default_filter_table_id] = {
        "id": default_filter_table_id,
        "table_type": "dim_detail",
    }
    shape.columns_by_id[default_filter_column_id] = {
        "id": default_filter_column_id,
        "model_table_id": default_filter_table_id,
        "column_name": "region",
    }
    shape.physical_columns_all.add("region")
    shape.physical_columns_visible.add("region")
    projected_dimension = shape.dimensions[0]
    default_filter_dimension = {
        **projected_dimension,
        "id": _id(),
        "name": "region",
        "source_column_id": default_filter_column_id,
    }
    shape.dimensions = [projected_dimension, default_filter_dimension]
    selected_group_id = _id()
    other_group_id = _id()
    shape.fact_groups = [
        _group(
            selected_group_id,
            fact_table_id,
            projected_dimension_table_id,
            default_filter_table_id,
        ),
        _group(other_group_id, fact_table_id, projected_dimension_table_id),
    ]
    bound = _bound(shape)
    bound.model = SimpleNamespace(id="model-1", display_name="Sales")
    bound.resolved_measures = [SimpleNamespace(**shape.measures[0])]
    bound.resolved_dimensions = [projected_dimension]
    bound.resolved_dimensions_by_name = {
        "year": projected_dimension,
        "region": default_filter_dimension,
    }
    bound.resolved_filter_dimensions_by_name = dict(bound.resolved_dimensions_by_name)
    bound.resolved_filters = []
    bound.logical_query.requested_dimensions = ["year"]
    bound.logical_query.order_by = [("year", "asc")]
    return shape, bound, selected_group_id


def _deploy_governed_graph(shape, bound):
    """Give handler fixtures a real pinned, to-one source graph for RLS."""
    from shared.db.models import Dimension, Measure
    from shared.deploy_resolver_core import coerce_snapshot_column

    bound.model.deployed_version_id = _id()
    source_id = _id()
    canonical_fact = next(
        table for table in shape.tables_by_id.values()
        if table["table_type"] == "fact" and not table.get("alias_of_table_id")
    )
    for index, table in enumerate(shape.tables_by_id.values()):
        table.update(source_id=source_id, alias=f"t{index}")
    for column in shape.columns_by_id.values():
        column["data_type"] = "NUMERIC"
    dimensions = [
        table for table in shape.tables_by_id.values()
        if table["table_type"] == "dim_detail" and not table.get("alias_of_table_id")
    ]
    for index, dimension in enumerate(dimensions):
        foreign_key = _id()
        shape.columns_by_id[foreign_key] = {
            "id": foreign_key, "model_table_id": canonical_fact["id"],
            "column_name": f"dimension_{index}_id", "data_type": "NUMERIC",
        }
        dimension_key = next(
            column["id"] for column in shape.columns_by_id.values()
            if column["model_table_id"] == dimension["id"]
        )
        shape.join_rows.append({
            "id": _id(), "left_table_id": canonical_fact["id"],
            "left_column_id": foreign_key, "right_table_id": dimension["id"],
            "right_column_id": dimension_key, "join_type": "left",
            "cardinality": "many_to_one",
        })
    for alias in shape.tables_by_id.values():
        if not alias.get("alias_of_table_id"):
            continue
        for column in list(shape.columns_by_id.values()):
            if column["model_table_id"] == alias["alias_of_table_id"]:
                alias_column = {**column, "id": _id(), "model_table_id": alias["id"],
                                "alias_of_column_id": column["id"]}
                shape.columns_by_id[alias_column["id"]] = alias_column

    def semantic_object(row, model_cls):
        if not isinstance(row, dict):
            return row
        columns = model_cls.__table__.columns
        return SimpleNamespace(**{
            key: coerce_snapshot_column(value, columns[key]) if key in columns else value
            for key, value in row.items()
        })

    bound.resolved_measures = [semantic_object(row, Measure) for row in shape.measures]
    bound.resolved_dimensions = [semantic_object(row, Dimension) for row in bound.resolved_dimensions]
    bound.resolved_dimensions_by_name = {
        row["name"]: semantic_object(row, Dimension) for row in shape.dimensions
    }
    bound.resolved_filter_dimensions_by_name = dict(bound.resolved_dimensions_by_name)


def _dimension_alias(shape, dimension_id):
    """Add a dimension alias of one dimension table; its columns come at deploy."""
    alias_id = _id()
    shape.tables_by_id[alias_id] = {
        "id": alias_id, "table_type": "dim_detail", "alias_of_table_id": dimension_id,
    }
    return alias_id


def _alias_join(shape, join, alias_id, **changes):
    """The same join from the fact, reaching the dimension alias instead."""
    key_name = shape.columns_by_id[join["right_column_id"]]["column_name"]
    alias_key = next(
        column["id"] for column in shape.columns_by_id.values()
        if column["model_table_id"] == alias_id and column["column_name"] == key_name
    )
    return {**join, "id": _id(), "right_table_id": alias_id, "right_column_id": alias_key, **changes}


# A measure belongs only to groups that bind its own fact table by id
# (Bug-11709), so two groups differ in path only through the dimension
# tables they bind: here a dimension alias joined differently.
@pytest.mark.asyncio
@pytest.mark.parametrize("unsafe_join", ["one_to_many", "many_to_many", "disconnected"])
@pytest.mark.parametrize("reverse_joins", [False, True])
async def test_security_reachability_selects_preserving_alias(unsafe_join, reverse_joins):
    from copy import deepcopy
    from src.semantic.snapshot_resolver import select_governed_fact_group_for_bound_query

    shape, bound, _canonical_group, alias_group = _governed_handler_fixture()
    _canonical, owner, _fact_alias = list(shape.tables_by_id)
    owner_alias = _dimension_alias(shape, owner)
    for table_id, table in shape.tables_by_id.items():
        table["physical_name"] = "public.permissions" if table_id in (owner, owner_alias) else "public.orders"
    shape.fact_groups[1]["table_bindings"].append({"model_table_id": owner_alias})
    _deploy_governed_graph(shape, bound)
    _ask_row_count(bound)
    canonical_join = shape.join_rows[0]
    alias_join = _alias_join(shape, canonical_join, owner_alias, cardinality="many_to_one")
    if unsafe_join == "disconnected":
        shape.join_rows = [alias_join]
    else:
        canonical_join["cardinality"] = unsafe_join
        shape.join_rows.append(alias_join)
    if reverse_joins:
        shape.join_rows.reverse()
    original_tables = deepcopy(shape.tables_by_id)
    original_columns = deepcopy(shape.columns_by_id)
    original_column_id = shape.measures[0]["source_column_id"]

    selected = await select_governed_fact_group_for_bound_query(
        bound, AsyncMock(), model_label="Sales",
        security_column_owners=(("tenant_id", "permissions"),),
    )

    assert selected == alias_group
    assert bound.logical_query.composed_fact_group_id == alias_group
    assert shape.tables_by_id == original_tables
    assert shape.columns_by_id == original_columns
    assert shape.measures[0]["source_column_id"] == original_column_id


@pytest.mark.asyncio
async def test_security_reachability_refuses_when_every_candidate_multiplies_rows():
    from src.semantic.snapshot_resolver import select_governed_fact_group_for_bound_query

    shape, bound, _selected_group, _other = _governed_handler_fixture()
    for table in shape.tables_by_id.values():
        table["physical_name"] = "public.permissions" if table["table_type"] == "dim_detail" else "public.orders"
    _deploy_governed_graph(shape, bound)
    shape.join_rows[0]["cardinality"] = "one_to_many"
    with pytest.raises(UnsupportedComposedQueryError, match="holds every field of this question together"):
        await select_governed_fact_group_for_bound_query(
            bound, AsyncMock(), model_label="Sales",
            security_column_owners=(("tenant_id", "permissions"),),
        )
    assert bound.logical_query.composed_fact_group_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize("cardinality", ["many_to_one", "one_to_many"])
async def test_no_column_query_uses_existing_source_security_base(cardinality):
    from copy import copy
    from src.rewrite.source_sql import _build_no_columns_sql
    from src.semantic.snapshot_resolver import select_governed_fact_group_for_bound_query

    shape, bound, selected_group, _other = _governed_handler_fixture()
    # Make the unrelated alias sort first: a model-wide fallback must not
    # choose another group's occurrence for this selected candidate.
    old_alias_id = next(key for key, table in shape.tables_by_id.items() if table.get("alias_of_table_id"))
    alias_table = shape.tables_by_id.pop(old_alias_id)
    alias_table["id"] = "00000000-0000-0000-0000-000000000001"
    shape.tables_by_id[alias_table["id"]] = alias_table
    shape.fact_groups[1]["table_bindings"][0]["model_table_id"] = alias_table["id"]
    for table in shape.tables_by_id.values():
        table["physical_name"] = "public.permissions" if table["table_type"] == "dim_detail" else "public.orders"
    _deploy_governed_graph(shape, bound)
    shape.join_rows[0]["cardinality"] = cardinality
    bound.resolved_measures = []
    bound.logical_query.raw_query = "SELECT 1 FROM sales"
    bound.logical_query.from_tables = ["sales"]
    if cardinality == "many_to_one":
        candidate = copy(bound)
        candidate.logical_query = copy(bound.logical_query)
        candidate.logical_query.composed_fact_group_id = selected_group
        sql = await _build_no_columns_sql(
            candidate, AsyncMock(), "postgres",
            security_column_owners=(("tenant_id", "permissions"),),
        )
        assert "permissions" in sql
    operation = select_governed_fact_group_for_bound_query(
        bound, AsyncMock(), model_label="Sales",
        security_column_owners=(("tenant_id", "permissions"),),
    )
    if cardinality == "many_to_one":
        assert await operation == selected_group
    else:
        with pytest.raises(UnsupportedComposedQueryError, match="holds every field of this question together"):
            await operation
        assert bound.logical_query.composed_fact_group_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize("difference", [None, "orientation", "join_column", "mandatory_population"])
@pytest.mark.parametrize("reverse_rows", [False, True])
async def test_population_proof_distinguishes_equivalent_and_different_alias_paths(difference, reverse_rows):
    from src.semantic.snapshot_resolver import select_governed_fact_group_for_bound_query

    shape, bound, canonical_group, alias_group = _governed_handler_fixture()
    canonical, dimension, _fact_alias = list(shape.tables_by_id)
    alias = _dimension_alias(shape, dimension)
    for table_id, table in shape.tables_by_id.items():
        table["physical_name"] = "public.calendar" if table_id in (dimension, alias) else "public.orders"
    shape.fact_groups[1]["table_bindings"].append({"model_table_id": alias})
    _deploy_governed_graph(shape, bound)
    _ask_row_count(bound)
    bound.resolved_dimensions = [bound.resolved_dimensions_by_name["year"]]
    bound.logical_query.grain = ["year"]
    alias_join = _alias_join(shape, shape.join_rows[0], alias)
    if difference == "orientation":
        alias_join["join_type"] = "inner"
    elif difference == "join_column":
        alias_join["left_column_id"] = next(
            column["id"] for column in shape.columns_by_id.values()
            if column["model_table_id"] == canonical and column["column_name"] == "sales"
        )
    elif difference == "mandatory_population":
        alias_join["population_participation"] = "population_defining"
    shape.join_rows.append(alias_join)
    if reverse_rows:
        shape.fact_groups.reverse()
        shape.join_rows.reverse()
    operation = select_governed_fact_group_for_bound_query(bound, AsyncMock(), model_label="Sales")
    if difference is None:
        assert await operation == min(canonical_group, alias_group)
    else:
        with pytest.raises(UnsupportedComposedQueryError, match="more than one fact group holds every field"):
            await operation
        assert bound.logical_query.composed_fact_group_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize("row_count", [False, True])
async def test_equivalent_no_column_groups_are_proven_before_selection(row_count):
    from src.semantic.snapshot_resolver import select_governed_fact_group_for_bound_query

    shape, bound, canonical_group, alias_group = _governed_handler_fixture()
    for table in shape.tables_by_id.values():
        table["physical_name"] = "public.calendar" if table["table_type"] == "dim_detail" else "public.orders"
    _deploy_governed_graph(shape, bound)
    bound.resolved_measures = [SimpleNamespace(name="__row_count")] if row_count else []
    bound.logical_query.raw_query = "SELECT COUNT(*) FROM sales" if row_count else "SELECT 1 FROM sales"
    bound.logical_query.from_tables = ["sales"]
    selected = await select_governed_fact_group_for_bound_query(bound, AsyncMock(), model_label="Sales")
    assert selected == min(canonical_group, alias_group)


@pytest.mark.asyncio
async def test_incompatible_alias_leaf_is_ineligible_before_equivalence():
    from src.semantic.snapshot_resolver import select_governed_fact_group_for_bound_query

    shape, bound, _canonical_group, _alias_group = _governed_handler_fixture()
    # A proven tie picks the lowest id: give it to the alias group, so only
    # the alias leaf check can leave the canonical group selected.
    canonical_group = "ffffffff-ffff-ffff-ffff-ffffffffffff"
    shape.fact_groups[0]["id"] = canonical_group
    shape.fact_groups[1]["id"] = "00000000-0000-0000-0000-000000000000"
    _canonical, dimension, _fact_alias = list(shape.tables_by_id)
    alias = _dimension_alias(shape, dimension)
    shape.fact_groups[1]["table_bindings"].append({"model_table_id": alias})
    for table in shape.tables_by_id.values():
        table["physical_name"] = "public.calendar" if table["table_type"] == "dim_detail" else "public.orders"
    _deploy_governed_graph(shape, bound)
    bound.resolved_dimensions = [bound.resolved_dimensions_by_name["year"]]
    bound.logical_query.grain = ["year"]
    shape.join_rows.append(_alias_join(shape, shape.join_rows[0], alias))
    for column in shape.columns_by_id.values():
        if column["model_table_id"] == alias and column["column_name"] == "year":
            column["data_type"] = "text"
    assert await select_governed_fact_group_for_bound_query(
        bound, AsyncMock(), model_label="Sales",
    ) == canonical_group


@pytest.mark.asyncio
async def test_different_effective_security_owners_are_not_equivalent():
    from src.semantic.snapshot_resolver import select_governed_fact_group_for_bound_query

    shape, bound, _selected = _governed_discovery_fixture()
    canonical, year, alias, region = list(shape.tables_by_id)
    for table_id, table in shape.tables_by_id.items():
        table["physical_name"] = (
            "public.calendar_access" if table_id == year else
            "public.region_access" if table_id == region else "public.orders"
        )
    shape.fact_groups[0]["table_bindings"] = [
        {"model_table_id": table_id} for table_id in (canonical, year)
    ]
    shape.fact_groups[1]["table_bindings"] = [
        {"model_table_id": table_id} for table_id in (canonical, region)
    ]
    _deploy_governed_graph(shape, bound)
    _ask_row_count(bound)
    region_join = next(join for join in shape.join_rows if join["right_table_id"] == region)
    canonical_fk = shape.columns_by_id[region_join["left_column_id"]]
    alias_fk = next(
        column["id"] for column in shape.columns_by_id.values()
        if column["model_table_id"] == alias and column["column_name"] == canonical_fk["column_name"]
    )
    shape.join_rows.append({
        **region_join, "id": _id(), "left_table_id": alias, "left_column_id": alias_fk,
    })
    for owner in (year, region):
        column_id = _id()
        shape.columns_by_id[column_id] = {
            "id": column_id, "model_table_id": owner,
            "column_name": "tenant_id", "data_type": "text",
        }
    bound.resolved_dimensions = []
    bound.logical_query.requested_dimensions = []
    bound.logical_query.order_by = []
    with pytest.raises(UnsupportedComposedQueryError, match="not declared to hold the same rows"):
        await select_governed_fact_group_for_bound_query(
            bound, AsyncMock(), model_label="Sales",
            security_column_owners=(("tenant_id", "calendar_access"), ("tenant_id", "region_access")),
        )
    assert bound.logical_query.composed_fact_group_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize("reverse_ids", [False, True])
async def test_inequivalent_candidates_refuse_regardless_of_group_id_order(reverse_ids):
    """Matrix: first/lowest FactGroup id cannot resolve inequivalent candidates."""
    from src.semantic.snapshot_resolver import select_governed_fact_group_for_bound_query

    shape, bound, canonical_group, alias_group = _governed_handler_fixture()
    _canonical, dimension, _fact_alias = list(shape.tables_by_id)
    alias = _dimension_alias(shape, dimension)
    for table_id, table in shape.tables_by_id.items():
        table["physical_name"] = "public.calendar" if table_id in (dimension, alias) else "public.orders"
    shape.fact_groups[1]["table_bindings"].append({"model_table_id": alias})
    _deploy_governed_graph(shape, bound)
    _ask_row_count(bound)
    bound.resolved_dimensions = [bound.resolved_dimensions_by_name["year"]]
    bound.logical_query.grain = ["year"]
    shape.join_rows.append(_alias_join(
        shape, shape.join_rows[0], alias, population_participation="population_defining",
    ))
    if reverse_ids:
        shape.fact_groups.reverse()
    with pytest.raises(UnsupportedComposedQueryError, match="not declared to hold the same rows"):
        await select_governed_fact_group_for_bound_query(bound, AsyncMock(), model_label="Sales")
    assert bound.logical_query.composed_fact_group_id is None


def _actual_binder_governed_shape(*, alias_only: bool = False) -> tuple[DeployedShape, str]:
    """Build the deployed rows used by the real binder/API preparation path."""
    shape = _shape(groups=[], alias_fact=True)
    fact_table_id = next(
        table_id
        for table_id, table in shape.tables_by_id.items()
        if table.get("table_type") == "fact" and not table.get("alias_of_table_id")
    )
    alias_fact_table_id = next(
        table_id
        for table_id, table in shape.tables_by_id.items()
        if table.get("alias_of_table_id")
    )
    dimension_table_id = next(
        table_id
        for table_id, table in shape.tables_by_id.items()
        if table.get("table_type") == "dim_detail"
    )
    selected_group_id = _id()
    other_group_id = _id()
    shape.fact_groups = [
        _group(selected_group_id, fact_table_id, dimension_table_id),
        _group(other_group_id, alias_fact_table_id if alias_only else fact_table_id),
    ]
    shape.measures = [SimpleNamespace(**shape.measures[0])]
    shape.dimensions = [SimpleNamespace(**shape.dimensions[0])]
    shape.semantic_programs = []
    return shape, selected_group_id


def test_sole_exact_group_is_chosen_from_direct_measure_and_dimension():
    group_id = _id()
    # The helper must inspect the resolved fields, not the empty raw SQL in
    # LogicalQuery.  The group itself carries the fact and dimension members.
    shape = _shape(groups=[])
    table_ids = list(shape.tables_by_id)
    shape.fact_groups = [_group(group_id, *table_ids)]
    shape.measures = [shape.measures[0]]
    shape.dimensions = [shape.dimensions[0]]
    bound = _bound(shape)
    bound.resolved_measures = list(shape.measures)
    bound.resolved_filters = []
    bound.resolved_dimensions = list(shape.dimensions)

    assert select_fact_group_for_bound_query(bound, model_label="Sales") == group_id
    assert bound.logical_query.composed_fact_group_id == group_id


def test_no_fact_groups_returns_none_without_setting_internal_marker():
    shape = DeployedShape(
        measures=[],
        dimensions=[],
        hidden_column_ids=set(),
        physical_columns_all=set(),
        physical_columns_visible=set(),
    )
    bound = _bound(shape)

    assert select_fact_group_for_bound_query(bound, model_label="Sales") is None
    assert bound.logical_query.composed_fact_group_id is None


def test_zero_candidate_refuses_instead_of_falling_back_to_first_group():
    shape = _shape(groups=[])
    table_ids = list(shape.tables_by_id)
    shape.fact_groups = [_group(_id(), table_ids[0])]
    bound = _bound(shape)
    bound.resolved_measures = list(shape.measures)
    bound.resolved_dimensions = list(shape.dimensions)

    with pytest.raises(
        UnsupportedComposedQueryError,
        match="holds every field of this question together",
    ):
        select_fact_group_for_bound_query(bound, model_label="Sales")
    assert bound.logical_query.composed_fact_group_id is None


@pytest.mark.parametrize("reverse", [False, True])
def test_two_qualifying_candidates_refuse_independent_of_declaration_order(reverse):
    first_id = _id()
    second_id = _id()
    shape = _shape(groups=[], alias_fact=True)
    table_ids = list(shape.tables_by_id)
    canonical_fact_id, dimension_table_id, alias_fact_id = table_ids
    groups = [
        _group(first_id, canonical_fact_id, dimension_table_id),
        _group(second_id, canonical_fact_id, dimension_table_id),
        # An alias of the fact does not carry its measure (Bug-11709).
        _group(_id(), alias_fact_id, dimension_table_id),
    ]
    shape.fact_groups = list(reversed(groups)) if reverse else groups
    bound = _bound(shape)
    _ask_row_count(bound)
    bound.resolved_dimensions = list(shape.dimensions)

    with pytest.raises(
        UnsupportedComposedQueryError,
        match="more than one fact group holds every field of this question",
    ):
        select_fact_group_for_bound_query(bound, model_label="Sales")
    assert bound.logical_query.composed_fact_group_id is None


def test_existing_preselected_child_is_preserved():
    group_id = _id()
    shape = _shape(groups=[])
    shape.fact_groups = [_group(group_id, *shape.tables_by_id)]
    bound = _bound(shape, preselected=group_id)

    assert select_fact_group_for_bound_query(bound, model_label="Sales") == group_id
    assert bound.logical_query.composed_fact_group_id == group_id


def test_preselected_group_of_linked_facts_is_kept_on_rebind():
    """Bug-13093: a child whose group was chosen with exact linked-fact source
    SQL is bound again (completed model relation); the same group stays valid.
    A group of two facts chosen here, unpinned, is still refused."""
    shape = _shape(groups=[], alias_fact=True)
    group_id = _id()
    shape.fact_groups = [_group(group_id, *shape.tables_by_id)]

    pinned = _bound(shape, preselected=group_id)
    assert select_fact_group_for_bound_query(pinned, model_label="Budget") == group_id

    unpinned = _bound(shape)
    unpinned.resolved_dimensions = list(shape.dimensions)
    with pytest.raises(UnsupportedComposedQueryError, match="exact multi-fact execution is not enabled"):
        select_fact_group_for_bound_query(unpinned, model_label="Budget")


def _policy_dimension_id(shape, name):
    return next(
        str(dim["id"] if isinstance(dim, dict) else dim.id)
        for dim in shape.dimensions
        if (dim["name"] if isinstance(dim, dict) else dim.name) == name
    )


def test_preselected_child_rejects_post_persona_filter_outside_declared_group():
    shape = _shape(groups=[], alias_fact=True)
    fact_table_id = next(
        table_id
        for table_id, table in shape.tables_by_id.items()
        if table.get("table_type") == "fact" and not table.get("alias_of_table_id")
    )
    alias_fact_table_id = next(
        table_id
        for table_id, table in shape.tables_by_id.items()
        if table.get("alias_of_table_id")
    )
    dimension_table_id = next(
        table_id
        for table_id, table in shape.tables_by_id.items()
        if table.get("table_type") == "dim_detail"
    )
    selected_group_id = _id()
    covering_group_id = _id()
    shape.fact_groups = [
        _group(selected_group_id, alias_fact_table_id),
        _group(covering_group_id, fact_table_id, dimension_table_id),
    ]
    bound = _bound(shape, preselected=selected_group_id)
    bound.resolved_measures = list(shape.measures)
    bound.resolved_filters = []
    merge_default_filters(
        SimpleNamespace(default_filters={_policy_dimension_id(shape, "year"): "2024"}),
        bound,
    )

    with pytest.raises(
        UnsupportedComposedQueryError,
        match="chosen fact group does not hold every field",
    ) as error:
        select_fact_group_for_bound_query(bound, model_label="Sales")
    assert selected_group_id not in str(error.value)
    assert bound.logical_query.composed_fact_group_id == selected_group_id


def test_filter_only_dimension_is_part_of_group_selection():
    shape = _shape(groups=[])
    table_ids = list(shape.tables_by_id)
    second_fact_id = _id()
    shape.tables_by_id[second_fact_id] = {
        "id": second_fact_id,
        "table_type": "fact",
    }
    group_id = _id()
    other_group_id = _id()
    shape.fact_groups = [
        _group(group_id, table_ids[0], table_ids[1]),
        _group(other_group_id, second_fact_id),
    ]
    bound = _bound(shape)
    bound.resolved_filter_dimensions_by_name = {"year": shape.dimensions[0]}
    bound.resolved_filters = [SimpleNamespace(dimension_name="year")]

    assert select_fact_group_for_bound_query(bound, model_label="Sales") == group_id


def test_persona_default_filter_is_bound_before_group_selection():
    shape = _shape(groups=[], alias_fact=True)
    fact_table_id = next(
        table_id
        for table_id, table in shape.tables_by_id.items()
        if table.get("table_type") == "fact" and not table.get("alias_of_table_id")
    )
    alias_fact_table_id = next(
        table_id
        for table_id, table in shape.tables_by_id.items()
        if table.get("alias_of_table_id")
    )
    dimension_table_id = next(
        table_id
        for table_id, table in shape.tables_by_id.items()
        if table.get("table_type") == "dim_detail"
    )
    selected_group_id = _id()
    other_group_id = _id()
    shape.fact_groups = [
        _group(selected_group_id, fact_table_id, dimension_table_id),
        _group(other_group_id, alias_fact_table_id),
    ]
    bound = _bound(shape)
    bound.resolved_measures = [SimpleNamespace(**shape.measures[0])]
    bound.resolved_filters = []

    # The measure alone is covered by both groups. A mandatory persona filter
    # adds the dimension dependency before the same selector is called.
    merge_default_filters(
        SimpleNamespace(default_filters={_policy_dimension_id(shape, "year"): "2024"}),
        bound,
    )

    assert select_fact_group_for_bound_query(bound, model_label="Sales") == selected_group_id


@pytest.mark.asyncio
async def test_execute_preparation_defers_selection_until_persona_defaults_are_merged():
    from src.api import routes

    shape, bound, selected_group_id, _other_group_id = _governed_handler_fixture()
    body = routes.ExecuteRequest(
        model_id="model-1",
        raw_query="SELECT sales FROM sales",
        protocol="jdbc",
        force_route="raw",
    )
    logical_query = bound.logical_query
    persona = SimpleNamespace(default_filters={_policy_dimension_id(shape, "year"): "2024"})
    binder = AsyncMock(return_value=bound)

    with (
        patch('src.security.persona_gate.bind_query_with_persona_surface', new=binder),
        patch('src.security.persona_gate.enforce_persona_gate', new=AsyncMock()),
    ):
        preparation = await routes._prepare_governed_query(
            logical_query,
            body,
            AsyncMock(),
            principal=None,
            persona_id=None,
            persona=persona,
            user_identity="analyst@example.com",
            tenant_id="tenant-1",
        )

    assert binder.call_args.kwargs["defer_fact_group_selection"] is True
    assert preparation.bound is bound
    assert preparation.persona_defaults_applied
    assert bound.logical_query.composed_fact_group_id == selected_group_id
    assert [item.dimension_name for item in bound.resolved_filters] == ["year"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["bind", "fact_group"])
@pytest.mark.parametrize("composed", [False, True])
async def test_governed_preparation_preserves_refusal_type(stage, composed):
    from fastapi import HTTPException
    from src.api import routes

    _, bound, _, _ = _governed_handler_fixture()
    body = routes.ExecuteRequest(model_id="model-1", raw_query="SELECT sales FROM sales")
    message = "The requested fields are unavailable."
    error = (UnsupportedComposedQueryError if composed else SemanticBindingError)(message)
    with (
        patch("src.security.persona_gate.bind_query_with_persona_surface",
              AsyncMock(return_value=bound, side_effect=error if stage == "bind" else None)),
        patch("src.api.governed_query.select_governed_fact_group", AsyncMock(side_effect=error)),
        pytest.raises(HTTPException) as refused,
    ):
        await routes._prepare_governed_query(
            bound.logical_query, body, AsyncMock(), principal=None, persona_id=None,
            persona=None, user_identity="analyst@example.test", tenant_id="tenant",
        )

    assert refused.value.status_code == 422
    assert refused.value.__cause__ is error
    assert refused.value.detail == (
        {"error_type": "composed_query_unsupported", "message": message} if composed else message
    )


@pytest.mark.asyncio
async def test_execute_preparation_keeps_preselected_child_on_declared_group():
    from fastapi import HTTPException, status
    from src.api import routes

    shape, bound, _selected_group_id, other_group_id = _governed_handler_fixture()
    bound.logical_query.composed_fact_group_id = other_group_id
    body = routes.ExecuteRequest(
        model_id="model-1",
        raw_query="SELECT sales FROM sales",
        protocol="jdbc",
        force_route="raw",
    )
    persona = SimpleNamespace(default_filters={_policy_dimension_id(shape, "year"): "2024"})

    with (
        patch('src.security.persona_gate.bind_query_with_persona_surface', new=AsyncMock(return_value=bound)),
        patch('src.security.persona_gate.enforce_persona_gate', new=AsyncMock()),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await routes._prepare_governed_query(
                bound.logical_query,
                body,
                AsyncMock(),
                principal=None,
                persona_id=None,
                persona=persona,
                user_identity="analyst@example.com",
                tenant_id="tenant-1",
            )

    assert exc_info.value.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert exc_info.value.detail["error_type"] == "composed_query_unsupported"
    assert "chosen fact group does not hold every field" in exc_info.value.detail["message"]
    assert other_group_id not in str(exc_info.value.detail)


@pytest.mark.asyncio
@pytest.mark.parametrize("bypass", [False, True])
async def test_execute_selects_after_compiling_effective_row_security(bypass):
    from src.api import routes
    from shared.security.predicate_compiler import CompiledPredicate

    shape, bound, secured_group, _other = _governed_handler_fixture()
    for table in shape.tables_by_id.values():
        table["physical_name"] = (
            "public.permissions" if table["table_type"] == "dim_detail" else "public.orders"
        )
    _deploy_governed_graph(shape, bound)
    _ask_row_count(bound)
    compiled = CompiledPredicate(
        sql_expression='"tenant_id" = 7', active_rule_ids=("tenant-rule",),
        security_dimension_columns=("tenant_id",),
        security_column_owners=(("tenant_id", "permissions"),),
    )

    async def _compile(*_args, **_kwargs):
        assert bound.logical_query.composed_fact_group_id is None
        return compiled

    body = routes.ExecuteRequest(
        model_id="model-1", raw_query="SELECT sales FROM sales",
        protocol="jdbc", force_route="raw",
    )
    with (
        patch('src.security.persona_gate.bind_query_with_persona_surface', new=AsyncMock(return_value=bound)),
        patch('src.security.persona_gate.enforce_persona_gate', new=AsyncMock()),
        patch('src.rewrite.query_rewriter.resolve_target_dialect_for_bound', new=AsyncMock(return_value='postgres')),
        patch('src.security.compile_row_security', new=AsyncMock(side_effect=_compile)) as compiler,
    ):
        operation = routes._prepare_governed_query(
            bound.logical_query, body, AsyncMock(), principal=SimpleNamespace(),
            persona_id=None,
            persona=SimpleNamespace(default_filters={}, bypass_row_security=bypass),
            user_identity="analyst@example.com", tenant_id="tenant-1",
        )
        preparation = await operation
        expected_group = min(secured_group, _other) if bypass else secured_group
        # Bypassed rules cannot bias the decision. The two bare-fact source
        # populations are equivalent, so the proven tie is deterministic.
        assert bound.logical_query.composed_fact_group_id == expected_group
        assert preparation.compiled_rls is compiled
        assert preparation.rls_policy_hash == compiled.policy_hash
        assert compiler.await_count == 2
        assert {call.kwargs["model_scope"]["group_id"] for call in compiler.await_args_list} == {secured_group, _other}


@pytest.mark.asyncio
async def test_execute_handler_uses_real_binder_and_selection_after_persona_defaults():
    from shared.db.models import Model
    from src.api import routes

    shape, selected_group_id = _actual_binder_governed_shape()
    model = SimpleNamespace(
        id="model-1",
        slug="sales",
        display_name="Sales",
        deployed_version_id="version-1",
        deploy_epoch=1,
    )
    logical_query = LogicalQuery(
        model_id="model-1",
        protocol="jdbc",
        raw_query="SELECT sales FROM sales",
        requested_measures=["sales"],
        requested_dimensions=[],
        filters=[],
        grain=[],
        order_by=[],
        limit=None,
        offset=None,
        query_fingerprint="handler-selection",
        from_tables=["sales"],
    )
    body = routes.ExecuteRequest(
        model_id="model-1",
        raw_query=logical_query.raw_query,
        protocol="jdbc",
        force_route="raw",
    )
    persona = SimpleNamespace(
        id="persona-1",
        default_filters={_policy_dimension_id(shape, "year"): "2024"},
        included_measure_ids=[],
        included_dimension_ids=[],
        included_hierarchy_ids=[],
    )
    db = AsyncMock()

    async def _get(model_type, _model_id):
        return model if model_type is Model else None

    db.get = AsyncMock(side_effect=_get)
    db.execute = AsyncMock(
        return_value=SimpleNamespace(
            scalars=lambda: SimpleNamespace(all=lambda: [])
        )
    )
    route = AsyncMock(side_effect=RuntimeError("route reached after selection"))
    with (
        patch('src.api.query_parameters._parse', new=lambda _body: logical_query),
        patch('src.security.persona_gate.enforce_persona_gate', new=AsyncMock()),
        patch('src.api.governed_query._route_prepared_query', new=route),
        patch("src.semantic.binder._load_model", new=AsyncMock(return_value=model)),
        patch(
            "src.semantic.binder.resolve_deployed_shape",
            new=AsyncMock(return_value=shape),
        ),
        patch(
            "src.semantic.snapshot_resolver.resolve_deployed_shape",
            new=AsyncMock(return_value=shape),
        ),
    ):
        with pytest.raises(RuntimeError, match="route reached after selection"):
            await routes._handle_execute(
                body,
                db,
                user_identity="analyst@example.com",
                persona_id="persona-1",
                persona=persona,
                tenant_id="tenant-1",
            )

    route.assert_awaited_once()
    preparation = route.await_args.args[0]
    assert preparation.bound.logical_query.composed_fact_group_id == selected_group_id
    assert [item.dimension_name for item in preparation.bound.resolved_filters] == ["year"]


@pytest.mark.asyncio
async def test_explain_defers_selection_until_persona_defaults_are_merged():
    import src.api.query_parameters as qr_query_parameters

    from fastapi import HTTPException
    from src.api import routes

    shape, bound, selected_group_id, _other_group_id = _governed_handler_fixture()
    body = routes.ExecuteRequest(
        model_id="model-1",
        raw_query="SELECT sales FROM sales",
        protocol="jdbc",
        force_route="raw",
    )
    persona = SimpleNamespace(default_filters={_policy_dimension_id(shape, "year"): "2024"})
    binder = AsyncMock(return_value=bound)
    route = AsyncMock(side_effect=ValueError("route reached after selection"))

    with (
        patch.object(qr_query_parameters, "_bind_query_parameters", new=AsyncMock()),
        patch('src.api.query_parameters._parse', new=lambda _body: bound.logical_query),
        patch('src.security.persona_gate.bind_query_with_persona_surface', new=binder),
        patch('src.security.persona_gate.enforce_persona_gate', new=AsyncMock()),
        patch('src.routing.router.route_query', new=route),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await routes._handle_explain(
                body,
                AsyncMock(),
                persona=persona,
            )

    assert exc_info.value.status_code == 422
    assert exc_info.value.detail == "route reached after selection"
    assert binder.call_args.kwargs["defer_fact_group_selection"] is True
    assert bound.logical_query.composed_fact_group_id == selected_group_id
    assert [item.dimension_name for item in bound.resolved_filters] == ["year"]
    route.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["composition", "bind", "fact_group"])
async def test_validate_keeps_composition_refusal_and_message(stage):
    from fastapi import HTTPException
    from src.api import routes

    _, bound, _, _ = _governed_handler_fixture()
    body = routes.ExecuteRequest(model_id="model-1", raw_query="SELECT sales FROM sales")
    message = "The selected fields have no common fact group."
    error = UnsupportedComposedQueryError(message)
    user = SimpleNamespace(email="analyst@example.test", tenant_id="tenant")
    composition = HTTPException(422, {"message": message, "error_type": "composed_query_unsupported"})
    with (
        patch("src.api.query_parameters._bind_query_parameters", new=AsyncMock()),
        patch("src.api.query_parameters._parse", return_value=bound.logical_query),
        patch("src.api.composed_query._is_independent_totals_request", AsyncMock(return_value=False)),
        patch("src.api.composed_query._prepare_composed_request", AsyncMock(side_effect=composition)),
        patch("src.security.persona_gate.bind_query_with_persona_surface",
              AsyncMock(return_value=bound, side_effect=error if stage == "bind" else None)),
        patch("src.api.governed_query.select_governed_fact_group", AsyncMock(side_effect=error)),
    ):
        response = await routes._handle_validate(
            body, AsyncMock(), current_user=user if stage == "composition" else None,
        )

    assert not response.ok
    assert response.error_type == "composed_query_unsupported"
    assert response.errors == [message]


@pytest.mark.asyncio
async def test_validate_defers_selection_until_persona_defaults_are_merged():
    import src.api.query_parameters as qr_query_parameters

    from src.api import routes

    shape, bound, selected_group_id, _other_group_id = _governed_handler_fixture()
    bound.resolved_dimensions_by_name = {"year": shape.dimensions[0]}
    body = routes.ExecuteRequest(
        model_id="model-1",
        raw_query="SELECT sales FROM sales",
        protocol="jdbc",
        force_route="raw",
    )
    persona = SimpleNamespace(default_filters={_policy_dimension_id(shape, "year"): "2024"})
    binder = AsyncMock(return_value=bound)

    with (
        patch.object(qr_query_parameters, "_bind_query_parameters", new=AsyncMock()),
        patch('src.api.query_parameters._parse', new=lambda _body: bound.logical_query),
        patch('src.security.persona_gate.bind_query_with_persona_surface', new=binder),
        patch('src.security.persona_gate.enforce_persona_gate', new=AsyncMock()),
    ):
        response = await routes._handle_validate(
            body,
            AsyncMock(),
            persona=persona,
        )

    assert response.ok is True
    assert binder.call_args.kwargs["defer_fact_group_selection"] is True
    assert bound.logical_query.composed_fact_group_id == selected_group_id
    assert [item.dimension_name for item in bound.resolved_filters] == ["year"]


@pytest.mark.asyncio
async def test_member_discovery_defers_selection_before_routing():
    from fastapi import HTTPException
    from src.api import routes

    shape, bound, selected_group_id = _governed_discovery_fixture()
    body = routes.DiscoverMembersRequest(
        model_id=_id(),
        dimension_name="year",
        persona_id=None,
    )
    persona = SimpleNamespace(default_filters={_policy_dimension_id(shape, "region"): "EMEA"})
    binder = AsyncMock(return_value=bound)
    route = AsyncMock(side_effect=ValueError("route reached after selection"))

    with (
        patch('src.security.persona_gate.bind_query_with_persona_surface', new=binder),
        patch('src.security.persona_gate.enforce_persona_gate', new=AsyncMock()),
        patch('src.rewrite.query_rewriter.resolve_target_dialect_for_bound', new=AsyncMock(return_value='postgres')),
        patch('src.security.compile_row_security', new=AsyncMock(return_value=None)),
        patch('src.routing.router.route_query', new=route),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await routes._handle_discover_members(
                body,
                AsyncMock(),
                current_user=routes.CurrentUser(
                    "user-1", "tenant-1", "analyst@example.com"
                ),
                persona=persona,
            )

    assert exc_info.value.status_code == 422
    assert exc_info.value.detail == "route reached after selection"
    assert binder.call_args.kwargs["defer_fact_group_selection"] is True
    assert bound.logical_query.composed_fact_group_id == selected_group_id
    assert [item.dimension_name for item in bound.resolved_filters] == ["region"]
    route.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["explain", "validate", "discover"])
@pytest.mark.parametrize("invalid_rule", [False, True])
async def test_query_surfaces_select_using_compiled_security_owners(surface, invalid_rule):
    import src.api.query_parameters as qr_query_parameters

    from fastapi import HTTPException
    from src.api import routes
    from shared.security.predicate_compiler import CompiledPredicate, RowSecurityCompileError

    if surface == "discover":
        shape, bound, selected_group = _governed_discovery_fixture()
        security_column = next(
            column for column in shape.columns_by_id.values()
            if column["column_name"] == "region"
        )
        security_table = security_column["model_table_id"]
    else:
        shape, bound, selected_group, _other = _governed_handler_fixture()
        security_table = next(
            table_id for table_id, table in shape.tables_by_id.items()
            if table["table_type"] == "dim_detail"
        )
        bound.resolved_dimensions_by_name = {"year": shape.dimensions[0]}
    for table_id, table in shape.tables_by_id.items():
        table["physical_name"] = (
            "public.permissions" if table_id == security_table else "public.orders"
        )
    _deploy_governed_graph(shape, bound)
    _ask_row_count(bound)
    compiled = CompiledPredicate(
        sql_expression='"tenant_id" = 7', active_rule_ids=("tenant-rule",),
        security_dimension_columns=("tenant_id",),
        security_column_owners=(("tenant_id", "permissions"),),
    )

    async def compile_before_selection(*_args, **_kwargs):
        assert bound.logical_query.composed_fact_group_id is None
        if invalid_rule:
            raise RowSecurityCompileError("private rule definition")
        return compiled

    route = AsyncMock(side_effect=ValueError("selected secured group"))
    persona = SimpleNamespace(default_filters={}, bypass_row_security=False)
    current_user = routes.CurrentUser("user-1", "tenant-1", "analyst@example.com")
    with (
        patch.object(qr_query_parameters, "_bind_query_parameters", new=AsyncMock()),
        patch('src.api.query_parameters._parse', new=lambda _body: bound.logical_query),
        patch('src.security.persona_gate.bind_query_with_persona_surface', new=AsyncMock(return_value=bound)),
        patch('src.security.persona_gate.enforce_persona_gate', new=AsyncMock()),
        patch('src.rewrite.query_rewriter.resolve_target_dialect_for_bound', new=AsyncMock(return_value='postgres')),
        patch('src.security.compile_row_security', new=AsyncMock(side_effect=compile_before_selection)) as compiler,
        patch('src.routing.router.route_query', new=route),
    ):
        if surface == "discover":
            operation = routes._handle_discover_members(
                routes.DiscoverMembersRequest(model_id=_id(), dimension_name="year"),
                AsyncMock(), current_user=current_user, persona=persona,
            )
        else:
            body = routes.ExecuteRequest(
                model_id="model-1", raw_query="SELECT sales FROM sales", protocol="jdbc",
            )
            handler = routes._handle_validate if surface == "validate" else routes._handle_explain
            operation = handler(
                body, AsyncMock(), persona=persona,
                principal=routes.Principal.from_current_user(current_user),
            )
        if invalid_rule:
            if surface == "validate":
                response = await operation
                assert response.ok is False
                detail = str(response.errors)
            else:
                with pytest.raises(HTTPException) as error:
                    await operation
                assert error.value.status_code == 422
                detail = str(error.value.detail)
            assert "misconfigured" in detail
            assert "private rule definition" not in detail
            route.assert_not_awaited()
        elif surface == "validate":
            response = await operation
            assert response.ok is True
            route.assert_not_awaited()
        else:
            with pytest.raises(HTTPException) as error:
                await operation
            assert error.value.detail == "selected secured group"
            route.assert_awaited_once()
            assert route.await_args.kwargs["row_security"] is compiled
    if invalid_rule:
        compiler.assert_awaited_once()
    else:
        assert compiler.await_count == 2
        assert {call.kwargs["model_scope"]["group_id"] for call in compiler.await_args_list} == {
            str(group["id"]) for group in shape.fact_groups
        }
    assert bound.logical_query.composed_fact_group_id == (None if invalid_rule else selected_group)
    assert bound.resolved_filters == []


def test_measure_having_predicate_uses_pinned_measure_id():
    shape = _shape(groups=[])
    table_ids = list(shape.tables_by_id)
    second_fact_id = _id()
    shape.tables_by_id[second_fact_id] = {
        "id": second_fact_id,
        "table_type": "fact",
    }
    group_id = _id()
    other_group_id = _id()
    shape.fact_groups = [
        _group(group_id, table_ids[0]),
        _group(other_group_id, second_fact_id),
    ]
    measure = shape.measures[0]
    bound = _bound(shape)
    # The carried object is deliberately wrong.  The stable ID must resolve
    # against the pinned deployed measure row instead.
    bound.resolved_measure_filters = [SimpleNamespace(
        measure_id=measure["id"],
        measure={"source_column_id": _id()},
    )]

    assert select_fact_group_for_bound_query(bound, model_label="Sales") == group_id


def test_measure_named_by_row_filter_is_part_of_group_selection():
    shape = _shape(groups=[])
    table_ids = list(shape.tables_by_id)
    second_fact_id = _id()
    shape.tables_by_id[second_fact_id] = {
        "id": second_fact_id,
        "table_type": "fact",
    }
    group_id = _id()
    other_group_id = _id()
    shape.fact_groups = [
        _group(group_id, table_ids[0]),
        _group(other_group_id, second_fact_id),
    ]
    bound = _bound(shape)
    # The filter-dimension map is a complete lookup inventory, not the set of
    # fields used by this request.  This row-level filter names the measure.
    bound.resolved_filter_dimensions_by_name = {"year": shape.dimensions[0]}
    bound.resolved_filters = [SimpleNamespace(dimension_name="sales")]

    assert select_fact_group_for_bound_query(bound, model_label="Sales") == group_id


def test_order_only_measure_is_part_of_group_selection():
    shape = _shape(groups=[])
    table_ids = list(shape.tables_by_id)
    second_fact_id = _id()
    shape.tables_by_id[second_fact_id] = {
        "id": second_fact_id,
        "table_type": "fact",
    }
    group_id = _id()
    other_group_id = _id()
    shape.fact_groups = [
        _group(group_id, table_ids[0]),
        _group(other_group_id, second_fact_id),
    ]
    bound = _bound(shape)
    bound.logical_query.order_by = [("sales", "desc")]

    assert select_fact_group_for_bound_query(bound, model_label="Sales") == group_id


def test_variant_measure_uses_base_measure_physical_lineage():
    shape = _shape(groups=[])
    table_ids = list(shape.tables_by_id)
    group_id = _id()
    base = {**shape.measures[0], "name": "base_sales"}
    variant = {
        "id": _id(),
        "name": "sales_ytd",
        "measure_type": "standard",
        "variant_of_measure_id": base["id"],
        "source_column_id": _id(),
    }
    shape.measures = [base, variant]
    shape.fact_groups = [_group(group_id, *table_ids)]
    bound = _bound(shape)
    bound.resolved_measures = [variant]

    assert select_fact_group_for_bound_query(bound, model_label="Sales") == group_id


def test_uda_measure_uses_declared_attribute_table_lineage():
    shape = _shape(groups=[])
    table_ids = list(shape.tables_by_id)
    fact_table_id = table_ids[0]
    group_id = _id()
    uda_id = _id()
    shape.user_defined_attribute_rows = [{"id": uda_id, "table_id": fact_table_id}]
    uda_measure = {
        **shape.measures[0],
        "name": "adjusted_sales",
        "source_column_id": _id(),
        "user_defined_attribute_id": uda_id,
    }
    shape.measures = [uda_measure]
    shape.fact_groups = [_group(group_id, *table_ids)]
    bound = _bound(shape)
    bound.resolved_measures = [uda_measure]

    assert select_fact_group_for_bound_query(bound, model_label="Sales") == group_id


def test_calculated_measure_requires_all_physical_measure_dependencies():
    shape = _shape(groups=[])
    table_ids = list(shape.tables_by_id)
    first_fact_id = table_ids[0]
    second_fact_id = _id()
    shape.tables_by_id[second_fact_id] = {
        "id": second_fact_id,
        "table_type": "fact",
    }
    first_alias_id = _id()
    shape.tables_by_id[first_alias_id] = {
        "id": first_alias_id,
        "table_type": "fact",
        "alias_of_table_id": first_fact_id,
    }
    cost_column_id = _id()
    shape.columns_by_id[cost_column_id] = {
        "id": cost_column_id,
        "model_table_id": second_fact_id,
        "column_name": "cost",
    }
    sales = {**shape.measures[0], "name": "sales"}
    cost = {
        "id": _id(),
        "name": "cost",
        "measure_type": "standard",
        "source_column_id": cost_column_id,
    }
    margin = {
        "id": _id(),
        "name": "margin",
        "measure_type": "calculated",
        "expression": 'measure("sales") - measure("cost")',
    }
    shape.measures = [sales, cost, margin]
    group_id = _id()
    competing_group_id = _id()
    shape.fact_groups = [
        _group(group_id, first_fact_id, second_fact_id),
        _group(competing_group_id, first_fact_id),
        # Binds only an alias of the first fact, so it carries none of its
        # measures (Bug-11709).
        _group(_id(), first_alias_id, second_fact_id),
    ]
    bound = _bound(shape)
    bound.resolved_measures = [margin]

    # The complete calculated lineage selects the combined group, then the
    # existing execution guard deliberately refuses its two fact tables.
    with pytest.raises(
        UnsupportedComposedQueryError,
        match="exact multi-fact execution is not enabled",
    ):
        select_fact_group_for_bound_query(bound, model_label="Sales")
    assert bound.logical_query.composed_fact_group_id == group_id


def test_calculated_dimension_spanning_two_fact_families_selects_combined_group():
    shape = _shape(groups=[])
    table_ids = list(shape.tables_by_id)
    canonical_fact_id, dimension_table_id = table_ids
    second_fact_id = _id()
    first_alias_id = _id()
    shape.tables_by_id[second_fact_id] = {
        "id": second_fact_id,
        "table_type": "fact",
    }
    shape.tables_by_id[first_alias_id] = {
        "id": first_alias_id,
        "table_type": "fact",
        "alias_of_table_id": canonical_fact_id,
    }
    calculated_dimension = {
        **shape.dimensions[0],
        "name": "combined_region",
        "source_column_id": None,
        "display_column_id": None,
        "user_defined_attribute_id": None,
        "calc_expression": "sales_region || budget_region",
        "calc_expression_tables": [canonical_fact_id, second_fact_id],
    }
    shape.dimensions = [calculated_dimension]
    combined_group_id = _id()
    owner_group_id = _id()
    shape.fact_groups = [
        _group(combined_group_id, first_alias_id, second_fact_id),
        _group(owner_group_id, canonical_fact_id),
    ]
    bound = _bound(shape)
    bound.resolved_dimensions = [calculated_dimension]

    # The combined group is selected from both declared table families before
    # the existing exact one-fact guard deliberately refuses execution.
    with pytest.raises(
        UnsupportedComposedQueryError,
        match="exact multi-fact execution is not enabled",
    ):
        select_fact_group_for_bound_query(bound, model_label="Sales")
    assert bound.logical_query.composed_fact_group_id == combined_group_id


def test_uda_backed_dimension_eliminates_group_without_uda_table():
    shape = _shape(groups=[])
    table_ids = list(shape.tables_by_id)
    fact_table_id, dimension_table_id = table_ids
    second_fact_id = _id()
    shape.tables_by_id[second_fact_id] = {
        "id": second_fact_id,
        "table_type": "fact",
    }
    uda_id = _id()
    uda_dimension = {
        **shape.dimensions[0],
        "name": "region_from_uda",
        "source_column_id": None,
        "user_defined_attribute_id": uda_id,
    }
    shape.dimensions = [uda_dimension]
    shape.user_defined_attribute_rows = [{"id": uda_id, "table_id": dimension_table_id}]
    selected_group_id = _id()
    other_group_id = _id()
    shape.fact_groups = [
        _group(selected_group_id, fact_table_id, dimension_table_id),
        _group(other_group_id, second_fact_id),
    ]
    bound = _bound(shape)
    bound.resolved_dimensions = [uda_dimension]

    assert select_fact_group_for_bound_query(bound, model_label="Sales") == selected_group_id


def test_distinct_dimension_display_column_is_validated_as_lineage():
    shape = _shape(groups=[])
    table_ids = list(shape.tables_by_id)
    fact_table_id, dimension_table_id = table_ids
    display_column_id = _id()
    shape.columns_by_id[display_column_id] = {
        "id": display_column_id,
        "model_table_id": dimension_table_id,
        "column_name": "region_caption",
    }
    dimension = {
        **shape.dimensions[0],
        "display_column_id": display_column_id,
    }
    shape.dimensions = [dimension]
    selected_group_id = _id()
    # A flat dimension's caption column is a second output field on the same
    # source table as its key.  This is a valid model, and the separate
    # missing-column test below proves the selector does not ignore the field.
    shape.fact_groups = [_group(selected_group_id, fact_table_id, dimension_table_id)]
    bound = _bound(shape)
    bound.resolved_dimensions = [dimension]

    assert select_fact_group_for_bound_query(bound, model_label="Sales") == selected_group_id


def test_hierarchy_level_dimension_uses_pinned_source_column():
    shape = _shape(groups=[])
    table_ids = list(shape.tables_by_id)
    fact_table_id, dimension_table_id = table_ids
    second_fact_id = _id()
    shape.tables_by_id[second_fact_id] = {
        "id": second_fact_id,
        "table_type": "fact",
    }
    hierarchy_dimension = SimpleNamespace(
        id=f"hlevel-{_id()}",
        name="Calendar.year",
        source_column_id=shape.dimensions[0]["source_column_id"],
        display_column_id=None,
        user_defined_attribute_id=None,
        is_hierarchy_level=True,
    )
    selected_group_id = _id()
    other_group_id = _id()
    shape.fact_groups = [
        _group(selected_group_id, fact_table_id, dimension_table_id),
        _group(other_group_id, second_fact_id),
    ]
    bound = _bound(shape)
    bound.resolved_dimensions = [hierarchy_dimension]

    assert select_fact_group_for_bound_query(bound, model_label="Sales") == selected_group_id


@pytest.mark.parametrize(
    ("calc_tables", "message"),
    [
        ([], "calculated dimension table lineage is missing or malformed"),
        ("not-a-list", "calculated dimension table lineage is missing or malformed"),
        (["missing-table"], "unknown source table"),
    ],
)
def test_calculated_dimension_with_invalid_table_lineage_refuses(calc_tables, message):
    shape = _shape(groups=[])
    table_ids = list(shape.tables_by_id)
    group_id = _id()
    calculated_dimension = {
        **shape.dimensions[0],
        "source_column_id": None,
        "display_column_id": None,
        "user_defined_attribute_id": None,
        "calc_expression": "region || year",
        "calc_expression_tables": calc_tables,
    }
    shape.dimensions = [calculated_dimension]
    shape.fact_groups = [_group(group_id, *table_ids)]
    bound = _bound(shape)
    bound.resolved_dimensions = [calculated_dimension]

    with pytest.raises(UnsupportedComposedQueryError, match=message):
        select_fact_group_for_bound_query(bound, model_label="Sales")


def test_flat_display_column_takes_no_part_in_fact_group_selection_bug10627():
    """Owner decision 2026-10-01: a flat dimension's display column is not part
    of its output (captions come only from hierarchy-level display attributes,
    projected as their own companion column), so even a display column missing
    from the deployment does not change or refuse the fact-group choice."""
    shape = _shape(groups=[])
    table_ids = list(shape.tables_by_id)
    group_id = _id()
    dimension = {
        **shape.dimensions[0],
        "display_column_id": _id(),
    }
    shape.dimensions = [dimension]
    shape.fact_groups = [_group(group_id, *table_ids)]
    bound = _bound(shape)
    bound.resolved_dimensions = [dimension]

    select_fact_group_for_bound_query(bound, model_label="Sales")
    assert bound.logical_query.composed_fact_group_id == str(group_id)


def test_a_group_that_binds_only_an_alias_of_the_fact_does_not_carry_its_measure():
    """Bug-11709 (owner decision): a measure belongs to its own fact table."""
    shape = _shape(groups=[], alias_fact=True)
    table_ids = list(shape.tables_by_id)
    alias_table_id = table_ids[-1]
    dimension_table_id = table_ids[1]
    alias_group_id = _id()
    owner_group_id = _id()
    shape.fact_groups = [
        _group(owner_group_id, table_ids[0]),
        _group(alias_group_id, alias_table_id, dimension_table_id),
    ]
    bound = _bound(shape)
    bound.resolved_measures = [shape.measures[0]]

    # Alone, the measure is answered by the group of its own table only.
    assert select_fact_group_for_bound_query(bound, model_label="Sales") == owner_group_id

    bound = _bound(shape)
    bound.resolved_measures = [shape.measures[0]]
    bound.resolved_dimensions = [shape.dimensions[0]]
    with pytest.raises(UnsupportedComposedQueryError, match="holds every field of this question together"):
        select_fact_group_for_bound_query(bound, model_label="Sales")


def test_bound_derived_column_input_is_a_physical_group_dependency():
    shape = _shape(groups=[])
    table_ids = list(shape.tables_by_id)
    second_fact_id = _id()
    shape.tables_by_id[second_fact_id] = {
        "id": second_fact_id,
        "table_type": "fact",
    }
    group_id = _id()
    other_group_id = _id()
    shape.fact_groups = [
        _group(group_id, *table_ids),
        _group(other_group_id, second_fact_id),
    ]
    bound = _bound(shape)
    bound.bound_derived_expressions = [SimpleNamespace(inputs=[
        SimpleNamespace(column_id=shape.dimensions[0]["source_column_id"]),
    ])]

    assert select_fact_group_for_bound_query(bound, model_label="Sales") == group_id


def test_raw_fact_column_identity_is_not_covered_by_its_alias_only_group():
    """Bug-11754: a qualified raw leaf retains its own fact table identity."""
    shape = _shape(groups=[], alias_fact=True)
    fact, _dimension, alias = list(shape.tables_by_id)
    original_group, alias_group = _id(), _id()
    shape.fact_groups = [_group(original_group, fact), _group(alias_group, alias)]
    bound = _bound(shape)
    bound.bound_derived_expressions = [SimpleNamespace(inputs=[
        SimpleNamespace(column_id=shape.measures[0]["source_column_id"]),
    ])]
    assert select_fact_group_for_bound_query(bound, model_label="Sales") == original_group


def _model_relation_expression_shape(physical_name: str, *, alias_only: bool = False):
    fact_id, alias_id, column_id, alias_column_id, dimension_id, group_id = (
        _id() for _ in range(6)
    )
    dimension = SimpleNamespace(
        id=dimension_id, name="Region", source_column_id=column_id,
    )
    shape = DeployedShape(
        measures=[], dimensions=[dimension], hidden_column_ids=set(),
        physical_columns_all={physical_name}, physical_columns_visible={physical_name},
        dimensions_by_id={dimension_id: dimension},
        tables_by_id={
            fact_id: {"id": fact_id, "table_type": "fact", "physical_name": "public.sales"},
            alias_id: {"id": alias_id, "table_type": "fact", "alias_of_table_id": fact_id},
        },
        columns_by_id={
            column_id: {"id": column_id, "model_table_id": fact_id, "column_name": physical_name},
            alias_column_id: {
                "id": alias_column_id, "model_table_id": alias_id,
                "column_name": physical_name, "alias_of_column_id": column_id,
            },
        },
        table_name_ids={"sales": fact_id, "public.sales": fact_id},
        qualified_column_ids={
            (fact_id, physical_name.lower()): column_id,
            (alias_id, physical_name.lower()): alias_column_id,
        },
        fact_groups=[_group(group_id, alias_id if alias_only else fact_id)],
    )
    model = SimpleNamespace(id="model-1", slug="shop", deployed_version_id="version-1")
    return model, shape, group_id


@pytest.mark.asyncio
@pytest.mark.parametrize("physical_name", ["raw_region", "Raw_Region", "region"])
@pytest.mark.parametrize("reference", ['"Region"', "REGION", '"REGION"'])
@pytest.mark.parametrize("relation, qualifier", [("shop", ""), ("shop s", "s."), ("shop", "shop.")])
@pytest.mark.parametrize("use", ["projection", "sort"])
async def test_model_relation_expression_preserves_resolved_dimension_identity(physical_name, reference, relation, qualifier, use):
    """Bug-11913, Bug-11928 and Bug-11935. Published spellings keep the field identity."""
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.semantic.binder import bind_query_to_model

    model, shape, group_id = _model_relation_expression_shape(physical_name)
    expression = f"UPPER({qualifier}{reference})"
    sql = (f"SELECT {expression} FROM {relation}" if use == "projection" else
           f"SELECT 42 AS x FROM {relation} ORDER BY {expression}")
    query = parse_sql_to_ir(sql, model_id=model.id)
    db = AsyncMock()
    db.execute.return_value = SimpleNamespace(all=lambda: [(physical_name,)])
    with (
        patch("src.semantic.binder._load_model", new=AsyncMock(return_value=model)),
        patch("src.semantic.binder.resolve_deployed_shape", new=AsyncMock(return_value=shape)),
    ):
        bound = await bind_query_to_model(query, db)

    assert [dimension.id for dimension in bound.resolved_dimensions] == ([shape.dimensions[0].id] if use == "projection" else [])
    assert bound.bound_derived_expressions[0].inputs[0].dimension_id == shape.dimensions[0].id
    leaf = bound.bound_derived_expressions[0].inputs[0]
    column_id = shape.dimensions[0].source_column_id
    # The field's serving lineage is its source column, whatever that is named.
    assert (leaf.table_id, leaf.column_id) == (shape.columns_by_id[column_id]["model_table_id"], column_id)
    assert bound.bound_derived_expressions[0].proof_rejection is None
    assert bound.logical_query.composed_fact_group_id == group_id
    assert select_fact_group_for_bound_query(bound, model_label="Shop") == group_id


@pytest.mark.asyncio
@pytest.mark.parametrize("complete", [True, False])
async def test_model_group_uses_only_the_bound_dimensions_complete_lineage(complete):
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.semantic.binder import bind_query_to_model

    model, shape, _ = _model_relation_expression_shape("region")
    column_id = shape.dimensions[0].source_column_id
    table_id = shape.columns_by_id[column_id]["model_table_id"]
    if not complete:
        # A case collision removes the qualified entry, even when another
        # table still has an unambiguous column with the same spelling.
        del shape.qualified_column_ids[table_id, "region"]
    query = parse_sql_to_ir(
        "SELECT UPPER(s.region) AS area FROM shop s GROUP BY UPPER(s.region)",
        model_id=model.id,
    )
    with (
        patch("src.semantic.binder._load_model", new=AsyncMock(return_value=model)),
        patch("src.semantic.binder.resolve_deployed_shape", new=AsyncMock(return_value=shape)),
    ):
        bound = await bind_query_to_model(query, AsyncMock())
    leaf = bound.bound_derived_expressions[0].inputs[0]
    assert leaf.dimension_id == shape.dimensions[0].id
    assert (leaf.table_id, leaf.column_id) == ((table_id, column_id) if complete else ("", ""))


@pytest.mark.asyncio
@pytest.mark.parametrize("alias_only", [False, True])
@pytest.mark.parametrize("relation, qualifier", [("shop", ""), ("shop s", "s."), ("shop", "shop.")])
async def test_unshown_sort_measure_keeps_its_bound_id_without_becoming_an_output(relation, qualifier, alias_only):
    """A sort input keeps its physical lineage without changing the projection.

    Its measure still belongs to a group by the measure membership rule: a
    group selected for the measure's alias occurrence keeps holding it.
    """
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.semantic.binder import bind_query_to_model
    from src.semantic.fact_group_membership import measure_belongs_to_fact_group

    model, shape, group_id = _model_relation_expression_shape("raw_amount", alias_only=alias_only)
    field = SimpleNamespace(id=_id(), name="revenue", measure_type="standard", default_agg="sum",
                            source_column_id=shape.dimensions[0].source_column_id)
    shape.dimensions = []
    shape.dimensions_by_id = {}
    shape.measures = [field]
    query = parse_sql_to_ir(f"SELECT 42 AS x FROM {relation} ORDER BY COALESCE({qualifier}revenue,0)", model_id=model.id)
    db = AsyncMock()
    db.execute.return_value = SimpleNamespace(all=lambda: [("raw_amount",)])
    with (
        patch("src.semantic.binder._load_model", new=AsyncMock(return_value=model)),
        patch("src.semantic.binder.resolve_deployed_shape", new=AsyncMock(return_value=shape)),
    ):
        bound = await bind_query_to_model(query, db, defer_fact_group_selection=alias_only)
    assert bound.resolved_measures == []
    leaf = bound.bound_derived_expressions[0].inputs[0]
    assert leaf.measure_id == field.id
    assert leaf.column_id == field.source_column_id
    if alias_only:
        # An alias occurrence reads its parent's physical table.
        for table in shape.tables_by_id.values():
            table["physical_name"] = "public.sales"
        assert measure_belongs_to_fact_group(
            shape, field, group_id, model_label="Shop", allow_parent_alias_lineage=True,
        )
        bound.logical_query.composed_fact_group_id = group_id
        assert select_fact_group_for_bound_query(bound, model_label="Shop") == group_id
    else:
        assert bound.logical_query.composed_fact_group_id == group_id


@pytest.mark.asyncio
async def test_conformed_expression_uses_the_requested_groups_own_column():
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.semantic.binder import bind_query_to_model

    model, shape, first = _model_relation_expression_shape("raw_region")
    _, other, second = _model_relation_expression_shape("shipping_region")
    other.dimensions[0].name = "Shipping region"
    shape.dimensions.extend(other.dimensions)
    shape.dimensions_by_id.update(other.dimensions_by_id)
    shape.tables_by_id.update(other.tables_by_id)
    shape.columns_by_id.update(other.columns_by_id)
    shape.qualified_column_ids.update(other.qualified_column_ids)
    shape.fact_groups.extend(other.fact_groups)
    shared = _id()
    shape.conformed_dimensions = [{"id": shared, "name": "area"}]
    choices = [(first, shape.dimensions[0]), (second, shape.dimensions[1])]
    shape.conformed_bindings_by_id = {
        _id(): {"conformed_dimension_id": shared, "fact_group_id": group, "dimension_id": dim.id}
        for group, dim in choices
    }
    with (
        patch("src.semantic.binder._load_model", new=AsyncMock(return_value=model)),
        patch("src.semantic.binder.resolve_deployed_shape", new=AsyncMock(return_value=shape)),
    ):
        for group, dim in choices:
            query = parse_sql_to_ir("SELECT UPPER(area) FROM shop GROUP BY UPPER(area)", model_id=model.id)
            query.requested_fact_group_hint = group
            bound = await bind_query_to_model(query, AsyncMock(), defer_fact_group_selection=True)
            leaf = bound.bound_derived_expressions[0].inputs[0]
            assert (leaf.dimension_id, leaf.column_id) == (dim.id, dim.source_column_id)
            assert leaf.table_id == shape.columns_by_id[dim.source_column_id]["model_table_id"]


def _monthly_fact_with_daily_calendar():
    """A fact held by month, grouped with a calendar table held by day."""
    model, shape, group_id = _model_relation_expression_shape("raw_region")
    fact_id = next(key for key, table in shape.tables_by_id.items() if not table.get("alias_of_table_id"))
    calendar_id, day_column, month_column, amount_column = (_id() for _ in range(4))
    shape.tables_by_id[calendar_id] = {"id": calendar_id, "table_type": "dim_detail", "physical_name": "public.calendar"}
    for column_id, table_id, name in [(day_column, calendar_id, "calendar_day"),
                                      (month_column, fact_id, "sale_month"),
                                      (amount_column, fact_id, "amount")]:
        shape.columns_by_id[column_id] = {"id": column_id, "model_table_id": table_id, "column_name": name}
        shape.qualified_column_ids[(table_id, name)] = column_id
        shape.physical_columns_all.add(name)
        shape.physical_columns_visible.add(name)
    day = SimpleNamespace(id=_id(), name="calendar_day", source_column_id=day_column, time_grain="day")
    month = SimpleNamespace(id=_id(), name="sale_month", source_column_id=month_column, time_grain="month")
    shape.dimensions.extend([day, month])
    shape.dimensions_by_id.update({day.id: day, month.id: month})
    shape.measures = [SimpleNamespace(id=_id(), name="amount", measure_type="standard",
                                      default_agg="sum", source_column_id=amount_column)]
    shape.fact_groups = [_group(group_id, fact_id, calendar_id)]
    return model, shape, group_id, day


@pytest.mark.asyncio
@pytest.mark.parametrize("unit, held", [("day", False), ("month", True)])
@pytest.mark.parametrize("surface", ["ordinary", "join_key", "hierarchy_collision"])
async def test_function_grouped_date_keeps_its_time_level_beside_its_lineage(unit, held, surface):
    """Bug-18724: a date grouped only through a function is asked at that level.

    A join key the model hid for curation stays queryable by its published
    name for a persona allowed to use it, and keeps its time level too.
    A distinct hierarchy level can share the date column and folded name.
    """
    from fastapi import HTTPException
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.security.persona_gate import bind_query_with_persona_surface
    from test_persona_gate import _persona

    model, shape, group_id, day = _monthly_fact_with_daily_calendar()
    join_key = surface == "join_key"
    if surface == "hierarchy_collision":
        shape.hierarchy_rows = [{
            "id": _id(), "name": "Calendar", "dimension_kind": "time",
            "levels": [{
                "id": _id(), "name": "Calendar_Day", "ordinal": 0,
                "key_attribute_source": "physical_column",
                "key_attribute_id": day.source_column_id, "time_unit": "day",
            }],
        }]
    if join_key:
        shape.hidden_column_ids.add(day.source_column_id)
        shape.columns_by_id[day.source_column_id]["hidden_reason"] = "join"
        shape.physical_columns_visible.discard("calendar_day")
    measure, = shape.measures
    sql = f"SELECT SUM(amount) AS total FROM shop GROUP BY DATE_TRUNC('{unit}', calendar_day)"
    db = AsyncMock()
    db.execute.return_value = SimpleNamespace(all=lambda: [(name,) for name in shape.physical_columns_all])

    async def bind(dimension_ids):
        persona = _persona(measure_ids=[measure.id], dimension_ids=dimension_ids, model_id=model.id)
        return await bind_query_with_persona_surface(
            parse_sql_to_ir(sql, model_id=model.id), db,
            persona=persona if join_key else None, defer_fact_group_selection=True,
        )

    with (
        patch("src.semantic.binder._load_model", new=AsyncMock(return_value=model)),
        patch("src.semantic.binder.resolve_deployed_shape", new=AsyncMock(return_value=shape)),
        patch("src.routing.router.restricted_column_ids", new=AsyncMock(return_value=set())),
    ):
        bound = await bind([day.id])
        if join_key:
            # Outside the persona's allowed fields the name does not exist.
            with pytest.raises(HTTPException) as refused:
                await bind([shape.dimensions[0].id])
            assert refused.value.status_code == 403
    leaf, = bound.bound_derived_expressions[0].inputs
    if surface == "hierarchy_collision":
        assert leaf.column_id == ""
    else:
        assert (leaf.dimension_id, leaf.column_id) == (day.id, day.source_column_id)
    if held:
        assert select_fact_group_for_bound_query(bound, model_label="Shop") == group_id
    else:
        # A monthly figure asked by day has no value of its own.
        with pytest.raises(UnsupportedComposedQueryError, match="holds every field of this question together"):
            select_fact_group_for_bound_query(bound, model_label="Shop")


@pytest.mark.asyncio
async def test_qualified_relation_still_requires_the_published_field_name():
    """Bug-11913 and Bug-13638."""
    from src.ir.logical_query import SemanticBindingError
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.semantic.binder import bind_query_to_model

    model, shape, _group_id = _model_relation_expression_shape("raw_region", alias_only=True)
    query = parse_sql_to_ir("SELECT UPPER(s.raw_region) FROM public.sales s", model_id=model.id)
    # The relation alias identifies the model. Field names still come from
    # its published surface.
    query.relation_aliases = {"sales": model.slug}
    db = AsyncMock()
    db.execute.return_value = SimpleNamespace(all=lambda: [("raw_region",)])
    with (
        patch("src.semantic.binder._load_model", new=AsyncMock(return_value=model)),
        patch("src.semantic.binder.resolve_deployed_shape", new=AsyncMock(return_value=shape)),
    ):
        with pytest.raises(SemanticBindingError, match="Use the published field name 'Region'"):
            await bind_query_to_model(query, db, defer_fact_group_selection=True)


def _two_group_shape() -> tuple[DeployedShape, str]:
    shape = _shape(groups=[])
    table_ids = list(shape.tables_by_id)
    second_fact_id = _id()
    shape.tables_by_id[second_fact_id] = {"id": second_fact_id, "table_type": "fact"}
    group_id = _id()
    shape.fact_groups = [_group(group_id, *table_ids), _group(_id(), second_fact_id)]
    return shape, group_id


@pytest.mark.parametrize("dimension_name, measure_name", [("year", "sales"), ("Year", "Sales"), ("YEAR", "SALES")])
def test_source_only_expression_uses_already_bound_semantic_fields(dimension_name, measure_name):
    """Bug-10328: CONCAT/EXTRACT leaves carry no ids (not accelerable); the query
    still selects its group from the persona model's dimension and measure names."""
    shape, group_id = _two_group_shape()
    bound = _bound(shape)
    shape.dimensions[0]["name"] = dimension_name
    shape.measures[0]["name"] = measure_name
    bound.resolved_dimensions_by_name = {dimension_name: shape.dimensions[0]}
    bound.resolved_measures = [shape.measures[0]]
    bound.bound_derived_expressions = [SimpleNamespace(inputs=[
        SimpleNamespace(column_id="", logical_name="year", physical_column="year"),
        SimpleNamespace(column_id="", logical_name="sales", physical_column="sales"),
    ])]

    assert select_fact_group_for_bound_query(bound, model_label="Sales") == group_id


@pytest.mark.parametrize("kind", ["dimension", "measure"])
def test_source_only_expression_refuses_ambiguous_folded_semantic_names(kind):
    """Bug-11935: a folded fallback cannot choose between distinct bound IDs."""
    shape, _group_id = _two_group_shape()
    bound = _bound(shape)
    if kind == "dimension":
        first = dict(shape.dimensions[0], name="Year")
        second = dict(first, id=_id(), name="YEAR")
        bound.resolved_dimensions_by_name = {"Year": first, "YEAR": second}
        name = "year"
    else:
        first = dict(shape.measures[0], name="Sales")
        bound.resolved_measures = [first, dict(first, id=_id(), name="SALES")]
        name = "sales"
    bound.bound_derived_expressions = [SimpleNamespace(inputs=[
        SimpleNamespace(column_id="", logical_name=name, physical_column=name),
    ])]
    with pytest.raises(UnsupportedComposedQueryError, match="ambiguous"):
        select_fact_group_for_bound_query(bound, model_label="Sales")


def test_an_expression_that_reads_no_column_does_not_take_part_in_group_selection():
    """Bug-11158: ``CURRENT_DATE AS d`` beside a measure and a dimension was
    refused with "zero physical lineage". It reads no model field; the other
    fields of the request select the group."""
    shape, group_id = _two_group_shape()
    bound = _bound(shape)
    bound.resolved_measures = [shape.measures[0]]
    bound.resolved_dimensions = [shape.dimensions[0]]
    bound.bound_derived_expressions = [SimpleNamespace(
        inputs=[], canonical_sql="CURRENT_DATE", expression_fingerprint="f" * 64,
    )]

    assert select_fact_group_for_bound_query(bound, model_label="Sales") == group_id


def test_an_expression_that_could_not_be_read_is_still_refused():
    shape, _group_id = _two_group_shape()
    bound = _bound(shape)
    bound.resolved_measures = [shape.measures[0]]
    bound.bound_derived_expressions = [SimpleNamespace(
        inputs=[], canonical_sql="???", expression_fingerprint="raw:???",
    )]

    with pytest.raises(UnsupportedComposedQueryError, match="zero physical lineage"):
        select_fact_group_for_bound_query(bound, model_label="Sales")


def test_source_only_expression_leaf_outside_the_model_is_refused():
    shape, _group_id = _two_group_shape()
    bound = _bound(shape)
    bound.bound_derived_expressions = [SimpleNamespace(inputs=[
        SimpleNamespace(column_id="", logical_name=None, physical_column="not_modelled"),
    ])]

    with pytest.raises(UnsupportedComposedQueryError, match="neither a measure nor a field of the model"):
        select_fact_group_for_bound_query(bound, model_label="Sales")


def test_complex_statement_ignores_its_own_names_and_uses_model_fields():
    """Bug-10328: a CTE's own column (``rn``) reaches the binder as a filter; the
    statement is served over the model relation, so only model fields count."""
    shape, group_id = _two_group_shape()
    bound = _bound(shape)
    bound.logical_query.has_complex_sql = True
    # The binder supplies the approved namespace even when the complex
    # statement has no per-name projection lists (Bug-11708).
    bound.resolved_dimensions_by_name = {d["name"]: d for d in shape.dimensions}
    bound.resolved_measures_by_name = {m["name"]: m for m in shape.measures}
    bound.logical_query.raw_query = (
        "WITH r AS (SELECT year, sales, ROW_NUMBER() OVER (ORDER BY sales) AS rn "
        "FROM m) SELECT year, sales FROM r WHERE rn <= 3"
    )
    bound.resolved_filters = [SimpleNamespace(dimension_name="rn")]

    assert select_fact_group_for_bound_query(bound, model_label="Sales") == group_id


def test_complex_statement_field_outside_every_group_is_refused():
    shape, _group_id = _two_group_shape()
    shape.fact_groups = [shape.fact_groups[1]]  # only the group without year/sales
    bound = _bound(shape)
    bound.logical_query.has_complex_sql = True
    bound.resolved_dimensions_by_name = {d["name"]: d for d in shape.dimensions}
    bound.resolved_measures_by_name = {m["name"]: m for m in shape.measures}
    bound.logical_query.raw_query = "SELECT year, SUM(sales) OVER () AS t FROM m"

    with pytest.raises(UnsupportedComposedQueryError, match="holds every field of this question together"):
        select_fact_group_for_bound_query(bound, model_label="Sales")


def test_bound_group_key_projection_is_a_physical_group_dependency():
    shape = _shape(groups=[])
    table_ids = list(shape.tables_by_id)
    second_fact_id = _id()
    shape.tables_by_id[second_fact_id] = {
        "id": second_fact_id,
        "table_type": "fact",
    }
    group_id = _id()
    other_group_id = _id()
    shape.fact_groups = [
        _group(group_id, *table_ids),
        _group(other_group_id, second_fact_id),
    ]
    bound = _bound(shape)
    bound.bound_group_key_projections = [SimpleNamespace(
        column_id=shape.dimensions[0]["source_column_id"],
    )]

    assert select_fact_group_for_bound_query(bound, model_label="Sales") == group_id


def test_missing_physical_lineage_is_a_typed_refusal():
    shape = _shape(groups=[])
    table_ids = list(shape.tables_by_id)
    group_id = _id()
    shape.fact_groups = [_group(group_id, *table_ids)]
    shape.measures[0]["source_column_id"] = _id()
    bound = _bound(shape)
    bound.resolved_measures = [shape.measures[0]]

    with pytest.raises(UnsupportedComposedQueryError, match="source column"):
        select_fact_group_for_bound_query(bound, model_label="Sales")


def test_malformed_physical_lineage_mapping_is_a_typed_refusal():
    shape = _shape(groups=[])
    table_ids = list(shape.tables_by_id)
    group_id = _id()
    shape.fact_groups = [_group(group_id, *table_ids)]
    source_column_id = shape.measures[0]["source_column_id"]
    shape.columns_by_id[source_column_id] = {
        "id": _id(),
        "model_table_id": table_ids[0],
        "column_name": "sales",
    }
    bound = _bound(shape)
    bound.resolved_measures = [shape.measures[0]]

    with pytest.raises(UnsupportedComposedQueryError, match="mapping key"):
        select_fact_group_for_bound_query(bound, model_label="Sales")


def test_cyclic_calculated_measure_lineage_is_a_typed_refusal():
    shape = _shape(groups=[])
    table_ids = list(shape.tables_by_id)
    group_id = _id()
    calc_a = {
        "id": _id(),
        "name": "calc_a",
        "measure_type": "calculated",
        "expression": 'measure("calc_b")',
    }
    calc_b = {
        "id": _id(),
        "name": "calc_b",
        "measure_type": "calculated",
        "expression": 'measure("calc_a")',
    }
    shape.measures = [calc_a, calc_b]
    shape.fact_groups = [_group(group_id, *table_ids)]
    bound = _bound(shape)
    bound.resolved_measures = [calc_a]

    with pytest.raises(UnsupportedComposedQueryError, match="cycle detected"):
        select_fact_group_for_bound_query(bound, model_label="Sales")


def test_selected_multi_fact_group_is_still_refused_after_selection():
    shape = _shape(groups=[])
    table_ids = list(shape.tables_by_id)
    second_fact_id = _id()
    shape.tables_by_id[second_fact_id] = {
        "id": second_fact_id,
        "table_type": "fact",
    }
    group_id = _id()
    shape.fact_groups = [_group(group_id, table_ids[0], second_fact_id, table_ids[1])]
    bound = _bound(shape)
    bound.resolved_measures = [shape.measures[0]]
    bound.resolved_dimensions = [shape.dimensions[0]]

    with pytest.raises(UnsupportedComposedQueryError, match="exact multi-fact execution is not enabled"):
        select_fact_group_for_bound_query(bound, model_label="Sales")
    assert bound.logical_query.composed_fact_group_id == group_id


def test_sole_group_row_count_has_no_physical_column_dependency():
    shape = _shape(groups=[])
    table_ids = list(shape.tables_by_id)
    group_id = _id()
    shape.fact_groups = [_group(group_id, table_ids[0])]
    row_count = {
        "id": _id(),
        "name": "__row_count",
        "measure_type": "standard",
        "source_column_id": None,
    }
    shape.measures = [row_count]
    bound = _bound(shape)
    bound.resolved_measures = [row_count]

    assert select_fact_group_for_bound_query(bound, model_label="Sales") == group_id


def test_row_count_only_query_is_ambiguous_across_multiple_groups():
    shape = _shape(groups=[])
    table_ids = list(shape.tables_by_id)
    second_fact_id = _id()
    shape.tables_by_id[second_fact_id] = {
        "id": second_fact_id,
        "table_type": "fact",
    }
    shape.fact_groups = [_group(_id(), table_ids[0]), _group(_id(), second_fact_id)]
    row_count = {
        "id": _id(),
        "name": "__row_count",
        "measure_type": "standard",
        "source_column_id": None,
    }
    shape.measures = [row_count]
    bound = _bound(shape)
    bound.resolved_measures = [row_count]

    with pytest.raises(
        UnsupportedComposedQueryError,
        match="more than one fact group holds every field of this question",
    ):
        select_fact_group_for_bound_query(bound, model_label="Sales")


@pytest.mark.parametrize("requested, message", [
    ("unknown", "requested fact group is not in this deployed model"),
    ("uncovered", "chosen fact group does not hold every field"),
    ("conflict", "requested fact group conflicts with the published operand group"),
])
def test_requested_group_never_substitutes_a_broader_or_published_group(requested, message):
    shape, bound, covering, narrow = _governed_handler_fixture()
    merge_default_filters(SimpleNamespace(default_filters={_policy_dimension_id(shape, "year"): "2024"}), bound)
    selected = _id() if requested == "unknown" else narrow
    if requested == "conflict":
        bound.logical_query.composed_fact_group_id = covering
    with pytest.raises(UnsupportedComposedQueryError, match=message):
        select_fact_group_for_bound_query(bound, model_label="Sales", requested_fact_group_id=selected)
    assert bound.logical_query.composed_fact_group_id == (covering if requested == "conflict" else None)


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["prepare", "validate", "explain", "discover"])
@pytest.mark.parametrize("choice", ["automatic", "covered", "uncovered", "unknown", "persona_denied"])
async def test_requested_group_uses_real_persona_binder_at_each_query_entry(entry, choice):
    """Mock metadata IO, not the persona bind or group decision under test."""
    import src.api.query_trace as qr_query_trace

    from fastapi import HTTPException
    from shared.db.models import Model
    from src.api import routes
    from src.ir.logical_query import RouteDecision

    shape, covering = _actual_binder_governed_shape()
    narrow = shape.fact_groups[1]["id"]
    model = SimpleNamespace(id=uuid.uuid4(), slug="sales", display_name="Sales",
                            deployed_version_id=uuid.uuid4(), deploy_epoch=1)
    persona = SimpleNamespace(
        id=uuid.uuid4(), model_id=model.id, name="Sales", default_filters={_policy_dimension_id(shape, "year"): "2024"},
        included_measure_ids=[_id()] if choice == "persona_denied" else [],
        included_dimension_ids=[_id()] if choice == "persona_denied" else [],
        included_hierarchy_ids=[], includes_hidden_columns=False,
    )
    requested = None if choice == "automatic" else narrow if choice == "uncovered" else _id() if choice == "unknown" else covering
    body = routes.ExecuteRequest(model_id=str(model.id), raw_query='SELECT SUM("sales") FROM "sales"',
                                 force_route="raw", fact_group_id=requested)
    db = AsyncMock()
    db.get = AsyncMock(side_effect=lambda cls, _key: model if cls is Model else None)
    db.execute = AsyncMock(return_value=SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [])))
    db.add = lambda _row: None
    route = AsyncMock(return_value=RouteDecision(route_type="source", rewritten_query="", reason="probe"))
    if entry == "discover":
        route.side_effect = RuntimeError("governed discovery reached route")
    with (
        patch("src.semantic.binder._load_model", new=AsyncMock(return_value=model)),
        patch("src.semantic.binder.resolve_deployed_shape", new=AsyncMock(return_value=shape)),
        patch("src.semantic.snapshot_resolver.resolve_deployed_shape", new=AsyncMock(return_value=shape)),
        patch('src.routing.router.route_query', route),
        patch('src.rewrite.query_rewriter.resolve_target_dialect_for_bound', new=AsyncMock(return_value='postgres')),
        patch.object(qr_query_trace, "_build_trace", new=AsyncMock(return_value=routes.PipelineTrace())),
    ):
        async def run():
            if entry == "prepare":
                return await routes._prepare_governed_query(routes._parse(body), body, db,
                    principal=None, persona_id=str(persona.id), persona=persona,
                    user_identity="analyst@example.test", tenant_id="tenant")
            if entry == "discover":
                return await routes._handle_discover_members(
                    routes.DiscoverMembersRequest(model_id=str(model.id), dimension_name="year", fact_group_id=requested),
                    db, current_user=SimpleNamespace(email="analyst@example.test", role="viewer", tenant_id="tenant"), persona=persona)
            if entry == "validate":
                return await routes._handle_validate(body, db, persona=persona, persona_id=str(persona.id))
            return await routes._handle_explain(body, db, persona=persona, persona_id=str(persona.id))

        if choice in {"uncovered", "unknown", "persona_denied"}:
            if entry == "validate":
                assert (await run()).ok is False
            else:
                with pytest.raises(HTTPException) as exc:
                    await run()
                assert exc.value.status_code in {403, 422}
            route.assert_not_awaited()
        else:
            if entry == "discover":
                with pytest.raises(RuntimeError, match="governed discovery reached route"):
                    await run()
                assert route.await_args.args[0].logical_query.composed_fact_group_id == covering
                return
            result = await run()
            if entry == "prepare":
                assert result.bound.logical_query.composed_fact_group_id == covering
                assert [item.dimension_name for item in result.bound.resolved_filters] == ["year"]
            elif entry == "validate":
                assert result.ok is True
            else:
                assert result.route_type == "source"


@pytest.mark.asyncio
async def test_explicit_group_still_requires_security_owner_population_proof():
    from src.semantic.snapshot_resolver import select_governed_fact_group_for_bound_query
    shape, bound, requested, _other = _governed_handler_fixture()
    for table in shape.tables_by_id.values():
        table["physical_name"] = "public.permissions" if table["table_type"] == "dim_detail" else "public.orders"
    _deploy_governed_graph(shape, bound)
    shape.join_rows[0]["cardinality"] = "one_to_many"
    with pytest.raises(UnsupportedComposedQueryError):
        await select_governed_fact_group_for_bound_query(bound, AsyncMock(), model_label="Sales",
            requested_fact_group_id=requested, security_column_owners=(("tenant_id", "permissions"),))
    assert bound.logical_query.composed_fact_group_id is None


def test_requested_group_can_choose_a_shared_dimension_without_automatic_fallback():
    shape = _shape(groups=[], alias_fact=True)
    fact, shared, alias = list(shape.tables_by_id)
    first, second = _id(), _id()
    shape.fact_groups = [_group(first, fact, shared), _group(second, alias, shared)]
    bound = _bound(shape)
    bound.resolved_dimensions = shape.dimensions
    assert select_fact_group_for_bound_query(bound, model_label="Sales", requested_fact_group_id=second) == second


def test_public_context_refuses_internal_marker_and_conflicting_model_choices():
    from pydantic import ValidationError
    from fastapi import HTTPException
    from src.api.routes import ExecuteRequest
    with pytest.raises(ValidationError):
        ExecuteRequest(model_id="model", raw_query="SELECT 1", composed_fact_group_id="trusted")
    request = ExecuteRequest(model_id="home", raw_query="SELECT 1", fact_group_id="a", model_fact_groups={"HOME": "b"})
    with pytest.raises(HTTPException):
        request.requested_group_for("home")
    assert ExecuteRequest(model_id="home", raw_query="SELECT 1", fact_group_id="a",
                          model_fact_groups={"foreign": "b"}).requested_group_for("foreign") == "b"


@pytest.mark.asyncio
@pytest.mark.parametrize("bridge", ["named_query_live", "dynamic_members", "named_objects", "plugin"])
@pytest.mark.parametrize("choice", ["covered", "uncovered", "unknown", "persona_denied"])
async def test_requested_group_direct_bridges_use_real_binding_owner(monkeypatch, bridge, choice):
    """Only metadata IO and final execution are isolated; bind/selection are real."""
    import src.api.query_execution as qr_query_execution
    import src.api.query_trace as qr_query_trace

    from fastapi import HTTPException
    from shared.auth.middleware import CurrentUser
    from shared.db.models import Model
    from src.api import routes, plugin
    from src.ir.logical_query import RouteDecision
    from src.params.named_list_resolver import _ResolvedList
    shape, covering = _actual_binder_governed_shape()
    shape.model_parameters = []
    model = SimpleNamespace(id=uuid.uuid4(), project_id=uuid.uuid4(), slug="sales",
        display_name="Sales", deployed_version_id=uuid.uuid4(), deploy_epoch=1)
    persona = SimpleNamespace(id=uuid.uuid4(), model_id=model.id, name="Sales",
        default_filters={_policy_dimension_id(shape, "year"): "2024"}, included_measure_ids=[_id()] if choice == "persona_denied" else [],
        included_dimension_ids=[_id()] if choice == "persona_denied" else [],
        included_hierarchy_ids=[], includes_hidden_columns=False)
    requested = shape.fact_groups[1]["id"] if choice == "uncovered" else _id() if choice == "unknown" else covering
    body = routes.ExecuteRequest(model_id=str(model.id), raw_query='SELECT SUM("sales") FROM "sales"',
        fact_group_id=requested, persona_id=str(persona.id))
    db = AsyncMock()
    db.add = lambda _row: None
    db.get = AsyncMock(side_effect=lambda cls, _key: model if cls is Model else None)
    db.execute = AsyncMock(return_value=SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: []), all=lambda: [], scalar_one_or_none=lambda: None))
    user = CurrentUser("analyst", "tenant", "analyst@example.test", role="viewer")
    prepared = []
    async def execute_at_owner(inner, db, *_args, **kwargs):
        answer = await routes._prepare_governed_query(routes._parse(inner), inner, db,
            principal=None, persona=persona, persona_id=str(persona.id), user_identity=user.email, tenant_id=user.tenant_id)
        prepared.append(answer.bound)
        return routes.ExecuteResponse(rows=[{"year": "2024"}], columns=["year"], route_type="source",
            reason="isolated execution", aggregate_id=None, execution_ms=0, bytes_processed=0, rows_returned=1)
    monkeypatch.setattr("src.semantic.binder._load_model", AsyncMock(return_value=model))
    monkeypatch.setattr("src.semantic.binder.resolve_deployed_shape", AsyncMock(return_value=shape))
    monkeypatch.setattr("src.semantic.snapshot_resolver.resolve_deployed_shape", AsyncMock(return_value=shape))
    monkeypatch.setattr(qr_query_execution, "_handle_execute", execute_at_owner)
    monkeypatch.setattr('src.routing.router.route_query', AsyncMock(return_value=RouteDecision(route_type='source', rewritten_query='', reason='probe')))
    monkeypatch.setattr('src.rewrite.query_rewriter.resolve_target_dialect_for_bound', AsyncMock(return_value='postgres'))
    monkeypatch.setattr(qr_query_trace, "_build_trace", AsyncMock(return_value=routes.PipelineTrace()))
    async def run():
        if bridge == "named_query_live":
            return await routes._execute_named_query_live(db, body, SimpleNamespace(id=str(uuid.uuid4()), name="sales_query", definition_sql=body.raw_query),
                body.raw_query, persona=persona, principal=None, user_identity=user.email, tenant_id=user.tenant_id,
                skip_reason="requested_group_live", reference=None, server_row_cap=None)
        if bridge == "dynamic_members":
            body.raw_query = 'SELECT year FROM sales WHERE year IN (@Years)'
            nlist = _ResolvedList(name="Years", data_type="string", members=["old"], list_type="sql_fixed",
                builder_type="sql_query", refresh_context={"probe_sql": 'SELECT SUM("sales") FROM "sales"'})
            return await routes._named_list_member_overrides(body, db, named_lists={"@years": nlist}, persona=persona,
                persona_id=str(persona.id), principal=None, user_identity=user.email, tenant_id=user.tenant_id)
        if bridge == "named_objects":
            return await routes._bind_named_object_for_persona(str(model.id), db, persona, body.raw_query, query_scope=body)
        async def tenant_db(_tenant):
            yield db
        monkeypatch.setattr(plugin, "get_tenant_db", tenant_db)
        monkeypatch.setattr(plugin, "load_authorized_model", AsyncMock(return_value=model))
        monkeypatch.setattr(plugin, "_composed_response", AsyncMock(return_value=None))
        monkeypatch.setattr(plugin, "resolve_execution_persona", AsyncMock(return_value=persona))
        async def stop_at_execution(bound, *_args, **_kwargs):
            prepared.append(bound)
            raise RuntimeError("owner reached source routing")
        monkeypatch.setattr(plugin, "route_query", stop_at_execution)
        return await plugin.plugin_execute(plugin.PluginExecuteRequest(project_id=str(model.project_id),
            model_id=str(model.id), measures=["sales"], dimensions=[], fact_group_id=requested), response=__import__("fastapi").Response(), current_user=user)
    if choice == "covered":
        if bridge == "plugin":
            with pytest.raises(RuntimeError, match="owner reached source routing"):
                await run()
        else:
            result = await run()
            if bridge == "named_objects":
                assert result is not None
            elif bridge == "dynamic_members":
                assert result == {"@years": ["2024"]}
        if prepared:
            assert prepared[0].logical_query.composed_fact_group_id == covering
            assert [f.dimension_name for f in prepared[0].resolved_filters] == ["year"]
    elif bridge == "named_objects":
        assert await run() is None
    else:
        with pytest.raises(HTTPException) as refused:
            await run()
        assert refused.value.status_code in {403, 404, 422}
        if bridge == "plugin" and choice == "unknown":
            assert refused.value.status_code == 422
            assert refused.value.detail["error_type"] == "composed_query_unsupported"
            assert "requested fact group is not in this deployed model" in refused.value.detail["message"]
        assert not prepared


def test_row_security_scope_retains_pinned_physical_column_for_semantic_alias():
    from src.semantic.snapshot_resolver import row_security_binding_scope
    shape = _shape(groups=[])
    column = next(c for c in shape.columns_by_id.values() if c["column_name"] == "year")
    column["data_type"] = "integer"
    shape.dimensions[0]["name"] = "fiscal_label"
    owner = shape.tables_by_id[column["model_table_id"]]
    owner["physical_name"] = "calendar_source"
    group_id = _id()
    shape.fact_groups.append(_group(group_id,column["model_table_id"]))
    result = row_security_binding_scope(_bound(shape),group_id,model_label="Calendar")
    binding = result["dimensions"]["fiscal_label"]
    assert binding["column_name"] == "year"
    assert binding["data_type"] == column["data_type"]
    assert binding["owners"] == (("year","calendar_source"),)


@pytest.mark.asyncio
@pytest.mark.parametrize('chosen,cap,visible,expected,complete,variant',[
    (None,10,('a','b'),['A','B','C',None],True,'text'),
    # Case/accent mixed domains are refused for either requested ordering when collations differ.
    (None,None,('a','b'),[],True,'text_unbounded_asc'),
    (None,None,('a','b'),[],True,'text_unbounded_desc'),
    # Complete multi-source domain still cannot establish a shared SQL text collation.
    (None,None,('a','b'),['A','B',None],True,'text_unbounded'),
    ('a',10,('a','b'),['A','B',None],True,'text'),
    ('b',10,('a','b'),['A','C',None],True,'text'),
    # A bounded domain across independent text sources retains its collation refusal.
    (None,2,('a','b'),['A','B'],True,'text'),
    (None,2,('a','b'),['A','B'],True,'text_execution'),
    # A single source's collation determines its ordered prefix.
    (None,1,('a',),['apple'],True,'text_collation'),
    (None,10,('a',),['A','B',None],True,'text'),
    (None,10,('a','b'),[2,3,10,None],True,'numeric'),
    # Bug-11543: a bounded ordered key reads each group's first cap+1 members,
    # wherever its source sorts the empty key.
    (None,1,('a','b'),[2],True,'numeric'),
    (None,2,('a','b'),[2,3],True,'numeric_nulls_first'),
    # Incomplete text domains are refused; independent OFFSET reads can cross source snapshots.
    (None,100,('a','b'),['A','B'],False,'ceiling'),
    # A single-source prefix remains exact when the full domain exceeds the cap.
    (None,1,('a',),['apple'],True,'collation_ceiling'),
    (None,100,('a','b'),[2,3],False,'numeric_ceiling'),
    # Bug-11813: equality with the cap is an exact bounded prefix too. The
    # internal spare key must survive even if NULL sorts first at the source.
    (None,1,('a','b'),[2],True,'numeric_ceiling'),
    (None,2,('a','b'),[2,3],True,'numeric_ceiling'),
    (None,3,('a','b'),[2,3],False,'numeric_ceiling'),
    (None,2,('a','b'),[2,3],True,'numeric_nulls_first_ceiling'),
    (None,10,('a','b'),[2,3,10,None],False,'numeric_incomplete'),
    (None,1,('a',),['00000'],True,'bounded_page_memory'),
])
async def test_conformed_member_domain_uses_governed_bindings(monkeypatch,chosen,cap,visible,expected,complete,variant):
    """Whole/chosen domains keep persona children, typed NULLs and global caps."""
    import src.security.persona_gate as qr_persona_gate

    from fastapi import HTTPException
    from src.api import routes
    from shared.security import Principal
    model_id,version=_id(),_id()
    user=routes.CurrentUser('user','tenant','reader@example.test',role='viewer')
    principal=Principal.from_current_user(user)
    persona=SimpleNamespace(id=_id(),includes_hidden_columns=False)
    model=SimpleNamespace(id=model_id,slug='facts',deployed_version_id=version)
    seen=[];limits=[];offsets=[]
    async def sessions(_tenant):yield AsyncMock()
    async def surface(_db,**kwargs):
        assert kwargs['current_user'] is user and kwargs['persona'] is persona
        groups=[chosen] if chosen else list(visible)
        return routes.FieldSurface(measures=[],dimensions=[],hierarchies=[],deployed_version_id=version,
            grouping=routes.FieldGrouping(mode='chosen' if chosen else 'multiple',conformed_dimensions=[
                {'id':'shared','name':'Region','data_type':'NUMERIC' if variant.startswith('numeric') else 'TEXT','bindings':[
                    {'fact_group_id':g,'dimension':{'id':g,'name':g+'_region'}} for g in groups if g in visible]}])),True
    async def child(body,_db,**kwargs):
        if body.fact_group_id is None:raise HTTPException(422,"Unknown column: 'Region'")
        assert body.execution_context is True
        assert kwargs['principal']==principal and kwargs['persona'] is persona
        assert body.session_vars=={'customer':'kept'}
        seen.append(body.fact_group_id);limits.append(body.limit)
        if variant=='bounded_page_memory':
            offset=kwargs.get('offset',0);offsets.append(offset)
            maximum=routes._get_settings().MEMBER_DISCOVERY_LIMIT
            count=min(body.limit or maximum,maximum)+int(kwargs.get('include_lookahead',False))
            return routes.DiscoverMembersResponse(
                members=[{'value':f'{n:05}'} for n in range(offset,min(offset+count,20000))],
                levels=['Region'],complete=body.limit is not None,
                security_rules_applied=['policy-'+body.fact_group_id],
                executed_deployed_version_id=version,executed_deploy_epoch=4)
        values={'a':['A','B',None],'b':['A','C',None]}[body.fact_group_id]
        from decimal import Decimal
        if variant in ('numeric','numeric_incomplete'):
            values={'a':[Decimal('2'),Decimal('10.0'),None],'b':[2,3,None]}[body.fact_group_id]
        if variant=='numeric_ceiling':
            values={'a':[2,10,20,30],'b':[3,11,21,31]}[body.fact_group_id]
        if variant in ('numeric_nulls_first','numeric_nulls_first_ceiling'):
            values={'a':[None,Decimal('2'),Decimal('3')],'b':[None,10,11]}[body.fact_group_id]
        if variant=='text_collation':
            values=['apple','banana','Zebra']
        if variant in ('text_unbounded_asc','text_unbounded_desc'):
            values={'a':['apple','Éclair','Zebra'],'b':['Banana','éclair','zebra']}[body.fact_group_id]
        if variant=='collation_ceiling':
            values=['apple','banana','cherry','Zebra']
        # The real child: its first members in source order; with a limit,
        # complete means exactly those first members.
        maximum=routes._get_settings().MEMBER_DISCOVERY_LIMIT
        lim=min(body.limit or maximum,maximum)+int(kwargs.get('include_lookahead',False))
        offset=kwargs.get('offset',0);offsets.append(offset)
        return routes.DiscoverMembersResponse(members=[{'value':v} for v in values[offset:offset+lim]],levels=['Region'],
            complete=(body.limit is not None or len(values)-offset<=lim) and variant!='numeric_incomplete',
            security_rules_applied=['policy-'+body.fact_group_id],
            executed_deployed_version_id=version,executed_deploy_epoch=4)
    monkeypatch.setattr('shared.db.session.get_tenant_db', sessions)
    monkeypatch.setattr('shared.auth.project_access.load_authorized_model', AsyncMock(return_value=model))
    monkeypatch.setattr(qr_persona_gate,'resolve_execution_persona',AsyncMock(return_value=persona))
    monkeypatch.setattr('src.semantic.snapshot_resolver.resolve_deployed_shape', AsyncMock(return_value=SimpleNamespace(conformed_dimensions=[{'name': 'Region'}])))
    monkeypatch.setattr('src.api.field_surface.persona_field_surface', surface)
    monkeypatch.setattr('src.api.discover_members._handle_discover_members',child)
    monkeypatch.setattr('src.api.query_failure_log._log_preexec_failure', AsyncMock())
    maximum=routes._get_settings().MEMBER_DISCOVERY_LIMIT
    if variant.endswith('ceiling'):
        maximum=2
        monkeypatch.setattr('shared.config.settings.get_settings', lambda: SimpleNamespace(MEMBER_DISCOVERY_LIMIT=2))
    if variant=='bounded_page_memory':
        maximum=64
        monkeypatch.setattr('shared.config.settings.get_settings', lambda: SimpleNamespace(MEMBER_DISCOVERY_LIMIT=64))
    request=routes.DiscoverMembersRequest(model_id=model_id,dimension_name='Region',
        fact_group_id=chosen,limit=cap,session_vars={'customer':'kept'},
        execution_context=variant=='text_execution')
    if (not variant.startswith('numeric') and not chosen and len(visible)>1):
        # Bug-11811: without one pinned native binding per side, shared text collation is
        # refused; an incomplete text domain is refused before any ordering is attempted.
        refusal = 'text.*ordering|Limited conformed text-member ordering|Shared text collation requires one pinned native binding|Text member discovery requires one complete source read'
        if variant == 'ceiling':
            refusal = '^503: Shared text discovery requires one complete union within the member limit$'
        with pytest.raises(HTTPException, match=refusal) as refused:
            await routes.discover_members(request,user,None,None,None,None)
        if variant == 'ceiling':
            assert refused.value.status_code == 503
        if variant.startswith('text_unbounded'):
            assert seen == list(visible)
        return
    result=await routes.discover_members(request,user,None,None,None,None)
    assert [m['value'] for m in result.members]==expected
    assert result.complete is complete
    assert [g for g,o in zip(seen,offsets) if o==0]==([chosen] if chosen else list(visible))
    assert offsets==[0]*len(seen)
    assert limits==[min(cap,maximum)+1]*len(seen)
    assert result.security_rules_applied==['policy-'+g for g in dict.fromkeys(seen)]
    assert result.executed_deployed_version_id==version


@pytest.mark.asyncio
async def test_conformed_domain_never_publishes_partial_child_failure(monkeypatch):
    """An admitted binding fault is a refusal, never a fabricated empty side."""
    import src.security.persona_gate as qr_persona_gate

    from fastapi import HTTPException
    from src.api import routes
    model_id=_id();model=SimpleNamespace(id=model_id,slug='facts',deployed_version_id=_id())
    user=routes.CurrentUser('user','tenant','reader@example.test',role='viewer')
    async def sessions(_tenant):yield AsyncMock()
    async def child(body,_db,**_kwargs):
        if body.fact_group_id=='a':return routes.DiscoverMembersResponse(members=[{'value':'A'}],levels=['Region'],complete=True)
        raise HTTPException(403,'Binding is denied')
    surface=routes.FieldSurface(measures=[],dimensions=[],hierarchies=[],grouping=routes.FieldGrouping(mode='multiple',
        conformed_dimensions=[{'id':'shared','name':'Region','data_type':'TEXT','bindings':[
            {'fact_group_id':g,'dimension':{'id':g,'name':g+'_region'}} for g in ('a','b')]}]))
    monkeypatch.setattr('shared.db.session.get_tenant_db', sessions)
    monkeypatch.setattr('shared.auth.project_access.load_authorized_model', AsyncMock(return_value=model))
    monkeypatch.setattr(qr_persona_gate,'resolve_execution_persona',AsyncMock(return_value=None))
    monkeypatch.setattr('src.semantic.snapshot_resolver.resolve_deployed_shape', AsyncMock(return_value=SimpleNamespace(conformed_dimensions=[{'name': 'Region'}])))
    monkeypatch.setattr('src.api.field_surface.persona_field_surface', AsyncMock(return_value=(surface, True)))
    monkeypatch.setattr('src.api.discover_members._handle_discover_members',child)
    monkeypatch.setattr('src.api.query_failure_log._log_preexec_failure', AsyncMock())
    with pytest.raises(HTTPException) as caught:
        await routes.discover_members(routes.DiscoverMembersRequest(model_id=model_id,dimension_name='Region'),user,None,None,None,None)
    assert caught.value.status_code==403


@pytest.mark.parametrize('flags,expected',[((True,True),True),((True,False),False),((False,False),False)])
def test_conformed_field_carries_declared_time_classification(monkeypatch,flags,expected):
    """Bug-11741: a shared date key is a time field only where every binding declares one."""
    from src.api.field_surface_groups import grouping_from_bound_groups
    from src.semantic import snapshot_resolver
    monkeypatch.setattr(snapshot_resolver,'resolve_conformed_binding',
                        lambda **_kwargs:SimpleNamespace(key_data_type='DATE'))
    groups=['a','b']
    shape=SimpleNamespace(
        fact_groups=[{'id':g,'name':g.upper()} for g in groups],
        conformed_dimensions=[{'id':'shared','name':'Business date'}],
        conformed_bindings_by_id={'bind-'+g:{'fact_group_id':g,'conformed_dimension_id':'shared','dimension_id':'d-'+g}
                                  for g in groups},
        dimensions_by_id={'d-'+g:SimpleNamespace(time_grain='day',is_time_dim=flag) for g,flag in zip(groups,flags)})
    surfaces={g:SimpleNamespace(measures=['m-'+g],measure_names=['m_'+g],dimensions=['d-'+g],dimension_names=[g+'_date'])
              for g in groups}
    field=grouping_from_bound_groups(shape,surfaces,model_id='model',chosen=False).conformed_dimensions[0]
    assert (field.data_type,field.time_grain,field.is_time_dim)==('DATE','day',expected)


@pytest.mark.asyncio
@pytest.mark.parametrize("broken, raw_query", [
    (True, "SELECT 1 FROM sales"),
    (False, "SELECT 1 FROM sales s JOIN sales t ON TRUE"),
])
async def test_no_column_query_refuses_when_the_owner_join_plan_fails(monkeypatch, broken, raw_query):
    """Bug-12171: when the owner-aware FROM cannot be used (it fails, or the
    statement is a shape it does not render), the query is refused, never
    rendered against the base table alone without the security owner."""
    from copy import copy
    import src.rewrite.source_sql as source_sql

    shape, bound, selected_group, _other = _governed_handler_fixture()
    for table in shape.tables_by_id.values():
        table["physical_name"] = "public.permissions" if table["table_type"] == "dim_detail" else "public.orders"
    _deploy_governed_graph(shape, bound)
    shape.join_rows[0]["cardinality"] = "many_to_one"
    bound.resolved_measures = []
    bound.logical_query.raw_query = raw_query
    bound.logical_query.from_tables = ["sales"]
    candidate = copy(bound)
    candidate.logical_query = copy(bound.logical_query)
    candidate.logical_query.composed_fact_group_id = selected_group

    def _broken(**_kwargs):
        raise RuntimeError("join rendering failed")

    if broken:
        monkeypatch.setattr(source_sql, "_build_joined_from_clause", _broken)
    with pytest.raises(SemanticBindingError, match="owner-aware source join plan"):
        await source_sql._build_no_columns_sql(
            candidate, AsyncMock(), "postgres",
            security_column_owners=(("tenant_id", "permissions"),),
        )
