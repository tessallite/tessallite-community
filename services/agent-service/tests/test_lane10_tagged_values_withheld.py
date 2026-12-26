"""Lane 10 (owner decision 6): a tagged field's example values and range never reach
the language model; untagged fields keep theirs. Test escape: the agent read column
statistics and glossary examples straight from the tables with no tag rule.
Guard: this file (agent side) and test_glossary_tagged_values_withheld (glossary creator)."""
from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import src.prompt.assembler as A


class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows

    def scalars(self):
        # Bug-9012: a separate result object, never the receiver itself.
        return _Rows(list(self._rows))

    def __iter__(self):
        return iter(self._rows)


@pytest.mark.asyncio
async def test_value_hints_withhold_examples_and_range_of_a_tagged_dimension():
    tagged, plain, sampled, stale, estimate = (uuid.uuid4() for _ in range(5))
    rows = [
        (tagged, [{"value": "a@x.com"}, {"value": "b@x.com"}], 2, 0.0, "a@x.com", "b@x.com", True, False, None),
        (plain, [{"value": "EMEA"}, {"value": "NA"}], 2, 0.0, "EMEA", "NA", True, False, None),
        (estimate, [{"value": "C"}], 1, 0.0, "C", "C", None, True, None),
        (sampled, [{"value": "A"}], 1, 0.0, "A", "A", False, False, None),
        (stale, [{"value": "B"}], 1, 0.0, "B", "B", True, False, "Probe timed out."),
    ]
    db = MagicMock()
    db.execute = AsyncMock(return_value=_Rows(rows))
    with patch.object(A, "tagged_column_ids", AsyncMock(return_value={tagged})), \
         patch.object(A, "row_restricted_model_ids", AsyncMock(return_value=set())):
        hints = await A._load_dimension_value_hints(
            db, uuid.uuid4(),
            {"customer_email": tagged, "region": plain, "sampled": sampled, "stale": stale, "estimate": estimate},
            max_distinct=50,
        )

    assert hints["customer_email"].values == []
    assert hints["customer_email"].min_value is None and hints["customer_email"].max_value is None
    assert hints["customer_email"].distinct_count == 2
    assert set(hints) == {"customer_email", "region"}
    assert hints["region"].values == ["EMEA", "NA"]
    assert (hints["region"].min_value, hints["region"].max_value) == ("EMEA", "NA")


@pytest.mark.asyncio
async def test_a_tagged_field_on_the_callers_surface_stays_usable_by_the_planner():
    """A data tag withholds the field's values from the language model and nothing
    more. Whether the planner may filter, sort or show the field comes only from
    the caller's bound surface, so a permitted tagged field is offered like any
    other, with its description, and the prompt carries no refusal rule of its
    own for it (Bug-13561)."""
    import types

    model_id = uuid.uuid4()
    email_column, region_column = uuid.uuid4(), uuid.uuid4()
    snapshot = {
        "columns": [
            {"id": str(email_column), "column_name": "email", "data_type": "text"},
            {"id": str(region_column), "column_name": "region", "data_type": "text"},
        ],
        "user_defined_attributes": [],
        "dimensions": [
            {"name": "customer_email", "is_time_dim": False, "time_grain": None,
             "description": "Customer contact e-mail", "source_column_id": str(email_column),
             "user_defined_attribute_id": None, "calc_expression": None},
            {"name": "region", "is_time_dim": False, "time_grain": None,
             "description": "Sales region", "source_column_id": str(region_column),
             "user_defined_attribute_id": None, "calc_expression": None},
        ],
        "hierarchies": [],
        "measures": [{"id": str(uuid.uuid4()), "name": "order_count", "measure_type": "standard",
                      "default_agg": "sum", "expression": None, "data_type": "integer"}],
    }
    model = types.SimpleNamespace(
        id=model_id, deployed_version_id=uuid.uuid4(), slug="orders",
        display_name="Orders", glossary_max_distinct=20,
    )

    async def execute(statement):
        sql = str(statement)
        if "source_column_statistics" in sql:
            if "JOIN" in sql:
                # A same-named draft dimension was remapped off the deployed column.
                return _Rows([
                    (uuid.uuid4(), "customer_email", [{"value": "draft-only"}], 1, 0.0, "draft-only", "draft-only"),
                ])
            assert set(statement.compile().params["model_column_id_1"]) == {email_column, region_column}
            return _Rows([
                (email_column, [{"value": "lead@example.com"}], 1, 0.0,
                 "lead@example.com", "lead@example.com", None, None, None),
                (region_column, [{"value": "EMEA"}], 1, 0.0, "EMEA", "EMEA", None, None, None),
            ])
        if "data_tag" in sql:
            return _Rows([email_column])
        if "FROM models" in sql:
            return _Rows([model])
        if "project_agent_model_contexts" in sql:
            return _Rows([types.SimpleNamespace(model_id=model_id, derived_at="ready")])
        return _Rows([])

    db = MagicMock()
    db.execute = AsyncMock(side_effect=execute)
    with patch("shared.deploy_resolver_core.load_deployed_snapshot", AsyncMock(return_value=snapshot)), \
         patch.object(A, "row_restricted_model_ids", AsyncMock(return_value=set())), \
         patch.object(A, "pin_catalogue_to_deployed", AsyncMock(return_value=[])):
        profile, = await A._load_model_profiles(db, uuid.uuid4(), [model_id])
    text = A._format_model_layer([profile])

    def listed(label):
        line = next(line for line in text.split("\n") if line.startswith(label))
        names = [name.strip() for name in line.split(":", 1)[1].split(",")]
        return names + (listed("Dimensions available:") if "every dimension above" in names else [])

    assert "customer_email" in listed("Filterable where fields:")
    assert "customer_email" in listed("Sortable fields:")
    assert "Customer contact e-mail" in text
    assert "policy_denied_topic" not in text
    # The tag still keeps the field's values away from the model.
    assert "lead@example.com" not in text
    assert "draft-only" not in text
    assert "EMEA" in text


def test_chart_axis_range_comes_from_the_returned_rows():
    """Owner decision 6: a chart's range is computed from the retrieved data, never
    from glossary minimum/maximum. Two measures on incompatible scales get one axis
    each; each positive axis starts at zero with padding above its maximum."""
    from src.charts.renderer import render_chart

    rows = [["Jan", 100, 0.5], ["Feb", 200, 0.7]]
    html = render_chart("multi_line_wide", ["month", "revenue", "margin"], rows, "default", "md", False)

    assert 'data-series="revenue" data-axis-min="0"' in html
    assert "revenue axis 0 to 208" in html
    assert 'data-series="margin" data-axis-min="0"' in html


@pytest.mark.asyncio
async def test_every_field_of_a_row_restricted_model_is_withheld():
    """T20-DEEP-AUDIT F02: statistics are profiled over the whole source table, so a
    model whose rows differ between callers (row security or Persona default filters)
    sends no example values or ranges to the model, whatever the field's tags."""
    from shared.semantic import ai_disclosure

    rls_model, filtered_model, plain_model = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    region, amount = uuid.uuid4(), uuid.uuid4()
    db = MagicMock()
    db.execute = AsyncMock(side_effect=[
        _Rows([rls_model]),                                             # enabled row rules
        _Rows([(filtered_model, {"region": "NA"}), (plain_model, {})]),  # persona filters
        _Rows([]),                                                      # tagged fields
        _Rows([region, amount]),                                        # fields of restricted models
    ])
    withheld = await ai_disclosure.withheld_field_ids(db, [rls_model, filtered_model, plain_model])
    assert withheld == {region, amount}

    db.execute = AsyncMock(side_effect=[_Rows([]), _Rows([(plain_model, {})]), _Rows([])])
    assert await ai_disclosure.withheld_field_ids(db, [plain_model]) == set()
    assert db.execute.await_count == 3  # no restricted model: nothing more is withheld


@pytest.mark.asyncio
async def test_row_restricted_model_gives_no_example_values_of_any_dimension():
    """Bug-11304 (owner decision 2026-10-13, replacing the exception of
    2026-10-09): the stored values come from the whole table, so on a
    row-restricted model the planner gets no example value of any dimension,
    whether or not a restriction is declared on it. Ranges and the null share
    stay withheld as before.
    """
    model_id, column = uuid.uuid4(), uuid.uuid4()
    db = MagicMock()
    db.execute = AsyncMock()
    with patch.object(A, "row_restricted_model_ids", AsyncMock(return_value={model_id})):
        hints = await A._load_dimension_value_hints(
            db, model_id, {"country": column}, max_distinct=50,
        )

    from .test_planner_inputs import _bundle, _profile
    bundle = await _bundle(_profile(
        dimension_names=["country"], filterable_where_names=["country"],
        dimension_value_hints=hints,
    ))
    assert "country" in bundle.user
    assert "Source statistics (use for WHERE filter value matching)" not in bundle.system + bundle.user
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_unrestricted_model_keeps_its_example_values():
    column = uuid.uuid4()
    rows = [(column, [{"value": "GB"}], 1, 0.4, "GB", "GB", None, None, None)]
    db = MagicMock()
    db.execute = AsyncMock(return_value=_Rows(rows))
    with patch.object(A, "tagged_column_ids", AsyncMock(return_value=set())), \
         patch.object(A, "row_restricted_model_ids", AsyncMock(return_value=set())):
        hints = await A._load_dimension_value_hints(
            db, uuid.uuid4(), {"country": column}, max_distinct=50,
        )
    assert hints["country"].null_ratio == 0.4
    assert hints["country"].values == ["GB"] and hints["country"].min_value == "GB"
    from .test_planner_inputs import _bundle, _profile
    bundle = await _bundle(_profile(
        dimension_names=["country"], filterable_where_names=["country"],
        dimension_value_hints=hints,
    ))
    assert "values: GB" in bundle.user
    assert "values: GB" not in bundle.system


def test_no_invented_value_reaches_the_prompt():
    """The invented format examples are gone with the rule they served."""
    from pathlib import Path
    from shared.semantic import ai_disclosure

    assert not hasattr(ai_disclosure, "illustrative_examples")
    assert "invented" not in Path(A.__file__).read_text(encoding="utf-8")
