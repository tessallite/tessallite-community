"""Exercise viewer catalogue routes against a published model and a diverging draft."""
from __future__ import annotations

import json
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select
from sqlglot import exp, parse_one

from shared.db.model_lock import acquire_model_definition_lock
from shared.db.models import (
    DataSource,
    Dimension,
    DrillThroughSet,
    EntityTranslation,
    FactGroup,
    FactGroupTableBinding,
    HierarchyDefinition,
    HierarchyLevel,
    HierarchyLevelAttribute,
    Measure,
    Model,
    ModelColumn,
    ModelTable,
    ModelVersion,
    NamedSet,
    NamedSetVersion,
    UserAccessBinding,
    UserDefinedAttribute,
)
from shared.model_snapshot.serialiser import snapshot_model
from src.api import (
    _field_surface, dimensions, hierarchy_health, named_sets, table_attributes, translations, user_defined_attributes,
)
from src.api._composite_measures import build_composite_program, save_program
from src.auth.rbac import caller_has_role
from shared.named_set_publication import CERTIFICATION_VERSION_KEY, PUBLISHED_CERTIFICATION_KEY

from .test_table_classification_db import _patch_sessions, _seed
from .test_versioning_consistency_db import _DB_URL, _isolated_schema

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured"),
]


@pytest.mark.parametrize(("history", "reason"), [
    pytest.param({CERTIFICATION_VERSION_KEY: 1, "certification_status": "unknown"},
                 "invalid certification event", id="invalid-status"),
    pytest.param({CERTIFICATION_VERSION_KEY: 1, PUBLISHED_CERTIFICATION_KEY: None},
                 "invalid certification event", id="invalid-replayed-status"),
    pytest.param({PUBLISHED_CERTIFICATION_KEY: "draft"},
                 "invalid certification version marker", id="missing-replay-marker"),
    *[
        pytest.param({CERTIFICATION_VERSION_KEY: marker}, "invalid certification version marker", id=label)
        for marker, label in [
            (None, "null-marker"), ("unknown", "non-numeric-marker"), ("1", "numeric-string-marker"),
            (True, "boolean-marker"), (1.5, "fractional-marker"), (-1, "negative-marker"),
            (2**31, "out-of-range-marker"),
        ]
    ],
])
async def test_viewer_catalogue_refuses_invalid_certification_history(
    client, monkeypatch, tenant_schema_pool, override_auth, history, reason,
):
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _):
        async with factory() as db:
            project, model, *_ = await _seed(db)
            await acquire_model_definition_lock(db, model)
            named_set = NamedSet(
                model_id=model, name="Published set", list_type="advanced_mdx",
                expression="{}", certification_status="certified",
            )
            db.add_all([
                named_set,
                UserAccessBinding(project_id=project, model_id=model,
                                  user_identity=override_auth.user_id, role="viewer"),
            ])
            await db.flush()
            published = ModelVersion(
                model_id=model, version_number=1, created_by=override_auth.user_id,
                snapshot_json=await snapshot_model(model, db),
            )
            db.add(published)
            await db.flush()
            (await db.get(Model, model)).deployed_version_id = published.id
            db.add(NamedSetVersion(
                named_set_id=named_set.id, version_number=1,
                snapshot={"certification_status": "draft", **history},
            ))
            await db.commit()

        _patch_sessions(monkeypatch, factory)
        monkeypatch.setattr(named_sets, "get_tenant_db", dimensions.get_tenant_db)
        response = await client.get(f"/api/v1/projects/{project}/models/{model}/named-sets")
        assert response.status_code == 409, response.text
        assert response.json()["detail"].startswith("DEPLOYED_SNAPSHOT_INVALID:")
        assert reason in response.json()["detail"]


async def test_viewer_catalogue_uses_only_the_bound_published_fields(
    client, monkeypatch, tenant_schema_pool, override_auth,
):
    """Bug-14550, Bug-14194 and Bug-14548. Keep authoring and served metadata distinct."""
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _):
        async with factory() as db:
            project, model, source, table, columns, measure, *_ = await _seed(db)
            await acquire_model_definition_lock(db, model)
            viewer_binding = UserAccessBinding(
                project_id=project, model_id=model, user_identity=override_auth.user_id,
                role="viewer",
            )
            db.add(viewer_binding)
            visible, withheld, hidden = columns
            (await db.get(ModelColumn, hidden)).is_hidden = True
            visible_column = await db.get(ModelColumn, visible)
            visible_column.cardinality_estimate = 75
            (await db.get(ModelColumn, withheld)).cardinality_estimate = 50
            visible_table = await db.get(ModelTable, table)
            visible_table.row_count_estimate = 100
            dims = [
                Dimension(model_id=model, name=name, source_column_id=column)
                for name, column in zip(("Public dimension", "Withheld dimension", "Hidden dimension"), columns)
            ]
            private_table = ModelTable(
                model_id=model, source_id=source, physical_name="private_lookup",
                alias="private_lookup", display_name="Private lookup", table_type="dimension",
            )
            db.add(private_table)
            await db.flush()
            private_column = ModelColumn(
                model_table_id=private_table.id, column_name="private_caption", data_type="text",
            )
            db.add(private_column)
            uda = UserDefinedAttribute(
                model_id=model, table_id=table, name="Internal label",
                expression='"amount"', output_data_type="numeric", validated=True,
            )
            db.add(uda)
            date_column = ModelColumn(model_table_id=table, column_name="order_date", data_type="date")
            db.add(date_column)
            await db.flush()
            date_dimension = Dimension(model_id=model, name="Order date", source_column_id=date_column.id,
                                       is_time_dim=True, time_grain="date")
            (await db.get(Measure, measure)).date_dimension_column_id = date_column.id
            variant = Measure(
                model_id=model, name="Orders over recent periods",
                user_defined_attribute_id=uda.id, data_type="numeric", default_agg="sum",
                variant_kind="trailing_n", variant_of_measure_id=measure, variant_n=6,
                calendar_model_table_id=table, resolved_date_col_id=date_column.id,
            )
            dims[0].calc_expression = 'private_definition("amount")'
            dims[0].calc_expression_tables = [str(table)]
            db.add_all([date_dimension, variant])
            withheld_aliases = [
                Dimension(model_id=model, name=name, source_column_id=column)
                for name, column in (("A withheld key alias", visible), ("A withheld leaf alias", withheld))
            ]
            calculation = Measure(
                model_id=model, name="Published calculation", measure_type="calculated",
                expression='measure("amount") * 2', data_type="numeric", default_agg="sum",
            )
            denied_measures = [
                Measure(model_id=model, name=name, source_column_id=column, data_type="numeric", default_agg="sum")
                for name, column in (("Withheld measure", withheld), ("Hidden measure", hidden))
            ]
            hierarchies = [
                HierarchyDefinition(model_id=model, name=name, type="explicit")
                for name in ("Public hierarchy", "Withheld hierarchy", "Hidden hierarchy")
            ]
            hierarchies[0].date_config = {
                "template": "y_m_d",
                "source_attribute_id": str(private_column.id),
                "source_attribute_source": "physical_column",
                "calendar_table_id": str(private_table.id),
            }
            db.add_all([*dims, *withheld_aliases, *denied_measures, calculation, *hierarchies])
            await db.flush()
            root_levels = [
                HierarchyLevel(
                    hierarchy_id=hierarchy.id, name="Published level", ordinal=0,
                    key_attribute_id=column, key_attribute_source="physical_column",
                )
                for hierarchy, column in zip(hierarchies, columns)
            ]
            drill = DrillThroughSet(
                measure_id=measure, source_table_id=table,
                detail_columns=[str(visible), str(withheld), str(hidden)],
                joined_dimension_ids=[str(row.id) for row in dims],
            )
            leaf = HierarchyLevel(
                hierarchy_id=hierarchies[0].id, name="Published leaf", ordinal=1,
                key_attribute_id=withheld, key_attribute_source="physical_column",
            )
            db.add_all([*root_levels, drill, leaf])
            await db.flush()
            db.add_all([
                HierarchyLevelAttribute(
                    level_id=root_levels[0].id, attribute_id=private_column.id,
                    attribute_source="physical_column", role="display",
                ),
                HierarchyLevelAttribute(
                    level_id=root_levels[0].id, attribute_id=uda.id,
                    attribute_source="user_defined_attribute", role="filter",
                ),
                HierarchyLevelAttribute(
                    level_id=leaf.id, attribute_id=visible,
                    attribute_source="physical_column", role="display",
                ),
            ])
            translated = [
                EntityTranslation(
                    model_id=model, entity_type=kind, entity_id=row.id, field_name="display_name",
                    locale=locale, translated_text=text,
                )
                for kind, row, locale, text in (
                    ("dimension", dims[0], "fr", "Published text"),
                    ("dimension", dims[1], "fr", "Withheld text"),
                    ("measure", denied_measures[1], "de", "Hidden text"),
                )
            ]
            glossary_attachments = {
                "Published glossary text": [
                    {"target_type": "concept", "target_id": None},
                    {"target_type": "column", "target_id": str(visible)},
                ],
                "Invalid concept text": [{"target_type": "concept", "target_id": str(visible)}],
                "Withheld glossary text": [
                    {"target_type": "dimension", "target_id": str(dims[0].id)},
                    {"target_type": "column", "target_id": str(withheld)},
                ],
            }
            glossary_entries = []
            for text, attachments in glossary_attachments.items():
                glossary_id = uuid4()
                glossary_entries.append({
                    "id": str(glossary_id), "status": "approved", "attachments": attachments,
                    "definition": "Published definition",
                })
                translated.append(EntityTranslation(
                    model_id=model, entity_type="glossary_entry", entity_id=glossary_id,
                    field_name="definition", locale="fr", translated_text=text,
                ))
            db.add_all(translated)
            operand_model = Model(project_id=project, slug="budget", display_name="Budget", seed=uuid4().hex)
            db.add(operand_model)
            await db.flush()
            operand_source = DataSource(
                model_id=operand_model.id, source_type="postgresql", display_name="Budget source",
                project_connection_id=(await db.get(DataSource, source)).project_connection_id,
                config={},
            )
            db.add(operand_source)
            await db.flush()
            operand_group = FactGroup(model_id=operand_model.id, name="Budget", slug="budget")
            operand_table = ModelTable(
                model_id=operand_model.id, source_id=operand_source.id, physical_name="budget",
                alias="budget", display_name="Budget", table_type="fact",
            )
            db.add_all([operand_group, operand_table])
            await db.flush()
            operand_column = ModelColumn(model_table_id=operand_table.id, column_name="budget", data_type="numeric")
            db.add_all([
                operand_column,
                FactGroupTableBinding(fact_group_id=operand_group.id, model_table_id=operand_table.id),
            ])
            await db.flush()
            operand_measure = Measure(model_id=operand_model.id, name="budget", source_column_id=operand_column.id)
            db.add(operand_measure)
            await db.flush()
            operand_id = str(uuid4())
            measure_id = str(operand_measure.id)
            composite_program = {
                "operands": [{
                    "id": operand_id, "model_id": str(operand_model.id),
                    "fact_group_id": str(operand_group.id), "measure_id": measure_id,
                }],
                "combine": {"ref": {"operand_id": operand_id, "measure_id": measure_id}},
            }
            program = await build_composite_program(
                db, project_id=project, measure_name="Published budget", composite_program=composite_program,
            )
            declaration = await save_program(
                db, project_id=project, model=await db.get(Model, model),
                measure_name="Published budget", description=None, program=program,
            )
            composite = Measure(
                model_id=model, name="Published budget", measure_type="composite", semantic_program_id=declaration.id,
            )
            db.add(composite)
            await db.flush()
            snapshot = await snapshot_model(model, db)
            snapshot["glossary_entries"] = glossary_entries
            for family, field_id in (("dimensions", dims[0].id), ("measures", measure)):
                row = next(row for row in snapshot[family] if row["id"] == str(field_id))
                row.update(description="Published field note", effective_description="Unscoped definition")
            for column in snapshot["columns"]:
                column.pop("is_primary_key", None)
            version = ModelVersion(
                model_id=model, version_number=1, snapshot_json=snapshot,
                summary="Published catalogue", created_by=override_auth.user_id,
            )
            db.add(version)
            await db.flush()
            (await db.get(Model, model)).deployed_version_id = version.id

            calculation.expression = 'measure("amount") * 3'
            dims[0].name = "Unpublished dimension rename"
            (await db.get(Measure, measure)).name = "Unpublished measure rename"
            visible_column.column_name = "unpublished_column_rename"
            visible_column.cardinality_estimate = 25
            visible_table.row_count_estimate = 500
            declaration.semantic_program = {**program, "combine": {"const": 1}}
            hierarchies[0].name = "Unpublished hierarchy rename"
            root_levels[0].name = "Unpublished level rename"
            drill.detail_columns = [str(hidden)]
            translated[0].translated_text = "Unpublished text"
            await db.commit()

        _patch_sessions(monkeypatch, factory)
        monkeypatch.setattr(_field_surface, "caller_has_role", caller_has_role)
        for module in (hierarchy_health, table_attributes, translations, user_defined_attributes):
            monkeypatch.setattr(module, "get_tenant_db", dimensions.get_tenant_db)

        persona, other_persona, expansion_persona, operand_persona = uuid4(), uuid4(), uuid4(), uuid4()
        operand_choice = f"{operand_model.id}:{operand_persona}"
        surface = {
            "model_id": str(model), "deployed_version_id": str(version.id),
            "persona_id": None, "fact_group_id": None, "targets": [],
            "dimensions": [str(dims[0].id)], "measures": [str(measure)],
            "hierarchies": [str(hierarchies[0].id)], "columns": [str(visible)],
            "user_defined_attributes": [],
        }
        router_requests = []
        async_client = httpx.AsyncClient

        def respond(request):
            router_requests.append(request)
            if request.method == "POST":
                assert request.url.path == "/api/v1/execute"
                body = json.loads(request.content)
                assert body["client_kind"] == "hierarchy_preview"
                key = "Public dimension" if surface["deployed_version_id"] == str(version.id) else "Unpublished dimension rename"
                sql = body["raw_query"]
                assert f'"{key}"' in sql
                assert "A withheld" not in sql
                query = parse_one(sql, read="postgres")
                parent_filter = query.find(exp.Where)
                if parent_filter is not None or any(
                    col.name == "Public hierarchy.Published leaf" for col in query.find_all(exp.Column)
                ):
                    leaf_key = ("Withheld dimension" if body.get("persona_id") == str(expansion_persona)
                                else "Public hierarchy.Published leaf")
                    assert f'"{leaf_key}"' in sql
                    if parent_filter is not None:
                        assert {column.name for column in parent_filter.find_all(exp.Column)} == {key}
                        assert {literal.this for literal in parent_filter.find_all(exp.Literal)} == {"11"}
                    caption = query.expressions[-1]
                    assert key in {column.name for column in caption.find_all(exp.Column)}
                    return httpx.Response(200, json={
                        "rows": [{leaf_key: 22, key: 11, "__member_caption": "11"}],
                        "executed_deployed_version_id": surface["deployed_version_id"],
                    })
                return httpx.Response(200, json={
                    "rows": [{key: 11, "__member_caption": "11"}],
                    "executed_deployed_version_id": surface["deployed_version_id"],
                })
            persona_id = request.url.params.get("persona_id")
            if request.url.params.get("model_persona") == operand_choice:
                return httpx.Response(200, json={**surface, "measures": [str(measure), str(composite.id)]})
            if request.url.params.get("include_glossary_descriptions") == "true":
                assert request.url.params["expected_deployed_version_id"] == surface["deployed_version_id"]
                descriptions = {} if persona_id == str(other_persona) else {
                    "dimensions": {str(dims[0].id): "Published dimension definition"},
                    "measures": {str(measure): "Published measure definition"},
                }
                return httpx.Response(200, json={**surface, "glossary_descriptions": descriptions})
            if persona_id == str(other_persona):
                return httpx.Response(200, json={
                    **surface, "persona_id": persona_id, "columns": [str(withheld)],
                    "dimensions": [str(dims[1].id)],
                })
            if persona_id == str(expansion_persona):
                return httpx.Response(200, json={
                    **surface, "persona_id": persona_id, "columns": [str(visible), str(withheld)],
                    "dimensions": [str(dims[0].id), str(dims[1].id)],
                    "user_defined_attributes": [str(uda.id)],
                })
            return httpx.Response(200, json=surface)

        monkeypatch.setattr(
            _field_surface.httpx, "AsyncClient",
            lambda **kwargs: async_client(transport=httpx.MockTransport(respond), **kwargs),
        )
        prefix = f"/api/v1/projects/{project}/models/{model}"
        client.headers["Authorization"] = "Bearer catalogue-viewer"
        for family, allowed, denied, name in (
            ("dimensions", dims[0].id, [row.id for row in dims[1:]], "Public dimension"),
            ("measures", measure, [row.id for row in denied_measures], "amount"),
            ("hierarchies", hierarchies[0].id, [row.id for row in hierarchies[1:]], "Public hierarchy"),
        ):
            response = await client.get(f"{prefix}/{family}", params={"include_hidden": "true"})
            assert response.status_code == 200, response.text
            assert [row["name"] for row in response.json()] == [name]
            detail = await client.get(f"{prefix}/{family}/{allowed}")
            assert detail.status_code == 200, detail.text
            assert detail.json()["name"] == name
            if family != "hierarchies":
                for row in (response.json()[0], detail.json()):
                    assert row["description"] == "Published field note"
                    assert row["effective_description"] == f"Published {family[:-1]} definition"
                    if family == "dimensions":
                        assert row["high_cardinality"] is True
                        for field in (
                            "source_column_id", "source_column_name", "source_table_id", "source_table_alias",
                            "user_defined_attribute_id", "calc_expression", "calc_expression_tables",
                        ):
                            assert row[field] is None
                    else:
                        for field in (
                            "user_defined_attribute_id", "date_dimension_column_id", "date_dimension_uda_id",
                            "calendar_model_table_id", "resolved_calendar_id", "resolved_date_col_id", "variant_n",
                        ):
                            assert row[field] is None
            missing = await client.get(f"{prefix}/{family}/{uuid4()}")
            assert missing.status_code == 404
            for field_id in denied:
                absent = await client.get(f"{prefix}/{family}/{field_id}")
                assert (absent.status_code, absent.json()) == (missing.status_code, missing.json())

        for parameters in ({}, {"deployed_only": "true"}, {"persona_id": str(persona)}):
            surface["measures"].append(str(calculation.id))
            response = await client.get(f"{prefix}/measures", params=parameters)
            assert response.status_code == 200, response.text
            by_name = {row["name"]: row for row in response.json()}
            assert by_name["Published calculation"]["expression"] is None
            assert by_name["amount"]["source_column_name"] is None
            response = await client.get(f"{prefix}/measures/{calculation.id}")
            assert response.status_code == 200, response.text
            assert response.json()["expression"] is None
            surface["measures"].remove(str(calculation.id))

        surface["measures"].append(str(variant.id))
        surface["dimensions"].append(str(date_dimension.id))
        for path in (f"{prefix}/measures", f"{prefix}/measures/{variant.id}"):
            response = await client.get(path)
            assert response.status_code == 200, response.text
            payload = response.json()
            item = next(row for row in payload if row["id"] == str(variant.id)) if isinstance(payload, list) else payload
            assert item["period_date_dimension_ids"] == [str(date_dimension.id)]
            assert item["variant_of_measure_id"] == str(measure)
            assert item["user_defined_attribute_id"] is None
            assert item["calendar_model_table_id"] is None
            assert item["resolved_date_col_id"] is None
            assert item["variant_n"] is None
        surface["measures"].remove(str(variant.id))
        surface["dimensions"].remove(str(date_dimension.id))

        threshold = await client.get(f"{prefix}/dimensions", params={"persona_id": str(other_persona)})
        assert threshold.status_code == 200, threshold.text
        dimension, = threshold.json()
        assert dimension["high_cardinality"] is False

        composite_path = f"{prefix}/measures/{composite.id}"
        withheld_composite = await client.get(composite_path)
        assert withheld_composite.status_code == 404
        for role, expected_program in (("viewer", None), ("modeler", composite_program)):
            async with factory() as db:
                binding = await db.get(UserAccessBinding, viewer_binding.id)
                binding.role = role
                await db.commit()
            for path in (f"{prefix}/measures", composite_path):
                admitted_composite = await client.get(path, params={"model_persona": operand_choice})
                assert admitted_composite.status_code == 200, admitted_composite.text
                rows = admitted_composite.json()
                row = next(r for r in rows if r["id"] == str(composite.id)) if isinstance(rows, list) else rows
                assert row["composite_program"] == expected_program
        author_dimension = await client.get(f"{prefix}/dimensions/{dims[0].id}")
        assert author_dimension.status_code == 200, author_dimension.text
        assert author_dimension.json()["calc_expression"] == 'private_definition("amount")'
        assert author_dimension.json()["source_column_id"] == str(visible)
        author_variant = await client.get(f"{prefix}/measures/{variant.id}")
        assert author_variant.status_code == 200, author_variant.text
        assert author_variant.json()["calendar_model_table_id"] == str(table)
        assert author_variant.json()["variant_n"] == 6
        author_detail = await client.get(f"{prefix}/measures/{calculation.id}")
        assert author_detail.status_code == 200, author_detail.text
        assert author_detail.json()["expression"] == 'measure("amount") * 3'
        surface["measures"].append(str(calculation.id))
        author_catalogue = await client.get(f"{prefix}/measures", params={"deployed_only": "true"})
        assert author_catalogue.status_code == 200, author_catalogue.text
        assert next(row["expression"] for row in author_catalogue.json()
                    if row["id"] == str(calculation.id)) == 'measure("amount") * 2'
        surface["measures"].remove(str(calculation.id))
        async with factory() as db:
            binding = await db.get(UserAccessBinding, viewer_binding.id)
            binding.role = "viewer"
            await db.commit()

        for suffix in ("", f"/{measure}"):
            restricted = await client.get(
                f"{prefix}/measures{suffix}", params={"persona_id": str(other_persona)},
            )
            assert restricted.status_code == 200, restricted.text
            row = restricted.json() if suffix else restricted.json()[0]
            assert row["effective_description"] == "Published field note"

        details = await client.get(f"{prefix}/hierarchies/with-levels")
        assert details.status_code == 200, details.text
        assert [row["name"] for row in details.json()] == ["Public hierarchy"]
        detail = await client.get(f"{prefix}/hierarchies/{hierarchies[0].id}")
        assert detail.status_code == 200, detail.text
        assert detail.json() == details.json()[0]
        assert detail.json()["date_config"] is None
        root_level, leaf_level = detail.json()["levels"]
        assert root_level["key_attribute"] is None
        assert root_level["key_dimension_ids"] == [str(dims[0].id)]
        assert leaf_level["key_attribute"] is None
        assert leaf_level["data_type"] == "numeric"
        assert leaf_level["has_display_attribute"] is True
        assert leaf_level["attributes"] == []
        for value in (withheld, private_column.id, private_table.id, "private_lookup", "private_caption", uda.id, uda.name):
            assert str(value) not in details.text
        admitted = await client.get(f"{prefix}/hierarchies/{hierarchies[0].id}", params={"persona_id": str(expansion_persona)})
        assert admitted.status_code == 200, admitted.text
        assert admitted.json()["levels"][0]["attributes"] == []
        assert str(uda.id) not in admitted.text
        levels = await client.get(f"{prefix}/hierarchies/{hierarchies[0].id}/levels")
        assert levels.status_code == 200, levels.text
        assert [row["name"] for row in levels.json()] == ["Published level", "Published leaf"]
        absent = await client.get(f"{prefix}/hierarchies/{hierarchies[1].id}/levels")
        assert absent.status_code == 404

        preview_path = f"{prefix}/hierarchies/{hierarchies[0].id}/preview"
        preview = await client.get(preview_path, params={"include_level_counts": "false"})
        assert preview.status_code == 200, preview.text
        assert preview.json()["hierarchy_name"] == "Public hierarchy"
        assert [row["name"] for row in preview.json()["levels_summary"]] == ["Published level", "Published leaf"]
        assert [member["value"] for member in preview.json()["members"]] == [11], preview.text
        member_paths = await client.get(preview_path, params={
            "expand_level": 1, "include_key_path": "true", "include_level_counts": "false",
            "expected_deployed_version_id": str(version.id),
        })
        assert member_paths.status_code == 200, member_paths.text
        assert [member["value_path"] for member in member_paths.json()["members"]] == [[11, 22]]
        for scope in ({}, {"persona_id": str(expansion_persona)}):
            expanded = await client.get(preview_path, params={
                **scope, "expand_level": 1, "parent_key": "11", "include_level_counts": "false",
            })
            assert expanded.status_code == 200, expanded.text
            assert [(member["value"], member["caption"]) for member in expanded.json()["members"]] == [
                (22, "11"),
            ]
        missing = await client.get(f"{prefix}/hierarchies/{uuid4()}/preview")
        for hierarchy in hierarchies[1:]:
            absent = await client.get(f"{prefix}/hierarchies/{hierarchy.id}/preview")
            assert (absent.status_code, absent.json()) == (404, missing.json())

        measure_path = f"{prefix}/measures/{measure}"
        drill_paths = (
            ("/drill-through-set", {}),
            ("/drill-through-set/enriched", {}),
            ("/drill-through-set/join-paths", {"source_table_id": str(table)}),
        )
        authoring_paths = (*drill_paths, ("/available-variants", {}))
        for suffix, params in authoring_paths:
            for field_id in (measure, uuid4(), *(row.id for row in denied_measures)):
                denied = await client.get(f"{prefix}/measures/{field_id}{suffix}", params=params)
                assert denied.status_code == 403, denied.text

        async with factory() as db:
            binding = await db.get(UserAccessBinding, viewer_binding.id)
            binding.role = "modeler"
            await db.commit()
        variants = await client.get(f"{measure_path}/available-variants", params={"persona_id": str(persona)})
        assert variants.status_code == 200, variants.text
        assert all(row["suggested_name"].startswith("amount_") for row in variants.json()["variants"])
        for suffix, options in authoring_paths:
            params = {**options, "persona_id": str(persona)}
            missing = await client.get(f"{prefix}/measures/{uuid4()}{suffix}", params=params)
            for hidden_measure in denied_measures:
                absent = await client.get(
                    f"{prefix}/measures/{hidden_measure.id}{suffix}", params=params,
                )
                assert (absent.status_code, absent.json()) == (404, missing.json())
        for caller, column, name, dimension in (
            (persona, visible, "Public dimension", dims[0].id),
            (other_persona, withheld, "Withheld dimension", dims[1].id),
        ):
            surface["persona_id"] = str(persona)
            params = {"persona_id": str(caller)}
            plain = await client.get(f"{measure_path}/drill-through-set", params=params)
            enriched = await client.get(f"{measure_path}/drill-through-set/enriched", params=params)
            assert plain.status_code == enriched.status_code == 200, (plain.text, enriched.text)
            assert plain.json()["source_table_id"] == enriched.json()["source_table_id"] == str(table)
            assert plain.json()["detail_columns"] == [str(column)]
            assert plain.json()["joined_dimension_ids"] == [str(dimension)]
            assert [(row["id"], row["name"]) for row in enriched.json()["detail_columns"]] == [(str(column), name)]
        surface["persona_id"] = None
        draft = await client.get(f"{measure_path}/drill-through-set")
        published = await client.get(f"{measure_path}/drill-through-set/enriched")
        assert draft.status_code == published.status_code == 200
        assert draft.json()["detail_columns"] == [str(hidden)]
        assert [(col["id"], col["name"]) for col in published.json()["detail_columns"]] == [
            (str(visible), "Public dimension"),
        ]

        paths = await client.get(
            f"{measure_path}/drill-through-set/join-paths",
            params={"source_table_id": str(table), "persona_id": str(persona)},
        )
        assert paths.status_code == 200, paths.text
        assert paths.json()["paths"] == [{"hops": [], "cardinality_hint": "none"}]
        attributes_path = f"{prefix}/tables/{table}/attributes"
        uda_path = f"{prefix}/tables/{table}/user-defined-attributes"
        draft_reads = (
            attributes_path, uda_path, f"{uda_path}/{uda.id}", f"{uda_path}/function-catalog",
        )
        for path in draft_reads:
            response = await client.get(path)
            assert response.status_code == 200, (path, response.text)
            if path == f"{uda_path}/{uda.id}":
                assert response.json()["expression"] == uda.expression
        async with factory() as db:
            binding = await db.get(UserAccessBinding, viewer_binding.id)
            binding.role = "viewer"
            await db.commit()

        for path in draft_reads:
            response = await client.get(path)
            assert response.status_code == 403, response.text
        scoped_attributes = await client.get(attributes_path, params={"persona_id": str(expansion_persona)})
        assert scoped_attributes.status_code == 403, scoped_attributes.text

        surface["persona_id"] = str(persona)
        for suffix in ("", "/export?format=json"):
            result = await client.get(f"{prefix}/translations{suffix}", params=None if suffix else {"persona_id": str(persona)})
            assert result.status_code == 200, result.text
            assert {row["translated_text"] for row in result.json()} == {"Published text", "Published glossary text"}

        for target in (dims[1].id, uuid4()):
            result = await client.get(f"{prefix}/translations", params={"entity_id": str(target)})
            assert result.status_code == 200, result.text
            assert result.json() == []

        coverage = await client.get(f"{prefix}/translations/coverage")
        assert coverage.status_code == 200, coverage.text
        assert coverage.json() == {
            "total_translatable": 6,
            "locales": [{"locale": "fr", "translated": 2, "total": 6, "percent": 33.3}],
        }
        assert any(request.url.params.get("persona_id") == str(persona) for request in router_requests)
        assert all(request.headers["Authorization"] == "Bearer catalogue-viewer" for request in router_requests)

        for path in (
            "/hierarchy-health", "/hierarchy-health?probe_members=true",
            "/hierarchy-health/grain-suggestions", "/columns/unassigned-dates",
            f"/measures/default-date-dimensions?measure_id={denied_measures[0].id}",
        ):
            response = await client.get(prefix + path)
            assert response.status_code == 403, (path, response.text)
        response = await client.post(
            f"{prefix}/measures/validate-expression", json={"expression": 'measure("Withheld measure") + 1'},
        )
        assert response.status_code == 403, response.text

        async with factory() as db:
            await acquire_model_definition_lock(db, model)
            promoted = ModelVersion(
                model_id=model, version_number=2, snapshot_json=await snapshot_model(model, db),
                summary="Republished catalogue", created_by=override_auth.user_id,
            )
            db.add(promoted)
            await db.flush()
            (await db.get(Model, model)).deployed_version_id = promoted.id
            await db.commit()
        surface["deployed_version_id"] = str(promoted.id)
        promoted_preview = await client.get(preview_path, params={"include_level_counts": "false"})
        assert promoted_preview.status_code == 200, promoted_preview.text
        assert promoted_preview.json()["hierarchy_name"] == "Unpublished hierarchy rename"
        assert promoted_preview.json()["levels_summary"][0]["name"] == "Unpublished level rename"
        promoted_dimension = await client.get(f"{prefix}/dimensions/{dims[0].id}")
        assert promoted_dimension.status_code == 200, promoted_dimension.text
        assert promoted_dimension.json()["high_cardinality"] is False

        surface["deployed_version_id"] = str(uuid4())
        stale = await client.get(f"{prefix}/measures")
        assert stale.status_code == 409, stale.text

        async with factory() as db:
            await db.delete(await db.get(UserAccessBinding, viewer_binding.id))
            await db.commit()
        draft = await client.get(f"{prefix}/dimensions")
        assert draft.status_code == 200, draft.text
        assert {row["name"] for row in draft.json()} == {
            "Unpublished dimension rename", "Withheld dimension", "Hidden dimension", "Order date",
            *(alias.name for alias in withheld_aliases),
        }


async def test_moving_measure_resets_table_curation_and_keeps_page_size(
    client, monkeypatch, tenant_schema_pool,
):
    """Bug-14546. Same-table edits keep curation; new backing tables reset it."""
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _):
        async with factory() as db:
            project, model, source, table, columns, measure, *_ = await _seed(db)
            await acquire_model_definition_lock(db, model)
            second = ModelTable(
                model_id=model, source_id=source, table_type="fact",
                physical_name="second_source", alias="second_source", display_name="Second source",
            )
            db.add(second)
            await db.flush()
            second_id = second.id
            db.add(ModelColumn(model_table_id=second_id, column_name="net", data_type="numeric"))
            db.add(DrillThroughSet(
                measure_id=measure, source_table_id=table, row_limit_override=120,
                detail_columns=[str(columns[1])],
            ))
            await db.commit()

        _patch_sessions(monkeypatch, factory)
        monkeypatch.setattr(_field_surface, "caller_has_role", caller_has_role)
        path = f"/api/v1/projects/{project}/models/{model}/measures/{measure}"
        same_table = await client.patch(path, json={
            "source_table_id": str(table), "source_column_name": "other",
        })
        assert same_table.status_code == 200, same_table.text
        before = await client.get(f"{path}/drill-through-set")
        assert before.status_code == 200, before.text
        assert before.json()["detail_columns"] == [str(columns[1])]

        moved = await client.patch(path, json={
            "source_table_id": str(second_id), "source_column_name": "net",
        })
        assert moved.status_code == 200, moved.text
        assert moved.json()["source_table_id"] == str(second_id)
        async with factory() as db:
            drill = (await db.execute(
                select(DrillThroughSet).where(DrillThroughSet.measure_id == measure)
            )).scalar_one()
            assert drill.source_table_id is None
            assert drill.source_join_path is None
            assert drill.detail_columns is None
            assert drill.joined_dimension_ids is None
            assert drill.row_limit_override == 120
