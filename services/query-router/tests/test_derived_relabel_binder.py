"""Derived-expression leaf binder tests (spec §7.3 alignment).

Tests over the stable-leaf binder in ``src.semantic.derived_relabel_binder``
and the binder's group-key projection guard. The stage-4 dimension->relationship
relabel resolver was retired (Bug-10627 / Bug-10631); its tests were removed with
it. No DB, no live snapshot — a hand-built DeployedShape stands in for the pinned
snapshot.
"""
from __future__ import annotations

import types
import uuid

import pytest

from src.semantic.derived_relabel_binder import (
    ResolvedField,
    bind_expression_leaves,
    fold_resolved_fields,
    published_source_id,
    resolve_leaf_column_ids,
    retain_resolved_field_ids,
)
from src.semantic.snapshot_resolver import DeployedShape
from shared.semantic.derived_expression import CanonicalLeaf

pytestmark = pytest.mark.unit


def _shape(**over):
    base = dict(
        measures=[], dimensions=[], hidden_column_ids=set(),
        physical_columns_all=set(), physical_columns_visible=set(),
    )
    base.update(over)
    return DeployedShape(**base)


# Stable ids used across the fixture model.
TABLE = "tbl-dim-country"


@pytest.mark.parametrize("kind", ["dimension", "measure"])
def test_semantic_identity_handoff_folds_names_and_withholds_collisions(kind):
    """Bug-11935: spelling changes carry one bound ID, never a collision winner."""
    from src.ir.logical_query import BoundColumnRef

    inputs = [BoundColumnRef(model_id="model", table_id="", column_id="",
                             physical_column="region", logical_name="region")]
    leaves = [CanonicalLeaf(qualifier=None, name="region")]
    identity = ResolvedField(**{f"{kind}_id": "bound-id"})
    fields = {"Region": identity, "REGION": identity}
    out = retain_resolved_field_ids(inputs, leaves, fields=fold_resolved_fields(fields))
    assert getattr(out[0], f"{kind}_id") == "bound-id"

    fields["rEgIoN"] = ResolvedField(**{f"{kind}_id": "other-id"})
    out = retain_resolved_field_ids(inputs, leaves, fields=fold_resolved_fields(fields))
    assert getattr(out[0], f"{kind}_id") is None


def test_physical_qualifier_prevents_semantic_identity_handoff():
    """Bug-11935: folded spelling cannot replace a qualified raw column owner."""
    from src.ir.logical_query import BoundColumnRef

    inputs = [BoundColumnRef(model_id="model", table_id=TABLE, column_id="column",
                             physical_column="Region", logical_name="Region")]
    out = retain_resolved_field_ids(
        inputs, [CanonicalLeaf(qualifier="raw", name="region")],
        fields={"region": ResolvedField(dimension_id="dimension")},
        semantic_qualifiers={"shop"},
    )
    assert out[0].column_id == "column"
    assert out[0].dimension_id is None


# ---------------------------------------------------------------------------
# §7.3 stable-leaf binding — qualified vs unqualified + all-or-nothing.
# ---------------------------------------------------------------------------


def test_qualified_leaf_binds_through_from_scope_and_qualified_index():
    shape = _shape(
        qualified_column_ids={(TABLE, "created_at"): "col-x"},
        columns_by_id={"col-x": {"id": "col-x", "model_table_id": TABLE, "column_name": "created_at"}},
    )
    alias_map = {"o": TABLE}
    out = resolve_leaf_column_ids(
        [CanonicalLeaf(qualifier="o", name="created_at")], shape=shape, alias_map=alias_map,
    )
    assert out == [(TABLE, "col-x")]


def test_qualifier_absent_from_scope_fails_closed():
    shape = _shape(qualified_column_ids={(TABLE, "created_at"): "col-x"})
    out = resolve_leaf_column_ids(
        [CanonicalLeaf(qualifier="unknown", name="created_at")], shape=shape, alias_map={},
    )
    assert out is None  # unqualified alias not in FROM scope


def test_unqualified_ambiguous_name_fails_closed():
    # physical_column_ids poisons ambiguous names by omission, so a leaf whose name
    # is not present binds nothing -> all-or-nothing withholds the whole tuple.
    shape = _shape(physical_column_ids={})  # 'amt' omitted (ambiguous)
    out = bind_expression_leaves(
        [CanonicalLeaf(qualifier=None, name="amt")],
        model_id="m", shape=shape, alias_map={},
    )
    assert out is None


def test_one_missing_leaf_withholds_all_lineage():
    shape = _shape(
        qualified_column_ids={(TABLE, "a"): "col-a"},
        columns_by_id={"col-a": {"id": "col-a", "model_table_id": TABLE, "column_name": "a"}},
    )
    # 'a' resolves but 'b' does not -> the whole tuple is withheld.
    out = bind_expression_leaves(
        [CanonicalLeaf(qualifier=None, name="a"), CanonicalLeaf(qualifier=None, name="b")],
        model_id="m", shape=shape, alias_map={"t": TABLE},
    )
    assert out is None


@pytest.mark.parametrize("scope", [{}, {"a": TABLE, "b": "other"}, {"a": TABLE, "b": ""}, {"a": TABLE, "b": TABLE}])
def test_a_unique_model_column_is_insufficient_without_one_from_occurrence(scope):
    """Bug-11754: model-wide name uniqueness cannot stand in for query scope."""
    shape = _shape(physical_column_ids={"a": "col-a"},
                   qualified_column_ids={(TABLE, "a"): "col-a"},
                   columns_by_id={"col-a": {"id": "col-a", "model_table_id": TABLE}})
    assert resolve_leaf_column_ids([CanonicalLeaf(qualifier=None, name="a")], shape=shape, alias_map=scope) is None
    assert resolve_leaf_column_ids([CanonicalLeaf(qualifier=None, name="a")], shape=shape, alias_map={"t": TABLE}) == [(TABLE, "col-a")]


@pytest.mark.parametrize("indexed_id", ["col-m", None, "other"])
def test_published_dimension_requires_unambiguous_source_lineage(indexed_id):
    dimension = types.SimpleNamespace(name="Merchant", source_column_id="col-m")
    shape = _shape(
        columns_by_id={"col-m": {"model_table_id": TABLE, "column_name": "Raw_Merchant"}},
        qualified_column_ids={(TABLE, "raw_merchant"): indexed_id} if indexed_id else {},
    )
    assert published_source_id(dimension, None, shape) == ("col-m" if indexed_id == "col-m" else None)


def test_full_from_qualification_selects_the_declared_table_identity():
    from src.semantic.derived_relabel_binder import build_from_scope_alias_map

    shape = _shape(table_name_ids={"one.orders": "one", "two.orders": "two"})
    query = types.SimpleNamespace(raw_query="SELECT o.a FROM two.orders o", input_dialect="postgres")
    assert build_from_scope_alias_map(query, shape) == {"o": "two"}


@pytest.mark.parametrize("relation, expected", [
    ("shop s", {"s": "model"}),
    ("public.shop s", {"s": TABLE}),
    ("shop s JOIN unknown s ON true", {"s": ""}),
])
def test_validated_model_aliases_are_distinct_from_physical_owners(relation, expected):
    from src.semantic.derived_relabel_binder import build_from_scope_alias_map

    query = types.SimpleNamespace(raw_query=f"SELECT UPPER(s.region) FROM {relation}", input_dialect="postgres")
    shape = _shape(table_name_ids={"public.shop": TABLE})
    assert build_from_scope_alias_map(
        query, shape, semantic_relation_names={"shop"}, model_id="model",
    ) == expected


def test_group_key_projection_uses_the_published_dimension_identity():
    """Bug-13638 / Bug-17700."""
    import types as _t
    from src.semantic.binder import _bind_group_key_projections

    # Two fields backed by distinct columns. Only the second publishes
    # customer_name, though the source uses that name for both columns.
    dim_a = _t.SimpleNamespace(id="dimA", name="customer", source_column_id="colA")
    dim_b = _t.SimpleNamespace(id="dimB", name="customer_name", source_column_id="colB")
    shape = _shape(
        columns_by_id={
            "colA": {"id": "colA", "model_table_id": "t", "column_name": "customer_name"},
            "colB": {"id": "colB", "model_table_id": "t", "column_name": "customer_name"},
        },
    )

    class _LQ:
        grain = ["customer", "customer_name"]
        select_expressions = [
            _t.SimpleNamespace(classification="passthrough", raw_text="customer_name",
                               inner_column="customer_name", alias=None),
            _t.SimpleNamespace(classification="analytical", raw_text="SUM(rev)",
                               inner_column="rev", agg_function="sum", alias="r"),
        ]

    projections = _bind_group_key_projections(
        query=_LQ(), deployed_shape=shape,
        dimension_map={"customer": dim_a, "customer_name": dim_b},
        dimension_map_lower={"customer": dim_a, "customer_name": dim_b},
    )
    assert [(p.select_ordinal, p.query_dimension_id, p.column_id) for p in projections] == [
        (-1, "dimA", "colA"), (0, "dimB", "colB"),
    ]


# ---------------------------------------------------------------------------
# Bug-7873b: build_from_scope_alias_map poisons on ANY conflicting alias reuse,
# including a reuse where one side is an UNKNOWN deployed table.
# ---------------------------------------------------------------------------


def test_alias_map_poisons_conflict_with_unknown_table():
    from src.semantic.derived_relabel_binder import build_from_scope_alias_map

    # ``u`` is bound once to an unknown table (not in the deployed index) and once to
    # a known table ``orders``. The reuse is ambiguous, so ``u`` must be POISONED —
    # a qualified leaf ``u.col`` then fails closed rather than binding to orders.
    shape = _shape(table_name_ids={"orders": "tbl-orders"})
    q = types.SimpleNamespace(
        raw_query="SELECT 1 FROM unknown_t u JOIN orders u ON true",
        input_dialect="postgres",
    )
    amap = build_from_scope_alias_map(q, shape)
    assert not amap.get("u")


def test_alias_map_keeps_unambiguous_known_token():
    from src.semantic.derived_relabel_binder import build_from_scope_alias_map

    shape = _shape(table_name_ids={"orders": "tbl-orders"})
    q = types.SimpleNamespace(
        raw_query="SELECT 1 FROM orders", input_dialect="postgres",
    )
    amap = build_from_scope_alias_map(q, shape)
    assert amap.get("orders") == "tbl-orders"


# ---------------------------------------------------------------------------
# Published-field lineage for a leaf under the model relation. A governed
# statement names the model relation, whose columns are the model's published
# fields rather than source table columns.
# ---------------------------------------------------------------------------


@pytest.fixture
def published_payment(monkeypatch):
    from unittest.mock import AsyncMock
    from src.semantic.snapshot_resolver import _build_shape
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.security.persona_gate import bind_query_with_persona_surface

    model = types.SimpleNamespace(id=uuid.uuid4(), slug="payments", deployed_version_id=uuid.uuid4())
    table, merchant, region, amount, dimension = (str(uuid.uuid4()) for _ in range(5))
    shape = _build_shape(model.id, {
        "tables": [{"id": table, "physical_name": "public.fact_payment", "table_type": "fact"}],
        "columns": [
            {"id": cid, "column_name": name, "model_table_id": table}
            for cid, name in [(merchant, "merchant"), (region, "region_code"), (amount, "amount")]
        ],
        "dimensions": [
            {"id": dimension, "name": "merchant_label", "source_column_id": merchant},
            {"id": str(uuid.uuid4()), "name": "region_code", "source_column_id": region},
            {"id": str(uuid.uuid4()), "name": "computed", "calc_expression": "UPPER(merchant)"},
        ],
        "measures": [{
            "id": str(uuid.uuid4()), "name": "amount", "source_column_id": amount,
            "measure_type": "standard", "default_agg": "sum", "data_type": "numeric",
        }],
    })
    monkeypatch.setattr("src.semantic.binder._load_model", AsyncMock(return_value=model))
    monkeypatch.setattr("src.semantic.binder.resolve_deployed_shape", AsyncMock(return_value=shape))
    monkeypatch.setattr("src.routing.router.restricted_column_ids", AsyncMock(return_value=set()))

    async def bind(expression, persona=None, *, sql=None):
        query = parse_sql_to_ir(
            sql or f"SELECT {expression} AS bucket, SUM(amount) AS total FROM payments GROUP BY {expression}",
            model_id=str(model.id),
        )
        return await bind_query_with_persona_surface(
            query, AsyncMock(), persona=persona, defer_fact_group_selection=True,
        )

    return bind, table, merchant, dimension, shape


@pytest.mark.asyncio
async def test_renamed_input_keeps_its_lineage_across_persona_surfaces(published_payment):
    """Bug-18724: a renamed published input resolves to its source column on
    every persona surface; only the published spelling matches."""
    from test_persona_gate import _persona
    from src.ir.logical_query import SemanticBindingError
    from src.routing.derived_expression_proof import CandidateManifest, SOURCE_ONLY, build_serve_proof
    from src.routing.derived_serving import build_query_key_requests
    from shared.semantic.derived_expression import canonicalise_sql

    bind, table, merchant, dimension, _ = published_payment
    for persona in (None, _persona(), _persona(dimension_ids=[dimension])):
        bound = await bind("UPPER(merchant_label)", persona)
        expression = bound.bound_derived_expressions[0]
        assert expression.proof_rejection is None
        leaf, = expression.inputs
        assert (leaf.logical_name, leaf.physical_column) == ("merchant_label", "merchant")
        assert (leaf.table_id, leaf.column_id) == (table, merchant)

    with pytest.raises(SemanticBindingError, match="Use the published field name 'merchant_label'"):
        await bind("UPPER(merchant)")

    keys = build_query_key_requests(bound)
    assert len(keys) == 1 and tuple(keys[0].input_column_ids) == (merchant,)
    fp = canonicalise_sql("UPPER(merchant)", input_dialect="postgres").fingerprint
    assert keys[0].fingerprint != fp
    key_id = f"expr:{fp}"
    candidate = CandidateManifest(
        artifact_id="payment", is_active=True, is_stale=False, active_refresh_run_id="run",
        grain_key_fingerprints=frozenset({fp}), grain_key_ids=frozenset({key_id}),
        grain_key_id_by_fingerprint={fp: key_id}, grain_key_lineage_by_id={key_id: (merchant,)},
    )
    assert build_serve_proof(query_keys=keys, measures=[], candidate=candidate).verdict == SOURCE_ONLY


@pytest.mark.asyncio
async def test_calculated_input_withholds_the_whole_expression_lineage(published_payment):
    """Bug-18724: one input without a single source column withholds the
    lineage of every input of the expression."""
    bind, *_ = published_payment
    bound = await bind("COALESCE(merchant_label, computed)")
    expression = bound.bound_derived_expressions[0]
    assert expression.proof_rejection is None
    assert [leaf.column_id for leaf in expression.inputs] == ["", ""]


@pytest.mark.asyncio
@pytest.mark.parametrize("same_column", [False, True])
async def test_only_admitted_spellings_can_conflict_on_a_folded_leaf(published_payment, same_column):
    """Bug-18724: a folded-name conflict withholds lineage only for personas
    admitted to both spellings."""
    from test_persona_gate import _persona

    bind, _, merchant, dimension, shape = published_payment
    shape.dimensions[1].name = "Merchant_Label"
    if same_column:
        shape.dimensions[1].source_column_id = merchant
    ambiguous = await bind("COALESCE(merchant_label, amount)")
    expression = ambiguous.bound_derived_expressions[0]
    assert expression.proof_rejection is None
    assert [leaf.column_id for leaf in expression.inputs] == ["", ""]
    assert expression.inputs[1].measure_id == str(shape.measures[0].id)
    scoped = await bind("UPPER(merchant_label)", _persona(dimension_ids=[dimension]))
    leaf, = scoped.bound_derived_expressions[0].inputs
    assert (leaf.dimension_id, leaf.column_id) == (dimension, merchant)


# A CTE or derived-table output is a query-local name. An expression over it
# binds through the persona's scope-aware validation and carries no model
# identity, because the output may hold any column under any name.
_LOCAL_OUTPUTS = {
    "cte": "WITH q AS (SELECT merchant_label AS merchant FROM payments) "
           "SELECT UPPER(q.merchant) AS merchant_upper FROM q",
    "derived": "SELECT UPPER(q.merchant) AS merchant_upper "
               "FROM (SELECT merchant_label AS merchant FROM payments) AS q",
    "reused_name": "WITH q AS (SELECT region_code AS merchant_label FROM payments) "
                   "SELECT UPPER(merchant_label) AS merchant_upper FROM q",
}


@pytest.mark.asyncio
@pytest.mark.parametrize("shape_name", sorted(_LOCAL_OUTPUTS))
async def test_query_local_output_binds_without_model_identity(published_payment, shape_name):
    from test_persona_gate import _persona

    bind, _, _, dimension, _ = published_payment
    personas = [None, _persona()]
    if shape_name != "reused_name":
        # The statement reads only merchant_label, which this persona keeps.
        personas.append(_persona(dimension_ids=[dimension]))
    for persona in personas:
        bound = await bind(None, persona, sql=_LOCAL_OUTPUTS[shape_name])
        expression, = bound.bound_derived_expressions
        assert [(leaf.column_id, leaf.dimension_id, leaf.measure_id)
                for leaf in expression.inputs] == [("", None, None)]


@pytest.mark.asyncio
async def test_query_local_scope_keeps_model_input_refusals(published_payment):
    from fastapi import HTTPException
    from test_persona_gate import _persona
    from src.ir.logical_query import SemanticBindingError

    bind, _, _, dimension, _ = published_payment
    narrowed = _persona(dimension_ids=[dimension])
    with pytest.raises(SemanticBindingError, match="Use the published field name 'merchant_label'"):
        await bind("UPPER(merchant)", narrowed)
    with pytest.raises(SemanticBindingError, match="Use the published field name 'merchant_label'"):
        await bind(None, narrowed, sql="WITH q AS (SELECT merchant FROM payments) "
                                       "SELECT UPPER(q.merchant) AS merchant_upper FROM q")
    with pytest.raises(HTTPException) as denied:
        await bind(None, narrowed, sql="WITH q AS (SELECT region_code AS merchant FROM payments) "
                                       "SELECT UPPER(q.merchant) AS merchant_upper FROM q")
    assert denied.value.status_code == 403
    assert denied.value.detail["error_code"] == "OBJECT_NOT_AVAILABLE"
