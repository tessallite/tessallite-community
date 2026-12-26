"""Translation file and provider boundaries with real model writes."""
import json

import httpx
import pytest
from sqlalchemy import select

from shared.db.model_lock import acquire_model_definition_lock
from shared.db.models import EntityTranslation, Measure
from src.api import translations

from .test_table_classification_db import _patch_sessions, _seed
from .test_versioning_consistency_db import _DB_URL, _isolated_schema

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured"),
]


async def test_translation_upload_and_generation(client, monkeypatch, tenant_schema_pool):
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _):
        async with factory() as db:
            project, model, _, _, _, first, _, second = await _seed(db)
        _patch_sessions(monkeypatch, factory)
        sessions = []

        async def tenant_db(tenant):
            async with factory() as db:
                db.info["tenant_id"] = tenant
                sessions.append(db)
                yield db

        monkeypatch.setattr(translations, "get_tenant_db", tenant_db)
        monkeypatch.setattr(translations, "acquire_model_definition_lock", acquire_model_definition_lock)
        base = f"/api/v1/projects/{project}/models/{model}/translations"
        item = dict(entity_type="measure", entity_id=str(first), field_name="display_name",
                    locale="fr", translated_text="-10% rule")
        bulk = await client.post(base + "/bulk", json={"translations": [
            item, dict(item, locale="unknown"),
            dict(item, entity_id=str(second), translated_text="'=literal\r\nsecond line"),
        ]})
        assert bulk.status_code == 201, bulk.text
        report = bulk.json()
        assert len(report["translations"]) == 2
        assert report["skipped"] == 1 and "[1]" in report["errors"][0]

        async def upload(filename, content):
            return await client.post(base + "/import", files={"file": (filename, content)})

        exported = await client.get(base + "/export?format=csv")
        assert exported.status_code == 200, exported.text
        assert "'-10% rule" in exported.text
        short = f"measure,{first},display_name,fr\r\n"
        header, rows = exported.text.split("\r\n", 1)
        result = await upload("labels.csv", header + "\r\n" + short + rows)
        assert result.status_code == 200, result.text
        assert result.json()["imported"] == 2 and result.json()["skipped"] == 1
        assert "Row 2" in result.json()["errors"][0]
        stored = await client.get(base)
        assert {row["translated_text"] for row in stored.json()} == {"-10% rule", "'=literal\r\nsecond line"}
        assert (await upload("labels.csv", "locale\nfr\n")).status_code == 400

        data = [dict(item, entity_id=1), dict(item, translated_text=None),
                dict(item, source="x" * 17), dict(item, translated_text="'-unchanged")]
        result = await upload("labels.json", json.dumps(data))
        assert result.json()["skipped"] == 3 and result.json()["imported"] == 1
        assert any(row["translated_text"] == "'-unchanged" for row in (await client.get(base)).json())
        monkeypatch.setattr(translations._settings, "TRANSLATION_IMPORT_MAX_ROWS", 1)
        assert (await upload("labels.csv", exported.content)).status_code == 413
        assert (await upload("labels.json", json.dumps(data))).status_code == 413
        listed = (await client.get(base + "/sources")).json()
        assert listed["draft_batch_size"] > 0
        texts = {(row["entity_type"], row["entity_id"], row["field_name"]) for row in listed["items"]}
        assert texts == {("measure", str(first), "display_name"), ("measure", str(second), "display_name"),
                         ("model", str(model), "display_name")}
        coverage = await client.get(base + "/coverage")
        assert coverage.json()["locales"] == [{"locale": "fr", "translated": 2, "total": 3, "percent": 66.7}]

        async with factory() as db:
            await acquire_model_definition_lock(db, model)
            (await db.get(Measure, first)).description = "Amount before tax"
            await db.commit()

        async def generate(request):
            assert not sessions[-1].in_transaction()
            sent = json.loads(request.content)
            assert request.url.path == "/api/v1/optimize/translate"
            assert (sent["model_id"], sent["target_language"]) == (str(model), "German")
            assert set(sent["items"][0]) == {"index", "text"}
            async with factory() as db:
                await acquire_model_definition_lock(db, model)
                db.add(EntityTranslation(model_id=model, entity_type="measure", entity_id=first,
                                         field_name="display_name", locale="de", translated_text="Manual"))
                (await db.get(Measure, second)).display_name = "Changed"
                await db.commit()
            return httpx.Response(200, json={"translations": [
                {"index": row["index"], "translated_text": "Generated"}
                for row in sent["items"]
            ], "error": None})

        real_client = httpx.AsyncClient
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(generate), **kw))
        result = await client.post(base + "/bootstrap", json={"target_locale": "de", "fields": [
            {"entity_type": "measure", "entity_id": str(entity), "field_name": field}
            for entity, field in ((first, "display_name"), (first, "description"), (second, "display_name"))
        ]})
        assert result.status_code == 200, result.text
        assert result.json()["proposed"] == 1 and len(result.json()["errors"]) == 2
        async with factory() as db:
            saved = await db.scalars(select(EntityTranslation.translated_text).where(
                EntityTranslation.model_id == model, EntityTranslation.locale == "de",
            ))
            assert sorted(saved.all()) == ["Generated", "Manual"]

        async def refuse(_request):
            return httpx.Response(400, json={"detail": "Add a provider in Project Settings."})

        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(refuse), **kw))
        result = await client.post(base + "/bootstrap", json={"target_locale": "es"})
        assert result.json() == {"proposed": 0, "errors": ["Add a provider in Project Settings."]}
