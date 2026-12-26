"""Published glossary and editor behaviour over committed model metadata."""
from __future__ import annotations

import asyncio
import csv
import io
from copy import deepcopy
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import select

from shared.auth.middleware import CurrentEmbedUser, get_current_user
from shared.auth.service_principal import SERVICE_AUDIENCE, SCOPE_PUBLIC_GLOSSARY_SURFACE, validate_service_payload
from shared.config.settings import get_settings
from shared.db.models import (
    DataSource, DataTag, Dimension, EntityTranslation, GlossaryAttachment, GlossaryEntry,
    Model, ModelColumn, ModelTable, ModelVersion, Persona, SourceColumnStatistics,
    SourceStatistics, UserAccessBinding,
)
from shared.db.model_lock import acquire_model_definition_lock
from shared.model_snapshot.serialiser import snapshot_model
from shared.semantic.published_glossary import glossary_descriptions
from src.api import _field_surface, dimensions, glossary, versions
from src.auth.rbac import caller_has_role
from src.main import app

from .test_cascade_delete_model_lock_db import _seed_project
from .test_versioning_consistency_db import _DB_URL, _isolated_schema

pytestmark = [
    pytest.mark.integration,
    pytest.mark.real_field_surface,
    pytest.mark.skipif(not _DB_URL, reason="no disposable versioning DB URL configured"),
]


@pytest.fixture
async def glossary_model(tenant_schema_pool, monkeypatch, override_auth):
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            project_id, connection_id = await _seed_project(db)
            model = Model(project_id=project_id, slug="sales", display_name="Published sales", seed=uuid4().hex)
            db.add(model)
            await db.flush()
            await acquire_model_definition_lock(db, model.id)
            source = DataSource(model_id=model.id, project_connection_id=connection_id,
                                source_type="jdbc", display_name="Source")
            db.add(source)
            await db.flush()
            table = ModelTable(model_id=model.id, source_id=source.id, table_type="fact",
                               alias="sales", physical_name="sales", display_name="Sales")
            db.add(table)
            await db.flush()
            columns = [
                ModelColumn(model_table_id=table.id, column_name=name.lower(), data_type="text", is_hidden=hidden)
                for name, hidden in [("Region", False), ("Salary", True), ("Account", False)]
            ]
            db.add_all(columns)
            await db.flush()
            region, salary, account = [
                Dimension(model_id=model.id, name=name, display_name=name, source_column_id=column.id,
                          description=f"{name} author note")
                for name, column in zip(("Region", "Salary", "Account"), columns, strict=True)
            ]
            db.add_all([region, salary, account, DataTag(model_id=model.id, tag_name="sensitive", columns=[columns[2]])])
            profile = SourceStatistics(data_source_id=source.id, model_table_id=table.id)
            profile.columns = [
                SourceColumnStatistics(model_column_id=columns[0].id, top_values=[{"value": "EMEA"}]),
                SourceColumnStatistics(model_column_id=columns[2].id, top_values=[{"value": "Private example"}]),
            ]
            db.add(profile)
            await db.flush()

            def add_term(term, targets=(), **kwargs):
                entry = GlossaryEntry(model_id=model.id, term=term, definition=f"{term} definition",
                                      source=kwargs.pop("source", "user"),
                                      status=kwargs.pop("status", "approved"), **kwargs)
                entry.attachments = [
                    GlossaryAttachment(target_type="dimension", target_id=target.id) for target in targets
                ]
                db.add(entry)
                return entry

            add_term("Region", [region], version=2, source="llm_approved", sample_values=["EMEA", "Retired account sample"])
            hidden_entry = add_term("Salary", [salary], proposed_is_hidden=False)
            add_term("Account", [account], sample_values=["Private example"])
            add_term("Mixed", [region, salary], version=3)
            add_term("Customer geography", [region, account])
            add_term("Under review", [region], status="pending_review")
            add_term("Suppressed", visibility="hide")
            add_term("Business concept")
            add_term("Internal concept")
            binding = UserAccessBinding(project_id=project_id, model_id=model.id,
                                        user_identity=override_auth.user_id, role="viewer")
            db.add(binding)
            await db.flush()
            version = ModelVersion(model_id=model.id, version_number=1, created_by=override_auth.user_id,
                                   snapshot_json=await snapshot_model(model.id, db))
            db.add(version)
            await db.flush()
            model.deployed_version_id = version.id
            add_term("Draft addition", [region])
            model.display_name = "Draft sales"
            region.display_name = "Draft region"
            await db.commit()

        async def tenant_db(_tenant_id):
            async with factory() as session:
                yield session

        for module in (dimensions, glossary, versions):
            monkeypatch.setattr(module, "get_tenant_db", tenant_db)
        monkeypatch.setattr("src.auth.rbac.get_tenant_db", tenant_db)
        monkeypatch.setattr(_field_surface, "caller_has_role", caller_has_role)
        yield factory, model, version, binding, [region, salary, account], hidden_entry


async def test_published_glossary_uses_deployed_terms_and_caller_surface(client, glossary_model, monkeypatch):
    factory, model, version, binding, fields, _ = glossary_model
    persona = uuid4()
    url = f"/api/v1/projects/{model.project_id}/models/{model.id}/glossary"
    region, salary, account = fields
    async with factory() as db:
        await acquire_model_definition_lock(db, model.id)
        # New versions omit source samples. Exercise the read policy on a
        # deployed legacy version that still contains the original examples.
        legacy = deepcopy(version.snapshot_json)
        entries = {row["id"]: row for row in legacy["glossary_entries"]}
        assert all("sample_values" not in row for row in entries.values())
        for term in await db.scalars(select(GlossaryEntry).where(GlossaryEntry.model_id == model.id)):
            if term.sample_values:
                entries[str(term.id)]["sample_values"] = term.sample_values
        (await db.get(ModelVersion, version.id)).snapshot_json = legacy
        db.add(Persona(
            id=persona, model_id=model.id, name="Regional fields", slug="regional-fields",
            audience_roles=["regional-reader"], included_dimension_ids=[str(region.id)],
        ))
        await db.commit()

    def field_surface(request):
        assert request.headers["Authorization"] == "Bearer reader-token"
        with_targets = request.url.params.get("include_target_availability") == "true"
        with_descriptions = request.url.params.get("include_glossary_descriptions") == "true"
        if with_targets or with_descriptions:
            assert request.url.params["expected_deployed_version_id"] == str(version.id)
        choice = request.url.params.get("persona_id")
        visible = [region] if choice == str(persona) else [region, account]
        available = {("dimension", str(field.id)) for field in visible}
        return httpx.Response(200, json={
            "model_id": str(model.id), "deployed_version_id": str(version.id),
            "persona_id": choice, "fact_group_id": None,
            "dimensions": [str(field.id) for field in visible],
            "measures": [], "hierarchies": [], "columns": [], "user_defined_attributes": [],
            "glossary_descriptions": glossary_descriptions(version.snapshot_json, available)
            if with_descriptions else {},
            "targets": [
                {"kind": "dimension", "id": str(field.id),
                 "status": "available" if field in visible else "unavailable"} for field in fields
            ] if with_targets else [],
        })

    real_client = httpx.AsyncClient
    monkeypatch.setattr("src.api._field_surface.httpx.AsyncClient",
                        lambda **kwargs: real_client(transport=httpx.MockTransport(field_surface), **kwargs))
    headers = {"Authorization": "Bearer reader-token"}
    response = await client.get(url, params={"persona_id": persona}, headers=headers)
    assert response.status_code == 200, response.text
    rows = {row["term"]: row for row in response.json()}
    assert set(rows) == {"Region", "Business concept", "Internal concept"}
    assert rows["Region"]["attachments"][0]["target_name"] == "Region"
    assert rows["Region"]["sample_values"] == ["EMEA", "Retired account sample"]

    response = await client.get(url, params={"for_agent": "true"}, headers=headers)
    assert response.status_code == 200, response.text
    rows = {row["term"]: row for row in response.json()}
    assert set(rows) == {"Account", "Business concept", "Customer geography", "Internal concept", "Region"}
    assert rows["Account"]["sample_values"] is None
    assert rows["Region"]["sample_values"] == ["EMEA"]

    base = f"/api/v1/projects/{model.project_id}/models/{model.id}"
    for params in ({}, {"deployed_only": True}):
        response = await client.get(f"{base}/dimensions", params=params, headers=headers)
        assert response.status_code == 200, response.text
        published_fields = {row["name"]: row for row in response.json()}
        assert set(published_fields) == {"Region", "Account"}
        assert published_fields["Region"]["display_name"] == "Region"
        assert published_fields["Region"]["effective_description"] == "Region definition"
        assert "Mixed definition" not in response.text
    response = await client.get(f"{base}/dimensions/{region.id}", headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["effective_description"] == "Region definition"

    response = await client.get(f"{base}/versions/{version.id}", headers=headers)
    assert response.status_code == 403, response.text

    response = await client.get(url, params={"draft": "true"}, headers=headers)
    assert response.status_code == 403

    filtered_persona = uuid4()
    async with factory() as db:
        await acquire_model_definition_lock(db, model.id)
        current_binding = await db.get(UserAccessBinding, binding.id)
        current_binding.role = "modeler"
        db.add(Persona(
            id=filtered_persona, model_id=model.id, name="Regional rows", slug="regional-rows",
            default_filters={str(region.id): ["EMEA"]},
        ))
        await db.commit()

    response = await client.get(f"{base}/versions/{version.id}", headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["snapshot"]["model"]["display_name"] == "Published sales"

    response = await client.get(
        url, params={"for_agent": "true", "persona_id": filtered_persona}, headers=headers,
    )
    assert response.status_code == 200, response.text
    rows = {row["term"]: row for row in response.json()}
    assert rows["Region"]["sample_values"] is None
    assert rows["Account"]["sample_values"] is None
    response = await client.get(url, params={"draft": "true", "for_agent": "true"}, headers=headers)
    assert response.status_code == 422


@pytest.mark.parametrize(("capabilities", "for_agent", "expected"), [
    (["explore"], False, 200),
    (["explore"], True, 403),
    (["chat", "query"], True, 200),
    (["query"], True, 403),
])
async def test_embedded_glossary_respects_publication_capabilities(
    client, glossary_model, override_auth, monkeypatch, capabilities, for_agent, expected,
):
    _, model, version, _, _, _ = glossary_model
    user = CurrentEmbedUser(
        tenant_id=override_auth.tenant_id, user_id="embed:customer", email="customer@example.test",
        project_ids=[str(model.project_id)], model_ids=[str(model.id)], capabilities=capabilities,
    )
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: user)

    def surface(request):
        return httpx.Response(200, json={
            "model_id": str(model.id), "deployed_version_id": str(version.id),
            "persona_id": None, "fact_group_id": None,
            "dimensions": [], "measures": [], "hierarchies": [], "columns": [],
            "user_defined_attributes": [], "targets": [],
        })

    real_client = httpx.AsyncClient
    monkeypatch.setattr("src.api._field_surface.httpx.AsyncClient",
                        lambda **kwargs: real_client(transport=httpx.MockTransport(surface), **kwargs))
    url = f"/api/v1/projects/{model.project_id}/models/{model.id}/glossary"
    response = await client.get(url, params={"for_agent": for_agent})
    assert response.status_code == expected, response.text
    if expected == 200:
        assert [row["term"] for row in response.json()] == ["Business concept", "Internal concept"]


async def test_existing_public_link_checks_current_audience_in_every_format(
    client, glossary_model, override_auth, monkeypatch,
):
    """Bug-14380: An approved AI draft carries provenance in each public format."""
    from jose import jwt
    from openpyxl import load_workbook
    from reportlab import rl_config

    monkeypatch.setattr(rl_config, "pageCompression", 0)
    factory, model, version, binding, (region, _, account), _ = glossary_model
    audience_id = uuid4()
    policy_url = f"/api/v1/projects/{model.project_id}/models/{model.id}/glossary/share/policy"
    rows = {r["term"]: r["id"] for r in version.snapshot_json["glossary_entries"]}
    policy = {"persona_id": str(audience_id), "standalone_clearances": {}}
    async with factory() as db:
        db.add(Persona(id=audience_id, model_id=model.id, slug="public", name="Public audience",
                       audience_roles=["public"], included_dimension_ids=[str(region.id), str(account.id)]))
        await acquire_model_definition_lock(db, model.id)
        jti = await glossary._issue_share_token_in_session(
            db, project_id=model.project_id, model_id=model.id, current_user=override_auth,
        )
        await db.commit()

    denied = await client.put(policy_url, json=policy)
    assert denied.status_code == 403
    async with factory() as db:
        (await db.get(UserAccessBinding, binding.id)).role = "admin"
        await db.commit()

    options = await client.get(policy_url)
    assert options.status_code == 200, options.text
    assert options.json()["audiences"] == [{"id": str(audience_id), "label": "Public audience"}]
    assert {item["label"] for item in options.json()["standalone_entries"]} == {
        "Business concept", "Internal concept",
    }
    cleared = next(item for item in options.json()["standalone_entries"] if item["label"] == "Business concept")
    policy["standalone_clearances"] = {cleared["id"]: cleared["clearance"]}
    invalid = await client.put(
        policy_url, json={**policy, "standalone_clearances": {rows["Region"]: cleared["clearance"]}},
    )
    assert invalid.status_code == 422

    requests = []

    async def field_surface(request):
        assert request.url.path == f"/api/v1/models/{model.id}/public-glossary-surface"
        assert request.url.params["expected_persona_id"] == str(audience_id)
        assert request.url.params["expected_deployed_version_id"] == str(version.id)
        settings = get_settings()
        payload = jwt.decode(request.headers["Authorization"].split()[1], settings.JWT_SECRET_KEY,
                             algorithms=[settings.JWT_ALGORITHM], audience=SERVICE_AUDIENCE)
        assert validate_service_payload(payload)[3] == [SCOPE_PUBLIC_GLOSSARY_SURFACE]
        async with factory() as db:
            persona = await db.get(Persona, audience_id)
            visible = persona.included_dimension_ids
        requests.append(visible)
        return httpx.Response(200, json={
            "model_id": str(model.id), "deployed_version_id": str(version.id),
            "persona_id": str(audience_id), "fact_group_id": None,
            "dimensions": visible, "measures": [], "hierarchies": [], "columns": [],
            "user_defined_attributes": [],
            "targets": [{"kind": "dimension", "id": field_id, "status": "available"} for field_id in visible],
        })

    real_client = httpx.AsyncClient
    monkeypatch.setattr("src.api._field_surface.httpx.AsyncClient",
                        lambda **kwargs: real_client(transport=httpx.MockTransport(field_surface), **kwargs))

    token = glossary._issue_public_token(override_auth.tenant_id, model.id, jti)
    url = f"/api/v1/glossary/public/{token}"

    async def fetch(suffix=""):
        response = await client.get(url + suffix)
        assert response.status_code == 200, response.text
        assert response.headers["Cache-Control"] == "no-store"
        return response

    async def check_formats(expected):
        payload = (await fetch()).json()
        assert payload["model"]["display_name"] == "Published sales"
        assert set(payload["model"]) == {"display_name", "slug", "description"}
        assert {row["definition"] for row in payload["entries"]} == expected
        assert all(set(row) == {"term", "definition", "context_notes", "synonyms", "version", "updated_at",
                                "ai_assisted"} for row in payload["entries"])
        approved_ai_term = "Region definition"
        note = "AI-assisted draft, approved by a person"
        assert all(row["ai_assisted"] == (row["definition"] == approved_ai_term) for row in payload["entries"])
        csv_response = await fetch("/download.csv")
        assert csv_response.content.startswith(b"\xef\xbb\xbf")
        csv_rows = list(csv.reader(io.StringIO(csv_response.content.decode("utf-8-sig"))))
        assert {row[1] for row in csv_rows[1:]} == expected
        assert {row[1] for row in csv_rows[1:] if row[-1] == note} == (expected & {approved_ai_term})
        xlsx_response = await fetch("/download.xlsx")
        workbook = load_workbook(io.BytesIO(xlsx_response.content), read_only=True)
        try:
            xlsx_rows = list(workbook.active.iter_rows(min_row=2, values_only=True))
            assert {row[1] for row in xlsx_rows} == expected
            assert {row[1] for row in xlsx_rows if row[-1] == note} == (expected & {approved_ai_term})
        finally:
            workbook.close()
        pdf_response = await fetch("/download.pdf")
        assert {f"{term} definition" for term in rows
                if f"({term} definition)".encode() in pdf_response.content} == expected
        assert pdf_response.content.count(note.encode()) == (1 if approved_ai_term in expected else 0)

    assert (await fetch()).json()["entries"] == []
    unconfigured = await client.put(policy_url, json={**policy, "persona_id": None})
    assert unconfigured.status_code == 200, unconfigured.text
    await check_formats({"Business concept definition"})
    assert requests == []

    configured = await client.put(policy_url, json=policy)
    assert configured.status_code == 200, configured.text
    await check_formats({"Business concept definition", "Account definition", "Region definition",
                         "Customer geography definition"})
    async with factory() as db:
        (await db.get(Persona, audience_id)).included_dimension_ids = [str(region.id)]
        await db.commit()
    await check_formats({"Business concept definition", "Region definition"})
    assert len(requests) == 8

    unconfigured = await client.put(policy_url, json={**policy, "persona_id": None})
    assert unconfigured.status_code == 200, unconfigured.text
    async with factory() as db:
        await acquire_model_definition_lock(db, model.id)
        snapshot = await snapshot_model(model.id, db)
        assert "public_glossary_policy" not in snapshot["model"]
        # Import can preserve a glossary ID while changing its definition.
        imported = deepcopy(version.snapshot_json)
        next(row for row in imported["glossary_entries"] if row["id"] == cleared["id"])["definition"] = "New text"
        changed = ModelVersion(
            model_id=model.id, version_number=2, created_by=override_auth.user_id, snapshot_json=imported,
        )
        db.add(changed)
        await db.flush()
        (await db.get(Model, model.id)).deployed_version_id = changed.id
        await db.commit()
    assert (await fetch()).json()["entries"] == []

    # The page shows an accepted translation, never an AI draft, and a changed
    # translation of a standalone term needs a new clearance like changed text.
    def translation(entry, field, locale, text, source="user"):
        return {"entity_type": "glossary_entry", "entity_id": entry, "field_name": field,
                "locale": locale, "translated_text": text, "source": source}

    async with factory() as db:
        await acquire_model_definition_lock(db, model.id)
        translated = await db.get(ModelVersion, changed.id)
        translated.snapshot_json = {**translated.snapshot_json, "entity_translations": [
            translation(cleared["id"], "term", "fr", "Concept"),
            translation(cleared["id"], "definition", "fr", "Brouillon", "llm"),
            translation(rows["Internal concept"], "term", "de", "Internes Konzept"),
        ]}
        await db.commit()
    option = next(item for item in (await client.get(policy_url)).json()["standalone_entries"]
                  if item["id"] == cleared["id"])
    assert option["translations"] == {"fr": {"term": "Concept"}}
    recleared = {"persona_id": None, "standalone_clearances": {option["id"]: option["clearance"]}}
    assert (await client.put(policy_url, json=recleared)).status_code == 200
    french = (await fetch("?locale=fr")).json()
    assert french["locales"] == ["fr"]
    assert [(row["term"], row["definition"]) for row in french["entries"]] == [("Concept", "New text")]
    assert (await fetch()).json()["entries"][0]["term"] == "Business concept"
    assert "Concept,New text" in (await fetch("/download.csv?locale=fr")).content.decode("utf-8-sig")
    stale = await client.put(policy_url, json={**policy, "persona_id": None})
    assert stale.status_code == 422


async def test_text_edit_preserves_column_visibility(client, glossary_model):
    factory, model, _, binding, fields, hidden_entry = glossary_model
    async with factory() as db:
        (await db.get(UserAccessBinding, binding.id)).role = "modeler"
        await db.commit()
        db.add_all([EntityTranslation(model_id=model.id, entity_type="glossary_entry", entity_id=hidden_entry.id,
                                      field_name=field, locale="fr", translated_text=field)
                    for field in ("term", "definition")])
        await db.commit()
    url = f"/api/v1/projects/{model.project_id}/models/{model.id}/glossary"
    response = await client.patch(f"{url}/{hidden_entry.id}", json={"definition": "New wording"})
    assert response.status_code == 200, response.text
    # The translation of the unchanged term moves to the new version of the entry.
    async with factory() as db:
        kept = (await db.scalars(select(EntityTranslation).where(EntityTranslation.model_id == model.id))).all()
        assert [(str(row.entity_id), row.field_name) for row in kept] == [(response.json()["id"], "term")]
    column_id = fields[1].source_column_id
    async with factory() as db:
        assert (await db.get(ModelColumn, column_id)).is_hidden
        updated = await db.get(GlossaryEntry, UUID(response.json()["id"]))
        assert updated.definition == "New wording"
        assert updated.proposed_is_hidden is False

    response = await client.patch(f"{url}/{updated.id}", json={"proposed_is_hidden": False})
    assert response.status_code == 200, response.text
    async with factory() as db:
        assert not (await db.get(ModelColumn, column_id)).is_hidden


@pytest.mark.parametrize(("review_status", "source"), [
    ("pending_review", "llm"), ("rejected", "llm"), ("approved", "llm_approved"),
])
async def test_edit_preserves_review_and_ai_provenance(client, glossary_model, review_status, source):
    """Bug-14559: Editing a proposal cannot approve it or apply its proposed column setting."""
    factory, model, _, binding, fields, entry = glossary_model
    column_id = fields[1].source_column_id
    async with factory() as db:
        (await db.get(UserAccessBinding, binding.id)).role = "modeler"
        current = await db.get(GlossaryEntry, entry.id)
        current.status = review_status
        current.source = source
        current.visibility = "show" if review_status == "approved" else "review"
        await db.commit()

    url = f"/api/v1/projects/{model.project_id}/models/{model.id}/glossary"
    edited = await client.patch(f"{url}/{entry.id}", json={
        "definition": "Reviewed wording",
        "proposed_is_hidden": False,
    })
    assert edited.status_code == 200, edited.text
    response = edited.json()
    assert response["status"] == review_status
    assert response["source"] == source
    assert response["visibility"] == ("show" if review_status == "approved" else "review")
    async with factory() as db:
        assert (await db.get(ModelColumn, column_id)).is_hidden == (review_status != "approved")
        previous = await db.get(GlossaryEntry, entry.id)
        assert previous.superseded_by == UUID(response["id"])

    for action in ("approve", "reject"):
        stale = await client.post(f"{url}/{entry.id}/{action}")
        assert stale.status_code == 409, stale.text

    if review_status != "approved":
        approved = await client.post(f"{url}/{response['id']}/approve")
        assert approved.status_code == 200, approved.text
        assert approved.json()["status"] == "approved"
        assert approved.json()["source"] == "llm_approved"
        async with factory() as db:
            assert not (await db.get(ModelColumn, column_id)).is_hidden


async def test_csv_retry_skips_current_terms_and_limits_entries(client, glossary_model):
    """Bug-14200: Repeated imports cannot duplicate terms or overwrite a review decision."""
    factory, model, _, binding, _, _ = glossary_model
    async with factory() as db:
        (await db.get(UserAccessBinding, binding.id)).role = "modeler"
        await db.commit()

    url = f"/api/v1/projects/{model.project_id}/models/{model.id}/glossary/import"
    upload = {"csv": (
        "term,description\n"
        "UNDER REVIEW,Do not approve this draft\n"
        "Delivery,First definition\n"
        "delivery,Duplicate in file\n"
        f"{'x' * 256},Invalid length\n"
    )}
    results = await asyncio.gather(*(client.post(url, json=upload) for _ in range(2)))
    assert all(r.status_code == 200 for r in results), [r.text for r in results]
    assert sorted((r.json()["created"], r.json()["skipped"]) for r in results) == [(0, 3), (1, 2)]
    assert all([e["line"] for e in r.json()["errors"]] == [5] for r in results)

    assert (await client.post(url, json={"csv": "term,description\n" + "Oversize,Text\n" * 5001})).status_code == 413
    assert (await client.post(url, json={"csv": "x" * 1_000_001})).status_code == 422
    async with factory() as db:
        rows = (await db.scalars(select(GlossaryEntry).where(
            GlossaryEntry.model_id == model.id,
            GlossaryEntry.term.in_(["Delivery", "delivery", "UNDER REVIEW", "Under review", "Oversize"]),
        ))).all()
        assert {(r.term, r.definition, r.status) for r in rows} == {
            ("Delivery", "First definition", "approved"),
            ("Under review", "Under review definition", "pending_review"),
        }
