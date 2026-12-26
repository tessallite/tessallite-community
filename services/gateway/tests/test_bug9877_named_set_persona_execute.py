"""Bug-9877 — XMLA Discover and Execute agree on named-set persona visibility.

Audit rows A19/A20. MDSCHEMA_SETS must advertise exactly the sets model-service
returns as bindable for the persona, and Execute must REFUSE a reference to a
set that does not bind rather than leaving it un-inlined (which rendered an
empty axis — the deceptive-empty failure Bug-7254 already rejected).
"""
from __future__ import annotations

import pytest
from defusedxml import ElementTree as ET

from src.dax.mdschema import _rows_sets
from src.dax.xmla_server import _mdx_references_named_set


def _set(name: str, persona_visible=None) -> dict:
    row = {
        "name": name,
        "expression": f"TopCount([customer].Members, 5, [Measures].[{name}])",
        "list_type": "advanced_mdx",
    }
    if persona_visible is not None:
        row["persona_visible"] = persona_visible
    return row


class TestDiscoverExcludesHiddenSets:
    def test_bug9877_mdschema_sets_omits_a_set_that_does_not_bind(self):
        rows = _rows_sets(
            "modely",
            [_set("Visible", True), _set("Hidden", False)],
            [],
        )
        names = {r["SET_NAME"] for r in rows}
        assert "Visible" in names
        assert "Hidden" not in names

    def test_bug9877_unflagged_sets_are_still_advertised(self):
        rows = _rows_sets("modely", [_set("Plain")], [])
        assert {r["SET_NAME"] for r in rows} == {"Plain"}


class TestExecuteDetectsAReference:
    def test_bug9877_bracketed_reference_is_detected(self):
        mdx = "SELECT {[Measures].[m]} ON 0, {[Top Customers]} ON 1 FROM [modely]"
        assert _mdx_references_named_set(mdx, "Top Customers")

    def test_bug9877_bare_reference_is_detected(self):
        mdx = "SELECT {[Measures].[m]} ON 0, TopCustomers ON 1 FROM [modely]"
        assert _mdx_references_named_set(mdx, "TopCustomers")

    def test_bug9877_cube_name_after_from_is_not_a_set_reference(self):
        mdx = "SELECT {[Measures].[m]} ON 0 FROM [modely]"
        assert not _mdx_references_named_set(mdx, "modely")

    def test_bug9877_a_hierarchy_path_is_not_a_set_reference(self):
        mdx = "SELECT {[customer].[customer].Members} ON 1 FROM [modely]"
        assert not _mdx_references_named_set(mdx, "customer")

    def test_bug9877_unreferenced_set_is_not_detected(self):
        mdx = "SELECT {[Measures].[m]} ON 0 FROM [modely]"
        assert not _mdx_references_named_set(mdx, "Top Customers")

    def test_bug9877_names_in_comments_and_string_data_are_not_references(self):
        mdx = (
            'SELECT {"Top Customers"} ON 0 FROM [modely] '
            '/* [Top Customers] */'
        )
        assert not _mdx_references_named_set(mdx, "Top Customers")

    def test_bug9877_local_set_declaration_is_not_a_saved_set_reference(self):
        from src.dax.xmla_server import _inline_named_sets

        mdx = (
            "WITH SET [Top Customers] AS '{[customer].[customer].Members}' "
            "SELECT {[Measures].[m]} ON 0 FROM [modely]"
        )
        saved = [{
            "name": "Top Customers",
            "expression": "{[elsewhere].[elsewhere].Members}",
            "list_type": "advanced_mdx",
        }]
        assert not _mdx_references_named_set(mdx, "Top Customers")
        assert _inline_named_sets(mdx, saved) == mdx


@pytest.mark.parametrize("layout", [
    "[{name}] ON 1 FROM [modely]",
    "{name} ON 1 FROM [modely]",
    "Union([{name}], [Region].[Region].Members) ON 1 FROM [modely]",
    "Union([Region].[Region].Members, [{name}]) ON 1 FROM [modely]",
    "Union([Region].[Region].Members, {name}) ON 1 FROM [modely]",
    "FROM [modely] WHERE [{name}]",
    "FROM [modely] WHERE (Aggregate({name}))",
])
async def test_execute_refuses_unavailable_and_absent_set_references_identically(monkeypatch, layout):
    from src.dax import xmla_server as xs

    async def model_id(*args, **kwargs):
        return "model-1", "proj-1", {"id": "restricted"}, None

    async def model_slug(*args, **kwargs):
        return "modely"

    async def metadata(**kwargs):
        return [{"name": "Revenue", "default_agg": "sum"}], [{"name": "Region"}], []

    async def catalogue(*args, **kwargs):
        if kwargs.get("include_persona_hidden"):
            return [_set("WithheldSet", False)]
        return []

    async def source_query(**kwargs):
        pytest.fail("Unresolved saved-set references reached query execution")

    monkeypatch.setattr(xs, "_resolve_model_id", model_id)
    monkeypatch.setattr(xs, "_resolve_model_slug", model_slug)
    monkeypatch.setattr(xs, "_load_model_metadata_cached", metadata)
    monkeypatch.setattr(xs, "get_model_named_sets", catalogue)
    monkeypatch.setattr(xs, "execute_query", source_query)

    faults = []
    for name in ("WithheldSet", "AbsentSet"):
        expression = layout.format(name=name)
        separator = " " if expression.startswith("FROM") else ", "
        statement = f"SELECT {{[Measures].[Revenue]}} ON 0{separator}{expression}"
        method = ET.fromstring(
            f"<Execute><Command><Statement>{statement}</Statement></Command>"
            "<Properties><PropertyList><Catalog>model_1</Catalog></PropertyList></Properties></Execute>"
        )
        response = await xs._handle_execute(method, tenant_slug="acme", jwt_token="tok")
        fault = ET.fromstring(response.body).find(".//{*}faultstring")
        assert fault is not None
        # The refusal names the set as the statement writes it (2d754aaf9).
        faults.append(fault.text.replace(name, "selected set"))
    assert faults[0] == faults[1]
