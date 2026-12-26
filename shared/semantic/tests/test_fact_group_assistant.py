"""Revival plan Lane 3a: the fact-group and path assistant's structural analysis."""

from shared.semantic.fact_group_assistant import (
    KIND_FACT_IN_TWO_GROUPS,
    KIND_GROUP_NOT_CONNECTED,
    KIND_LINKED_FACTS_SPLIT,
    KIND_SEVERAL_PATHS,
    KIND_SUGGESTED_GROUPS,
    KIND_TABLE_OUTSIDE_GROUP,
    SITUATION_DIRECT_VS_INDIRECT,
    SITUATION_FACT_LOOP,
    SITUATION_ROLES,
    analyse_fact_groups,
    blocking_items,
    suggest_fact_groups,
)


def _t(table_id, kind="dimension"):
    return {"id": table_id, "table_type": kind, "display_name": table_id}


def _j(join_id, left, right, cardinality="many_to_one"):
    return {"id": join_id, "left_table_id": left, "right_table_id": right, "cardinality": cardinality}


def _g(group_id, *members):
    return {"id": group_id, "name": group_id, "table_bindings": [{"model_table_id": m} for m in members]}


def _kinds(items):
    return sorted(item.kind for item in items)


def test_suggestion_links_facts_by_fact_join_and_lists_their_dimensions():
    tables = [_t("f_order", "fact"), _t("f_line", "fact"), _t("f_budget", "fact"),
              _t("d_customer"), _t("d_product"), _t("d_region")]
    joins = [_j("j1", "f_line", "f_order"), _j("j2", "f_order", "d_customer"),
             _j("j3", "f_line", "d_product"), _j("j4", "f_budget", "d_region"),
             _j("j5", "d_customer", "d_region")]
    suggestions = suggest_fact_groups(tables, joins)
    assert [s.fact_table_ids for s in suggestions] == [("f_budget",), ("f_line", "f_order")]
    budget, sales = suggestions
    assert sales.fact_join_ids == ("j1",)
    assert set(sales.member_table_ids) == {"f_order", "f_line", "d_customer", "d_product", "d_region"}
    # Shared dimensions belong to both; another group's fact is never crossed.
    assert set(budget.member_table_ids) == {"f_budget", "d_region", "d_customer"}


def test_single_fact_star_with_fact_only_group_lists_the_missing_dimensions():
    tables = [_t("f", "fact"), _t("d1"), _t("d2")]
    joins = [_j("j1", "f", "d1"), _j("j2", "d1", "d2")]
    items = analyse_fact_groups(tables, joins, [_g("g", "f")])
    outside = [i for i in items if i.kind == KIND_TABLE_OUTSIDE_GROUP]
    assert len(outside) == 1 and outside[0].table_ids == ("d1", "d2")
    assert outside[0].options[0] == {"code": "add_tables", "table_ids": ["d1", "d2"]}
    assert blocking_items(items) == []


def test_no_groups_yields_a_warning_suggestion():
    items = analyse_fact_groups([_t("f", "fact"), _t("d")], [_j("j1", "f", "d")], [])
    assert _kinds(items) == [KIND_SUGGESTED_GROUPS]
    assert items[0].severity == "warning"
    assert items[0].suggestions[0].member_table_ids == ("d", "f")


def test_complete_star_group_has_no_items():
    tables = [_t("f", "fact"), _t("d1"), _t("d2")]
    joins = [_j("j1", "f", "d1"), _j("j2", "f", "d2")]
    assert analyse_fact_groups(tables, joins, [_g("g", "f", "d1", "d2")]) == []


def test_group_with_unlinked_facts_blocks():
    tables = [_t("f1", "fact"), _t("f2", "fact"), _t("d")]
    joins = [_j("j1", "f1", "d"), _j("j2", "f2", "d")]
    items = analyse_fact_groups(tables, joins, [_g("g", "f1", "f2", "d")])
    blocked = blocking_items(items)
    assert [i.kind for i in blocked] == [KIND_GROUP_NOT_CONNECTED]
    assert blocked[0].options[1]["components"] == [["f1"], ["f2"]]


def test_linked_facts_in_two_groups_is_only_noted():
    tables = [_t("f1", "fact"), _t("f2", "fact")]
    items = analyse_fact_groups(tables, [_j("j1", "f1", "f2")], [_g("a", "f1"), _g("b", "f2")])
    linked = [i for i in items if i.kind == KIND_LINKED_FACTS_SPLIT]
    assert len(linked) == 1 and linked[0].severity == "info"
    assert blocking_items(items) == []


def test_two_joins_to_one_dimension_are_roles():
    tables = [_t("f", "fact"), _t("d_date")]
    joins = [_j("j_order", "f", "d_date"), _j("j_ship", "f", "d_date")]
    items = analyse_fact_groups(tables, joins, [_g("g", "f", "d_date")])
    [item] = [i for i in items if i.kind == KIND_SEVERAL_PATHS]
    assert item.situation == SITUATION_ROLES
    assert item.join_ids == ("j_order", "j_ship")
    [pair] = item.path_pairs
    assert (pair.planned, pair.alternative) == (("j_order",), ("j_ship",))
    assert item.options[0]["code"] == "alias_dimension_per_role"


def test_direct_and_indirect_paths_warn_without_blocking_publication():
    tables = [_t("f", "fact"), _t("d_store"), _t("d_region")]
    joins = [_j("j1", "f", "d_region"), _j("j2", "f", "d_store"), _j("j3", "d_store", "d_region")]
    items = analyse_fact_groups(tables, joins, [_g("g", "f", "d_store", "d_region")])
    [item] = [i for i in items if i.kind == KIND_SEVERAL_PATHS]
    assert item.situation == SITUATION_DIRECT_VS_INDIRECT
    assert item.join_ids == ("j1", "j2", "j3")
    # The left-out join opens a second path to both of its ends; both need proof.
    pairs = {p.target_table_id: p for p in item.path_pairs}
    assert (pairs["d_region"].planned, pairs["d_region"].alternative) == (("j1",), ("j2", "j3"))
    assert (pairs["d_store"].planned, pairs["d_store"].alternative) == (("j2",), ("j1", "j3"))
    # Keep direct, remove indirect: the join entering the target on the longer path.
    assert item.options[0] == {"code": "remove_indirect_join", "join_id": "j3"}
    assert item.severity == "warning"
    assert blocking_items(items) == []


def test_loop_among_facts_offers_closing_link_or_split():
    tables = [_t("f_header", "fact"), _t("f_line", "fact"), _t("f_ship", "fact")]
    joins = [_j("j1", "f_line", "f_header"), _j("j2", "f_ship", "f_header"),
             _j("j3", "f_ship", "f_line", "many_to_many")]
    items = analyse_fact_groups(tables, joins, [_g("g", "f_header", "f_line", "f_ship")])
    [loop] = [i for i in items if i.kind == KIND_SEVERAL_PATHS]
    assert loop.situation == SITUATION_FACT_LOOP
    assert loop.join_ids == ("j1", "j2", "j3")
    # Seen from each of the three facts, still one item.
    assert {p.anchor_table_id for p in loop.path_pairs} == {"f_header", "f_line", "f_ship"}
    # The many-to-many link closes the loop; the many-to-one header links stay.
    assert loop.options[0] == {"code": "remove_closing_join", "join_id": "j3", "cardinality": "many_to_many"}


def test_same_fact_in_two_groups_offers_a_fact_alias():
    tables = [_t("f", "fact"), _t("d1"), _t("d2")]
    joins = [_j("j1", "f", "d1"), _j("j2", "f", "d2")]
    items = analyse_fact_groups(tables, joins, [_g("a", "f", "d1"), _g("b", "f", "d2")])
    [item] = [i for i in items if i.kind == KIND_FACT_IN_TWO_GROUPS]
    assert item.severity == "blocking" and item.table_ids == ("f",)
    assert item.options == ({"code": "alias_fact", "table_id": "f", "group_ids": ["b"]},)
    # An explicit alias occurrence in the second group is the accepted shape.
    tables.append({"id": "f_alias", "table_type": "fact", "alias_of_table_id": "f"})
    joins.append(_j("j3", "f_alias", "d2"))
    items = analyse_fact_groups(tables, joins, [_g("a", "f", "d1"), _g("b", "f_alias", "d2")])
    assert [i for i in items if i.kind == KIND_FACT_IN_TWO_GROUPS] == []
