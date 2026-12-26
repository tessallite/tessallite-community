"""Persona policy is private to authors across live and historical model reads."""
from __future__ import annotations

import subprocess
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, event, select

from shared.audit.logger import AuditWriteError
from shared.db.model_lock import acquire_model_definition_lock
from shared.db.models import (
    AuditEvent,
    DataSource,
    DataTag,
    Dimension,
    Model,
    ModelColumn,
    ModelParameter,
    ModelTable,
    ModelVersion,
    Persona,
    PersonaTagRestriction,
    Project,
    ProjectConnection,
    ProjectPersona,
    ProjectPersonaModelScope,
    ProjectSetting,
    UserAccessBinding,
)
from shared.git.model_repo import GitRemote, commit_model
from shared.model_snapshot.serialiser import SNAPSHOT_SCHEMA_VERSION
from shared.model_snapshot.yaml_serialiser import snapshot_to_yaml
from src.api import calendar, data_tags, joins, model_docs, personas, row_security, tables, versions
from src.auth import rbac

from .test_versioning_consistency_db import _DB_URL, _isolated_schema, _seed_model

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _DB_URL, reason="requires PostgreSQL"),
]

AUTHOR = "model-author@example.com"


async def _seed_access(db, viewer_id):
    model = await db.get(Model, await _seed_model(db))
    model.slug = "sales_model"
    db.add_all([
        UserAccessBinding(user_identity=viewer_id, project_id=model.project_id, role="modeler"),
        UserAccessBinding(
            user_identity=viewer_id, project_id=model.project_id,
            model_id=model.id, role="model_viewer",
        ),
        UserAccessBinding(user_identity=AUTHOR, project_id=model.project_id, role="modeler"),
    ])
    return model


def _wire_db(monkeypatch, factory, *modules):
    async def get_test_db(_tenant):
        async with factory() as db:
            yield db

    for module in (rbac, *modules):
        monkeypatch.setattr(module, "get_tenant_db", get_test_db)


async def test_viewer_persona_choices_withhold_authoring_policy(
    client, override_auth, monkeypatch, tenant_schema_pool,
):
    """Check author-only policy reads and committed audit history (Bug-13664, Bug-17981)."""
    tables = (
        "user_access_bindings", "personas", "persona_tag_restrictions", "persona_users", "data_tag_columns",
        "measures", "dimensions", "project_personas", "project_persona_model_scopes",
        "model_versions", "model_parameters", "audit_events", "tenant_settings", "row_security_rules",
    )
    async with _isolated_schema(pool=tenant_schema_pool, tables=tables) as (factory, _):
        override_auth.role = "sales"
        viewer_id = override_auth.user_id
        async with factory() as db:
            model = await _seed_access(db, override_auth.user_id)
            await acquire_model_definition_lock(db, model.id)
            connection = ProjectConnection(
                project_id=model.project_id, display_name="Sales fixture",
                connection_type="postgresql", encrypted_credentials=b"unused", config={},
            )
            db.add(connection)
            await db.flush()
            source = DataSource(
                model_id=model.id, source_type="postgresql", display_name="Sales", config={},
                project_connection_id=connection.id,
            )
            db.add(source)
            await db.flush()
            table = ModelTable(
                model_id=model.id, source_id=source.id, table_type="fact",
                physical_name="sales", alias="sales", display_name="Sales",
            )
            db.add(table)
            await db.flush()
            column = ModelColumn(model_table_id=table.id, column_name="margin", data_type="numeric")
            market = ModelColumn(model_table_id=table.id, column_name="market", data_type="text")
            db.add(market)
            await db.flush()
            market_dimension = Dimension(
                id=uuid4(), model_id=model.id, name="market", source_column_id=market.id,
            )
            db.add(market_dimension)
            await db.flush()
            own = Persona(
                model_id=model.id, slug="sales", name="Sales", audience_roles=["sales"],
                default_filters={str(market_dimension.id): "domestic"}, no_measure_access=True,
            )
            tag = DataTag(model_id=model.id, tag_name="Private margin", columns=[column])
            db.add_all([own, tag])
            await db.flush()
            db.add(PersonaTagRestriction(persona_id=own.id, data_tag_id=tag.id))
            db.add_all([
                Dimension(model_id=model.id, name="margin", source_column_id=column.id),
                ModelParameter(model_id=model.id, name="@market", param_type="string"),
            ])
            await db.commit()

        _wire_db(monkeypatch, factory, personas, data_tags, row_security)
        for module in (personas, data_tags, row_security):
            monkeypatch.setattr(module, "acquire_model_definition_lock", acquire_model_definition_lock)
        model_url = f"/api/v1/projects/{model.project_id}/models/{model.id}"
        persona_url = f"{model_url}/personas"
        finance_policy = {
            "name": "Finance",
            "slug": "finance",
            "included_dimension_ids": [str(market_dimension.id)],
            "no_measure_access": True,
            "audience_roles": ["finance"],
            "default_filters": {"@market": "international"},
            "bypass_row_security": True,
            "includes_hidden_columns": False,
            "restricted_tag_ids": [str(tag.id)],
        }
        override_auth.user_id = override_auth.email = AUTHOR
        created_persona = await client.post(persona_url, json=finance_policy)
        assert created_persona.status_code == 201, created_persona.text
        finance_id = UUID(created_persona.json()["id"])
        finance_url = f"{persona_url}/{finance_id}"
        finance_tags = select(PersonaTagRestriction.data_tag_id).where(
            PersonaTagRestriction.persona_id == finance_id,
        )
        created_policy = {
            **finance_policy,
            "included_measure_ids": [],
            "included_hierarchy_ids": [],
            "no_dimension_access": False,
            "no_hierarchy_access": False,
        }
        async with factory() as db:
            stored_persona = await db.get(Persona, finance_id)
            assert stored_persona is not None
            stored_policy = {
                field: getattr(stored_persona, field) for field in created_policy
                if field != "restricted_tag_ids"
            }
            stored_policy["restricted_tag_ids"] = [
                str(tag_id) for tag_id in (await db.scalars(finance_tags)).all()
            ]
            assert stored_policy == created_policy
            assert (await db.get(Model, model.id)).security_epoch == 1
            event, = (await db.scalars(select(AuditEvent))).all()
            assert event.action == "security.persona_create"
            assert event.target_id == finance_id
            assert event.actor_email == AUTHOR
            assert event.detail["before"] is None
            assert event.detail["after"] == stored_policy

        override_auth.user_id = override_auth.email = viewer_id
        for query in ("", "?for_audience=true"):
            response = await client.get(f"{persona_url}{query}")
            assert response.status_code == 200, response.text
            choice, = response.json()
            assert choice["id"] == str(own.id)
            assert choice["applies_by_default"]
            assert choice["automatic_selection_allowed"]
            assert choice["has_mandatory_filters"] is True
            assert choice["default_filters"] == {}
            assert choice["audience_roles"] == []
            assert not choice["no_measure_access"]
            assert choice["restricted_column_ids"] is None
        initial_revision = choice["catalogue_policy_revision"]
        assert initial_revision
        repeat = await client.get(f"{persona_url}?for_audience=true")
        assert repeat.status_code == 200, repeat.text
        assert repeat.json()[0]["catalogue_policy_revision"] == initial_revision

        policy_urls = (
            f"{persona_url}/{own.id}",
            finance_url,
            f"{finance_url}/resolution?tag_id={tag.id}",
            f"{persona_url}/parameter-collision-preflight",
            f"{model_url}/data-tags",
            f"{persona_url}/{own.id}/tag-restrictions",
        )
        for url in policy_urls:
            response = await client.get(url)
            assert response.status_code == 403, response.text

        override_auth.user_id = override_auth.email = AUTHOR
        response = await client.get(persona_url)
        assert response.status_code == 200, response.text
        by_id = {p["id"]: p for p in response.json()}
        assert set(by_id) == {str(own.id), str(finance_id)}
        assert by_id[str(own.id)]["restricted_column_ids"] == [str(column.id)]
        assert by_id[str(own.id)]["no_measure_access"]
        assert by_id[str(own.id)]["default_filters"] == {str(market_dimension.id): "domestic"}
        assert by_id[str(finance_id)]["default_filters"] == {"@market": "international"}
        assert by_id[str(finance_id)]["has_mandatory_filters"] is False
        for url in policy_urls:
            response = await client.get(url)
            assert response.status_code == 200, response.text

        tag_url = f"{model_url}/data-tags/{tag.id}"
        refused = await client.put(tag_url, json={"column_ids": []})
        assert refused.status_code == 409, refused.text
        assert set(refused.json()["detail"]["dependent_personas"]) == {"Sales", "Finance"}
        async with factory() as db:
            assert (await db.get(Model, model.id)).security_epoch == 1
            assert (await db.scalars(select(AuditEvent.action))).all() == ["security.persona_create"]

        updated_tag = await client.put(f"{tag_url}?force=true", json={"column_ids": []})
        assert updated_tag.status_code == 200, updated_tag.text
        assert updated_tag.json()["columns"] == []
        async with factory() as db:
            assert (await db.get(Model, model.id)).security_epoch == 2
            audit, = (await db.scalars(select(AuditEvent).where(
                AuditEvent.action == "security.data_tag_columns_set",
            ))).all()
            assert audit.detail["before_column_ids"] == [str(column.id)]
            assert audit.detail["after_column_ids"] == []
            assert audit.detail["widens_access"] is True

        override_auth.user_id = override_auth.email = viewer_id
        response = await client.get(f"{persona_url}?for_audience=true")
        assert response.status_code == 200, response.text
        updated_choice, = response.json()
        assert updated_choice["updated_at"] == choice["updated_at"]
        assert updated_choice["restricted_column_ids"] is None
        assert updated_choice["catalogue_policy_revision"]
        assert updated_choice["catalogue_policy_revision"] != initial_revision

        override_auth.user_id = override_auth.email = AUTHOR
        collision = await client.patch(finance_url, json={"slug": own.slug})
        assert collision.status_code == 409, collision.text
        assert collision.json()["detail"]["error_code"] == "PERSONA_NAME_CONFLICT"
        async with factory() as db:
            assert (await db.get(Persona, finance_id)).slug == "finance"
            assert (await db.get(Model, model.id)).security_epoch == 2
            assert sorted((await db.scalars(select(AuditEvent.action))).all()) == [
                "security.data_tag_columns_set", "security.persona_create",
            ]

        updated_persona = await client.patch(
            finance_url, json={"audience_roles": ["finance", "executive"]},
        )
        assert updated_persona.status_code == 200, updated_persona.text
        async with factory() as db:
            assert (await db.get(Model, model.id)).security_epoch == 3
            stored_roles = (await db.get(Persona, finance_id)).audience_roles
            assert stored_roles == ["finance", "executive"]
            event, = (await db.scalars(select(AuditEvent).where(
                AuditEvent.action == "security.persona_update",
            ))).all()
            assert event.target_id == finance_id
            assert event.actor_email == AUTHOR
            assert event.detail["changed_fields"] == ["audience_roles"]
            assert event.detail["before"] == {"audience_roles": ["finance"]}
            assert event.detail["after"] == {"audience_roles": stored_roles}

        removed_persona = await client.delete(finance_url)
        assert removed_persona.status_code == 204, removed_persona.text
        async with factory() as db:
            assert await db.get(Persona, finance_id) is None
            assert (await db.scalars(finance_tags)).all() == []
            assert (await db.get(Model, model.id)).security_epoch == 4
            event, = (await db.scalars(select(AuditEvent).where(
                AuditEvent.action == "security.persona_delete",
            ))).all()
            assert event.target_id == finance_id
            assert event.actor_email == AUTHOR
            assert event.detail["before"] == {**created_policy, "audience_roles": stored_roles}
            assert event.detail["after"] is None

        rule_url = f"{model_url}/row-security"
        creation = await client.post(rule_url, json={
            "name": "Positive margin", "rule_type": "role_predicate", "dimension_path": "margin",
            "predicate_expression": "in('margin', '1')", "applies_to_roles": ["finance"],
        })
        assert creation.status_code == 201, creation.text
        async with factory() as db:
            assert (await db.get(Model, model.id)).security_epoch == 5

        rule_url = f"{rule_url}/{creation.json()['id']}"
        edit = await client.patch(rule_url, json={"is_enabled": False})
        assert edit.status_code == 200, edit.text
        assert edit.json()["is_enabled"] is False
        async with factory() as db:
            assert (await db.get(Model, model.id)).security_epoch == 6

        removal = await client.delete(rule_url)
        assert removal.status_code == 204, removal.text
        async with factory() as db:
            assert (await db.get(Model, model.id)).security_epoch == 7


async def test_version_history_withholds_authoring_content_from_viewers(
    client, override_auth, monkeypatch, tenant_schema_pool, tmp_path,
):
    bare = tmp_path / "model-history.git"
    subprocess.run(["git", "init", "--quiet", "--bare", "-b", "main", str(bare)], check=True)
    remote = GitRemote(url=bare.as_uri())
    table_names = (
        "model_versions", "project_settings", "user_access_bindings", "model_columns",
        "dimensions", "measures", "joins", "user_defined_attributes",
    )
    async with _isolated_schema(pool=tenant_schema_pool, tables=table_names) as (factory, _):
        async with factory() as db:
            model = await _seed_access(db, override_auth.user_id)
            project = await db.get(Project, model.project_id)
            db.add(ProjectSetting(
                project_id=project.id, key="git_remote", value_json={"remote_url": remote.url},
            ))
            connection = ProjectConnection(
                project_id=project.id, display_name="Draft source",
                connection_type="postgresql", encrypted_credentials=b"unused", config={},
            )
            db.add(connection)
            await db.flush()
            source = DataSource(
                model_id=model.id, source_type="postgresql", display_name="Draft",
                project_connection_id=connection.id, config={},
            )
            db.add(source)
            await db.flush()
            table = ModelTable(
                model_id=model.id, source_id=source.id, table_type="fact",
                physical_name="private_payroll", alias="draft_payroll", display_name="Payroll",
            )
            db.add(table)
            await db.flush()
            db.add(ModelColumn(model_table_id=table.id, column_name="salary", data_type="numeric"))
            market_column_id = str(uuid4())
            historical_market = {
                "tables": [{
                    "id": str(table.id), "alias": table.alias,
                    "physical_name": table.physical_name, "table_type": table.table_type,
                }],
                "columns": [{
                    "id": market_column_id, "model_table_id": str(table.id),
                    "column_name": "market", "data_type": "text",
                }],
                "dimensions": [{
                    "id": str(uuid4()), "name": "market", "source_column_id": market_column_id,
                }],
            }
            shas = []
            saved_versions = []
            persona_id, tag_id, salary_id = str(uuid4()), str(uuid4()), str(uuid4())
            for number, label, market in ((1, "Sales", "domestic"), (2, "Orders", "international")):
                snapshot = {
                    **historical_market,
                    "schema_version": SNAPSHOT_SCHEMA_VERSION,
                    "model": {"slug": model.slug, "display_name": label},
                    "columns": [*historical_market["columns"], {
                        "id": salary_id, "model_table_id": str(table.id),
                        "column_name": "salary", "data_type": "numeric", "is_hidden": number == 2,
                    }],
                    "source_statistics": [{"columns": [{"top_values": [market, "sample-payroll-value"]}]}],
                    "personas": [
                        {"id": persona_id, "slug": "private-finance", "default_filters": {historical_market["dimensions"][0]["id"]: market}},
                    ],
                    "data_tags": [{
                        "id": tag_id, "tag_name": "Private margin", "column_ids": [salary_id],
                    }],
                    "persona_tag_restrictions": [
                        {"persona_id": persona_id, "data_tag_id": tag_id},
                    ] if number == 2 else [],
                    "row_security_rules": [{
                        "name": "Regional payroll", "rule_type": "role_predicate",
                        "predicate_expression": f'dimension_equals("market", "{market}")',
                        "is_enabled": True,
                    }],
                    "kpis": [{"name": "Margin", "target_type": "static", "target_value": number}],
                }
                version = ModelVersion(
                    model_id=model.id, version_number=number, snapshot_json=snapshot,
                    summary=f"Changed private-finance market to {market}", created_by=AUTHOR,
                )
                db.add(version)
                await db.flush()
                saved_versions.append(version)
                shas.append(commit_model(
                    remote, project.slug, model.slug, snapshot_to_yaml(snapshot, for_git_history=True),
                    {"tables": {"sales": {"x": number, "y": 0}}}, version.summary, AUTHOR, number,
                    version_id=version.id,
                ))
            await db.commit()

        _wire_db(monkeypatch, factory, versions, model_docs, tables, joins, calendar)
        model_url = f"/api/v1/projects/{project.id}/models/{model.id}"
        first, latest = saved_versions
        version_url = f"{model_url}/versions/{latest.id}"
        comparison_url = f"{model_url}/versions/{first.id}/diff/{latest.id}"
        git_diff_url = f"{model_url}/git/diff/{shas[0]}/{shas[1]}"
        response = await client.get(f"{model_url}/versions")
        assert response.status_code == 200, response.text
        history = response.json()["items"]
        assert [(item["id"], item["version_number"]) for item in history] == [
            (str(latest.id), 2), (str(first.id), 1),
        ]
        assert all(item["summary"] is None and "snapshot" not in item for item in history)

        source_url = f"{model_url}/sources/{source.id}"
        for url in (
            version_url, comparison_url, f"{model_url}/pending-changes",
            git_diff_url, f"{model_url}/git/log", f"{model_url}/lineage",
            f"{model_url}/impact-analysis/objects", f"{model_url}/impact/query-references",
            f"{model_url}/docs/generate", f"{model_url}/docs/markdown",
            f"{model_url}/tables/with-attributes", f"{model_url}/joins",
            f"{model_url}/joins/{uuid4()}", f"{source_url}/tables",
            f"{source_url}/tables/{table.id}", f"{source_url}/calendars", f"{source_url}/calendars/types",
        ):
            response = await client.get(url)
            assert response.status_code == 403, (url, response.text)
        response = await client.post(f"{source_url}/tables/{table.id}/analyze")
        assert response.status_code == 403, response.text

        response = await client.post(f"{model_url}/impact-analysis/query", json={
            "operation": "inspect",
            "target": {"object_type": "measure", "object_id": str(latest.id)},
        })
        assert response.status_code == 403, response.text

        override_auth.user_id = override_auth.email = AUTHOR
        response = await client.get(f"{model_url}/versions")
        assert response.status_code == 200, response.text
        assert response.json()["items"][0]["summary"] == latest.summary

        docs = await client.get(f"{model_url}/docs/generate")
        assert docs.status_code == 200, docs.text
        assert docs.json()["tables"][0]["physical_name"] == "private_payroll"
        download = await client.get(f"{model_url}/docs/markdown")
        assert download.status_code == 200, download.text
        assert "draft_payroll" in download.text and "salary" in download.text
        calendar_types = await client.get(f"{source_url}/calendars/types")
        assert calendar_types.status_code == 200, calendar_types.text
        assert any(option["calendar_type"] == "standard" and option["available"] for option in calendar_types.json())
        batch = await client.get(f"{model_url}/tables/with-attributes")
        assert batch.status_code == 200, batch.text
        assert batch.json()[0]["table"]["physical_name"] == "private_payroll"
        assert batch.json()[0]["attributes"][0]["name"] == "salary"

        detail = await client.get(version_url)
        assert detail.status_code == 200, detail.text
        snapshot = detail.json()["snapshot"]
        assert snapshot["personas"][0]["slug"] == "private-finance"
        # A saved version's detail is definition-only: sampled source values stay out.
        assert "top_values" not in snapshot["source_statistics"][0]["columns"][0]

        response = await client.get(comparison_url)
        assert response.status_code == 200, response.text
        comparison = response.json()
        assert (comparison["version_a"], comparison["version_b"]) == (1, 2)

        response = await client.get(git_diff_url)
        assert response.status_code == 200, response.text
        diff = response.json()["diff_text"]
        assert "+  display_name: Orders" in diff
        assert "canvas_layout.json" in diff
        assert "private-finance" in diff
        assert "-    market: domestic" in diff
        assert "+    market: international" in diff
        assert '+    predicate_expression: dimension_equals("market", "international")' in diff
        assert "+    target_value: 2" in diff
        assert "+  - persona: private-finance" in diff
        assert "+    column: salary" in diff
        assert "sample-payroll-value" not in diff

        bare.rename(tmp_path / "offline.git")
        for url in (git_diff_url, f"{model_url}/git/log"):
            unavailable = await client.get(url)
            assert unavailable.status_code == 503, unavailable.text
            assert str(bare) not in unavailable.text


async def test_persona_cleanup_commits_policy_and_evidence_together(tenant_schema_pool):
    tables = ("personas", "project_personas", "project_persona_model_scopes", "audit_events", "tenant_settings")
    async with _isolated_schema(pool=tenant_schema_pool, tables=tables) as (factory, _):
        ids = {kind: uuid4() for kind in ("measure", "dimension", "hierarchy")}
        async with factory() as db:
            model_id = await _seed_model(db)
            await acquire_model_definition_lock(db, model_id)
            persona = Persona(
                model_id=model_id, name="Finance", slug="finance",
                **{f"included_{kind}_ids": [str(key)] for kind, key in ids.items()},
            )
            project_persona = ProjectPersona(
                project_id=(await db.get(Model, model_id)).project_id, name="Sales", slug="sales",
            )
            db.add_all([persona, project_persona])
            await db.flush()
            scope = ProjectPersonaModelScope(
                project_persona_id=project_persona.id, model_id=model_id,
                included_measure_ids=[str(ids["measure"])],
            )
            db.add(scope)
            await db.commit()

        async def remove(db, kind):
            await personas.strip_id_from_personas(
                db, actor_email=AUTHOR, model_id=model_id, object_id=ids[kind], object_class=kind,
            )

        def reject_scope_event(mapper, connection, target):
            if target.target_id == project_persona.id:
                raise RuntimeError("audit storage unavailable")

        event.listen(AuditEvent, "before_insert", reject_scope_event)
        try:
            with pytest.raises(AuditWriteError):
                async with factory.begin() as db:
                    await acquire_model_definition_lock(db, model_id)
                    await remove(db, "measure")
        finally:
            event.remove(AuditEvent, "before_insert", reject_scope_event)
        async with factory() as db:
            original = await db.get(Persona, persona.id)
            assert original.included_measure_ids == [str(ids["measure"])]
            assert not original.no_measure_access
            assert (await db.get(ProjectPersonaModelScope, scope.id)).included_measure_ids == original.included_measure_ids
            assert (await db.get(Model, model_id)).security_epoch == 0
            assert (await db.scalars(select(AuditEvent))).all() == []

        async with factory.begin() as db:
            await acquire_model_definition_lock(db, model_id)
            for kind in ids:
                await remove(db, kind)
            await remove(db, "measure")  # Already absent.
        async with factory() as db:
            stored = await db.get(Persona, persona.id)
            assert (await db.get(Model, model_id)).security_epoch == len(ids)
            events = (await db.scalars(select(AuditEvent))).all()
            assert len(events) == len(ids) + 1
            for record in events:
                assert record.action == "security.persona_update"
                assert record.actor_email == AUTHOR
                assert record.detail["model_id"] == str(model_id)
            project_event, = [e for e in events if e.target_id == project_persona.id]
            assert project_event.detail["before"] == {"included_measure_ids": [str(ids["measure"])]}
            assert project_event.detail["after"] == {"included_measure_ids": []}
            assert project_event.detail["widens_access"] is True
            assert (await db.get(ProjectPersonaModelScope, scope.id)).included_measure_ids == []
            for kind, key in ids.items():
                field, flag = f"included_{kind}_ids", f"no_{kind}_access"
                record, = [e for e in events if e.target_id == persona.id and field in e.detail["changed_fields"]]
                assert record.detail["before"] == {field: [str(key)], flag: False}
                assert record.detail["after"] == {field: [], flag: True}
                assert getattr(stored, field) == []
                assert getattr(stored, flag) is True
