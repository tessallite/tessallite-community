from uuid import uuid4

import pytest

from shared.model_snapshot.differ import diff_snapshots
from shared.model_snapshot.import_contracts import SnapshotSchemaError


def _snap(tables=None, dimensions=None, measures=None):
    return {
        "tables": tables or [],
        "dimensions": dimensions or [],
        "measures": measures or [],
        "joins": [],
        "hierarchies": [],
        "aggregates": [],
        "pockets": [],
        "personas": [],
    }


def test_no_diff_when_identical():
    snap = _snap(tables=[{"id": "t1", "alias": "sales"}])
    result = diff_snapshots(snap, snap)
    assert result["tables"]["added"] == []
    assert result["tables"]["removed"] == []
    assert result["tables"]["changed"] == []


def test_added_table_detected():
    old = _snap(tables=[])
    new = _snap(tables=[{"id": "t1", "alias": "sales", "display_name": "Sales"}])
    result = diff_snapshots(old, new)
    assert len(result["tables"]["added"]) == 1
    assert result["tables"]["added"][0]["alias"] == "sales"


def test_removed_dimension_detected():
    old = _snap(dimensions=[{"id": "d1", "slug": "region"}])
    new = _snap(dimensions=[])
    result = diff_snapshots(old, new)
    assert len(result["dimensions"]["removed"]) == 1
    assert result["dimensions"]["removed"][0]["slug"] == "region"


def test_added_or_removed_named_set_reports_the_version_certification():
    """Bug-16799: Version comparison shows the effective certification."""
    set_id = str(uuid4())
    saved = {"id": set_id, "name": "Sales", "certification_status": "certified"}
    reverted = {
        "named_sets": [saved],
        "named_set_revert_certification": {set_id: "deprecated"},
    }
    assert diff_snapshots({}, reverted)["named_sets"]["added"][0]["certification_status"] == "deprecated"
    assert diff_snapshots(reverted, {})["named_sets"]["removed"][0]["certification_status"] == "deprecated"
    assert saved["certification_status"] == "certified"


def test_changed_measure_detected():
    old = _snap(measures=[{"id": "m1", "name": "revenue", "default_aggregation": "sum"}])
    new = _snap(measures=[{"id": "m1", "name": "revenue", "default_aggregation": "avg"}])
    result = diff_snapshots(old, new)
    assert len(result["measures"]["changed"]) == 1
    ch = result["measures"]["changed"][0]
    assert ch["display_label"] == "revenue"
    assert "default_aggregation" in ch["changes"]
    assert ch["changes"]["default_aggregation"] == {"from": "sum", "to": "avg"}


def test_translation_labels_follow_the_target_in_each_version():
    def translation(key, kind, ref, text, field="display_name"):
        return {"id": key, "entity_type": kind, "entity_id": ref, "field_name": field,
                "locale": "fr", "translated_text": text}

    def version(text):
        return {
            "model": {"id": "m", "display_name": "Sales"},
            "measures": [{"id": "g", "name": "Gross Revenue"}, {"id": "n", "name": "Net Revenue"}],
            "entity_translations": [
                translation("first", "measure", "g", text),
                translation("second", "measure", "n", text),
                translation("model", "model", "m", text),
            ],
        }

    old, new = version("before"), version("after")
    old["dimensions"] = [{"id": "d", "name": "Territory"}]
    new["dimensions"] = [{"id": "d", "name": "Region"}]
    new["glossary_entries"] = [{"id": "entry-ref", "term": "Margin"}]
    old["entity_translations"].append(translation("removed", "dimension", "d", "Zone"))
    new["entity_translations"].append(translation("added", "glossary_entry", "entry-ref", "Marge", "term"))
    old["entity_translations"].append(translation("missing", "glossary_entry", "entry-ref", "Ancien", "term"))

    diff = diff_snapshots(old, new)["entity_translations"]
    labels = {row["id"]: row["display_label"] for rows in diff.values() for row in rows}
    for key, name in (("first", "Gross Revenue"), ("second", "Net Revenue"), ("model", "Sales")):
        assert all(part in labels[key] for part in (name, "display_name", "fr"))
    assert "Territory" in labels["removed"]
    assert "Margin" in labels["added"]
    assert "entry-ref" in labels["missing"] and "Margin" not in labels["missing"]


def test_every_changed_item_is_named_not_identified():
    """Bug-14738: the version comparison names hierarchies, columns, glossary
    entries and joins, resolving rows that only reference other objects."""
    t_orders, t_customers = str(uuid4()), str(uuid4())
    c_key, c_id = str(uuid4()), str(uuid4())
    hierarchy, entry, join = str(uuid4()), str(uuid4()), str(uuid4())

    def version(label: str) -> dict:
        return {
            "tables": [
                {"id": t_orders, "alias": "orders", "display_name": "Orders"},
                {"id": t_customers, "alias": "customers", "display_name": "Customers"},
            ],
            "columns": [
                {"id": c_key, "model_table_id": t_orders, "column_name": "customer_id", "description": label},
                {"id": c_id, "model_table_id": t_customers, "column_name": "id"},
            ],
            "hierarchies": [{"id": hierarchy, "name": "Fiscal Calendar", "description": label}],
            "glossary_entries": [{"id": entry, "term": "Net Revenue", "definition": label}],
            "joins": [{
                "id": join, "left_table_id": t_orders, "right_table_id": t_customers,
                "left_column_id": c_key, "right_column_id": c_id, "join_type": label,
            }],
        }

    result = diff_snapshots(version("before"), version("after"))
    labels = {
        category: [row["display_label"] for row in result[category]["changed"]]
        for category in ("columns", "hierarchies", "glossary_entries", "joins")
    }
    assert labels == {
        "columns": ["Orders.customer_id"],
        "hierarchies": ["Fiscal Calendar"],
        "glossary_entries": ["Net Revenue"],
        "joins": ["Orders.customer_id ↔ Customers.id"],
    }
    removed = diff_snapshots(version("x"), {})["hierarchies"]["removed"]
    assert [row["display_label"] for row in removed] == ["Fiscal Calendar"]


def test_query_and_shared_calculation_edits_are_distinct_from_result_refreshes():
    query = {"id": "q", "name": "sales", "display_name": "Daily sales", "row_cap": 50}
    program = {"id": "p", "name": "Margin", "semantic_program": {"scale": 2}}
    old = {"named_queries": [query], "semantic_programs": [program]}
    refreshed = {**query, "artifact": {"status": "fresh"}}
    assert not diff_snapshots(old, {"named_queries": [refreshed]})["named_queries"]["changed"]
    new = {
        "named_queries": [{**refreshed, "row_cap": 100}],
        "semantic_programs": [{**program, "semantic_program": {"scale": 3}}],
    }
    diff = diff_snapshots(old, new)
    assert diff["named_queries"]["changed"] == [{
        "id": "q", "display_label": "Daily sales", "changes": {"row_cap": {"from": 50, "to": 100}},
    }]
    calculation, = diff["semantic_programs"]["changed"]
    assert calculation["display_label"] == "Margin"
    assert calculation["changes"]["semantic_program"] == {"from": {"scale": 2}, "to": {"scale": 3}}
    assert diff_snapshots({}, new)["semantic_programs"]["added"][0]["display_label"] == "Margin"
    assert diff_snapshots(old, {})["named_queries"]["removed"][0]["display_label"] == "Daily sales"


def test_restrictions_match_both_keys_and_use_names_from_the_corresponding_version():
    unchanged = {"persona_id": "sales", "data_tag_id": "pay"}
    old = {
        "personas": [{"id": "sales", "name": "Sales"}],
        "data_tags": [{"id": "pay", "tag_name": "Pay"}, {"id": "tax", "tag_name": "Tax"}],
        "persona_tag_restrictions": [unchanged, {"persona_id": "sales", "data_tag_id": "tax"}],
    }
    new = {
        "personas": [*old["personas"], {"id": "ops", "name": "Operations"}],
        "data_tags": [{"id": "pay", "tag_name": "Salary"}],
        "persona_tag_restrictions": [{"persona_id": "ops", "data_tag_id": "pay"}, unchanged],
    }
    diff = diff_snapshots(old, new)["persona_tag_restrictions"]
    assert [row["display_label"] for row in diff["removed"]] == ["Sales / Tax"]
    assert [row["display_label"] for row in diff["added"]] == ["Operations / Salary"]
    assert not diff["changed"]
    assert "id" not in unchanged


def test_incomplete_tag_restriction_cannot_look_like_an_unchanged_version():
    with pytest.raises(SnapshotSchemaError):
        diff_snapshots({}, {"persona_tag_restrictions": [{"persona_id": "sales", "data_tag_id": None}]})


def test_hierarchy_diff_ignores_level_attribute_storage_order_but_reports_role_changes():
    """Bug-14218."""
    first = {"id": str(uuid4()), "role": "display"}
    second = {"id": str(uuid4()), "role": "comparison"}
    hierarchy_id, level_id = str(uuid4()), str(uuid4())

    def snapshot(attributes):
        return {"hierarchies": [{"id": hierarchy_id, "levels": [{"id": level_id, "attributes": attributes}]}]}

    original = snapshot([first, second])
    assert not diff_snapshots(original, snapshot([second, first]))["hierarchies"]["changed"]
    change, = diff_snapshots(
        original, snapshot([second, {**first, "role": "filter"}]),
    )["hierarchies"]["changed"]
    assert change["id"] == hierarchy_id
    assert "levels" in change["changes"]
