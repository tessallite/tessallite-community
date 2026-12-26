"""Which recorded workload a definition change affects."""
import copy
import uuid

import pytest

from shared.model_change_impact import model_change_impact
from shared.tests.workload_fixtures import (
    conformed_workload_snapshots, joined_population_snapshot, shared_dimension_population_snapshot,
)


def _id(label: str) -> str:
    """A snapshot column id: the label's deterministic UUID (ids are typed by their UUID column)."""
    return str(uuid.uuid5(uuid.NAMESPACE_OID, label))


@pytest.mark.parametrize("change", ["repoint", "rename", "remove", "add_collision", "native_collision",
                                   "hierarchy_collision", "backing", "description", "order"])
def test_conformed_name_impact_tracks_group_bindings_and_namespace(change):
    """Bug-12098: conformed aliases share the ordinary definition-impact owner."""
    base = {"model": {"id": "model"}, "tables": [{"id": "sales", "table_type": "fact"}],
            "columns": [{"id": "region_col", "model_table_id": "sales"}],
            "dimensions": [{"id": "region", "name": "region", "source_column_id": "region_col"}],
            "measures": [{"id": "revenue", "name": "revenue", "source_column_id": "amount"}]}
    old, repointed = conformed_workload_snapshots(base)
    new = copy.deepcopy(old)
    identity = new["conformed_dimensions"][0]
    if change == "repoint":
        new = repointed
    elif change == "rename":
        identity["name"] = "location"
    elif change == "remove":
        identity["bindings"].pop(0)
    elif change == "add_collision":
        old["conformed_dimensions"] = []
        new = repointed
    elif change == "native_collision":
        old["conformed_dimensions"][0]["name"] = identity["name"] = "location"
        new["dimensions"].append({**new["dimensions"][1], "id": "new_field", "name": "location"})
    elif change == "hierarchy_collision":
        old["conformed_dimensions"][0]["name"] = identity["name"] = "location"
        new["hierarchies"] = [{"id": "geography", "name": "Geography", "levels": [
            {"id": "location", "name": "location", "ordinal": 0,
             "key_attribute_source": "physical_column", "key_attribute_id": new["columns"][-3]["id"]},
        ]}]
    elif change == "backing":
        new["columns"][-4]["data_type"] = "integer"
    elif change == "description":
        identity["description"] = "Display only"
        identity["bindings"][0]["description"] = "Display only"
    else:
        identity["bindings"].reverse()
    impact = model_change_impact(old, new)
    # A changed backing field reaches every group bound to it.
    group = str(old["conformed_dimensions"][0]["bindings"][0]["fact_group_id"]) if old["conformed_dimensions"] else None
    expected = ({} if change in {"description", "order"} else
                {"region": None, "location": None} if change == "rename" else
                {"location": None} if change in {"native_collision", "hierarchy_collision"} else
                {"region": None} if change == "add_collision" else
                {"region": frozenset(str(b["fact_group_id"]) for b in old["conformed_dimensions"][0]["bindings"])}
                if change == "backing" else {"region": frozenset({group})})
    assert impact.conformed_groups == expected
    if change in {"repoint", "remove", "backing"}:
        # Another group's queries on the same shared name keep their demand.
        assert impact.conformed_affected(["Region"], group)
        assert impact.conformed_affected(["region"], None)
        assert not impact.conformed_affected(["region"], "another-group")
    assert not impact.conformed_affected(["country"], group)



@pytest.mark.parametrize("change", ["table", "source", "join_column", "description"])
@pytest.mark.parametrize("mandatory", [False, True])
def test_bug11996_unchanged_join_depends_on_its_physical_inputs(change, mandatory):
    old = joined_population_snapshot()
    if not mandatory:
        old["joins"][0]["population_participation"] = "preserve_base_rows"
    new = copy.deepcopy(old)
    if change == "table":
        new["tables"][2]["physical_name"] = "replacement_lookup"
    elif change == "source":
        new["data_sources"][0]["default_schema"] = "replacement_schema"
    elif change == "join_column":
        new["columns"][2]["data_type"] = "numeric"
    else:
        new["tables"][2]["description"] = "A display-only update"
    impact = model_change_impact(old, new)
    assert impact.names_affected([], ["revenue"]) == (mandatory and change != "description")
    assert not impact.names_affected([], ["on_hand"])
    assert impact.trace_affected({"source_join_ids": ["lookup_join"]}) == (change != "description")
    assert not impact.trace_affected({"source_join_ids": []})


@pytest.mark.parametrize("change", ["fact", "membership", "lookup", "description"])
@pytest.mark.parametrize("measures", [["__row_count"], []])
def test_population_only_queries_keep_the_selected_fact_group(change, measures):
    old = shared_dimension_population_snapshot()
    new = copy.deepcopy(old)
    if change == "fact":
        new["tables"][0]["physical_name"] = "replacement_sales"
    elif change == "lookup":
        new["tables"][2]["physical_name"] = "replacement_lookup"
    elif change == "membership":
        new["fact_groups"][0]["table_bindings"].pop()
    else:
        new["fact_groups"][0]["description"] = "Display only"
    impact = model_change_impact(old, new)
    assert not impact.names_affected([], ["__row_count"])
    assert not impact.names_affected(["region"], [])
    for group in ["sales_group", "stock_group"]:
        assert impact.trace_affected({"source_join_ids": [], "resolved_measures": measures,
                                      "fact_group_id": group}) == (group == "sales_group" and change != "description")
    assert not impact.trace_affected({"source_join_ids": [], "resolved_measures": ["on_hand"],
                                      "fact_group_id": "sales_group"})


@pytest.mark.parametrize("change", ["hierarchy", "level", "same_backing", "flat_shadow", "unrelated"])
def test_bug11998_namespace_changes_affect_only_prior_changed_bindings(change):
    year = {"id": "year_level", "name": "Year", "ordinal": 0,
            "key_attribute_source": "physical_column", "key_attribute_id": _id("year_column")}
    old = {"hierarchies": [{"id": "calendar", "name": "Calendar", "levels": [year]}]}
    if change == "level":
        old["hierarchies"].append({"id": "fiscal", "name": "Fiscal", "levels": []})
    new = copy.deepcopy(old)
    added = {**year, "id": "fiscal_level", "key_attribute_id": _id("fiscal_column")}
    if change == "same_backing":
        added["key_attribute_id"] = year["key_attribute_id"]
    if change == "unrelated":
        added["name"] = "Quarter"
    if change == "flat_shadow":
        new["dimensions"] = [{"id": "flat", "name": "Year", "source_column_id": _id("fiscal_column")}]
    elif change == "level":
        new["hierarchies"][1]["levels"].append(added)
    else:
        new["hierarchies"].append({"id": "fiscal", "name": "Fiscal", "levels": [added]})
    impact = model_change_impact(old, new)
    assert impact.names_affected(["Year"], []) == (change != "unrelated")
    assert not impact.names_affected(["Calendar.Year"], [])


@pytest.mark.parametrize("change", ["allow_list", "defaults", "restriction", "tag_columns", "deleted", "row_security"])
def test_access_changes_affect_no_recorded_workload(change):
    """Demand is judged against the deployed model, never per persona (constitution 4.13)."""
    old = {"personas": [{"id": "p", "name": "Analyst", "included_measure_ids": ["m1", "m2"]}],
           "data_tags": [{"id": "tag", "column_ids": ["c"]}],
           "persona_tag_restrictions": [{"persona_id": "p", "data_tag_id": "tag"}]}
    new = copy.deepcopy(old)
    if change == "allow_list":
        new["personas"][0]["included_measure_ids"] = ["m1"]
    elif change == "defaults":
        new["personas"][0]["default_filters"] = {"region": "E"}
    elif change == "restriction":
        new["persona_tag_restrictions"] = []
    elif change == "tag_columns":
        new["data_tags"][0]["column_ids"] = ["c", "d"]
    elif change == "deleted":
        new["personas"] = []
    else:
        new["row_security_rules"] = [{"id": "r", "is_enabled": True, "predicate_expression": "region = 'E'"}]
    assert model_change_impact(old, new).is_empty
