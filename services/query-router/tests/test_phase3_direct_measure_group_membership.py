"""Phase 3 direct-measure membership against deployed FactGroup occurrences."""
from __future__ import annotations

import uuid

import pytest

from src.ir.logical_query import UnsupportedComposedQueryError
from src.semantic.snapshot_resolver import DeployedShape, measure_belongs_to_fact_group


def _uuid() -> str:
    return str(uuid.uuid4())


def _group(group_id: str, *table_ids: str) -> dict:
    return {
        "id": group_id,
        "table_bindings": [
            {"model_table_id": table_id} for table_id in table_ids
        ],
    }


def _valid_case() -> tuple[DeployedShape, dict, str, str, str]:
    source_table_id = _uuid()
    source_column_id = _uuid()
    fact_group_id = _uuid()
    shape = DeployedShape(
        measures=[],
        dimensions=[],
        hidden_column_ids=set(),
        physical_columns_all=set(),
        physical_columns_visible=set(),
        columns_by_id={
            source_column_id: {
                "id": source_column_id,
                "model_table_id": source_table_id,
                "column_name": "amount",
            }
        },
        tables_by_id={
            source_table_id: {
                "id": source_table_id,
                "table_type": "fact",
            }
        },
        fact_groups=[_group(fact_group_id, source_table_id)],
    )
    measure = {
        "id": _uuid(),
        "name": "revenue",
        "measure_type": "standard",
        "source_column_id": source_column_id,
    }
    return shape, measure, source_table_id, source_column_id, fact_group_id


def _belongs(
    shape: DeployedShape,
    measure: dict,
    fact_group_id: str,
) -> bool:
    return measure_belongs_to_fact_group(
        shape,
        measure,
        fact_group_id,
        model_label="Sales",
    )


def _variant_case() -> tuple[DeployedShape, dict, dict, str]:
    shape, base, _source_table_id, _column_id, fact_group_id = _valid_case()
    base = {**base, "name": "base_revenue"}
    variant = {
        "id": _uuid(),
        "name": "base_revenue_ytd",
        "measure_type": "standard",
        "variant_of_measure_id": base["id"],
        # A malformed/copied variant source must not be consulted.
        "source_column_id": _uuid(),
    }
    shape.measures = [base, variant]
    return shape, base, variant, fact_group_id


def _uda_measure_case() -> tuple[DeployedShape, dict, str, str]:
    shape, measure, source_table_id, _column_id, fact_group_id = _valid_case()
    uda_id = _uuid()
    shape.user_defined_attribute_rows = [{
        "id": uda_id,
        "table_id": source_table_id,
        "expression": "amount",
        "output_data_type": "numeric",
    }]
    uda_measure = {
        **measure,
        "name": "uda_revenue",
        # A malformed/copied source must not override UDA table lineage.
        "source_column_id": _uuid(),
        "user_defined_attribute_id": uda_id,
    }
    return shape, uda_measure, fact_group_id, uda_id


def _calculated_case() -> tuple[DeployedShape, dict, str, dict, dict]:
    shape, base, source_table_id, source_column_id, fact_group_id = _valid_case()
    second_column_id = _uuid()
    shape.columns_by_id[second_column_id] = {
        "id": second_column_id,
        "model_table_id": source_table_id,
        "column_name": "cost",
    }
    second = {
        "id": _uuid(),
        "name": "cost",
        "measure_type": "standard",
        "source_column_id": second_column_id,
    }
    base = {**base, "name": "revenue"}
    calculated = {
        "id": _uuid(),
        "name": "margin",
        "measure_type": "calculated",
        "expression": 'measure("revenue") - measure("cost")',
    }
    shape.measures = [base, second, calculated]
    assert base["source_column_id"] == source_column_id
    return shape, calculated, fact_group_id, base, second


def test_direct_measure_matches_canonical_source_table_group():
    shape, measure, source_table_id, _column_id, fact_group_id = _valid_case()

    assert _belongs(shape, measure, fact_group_id) is True
    assert shape.fact_groups == [_group(fact_group_id, source_table_id)]


def test_direct_measure_is_not_carried_by_a_group_binding_only_an_alias_of_its_table():
    """Bug-11709 (owner decision): a measure belongs to its own fact table."""
    shape, measure, source_table_id, _column_id, _canonical_group_id = _valid_case()
    alias_table_id = _uuid()
    alias_group_id = _uuid()
    shape.tables_by_id[alias_table_id] = {
        "id": alias_table_id,
        "table_type": "fact",
        "alias_of_table_id": source_table_id,
    }
    shape.fact_groups = [_group(alias_group_id, alias_table_id)]

    assert shape.measures == []
    assert _belongs(shape, measure, alias_group_id) is False


def test_direct_measure_returns_false_for_unrelated_fact_group():
    shape, measure, _source_table_id, _column_id, _source_group_id = _valid_case()
    unrelated_table_id = _uuid()
    unrelated_group_id = _uuid()
    shape.tables_by_id[unrelated_table_id] = {
        "id": unrelated_table_id,
        "table_type": "fact",
    }
    shape.fact_groups = [_group(unrelated_group_id, unrelated_table_id)]

    assert _belongs(shape, measure, unrelated_group_id) is False


def test_missing_fact_group_is_a_typed_refusal():
    shape, measure, _source_table_id, _column_id, fact_group_id = _valid_case()
    shape.fact_groups = []

    with pytest.raises(
        UnsupportedComposedQueryError,
        match="missing or ambiguous",
    ):
        _belongs(shape, measure, fact_group_id)


def test_duplicate_matching_fact_groups_are_a_typed_refusal():
    shape, measure, source_table_id, _column_id, fact_group_id = _valid_case()
    shape.fact_groups = [
        _group(fact_group_id, source_table_id),
        _group(fact_group_id, source_table_id),
    ]

    with pytest.raises(
        UnsupportedComposedQueryError,
        match="missing or ambiguous",
    ):
        _belongs(shape, measure, fact_group_id)


def test_malformed_fact_group_declarations_are_typed_refusals():
    shape, measure, source_table_id, _column_id, fact_group_id = _valid_case()

    cases = [
        ([], "missing or empty"),
        ("not-a-list", "missing or empty"),
        (["not-a-binding"], "malformed"),
        (
            [
                {"model_table_id": source_table_id},
                {"model_table_id": source_table_id},
            ],
            "duplicate table bindings",
        ),
        ([{}], "no model table id"),
        ([{"model_table_id": _uuid()}], "unknown source table"),
    ]
    for bindings, message in cases:
        shape.fact_groups = [{"id": fact_group_id, "table_bindings": bindings}]
        with pytest.raises(UnsupportedComposedQueryError, match=message):
            _belongs(shape, measure, fact_group_id)


def test_non_dict_fact_group_declaration_is_a_typed_refusal():
    shape, measure, _source_table_id, _column_id, fact_group_id = _valid_case()
    shape.fact_groups = ["not-a-group"]

    with pytest.raises(UnsupportedComposedQueryError, match="missing or ambiguous"):
        _belongs(shape, measure, fact_group_id)


def test_non_list_fact_group_declarations_are_a_typed_refusal():
    shape, measure, _source_table_id, _column_id, fact_group_id = _valid_case()
    shape.fact_groups = "not-a-list"

    with pytest.raises(UnsupportedComposedQueryError, match="malformed"):
        _belongs(shape, measure, fact_group_id)


def test_missing_source_column_is_a_typed_refusal():
    shape, measure, _source_table_id, source_column_id, fact_group_id = _valid_case()
    shape.columns_by_id = {}

    with pytest.raises(UnsupportedComposedQueryError, match="source column"):
        _belongs(shape, measure, fact_group_id)

    shape.columns_by_id = {source_column_id: "not-a-column"}
    with pytest.raises(UnsupportedComposedQueryError, match="source column"):
        _belongs(shape, measure, fact_group_id)


def test_unknown_source_table_is_a_typed_refusal():
    shape, measure, _source_table_id, source_column_id, fact_group_id = _valid_case()
    shape.columns_by_id[source_column_id]["model_table_id"] = _uuid()

    with pytest.raises(UnsupportedComposedQueryError, match="source table"):
        _belongs(shape, measure, fact_group_id)


@pytest.mark.parametrize("source_column_id", [None, " "])
def test_direct_measure_without_source_column_is_a_typed_refusal(source_column_id):
    shape, measure, _source_table_id, _column_id, fact_group_id = _valid_case()
    measure = {**measure, "source_column_id": source_column_id}

    with pytest.raises(UnsupportedComposedQueryError, match="no source column"):
        _belongs(shape, measure, fact_group_id)


def test_variant_measure_matches_canonical_base_lineage():
    shape, _base, variant, fact_group_id = _variant_case()

    assert _belongs(shape, variant, fact_group_id) is True


def test_variant_measure_is_not_carried_by_a_group_binding_only_an_alias_of_its_base_table():
    shape, base, variant, _canonical_group_id = _variant_case()
    source_table_id = shape.columns_by_id[base["source_column_id"]]["model_table_id"]
    alias_table_id = _uuid()
    alias_group_id = _uuid()
    shape.tables_by_id[alias_table_id] = {
        "id": alias_table_id,
        "table_type": "fact",
        "alias_of_table_id": source_table_id,
    }
    shape.fact_groups = [_group(alias_group_id, alias_table_id)]

    assert _belongs(shape, variant, alias_group_id) is False


def test_variant_measure_with_missing_base_is_a_typed_refusal():
    shape, _base, variant, fact_group_id = _variant_case()
    variant["variant_of_measure_id"] = _uuid()
    shape.measures = [variant]

    with pytest.raises(UnsupportedComposedQueryError, match="variant base.*missing"):
        _belongs(shape, variant, fact_group_id)


def test_variant_measure_with_duplicate_base_is_a_typed_refusal():
    shape, base, variant, fact_group_id = _variant_case()
    shape.measures = [base, {**base, "name": "another_base"}, variant]

    with pytest.raises(UnsupportedComposedQueryError, match="variant base.*duplicated"):
        _belongs(shape, variant, fact_group_id)


def test_variant_measure_cycle_is_a_typed_refusal():
    shape, base, variant, fact_group_id = _variant_case()
    base["variant_of_measure_id"] = variant["id"]

    with pytest.raises(UnsupportedComposedQueryError, match="cycle"):
        _belongs(shape, variant, fact_group_id)


def test_uda_measure_matches_canonical_uda_table():
    shape, measure, fact_group_id, _uda_id = _uda_measure_case()

    assert _belongs(shape, measure, fact_group_id) is True


def test_uda_measure_is_not_carried_by_a_group_binding_only_an_alias_of_its_uda_table():
    shape, measure, _fact_group_id, uda_id = _uda_measure_case()
    source_table_id = shape.user_defined_attribute_rows[0]["table_id"]
    alias_table_id = _uuid()
    alias_group_id = _uuid()
    shape.tables_by_id[alias_table_id] = {
        "id": alias_table_id,
        "table_type": "fact",
        "alias_of_table_id": source_table_id,
    }
    shape.fact_groups = [_group(alias_group_id, alias_table_id)]

    assert measure["user_defined_attribute_id"] == uda_id
    assert _belongs(shape, measure, alias_group_id) is False


@pytest.mark.parametrize("case", ["missing", "duplicate", "malformed", "unknown-table"])
def test_malformed_uda_measure_is_a_typed_refusal(case):
    shape, measure, fact_group_id, uda_id = _uda_measure_case()
    if case == "missing":
        shape.user_defined_attribute_rows = []
        message = "missing"
    elif case == "duplicate":
        shape.user_defined_attribute_rows.append(
            {**shape.user_defined_attribute_rows[0]}
        )
        message = "duplicated"
    elif case == "malformed":
        shape.user_defined_attribute_rows = ["not-a-uda"]
        message = "malformed"
    else:
        shape.user_defined_attribute_rows[0]["table_id"] = _uuid()
        message = "missing or unknown"

    with pytest.raises(UnsupportedComposedQueryError, match=message):
        _belongs(shape, measure, fact_group_id)


def test_calculated_measure_matches_when_all_dependencies_belong_to_group():
    shape, calculated, fact_group_id, _base, _second = _calculated_case()

    assert _belongs(shape, calculated, fact_group_id) is True


def test_calculated_measure_returns_false_when_dependency_is_outside_group():
    shape, calculated, fact_group_id, _base, second = _calculated_case()
    outside_table_id = _uuid()
    outside_column_id = second["source_column_id"]
    shape.tables_by_id[outside_table_id] = {
        "id": outside_table_id,
        "table_type": "fact",
    }
    shape.columns_by_id[outside_column_id]["model_table_id"] = outside_table_id

    assert _belongs(shape, calculated, fact_group_id) is False


@pytest.mark.parametrize(
    ("expression", "shape_mutator", "message"),
    [
        ('measure("revenue") +', None, "invalid expression"),
        ('measure("missing")', None, "unknown"),
        ('measure("revenue")', "duplicate-name", "duplicated"),
        ("1 + 2", None, "no measure references"),
        ('measure("empty")', "zero-lineage", "no source column"),
    ],
)
def test_calculated_measure_malformed_lineage_is_a_typed_refusal(
    expression, shape_mutator, message
):
    shape, calculated, fact_group_id, base, second = _calculated_case()
    calculated["expression"] = expression
    if shape_mutator == "duplicate-name":
        shape.measures.insert(
            1,
            {**base, "id": _uuid(), "name": "revenue"},
        )
    elif shape_mutator == "zero-lineage":
        shape.measures.append({
            "id": _uuid(),
            "name": "empty",
            "measure_type": "standard",
            "source_column_id": None,
        })

    with pytest.raises(UnsupportedComposedQueryError, match=message):
        _belongs(shape, calculated, fact_group_id)


def test_calculated_measure_dependency_cycle_is_a_typed_refusal():
    shape, calculated, fact_group_id, _base, _second = _calculated_case()
    other = {
        "id": _uuid(),
        "name": "other",
        "measure_type": "calculated",
        "expression": 'measure("margin")',
    }
    calculated["expression"] = 'measure("other")'
    shape.measures.append(other)

    with pytest.raises(UnsupportedComposedQueryError, match="cycle"):
        _belongs(shape, calculated, fact_group_id)


def test_malformed_fact_group_sibling_refuses_even_when_matching_group_is_valid():
    shape, measure, source_table_id, _column_id, fact_group_id = _valid_case()
    shape.fact_groups = [_group(fact_group_id, source_table_id), "not-a-group"]

    with pytest.raises(UnsupportedComposedQueryError, match="malformed"):
        _belongs(shape, measure, fact_group_id)


def test_missing_fact_group_id_is_a_typed_refusal():
    shape, measure, source_table_id, _column_id, fact_group_id = _valid_case()
    shape.fact_groups = [
        _group(fact_group_id, source_table_id),
        {"id": "", "table_bindings": [{"model_table_id": source_table_id}]},
    ]

    with pytest.raises(UnsupportedComposedQueryError, match="no stable id"):
        _belongs(shape, measure, fact_group_id)


def test_duplicate_matching_fact_group_id_is_a_typed_refusal():
    shape, measure, source_table_id, _column_id, fact_group_id = _valid_case()
    shape.fact_groups = [
        _group(fact_group_id, source_table_id),
        _group(fact_group_id, source_table_id),
    ]

    with pytest.raises(UnsupportedComposedQueryError, match="duplicate fact-group id"):
        _belongs(shape, measure, fact_group_id)


def test_fact_group_binding_group_id_mismatch_is_a_typed_refusal():
    shape, measure, source_table_id, _column_id, fact_group_id = _valid_case()
    shape.fact_groups = [{
        "id": fact_group_id,
        "table_bindings": [{
            "model_table_id": source_table_id,
            "fact_group_id": _uuid(),
        }],
    }]

    with pytest.raises(UnsupportedComposedQueryError, match="wrong fact group id"):
        _belongs(shape, measure, fact_group_id)


def test_source_column_mapping_key_and_row_id_mismatch_is_a_typed_refusal():
    shape, measure, _source_table_id, source_column_id, fact_group_id = _valid_case()
    shape.columns_by_id[source_column_id]["id"] = _uuid()

    with pytest.raises(UnsupportedComposedQueryError, match="mapping key.*row id"):
        _belongs(shape, measure, fact_group_id)


def test_missing_alias_parent_is_a_typed_refusal():
    shape, measure, source_table_id, _column_id, _canonical_group_id = _valid_case()
    alias_table_id = _uuid()
    alias_group_id = _uuid()
    missing_parent_id = _uuid()
    shape.tables_by_id[alias_table_id] = {
        "id": alias_table_id,
        "table_type": "fact",
        "alias_of_table_id": missing_parent_id,
    }
    shape.fact_groups = [_group(alias_group_id, alias_table_id)]

    with pytest.raises(UnsupportedComposedQueryError, match="alias parent"):
        _belongs(shape, measure, alias_group_id)


def test_alias_to_alias_is_a_typed_refusal():
    shape, measure, source_table_id, _column_id, _canonical_group_id = _valid_case()
    parent_alias_id = _uuid()
    child_alias_id = _uuid()
    child_group_id = _uuid()
    shape.tables_by_id[parent_alias_id] = {
        "id": parent_alias_id,
        "table_type": "fact",
        "alias_of_table_id": source_table_id,
    }
    shape.tables_by_id[child_alias_id] = {
        "id": child_alias_id,
        "table_type": "fact",
        "alias_of_table_id": parent_alias_id,
    }
    shape.fact_groups = [_group(child_group_id, child_alias_id)]

    with pytest.raises(UnsupportedComposedQueryError, match="cannot itself be an alias"):
        _belongs(shape, measure, child_group_id)


def test_source_table_mapping_identity_mismatch_is_a_typed_refusal():
    shape, measure, source_table_id, _column_id, fact_group_id = _valid_case()
    shape.tables_by_id[source_table_id] = {
        "id": _uuid(),
        "table_type": "fact",
    }

    with pytest.raises(UnsupportedComposedQueryError, match="mapping key"):
        _belongs(shape, measure, fact_group_id)


def test_bound_alias_mapping_identity_mismatch_is_a_typed_refusal():
    shape, measure, source_table_id, _column_id, _canonical_group_id = _valid_case()
    alias_table_id = _uuid()
    alias_group_id = _uuid()
    shape.tables_by_id[alias_table_id] = {
        "id": _uuid(),
        "table_type": "fact",
        "alias_of_table_id": source_table_id,
    }
    shape.fact_groups = [_group(alias_group_id, alias_table_id)]

    with pytest.raises(UnsupportedComposedQueryError, match="mapping key"):
        _belongs(shape, measure, alias_group_id)


def test_alias_parent_mapping_identity_mismatch_is_a_typed_refusal():
    source_parent_id = _uuid()
    source_alias_id = _uuid()
    source_column_id = _uuid()
    fact_group_id = _uuid()
    shape = DeployedShape(
        measures=[],
        dimensions=[],
        hidden_column_ids=set(),
        physical_columns_all=set(),
        physical_columns_visible=set(),
        columns_by_id={
            source_column_id: {
                "id": source_column_id,
                "model_table_id": source_alias_id,
            }
        },
        tables_by_id={
            source_parent_id: {
                "id": _uuid(),
                "table_type": "fact",
            },
            source_alias_id: {
                "id": source_alias_id,
                "table_type": "fact",
                "alias_of_table_id": source_parent_id,
            },
        },
        fact_groups=[_group(fact_group_id, source_alias_id)],
    )
    measure = {
        "id": _uuid(),
        "name": "revenue",
        "measure_type": "standard",
        "source_column_id": source_column_id,
    }

    with pytest.raises(UnsupportedComposedQueryError, match="mapping key"):
        _belongs(shape, measure, fact_group_id)
