from __future__ import annotations

import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch
from fastapi import HTTPException

import pytest
from shared.schemas.domains.dimensions_measures import MeasureResponse
from src.deployed_metadata import (
    DeployedFamily,
    deployed_family,
    snapshot_hierarchy_detail,
    snapshot_response,
)


@pytest.mark.asyncio
async def test_deployed_family_uses_snapshot_membership():
    model_id = uuid.uuid4()
    published_id = uuid.uuid4()
    model = type("ModelStub", (), {
        "id": model_id,
        "last_deployed_at": datetime(2026, 9, 20, tzinfo=UTC),
    })()
    db = type("DbStub", (), {"get": AsyncMock(return_value=model)})()
    snapshot = {
        "schema_version": 1,
        "measures": [{"id": str(published_id), "name": "Published"}],
    }

    with patch("src.deployed_metadata.load_deployed_snapshot", AsyncMock(return_value=snapshot)):
        family = await deployed_family(db, model_id=model_id, family="measures")

    assert set(family.rows) == {str(published_id)}
    assert family.rows[str(published_id)]["name"] == "Published"


def test_deleted_live_measure_is_built_from_deployed_snapshot():
    model_id = uuid.uuid4()
    measure_id = uuid.uuid4()
    table_id = uuid.uuid4()
    column_id = uuid.uuid4()
    row = {
        "id": str(measure_id),
        "model_id": str(model_id),
        "name": "published_amount",
        "display_name": "Published Amount",
        "description": "The deployed definition",
        "source_column_id": str(column_id),
        "user_defined_attribute_id": None,
        "measure_type": "standard",
        "expression": None,
        "data_type": "numeric",
        "default_agg": "sum",
        "is_additive": True,
    }
    snapshot = {
        "measures": [row],
        "tables": [{
            "id": str(table_id),
            "alias": "sales",
            "display_name": "Sales",
            "physical_name": "sales",
        }],
        "columns": [{
            "id": str(column_id),
            "model_table_id": str(table_id),
            "column_name": "amount",
            "data_type": "numeric",
        }],
    }
    family = DeployedFamily(
        rows={str(measure_id): row},
        snapshot=snapshot,
        published_at=datetime(2026, 9, 20, tzinfo=UTC),
    )

    response = snapshot_response(MeasureResponse, row, family)

    assert response.id == measure_id
    assert response.name == "published_amount"
    assert response.source_column_name == "amount"
    assert response.source_table_id == table_id
    assert response.effective_description == "The deployed definition"


def test_deleted_live_hierarchy_and_level_are_built_from_deployed_snapshot():
    model_id = uuid.uuid4()
    hierarchy_id = uuid.uuid4()
    level_id = uuid.uuid4()
    table_id = uuid.uuid4()
    column_id = uuid.uuid4()
    row = {
        "id": str(hierarchy_id),
        "model_id": str(model_id),
        "name": "Published Geography",
        "type": "explicit",
        "description": None,
        "segment_config": None,
        "date_config": None,
        "levels": [{
            "id": str(level_id),
            "name": "Country",
            "ordinal": 0,
            "key_attribute_id": str(column_id),
            "key_attribute_source": "physical_column",
            "attributes": [],
        }],
    }
    snapshot = {
        "hierarchies": [row],
        "tables": [{
            "id": str(table_id),
            "alias": "sales",
            "display_name": "Sales",
            "physical_name": "sales",
        }],
        "columns": [{
            "id": str(column_id),
            "model_table_id": str(table_id),
            "column_name": "country_code",
            "data_type": "text",
        }],
    }
    family = DeployedFamily(
        rows={str(hierarchy_id): row},
        snapshot=snapshot,
        published_at=datetime(2026, 9, 20, tzinfo=UTC),
    )

    response = snapshot_hierarchy_detail(
        row, family, can_author=True,
        surface={"columns": [str(column_id)], "user_defined_attributes": [], "dimensions": []},
    )

    assert response.id == hierarchy_id
    assert [level.name for level in response.levels] == ["Country"]
    assert response.levels[0].key_attribute.name == "country_code"


def test_published_hierarchy_matches_visible_variants_using_their_actual_date_joins():
    hierarchy_id, model_id, variant_id, independent_id, hidden_id = (str(uuid.uuid4()) for _ in range(5))
    hierarchy = {
        "id": hierarchy_id, "model_id": model_id, "name": "Order Calendar",
        "date_config": {"source_attribute_id": "calendar-date"},
    }
    snapshot = {
        "hierarchies": [hierarchy],
        "measures": [
            {"id": variant_id, "variant_kind": "ytd", "variant_of_measure_id": "revenue"},
            {"id": "revenue", "date_dimension_column_id": "ordered-at"},
            {"id": independent_id, "variant_kind": "ytd", "variant_of_measure_id": "orders"},
            {"id": "orders", "date_dimension_column_id": "created-at"},
            {"id": hidden_id, "variant_kind": "ytd", "variant_of_measure_id": "revenue"},
        ],
        "tables": [{"id": "calendar"}, {"id": "calendar-alias", "alias_of_table_id": "calendar"}],
        "columns": [
            {"id": "calendar-date", "model_table_id": "calendar", "column_name": "date"},
            {"id": "alias-date", "model_table_id": "calendar-alias", "column_name": "date"},
        ],
        "joins": [{"left_column_id": "ordered-at", "right_column_id": "alias-date"}],
    }
    family = DeployedFamily(
        rows={hierarchy_id: hierarchy}, snapshot=snapshot, published_at=datetime.now(UTC),
    )

    response = snapshot_hierarchy_detail(hierarchy, family, can_author=False, surface={
        "columns": [], "user_defined_attributes": [], "dimensions": [],
        "measures": [variant_id, independent_id],
    })

    assert response.date_config is None
    assert response.period_measure_matches == {variant_id: True, independent_id: False}


@pytest.mark.asyncio
async def test_native_preview_retains_deleted_draft_hierarchy_and_published_dimension_names(client):
    from ._hierarchy_preview_harness import (
        entered, preview_patches, get_preview, make_levels, make_persona, Routed,
    )
    from src.api._field_surface import catalogue_surface as src_catalogue_surface
    from .conftest import TEST_MODEL_ID, bound_catalogue
    hierarchy_id = uuid.uuid4()
    levels = make_levels(2, ['Country', 'City'])
    row = {
        'id': str(hierarchy_id), 'model_id': str(TEST_MODEL_ID), 'name': 'Published geography',
        'levels': [{
            'id': str(level.id), 'hierarchy_id': str(hierarchy_id), 'name': level.name,
            'ordinal': level.ordinal, 'key_attribute_id': str(level.key_attribute_id),
            'key_attribute_source': 'physical_column', 'attributes': [],
        } for level in levels],
    }
    snapshot = {'hierarchies':[row], 'dimensions':[
        {'id': str(uuid.uuid4()), 'name': name, 'source_column_id': str(level.key_attribute_id), 'is_invalid': False}
        for level, name in zip(levels, ['published_country', 'published_city'])
    ]}
    persona = make_persona()
    routed = Routed(lambda sql: [{'published_country':'GB'}])
    with entered(preview_patches(routed=routed, persona=persona, levels=levels, hierarchy_id=hierarchy_id)), \
         patch('src.api.hierarchies._load_hierarchy_or_404', AsyncMock(side_effect=HTTPException(404, 'deleted draft'))), \
         patch('src.api.hierarchies.catalogue_surface', src_catalogue_surface), \
         bound_catalogue('hierarchies', [row], [hierarchy_id], other_rows=snapshot, persona_id=persona.id) as verdict:
        verdict.return_value["dimensions"] = [dimension["id"] for dimension in snapshot["dimensions"]]
        result = await get_preview(client, hierarchy_id, 'deployed_only=true&include_level_counts=false')
        assert result.status_code == 200, result.text
        assert result.json()['hierarchy_name'] == 'Published geography'
        assert result.json()['members'][0]['key_value'] == 'GB'
        assert 'published_country' in routed.sample_sql
        assert all(call['persona_id'] == str(persona.id) for call in routed.calls)
        # Live governance still wins over the deployed definition: the query
        # router no longer binds this hierarchy for the persona (Bug-11086).
        verdict.return_value["hierarchies"] = []
        denied = await get_preview(client, hierarchy_id, 'deployed_only=true&include_level_counts=false')
        verdict.return_value["hierarchies"] = [str(hierarchy_id)]
        assert denied.status_code == 404
        assert len(routed.calls) == 1

        # A replacement deployed snapshot deliberately changes the identity.
        # Actual Deploy and native Office remain separate acceptance gates.
        row['name'] = 'Newly published geography'
        snapshot['dimensions'][0]['name'] = 'newly_published_country'
        routed.calls.clear()
        routed._rows_for = lambda sql: [{'newly_published_country': 'GB'}]
        promoted = await get_preview(client, hierarchy_id, 'deployed_only=true&include_level_counts=false')
        assert promoted.status_code == 200, promoted.text
        assert promoted.json()['hierarchy_name'] == 'Newly published geography'
        assert promoted.json()['members'][0]['key_value'] == 'GB'
        assert 'newly_published_country' in routed.sample_sql
        # Editor default keeps its draft semantics, including deletion.
        editor = await get_preview(client, hierarchy_id, 'include_level_counts=false')
        assert editor.status_code == 404


def _measure_family(row):
    return DeployedFamily(
        rows={row["id"]: row},
        snapshot={"measures": [row]},
        published_at=datetime(2026, 9, 20, tzinfo=UTC),
    )


def _measure_row(**extra):
    row = {
        "id": str(uuid.uuid4()),
        "model_id": str(uuid.uuid4()),
        "name": "revenue",
        "display_name": "Revenue",
        "measure_type": "standard",
        "data_type": "numeric",
        "default_agg": "sum",
        "is_additive": True,
        "expression": None,
        "source_column_id": None,
        "user_defined_attribute_id": None,
    }
    row.update(extra)
    return row


def test_published_measure_exposes_visibility_preferences_only_to_authors():
    from src.api.measures import _published_measure_response

    column = str(uuid.uuid4())
    row = _measure_row(source_column_id=column, is_hidden=False)
    family = _measure_family(row)
    family.snapshot["columns"] = [{"id": column, "is_hidden": True, "column_name": "amount"}]
    for author in (True, False):
        response = _published_measure_response(
            row, family, can_author=author, glossary_description=None, visible_measures={row["id"]},
            period_dates={}, display_currency="EUR",
        )
        assert response.is_hidden
        assert response.declared_is_hidden is (False if author else None)
        assert response.source_is_hidden is (True if author else None)


def test_deployed_response_uses_scoped_glossary_text_and_preserves_raw_description():
    row = _measure_row(description="Author note", effective_description="Unscoped definition")
    response = snapshot_response(
        MeasureResponse, row, _measure_family(row), glossary_description="Scoped definition",
    )
    assert response.effective_description == "Scoped definition"
    assert response.description == "Author note"


def test_deployed_response_ignores_unscoped_glossary_text():
    row = _measure_row(description=None, effective_description="Unscoped definition")
    response = snapshot_response(MeasureResponse, row, _measure_family(row))
    assert response.effective_description is None


def test_ba07_legacy_snapshot_without_effective_field_falls_back_to_raw_description():
    row = _measure_row(description="Legacy raw text")
    response = snapshot_response(MeasureResponse, row, _measure_family(row))
    assert response.effective_description == "Legacy raw text"


@pytest.mark.parametrize(("declaration", "connector"), [
    ("BIGINT", None), ("money", "sqlserver"), ("smallmoney", "sqlserver"),
])
def test_default_created_measure_retains_native_type_in_catalogue(declaration, connector):
    """Bug-12401, Bug-15886, Bug-13687: the catalogue keeps the published source type."""
    from shared.schemas.domains.dimensions_measures import MeasureCreate
    defaults = MeasureCreate(name="qty").model_dump()
    assert defaults["data_type"] == "numeric"
    column_id, measure_id, model_id, table_id = (uuid.uuid4() for _ in range(4))
    row = {
        **defaults, "id": str(measure_id), "model_id": str(model_id),
        "source_column_id": str(column_id),
    }
    family = DeployedFamily(
        rows={str(measure_id): row}, published_at=datetime.now(UTC),
        table_connectors={str(table_id): connector},
        snapshot={"columns": [{
            "id": str(column_id), "column_name": "qty", "data_type": declaration,
            "model_table_id": str(table_id),
        }]},
    )
    response = snapshot_response(MeasureResponse, row, family)
    assert response.data_type == "numeric"
    assert response.model_dump(mode="json")["source_column_data_type"] == declaration


@pytest.mark.asyncio
async def test_bug12401_editor_response_resolves_the_same_physical_type():
    from types import SimpleNamespace
    from tests.test_measure_resolved_calendar_contract import _stub_measure
    from src.api.measures import _build_response
    column_id = uuid.uuid4()
    measure = _stub_measure(
        source_column_id=column_id, measure_type='standard', variant_kind=None,
        variant_of_measure_id=None, data_type='numeric',
    )
    column = SimpleNamespace(column_name='qty', model_table_id=uuid.uuid4(), is_hidden=False, data_type='BIGINT')
    response = await _build_response(
        AsyncMock(), measure, glossary_texts={}, columns_by_id={column_id: column},
    )
    assert response.data_type == 'numeric'
    assert response.source_column_data_type == 'BIGINT'


@pytest.mark.asyncio
async def test_published_catalogue_respects_filter_and_label_scope(client):
    """Bug-14540: a modeller simulating a persona sees only bound level attributes."""
    from types import SimpleNamespace

    from .conftest import TEST_MODEL_ID, TEST_PROJECT_ID, async_gen_from, make_mock_db

    version_id = uuid.uuid4()
    visible, filterable, withheld = [str(uuid.uuid4()) for _ in range(3)]
    column_id, table_id = str(uuid.uuid4()), str(uuid.uuid4())
    private_caption, public_attribute, private_attribute = (str(uuid.uuid4()) for _ in range(3))
    snowflake_column, snowflake_table = str(uuid.uuid4()), str(uuid.uuid4())
    sqlserver_source, snowflake_source = str(uuid.uuid4()), str(uuid.uuid4())
    sqlserver_connection, snowflake_connection = uuid.uuid4(), uuid.uuid4()
    program_id, operand_id, operand_model_id, operand_group_id, operand_measure_id = [
        str(uuid.uuid4()) for _ in range(5)
    ]
    dimensions = [
        {"id": field_id, "model_id": str(TEST_MODEL_ID), "name": name, "display_name": name,
         "source_column_id": None, "is_time_dim": False, "time_grain": None}
        for field_id, name in [(visible, "region"), (filterable, "internal_region"), (withheld, "withheld_region")]
    ]
    dimensions[0]["source_column_id"] = column_id
    dimensions[1]["source_column_id"] = snowflake_column
    composite = _measure_row(
        model_id=str(TEST_MODEL_ID), name="variance", measure_type="composite",
        source_column_id=None, semantic_program_id=program_id,
    )
    withheld_measure = _measure_row(model_id=str(TEST_MODEL_ID), name="withheld")
    combine = {"ref": {"operand_id": operand_id, "measure_id": operand_measure_id}}
    program = {
        "kind": "composite_measure", "combine": combine,
        "operands": [{
            "id": operand_id, "model_id": operand_model_id, "fact_group_id": operand_group_id,
            "measure_ids": [operand_measure_id],
        }],
    }
    translations = [
        {"id": str(uuid.uuid4()), "model_id": str(TEST_MODEL_ID), "entity_type": "dimension",
         "entity_id": field["id"], "field_name": "display_name", "locale": "fr",
         "translated_text": f"Published {field['name']}", "source": "user"}
        for field in dimensions
    ]
    shared_field = str(uuid.uuid4())
    hierarchy_id = str(uuid.uuid4())
    hierarchies = [
        {"id": row_id, "model_id": str(TEST_MODEL_ID), "name": name, "type": "explicit"}
        for row_id, name in [(hierarchy_id, "Published geography"), (str(uuid.uuid4()), "Withheld hierarchy")]
    ]
    hierarchies[0]["levels"] = [{
        "id": str(uuid.uuid4()), "name": "Revision", "ordinal": 0,
        "key_attribute_id": column_id, "key_attribute_source": "physical_column",
        "attributes": [
            {"id": private_attribute, "attribute_id": private_caption,
             "attribute_source": "physical_column", "role": "display"},
            {"id": public_attribute, "attribute_id": column_id,
             "attribute_source": "physical_column", "role": "filter"},
        ],
    }]
    translations.append({
        **translations[1], "id": str(uuid.uuid4()), "field_name": "description",
        "translated_text": "Filter-only description",
    })
    snapshot = {
        "dimensions": dimensions, "entity_translations": translations, "hierarchies": hierarchies,
        "conformed_dimensions": [
            {"id": shared_field, "name": "shared_region", "display_name": "Shared region"},
            {"id": str(uuid.uuid4()), "name": "withheld_shared", "display_name": "Withheld"},
        ],
        "model_settings": {"locale.currency": "EUR"},
        "data_sources": [
            {"id": sqlserver_source, "project_connection_id": str(sqlserver_connection), "source_type": "jdbc"},
            {"id": snowflake_source, "project_connection_id": str(snowflake_connection), "source_type": "jdbc"},
        ],
        "tables": [
            {"id": table_id, "source_id": sqlserver_source, "physical_name": "sales"},
            {"id": snowflake_table, "source_id": snowflake_source, "physical_name": "sequence"},
        ],
        "columns": [{
            "id": column_id, "model_table_id": table_id,
            "column_name": "region", "is_hidden": True, "data_type": "TIMESTAMP",
        }, {
            "id": private_caption, "model_table_id": table_id,
            "column_name": "private_caption", "data_type": "text",
        }, {
            "id": snowflake_column, "model_table_id": snowflake_table,
            "column_name": "sequence", "data_type": "BIGINT",
        }],
        "measures": [composite, withheld_measure],
        "semantic_programs": [{
            "id": program_id, "home_measure_id": composite["id"], "semantic_program": program,
        }],
    }
    model = SimpleNamespace(id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID, deployed_version_id=version_id)
    version = SimpleNamespace(model_id=TEST_MODEL_ID, snapshot_json=snapshot)
    db = make_mock_db()
    db.get.side_effect = lambda _type, identity: model if identity == TEST_MODEL_ID else version
    db.execute.return_value.all.return_value = [
        (sqlserver_connection, "sqlserver"), (snowflake_connection, "snowflake"),
    ]
    binding = SimpleNamespace(role="viewer", project_id=TEST_PROJECT_ID, model_id=TEST_MODEL_ID)
    rbac_db = make_mock_db()
    rbac_db.execute.return_value.scalar_one_or_none.return_value = binding
    surface = {
        "model_id": str(TEST_MODEL_ID), "deployed_version_id": str(version_id),
        "persona_id": None, "fact_group_id": None, "measures": [str(composite["id"])], "dimensions": [visible],
        "filter_dimensions": [visible, filterable], "hierarchies": [hierarchy_id], "columns": [],
        "user_defined_attributes": [], "targets": [],
        "grouping": {"mode": "multiple", "fact_groups": [], "conformed_dimensions": [{
            "id": shared_field, "name": "shared_region", "data_type": "text", "bindings": [],
        }]},
    }
    base = f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}"
    params = {"deployed_only": "true", "expected_deployed_version_id": str(version_id)}
    with (
        patch("src.api._field_surface.bound_field_surface", AsyncMock(return_value=surface)),
        patch("src.auth.rbac.get_tenant_db", async_gen_from(rbac_db)),
        patch("src.api.dimensions.get_tenant_db", async_gen_from(db)),
        patch("src.api.translations.get_tenant_db", async_gen_from(db)),
        patch("src.api.hierarchies.get_tenant_db", async_gen_from(db)),
        patch("src.api.measures.get_tenant_db", async_gen_from(db)),
        patch("src.api.dimensions.ensure_model_in_project", AsyncMock()),
        patch("src.api.translations.ensure_model_in_project", AsyncMock()),
        patch("src.api.hierarchies.ensure_model_in_project", AsyncMock()),
        patch("src.api.measures.ensure_model_in_project", AsyncMock()),
    ):
        response = await client.get(f"{base}/dimensions", params=params)
        assert response.status_code == 200, response.text
        # Bug-19486: a field shared by fact groups is offered as the router
        # admitted it, and says that it is not a dimension of the model.
        assert [(row["name"], row["is_shared"]) for row in response.json()] == [
            ("region", False), ("shared_region", True),
        ]
        assert response.json()[1]["display_name"] == "Shared region"
        assert response.json()[0]["is_hidden"] is True
        assert response.json()[0]["data_type"] == "bytea"
        response = await client.get(f"{base}/measures", params=params)
        assert response.status_code == 200, response.text
        assert [row["name"] for row in response.json()] == ["variance"]
        assert response.json()[0]["display_currency"] == "EUR"
        assert response.json()[0].get("composite_program") is None
        detail = await client.get(f"{base}/measures/{composite['id']}", params=params)
        assert detail.status_code == 200, detail.text
        assert detail.json()["display_currency"] == "EUR"
        binding.role = "modeler"
        response = await client.get(f"{base}/measures", params=params)
        binding.role = "viewer"
        assert response.status_code == 200, response.text
        assert response.json()[0]["composite_program"] == {
            "combine": combine,
            "operands": [{
                "id": operand_id, "model_id": operand_model_id, "fact_group_id": operand_group_id,
                "measure_id": operand_measure_id,
            }],
        }
        response = await client.get(
            f"{base}/dimensions",
            params=[*params.items(), ("filter_dimension_id", filterable), ("filter_dimension_id", withheld)],
        )
        assert response.status_code == 200, response.text
        assert [row["name"] for row in response.json()] == ["internal_region"]
        assert response.json()[0]["data_type"] == "numeric(38,0)"
        response = await client.get(f"{base}/translations", params={**params, "locale": "fr"})
        assert response.status_code == 200, response.text
        assert [row["translated_text"] for row in response.json()] == ["Published region"]
        response = await client.get(f"{base}/translations", params=[
            *params.items(), ("locale", "fr"),
            ("filter_dimension_id", filterable), ("filter_dimension_id", withheld),
        ])
        assert response.status_code == 200, response.text
        assert {row["translated_text"] for row in response.json()} == {
            "Published region", "Published internal_region",
        }
        response = await client.get(f"{base}/hierarchies/with-levels", params=params)
        assert response.status_code == 200, response.text
        assert [row["name"] for row in response.json()] == ["Published geography"]
        assert response.json()[0]["levels"][0]["data_type"] == "bytea"

        binding.role = "modeler"
        surface["persona_id"] = str(uuid.uuid4())
        surface["columns"] = [column_id]
        scoped = {**params, "persona_id": surface["persona_id"]}
        for suffix in ("with-levels", hierarchy_id):
            response = await client.get(f"{base}/hierarchies/{suffix}", params=scoped)
            assert response.status_code == 200, response.text
            hierarchy = response.json()[0] if suffix == "with-levels" else response.json()
            level = hierarchy["levels"][0]
            assert not level["has_display_attribute"]
            assert [item["id"] for item in level["attributes"]] == [public_attribute]
            assert "private_caption" not in response.text

        model.deployed_version_id = uuid.uuid4()
        response = await client.get(f"{base}/translations", params=params)
        assert response.status_code == 409


def test_drill_references_follow_expression_visibility():
    from src.api.measures import _published_measure_response

    row = _measure_row(measure_type="calculated", expression='measure("Cost") / measure("Sales")')
    args = dict(glossary_description=None, visible_measures=set(), period_dates={}, display_currency="USD")
    author = _published_measure_response(row, _measure_family(row), can_author=True, **args)
    viewer = _published_measure_response(row, _measure_family(row), can_author=False, **args)
    assert author.referenced_measure_names == ["Cost", "Sales"]
    assert viewer.expression is None and viewer.referenced_measure_names == []
