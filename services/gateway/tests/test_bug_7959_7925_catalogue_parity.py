"""Deployment-pinned catalogue descriptions and executable named sets."""
from __future__ import annotations

import pytest

from shared.type_family import source_table_connectors
from src.jdbc.catalogue import _type_oid
from src.dax.mdschema import _rows_measures, _rows_sets
from src.dax.xmla_server import _apply_glossary_descriptions
from src.router_client import _governed_variant_columns


@pytest.mark.asyncio
@pytest.mark.parametrize("connector, stamp_oid, revision_oid", [
    ("sqlserver", 17, 17), ("postgresql", 1114, 25),
])
async def test_configured_catalogue_distinguishes_dates_from_row_versions(connector, stamp_oid, revision_oid):
    snapshot = {
        "data_sources": [{"id": "source", "source_type": "import_placeholder", "project_connection_id": "configured"}],
        "tables": [{"id": "events", "source_id": "source"}],
    }
    declarations = {"registered_at": "smalldatetime", "revision": "rowversion", "stamp": "timestamp"}
    declarations.update(elapsed="string", location="string")
    columns = await _governed_variant_columns(
        model={}, mid="events",
        jwt_token="token", table_name="events", persona={}, include_hidden=False,
        deployed_version_id="published", measures=[], kpis=[], uda_rows={},
        dimensions=[{"id": name, "name": name, "source_column_id": name} for name in declarations],
        column_rows={
            name: {"model_table_id": "events", "data_type": declaration}
            for name, declaration in declarations.items()
        },
        field_surface={"dimensions": set(declarations), "measures": set(), "hierarchies": set()},
        adapter_table_connectors=source_table_connectors(snapshot, {"configured": connector}),
    )
    assert {column["name"]: _type_oid(column["data_type"]) for column in columns} == {
        "registered_at": 1114, "revision": revision_oid, "stamp": stamp_oid,
        "elapsed": 25, "location": 25,
    }


@pytest.mark.asyncio
async def test_served_descriptions_use_only_the_current_governed_overrides():
    measure = {
        "id": "revenue", "name": "Revenue", "description": "Revenue in euros",
        "effective_description": "Mixed attachment definition from the snapshot",
    }
    dimension = {
        "id": "region", "name": "Region", "description": "Reporting region",
        "effective_description": "Ungoverned dimension glossary text",
    }
    surface = {
        "measures": {"revenue"}, "dimensions": {"region"}, "hierarchies": set(),
        "glossary_descriptions": {"dimensions": {"region": "Governed region definition"}},
    }
    columns = await _governed_variant_columns(
        model={}, mid="sales",
        jwt_token="token", table_name="sales", persona={}, include_hidden=False,
        deployed_version_id="published", dimensions=[dimension], measures=[measure],
        kpis=[], column_rows={}, uda_rows={}, field_surface=surface,
    )
    assert {column["name"]: column["description"] for column in columns} == {
        "Region": "Governed region definition", "Revenue": "Revenue in euros",
    }

    _apply_glossary_descriptions([measure], [dimension], surface)
    xmla = _rows_measures("sales", [measure])
    assert "Revenue in euros" in str(xmla)
    assert "Mixed attachment definition" not in str(xmla)
    assert dimension["effective_description"] == "Governed region definition"

    surface["glossary_descriptions"] = {}
    _apply_glossary_descriptions([measure], [dimension], surface)
    assert dimension["effective_description"] is None


@pytest.mark.asyncio
async def test_xmla_catalogue_cache_preserves_deployment_identity_without_caching_glossary(monkeypatch):
    from src.dax import xmla_server

    calls = []

    async def measures(*args, **kwargs):
        calls.append("measures")
        return [{"id": "revenue", "name": "Revenue", "effective_description": "Unscoped description"}]

    async def empty(*args, **kwargs):
        return []

    monkeypatch.setattr(xmla_server, "get_model_measures", measures)
    monkeypatch.setattr(xmla_server, "get_model_dimensions", empty)
    monkeypatch.setattr(xmla_server, "get_model_hierarchies", empty)
    monkeypatch.setattr(xmla_server, "list_all_models_for_tenant", empty)
    scope = dict(model_id="sales", project_id="project", tenant_slug="tenant", jwt_token="token")
    first, _, _ = await xmla_server._load_model_metadata_cached(**scope, deployed_version_id="v1", freshness_key="v1:policy")
    cached, _, _ = await xmla_server._load_model_metadata_cached(**scope, deployed_version_id="v1", freshness_key="v1:policy")
    next_version, _, _ = await xmla_server._load_model_metadata_cached(**scope, deployed_version_id="v2", freshness_key="v2:policy")
    assert all("effective_description" not in result[0] for result in (first, cached, next_version))
    assert len(calls) == 2


class TestMdschemaSetsDiscoveryContract:
    """Verify that MDSCHEMA_SETS only advertises sets that MDX execution
    can actually consume (sql_fixed is filtered out)."""

    def test_sql_fixed_excluded_from_discovery(self):
        named_sets = [
            {
                "name": "TopRegions",
                "display_name": "Top Regions",
                "list_type": "sql_fixed",
                "description": "SQL-only fixed member list",
                "expression": "",
                "display_folder": "",
                "scope": 1,
                "dimensions": "",
                "certification_status": "certified",
            },
        ]
        rows = _rows_sets("TestCatalog", named_sets)
        assert len(rows) == 0, "sql_fixed sets must not appear in MDSCHEMA_SETS"

    def test_mdx_sets_retained_in_discovery(self):
        named_sets = [
            {
                "name": "TopProducts",
                "display_name": "Top Products",
                "list_type": "mdx",
                "description": "MDX set expression",
                "expression": "TopCount([Product].Members, 5, [Measures].[Revenue])",
                "display_folder": "",
                "scope": 1,
                "dimensions": "[Product]",
                "certification_status": "certified",
            },
        ]
        rows = _rows_sets("TestCatalog", named_sets)
        assert len(rows) == 1
        assert rows[0]["SET_NAME"] == "TopProducts"

    def test_mixed_types_only_mdx_retained(self):
        """When the model has both sql_fixed and MDX sets, only MDX sets
        appear in the XMLA discovery catalogue."""
        named_sets = [
            {
                "name": "SQLFixed",
                "display_name": "SQL Fixed",
                "list_type": "sql_fixed",
                "description": "SQL-only",
                "expression": "",
                "display_folder": "",
                "scope": 1,
                "dimensions": "",
            },
            {
                "name": "MDXSet",
                "display_name": "MDX Set",
                "list_type": "mdx",
                "description": "MDX set",
                "expression": "{[Product].[All Products]}",
                "display_folder": "",
                "scope": 1,
                "dimensions": "[Product]",
            },
            {
                "name": "AnotherSQLFixed",
                "display_name": "Another SQL Fixed",
                "list_type": "sql_fixed",
                "description": "Another SQL-only",
                "expression": "",
                "display_folder": "",
                "scope": 1,
                "dimensions": "",
            },
        ]
        rows = _rows_sets("TestCatalog", named_sets)
        names = [r["SET_NAME"] for r in rows]
        assert "MDXSet" in names
        assert "SQLFixed" not in names
        assert "AnotherSQLFixed" not in names
        assert len(rows) == 1

    def test_none_list_type_retained(self):
        """Named sets without a list_type (legacy/MDX default) must still
        appear in discovery."""
        named_sets = [
            {
                "name": "LegacySet",
                "display_name": "Legacy",
                "list_type": None,
                "description": "Legacy MDX set",
                "expression": "{[Region].Members}",
                "display_folder": "",
                "scope": 1,
                "dimensions": "[Region]",
            },
        ]
        rows = _rows_sets("TestCatalog", named_sets)
        assert len(rows) == 1
        assert rows[0]["SET_NAME"] == "LegacySet"

    def test_certified_marker_preserved_on_mdx_sets(self):
        """Bug-6264 governance marker must still work for non-sql_fixed sets."""
        named_sets = [
            {
                "name": "CertifiedSet",
                "display_name": "Certified Set",
                "list_type": "mdx",
                "description": "A great set",
                "expression": "{[Product].Members}",
                "display_folder": "",
                "scope": 1,
                "dimensions": "[Product]",
                "certification_status": "certified",
            },
        ]
        rows = _rows_sets("TestCatalog", named_sets)
        assert len(rows) == 1
        assert rows[0]["DESCRIPTION"].startswith("[Certified]")

    def test_every_advertised_set_is_executable(self):
        """Discovery-to-execution contract: every set returned by
        _rows_sets has a non-sql_fixed list_type, meaning _inline_named_sets
        will attempt to inline it (empty expressions are handled separately
        by the inliner's expression check, not by type exclusion)."""
        named_sets = [
            {"name": "A", "list_type": "mdx", "expression": "expr", "display_name": "A",
             "display_folder": "", "scope": 1, "dimensions": ""},
            {"name": "B", "list_type": "sql_fixed", "expression": "", "display_name": "B",
             "display_folder": "", "scope": 1, "dimensions": ""},
            {"name": "C", "list_type": None, "expression": "expr", "display_name": "C",
             "display_folder": "", "scope": 1, "dimensions": ""},
            {"name": "D", "list_type": "topN", "expression": "expr", "display_name": "D",
             "display_folder": "", "scope": 1, "dimensions": ""},
        ]
        rows = _rows_sets("TestCatalog", named_sets)
        advertised_names = {r["SET_NAME"] for r in rows}
        # sql_fixed must not be advertised
        assert "B" not in advertised_names
        # All others are executable (the inliner handles empty expressions)
        assert "A" in advertised_names
        assert "C" in advertised_names
        assert "D" in advertised_names
