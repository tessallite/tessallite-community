from __future__ import annotations

import inspect
from dataclasses import dataclass
from uuid import UUID, uuid4

import pytest

from shared.semantic import field_compatibility
from shared.semantic.field_compatibility import (
    AMBIGUOUS_JOIN_PATH,
    HIDDEN_FIELD_UNAVAILABLE,
    MANY_TO_MANY_UNSUPPORTED,
    MEASURE_DEPENDENCY_UNREACHABLE,
    NO_JOIN_PATH,
    REASON_CODES,
    UNKNOWN_FIELD,
    evaluate_field_compatibility,
)


@dataclass
class _Table:
    id: UUID
    name: str
    table_type: str = "dim_aggregate"


@dataclass
class _Column:
    id: UUID
    model_table_id: UUID
    column_name: str
    is_hidden: bool = False


@dataclass
class _Join:
    id: UUID
    left_table_id: UUID
    right_table_id: UUID
    join_type: str = "many_to_one"
    # Join orientation and cardinality are SEPARATE fields (join-orientation
    # contract, invariant 3). Without this the fixture could not express the
    # shape the Joins panel, ``JoinCreate`` and the YAML importer now write,
    # which is exactly why the many-to-many guard's regression went unseen.
    cardinality: str | None = None


@dataclass
class _Field:
    id: UUID
    name: str
    display_name: str
    source_column_id: UUID | None = None
    user_defined_attribute_id: UUID | None = None
    measure_type: str = "standard"
    expression: str | None = None
    is_additive: bool = True
    semi_additive_behavior: str | None = None
    variant_kind: str | None = None
    calc_agg_mode: str | None = None
    default_agg: str = "sum"
    is_time_dim: bool = False
    time_grain: str | None = None
    date_dimension_column_id: UUID | None = None
    date_dimension_uda_id: UUID | None = None
    calc_expression: str | None = None
    calc_expression_tables: list[str] | None = None


@dataclass
class _Uda:
    id: UUID
    table_id: UUID
    name: str = "net_amount"


def _base_model():
    fact = _Table(uuid4(), "fact", "fact")
    school = _Table(uuid4(), "school")
    teacher = _Table(uuid4(), "teacher")
    fact_measure_col = _Column(uuid4(), fact.id, "age")
    school_col = _Column(uuid4(), school.id, "school_name")
    teacher_col = _Column(uuid4(), teacher.id, "teacher_name")
    measure = _Field(uuid4(), "average_student_age", "Average Student Age", fact_measure_col.id)
    school_dim = _Field(uuid4(), "school", "School", school_col.id)
    teacher_dim = _Field(uuid4(), "teacher_name", "Teacher Name", teacher_col.id)
    return {
        "tables": [fact, school, teacher],
        "columns": [fact_measure_col, school_col, teacher_col],
        "joins": [_Join(uuid4(), fact.id, school.id)],
        "measures": [measure],
        "dimensions": [school_dim, teacher_dim],
        "measure": measure,
        "school_dim": school_dim,
        "teacher_dim": teacher_dim,
        "fact": fact,
        "school": school,
        "teacher": teacher,
    }


def _evaluate(fixture, **kwargs):
    selected_dimension_ids = kwargs.pop(
        "selected_dimension_ids",
        [fixture["school_dim"].id, fixture["teacher_dim"].id],
    )
    return evaluate_field_compatibility(
        model_id=uuid4(),
        measures=fixture["measures"],
        dimensions=fixture["dimensions"],
        tables=fixture["tables"],
        columns=fixture["columns"],
        joins=fixture["joins"],
        selected_measure_ids=[fixture["measure"].id],
        selected_dimension_ids=selected_dimension_ids,
        **kwargs,
    )


def test_direct_path_compatible_and_missing_path_incompatible():
    fixture = _base_model()

    result = _evaluate(fixture)
    entry = result.measures[fixture["measure"].id]

    assert fixture["school_dim"].id in entry.compatible_dimension_ids
    issue = entry.incompatible_dimensions[fixture["teacher_dim"].id]
    assert issue.code == NO_JOIN_PATH
    assert "aggregation path" in issue.message
    assert "join path" not in issue.message.lower()
    assert issue.compatible_dimension_names == ["School"]


def test_a_calculated_dimension_is_compatible_through_the_tables_it_reads():
    """A calculated dimension has no column of its own: it combines with a
    measure through the tables its expression is pinned to, like any other
    dimension, and is refused only where one of those tables has no path."""
    fixture = _base_model()
    school_upper = _Field(
        uuid4(), "school_upper", "School Upper",
        calc_expression="UPPER(school_name)",
        calc_expression_tables=[str(fixture["school"].id)],
    )
    across = _Field(
        uuid4(), "school_teacher", "School Teacher",
        calc_expression="school_name || teacher_name",
        calc_expression_tables=[str(fixture["school"].id), str(fixture["teacher"].id)],
    )
    fixture["dimensions"] += [school_upper, across]

    result = _evaluate(fixture, selected_dimension_ids=[school_upper.id, across.id])
    entry = result.measures[fixture["measure"].id]

    assert school_upper.id in entry.compatible_dimension_ids
    assert across.id not in entry.compatible_dimension_ids
    assert set(entry.incompatible_dimensions) == {across.id}
    assert entry.incompatible_dimensions[across.id].code == NO_JOIN_PATH


@pytest.mark.parametrize("explicit_dimensions", [False, True])
def test_proved_dimensions_per_measure_drive_entries_common_dimensions_and_status(explicit_dimensions):
    fixture = _base_model()
    first = fixture["measure"]
    second = _Field(uuid4(), "second", "Second", first.source_column_id)
    shared = _Field(uuid4(), "shared", "Shared", first.source_column_id)
    school, teacher = fixture["school_dim"], fixture["teacher_dim"]
    arguments = dict(model_id=uuid4(), measures=[first, second, shared],
        dimensions=fixture["dimensions"], tables=fixture["tables"], columns=fixture["columns"],
        joins=[*fixture["joins"], _Join(uuid4(), fixture["fact"].id, fixture["teacher"].id)],
        surface_measure_ids={first.id, second.id, shared.id}, surface_dimension_ids={school.id, teacher.id},
        selected_measure_ids=[first.id, second.id, shared.id],
        selected_dimension_ids=[school.id, teacher.id] if explicit_dimensions else None)
    ordinary = evaluate_field_compatibility(**arguments)
    assert ordinary.status == "compatible"
    assert ordinary.multi_measure.common_dimension_ids == [school.id, teacher.id]

    result = evaluate_field_compatibility(**arguments, surface_dimension_ids_by_measure={
        first.id: {school.id}, second.id: {teacher.id}, shared.id: {school.id, teacher.id},
    })
    assert result.measures[first.id].compatible_dimension_ids == [school.id]
    assert result.measures[second.id].compatible_dimension_ids == [teacher.id]
    assert result.measures[shared.id].compatible_dimension_ids == [school.id, teacher.id]
    assert result.multi_measure.common_dimension_ids == []
    assert result.status == ("incompatible" if explicit_dimensions else "compatible")
    if explicit_dimensions:
        issue = result.measures[first.id].incompatible_dimensions[teacher.id]
        assert issue.code == NO_JOIN_PATH
        assert "Teacher Name" in issue.message
        assert issue.compatible_dimension_names == ["School"]
        assert len(result.multi_measure.conflicts_by_measure) == 2
    else:
        assert all(entry.incompatible_dimensions == {} for entry in result.measures.values())

    missing = evaluate_field_compatibility(**arguments, surface_dimension_ids_by_measure={first.id: {school.id}})
    assert missing.measures[second.id].compatible_dimension_ids == []
    assert missing.measures[shared.id].compatible_dimension_ids == []


def test_ambiguous_path_returns_stable_reason_code():
    fixture = _base_model()
    bridge = _Table(uuid4(), "bridge")
    fixture["tables"].append(bridge)
    fixture["joins"].extend(
        [
            _Join(uuid4(), fixture["fact"].id, bridge.id),
            _Join(uuid4(), bridge.id, fixture["school"].id),
        ]
    )

    result = _evaluate(fixture, selected_dimension_ids=[fixture["school_dim"].id])
    issue = result.measures[fixture["measure"].id].incompatible_dimensions[
        fixture["school_dim"].id
    ]

    assert result.status == "compatible"
    assert issue.code == AMBIGUOUS_JOIN_PATH
    assert issue.severity == "warning"
    assert "aggregation path" in issue.message
    assert "join path" not in issue.message.lower()


def test_calculated_measure_unresolved_dependency_is_not_guessed():
    fixture = _base_model()
    calc = _Field(
        uuid4(),
        "age_ratio",
        "Age Ratio",
        measure_type="calculated",
        expression='measure("missing_measure") / measure("average_student_age")',
    )
    fixture["measures"] = [fixture["measure"], calc]
    fixture["measure"] = calc

    result = _evaluate(fixture)
    issue = result.measures[calc.id].incompatible_dimensions[fixture["school_dim"].id]

    assert issue.code == MEASURE_DEPENDENCY_UNREACHABLE


def test_calculated_measure_can_reference_same_base_measure_more_than_once():
    fixture = _base_model()
    calc = _Field(
        uuid4(),
        "age_double",
        "Age Double",
        measure_type="calculated",
        expression='measure("average_student_age") + measure("average_student_age")',
    )
    fixture["measures"] = [fixture["measure"], calc]
    fixture["measure"] = calc

    result = _evaluate(fixture)

    assert fixture["school_dim"].id in result.measures[calc.id].compatible_dimension_ids


def test_unknown_selected_measure_reports_unknown_field_issue():
    fixture = _base_model()
    missing_measure_id = uuid4()

    result = evaluate_field_compatibility(
        model_id=uuid4(),
        measures=fixture["measures"],
        dimensions=fixture["dimensions"],
        tables=fixture["tables"],
        columns=fixture["columns"],
        joins=fixture["joins"],
        selected_measure_ids=[missing_measure_id],
        selected_dimension_ids=[fixture["school_dim"].id],
    )

    issue = result.measures[missing_measure_id].incompatible_dimensions[
        fixture["school_dim"].id
    ]
    assert issue.code == UNKNOWN_FIELD


# ---------------------------------------------------------------------------
# The caller's bound field surface. Which fields a persona has is decided by
# the query router, by binding over the persona's own model; the evaluator
# receives that surface and evaluates the model as the surface. It holds no
# list of allowed or restricted fields and no reason code for access.
# ---------------------------------------------------------------------------

def test_the_evaluator_takes_no_access_policy_and_has_no_access_reason():
    parameters = inspect.signature(evaluate_field_compatibility).parameters
    assert "policy" not in parameters
    assert {"surface_measure_ids", "surface_dimension_ids"} <= set(parameters)
    assert not hasattr(field_compatibility, "FieldAccessPolicy")
    assert REASON_CODES == {
        NO_JOIN_PATH, AMBIGUOUS_JOIN_PATH, MANY_TO_MANY_UNSUPPORTED,
        MEASURE_DEPENDENCY_UNREACHABLE, HIDDEN_FIELD_UNAVAILABLE, UNKNOWN_FIELD,
    }


def test_a_dimension_outside_the_bound_surface_is_not_part_of_the_model():
    """It is answered like an id the model does not hold, is not named, and is
    not suggested; the suggestions are the surface's own dimensions."""
    fixture = _base_model()
    fixture["joins"].append(_Join(uuid4(), fixture["fact"].id, fixture["teacher"].id))

    whole_model = _evaluate(fixture)
    assert whole_model.status == "compatible"
    assert set(whole_model.measures[fixture["measure"].id].compatible_dimension_ids) == {
        fixture["school_dim"].id, fixture["teacher_dim"].id,
    }

    result = _evaluate(fixture, surface_dimension_ids={fixture["school_dim"].id})
    entry = result.measures[fixture["measure"].id]
    issue = entry.incompatible_dimensions[fixture["teacher_dim"].id]

    assert result.status == "incompatible"
    assert issue.code == UNKNOWN_FIELD
    assert issue.message == "One or more selected fields cannot be found in this model."
    assert issue.compatible_dimension_names == ["School"]
    assert entry.compatible_dimension_ids == [fixture["school_dim"].id]
    assert "Teacher Name" not in str(result.to_dict())
    assert "teacher_name" not in str(result.to_dict())


def test_a_measure_outside_the_bound_surface_is_not_part_of_the_model():
    fixture = _base_model()
    other = _Field(uuid4(), "head_count", "Head Count", fixture["measure"].source_column_id)
    fixture["measures"].append(other)

    result = evaluate_field_compatibility(
        model_id=uuid4(),
        measures=fixture["measures"],
        dimensions=fixture["dimensions"],
        tables=fixture["tables"],
        columns=fixture["columns"],
        joins=fixture["joins"],
        surface_measure_ids={other.id},
        selected_measure_ids=[fixture["measure"].id, other.id],
        selected_dimension_ids=[fixture["school_dim"].id],
    )

    outside = result.measures[fixture["measure"].id]
    assert outside.name is None
    assert outside.compatible_dimension_ids == []
    assert outside.incompatible_dimensions[fixture["school_dim"].id].code == UNKNOWN_FIELD
    assert result.measures[other.id].compatible_dimension_ids == [fixture["school_dim"].id]
    assert "Average Student Age" not in str(result.to_dict())

    # With no selection the matrix holds the surface's measures and no other.
    listing = evaluate_field_compatibility(
        model_id=uuid4(),
        measures=fixture["measures"],
        dimensions=fixture["dimensions"],
        tables=fixture["tables"],
        columns=fixture["columns"],
        joins=fixture["joins"],
        surface_measure_ids={other.id},
    )
    assert set(listing.measures) == {other.id}


def test_the_surface_never_makes_an_incompatible_pair_compatible():
    """The surface only narrows the model. A dimension on it that the model
    cannot join to the measure stays refused for the model's own reason, and
    an id the model does not hold adds nothing."""
    fixture = _base_model()
    result = _evaluate(
        fixture,
        surface_dimension_ids={
            fixture["school_dim"].id, fixture["teacher_dim"].id, uuid4(),
        },
    )
    entry = result.measures[fixture["measure"].id]
    issue = entry.incompatible_dimensions[fixture["teacher_dim"].id]
    assert issue.code == NO_JOIN_PATH
    assert issue.message == (
        "There is no aggregation path between Average Student Age and Teacher "
        "Name. Average Student Age can be used with the dimensions available "
        "to your current persona: School."
    )
    assert entry.compatible_dimension_ids == [fixture["school_dim"].id]


def test_a_calculated_measure_on_the_surface_is_resolved_through_its_base_measures():
    """The surface says the calculated measure is the caller's to use; where
    it joins still follows from the measures it is built from, whether or not
    those are on the surface themselves."""
    fixture = _base_model()
    calc = _Field(
        uuid4(), "age_ratio", "Age Ratio", None,
        measure_type="calculated", expression='measure("average_student_age") / 2',
    )
    fixture["measures"].append(calc)
    result = evaluate_field_compatibility(
        model_id=uuid4(),
        measures=fixture["measures"],
        dimensions=fixture["dimensions"],
        tables=fixture["tables"],
        columns=fixture["columns"],
        joins=fixture["joins"],
        surface_measure_ids={calc.id},
        selected_measure_ids=[calc.id],
    )
    assert result.measures[calc.id].compatible_dimension_ids == [fixture["school_dim"].id]


def test_hidden_dimension_is_removed_unless_hidden_fields_are_included():
    fixture = _base_model()
    hidden_column = next(
        c for c in fixture["columns"] if c.id == fixture["teacher_dim"].source_column_id
    )
    hidden_column.is_hidden = True
    fixture["joins"].append(_Join(uuid4(), fixture["fact"].id, fixture["teacher"].id))

    hidden_result = _evaluate(fixture)
    hidden_issue = hidden_result.measures[fixture["measure"].id].incompatible_dimensions[
        fixture["teacher_dim"].id
    ]
    assert hidden_issue.code == HIDDEN_FIELD_UNAVAILABLE
    assert "Teacher Name" not in hidden_issue.message
    assert hidden_issue.compatible_dimension_names == ["School"]

    included_result = _evaluate(
        fixture,
        include_hidden=True,
    )
    assert (
        fixture["teacher_dim"].id
        in included_result.measures[fixture["measure"].id].compatible_dimension_ids
    )


def test_multi_measure_summary_does_not_name_hidden_dimensions():
    fixture = _base_model()
    hidden_column = next(
        c for c in fixture["columns"] if c.id == fixture["teacher_dim"].source_column_id
    )
    hidden_column.is_hidden = True
    fixture["joins"].append(_Join(uuid4(), fixture["fact"].id, fixture["teacher"].id))
    second_measure = _Field(
        uuid4(),
        "student_count",
        "Student Count",
        fixture["measure"].source_column_id,
    )
    fixture["measures"].append(second_measure)

    result = evaluate_field_compatibility(
        model_id=uuid4(),
        measures=fixture["measures"],
        dimensions=fixture["dimensions"],
        tables=fixture["tables"],
        columns=fixture["columns"],
        joins=fixture["joins"],
        selected_measure_ids=[fixture["measure"].id, second_measure.id],
        selected_dimension_ids=[fixture["teacher_dim"].id],
    )

    assert result.multi_measure is not None
    assert result.multi_measure.conflicts_by_measure == []


# ---------------------------------------------------------------------------
# Bug-10957: compatibility follows from the model only. Aggregates and pockets
# are not an input, so no kind of measure is bounded by what happens to be
# materialised.
# ---------------------------------------------------------------------------

# kind -> the measure properties that the removed rule keyed on.
_MEASURE_KINDS = {
    "additive sum": {},
    "plain average": {"default_agg": "avg", "is_additive": False},
    "plain minimum": {"default_agg": "min", "is_additive": False},
    "plain maximum": {"default_agg": "max", "is_additive": False},
    "count distinct": {"default_agg": "count_distinct", "is_additive": False},
    "quantile": {"default_agg": "p90", "is_additive": False},
    "semi-additive without a default date": {
        "semi_additive_behavior": "last_non_empty", "is_additive": False,
    },
    "window variant": {"variant_kind": "trailing_n", "is_additive": False},
    "window variant on a semi-additive base": {
        "variant_kind": "trailing_n", "is_additive": False,
        "semi_additive_behavior": "last_non_empty",
    },
    "period variant": {"variant_kind": "prior_year", "is_additive": False},
    "year to date": {"variant_kind": "ytd", "is_additive": False},
}


def _kind_model(kind: str):
    """One fact table joined to ``school``; ``teacher`` is not joined."""
    fixture = _base_model()
    fact = fixture["fact"]
    value = _Column(uuid4(), fact.id, "amount")
    decision_col = _Column(uuid4(), fact.id, "risk_decision")
    posted_col = _Column(uuid4(), fact.id, "posting_ts")
    posted_col.data_type = "TIMESTAMP"
    month_col = _Column(uuid4(), fact.id, "month_key")
    udas = []
    if kind == "user-defined attribute":
        uda = _Uda(uuid4(), fact.id)
        udas = [uda]
        measure = _Field(
            uuid4(), "net_avg", "Net average", None,
            user_defined_attribute_id=uda.id, default_agg="avg", is_additive=False,
        )
        measures = [measure]
    elif kind == "calculated, as written":
        base = _Field(uuid4(), "amount", "Amount", value.id)
        measure = _Field(
            uuid4(), "amount_ratio", "Amount ratio", None,
            measure_type="calculated", is_additive=False,
            expression='measure("amount") / measure("amount")',
            calc_agg_mode="expression_as_written",
        )
        measures = [base, measure]
    elif kind.startswith("semi-additive with a default date"):
        measure = _Field(
            uuid4(), "balance", "Balance", value.id, is_additive=False,
            semi_additive_behavior="last_non_empty",
            **{kind.rsplit(" ", 1)[-1]: posted_col.id},
        )
        measures = [measure]
    else:
        measure = _Field(uuid4(), "amount_m", "Amount", value.id, **_MEASURE_KINDS[kind])
        measures = [measure]
    dimensions = {
        "same table": _Field(uuid4(), "risk_decision", "Risk Decision", decision_col.id),
        "same table, unflagged timestamp": _Field(
            uuid4(), "posted_on", "Posted on", posted_col.id,
        ),
        "same table, time level": _Field(
            uuid4(), "business_month", "Business month", month_col.id,
            is_time_dim=True, time_grain="month",
        ),
        "joined table": fixture["school_dim"],
        "unjoined table": fixture["teacher_dim"],
    }
    return {
        "measure": measure,
        "dimensions": dimensions,
        "kwargs": {
            "model_id": uuid4(),
            "measures": measures,
            "dimensions": list(dimensions.values()),
            "tables": fixture["tables"],
            "columns": [*fixture["columns"], value, decision_col, posted_col, month_col],
            "joins": fixture["joins"],
            "user_defined_attributes": udas,
            "selected_measure_ids": [measure.id],
            "selected_dimension_ids": [d.id for d in dimensions.values()],
        },
    }


_ALL_KINDS = sorted([
    *_MEASURE_KINDS,
    "user-defined attribute",
    "calculated, as written",
    "semi-additive with a default date date_dimension_column_id",
    "semi-additive with a default date date_dimension_uda_id",
])


@pytest.mark.parametrize("kind", _ALL_KINDS)
def test_every_measure_kind_is_compatible_wherever_the_model_joins(kind):
    """The only refusal is the dimension the model does not join, with the
    join-path reason. These pairs used to be refused whenever an aggregate
    carried the measure without the dimension in its grain."""
    model = _kind_model(kind)
    result = evaluate_field_compatibility(**model["kwargs"])
    entry = result.measures[model["measure"].id]
    dims = model["dimensions"]

    refused = {dim_id: issue.code for dim_id, issue in entry.incompatible_dimensions.items()}
    assert refused == {dims["unjoined table"].id: NO_JOIN_PATH}
    assert set(entry.compatible_dimension_ids) == {
        d.id for name, d in dims.items() if name != "unjoined table"
    }
    message = entry.incompatible_dimensions[dims["unjoined table"].id].message
    assert "level of detail" not in message
    assert "aggregate" not in message.lower()


def test_aggregates_are_not_an_input_of_the_evaluator():
    """Aggregates only change speed, so the evaluator cannot be told about
    them and has no reason code or message for them."""
    parameters = inspect.signature(evaluate_field_compatibility).parameters
    assert not [name for name in parameters if "aggregate" in name or "pocket" in name]
    assert not [code for code in field_compatibility.REASON_CODES if "AGGREGATE" in code]
    assert "level of detail" not in inspect.getsource(field_compatibility)


# ---------------------------------------------------------------------------
# Bug-8653 — the many-to-many guard must read the CARDINALITY field
# ---------------------------------------------------------------------------


def test_many_to_many_declared_in_cardinality_is_still_unsupported():
    """The orientation/cardinality split moved the many-to-many declaration
    out of ``join_type``.

    The Joins panel selector, ``JoinCreate`` and the YAML importer (via
    ``split_join_token``) all now write ``join_type="left"/"inner"`` plus
    ``cardinality="many_to_many"``. A guard still reading the raw
    ``join_type`` classifies that path as safe and offers the pair as
    compatible; querying it fans out and double-counts with no warning.
    """
    for join_type in ("left", "inner"):
        fixture = _base_model()
        join = fixture["joins"][0]
        join.join_type = join_type
        join.cardinality = "many_to_many"
        result = _evaluate(
            fixture, selected_dimension_ids=[fixture["school_dim"].id]
        )
        entry = result.measures[fixture["measure"].id]
        assert fixture["school_dim"].id not in entry.compatible_dimension_ids, (
            f"join_type={join_type!r} + cardinality='many_to_many' was offered "
            "as compatible; the fan-out guard is reading the wrong field"
        )
        assert entry.incompatible_dimensions[fixture["school_dim"].id].code == (
            MANY_TO_MANY_UNSUPPORTED
        )


def test_many_to_many_in_a_legacy_join_type_token_is_still_caught():
    """Invariant 4: a row written before the split keeps being caught."""
    fixture = _base_model()
    fixture["joins"][0].join_type = "many_to_many"
    result = _evaluate(fixture, selected_dimension_ids=[fixture["school_dim"].id])
    entry = result.measures[fixture["measure"].id]
    assert entry.incompatible_dimensions[fixture["school_dim"].id].code == (
        MANY_TO_MANY_UNSUPPORTED
    )


def test_a_non_fanning_declared_cardinality_stays_compatible():
    """Guard the guard: the check must not reject every declared cardinality,
    only many-to-many. Without this the two tests above would still pass if
    the guard were changed to refuse any declared fan-out at all."""
    fixture = _base_model()
    fixture["joins"][0].join_type = "left"
    fixture["joins"][0].cardinality = "many_to_one"
    result = _evaluate(fixture, selected_dimension_ids=[fixture["school_dim"].id])
    entry = result.measures[fixture["measure"].id]
    assert fixture["school_dim"].id in entry.compatible_dimension_ids
