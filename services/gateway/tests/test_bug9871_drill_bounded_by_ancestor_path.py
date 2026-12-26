"""Bug-9871 -- a hierarchy drill was bounded by the parent's own key only.

Expanding [Month].&[{YEAR}]&[{MONTH}] asked the preview for children of parent_key
"9" and got every day of every September in the calendar (300 rows on the
demo model). The drill must carry the keys of the levels above the parent
(root first) so the preview bounds it by the full ancestor path. This guard
pins the gateway side: every parent-bounded preview call passes
``ancestor_keys`` derived from the canonical member unique name.
"""

from __future__ import annotations

from datetime import date, datetime
from uuid import UUID

import pytest

from shared.typed_member_ref import encode_member_key_token
from src.dax import xmla_server
from src.dax.cube_model import hierarchy_unique_name_for
from src.dax.mdschema import _rows_members
from src.dax.member_uname import AmbiguousMemberKeyPath, canonical_member_uname, escape_member_key
from src.dax.xmla_server import _load_hierarchy_member_data

DIMENSION = {
    "name": "business_date Calendar",
    "source": "hierarchy",
    "hierarchy_id": "h-cal",
    "levels": [
        {"name": "Year", "ordinal": 0},
        {"name": "Month", "ordinal": 1},
        {"name": "Day", "ordinal": 2},
    ],
}
HIER = hierarchy_unique_name_for(DIMENSION)
YEAR = escape_member_key("2025", for_unique_name=True)
MONTH = escape_member_key("9", for_unique_name=True)
DAY = escape_member_key(date(2025, 9, 1))


@pytest.mark.parametrize("legacy_depth", [0, 1])
def test_rowset_resolves_legacy_local_timestamps_from_visible_siblings(legacy_depth):
    """Bug-16773: Rowset restoration resolves each untyped segment among siblings."""
    early = datetime.fromisoformat("2026-11-01T01:30:00-04:00")
    late = datetime.fromisoformat("2026-11-01T01:30:00-05:00")
    selected = [late, late]
    other = selected.copy()
    other[legacy_depth] = early
    tokens = [escape_member_key(key) for key in selected]
    tokens[legacy_depth] = "2026-11-01 01:30:00"
    restrictions = {
        "MEMBER_UNIQUE_NAME": [f"{HIER}.[Month].&[{tokens[0]}]&[{tokens[1]}]"],
        "TREE_OP": ["8"],
    }

    def preview_row(path, caption):
        return {"name": caption, "caption": caption,
                "value_path": [key.isoformat() for key in path],
                "value_path_types": ["timestamp"] * len(path)}

    root = preview_row(selected[:1], "Selected root")
    leaf = preview_row(selected, "Selected leaf")
    levels = {0: [root], 1: [leaf]}
    member_data = {HIER: {"members_by_level": levels, "levels": ["Year", "Month", "Day"]}}

    row, = _rows_members("m", [], [DIMENSION], restrictions, member_data)
    assert row["MEMBER_UNIQUE_NAME"] == canonical_member_uname(HIER, "Month", selected, is_multi_level=True)
    assert row["MEMBER_CAPTION"] == "Selected leaf"

    # An ambiguous ancestor must be refused even with no child under it
    # matching the rest of the saved path.
    levels[legacy_depth].append(preview_row(other[:legacy_depth + 1], "Other member"))
    with pytest.raises(AmbiguousMemberKeyPath, match="typed unique name"):
        _rows_members("m", [], [DIMENSION], restrictions, member_data)


def _capture(calls):
    async def fake(**kwargs):
        calls.append(kwargs)
        level = kwargs["expand_level"]
        name, key = (("Year", "2025"), ("Month", "9"), ("Day", date(2025, 9, 1)))[level]
        return {"members": [
            {"value": key, "value_present": True, "level_name": name},
        ]}
    return fake


@pytest.mark.asyncio
async def test_children_drill_passes_the_ancestor_keys_above_the_parent(monkeypatch):
    calls: list = []
    monkeypatch.setattr(xmla_server, "get_hierarchy_preview", _capture(calls))
    await _load_hierarchy_member_data(
        model_id="m", project_id="p", dimension=DIMENSION, tenant_slug="t", jwt_token="j",
        restrictions={"MEMBER_UNIQUE_NAME": [f"{HIER}.[Month].&[{YEAR}]&[{MONTH}]"], "TREE_OP": ["1"]},
    )
    assert calls[-1]["parent_key"] == "9"
    assert calls[-1]["ancestor_keys"] == ["2025"]
    assert calls[-1]["expand_level"] == 2


@pytest.mark.asyncio
async def test_self_request_child_load_passes_the_ancestor_keys(monkeypatch):
    """Bug-9870's self-row child load shares the primitive and the exposure."""
    calls: list = []
    monkeypatch.setattr(xmla_server, "get_hierarchy_preview", _capture(calls))
    await _load_hierarchy_member_data(
        model_id="m", project_id="p", dimension=DIMENSION, tenant_slug="t", jwt_token="j",
        restrictions={"MEMBER_UNIQUE_NAME": [f"{HIER}.[Month].&[{YEAR}]&[{MONTH}]"], "TREE_OP": ["8"]},
    )
    assert calls[-1]["parent_key"] == "9"
    assert calls[-1]["ancestor_keys"] == ["2025"]


@pytest.mark.asyncio
async def test_siblings_drill_passes_the_ancestors_above_the_shared_parent(monkeypatch):
    calls: list = []
    monkeypatch.setattr(xmla_server, "get_hierarchy_preview", _capture(calls))
    await _load_hierarchy_member_data(
        model_id="m", project_id="p", dimension=DIMENSION, tenant_slug="t", jwt_token="j",
        restrictions={"MEMBER_UNIQUE_NAME": [f"{HIER}.[Day].&[{YEAR}]&[{MONTH}]&[{DAY}]"], "TREE_OP": ["4"]},
    )
    assert calls[-1]["parent_key"] == "9"
    assert calls[-1]["ancestor_keys"] == ["2025"]
    assert calls[-1]["expand_level"] == 2


@pytest.mark.asyncio
async def test_first_level_children_carry_no_ancestor_keys(monkeypatch):
    calls: list = []
    monkeypatch.setattr(xmla_server, "get_hierarchy_preview", _capture(calls))
    await _load_hierarchy_member_data(
        model_id="m", project_id="p", dimension=DIMENSION, tenant_slug="t", jwt_token="j",
        restrictions={"MEMBER_UNIQUE_NAME": [f"{HIER}.[Year].&[{YEAR}]"], "TREE_OP": ["1"]},
    )
    assert calls[-1]["parent_key"] == "2025"
    assert calls[-1]["ancestor_keys"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("tree_op, selected_level, selected_keys", [
    ("1", "Day", (9, "2025-09-01")),
    ("2", "Year", ()),
    ("4", "Month", (10,)),
    ("8", "Month", (9,)),
    ("9", "Month", (9,)),
    ("16", "Day", (9, "2025-09-01")),
    ("32", "Year", ()),
])
@pytest.mark.parametrize("ambiguous", [False, True])
@pytest.mark.parametrize("ancestor, value_type", [
    (2025, None),
    (date(2025, 9, 1), "date"),
    (UUID("55296828-3428-481d-a212-db39bc6fbb03"), "uuid"),
])
async def test_discover_resolves_legacy_parent_before_looking_at_typed_child(
    monkeypatch, tree_op, selected_level, selected_keys, ambiguous, ancestor, value_type,
):
    """Equivalent paths navigate identically, while untyped ambiguities fail."""
    requests = []

    async def preview(**request):
        requests.append(request)
        level = request["expand_level"]
        if level == 0:
            assert request.get("parent_key") is None
            rows = [{
                "value": str(ancestor) if value_type else ancestor, "value_type": value_type,
                "value_present": True, "level_name": "Year",
            }]
            if ambiguous:
                rows.append({"value": str(ancestor), "value_present": True, "level_name": "Year"})
            return {"members": rows}
        if level == 1:
            assert request["parent_key"] == ancestor
            return {"members": [
                {"value": key, "value_present": True, "level_name": "Month", "caption": caption}
                for key, caption in ((10, "October"), (9, "September"))
            ]}
        assert request["ancestor_keys"] == [ancestor]
        assert request["parent_key"] == 9
        return {"members": [{"value": "2025-09-01", "value_present": True, "level_name": "Day"}]}

    monkeypatch.setattr(xmla_server, "get_hierarchy_preview", preview)
    mixed = f"{HIER}.[Month].&[{ancestor}]&[{escape_member_key(9)}]"
    legacy = f"{HIER}.[Month].&[{ancestor}]&[9]"
    typed_parent = f"{HIER}.[Month].&[{escape_member_key(ancestor)}]&[9]"
    canonical = canonical_member_uname(HIER, "Month", (ancestor, 9), is_multi_level=True)

    async def discover(reference, *, restrict_name=False, result_level=None):
        restrictions = {"MEMBER_UNIQUE_NAME": [reference], "TREE_OP": [tree_op]}
        if restrict_name:
            restrictions["MEMBER_NAME"] = ["9"]
        if result_level:
            restrictions["LEVEL_UNIQUE_NAME"] = [f"{HIER}.[{result_level}]"]
        data = await _load_hierarchy_member_data(
            model_id="m", project_id="p", dimension=DIMENSION, tenant_slug="t", jwt_token="j",
            persona_id="report-persona", restrictions=restrictions,
        )
        return _rows_members("m", [], [DIMENSION], restrictions, {HIER: data}), data

    if ambiguous:
        for reference in (mixed, legacy):
            with pytest.raises(AmbiguousMemberKeyPath, match="ambiguous"):
                await discover(reference)
        assert [request["expand_level"] for request in requests] == [0, 0]
        if tree_op in ("1", "8", "9"):
            members, _ = await discover(canonical)
            expected = canonical if tree_op != "1" else canonical_member_uname(
                HIER, "Day", (ancestor, 9, "2025-09-01"), is_multi_level=True,
            )
            assert members[0]["MEMBER_UNIQUE_NAME"] == expected
            assert (await discover(typed_parent))[0] == members
    else:
        members, data = await discover(mixed)
        expected = canonical_member_uname(
            HIER, selected_level, (ancestor, *selected_keys), is_multi_level=True,
        )
        names = [row["MEMBER_UNIQUE_NAME"] for row in members]
        if tree_op == "4":
            assert set(names) == {
                canonical_member_uname(HIER, "Month", (ancestor, 9), is_multi_level=True),
                expected,
            }
        elif tree_op == "9":
            assert names == [
                expected,
                canonical_member_uname(
                    HIER, "Day", (ancestor, 9, "2025-09-01"), is_multi_level=True,
                ),
            ]
        elif tree_op == "32":
            assert names == [f"{HIER}.[All]", expected]
        else:
            assert names == [expected]
        if tree_op in ("1", "8", "9"):
            for reference in (canonical, legacy, mixed, typed_parent):
                if reference != mixed:
                    assert (await discover(reference))[0] == members
                assert (await discover(reference, restrict_name=True))[0] == members
                if tree_op == "1":
                    assert (await discover(reference, restrict_name=True, result_level="Day"))[0] == members
        if tree_op in ("8", "9"):
            origin = members[0]
            assert origin["MEMBER_CAPTION"] == "September"
            assert origin["MEMBER_ORDINAL"] == "1"
            assert origin["CHILDREN_CARDINALITY"] == "1"
            assert origin["PARENT_UNIQUE_NAME"] == canonical_member_uname(
                HIER, "Year", (ancestor,), is_multi_level=True,
            )
        if tree_op == "2":
            # The rowset can also receive preview rows without a previously
            # resolved filter. It must still emit the governed parent's key.
            data.pop("resolved_filter_key_path")
            restrictions = {"MEMBER_UNIQUE_NAME": [mixed], "TREE_OP": [tree_op]}
            assert _rows_members("m", [], [DIMENSION], restrictions, {HIER: data}) == members
        if tree_op == "9":
            text_token = encode_member_key_token(str(ancestor), force_typed=True)
            wrong_ancestor = f"{HIER}.[Month].&[{text_token}]&[{escape_member_key(9)}]"
            wrong_level = canonical_member_uname(HIER, "Other", (ancestor, 9), is_multi_level=True)
            wrong_leaf = canonical_member_uname(HIER, "Month", (ancestor, "9"), is_multi_level=True)
            assert (await discover(wrong_ancestor))[0] == []
            assert (await discover(wrong_level))[0] == []
            assert (await discover(wrong_leaf))[0] == []
    assert all(request["persona_id"] == "report-persona" for request in requests)
